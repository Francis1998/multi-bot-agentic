"""End-to-end CLI tests for --guardrails with the fake provider."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from multi_bot_agentic import cli

GOAL = "Create a launch checklist"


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


def _config(tmp_path: Path, *entries: dict[str, Any], name: str = "guardrails.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps({"guardrails": list(entries)}), encoding="utf-8")
    return path


REJECT = {
    "name": "docs-only",
    "type": "tool_args",
    "tools": ["readonly_file"],
    "path_prefixes": ["docs/"],
    "action": "reject_call",
}
SHORT_OUTPUT = {"name": "short-answers", "type": "max_chars", "stages": ["output"], "max_chars": 20}


def test_a_rejected_call_recovers_and_an_output_tripwire_exits_6(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "runs.sqlite"
    config = _config(tmp_path, REJECT, SHORT_OUTPUT)
    monkeypatch.setenv("MULTIBOT_FAKE_TOOL", "readonly_file")
    base = ("--provider", "fake", "--event-log", str(log), "--guardrails", str(config))

    code, out, err = _cli(capsys, "run", "--goal", "../.env", "--run-id", "demo", *base)

    assert code == 6, err
    payload = json.loads(out)
    assert payload["state"] == "guardrail_tripped"
    assert payload["guardrail"] == {
        "guardrail": "short-answers",
        "stage": "output",
        "step": 4,
        "target": None,
        "reason": "is 76 characters; the limit is 20",
    }
    assert "note: run demo stopped: guardrail short-answers tripped at the output stage" in err
    assert f"replay --event-log {log} --run-id demo --event-type guardrail_result --format text" in err

    replay = ("replay", "--event-log", str(log), "--run-id", "demo", "--event-type", "guardrail_result")
    code, out, _ = _cli(capsys, *replay, "--format", "text")
    assert code == 0
    lines = out.splitlines()
    assert len(lines) == 2
    rejected = "stage=tool_call step=2 target=readonly_file outcome=rejected checks=1 failed=1 guardrail=docs-only"
    assert rejected in lines[0]
    assert 'reason="argument text leaves the working directory (allowed path prefixes: docs)"' in lines[0]
    assert "stage=output step=4 outcome=tripped" in lines[1]

    code, out, _ = _cli(capsys, "report", "--event-log", str(log), "--run-id", "demo")
    report = json.loads(out)["runs"][0]
    assert report["final_state"] == "guardrail_tripped"
    guardrails = report["guardrails"]
    assert guardrails["names"] == ["docs-only", "short-answers"]
    assert guardrails["outcomes"] == {"passed": 0, "warned": 0, "rejected": 1, "tripped": 1}
    assert [failure["guardrail"] for failure in guardrails["failures"]] == ["docs-only", "short-answers"]
    assert guardrails["tripped"]["guardrail"] == "short-answers"

    code, out, _ = _cli(capsys, "history", "--event-log", str(log), "--run-id", "demo")
    assert "run demo: stopped by guardrail short-answers (output) after 4 steps" in out
    assert "rejected by guardrail docs-only" in out

    code, out, err = _cli(capsys, "resume", "--event-log", str(log), "--run-id", "demo")
    assert code == 6
    assert "already finished (guardrail_tripped)" in err

    code, out, _ = _cli(capsys, "trace", "--event-log", str(log), "--run-id", "demo", "--format", "mermaid")
    assert "guardrail docs-only: rejected (tool_call readonly_file)" in out


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{", "is not valid JSON"),
        ('{"guardrails": [{"name": "x", "type": "pii"}]}', "guardrail x: stages is required"),
        ('{"guardrails": [{"name": "x", "type": "pii", "stages": ["output"], "action": "reject_call"}]}', "tool_call"),
    ],
)
def test_invalid_guardrails_files_are_refused_before_anything_is_written(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, content: str, message: str
) -> None:
    log = tmp_path / "runs.sqlite"
    config = tmp_path / "guardrails.json"
    config.write_text(content, encoding="utf-8")

    code, _, err = _cli(
        capsys, "run", "--goal", GOAL, "--provider", "fake", "--event-log", str(log), "--guardrails", str(config)
    )

    assert code == 2
    assert message in err and str(config) in err
    assert not log.exists()


def test_a_tools_entry_that_matches_no_registered_tool_is_refused(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    log = tmp_path / "runs.sqlite"
    config = _config(tmp_path, {**REJECT, "tools": ["readonly_fil"]})

    code, _, err = _cli(
        capsys, "run", "--goal", GOAL, "--provider", "fake", "--event-log", str(log), "--guardrails", str(config)
    )

    assert code == 2
    assert "guardrail docs-only: tools matches no registered tool: readonly_fil" in err
    assert not log.exists()


def test_resume_requires_the_recorded_guardrails_and_fork_can_replace_them(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    log = tmp_path / "runs.sqlite"
    warn = _config(tmp_path, {**SHORT_OUTPUT, "action": "warn"}, name="warn.json")
    block = _config(tmp_path, SHORT_OUTPUT, name="block.json")
    common = ("--event-log", str(log))
    code, out, err = _cli(
        capsys, "run", "--goal", GOAL, "--provider", "fake", "--run-id", "paused", "--require-approval", "checklist",
        "--guardrails", str(warn), *common,
    )  # fmt: skip
    assert code == 3, err
    assert _cli(capsys, "approve", "--run-id", "paused", "--by", "test", *common)[0] == 0

    code, _, err = _cli(capsys, "resume", "--run-id", "paused", "--guardrails", str(block), *common)
    assert code == 2
    assert "differ from the ones run paused recorded" in err

    code, out, err = _cli(capsys, "resume", "--run-id", "paused", *common)
    assert code == 0, err
    assert json.loads(out)["state"] == "succeeded"

    code, out, _ = _cli(
        capsys, "fork", "--run-id", "paused", "--at-step", "1", "--new-run-id", "dry", "--dry-run",
        "--guardrails", str(block), *common,
    )  # fmt: skip
    assert code == 0
    plan = json.loads(out)
    assert plan["guardrails"]["names"] == ["short-answers"]
    assert "guardrails" in plan["overrides"]

    # After step 3 the fork's next decision is the final answer, which the replaced guardrails block.
    code, out, err = _cli(
        capsys, "fork", "--run-id", "paused", "--at-step", "3", "--new-run-id", "strict", "--guardrails", str(block),
        *common,
    )  # fmt: skip
    assert code == 6, err
    assert json.loads(out)["guardrail"]["guardrail"] == "short-answers"


def test_eval_reports_guardrail_scores(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code, out, err = _cli(capsys, "eval", "--event-log-dir", str(tmp_path / "logs"))

    assert code == 0, err
    report = json.loads(out)
    assert report["mean_guardrail_score"] == 1.0
    (scenario,) = [item for item in report["scenarios"] if item["scenario_id"] == "guardrail_reject_then_replan"]
    assert scenario["passed"] is True
    assert scenario["details"]["guardrail_failures"] == [
        {"guardrail": "docs-only", "stage": "tool_call", "outcome": "rejected"}
    ]
