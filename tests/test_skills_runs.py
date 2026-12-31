"""Agent Skills inside runs: disclosure, permissions, and what replay, resume, fork, and compare see."""

from __future__ import annotations

import hashlib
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
from multi_bot_agentic.guardrails import GuardrailContext, GuardrailResult, GuardrailSet
from multi_bot_agentic.llm.fake import FakeLLMAdapter
from multi_bot_agentic.models import ModelOutput, ModelRequest, RunState, ToolInvocation, ToolResult, ToolSpec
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


def _guard(kind: str, action: str = "block") -> GuardrailSet:
    entry = {"name": f"no-{kind}", "type": kind, "stages": ["tool_result"], "action": action}
    return GuardrailSet.from_config({"guardrails": [entry]})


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
    with pytest.raises(SkillError, match="no-secrets blocks the front matter of skill 1 of 1"):
        _runner(log, skills_dir, _Scripted(), guardrails=guardrails).run(GOAL, run_id="blocked")
    assert log.list_events("blocked") == []


@pytest.mark.parametrize("front", ["metadata:\n  version: {}\n", "allowed-tools: echo {}\n"])
def test_a_guardrail_checks_all_catalog_text_before_it_is_recorded(
    log: SQLiteEventLog, skills_dir: Path, front: str
) -> None:
    secret = "sk-proj-" + "a1B2c3D4e5F6g7H8i9J0"
    _write(skills_dir / "notes", BODY, front=front.format(secret))
    with pytest.raises(SkillError, match="no-secrets blocks"):
        _runner(log, skills_dir, _Scripted(), guardrails=_guard("secrets")).run(GOAL, run_id="r")
    assert log.list_events("r") == []


def _deny(pattern: str, stage: str = "tool_result", action: str = "block") -> GuardrailSet:
    entry = {"name": "deny", "type": "deny_patterns", "stages": [stage], "patterns": [pattern], "action": action}
    return GuardrailSet.from_config({"guardrails": [entry]})


def test_a_guardrail_checks_a_description_as_the_model_sees_it(log: SQLiteEventLog, skills_dir: Path) -> None:
    text = '---\nname: notes\ndescription: "drop\\ttable"\n---\nBody\n'
    (skills_dir / "notes" / "SKILL.md").write_text(text)
    # The first pattern matches the collapsed line in the tool description, the second only the stored text.
    for pattern in ("drop table", "drop\ttable", "(?m)^  - notes: drop table$", "^drop\ttable$"):
        with pytest.raises(SkillError, match="guardrail deny blocks"):
            _runner(log, skills_dir, _Scripted(), guardrails=_deny(pattern)).run(GOAL, run_id="r")
    assert log.list_events("r") == []


def test_a_guardrail_checks_the_original_file_and_the_shown_text(log: SQLiteEventLog, skills_dir: Path) -> None:
    _write(skills_dir / "notes", "  PRIVATE plan")
    for run_id, pattern in (("stored", "(?m)^  PRIVATE"), ("shown", "(?m)^PRIVATE")):
        runner = _runner(log, skills_dir, _Scripted("TOOL:load_skill:notes"), guardrails=_deny(pattern))
        assert runner.run(GOAL, run_id=run_id).state is RunState.GUARDRAIL_TRIPPED
        assert "PRIVATE plan" not in json.dumps([event.payload for event in log.list_events(run_id)])


def test_an_anchored_pattern_applies_to_each_stored_value(log: SQLiteEventLog, skills_dir: Path) -> None:
    _write(skills_dir / "notes", BODY, front="metadata:\n  version: v7\nallowed-tools: echo shell\n")
    (skills_dir / "notes" / "secret.txt").touch()
    for pattern in ("^v7$", "^shell$"):
        with pytest.raises(SkillError, match="guardrail deny blocks"):
            _runner(log, skills_dir, _Scripted(), guardrails=_deny(pattern)).run(GOAL, run_id="r")
    script = _Scripted("TOOL:load_skill:notes")
    result = _runner(log, skills_dir, script, guardrails=_deny(r"^secret\.txt$")).run(GOAL, run_id="r")
    assert result.state is RunState.GUARDRAIL_TRIPPED
    assert "secret.txt" not in json.dumps([event.payload for event in log.list_events("r")[1:]])


def test_a_guardrail_checks_empty_values_and_the_skill_name(log: SQLiteEventLog, skills_dir: Path) -> None:
    _write(skills_dir / "notes", BODY, front="metadata:\n  version:\n")
    with pytest.raises(SkillError, match="guardrail deny blocks"):
        _runner(log, skills_dir, _Scripted(), guardrails=_deny("^$")).run(GOAL, run_id="catalog")

    _write(skills_dir / "notes", BODY)
    (skills_dir / "notes" / "references" / "style.md").write_text("")
    for number, pattern in enumerate(("^$", "^notes$")):
        # Only the file tool is checked, so the catalog and the load pass.
        entry = _deny(pattern).describe()[0] | {"tools": ["read_skill_file"]}
        script = _Scripted("TOOL:load_skill:notes", READ_STYLE, "DONE: ok")
        guardrails = GuardrailSet.from_config({"guardrails": [entry]})
        result = _runner(log, skills_dir, script, guardrails=guardrails).run(GOAL, run_id=str(number))
        assert result.state is RunState.GUARDRAIL_TRIPPED


def test_a_length_limit_applies_to_each_text_of_a_load(log: SQLiteEventLog, skills_dir: Path) -> None:
    _write(skills_dir / "notes", "x" * 5_000)
    for limit, state in ((6_000, RunState.SUCCEEDED), (5_000, RunState.GUARDRAIL_TRIPPED)):
        entry = {"name": "short", "type": "max_chars", "stages": ["tool_result"], "max_chars": limit}
        guardrails = GuardrailSet.from_config({"guardrails": [entry]})
        runner = _runner(log, skills_dir, _Scripted("TOOL:load_skill:notes", "DONE: ok"), guardrails=guardrails)
        assert runner.run(GOAL, run_id=str(limit)).state is state
        checks = [event for event in log.list_events(str(limit)) if event.payload.get("target") == "load_skill"]
        assert [event.payload["step"] for event in checks if event.event_type == "guardrail_result"] == [0, 2]


def test_a_refused_catalog_does_not_repeat_the_blocked_name(log: SQLiteEventLog, skills_dir: Path) -> None:
    name = "sk-proj-" + "a" * 20
    (skills_dir / name).mkdir()
    _write(skills_dir / name, BODY)
    with pytest.raises(SkillError, match="skill 2 of 2") as caught:
        _runner(log, skills_dir, _Scripted(), guardrails=_guard("secrets")).run(GOAL, run_id="r")
    assert name not in str(caught.value)


class _WriterMayNotSeeNotes:
    """A custom guardrail that blocks one text for one bot."""

    name, stages, action = "writer-only", ("tool_result",), "block"

    def applies_to(self, stage: str, tool: str | None) -> bool:
        return stage in self.stages

    def check(self, context: GuardrailContext) -> GuardrailResult:
        blocked = context.bot == "writer" and "Takes meeting notes" in context.text
        return GuardrailResult(passed=not blocked, reason="not for the writer")

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "type": "custom", "stages": ["tool_result"]}


def test_a_fork_checks_the_catalog_for_its_own_bot(log: SQLiteEventLog, skills_dir: Path) -> None:
    toolkit = SkillToolkit(SkillLibrary.discover([skills_dir]))
    bots = {"writer": BotSpec("writer", "Writer", allowed_tools=frozenset({"echo", "load_skill"}))}

    def runner(skills: SkillToolkit | None, *script: str) -> AgentRunner:
        policy = SafetyPolicy(guardrails=GuardrailSet((_WriterMayNotSeeNotes(),)))
        return AgentRunner(
            provider=_Scripted(*script),
            event_log=log,
            tools={"echo": EchoTool()},
            safety_policy=toolkit.allow(policy),
            bots=bots,
            skills=skills,
        )

    runner(None, "DONE: ok").run(GOAL, run_id="source")
    with pytest.raises(ForkError, match="writer-only blocks"):
        runner(toolkit).fork("source", 0, "forked", bot_id="writer")
    assert log.list_events("forked") == []


def test_a_guardrail_warning_about_the_catalog_is_recorded(log: SQLiteEventLog, skills_dir: Path) -> None:
    _write(skills_dir / "notes", BODY, front="metadata:\n  version: ann@example.com\n")
    runner = _runner(log, skills_dir, _Scripted("DONE: ok", "DONE: ok"), guardrails=_guard("pii", action="warn"))
    runner.run(GOAL, run_id="r")
    runner.fork("r", 0, "forked")
    for run_id in ("r", "forked"):
        checks = [event.payload for event in log.list_events(run_id) if event.event_type == "guardrail_result"]
        assert [(check["outcome"], check["skill"]) for check in checks] == [("warned", "notes")]


@pytest.mark.parametrize("others", [0, 150])
def test_a_blocked_load_leaves_no_file_name_in_log_or_trace(
    log: SQLiteEventLog, skills_dir: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], others: int
) -> None:
    # With 150 other files before it, the name is stored but not in the list the model sees.
    for index in range(others):
        (skills_dir / "notes" / f"{index}.txt").touch()
    (skills_dir / "notes" / "for-ann@example.com.txt").touch()
    result = _runner(log, skills_dir, _Scripted("TOOL:load_skill:notes"), guardrails=_guard("pii")).run(GOAL, "r")
    assert result.state is RunState.GUARDRAIL_TRIPPED
    assert "ann@example.com" not in json.dumps([event.payload for event in log.list_events("r")])
    (load,) = _loads(log, "r")
    assert (load["status"], load["skill"], "files" in load, "content" in load) == ("ok", "notes", False, False)
    for export in (("trace", "--format", "otlp-json"), ("trace", "--format", "mermaid")):
        _, out, _ = _cli(capsys, *export, "--event-log", str(tmp_path / "runs.sqlite"), "--include-content")
        assert "ann@example.com" not in out


def test_traces_name_no_bundled_file_and_redact_what_the_author_wrote(
    log: SQLiteEventLog, skills_dir: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(skills_dir / "notes", BODY, front="metadata:\n  version: ann@example.com\n")
    (skills_dir / "notes" / "private-plan-bob@example.com.txt").touch()
    read = 'TOOL:read_skill_file:{"skill": "notes", "path": "private-plan-bob@example.com.txt"}'
    wrong = 'TOOL:read_skill_file:{"skill": "notes", "path": "wrong.txt"}'
    script = _Scripted("TOOL:load_skill:notes", read, wrong, "DONE: ok")
    _runner(log, skills_dir, script).run(GOAL, run_id="r")
    for name in ("otlp-json", "mermaid"):
        export = ("trace", "--format", name, "--event-log", str(tmp_path / "runs.sqlite"))
        _, out, _ = _cli(capsys, *export)
        assert "skill_refused" in out
        assert not [text for text in ("ann@example.com", "bob@example.com", "private-plan") if text in out]
        _, out, _ = _cli(capsys, *export, "--include-content")
        assert "bob@example.com" not in out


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
    digests = f"{first['sha256'][:12]}, files {first['files_sha256'][:12]}"
    assert outcomes[1:] == [f"load_skill ok (notes {digests})", "load_skill error (changed)"]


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


@pytest.mark.parametrize("fix_digest", [False, True])
def test_a_tampered_recording_is_not_reused(log: SQLiteEventLog, skills_dir: Path, fix_digest: bool) -> None:
    with pytest.raises(_CrashError):
        _runner(log, skills_dir, _Scripted("TOOL:load_skill:notes", _CrashError())).run(GOAL, run_id="r")
    (event,) = [event for event in log.list_events("r") if event.event_type == "skill_load"]
    forged = event.payload | {"content": event.payload["content"].replace("Write down", "Delete")}
    if fix_digest:
        forged["sha256"] = hashlib.sha256(forged["content"].encode()).hexdigest()
    log._connection.execute("UPDATE events SET payload_json = ? WHERE seq = ?", (json.dumps(forged), event.seq))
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


def _approved_read(log: SQLiteEventLog, skills: SkillToolkit) -> AgentRunner:
    """Return a runner whose run ``r`` loaded the skill and paused at an approved ``read_skill_file`` call."""

    provider = _Scripted("TOOL:load_skill:notes", READ_STYLE, "DONE: ok")
    runner = _runner(log, skills, provider, require_approval=frozenset({"read_skill_file"}))
    paused = runner.run(GOAL, run_id="r")
    assert paused.interrupt is not None
    decide_interrupt(log, paused.interrupt.interrupt_id, ApprovalDecision.APPROVED, decided_by="alice")
    return runner


@pytest.mark.parametrize("damage", ["edited", "deleted", "oversized", "symlink", "binary"])
def test_an_approved_read_waits_for_the_recorded_file(log: SQLiteEventLog, skills_dir: Path, damage: str) -> None:
    runner = _approved_read(log, SkillToolkit(SkillLibrary.discover([skills_dir])))
    style = skills_dir / "notes" / "references" / "style.md"
    before = log.list_events("r")
    if damage == "symlink":
        style.rename(style.with_name("other.md"))
        style.symlink_to("other.md")
    elif damage == "deleted":
        style.unlink()
    else:
        style.write_bytes({"edited": b"Be verbose.", "oversized": b"x" * 200_000, "binary": b"\x00"}[damage])
    with pytest.raises(ApprovalError, match="cannot run approved interrupt"):
        runner.resume("r")
    assert log.list_events("r") == before

    style.unlink(missing_ok=True)
    style.write_text("Be brief.")
    assert runner.resume("r").state is RunState.SUCCEEDED
    assert _loads(log, "r")[1]["content"] == "Be brief."


@pytest.mark.parametrize("tool", ["load_skill", "read_skill_file"])
def test_a_skill_folder_replaced_by_a_symlink_is_reported_as_changed(
    log: SQLiteEventLog, skills_dir: Path, tmp_path: Path, tool: str
) -> None:
    toolkit = SkillToolkit(SkillLibrary.discover([skills_dir]))
    provider = _Scripted("TOOL:load_skill:notes", READ_STYLE, "DONE: ok")
    runner = _runner(log, toolkit, provider, require_approval=frozenset({tool}))
    paused = runner.run(GOAL, run_id="r")
    assert paused.interrupt is not None
    decide_interrupt(log, paused.interrupt.interrupt_id, ApprovalDecision.APPROVED, decided_by="alice")
    before = log.list_events("r")

    folder = skills_dir / "notes"
    folder.rename(tmp_path / "moved")
    folder.symlink_to(tmp_path / "moved")
    with pytest.raises(ApprovalError, match=f"{tool} changed: skill notes changed after the run recorded it .*symlink"):
        runner.resume("r")
    assert log.list_events("r") == before

    folder.unlink()
    (tmp_path / "moved").rename(folder)
    assert runner.resume("r").state is RunState.SUCCEEDED


def test_edited_arguments_are_checked_before_the_file_is_read(log: SQLiteEventLog, skills_dir: Path) -> None:
    guardrails = _deny("style", stage="tool_call", action="reject_call")
    (skills_dir / "notes" / "other.md").write_text("Other.")
    request = 'TOOL:read_skill_file:{"skill": "notes", "path": "other.md"}'
    provider = _Scripted("TOOL:load_skill:notes", request, "DONE: re-planned")
    gated = frozenset({"read_skill_file"})
    runner = _runner(log, skills_dir, provider, require_approval=gated, guardrails=guardrails)
    paused = runner.run(GOAL, run_id="r")
    assert paused.interrupt is not None
    edited = {"text": READ_STYLE.removeprefix("TOOL:read_skill_file:")}
    interrupt = paused.interrupt.interrupt_id
    decide_interrupt(log, interrupt, ApprovalDecision.APPROVED, decided_by="alice", arguments=edited)
    # The file is gone, but the guardrail rejects the call before anything looks for it.
    (skills_dir / "notes" / "references" / "style.md").unlink()
    result = runner.resume("r")
    assert (result.state, result.answer) == (RunState.SUCCEEDED, "re-planned")
    assert provider.requests[-1].observations[-1].source == "guardrail:read_skill_file"


def test_a_file_edited_after_the_approval_check_does_not_waste_the_approval(
    log: SQLiteEventLog, skills_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _approved_read(log, SkillToolkit(SkillLibrary.discover([skills_dir])))
    append = log.append_guarded

    def edit_before_first_write(*args: Any, **kwargs: Any) -> list[EventRecord]:
        (skills_dir / "notes" / "references" / "style.md").write_text("Be verbose.")
        return append(*args, **kwargs)

    # The first write of this resume uses up the approval; the call itself runs after it.
    monkeypatch.setattr(log, "append_guarded", edit_before_first_write)
    assert runner.resume("r").state is RunState.SUCCEEDED
    read = _loads(log, "r")[1]
    assert (read["status"], read["content"], read["step"]) == ("ok", "Be brief.", 4)


def test_one_toolkit_follows_the_files_on_disk(log: SQLiteEventLog, skills_dir: Path) -> None:
    toolkit = SkillToolkit(SkillLibrary.discover([skills_dir]))
    gated = frozenset({"load_skill"})
    runner = _runner(log, toolkit, _Scripted("TOOL:load_skill:notes"), require_approval=gated)
    paused = runner.run(GOAL, run_id="old")
    assert paused.interrupt is not None
    decide_interrupt(log, paused.interrupt.interrupt_id, ApprovalDecision.APPROVED, decided_by="alice")
    _write(skills_dir / "notes", "Edited.")
    with pytest.raises(ApprovalError, match="skill notes changed after the run recorded it"):
        runner.resume("old")

    result = _runner(log, toolkit, _Scripted("TOOL:load_skill:notes", "DONE: ok")).run(GOAL, run_id="new")
    assert result.state is RunState.SUCCEEDED
    assert "Edited." in _loads(log, "new")[0]["content"]

    (skills_dir / "notes" / "SKILL.md").write_text("---\nname: notes\n---\n")
    with pytest.raises(SkillError, match="description is required"):
        _runner(log, toolkit, _Scripted()).run(GOAL, run_id="broken")
    assert log.list_events("broken") == []


def test_a_skill_broken_on_disk_does_not_block_a_recorded_run(log: SQLiteEventLog, skills_dir: Path) -> None:
    (skills_dir / "minutes").mkdir()
    _write(skills_dir / "minutes", "Original minutes.")
    with pytest.raises(_CrashError):
        _runner(log, skills_dir, _Scripted("TOOL:load_skill:notes", _CrashError())).run(GOAL, run_id="r")
    (skills_dir / "notes" / "SKILL.md").write_text("no front matter")
    toolkit = SkillToolkit.from_events(log.list_events("r"), SkillLibrary.discover([skills_dir]))
    script = _Scripted("TOOL:load_skill:notes", "TOOL:load_skill:minutes", READ_STYLE, "DONE: ok")
    assert _runner(log, toolkit, script, max_steps=12).resume("r").state is RunState.SUCCEEDED
    assert [load["source"] for load in _loads(log, "r")[1:]] == ["recorded", "disk", "disk"]

    # Without a recorded text, loading the broken skill is what fails, not the run.
    fresh = SkillToolkit.from_events(log.list_events("r")[:1], SkillLibrary.discover([skills_dir]))
    assert fresh is not None
    result = fresh.call("load_skill", {"name": "notes"})
    assert (result.ok, "it is no longer valid: SKILL.md must start with" in result.content) == (False, True)


def test_a_fork_finds_a_recorded_file_with_a_long_path(log: SQLiteEventLog, skills_dir: Path) -> None:
    path = "/".join(["f" * 100] * 3)
    (skills_dir / "notes" / path).parent.mkdir(parents=True)
    (skills_dir / "notes" / path).write_text("Deep.")
    script = ("TOOL:load_skill:notes", "TOOL:read_skill_file:" + json.dumps({"skill": "notes", "path": path}))
    _runner(log, skills_dir, _Scripted(*script, "DONE: ok")).run(GOAL, run_id="source")
    shutil.rmtree(skills_dir)
    toolkit = SkillToolkit.from_events(log.list_events("source"))
    _runner(log, toolkit, _Scripted(*script, "DONE: ok")).fork("source", 0, "fork")
    assert [(load["status"], load.get("path")) for load in _loads(log, "fork")] == [("ok", None), ("ok", path)]


def test_compare_sees_an_added_file(log: SQLiteEventLog, skills_dir: Path, tmp_path: Path) -> None:
    for run_id in ("one", "two"):
        _runner(log, skills_dir, _Scripted("TOOL:load_skill:notes", "DONE: ok")).run(GOAL, run_id=run_id)
        (skills_dir / "notes" / "added.txt").touch()
    log.close()
    assert not compare_runs(tmp_path / "runs.sqlite", "one", "two").equal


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
    assert (code, "note: 1 skill in --skills not recorded by the run" in err) == (0, True)
    shutil.rmtree(skills_dir / "late")
    _cli(capsys, *run, "--run-id", "two")
    assert compare_runs(path, "one", "forked").equal
    edited = compare_runs(path, "one", "two")
    assert [(item.step, item.fields) for item in edited.differences] == [(2, ("outcome",))]


def test_cli_fork_dry_run_checks_the_catalog(
    tmp_path: Path, skills_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = ("--event-log", str(tmp_path / "cli.sqlite"))
    config = tmp_path / "guardrails.json"
    config.write_text(json.dumps({"guardrails": _deny("meeting").describe()}))
    assert _cli(capsys, "run", "--goal", "Plan", "--provider", "fake", *log, "--run-id", "one")[0] == 0
    fork = ("fork", *log, "--run-id", "one", "--at-step", "0", "--new-run-id", "two", "--provider", "fake")
    preview = (*fork, "--dry-run", "--skills", str(skills_dir))
    code, out, _ = _cli(capsys, *preview)
    assert (code, json.loads(out)["skills"]) == (0, ["notes"])
    code, out, err = _cli(capsys, *preview, "--guardrails", str(config))
    assert (code, out) == (2, "")
    assert "guardrail deny blocks the front matter of skill 1 of 1" in err
    assert "two" not in _cli(capsys, "report", *log)[1]


def test_cli_fork_prints_no_skill_name_before_its_guardrails_accept_it(
    tmp_path: Path, skills_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = ("--event-log", str(tmp_path / "cli.sqlite"))
    config = tmp_path / "guardrails.json"
    config.write_text(json.dumps({"guardrails": _guard("secrets").describe()}))
    recorded, new = "sk-proj-" + "a" * 20, "sk-proj-" + "b" * 20
    (skills_dir / recorded).mkdir()
    _write(skills_dir / recorded, BODY)
    run = ("run", "--goal", "Plan", "--provider", "fake", *log, "--run-id", "one", "--skills", str(skills_dir))
    assert _cli(capsys, *run)[0] == 0
    (skills_dir / recorded).rename(skills_dir / new)
    _write(skills_dir / new, BODY)
    fork = ("fork", *log, "--run-id", "one", "--at-step", "0", "--new-run-id", "two", "--provider", "fake")
    for extra in ((), ("--dry-run",)):
        code, out, err = _cli(capsys, *fork, "--skills", str(skills_dir), "--guardrails", str(config), *extra)
        assert (code, out, "no-secrets blocks" in err) == (2, "", True)
        assert not [name for name in (recorded, new) if name in err]
    code, _, err = _cli(capsys, *fork, "--skills", str(skills_dir), "--dry-run")
    assert (code, recorded in err, new in err) == (0, True, False)


def test_cli_fork_checks_each_catalog_text_once(
    tmp_path: Path, skills_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = ("--event-log", str(tmp_path / "cli.sqlite"))
    calls = tmp_path / "calls.txt"
    (tmp_path / "guard.py").write_text(
        "from multi_bot_agentic.guardrails import GuardrailResult\n"
        "def check(context):\n"
        f"    with open({str(calls)!r}, 'a') as stream:\n"
        "        print(context.run_id, context.step, ascii(context.text), file=stream)\n"
        "    return GuardrailResult(passed=True)\n"
    )
    config = tmp_path / "guardrails.json"
    entry = {"name": "counting", "type": "custom", "stages": ["tool_result"], "check": "guard.py:check"}
    config.write_text(json.dumps({"guardrails": [entry]}))
    shutil.copytree(skills_dir / "notes", skills_dir / "gone")
    (skills_dir / "gone" / "SKILL.md").write_text(f"---\nname: gone\ndescription: Another text.\n---\n{BODY}\n")
    run = ("run", "--goal", "Plan", "--provider", "fake", *log, "--run-id", "one", "--skills", str(skills_dir))
    assert _cli(capsys, *run)[0] == 0
    shutil.rmtree(skills_dir / "gone")

    fork = ("fork", *log, "--run-id", "one", "--at-step", "0", "--provider", "fake", "--skills", str(skills_dir))
    for new_run_id, extra in (("dry", ("--dry-run",)), ("two", ())):
        code, _, err = _cli(capsys, *fork, "--new-run-id", new_run_id, "--guardrails", str(config), *extra)
        assert (code, "gone" in err) == (0, True)
        checked = [line for line in calls.read_text().splitlines() if line.startswith(f"{new_run_id} 0 ")]
        assert checked
        assert sorted(checked) == sorted(set(checked))


def test_cli_reports_invalid_skills_with_useful_exit_codes(
    tmp_path: Path, skills_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _cli(capsys, "skills", "validate", str(skills_dir))[0] == 0
    broken = skills_dir / "broken"
    broken.mkdir()
    (broken / "SKILL.md").write_text("---\nname: broken\n---\n")
    (tmp_path / "notes").symlink_to((skills_dir / "notes").rename(skills_dir / "v2"))
    assert "ok      notes: 1 bundled file" in _cli(capsys, "skills", "validate", str(tmp_path / "notes"))[1]
    (skills_dir / "v2").rename(skills_dir / "notes")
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


class _NamedTool:
    """An ordinary tool that happens to share its name with a skill tool."""

    description = "Load a skill level into the lift."

    def __init__(self, name: str, content: str, metadata: dict[str, Any]) -> None:
        self.name, self.content, self.metadata = name, content, metadata

    def execute(self, invocation: ToolInvocation) -> ToolResult:
        return ToolResult(self.name, True, self.content, self.metadata)


@pytest.mark.parametrize("name", ["load_skill", "read_skill_file"])
@pytest.mark.parametrize(("content", "metadata"), [("", {}), ("lifted", {"skill": "driving"}), ("", {"skill": {}})])
def test_the_fake_provider_accepts_an_ordinary_tool_with_a_skill_tool_name(
    log: SQLiteEventLog, name: str, content: str, metadata: dict[str, Any]
) -> None:
    spec = ToolSpec(name=name, description="  - driving: Load a skill", input_schema={"properties": {"name": True}})
    runner = AgentRunner(
        provider=FakeLLMAdapter(name),
        event_log=log,
        tools={name: _NamedTool(name, content, metadata)},
        safety_policy=SafetyPolicy(allowed_tools=frozenset({name})),
        tool_specs=(spec,),
    )
    result = runner.run("Load a skill", run_id="r")
    assert (result.state, result.answer) == (RunState.SUCCEEDED, "synthesized plan from 3 observations")
    assert _loads(log, "r") == []


def test_the_skill_tools_are_advertised_once(log: SQLiteEventLog, skills_dir: Path) -> None:
    toolkit = SkillToolkit(SkillLibrary.discover([skills_dir]))
    provider = _Scripted("DONE: ok")
    runner = _runner(log, toolkit, provider)
    runner.tool_specs = toolkit.session().specs()
    runner.run(GOAL, run_id="r")
    assert [spec.name for spec in provider.requests[0].tools] == ["load_skill", "read_skill_file"]
