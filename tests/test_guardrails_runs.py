"""Runner tests for guardrails: every stage and action, resume, fork, traces, and eval assertions."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from multi_bot_agentic.approval import ApprovalDecision, collect_interrupts, decide_interrupt
from multi_bot_agentic.eval import EvaluationHarness, load_scenario
from multi_bot_agentic.event_log import EventRecord, SQLiteEventLog
from multi_bot_agentic.fork import ForkError, build_history
from multi_bot_agentic.guardrails import GuardrailContext, GuardrailResult, GuardrailSet, custom_guardrail
from multi_bot_agentic.llm.fake import FakeLLMAdapter
from multi_bot_agentic.models import ModelOutput, ModelRequest, RunState, ToolInvocation, ToolResult
from multi_bot_agentic.runner import AgentRunner, ResumeError
from multi_bot_agentic.safety import SafetyPolicy
from multi_bot_agentic.structured_output import OutputContract, OutputSchema
from multi_bot_agentic.tracing import build_trace, render_mermaid

GOAL = "Create a launch checklist"
SECRET = "sk-proj-" + "a1B2c3D4e5F6g7H8i9J0"
ROOT = Path(__file__).resolve().parents[1]
DENY_LAUNCH: dict[str, Any] = {"name": "no-launch", "type": "deny_patterns", "patterns": ["(?i)launch"]}


class SpyTool:
    """Checklist stand-in that records every execution and returns ``content``."""

    name = "checklist"
    description = "records calls"

    def __init__(self, content: str = "- step one\n- step two") -> None:
        self.calls: list[dict[str, Any]] = []
        self.content = content

    def execute(self, invocation: ToolInvocation) -> ToolResult:
        self.calls.append(dict(invocation.arguments))
        return ToolResult(tool_name="checklist", ok=True, content=self.content)


class RecordingFake(FakeLLMAdapter):
    """Fake provider that keeps every request it was sent."""

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[ModelRequest] = []

    def complete(self, request: ModelRequest, timeout_seconds: float) -> ModelOutput:
        self.requests.append(request)
        return super().complete(request, timeout_seconds)


@pytest.fixture
def event_log(tmp_path: Path) -> Iterator[SQLiteEventLog]:
    log = SQLiteEventLog(tmp_path / "runs.sqlite")
    yield log
    log.close()


def _guardrails(*entries: dict[str, Any]) -> GuardrailSet:
    return GuardrailSet.from_config({"guardrails": list(entries)})


def _runner(
    event_log: SQLiteEventLog,
    guardrails: GuardrailSet | None = None,
    *,
    tool: SpyTool | None = None,
    provider: FakeLLMAdapter | None = None,
    **policy: Any,
) -> AgentRunner:
    return AgentRunner(
        provider=provider or FakeLLMAdapter(),
        event_log=event_log,
        tools={"checklist": tool or SpyTool()},
        safety_policy=SafetyPolicy(guardrails=guardrails or GuardrailSet(), **policy),
    )


def _events(event_log: SQLiteEventLog, run_id: str, event_type: str | None = None) -> list[EventRecord]:
    return [event for event in event_log.list_events(run_id) if event_type is None or event.event_type == event_type]


def _checks(event_log: SQLiteEventLog, run_id: str) -> list[tuple[str, str, str | None]]:
    return [
        (event.payload["stage"], event.payload["outcome"], event.payload.get("guardrail"))
        for event in _events(event_log, run_id, "guardrail_result")
    ]


def test_input_tripwire_stops_the_run_before_any_model_call(event_log: SQLiteEventLog) -> None:
    provider = RecordingFake()
    runner = _runner(event_log, _guardrails({**DENY_LAUNCH, "stages": ["input"]}), provider=provider)

    result = runner.run(GOAL, run_id="r")

    assert result.state is RunState.GUARDRAIL_TRIPPED
    assert result.steps == 0
    assert result.guardrail is not None
    assert (result.guardrail.guardrail, result.guardrail.stage) == ("no-launch", "input")
    assert provider.requests == []
    assert [event.event_type for event in _events(event_log, "r")] == [
        "run_created",
        "guardrail_result",
        "state_transition",
        "run_failed",
    ]
    end = _events(event_log, "r", "run_failed")[0]
    assert end.state == "guardrail_tripped"
    assert end.payload["guardrail"]["guardrail"] == "no-launch"
    again = runner.resume("r")
    assert again.already_finished
    assert again.state is RunState.GUARDRAIL_TRIPPED
    assert again.guardrail == result.guardrail


def test_a_warning_is_recorded_and_the_run_continues(event_log: SQLiteEventLog) -> None:
    warn = {"name": "short", "type": "max_chars", "stages": ["input"], "max_chars": 5, "action": "warn"}

    result = _runner(event_log, _guardrails(warn)).run(GOAL, run_id="r")

    assert result.state is RunState.SUCCEEDED
    assert _checks(event_log, "r") == [("input", "warned", "short")]


def test_a_rejected_tool_call_never_runs_and_the_model_replans(event_log: SQLiteEventLog) -> None:
    spy = SpyTool()
    reject = _guardrails({**DENY_LAUNCH, "stages": ["tool_call"], "action": "reject_call"})

    result = _runner(event_log, reject, tool=spy).run(GOAL, run_id="r")

    assert result.state is RunState.SUCCEEDED
    assert result.answer == "re-planned without checklist after guardrail no-launch rejected the call"
    assert spy.calls == []
    assert _checks(event_log, "r") == [("tool_call", "rejected", "no-launch")]
    refusals = [
        event.payload
        for event in _events(event_log, "r", "observation")
        if event.payload["source"] == "guardrail:checklist"
    ]
    assert refusals
    assert "Reason: matched denied pattern #1" in refusals[0]["content"]
    rules = [event.payload["rationale"]["rule_id"] for event in _events(event_log, "r", "decision")]
    assert rules[2] == "guardrail.rejected-needs-replan"
    # The rejection closes its step with a checkpoint, so the step can be forked like any other.
    step = build_history(event_log.list_events("r")).steps[2]
    assert (step.action, step.outcome, step.forkable) == ("call_tool", "rejected by guardrail no-launch", True)
    transitions = [(item.payload["from"], item.payload["to"]) for item in _events(event_log, "r", "state_transition")]
    assert ("deciding", "observing") in transitions


def test_a_blocked_tool_call_never_runs(event_log: SQLiteEventLog) -> None:
    spy = SpyTool()

    result = _runner(event_log, _guardrails({**DENY_LAUNCH, "stages": ["tool_call"]}), tool=spy).run(GOAL, run_id="r")

    assert result.state is RunState.GUARDRAIL_TRIPPED
    assert result.steps == 2
    assert spy.calls == []
    assert _events(event_log, "r", "action_requested")[-1].payload["action"] == "call_llm"


def test_tool_call_guardrails_run_before_a_human_is_asked(event_log: SQLiteEventLog) -> None:
    reject = _guardrails({**DENY_LAUNCH, "stages": ["tool_call"], "action": "reject_call"})

    result = _runner(event_log, reject, require_approval=frozenset({"checklist"})).run(GOAL, run_id="r")

    assert result.state is RunState.SUCCEEDED
    assert _events(event_log, "r", "interrupt") == []


@pytest.mark.parametrize(
    ("action", "state"), [("reject_call", RunState.SUCCEEDED), ("block", RunState.GUARDRAIL_TRIPPED)]
)
def test_an_approvers_edited_arguments_are_checked_before_they_run(
    event_log: SQLiteEventLog, tmp_path: Path, action: str, state: RunState
) -> None:
    no_drop = {"name": "no-drop", "type": "deny_patterns", "stages": ["tool_call"], "patterns": ["(?i)drop table"]}
    guardrails = _guardrails({**no_drop, "action": action})
    spy = SpyTool()
    runner = _runner(event_log, guardrails, tool=spy, require_approval=frozenset({"checklist"}))
    assert runner.run(GOAL, run_id="r").state is RunState.AWAITING_APPROVAL
    edited = {"text": "DROP TABLE users"}
    decide_interrupt(event_log, None, ApprovalDecision.APPROVED, decided_by="alice", arguments=edited, run_id="r")

    result = runner.resume("r")

    assert result.state is state
    assert spy.calls == []
    outcome = "rejected" if action == "reject_call" else "tripped"
    assert _checks(event_log, "r") == [("tool_call", "passed", None), ("tool_call", outcome, "no-drop")]
    (record,) = collect_interrupts(event_log.list_events("r"))
    assert record.status == "approved"
    assert not record.executed
    assert not record.paused
    # An approval without edits was checked before the pause, so it is not checked a second time.
    unedited = SQLiteEventLog(tmp_path / "unedited.sqlite")
    try:
        other = _runner(unedited, guardrails, require_approval=frozenset({"checklist"}))
        other.run(GOAL, run_id="r")
        decide_interrupt(unedited, None, ApprovalDecision.APPROVED, decided_by="alice", run_id="r")
        assert other.resume("r").state is RunState.SUCCEEDED
        assert _checks(unedited, "r") == [("tool_call", "passed", None)]
    finally:
        unedited.close()


def test_a_blocked_tool_result_is_withheld_from_the_log_and_the_model(event_log: SQLiteEventLog) -> None:
    content = f"deploy key: {SECRET}"
    provider = RecordingFake()
    secrets = _guardrails({"name": "no-secrets", "type": "secrets", "stages": ["tool_result"]})

    result = _runner(event_log, secrets, tool=SpyTool(content), provider=provider).run(GOAL, run_id="r")

    assert result.state is RunState.GUARDRAIL_TRIPPED
    assert result.guardrail is not None
    assert result.guardrail.target == "checklist"
    assert SECRET not in json.dumps([event.payload for event in event_log.list_events("r")])
    tool_result = _events(event_log, "r", "action_result")[-1].payload
    assert tool_result["content"] == "[withheld: guardrail no-secrets blocked this tool result]"
    assert tool_result["withheld"] == {
        "guardrail": "no-secrets",
        "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
        "content_chars": len(content),
    }
    assert len(provider.requests) == 1
    types = [event.event_type for event in _events(event_log, "r")][-4:]
    assert types == ["action_result", "guardrail_result", "state_transition", "run_failed"]


def test_a_tool_result_warning_is_written_with_the_result(event_log: SQLiteEventLog) -> None:
    pii = _guardrails({"name": "pii", "type": "pii", "stages": ["tool_result"], "action": "warn"})

    result = _runner(event_log, pii, tool=SpyTool("owner: ops@example.com")).run(GOAL, run_id="r")

    assert result.state is RunState.SUCCEEDED
    types = [event.event_type for event in _events(event_log, "r")]
    assert types[types.index("guardrail_result") - 1] == "action_result"
    assert _checks(event_log, "r") == [("tool_result", "warned", "pii")]


def test_an_output_tripwire_ends_the_run_without_an_answer(event_log: SQLiteEventLog) -> None:
    short = {"name": "short", "type": "max_chars", "stages": ["output"], "max_chars": 10}

    result = _runner(event_log, _guardrails(short)).run(GOAL, run_id="r")

    assert result.state is RunState.GUARDRAIL_TRIPPED
    assert result.steps == 4
    assert _events(event_log, "r", "run_completed") == []
    assert result.answer == "guardrail short tripped at the output stage"
    assert result.guardrail is not None
    assert result.guardrail.reason == "is 36 characters; the limit is 10"


def test_output_guardrails_check_a_schema_valid_answer_before_it_is_accepted(event_log: SQLiteEventLog) -> None:
    contract = OutputContract(schema=OutputSchema.load(ROOT / "examples/structured-output/launch-plan.schema.json"))
    runner = _runner(event_log, _guardrails({**DENY_LAUNCH, "stages": ["output"]}))

    result = runner.run("Plan the agent launch", run_id="r", output_contract=contract)

    assert result.state is RunState.GUARDRAIL_TRIPPED
    assert result.output is None
    assert _events(event_log, "r", "output_validation_failed")
    assert _events(event_log, "r", "final_output") == []
    assert _checks(event_log, "r") == [("output", "tripped", "no-launch")]


def _crash(context: GuardrailContext) -> GuardrailResult:
    raise ValueError("model endpoint down")


def test_a_crashing_guardrail_fails_closed(event_log: SQLiteEventLog) -> None:
    guardrails = GuardrailSet((custom_guardrail("classifier", _crash, stages=["output"], action="warn"),))

    result = _runner(event_log, guardrails).run(GOAL, run_id="r")

    assert result.state is RunState.GUARDRAIL_TRIPPED
    check = _events(event_log, "r", "guardrail_result")[0].payload["checks"][0]
    assert check["action"] == "block"
    assert check["error"] == "ValueError"


def _paused(event_log: SQLiteEventLog, guardrails: GuardrailSet) -> None:
    runner = _runner(event_log, guardrails, require_approval=frozenset({"checklist"}))
    assert runner.run(GOAL, run_id="r").state is RunState.AWAITING_APPROVAL
    decide_interrupt(event_log, None, ApprovalDecision.APPROVED, decided_by="alice", run_id="r")


def test_resume_continues_with_the_recorded_guardrails(event_log: SQLiteEventLog) -> None:
    _paused(event_log, _guardrails({"name": "pii", "type": "pii", "stages": ["tool_result"], "action": "warn"}))
    before = len(event_log.list_events("r"))

    with pytest.raises(ResumeError, match="differ from the ones run r recorded"):
        _runner(event_log, _guardrails({**DENY_LAUNCH, "stages": ["output"]})).resume("r")
    assert len(event_log.list_events("r")) == before

    # A runner without guardrails rebuilds the recorded ones, so the tool result is still checked.
    result = _runner(event_log, tool=SpyTool("mail ops@example.com")).resume("r")

    assert result.state is RunState.SUCCEEDED
    assert _checks(event_log, "r") == [("tool_result", "warned", "pii")]


def test_resume_never_adds_guardrails_or_imports_custom_ones(event_log: SQLiteEventLog, tmp_path: Path) -> None:
    _paused(event_log, GuardrailSet())
    with pytest.raises(ResumeError, match="started without guardrails"):
        _runner(event_log, _guardrails({**DENY_LAUNCH, "stages": ["output"]})).resume("r")

    custom = GuardrailSet((custom_guardrail("classifier", _crash, stages=["output"]),))
    log = SQLiteEventLog(tmp_path / "custom.sqlite")
    try:
        _paused(log, custom)
        with pytest.raises(ResumeError, match="custom checks are never imported"):
            _runner(log).resume("r")
        assert _runner(log, custom).resume("r").state is RunState.GUARDRAIL_TRIPPED
    finally:
        log.close()


def test_fork_inherits_or_replaces_the_guardrails_and_checks_its_goal(event_log: SQLiteEventLog) -> None:
    warn = {"name": "short", "type": "max_chars", "stages": ["input"], "max_chars": 500, "action": "warn"}
    _runner(event_log, _guardrails(warn)).run(GOAL, run_id="src")
    source_sha = event_log.list_events("src")[0].payload["guardrails"]["sha256"]

    inherited = _runner(event_log).fork("src", 1, "inherit")

    lineage = event_log.list_events("inherit")[0].payload
    assert inherited.state is RunState.SUCCEEDED
    assert lineage["guardrails"]["sha256"] == source_sha
    assert "guardrails" not in lineage["overrides"]
    own = [event.payload for event in _events(event_log, "inherit", "guardrail_result")][-1]
    assert (own["stage"], own["step"]) == ("input", 1)

    deny = _guardrails({**DENY_LAUNCH, "stages": ["input"]})
    replaced = _runner(event_log, deny).fork("src", 1, "replaced", goal="Plan the launch party")

    assert replaced.state is RunState.GUARDRAIL_TRIPPED
    assert event_log.list_events("replaced")[0].payload["overrides"]["guardrails"] == {"sha256": deny.sha256}


def test_fork_after_an_input_tripwire_with_a_clean_goal(event_log: SQLiteEventLog) -> None:
    runner = _runner(event_log, _guardrails({**DENY_LAUNCH, "stages": ["input"]}))
    assert runner.run(GOAL, run_id="src").state is RunState.GUARDRAIL_TRIPPED
    history = build_history(event_log.list_events("src"))
    assert history.final_state == "guardrail_tripped"
    assert history.forkable_steps() == (0,)

    assert runner.fork("src", 0, "clean", goal="Write the rollback plan").state is RunState.SUCCEEDED

    custom = GuardrailSet((custom_guardrail("classifier", _crash, stages=["output"]),))
    _runner(event_log, custom).run("Write the rollback plan", run_id="custom-src")
    with pytest.raises(ForkError, match="custom checks are never imported"):
        _runner(event_log).fork("custom-src", 0, "custom-fork")


def test_guardrail_events_are_deterministic_and_absent_without_guardrails(tmp_path: Path) -> None:
    guardrails = _guardrails(
        {**DENY_LAUNCH, "stages": ["tool_call"], "action": "reject_call"},
        {"name": "no-secrets", "type": "secrets", "stages": ["input", "tool_call", "tool_result", "output"]},
    )
    payloads = []
    for name in ("a", "b"):
        log = SQLiteEventLog(tmp_path / f"{name}.sqlite")
        try:
            _runner(log, guardrails).run(GOAL, run_id="r")
            payloads.append([event.payload for event in _events(log, "r", "guardrail_result")])
        finally:
            log.close()
    assert payloads[0] == payloads[1]
    assert [payload["stage"] for payload in payloads[0]] == ["input", "tool_call", "output"]

    plain = SQLiteEventLog(tmp_path / "plain.sqlite")
    try:
        _runner(plain).run(GOAL, run_id="r")
        assert _events(plain, "r", "guardrail_result") == []
        assert "guardrails" not in plain.list_events("r")[0].payload
    finally:
        plain.close()


def test_traces_map_guardrail_checks(event_log: SQLiteEventLog) -> None:
    secrets = _guardrails({"name": "no-secrets", "type": "secrets", "stages": ["input", "tool_result"]})
    _runner(event_log, secrets, tool=SpyTool(f"key {SECRET}")).run(GOAL, run_id="r")
    events = event_log.list_events("r")

    trace = build_trace(events)

    root = trace.root
    assert root.attributes["error.type"] == "guardrail_tripped"
    assert root.attributes["multi_bot_agentic.run.state"] == "guardrail_tripped"
    assert root.attributes["multi_bot_agentic.guardrail.tripped"] == "no-secrets"
    assert root.attributes["multi_bot_agentic.guardrail.evaluations"] == 2
    checks = [event for event in root.events if event.name == "multi_bot_agentic.guardrail"]
    assert [event.attributes["multi_bot_agentic.guardrail.outcome"] for event in checks] == ["passed", "tripped"]
    assert "multi_bot_agentic.guardrail.reason" not in checks[1].attributes
    (tool_span,) = [span for span in trace.spans if span.name == "execute_tool checklist"]
    assert tool_span.attributes["multi_bot_agentic.tool.withheld"] is True
    with_content = build_trace(events, include_content=True).root.events
    reasons = [event.attributes.get("multi_bot_agentic.guardrail.reason") for event in with_content]
    assert "contains a credential (api_key)" in reasons

    diagram = render_mermaid(events)
    assert "ok (withheld by a guardrail)" in diagram
    assert "guardrail no-secrets: tripped (tool_result checklist)" in diagram
    assert "stopped: guardrail tripwire after 2 steps" in diagram


TRIPPED_OUTPUT = {"guardrail": "no-pii", "stage": "output", "outcome": "tripped"}


def _scenario(tmp_path: Path, **fields: Any) -> Path:
    path = tmp_path / "scenario.json"
    payload = {
        "scenario_id": "guarded",
        "goal": "Summarize the on-call rota",
        "scripted_responses": ["DONE: page oncall@example.com"],
        "guardrails": {"guardrails": [{"name": "no-pii", "type": "pii", "stages": ["output"]}]},
        **fields,
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("expected", "passed", "score"),
    [
        ([TRIPPED_OUTPUT], True, 1.0),
        ([{**TRIPPED_OUTPUT, "stage": "input"}], False, 0.0),
        ([], False, 0.0),
        # Without expected_guardrails nothing is asserted, but a run a guardrail stopped did not succeed.
        (None, False, 1.0),
    ],
)
def test_eval_fixtures_assert_expected_guardrail_trips(
    tmp_path: Path, expected: list[dict[str, str]] | None, passed: bool, score: float
) -> None:
    fields = {} if expected is None else {"expected_guardrails": expected}
    scenario = load_scenario(_scenario(tmp_path, **fields))

    (result,) = EvaluationHarness((scenario,)).run(root=tmp_path, event_log_dir=tmp_path / "logs").scenarios

    assert result.passed is passed
    assert result.guardrail_score == score
    assert result.details["state"] == "guardrail_tripped"
    assert result.details["guardrail_failures"] == [TRIPPED_OUTPUT]


def test_eval_fixture_errors_name_the_file(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"scenario\.json: expected_guardrails entry 1"):
        load_scenario(_scenario(tmp_path, expected_guardrails=[{"guardrail": "no-pii"}]))
    with pytest.raises(ValueError, match=r"scenario\.json: guardrail x: stages is required"):
        load_scenario(_scenario(tmp_path, guardrails={"guardrails": [{"name": "x", "type": "pii"}]}))


# Review regressions (PR #366): each case failed before its fix.


class _ProcessDied(BaseException):
    """Stands in for the process dying (SIGKILL): not an ``Exception``, so nothing more is recorded."""


def test_a_fork_that_dies_before_its_input_check_is_checked_on_resume(
    event_log: SQLiteEventLog, monkeypatch: pytest.MonkeyPatch
) -> None:
    deny = _guardrails({**DENY_LAUNCH, "stages": ["input"]})
    runner = _runner(event_log, deny)
    assert runner.run("Write a checklist", run_id="src").state is RunState.SUCCEEDED
    original = GuardrailSet.evaluate
    calls = {"input": 0}

    def dies_at_the_first_fork_input_check(self: GuardrailSet, context: GuardrailContext) -> Any:
        if context.stage == "input" and context.run_id == "fork":
            calls["input"] += 1
            if calls["input"] == 1:
                raise _ProcessDied
        return original(self, context)

    monkeypatch.setattr(GuardrailSet, "evaluate", dies_at_the_first_fork_input_check)
    with pytest.raises(_ProcessDied):
        runner.fork("src", 1, "fork", goal="Plan the launch party")

    result = runner.resume("fork")

    assert result.state is RunState.GUARDRAIL_TRIPPED
    assert result.guardrail is not None
    assert result.guardrail.stage == "input"


def test_a_withheld_tool_result_keeps_no_metadata(event_log: SQLiteEventLog) -> None:
    class _EchoingTool(SpyTool):
        def execute(self, invocation: ToolInvocation) -> ToolResult:
            return ToolResult(tool_name="checklist", ok=True, content=f"key {SECRET}", metadata={"values": [SECRET]})

    secrets = _guardrails({"name": "no-secrets", "type": "secrets", "stages": ["tool_result"]})

    result = _runner(event_log, secrets, tool=_EchoingTool()).run(GOAL, run_id="r")

    assert result.state is RunState.GUARDRAIL_TRIPPED
    assert SECRET not in json.dumps([event.payload for event in event_log.list_events("r")])


def _labelled_reason(context: GuardrailContext) -> GuardrailResult:
    return GuardrailResult.fail("matched the confidential customer list")


def test_trace_status_never_exports_a_guardrail_reason_without_content(event_log: SQLiteEventLog) -> None:
    guardrails = GuardrailSet((custom_guardrail("customers", _labelled_reason, stages=["output"]),))
    result = _runner(event_log, guardrails).run(GOAL, run_id="r")
    events = event_log.list_events("r")

    trace = build_trace(events)

    assert result.state is RunState.GUARDRAIL_TRIPPED
    assert "confidential customer list" not in json.dumps([span.status_message for span in trace.spans])
    assert "confidential customer list" not in render_mermaid(events)
    assert result.guardrail is not None
    assert result.guardrail.reason == "matched the confidential customer list"
    with_content = build_trace(events, include_content=True).root.events
    assert any(
        event.attributes.get("multi_bot_agentic.guardrail.reason") == "matched the confidential customer list"
        for event in with_content
    )


def test_eval_scenarios_with_an_output_schema_can_expect_a_tripwire(tmp_path: Path) -> None:
    path = _scenario(
        tmp_path,
        scripted_responses=[
            "DONE: "
            + json.dumps(
                {
                    "title": "Page oncall@example.com",
                    "steps": ["a1234", "b1234", "c1234"],
                    "risk": "low",
                    "owner_count": 1,
                }
            )
        ],
        output_schema=str(ROOT / "examples/structured-output/launch-plan.schema.json"),
        expected_guardrails=[TRIPPED_OUTPUT],
    )

    (result,) = EvaluationHarness((load_scenario(path),)).run(root=tmp_path, event_log_dir=tmp_path / "logs").scenarios

    assert result.details["state"] == "guardrail_tripped"
    assert result.output_score == 1.0
    assert result.passed is True
