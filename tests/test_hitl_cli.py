"""End-to-end CLI tests for approval interrupts with the fake provider."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest

from multi_bot_agentic import cli
from multi_bot_agentic.event_log import SQLiteEventLog
from multi_bot_agentic.llm.fake import FakeLLMAdapter
from multi_bot_agentic.models import EventType, ModelOutput, ModelRequest, RunState
from multi_bot_agentic.runner import AgentRunner, build_default_tools
from multi_bot_agentic.safety import SafetyPolicy

GOAL = "Create a launch checklist"


class _LongToolRequest(FakeLLMAdapter):
    """Fake provider whose first answer asks for ``checklist`` with a long text."""

    def __init__(self, text: str) -> None:
        super().__init__()
        self.text = text

    def complete(self, request: ModelRequest, timeout_seconds: float) -> ModelOutput:
        if any(observation.source.startswith("tool:") for observation in request.observations):
            return super().complete(request, timeout_seconds)
        return ModelOutput(provider="fake", text=f"TOOL:checklist:{self.text}", raw={})


@pytest.fixture(autouse=True)
def _hermetic_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "MULTIBOT_PROVIDER",
        "MULTIBOT_MAX_STEPS",
        "MULTIBOT_FAKE_TOOL",
        "MULTIBOT_CANCEL_FILE",
        "MULTIBOT_REQUIRE_APPROVAL",
    ):
        monkeypatch.delenv(name, raising=False)


def _cli(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _start(capsys: pytest.CaptureFixture[str], log: Path, run_id: str = "demo", *extra: str) -> dict[str, object]:
    code, out, err = _cli(
        capsys, "run", "--goal", GOAL, "--provider", "fake", "--event-log", str(log), "--run-id", run_id, *extra
    )
    assert code == 3, err
    assert f"note: run {run_id} paused in step 2: checklist needs approval" in err
    payload: dict[str, object] = json.loads(out)
    return payload


def _tool_results(log: Path, run_id: str) -> int:
    event_log = SQLiteEventLog(log)
    try:
        events = event_log.list_events(run_id)
    finally:
        event_log.close()
    return sum(1 for event in events if event.event_type == "action_result" and event.payload.get("kind") == "tool")


def test_run_pause_approve_with_edit_and_resume(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    log = tmp_path / "runs.sqlite"
    paused = _start(capsys, log, "demo", "--require-approval", "checklist")
    assert paused["state"] == "awaiting_approval"
    interrupt = paused["interrupt"]
    assert isinstance(interrupt, dict)
    interrupt_id = str(interrupt["interrupt_id"])
    assert interrupt["tool"] == "checklist" and interrupt["step"] == 2

    code, out, _ = _cli(capsys, "approvals", "list", "--event-log", str(log))
    assert code == 0 and interrupt_id in out and "pending" in out
    code, out, _ = _cli(capsys, "approvals", "show", interrupt_id, "--event-log", str(log), "--format", "json")
    assert code == 0 and json.loads(out)["arguments"] == {"text": GOAL}

    code, _, err = _cli(capsys, "resume", "--run-id", "demo", "--event-log", str(log))
    assert code == 3 and "is awaiting approval" in err and _tool_results(log, "demo") == 0

    edited = json.dumps({"text": "Create a launch checklist with a rollback plan"})
    code, out, err = _cli(
        capsys, "approve", interrupt_id, "--event-log", str(log), "--by", "alice", "--reason", "ok", "--args", edited
    )
    assert code == 0, err
    decided = json.loads(out)
    assert decided["status"] == "approved"
    assert decided["decision"]["decided_by"] == "alice" and decided["decision"]["args_edited"] is True
    code, _, err = _cli(capsys, "reject", interrupt_id, "--event-log", str(log), "--reason", "late")
    assert code == 2 and "already approved by alice" in err

    code, out, _ = _cli(capsys, "resume", "--run-id", "demo", "--event-log", str(log))
    assert code == 0 and json.loads(out)["state"] == "succeeded"
    assert _tool_results(log, "demo") == 1
    code, _, err = _cli(capsys, "resume", "--run-id", "demo", "--event-log", str(log))
    assert code == 0 and "already finished" in err and _tool_results(log, "demo") == 1

    code, out, _ = _cli(capsys, "report", "--event-log", str(log), "--run-id", "demo")
    (interrupt_report,) = json.loads(out)["runs"][0]["interrupts"]
    assert interrupt_report["status"] == "approved" and interrupt_report["executed"] is True
    assert interrupt_report["decision"]["reason"] == "ok"
    code, out, _ = _cli(capsys, "replay", "--event-log", str(log), "--run-id", "demo", "--format", "text")
    assert f"interrupt id={interrupt_id} tool=checklist step=2" in out
    assert f"approval_decision id={interrupt_id} decision=approved by=alice args_edited=true" in out
    code, out, _ = _cli(capsys, "approvals", "list", "--event-log", str(log), "--all")
    assert "approved" in out and "(edited)" in out


def test_resume_exits_75_while_another_process_continues_the_run(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    log = tmp_path / "runs.sqlite"
    _start(capsys, log, "demo", "--require-approval", "checklist")
    code, _, err = _cli(capsys, "approve", "--run-id", "demo", "--event-log", str(log), "--by", "alice")
    assert code == 0, err
    holder = SQLiteEventLog(log)
    lease, acquired = holder.acquire_lease("demo")
    assert acquired
    before = len(holder.list_events("demo"))
    try:
        code, out, err = _cli(capsys, "resume", "--run-id", "demo", "--event-log", str(log))
        assert code == cli.EXIT_RUN_BUSY == 75
        assert out == ""
        assert f"error: run demo is being continued by process {os.getpid()} on " in err
        assert len(holder.list_events("demo")) == before
    finally:
        holder.release_lease(lease)
        holder.close()

    code, out, _ = _cli(capsys, "resume", "--run-id", "demo", "--event-log", str(log))
    assert code == 0 and json.loads(out)["state"] == "succeeded" and _tool_results(log, "demo") == 1


def test_reject_by_run_id_replans(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "runs.sqlite"
    monkeypatch.setenv("MULTIBOT_REQUIRE_APPROVAL", "check*")
    _start(capsys, log, "rej")

    code, out, _ = _cli(capsys, "reject", "--run-id", "rej", "--event-log", str(log), "--reason", "use the template")
    assert code == 0 and json.loads(out)["status"] == "rejected"
    code, out, _ = _cli(capsys, "resume", "--run-id", "rej", "--event-log", str(log))

    assert code == 0
    assert json.loads(out)["answer"] == "re-planned without checklist after a human rejected it (use the template)"
    assert _tool_results(log, "rej") == 0
    code, out, _ = _cli(capsys, "history", "--event-log", str(log), "--run-id", "rej")
    assert "rejected by human" in out and "approval.rejected-needs-replan" in out


def test_fork_honours_and_extends_the_policy(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    log = tmp_path / "runs.sqlite"
    code, _, _ = _cli(capsys, "run", "--goal", GOAL, "--provider", "fake", "--event-log", str(log), "--run-id", "base")
    assert code == 0

    code, out, err = _cli(
        capsys, "fork", "--event-log", str(log), "--run-id", "base", "--at-step", "1", "--new-run-id", "gated",
        "--require-approval", "checklist",
    )  # fmt: skip

    assert code == 3, err
    assert json.loads(out)["interrupt"]["tool"] == "checklist"
    code, out, _ = _cli(capsys, "history", "--event-log", str(log), "--run-id", "gated")
    assert "paused in step 2, awaiting human approval" in out


def test_resume_approved_fork_uses_the_current_bot_registry(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    log = tmp_path / "review.sqlite"
    crew = Path(__file__).resolve().parents[1] / "examples/bots/release-crew.json"
    base = ("--event-log", str(log), "--run-id", "launch")
    fork = ("--event-log", str(log), "--run-id", "rollback")
    assert _cli(capsys, "run", *base, "--goal", GOAL, "--provider", "fake")[0] == 0
    code, out, err = _cli(
        capsys, "fork", *base, "--at-step", "1", "--new-run-id", "rollback", "--bot", "planner",
        "--bots", str(crew), "--require-approval", "checklist", "--provider", "fake",
    )  # fmt: skip
    assert code == 3, err
    assert json.loads(out)["interrupt"]["bot"] == "planner"
    assert "--bots PATH" in err
    code, _, err = _cli(capsys, "approve", *fork, "--by", "local-reviewer")
    assert code == 0 and "--bots PATH" in err

    resume = ("resume", *fork, "--provider", "fake")
    code, _, err = _cli(capsys, *resume)
    assert code == 2 and "checkpoint active bot is not registered: planner" in err
    registry = tmp_path / "crew.json"
    registry.write_text('{"bots":{"planner":{"allowed_tools":["echo"]}}}', encoding="utf-8")
    code, _, err = _cli(capsys, *resume, "--bots", str(registry))
    assert code == 2 and "tool is not allowed: checklist" in err
    registry.write_text('{"bots":{"planner":{"allowed_tools":["checklist","unavailable_tool"]}}}', encoding="utf-8")
    code, _, err = _cli(capsys, *resume, "--bots", str(registry))
    assert code == 2 and "outside the safety policy allowlist" in err
    assert _tool_results(log, "rollback") == 0

    code, out, err = _cli(capsys, *resume, "--bots", str(crew))
    assert code == 0, err
    assert json.loads(out)["state"] == "succeeded" and _tool_results(log, "rollback") == 1
    code, out, err = _cli(capsys, *resume, "--bots", str(tmp_path / "removed.json"))
    assert code == 0 and json.loads(out)["resumed"] is False


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (("approve", "int-nope"), "interrupt int-nope not found"),
        (("approve",), "give an interrupt id, or --run-id"),
        (("approve", "--run-id", "demo", "--args", "{not json"), "--args is not valid JSON"),
        (("approve", "--run-id", "demo", "--args", '{"query": "x"}'), "exactly the keys of the requested call"),
        (("approvals", "show", "int-nope"), "interrupt int-nope not found"),
        (("approvals", "list", "--run-id", "ghost"), "run ghost not found"),
    ],
)
def test_decision_errors_are_clean(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, argv: tuple[str, ...], message: str
) -> None:
    log = tmp_path / "runs.sqlite"
    _start(capsys, log, "demo", "--require-approval", "checklist")

    code, _, err = _cli(capsys, *argv, "--event-log", str(log))

    assert code == 2
    assert message in err
    assert "Traceback" not in err


@pytest.mark.parametrize(("value", "kind"), [("null", "null"), ("[]", "array"), ('"text"', "string"), ("7", "number")])
def test_approve_refuses_non_object_args_without_writing(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, value: str, kind: str
) -> None:
    log = tmp_path / "runs.sqlite"
    _start(capsys, log, "demo", "--require-approval", "checklist")

    code, _, err = _cli(capsys, "approve", "--run-id", "demo", "--event-log", str(log), "--args", value)

    assert code == 2
    assert f"--args must be a JSON object, got {kind}" in err
    code, out, _ = _cli(capsys, "approvals", "list", "--event-log", str(log), "--format", "json")
    assert [item["status"] for item in json.loads(out)] == ["pending"]


def test_approvals_show_prints_both_argument_sets_complete_and_redacted(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    log = tmp_path / "runs.sqlite"
    original = "check " * 900 + "token sk-abcdefghijklmnopqrstuv END-OF-ORIGINAL"
    edited = "item " * 1500 + "mail alice@example.com END-OF-EDITED"
    event_log = SQLiteEventLog(log)
    try:
        policy = SafetyPolicy(allowed_tools=frozenset({"checklist"}), require_approval=frozenset({"checklist"}))
        runner = AgentRunner(_LongToolRequest(original), event_log, build_default_tools(tmp_path), policy)
        assert runner.run(GOAL, run_id="long").interrupt is not None
    finally:
        event_log.close()
    code, out, err = _cli(
        capsys, "approve", "--run-id", "long", "--event-log", str(log), "--args", json.dumps({"text": edited})
    )
    assert code == 0, err
    interrupt_id = json.loads(out)["interrupt_id"]

    code, out, _ = _cli(capsys, "approvals", "show", interrupt_id, "--event-log", str(log), "--format", "json")
    shown = json.loads(out)
    assert code == 0
    assert shown["arguments"]["text"] == original.replace("sk-abcdefghijklmnopqrstuv", "[TOKEN]")
    assert shown["decision"]["arguments"]["text"] == edited.replace("alice@example.com", "[EMAIL]")
    code, out, _ = _cli(capsys, "approvals", "show", interrupt_id, "--event-log", str(log))
    assert code == 0 and "END-OF-ORIGINAL" in out and "END-OF-EDITED" in out
    assert "[truncated]" not in out and "sk-abcdefghijklmnopqrstuv" not in out and "alice@example.com" not in out


def test_reject_requires_a_reason(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as raised:
        cli.main(["reject", "int-x", "--event-log", str(tmp_path / "runs.sqlite")])
    assert raised.value.code == 2
    assert "--reason" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("flag", "message"),
    [("chekclist", "matches no registered tool: chekclist"), (" , ", "needs at least one tool name")],
)
def test_bad_policies_are_refused_before_anything_is_written(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, flag: str, message: str
) -> None:
    log = tmp_path / "runs.sqlite"
    code, _, err = _cli(
        capsys, "run", "--goal", GOAL, "--provider", "fake", "--event-log", str(log), "--require-approval", flag
    )

    assert code == 2 and message in err
    assert not log.exists()


def test_read_only_commands_do_not_create_a_missing_log(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    log = tmp_path / "missing.sqlite"
    for argv in (("approvals", "list"), ("approve", "int-x"), ("reject", "int-x", "--reason", "r")):
        code, _, err = _cli(capsys, *argv, "--event-log", str(log))
        assert code == 2 and "event log not found" in err
    assert not log.exists()


def test_overdue_orders_real_pauses_by_instant_without_exposing_arguments_or_writing(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "review #1?.sqlite"
    # 2026-01-01 00:00:00 UTC; the cutoff is inclusive, down to the microsecond.
    monkeypatch.setattr(time, "time_ns", lambda: 1_767_225_600_000_000_000)
    timestamps = {
        "alpha": "2025-12-31T23:59:00Z",
        "bravo": "2026-01-01T00:59:00+01:00",
        "zulu": "2026-01-01T01:58:59.999999+02:00",
        "fresh": "2025-12-31T23:59:00.000001+00:00",
        "future": "2026-01-01T00:01:00Z",
        "approved": "2025-12-31T23:00:00Z",
        "rejected": "2025-12-31T23:00:00Z",
        "expired": "2025-12-31T23:00:00Z",
    }
    ids = {}
    for run_id in timestamps:
        interrupt = _start(capsys, log, run_id, "--require-approval", "checklist")["interrupt"]
        assert isinstance(interrupt, dict)
        ids[run_id] = interrupt["interrupt_id"]
    for verdict, run_id in (("approve", "approved"), ("reject", "rejected")):
        args = ["--run-id", run_id, "--reason", "private reason"]
        assert _cli(capsys, verdict, "--event-log", str(log), *args)[0] == 0
    with closing(SQLiteEventLog(log)) as events:
        events.append("expired", RunState.CANCELLED, EventType.RUN_CANCELLED, {})
    with closing(sqlite3.connect(log)) as db:
        db.executemany(
            "UPDATE events SET timestamp = ? WHERE event_type = 'interrupt' AND run_id = ?",
            [(stamp, run) for run, stamp in timestamps.items()],
        )
        db.commit()
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}

    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("overdue must not initialize a writer, provider or tool")

    for name in ("SQLiteEventLog", "build_llm_adapter", "build_default_tools"):
        monkeypatch.setattr(cli, name, unexpected)
    argv = ("approvals", "overdue", "--event-log", str(log), "--min-age-seconds")
    code, out, err = _cli(capsys, *argv, "60", "--format", "json")
    assert code == 1 and not err
    assert json.loads(out) == [
        {"interrupt_id": ids[run], "run_id": run, "tool": "checklist", "age_seconds": 60}
        for run in ("zulu", "alpha", "bravo")
    ]
    code, out, err = _cli(capsys, *argv, "60")
    assert code == 1 and not err
    assert GOAL not in out and "private reason" not in out
    assert [line.split() for line in out.splitlines()[1:]] == [
        [ids[run], run, "checklist", "60"] for run in ("zulu", "alpha", "bravo")
    ]
    assert _cli(capsys, *argv, "61", "--format", "json") == (0, "[]\n", "")
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


@pytest.mark.parametrize("age", ["0", "-1", "1.5"])
def test_overdue_requires_positive_seconds(capsys: pytest.CaptureFixture[str], tmp_path: Path, age: str) -> None:
    with pytest.raises(SystemExit) as raised:
        cli.main(["approvals", "overdue", "--event-log", str(tmp_path / "missing"), "--min-age-seconds", age])
    assert raised.value.code == 2
    assert "--min-age-seconds" in capsys.readouterr().err


def test_overdue_refuses_missing_or_unreliable_snapshots(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    log = tmp_path / "nested" / "runs.sqlite"
    argv = ("approvals", "overdue", "--event-log", str(log), "--min-age-seconds", "30", "--format", "json")
    code, out, err = _cli(capsys, *argv)
    assert code == 2 and not out and "event log not found" in err
    assert not log.parent.exists()

    _start(capsys, log, "demo", "--require-approval", "checklist")
    with closing(sqlite3.connect(log)) as db:
        db.execute("UPDATE events SET timestamp = 'invalid' WHERE event_type = 'interrupt'")
        db.commit()
        code, out, err = _cli(capsys, *argv)
        assert code == 2 and not out and "WAL" in err
    code, out, err = _cli(capsys, *argv)
    assert code == 2 and not out and "timestamp" in err and "Traceback" not in err


@pytest.mark.parametrize(
    "damage",
    ["DELETE FROM events WHERE event_type = 'interrupt'", "UPDATE events SET payload_json = '[]' WHERE seq = 1"],
)
def test_overdue_does_not_report_a_damaged_log_as_clear(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, damage: str
) -> None:
    log = tmp_path / "runs.sqlite"
    _start(capsys, log, "demo", "--require-approval", "checklist")
    with closing(sqlite3.connect(log)) as db:
        db.execute(damage)
        db.commit()
    code, out, err = _cli(capsys, "approvals", "overdue", "--event-log", str(log), "--min-age-seconds", "1")
    assert code == 2 and not out and "error:" in err and GOAL not in err
