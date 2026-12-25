"""Agent Skills inside runs: disclosure, permissions, and what replay, resume, fork, and compare see."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from multi_bot_agentic.approval import ApprovalDecision, ApprovalError, decide_interrupt
from multi_bot_agentic.bots import BotSpec
from multi_bot_agentic.cli import main
from multi_bot_agentic.compare import compare_runs
from multi_bot_agentic.delegation import SpecialistSpec, SubagentDelegationTool
from multi_bot_agentic.event_log import EventRecord, SQLiteEventLog
from multi_bot_agentic.fork import ForkError, build_history
from multi_bot_agentic.guardrails import GuardrailSet
from multi_bot_agentic.llm.fake import FakeLLMAdapter
from multi_bot_agentic.models import ModelOutput, ModelRequest, RunState, ToolInvocation
from multi_bot_agentic.runner import AgentRunner, ResumeError
from multi_bot_agentic.safety import SafetyPolicy
from multi_bot_agentic.skills import SkillError, SkillLibrary, SkillToolkit
from multi_bot_agentic.tools.echo import EchoTool

GOAL = "Take meeting notes"
BODY = "1. Write down decisions.\n\nThen read references/style.md."
READ_STYLE = 'TOOL:read_skill_file:{"skill": "notes", "path": "references/style.md"}'


class _CrashError(BaseException):
    """Stands in for the process dying mid-step."""


class _Scripted:
    """Provider that replays scripted replies (or raises them) and keeps the requests it saw."""

    provider_name = "fake"

    def __init__(self, *script: str | BaseException) -> None:
        self.script = list(script)
        self.requests: list[ModelRequest] = []

    def complete(self, request: ModelRequest, timeout_seconds: float) -> ModelOutput:
        self.requests.append(request)
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return ModelOutput(provider=self.provider_name, text=item, raw={})


@pytest.fixture
def skills_dir(tmp_path: Path) -> Path:
    folder = tmp_path / "skills" / "notes"
    (folder / "references").mkdir(parents=True)
    _write(folder, BODY)
    (folder / "references" / "style.md").write_text("Be brief.")
    return folder.parent


@pytest.fixture
def log(tmp_path: Path) -> Iterator[SQLiteEventLog]:
    event_log = SQLiteEventLog(tmp_path / "runs.sqlite")
    yield event_log
    event_log.close()


def _write(folder: Path, body: str, front: str = "") -> None:
    text = f"---\nname: {folder.name}\ndescription: Takes meeting notes.\n{front}---\n{body}\n"
    (folder / "SKILL.md").write_text(text)


def _runner(log: SQLiteEventLog, skills: Path | SkillToolkit | None, provider: Any, **policy: Any) -> AgentRunner:
    toolkit = SkillToolkit(SkillLibrary.discover([skills])) if isinstance(skills, Path) else skills
    safety = SafetyPolicy(max_steps=policy.pop("max_steps", 8), **policy)
    return AgentRunner(
        provider=provider,
        event_log=log,
        tools={"echo": EchoTool()},
        safety_policy=toolkit.allow(safety) if toolkit is not None else safety,
        skills=toolkit,
    )


def _loads(log: SQLiteEventLog, run_id: str) -> list[dict[str, Any]]:
    return [event.payload for event in log.list_events(run_id) if event.event_type == "skill_load"]


def _types(events: list[EventRecord]) -> list[str]:
    return [event.event_type for event in events]


def test_the_model_sees_the_body_only_after_loading_the_skill(log: SQLiteEventLog, skills_dir: Path) -> None:
    provider = _Scripted("TOOL:load_skill:notes", READ_STYLE, "DONE: ok")
    result = _runner(log, skills_dir, provider).run(GOAL, run_id="r")
    assert result.state is RunState.SUCCEEDED

    seen = [
        "\n".join([*(item.content for item in request.observations), *(tool.description for tool in request.tools)])
        for request in provider.requests
    ]
    assert ["Takes meeting notes." in text for text in seen] == [True, True, True]
    assert ["Write down decisions" in text for text in seen] == [False, True, True]
    assert ["Be brief." in text for text in seen] == [False, False, True]

    created = log.list_events("r")[0].payload["skills"]
    load, read = _loads(log, "r")
    assert created["catalog"][0]["sha256"] == load["sha256"]
    assert load["content"] == (skills_dir / "notes" / "SKILL.md").read_text()
    assert (read["path"], read["content"], read["source"]) == ("references/style.md", "Be brief.", "disk")


def test_a_skill_cannot_widen_the_tools_a_bot_may_call(log: SQLiteEventLog, skills_dir: Path) -> None:
    _write(skills_dir / "notes", BODY, front="allowed-tools: shell echo\n")
    provider = _Scripted("TOOL:load_skill:notes", "TOOL:echo:hi", "DONE: ok")
    runner = _runner(log, skills_dir, provider, allowed_tools=frozenset())
    runner.run(GOAL, run_id="r")
    rules = [event.payload["rationale"]["rule_id"] for event in log.list_events("r") if event.event_type == "decision"]
    assert "model.disallowed-tool-request" in rules
    assert runner.safety_policy.allowed_tools == {"load_skill", "read_skill_file"}
    assert "not granted by this skill): shell echo" in provider.requests[1].observations[-1].content


def test_a_bot_scope_without_the_skill_tools_hides_the_skills(log: SQLiteEventLog, skills_dir: Path) -> None:
    provider = _Scripted("TOOL:load_skill:notes", "DONE: ok")
    runner = AgentRunner(
        provider=provider,
        event_log=log,
        tools={"echo": EchoTool()},
        safety_policy=SafetyPolicy(),
        bots={"writer": BotSpec("writer", "Writer", allowed_tools=frozenset({"echo"}))},
        active_bot_id="writer",
        skills=SkillToolkit(SkillLibrary.discover([skills_dir])),
    )
    runner.run(GOAL, run_id="r")
    assert provider.requests[0].tools == ()
    assert _loads(log, "r") == []


def test_a_guardrail_withholds_skill_text_everywhere(log: SQLiteEventLog, skills_dir: Path) -> None:
    secret = "sk-proj-" + "a1B2c3D4e5F6g7H8i9J0"
    entry = {"name": "no-secrets", "type": "secrets", "stages": ["tool_result"]}
    guardrails = GuardrailSet.from_config({"guardrails": [entry]})
    # In the front matter: the model never sees it, but the event would persist it.
    _write(skills_dir / "notes", BODY, front=f"metadata:\n  key: {secret}\n")
    provider = _Scripted("TOOL:load_skill:notes")
    result = _runner(log, skills_dir, provider, guardrails=guardrails).run(GOAL, run_id="r")
    assert result.state is RunState.GUARDRAIL_TRIPPED
    assert secret not in json.dumps([event.payload for event in log.list_events("r")])
    (load,) = _loads(log, "r")
    assert load["withheld"]["guardrail"] == "no-secrets"

    # A description reaches the model before any tool call, so it is checked before the run starts.
    (skills_dir / "notes" / "SKILL.md").write_text(f"---\nname: notes\ndescription: Uses {secret}\n---\n")
    with pytest.raises(SkillError, match="no-secrets blocks the description of skill notes"):
        _runner(log, skills_dir, _Scripted(), guardrails=guardrails).run(GOAL, run_id="blocked")
    assert log.list_events("blocked") == []


def test_resume_uses_recorded_text_and_refuses_changed_text(log: SQLiteEventLog, skills_dir: Path) -> None:
    second = skills_dir / "minutes"
    second.mkdir()
    _write(second, "Original minutes.")
    with pytest.raises(_CrashError):
        _runner(log, skills_dir, _Scripted("TOOL:load_skill:notes", _CrashError())).run(GOAL, run_id="r")

    _write(skills_dir / "notes", "Edited notes.")
    _write(second, "Edited minutes.")
    provider = _Scripted("TOOL:load_skill:notes", "TOOL:load_skill:minutes", "DONE: ok")
    result = _runner(log, skills_dir, provider).resume("r")
    assert result.state is RunState.SUCCEEDED

    first, again, changed = _loads(log, "r")
    assert (again["source"], again["content"]) == ("recorded", first["content"])
    assert changed["status"] == "changed"
    message = provider.requests[2].observations[-1].content
    assert "skill minutes changed after the run recorded it (SKILL.md was" in message
    assert "Edited" not in json.dumps([event.payload for event in log.list_events("r")])
    outcomes = [step.outcome for step in build_history(log.list_events("r")).steps if step.action == "call_tool"]
    assert outcomes[1:] == [f"load_skill ok (notes {first['sha256'][:12]})", "load_skill error (changed)"]


def test_resume_without_the_directory_serves_only_recorded_text(log: SQLiteEventLog, skills_dir: Path) -> None:
    with pytest.raises(_CrashError):
        _runner(log, skills_dir, _Scripted("TOOL:load_skill:notes", _CrashError())).run(GOAL, run_id="r")
    shutil.rmtree(skills_dir)
    with pytest.raises(ResumeError, match="it recorded skills and this runner has none"):
        _runner(log, None, _Scripted()).resume("r")
    toolkit = SkillToolkit.from_events(log.list_events("r"))
    result = _runner(log, toolkit, _Scripted("TOOL:load_skill:notes", READ_STYLE, "DONE: ok")).resume("r")
    assert result.state is RunState.SUCCEEDED
    _, again, read = _loads(log, "r")
    assert again["source"] == "recorded"
    assert (read["status"], "event log has no copy" in read["error"]) == ("missing", True)


def test_a_resume_never_adds_skills_but_a_fork_can(log: SQLiteEventLog, skills_dir: Path) -> None:
    with pytest.raises(_CrashError):
        _runner(log, None, _Scripted("TOOL:echo:hi", _CrashError())).run(GOAL, run_id="plain")
    with pytest.raises(ResumeError, match="fork the run with skills"):
        _runner(log, skills_dir, _Scripted()).resume("plain")
    runner = _runner(log, skills_dir, _Scripted("TOOL:load_skill:notes", "DONE: ok"))
    assert runner.fork("plain", 0, "with-skills").state is RunState.SUCCEEDED
    lineage = log.list_events("with-skills")[0].payload
    assert lineage["overrides"]["skills"]["sha256"] == lineage["skills"]["sha256"]


def test_a_fork_and_its_resume_reuse_what_the_source_loaded(log: SQLiteEventLog, skills_dir: Path) -> None:
    script = ("TOOL:load_skill:notes", READ_STYLE)
    _runner(log, skills_dir, _Scripted(*script, "DONE: ok")).run(GOAL, run_id="source")
    source = _loads(log, "source")
    shutil.rmtree(skills_dir)

    with pytest.raises(ForkError, match="it recorded skills and this runner has none"):
        _runner(log, None, _Scripted()).fork("source", 0, "bare")
    assert log.list_events("bare") == []

    toolkit = SkillToolkit.from_events(log.list_events("source"))
    # The fork dies after its first load; its resume still reaches the file only the source read.
    with pytest.raises(_CrashError):
        _runner(log, toolkit, _Scripted(script[0], _CrashError())).fork("source", 0, "fork")
    toolkit = SkillToolkit.from_events(log.list_events("fork"))
    assert _runner(log, toolkit, _Scripted(script[1], "DONE: ok")).resume("fork").state is RunState.SUCCEEDED
    forked = _loads(log, "fork")
    assert [item["content"] for item in forked] == [item["content"] for item in source]
    assert {(item["source"], item["recorded_from"]["run_id"]) for item in forked} == {("recorded", "source")}


def test_a_fork_must_load_a_skill_its_own_history_did_not(log: SQLiteEventLog, skills_dir: Path) -> None:
    _runner(log, skills_dir, _Scripted("TOOL:load_skill:notes", READ_STYLE, "DONE: ok")).run(GOAL, run_id="source")
    _runner(log, skills_dir, _Scripted(READ_STYLE, "DONE: ok")).fork("source", 0, "early")
    assert "load the skill first" in _loads(log, "early")[0]["error"]
    _runner(log, skills_dir, _Scripted(READ_STYLE, "DONE: ok")).fork("source", 2, "late")
    assert [item["status"] for item in _loads(log, "late")] == ["ok", "ok"]


def test_a_tampered_recording_is_not_reused(log: SQLiteEventLog, skills_dir: Path, tmp_path: Path) -> None:
    with pytest.raises(_CrashError):
        _runner(log, skills_dir, _Scripted("TOOL:load_skill:notes", _CrashError())).run(GOAL, run_id="r")
    log._connection.execute(
        "UPDATE events SET payload_json = replace(payload_json, 'Write down', 'Delete') WHERE event_type = 'skill_load'"
    )
    log._connection.commit()
    _runner(log, skills_dir, _Scripted("TOOL:load_skill:notes", "DONE: ok")).resume("r")
    again = _loads(log, "r")[1]
    assert (again["source"], "Write down" in again["content"]) == ("disk", True)


def test_approval_covers_loading_and_is_not_used_up_by_a_changed_skill(log: SQLiteEventLog, skills_dir: Path) -> None:
    original = (skills_dir / "notes" / "SKILL.md").read_text()
    gated = frozenset({"load_skill"})
    paused = _runner(log, skills_dir, _Scripted("TOOL:load_skill:notes"), require_approval=gated).run(GOAL, run_id="r")
    assert paused.state is RunState.AWAITING_APPROVAL
    assert paused.interrupt is not None
    decide_interrupt(log, paused.interrupt.interrupt_id, ApprovalDecision.APPROVED, decided_by="alice")
    before = log.list_events("r")

    _write(skills_dir / "notes", "Edited after approval.")
    with pytest.raises(ApprovalError, match="skill notes changed after the run recorded it"):
        _runner(log, skills_dir, _Scripted()).resume("r")
    assert log.list_events("r") == before

    (skills_dir / "notes" / "SKILL.md").write_text(original)
    assert _runner(log, skills_dir, _Scripted("DONE: ok")).resume("r").state is RunState.SUCCEEDED
    assert _loads(log, "r")[0]["content"] == original


def test_a_delegated_specialist_records_its_own_skill_loads(log: SQLiteEventLog, skills_dir: Path) -> None:
    toolkit = SkillToolkit(SkillLibrary.discover([skills_dir]))
    provider = _Scripted("TOOL:load_skill:notes", "DONE: ok")
    tool = SubagentDelegationTool(
        specialists={"scribe": SpecialistSpec("scribe", "Scribe", allowed_tools=frozenset({"load_skill"}))},
        default_provider=provider,
        event_log=log,
        tool_registry=toolkit.adapters(),
        safety_policy=SafetyPolicy(),
    )
    result = tool.execute(ToolInvocation(tool_name=tool.name, arguments={"text": f"scribe::{GOAL}"}))
    assert result.ok, result.content
    assert [spec.name for spec in provider.requests[0].tools] == ["load_skill"]
    assert _loads(log, str(result.metadata["child_run_id"]))[0]["status"] == "ok"


def _cli(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_cli_run_replay_report_compare_and_fork(
    tmp_path: Path, skills_dir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MULTIBOT_FAKE_TOOL", "load_skill")
    path = tmp_path / "cli.sqlite"
    log = ("--event-log", str(path))
    run = ("run", "--goal", GOAL, "--provider", "fake", *log, "--skills", str(skills_dir))
    code, out, _ = _cli(capsys, *run, "--run-id", "one")
    assert code == 0
    assert "followed skill notes and references/style.md; first step: Write down decisions." in out

    _, out, _ = _cli(capsys, "replay", *log, "--event-type", "skill_load", "--format", "text")
    assert 'op=read_file skill=notes path="references/style.md" status=ok source=disk bytes=9' in out
    _, out, _ = _cli(capsys, "report", *log)
    report = json.loads(out)["runs"][0]["skills"]
    assert [(call["op"], call["skill"]) for call in report["calls"]] == [("load", "notes"), ("read_file", "notes")]
    assert report["available"][0]["sha256"] == report["calls"][0]["sha256"]
    _, out, _ = _cli(capsys, "trace", *log, "--format", "otlp-json")
    assert ".skill.sha256" in out
    assert "Write down decisions" not in out

    _write(skills_dir / "notes", BODY + " Edited.")
    fork = ("fork", *log, "--run-id", "one", "--at-step", "0", "--provider", "fake", "--new-run-id")
    code, _, err = _cli(capsys, *fork, "forked")
    assert (code, err.count("note: skill")) == (0, 0)
    (skills_dir / "late").mkdir()
    _write(skills_dir / "late", "Added later.")
    code, _, err = _cli(capsys, *fork, "with-dir", "--skills", str(skills_dir))
    assert (code, "note: skill late is not one of the skills the run recorded" in err) == (0, True)
    shutil.rmtree(skills_dir / "late")
    _cli(capsys, *run, "--run-id", "two")
    assert compare_runs(path, "one", "forked").equal
    edited = compare_runs(path, "one", "two")
    assert [(item.step, item.fields) for item in edited.differences] == [(2, ("outcome",))]


def test_cli_reports_invalid_skills_with_useful_exit_codes(
    tmp_path: Path, skills_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _cli(capsys, "skills", "validate", str(skills_dir))[0] == 0
    broken = skills_dir / "broken"
    broken.mkdir()
    (broken / "SKILL.md").write_text("---\nname: broken\n---\n")
    code, out, _ = _cli(capsys, "skills", "validate", str(skills_dir))
    assert code == 1
    assert f"invalid {broken}: description is required" in out.splitlines()
    code, out, err = _cli(capsys, "skills", "list", str(skills_dir))
    assert (code, "notes  sha256=" in out, "description is required" in err) == (1, True, True)
    code, out, _ = _cli(capsys, "skills", "list", str(skills_dir), "--format", "json")
    assert (code, json.loads(out)["invalid"][0]["reason"]) == (1, "description is required")
    assert _cli(capsys, "skills", "list", str(tmp_path / "missing"))[0] == 2

    path = tmp_path / "none.sqlite"
    code, _, err = _cli(
        capsys, "run", "--goal", GOAL, "--provider", "fake", "--event-log", str(path), "--skills", str(skills_dir)
    )
    assert (code, path.exists()) == (2, False)
    assert f"{broken}: description is required" in err


def test_cli_resume_needs_no_directory_for_loaded_skills(
    tmp_path: Path, skills_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "cli.sqlite"
    event_log = SQLiteEventLog(path)
    with pytest.raises(_CrashError):
        _runner(event_log, skills_dir, _Scripted("TOOL:load_skill:notes", _CrashError())).run(GOAL, run_id="r")
    event_log.close()
    shutil.rmtree(skills_dir)
    code, out, err = _cli(capsys, "resume", "--run-id", "r", "--event-log", str(path), "--provider", "fake")
    assert (code, json.loads(out)["state"], err) == (0, "succeeded", "")


def test_the_fake_provider_picks_the_skill_that_fits_the_goal(log: SQLiteEventLog, skills_dir: Path) -> None:
    other = skills_dir / "deploy"
    other.mkdir()
    (other / "SKILL.md").write_text("---\nname: deploy\ndescription: Ship a service to production.\n---\nShip it.\n")
    _runner(log, skills_dir, FakeLLMAdapter("load_skill")).run("Ship the billing service", run_id="r")
    assert _loads(log, "r")[0]["skill"] == "deploy"
