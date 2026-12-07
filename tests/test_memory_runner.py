"""Runner integration of long-term memory: recall across runs, provenance, scopes, forks, and resume."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from multi_bot_agentic.approval import ApprovalDecision, decide_interrupt
from multi_bot_agentic.bots import BotSpec
from multi_bot_agentic.event_log import EventRecord, SQLiteEventLog
from multi_bot_agentic.guardrails import GuardrailSet
from multi_bot_agentic.llm.fake import FakeLLMAdapter
from multi_bot_agentic.memory import MemoryScope, MemoryStore, MemoryToolkit, Provenance
from multi_bot_agentic.memory.tools import memory_summary
from multi_bot_agentic.models import EventType, RunState
from multi_bot_agentic.runner import AgentRunner, build_default_tools
from multi_bot_agentic.safety import SafetyPolicy
from multi_bot_agentic.tools.echo import EchoTool
from multi_bot_agentic.tracing import build_trace, render_mermaid

FACT = "Remember: the user prefers concise answers as Markdown tables"
QUESTION = "How does the user like answers formatted?"


@pytest.fixture
def event_log(tmp_path: Path) -> Iterator[SQLiteEventLog]:
    log = SQLiteEventLog(tmp_path / "runs.sqlite")
    try:
        yield log
    finally:
        log.close()


@pytest.fixture
def store(tmp_path: Path) -> Iterator[MemoryStore]:
    memory = MemoryStore(tmp_path / "memory.sqlite")
    try:
        yield memory
    finally:
        memory.close()


def _runner(
    event_log: SQLiteEventLog,
    store: MemoryStore,
    tool: str,
    *,
    scope: MemoryScope | None = None,
    policy: SafetyPolicy | None = None,
    **kwargs: Any,
) -> AgentRunner:
    toolkit = MemoryToolkit(store, scope)
    return AgentRunner(
        provider=FakeLLMAdapter(tool_name=tool),
        event_log=event_log,
        tools=build_default_tools(root=Path.cwd()),
        safety_policy=toolkit.allow(policy or SafetyPolicy(max_steps=6)),
        memory=toolkit,
        **kwargs,
    )


def _memory_events(events: list[EventRecord]) -> list[EventRecord]:
    return [event for event in events if event.event_type in {"memory_read", "memory_write"}]


def _requested_before(events: list[EventRecord], memory_event: EventRecord) -> EventRecord:
    """Return the ``action_requested`` event of the tool call a memory event recorded."""

    return [event for event in events if event.event_type == "action_requested" and event.seq < memory_event.seq][-1]


def test_run_two_recalls_a_fact_stored_by_run_one(event_log: SQLiteEventLog, store: MemoryStore) -> None:
    first = _runner(event_log, store, "memory_put").run(FACT, run_id="run-1")
    assert first.state is RunState.SUCCEEDED
    assert first.answer.startswith("Stored memory default#m-")

    events = event_log.list_events("run-1")
    assert events[0].payload["memory"] == {
        "store": str(store.path),
        "search": store.search_mode,
        "namespace": "default",
        "read": ["*"],
        "write": ["*"],
        "ttl_seconds": None,
    }
    (write,) = _memory_events(events)
    requested = _requested_before(events, write)
    result = next(event for event in events if event.seq == write.seq + 1)
    assert result.event_type == "action_result"
    assert result.payload["metadata"]["memory"]["status"] == "created"
    assert (write.payload["status"], write.payload["text"], write.payload["step"]) == ("created", FACT, 2)
    (item,) = store.list_items()
    assert item.provenance == Provenance("run", run_id="run-1", step=2, bot=None, event_seq=requested.seq)

    second = _runner(event_log, store, "memory_search").run(QUESTION, run_id="run-2")
    assert second.state is RunState.SUCCEEDED
    assert second.answer == f"recalled from memory: {FACT}"
    (read,) = _memory_events(event_log.list_events("run-2"))
    assert read.event_type == "memory_read"
    assert (read.payload["source"], read.payload["request"]["query"]) == ("live", QUESTION)
    assert [hit["provenance"]["run_id"] for hit in read.payload["hits"]] == ["run-1"]


def test_guardrails_check_memory_tool_results(event_log: SQLiteEventLog, store: MemoryStore) -> None:
    store.put("default", "format", FACT)
    guardrails = GuardrailSet.from_config(
        {
            "guardrails": [
                {
                    "name": "no-table-preferences",
                    "type": "deny_patterns",
                    "patterns": ["Markdown tables"],
                    "stages": ["tool_result"],
                }
            ]
        }
    )
    runner = _runner(
        event_log,
        store,
        "memory_search",
        policy=SafetyPolicy(max_steps=6, guardrails=guardrails),
    )

    result = runner.run(QUESTION, run_id="guarded-memory")

    assert result.state is RunState.GUARDRAIL_TRIPPED
    events = event_log.list_events("guarded-memory")
    assert [event.event_type for event in events[-5:]] == [
        "memory_read",
        "action_result",
        "guardrail_result",
        "state_transition",
        "run_failed",
    ]
    tool_result = events[-4].payload
    assert tool_result["content"] == "[withheld: guardrail no-table-preferences blocked this tool result]"
    assert tool_result["withheld"]["guardrail"] == "no-table-preferences"
    assert events[-3].payload["stage"] == "tool_result"
    assert events[-3].payload["outcome"] == "tripped"


def test_runs_without_memory_record_nothing_new(event_log: SQLiteEventLog) -> None:
    runner = AgentRunner(
        provider=FakeLLMAdapter(),
        event_log=event_log,
        tools=build_default_tools(root=Path.cwd()),
        safety_policy=SafetyPolicy(max_steps=5),
    )
    result = runner.run("Create a launch checklist", run_id="plain")
    events = event_log.list_events("plain")
    assert result.answer == "synthesized plan from 3 observations"
    assert "memory" not in events[0].payload
    assert _memory_events(events) == []


def test_fork_reuses_recorded_reads_after_the_store_changes(event_log: SQLiteEventLog, store: MemoryStore) -> None:
    _runner(event_log, store, "memory_put").run(FACT, run_id="run-1")
    original = _runner(event_log, store, "memory_search").run(QUESTION, run_id="run-2")
    (recorded,) = _memory_events(event_log.list_events("run-2"))
    (item,) = store.list_items()
    store.put("default", item.key, "The user now prefers long prose", provenance=Provenance("cli", by="ops"))
    store.put("default", "unrelated", "Formatted answers are nice")

    for step, fork_id in ((0, "fork-0"), (1, "fork-1")):
        fork = _runner(event_log, store, "memory_search").fork("run-2", step, fork_id)
        assert fork.answer == original.answer
        own = [event for event in _memory_events(event_log.list_events(fork_id)) if event.payload.get("source")]
        reused = own[-1]
        assert reused.payload["source"] == "recorded"
        assert reused.payload["recorded_from"] == {"run_id": "run-2", "seq": recorded.seq}
        assert reused.payload["hits"] == recorded.payload["hits"]

    live = _runner(event_log, store, "memory_search").run(QUESTION, run_id="run-3")
    assert live.answer != original.answer  # a new run sees the changed store


def test_fork_after_the_read_inherits_it(event_log: SQLiteEventLog, store: MemoryStore) -> None:
    _runner(event_log, store, "memory_put").run(FACT, run_id="run-1")
    original = _runner(event_log, store, "memory_search").run(QUESTION, run_id="run-2")
    for item in store.list_items():
        store.delete(item.namespace, item.key, purge=True)

    fork = _runner(event_log, store, "memory_search").fork("run-2", 2, "fork-2")
    assert fork.answer == original.answer
    events = event_log.list_events("fork-2")
    inherited = events[0].payload["inherited_events"]
    assert [event.payload["source"] for event in _memory_events(events)] == ["live"]
    assert all(event.seq <= 1 + inherited for event in _memory_events(events))


def test_fork_reads_its_own_writes_live(event_log: SQLiteEventLog, store: MemoryStore) -> None:
    _runner(event_log, store, "memory_put").run(FACT, run_id="run-1")
    store.delete("default", store.list_items()[0].key)
    fork = _runner(event_log, store, "memory_put").fork("run-1", 0, "fork-put")
    assert fork.answer.startswith("Stored memory default#m-")
    (write,) = _memory_events(event_log.list_events("fork-put"))
    assert (write.payload["status"], write.payload["version"]) == ("created", 3)
    assert store.list_items()[0].provenance.run_id == "fork-put"


def test_resume_reads_the_live_store(event_log: SQLiteEventLog, store: MemoryStore) -> None:
    _runner(event_log, store, "memory_put").run(FACT, run_id="run-1")
    policy = SafetyPolicy(max_steps=6, require_approval=frozenset({"memory_search"}))
    runner = _runner(event_log, store, "memory_search", policy=policy)
    paused = runner.run(QUESTION, run_id="gated")
    assert paused.state is RunState.AWAITING_APPROVAL
    assert _memory_events(event_log.list_events("gated")) == []

    key = store.list_items()[0].key
    store.put("default", key, "The user now prefers formatted bullet answers")
    assert paused.interrupt is not None
    decide_interrupt(event_log, paused.interrupt.interrupt_id, ApprovalDecision.APPROVED, decided_by="alice")
    resumed = runner.resume("gated")

    assert resumed.state is RunState.SUCCEEDED
    assert resumed.answer == "recalled from memory: The user now prefers formatted bullet answers"
    (read,) = _memory_events(event_log.list_events("gated"))
    assert read.payload["source"] == "live"


def test_approved_write_records_the_resumed_call_as_provenance(event_log: SQLiteEventLog, store: MemoryStore) -> None:
    policy = SafetyPolicy(max_steps=6, require_approval=frozenset({"memory_put"}))
    runner = _runner(event_log, store, "memory_put", policy=policy)
    paused = runner.run(FACT, run_id="gated-put")
    assert paused.interrupt is not None
    decide_interrupt(event_log, paused.interrupt.interrupt_id, ApprovalDecision.APPROVED, decided_by="alice")
    runner.resume("gated-put")
    events = event_log.list_events("gated-put")
    (write,) = _memory_events(events)
    requested = _requested_before(events, write)
    assert requested.payload["target"] == "memory_put"
    assert next(event for event in events if event.seq == write.seq + 1).payload["interrupt_id"]
    assert store.list_items()[0].provenance == Provenance("run", run_id="gated-put", step=2, event_seq=requested.seq)


def test_bot_scopes_confine_writes_and_refusals_are_recorded(event_log: SQLiteEventLog, store: MemoryStore) -> None:
    bots = {"writer": BotSpec("writer", "Writer", frozenset({"memory_put", "memory_search"}))}
    scope = MemoryScope(namespace="agents/{bot}", read=("agents/{bot}",), write=("agents/{bot}",))
    runner = _runner(event_log, store, "memory_put", scope=scope, bots=bots, active_bot_id="writer")
    result = runner.run(FACT, run_id="scoped")
    assert result.state is RunState.SUCCEEDED
    (item,) = store.list_items()
    assert (item.namespace, item.provenance.bot) == ("agents/writer", "writer")

    locked = _runner(event_log, store, "memory_put", scope=MemoryScope(write=("archive",)))
    refused = locked.run(FACT, run_id="refused")
    assert refused.answer == "memory_put refused: namespace default is outside the write scope (archive)"
    (write,) = _memory_events(event_log.list_events("refused"))
    assert (write.payload["status"], write.payload["error"]) == (
        "refused",
        "namespace default is outside the write scope (archive)",
    )
    assert len(store.list_items()) == 1


def test_memory_tools_obey_the_allowlist(event_log: SQLiteEventLog, store: MemoryStore) -> None:
    runner = AgentRunner(
        provider=FakeLLMAdapter(tool_name="memory_put"),
        event_log=event_log,
        tools=build_default_tools(root=Path.cwd()),
        safety_policy=SafetyPolicy(max_steps=4),
        memory=MemoryToolkit(store),
    )
    runner.run(FACT, run_id="not-allowed")
    rules = [
        event.payload["rationale"]["rule_id"]
        for event in event_log.list_events("not-allowed")
        if event.event_type == "decision"
    ]
    assert "model.disallowed-tool-request" in rules
    assert store.list_items() == []


def test_memory_tool_names_cannot_shadow_registered_tools(event_log: SQLiteEventLog, store: MemoryStore) -> None:
    with pytest.raises(ValueError, match="memory tool names collide with registered tools: memory_put"):
        AgentRunner(
            provider=FakeLLMAdapter(),
            event_log=event_log,
            tools={"memory_put": EchoTool()},
            safety_policy=SafetyPolicy(),
            memory=MemoryToolkit(store),
        )


def test_memory_calls_appear_in_traces(event_log: SQLiteEventLog, store: MemoryStore) -> None:
    _runner(event_log, store, "memory_put").run(FACT, run_id="run-1")
    _runner(event_log, store, "memory_search").run(QUESTION, run_id="run-2")
    events = event_log.list_events("run-2")

    span = next(span for span in build_trace(events).spans if span.name == "execute_tool memory_search")
    attributes = dict(span.attributes)
    assert attributes["multi_bot_agentic.memory.operation"] == "search"
    assert attributes["multi_bot_agentic.memory.hits"] == 1
    assert attributes["multi_bot_agentic.memory.source"] == "live"
    assert "multi_bot_agentic.memory.namespace" not in attributes
    detailed = next(
        span for span in build_trace(events, include_content=True).spans if span.name == "execute_tool memory_search"
    )
    assert detailed.attributes["multi_bot_agentic.memory.namespace"] == "default"
    assert "ok (search: 1 hit, live)" in render_mermaid(events)

    locked = _runner(event_log, store, "memory_put", scope=MemoryScope(write=("archive",)))
    locked.run(FACT, run_id="refused")
    failed = next(
        span for span in build_trace(event_log.list_events("refused")).spans if span.name == "execute_tool memory_put"
    )
    assert failed.attributes["error.type"] == "memory_refused"
    assert EventType.MEMORY_WRITE.value == "memory_write"


def test_a_forks_memory_summary_shows_its_own_configuration(event_log: SQLiteEventLog, store: MemoryStore) -> None:
    _runner(event_log, store, "memory_put").run(FACT, run_id="run-1")
    scope = MemoryScope(namespace="forks/{run}", write=("forks/{run}",))
    _runner(event_log, store, "memory_put", scope=scope).fork("run-1", 0, "fork-scoped")

    events = event_log.list_events("fork-scoped")
    summary = memory_summary(events, inherited_through_seq=1 + events[0].payload["inherited_events"])
    assert summary is not None
    assert (summary["config"]["namespace"], summary["config"]["write"]) == ("forks/{run}", ["forks/{run}"])
    assert summary["namespaces"] == ["forks/fork-scoped"]
    plain = AgentRunner(
        provider=FakeLLMAdapter(),
        event_log=event_log,
        tools=build_default_tools(root=Path.cwd()),
        safety_policy=SafetyPolicy(max_steps=5),
    ).fork("run-1", 0, "fork-without-memory")
    assert plain.state is RunState.SUCCEEDED
    unscoped = event_log.list_events("fork-without-memory")
    assert memory_summary(unscoped, inherited_through_seq=1 + unscoped[0].payload["inherited_events"]) is None


def test_trace_content_redacts_memory_namespaces_and_keys(event_log: SQLiteEventLog, store: MemoryStore) -> None:
    _runner(event_log, store, "memory_put").run('{"key": "password:hunter2", "text": "rotate it"}', run_id="secret")
    events = event_log.list_events("secret")
    span = next(
        span for span in build_trace(events, include_content=True).spans if span.name == "execute_tool memory_put"
    )
    assert span.attributes["multi_bot_agentic.memory.key"] == "password:[REDACTED]"
    assert "hunter2" not in render_mermaid(events, include_content=True).split("ok (")[1].split(")")[0]


def test_resume_records_a_changed_memory_configuration(event_log: SQLiteEventLog, tmp_path: Path) -> None:
    first_store = MemoryStore(tmp_path / "first.sqlite")
    second_store = MemoryStore(tmp_path / "second.sqlite")
    try:
        policy = SafetyPolicy(max_steps=6, require_approval=frozenset({"memory_search"}))
        paused = _runner(event_log, first_store, "memory_search", policy=policy).run(QUESTION, run_id="moved")
        assert paused.interrupt is not None
        decide_interrupt(event_log, paused.interrupt.interrupt_id, ApprovalDecision.APPROVED, decided_by="alice")
        resumer = _runner(event_log, second_store, "memory_search", policy=policy, scope=MemoryScope(namespace="b"))
        resumer.resume("moved")
        events = event_log.list_events("moved")
        (read,) = _memory_events(events)
        assert (read.payload["config"]["store"], read.payload["config"]["namespace"]) == (str(second_store.path), "b")
        summary = memory_summary(events)
        assert summary is not None
        assert summary["config"]["store"] == str(first_store.path)
        assert [config["store"] for config in summary["configs_used"]] == [str(second_store.path)]
    finally:
        first_store.close()
        second_store.close()


def test_a_memory_read_a_guardrail_blocks_is_withheld_from_its_memory_event(
    event_log: SQLiteEventLog, store: MemoryStore
) -> None:
    import json

    from multi_bot_agentic.guardrails import GuardrailSet

    secret = "sk-proj-" + "a1B2c3D4e5F6g7H8i9J0"
    store.put("default", "deploy", f"The deploy key is {secret}")  # the store's redactor does not know this form
    guardrails = GuardrailSet.from_config(
        {"guardrails": [{"name": "no-secrets", "type": "secrets", "stages": ["tool_result"]}]}
    )
    policy = SafetyPolicy(max_steps=6, guardrails=guardrails)
    result = _runner(event_log, store, "memory_search", policy=policy).run("Which deploy key?", run_id="guarded")

    assert result.state is RunState.GUARDRAIL_TRIPPED
    events = event_log.list_events("guarded")
    assert secret not in json.dumps([event.payload for event in events])
    (read,) = _memory_events(events)
    assert "hits" not in read.payload
    assert read.payload["withheld"]["guardrail"] == "no-secrets"


# Post-merge review of PR #365: guardrails see everything a memory event persists.


def _guarded(entry: dict[str, Any]) -> SafetyPolicy:
    from multi_bot_agentic.guardrails import GuardrailSet

    return SafetyPolicy(max_steps=6, guardrails=GuardrailSet.from_config({"guardrails": [entry]}))


def test_a_secret_in_hit_metadata_trips_the_tool_result_guardrail(
    event_log: SQLiteEventLog, store: MemoryStore
) -> None:
    import json

    secret = "sk-proj-" + "a1B2c3D4e5F6g7H8i9J0"
    store.put("default", "runbook", "The deploy runbook", metadata={"note": secret})
    policy = _guarded({"name": "no-secrets", "type": "secrets", "stages": ["tool_result"]})
    result = _runner(event_log, store, "memory_search", policy=policy).run("Which deploy runbook?", run_id="meta")
    assert result.state is RunState.GUARDRAIL_TRIPPED
    assert secret not in json.dumps([event.payload for event in event_log.list_events("meta")])


def test_a_blocked_failed_memory_call_keeps_no_error_text(event_log: SQLiteEventLog, store: MemoryStore) -> None:
    import json

    entry = {"name": "no-scope-talk", "type": "deny_patterns", "patterns": ["outside the write scope"]}
    policy = _guarded(entry | {"stages": ["tool_result"]})
    runner = _runner(event_log, store, "memory_put", policy=policy, scope=MemoryScope(write=("archive",)))
    assert runner.run(FACT, run_id="blocked").state is RunState.GUARDRAIL_TRIPPED
    (write,) = _memory_events(event_log.list_events("blocked"))
    assert "error" not in write.payload
    assert "outside the write scope" not in json.dumps(write.payload)
