"""Tests for the memory tools: arguments, namespace scopes, provenance, and recorded reads for forks."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from multi_bot_agentic.event_log import EventRecord
from multi_bot_agentic.memory import (
    MemoryCallContext,
    MemoryScope,
    MemoryScopeError,
    MemoryStore,
    MemoryToolkit,
    RecordedReads,
    hit_texts,
)
from multi_bot_agentic.memory.tools import request_key
from multi_bot_agentic.models import EventType, ToolInvocation
from multi_bot_agentic.safety import SafetyPolicy

RUN = MemoryCallContext(run_id="run-1", step=2, bot="writer", event_seq=7)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[MemoryStore]:
    memory = MemoryStore(tmp_path / "memory.sqlite")
    try:
        yield memory
    finally:
        memory.close()


def _call(toolkit: MemoryToolkit, tool: str, payload: Any, context: MemoryCallContext = RUN) -> Any:
    arguments = payload if isinstance(payload, dict) else {"text": payload}
    return toolkit.call(tool, arguments, context)


def test_plain_text_and_json_payloads_map_onto_the_tool_arguments(store: MemoryStore) -> None:
    toolkit = MemoryToolkit(store)
    put = _call(toolkit, "memory_put", "The user prefers dark mode")
    assert put.result.ok
    assert put.event_type is EventType.MEMORY_WRITE
    assert put.event["status"] == "created"
    assert put.event["namespace"] == "default"
    keyed = _call(toolkit, "memory_put", '{"key": "theme", "text": "Dark mode", "metadata": {"source": "chat"}}')
    assert (keyed.event["key"], keyed.event["metadata"]) == ("theme", {"source": "chat"})

    found = _call(toolkit, "memory_search", "dark mode")
    assert found.event_type is EventType.MEMORY_READ
    assert found.event["request"] == {"namespace": "default", "query": "dark mode", "limit": 5}
    assert found.event["source"] == "live"
    assert len(found.event["hits"]) == 2
    assert found.result.metadata["memory"] == {
        "op": "search",
        "namespace": "default",
        "status": "ok",
        "source": "live",
        "hits": 2,
    }
    assert sorted(hit_texts(found.result.content)) == ["Dark mode", "The user prefers dark mode"]

    got = _call(toolkit, "memory_get", "theme")
    assert hit_texts(got.result.content) == ["Dark mode"]
    assert _call(toolkit, "memory_get", "missing").result.content == "memory_get default#missing: no such memory."

    deleted = _call(toolkit, "memory_delete", "theme")
    assert (deleted.event["status"], deleted.event["version"]) == ("deleted", 2)
    missing = _call(toolkit, "memory_delete", "theme")
    assert (missing.result.ok, missing.event["status"]) == (True, "missing")


def test_writes_record_their_provenance(store: MemoryStore) -> None:
    _call(MemoryToolkit(store), "memory_put", '{"key": "k", "text": "fact"}')
    item = store.get("default", "k")
    assert item is not None
    assert item.provenance.to_dict() == {"source": "run", "run_id": "run-1", "step": 2, "bot": "writer", "event_seq": 7}


@pytest.mark.parametrize(
    ("tool", "payload", "message"),
    [
        ("memory_put", '{"text": "x", "ttl": 5}', "unknown argument(s): ttl"),
        ("memory_put", '{"text": 5}', "argument text must be a non-empty string"),
        ("memory_put", '{"key": "k"}', "missing required argument(s): text"),
        ("memory_put", '{"text": "x", "ttl_seconds": "5"}', "argument ttl_seconds must be an integer"),
        ("memory_put", '{"text": "x", "metadata": [1]}', "argument metadata must be a JSON object"),
        ("memory_search", '{"query": "x", "limit": 50}', "limit must be an integer from 1 to 20"),
        ("memory_search", "{not json", "arguments look like JSON but are invalid"),
        ("memory_get", '{"key": "bad key"}', "invalid key"),
        ("memory_get", '{"key": "k", "namespace": "a//b"}', "invalid namespace"),
    ],
)
def test_invalid_calls_fail_without_raising(store: MemoryStore, tool: str, payload: str, message: str) -> None:
    outcome = _call(MemoryToolkit(store), tool, payload)
    assert outcome.result.ok is False
    assert outcome.event["status"] == "invalid"
    assert message in outcome.event["error"]
    assert message in outcome.result.content


def test_scopes_confine_bots_to_their_namespaces(store: MemoryStore) -> None:
    scope = MemoryScope(namespace="agents/{bot}", read=("agents/{bot}", "shared"), write=("agents/{bot}",))
    toolkit = MemoryToolkit(store, scope)
    writer = MemoryCallContext(run_id="r", bot="writer")
    reviewer = MemoryCallContext(run_id="r", bot="reviewer")

    own = _call(toolkit, "memory_put", '{"key": "draft", "text": "Outline ready"}', writer)
    assert own.event["namespace"] == "agents/writer"
    nested = _call(toolkit, "memory_put", '{"key": "n", "text": "x", "namespace": "agents/writer/notes"}', writer)
    assert nested.result.ok

    foreign = _call(
        toolkit, "memory_put", '{"key": "draft", "text": "Overwrite", "namespace": "agents/writer"}', reviewer
    )
    assert (foreign.result.ok, foreign.event["status"]) == (False, "refused")
    assert "outside the write scope (agents/reviewer)" in foreign.event["error"]
    kept = store.get("agents/writer", "draft")
    assert kept is not None
    assert kept.text == "Outline ready"

    peek = _call(toolkit, "memory_search", '{"query": "outline", "namespace": "agents/writer"}', reviewer)
    assert (peek.result.ok, peek.event["status"]) == (False, "refused")
    assert "hits" not in peek.event
    shared_write = _call(toolkit, "memory_put", '{"key": "k", "text": "x", "namespace": "shared"}', writer)
    assert shared_write.event["status"] == "refused"
    assert _call(toolkit, "memory_search", '{"query": "outline"}', writer).event["hits"][0]["key"] == "draft"


def test_run_placeholder_and_glob_patterns(store: MemoryStore) -> None:
    scope = MemoryScope(namespace="runs/{run}", read=("users/*/prefs", "runs/{run}"), write=("runs/{run}",))
    toolkit = MemoryToolkit(store, scope)
    context = MemoryCallContext(run_id="nightly-7", bot=None)
    written = _call(toolkit, "memory_put", "scratch note", context)
    assert written.event["namespace"] == "runs/nightly-7"
    readable = _call(toolkit, "memory_get", '{"key": "k", "namespace": "users/alice/prefs"}', context)
    assert readable.event["status"] == "ok"
    assert (
        _call(toolkit, "memory_get", '{"key": "k", "namespace": "users/alice"}', context).event["status"] == "refused"
    )


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"namespace": "agents/{user}"}, "unknown placeholder"),
        ({"namespace": "agents/*"}, "glob characters"),
        ({"namespace": "a//b"}, "invalid namespace"),
        ({"read": ("ok", "bad pattern")}, "may only use"),
        ({"write": "agents/x"}, "must be a tuple"),
        ({"ttl_seconds": 0}, "positive integer"),
    ],
)
def test_misconfigured_scopes_are_refused(kwargs: dict[str, Any], message: str) -> None:
    with pytest.raises(MemoryScopeError, match=message):
        MemoryScope(**kwargs)


def test_default_ttl_applies_to_bot_writes(store: MemoryStore) -> None:
    toolkit = MemoryToolkit(store, MemoryScope(ttl_seconds=60))
    assert _call(toolkit, "memory_put", "short-lived").event["expires_at"] is not None
    assert _call(toolkit, "memory_put", '{"text": "explicit", "ttl_seconds": 3600}').event["expires_at"] is not None


def test_tool_adapters_specs_and_allowlist(store: MemoryStore) -> None:
    toolkit = MemoryToolkit(store)
    adapters = toolkit.adapters()
    assert sorted(adapters) == ["memory_delete", "memory_get", "memory_put", "memory_search"]
    result = adapters["memory_put"].execute(ToolInvocation("memory_put", {"text": "direct use"}))
    assert result.ok
    item = store.list_items()[0]
    assert item.provenance.source == "api"
    assert [spec.name for spec in toolkit.specs()] == ["memory_search", "memory_get", "memory_put", "memory_delete"]
    assert "query: string (required)" in toolkit.specs()[0].signature()
    assert toolkit.allow(SafetyPolicy(allowed_tools=frozenset({"echo"}))).allowed_tools == frozenset(
        {"echo", "memory_search", "memory_get", "memory_put", "memory_delete"}
    )
    with pytest.raises(ValueError, match="not a memory tool"):
        toolkit.call("echo", {}, RUN)


def _read_event(seq: int, request_key: str, hits: list[dict[str, Any]], status: str = "ok") -> EventRecord:
    payload = {"request_key": request_key, "status": status, "hits": hits}
    return EventRecord("source", seq, "t", EventType.MEMORY_READ.value, "acting", payload)


def test_recorded_reads_are_reused_in_order_until_the_fork_writes(store: MemoryStore) -> None:
    toolkit = MemoryToolkit(store)
    live = _call(toolkit, "memory_search", "anything")
    key = live.event["request_key"]
    recorded = RecordedReads(
        "source",
        [
            _read_event(5, key, [{"namespace": "default", "key": "a", "version": 1, "text": "first"}]),
            _read_event(6, "other", []),
            _read_event(7, key, [], status="refused"),
            _read_event(9, key, [{"namespace": "default", "key": "b", "version": 2, "text": "second"}]),
        ],
    )
    assert len(recorded) == 3

    first = toolkit.call("memory_search", {"text": "anything"}, RUN, recorded=recorded)
    assert (first.event["source"], first.event["recorded_from"]) == ("recorded", {"run_id": "source", "seq": 5})
    assert hit_texts(first.result.content) == ["first"]
    assert first.result.content == 'memory_search: 1 memory in default for "anything":\n- [default#a v1] first'

    toolkit.call("memory_put", {"text": "unchanged twice"}, RUN, recorded=recorded)
    unchanged = toolkit.call("memory_put", {"text": "unchanged twice"}, RUN, recorded=recorded)
    assert unchanged.event["status"] == "unchanged"
    assert len(recorded) == 2  # the first put changed "default": later reads there see the live store
    after_write = toolkit.call("memory_search", {"text": "anything"}, RUN, recorded=recorded)
    assert after_write.event["source"] == "live"


def test_recorded_reads_survive_unchanged_writes(store: MemoryStore) -> None:
    toolkit = MemoryToolkit(store)
    toolkit.call("memory_put", {"text": "already stored"}, RUN)
    key = _call(toolkit, "memory_search", "stored").event["request_key"]
    recorded = RecordedReads("source", [_read_event(3, key, [])])
    assert toolkit.call("memory_put", {"text": "already stored"}, RUN, recorded=recorded).event["status"] == "unchanged"
    assert toolkit.call("memory_search", {"text": "stored"}, RUN, recorded=recorded).event["source"] == "recorded"


# Review round 1 (PR #365): identities in placeholders, and recorded-read invalidation.


@pytest.mark.parametrize(
    "run_id", ["nightly-20261206-0001", "1733500000", "nightly 2026/12/06", "writer/a", "x" * 65, "x--abc"]
)
def test_unsafe_placeholder_ids_get_stable_distinct_namespaces(store: MemoryStore, run_id: str) -> None:
    import re

    toolkit = MemoryToolkit(store, MemoryScope(namespace="runs/{run}", read=("runs/{run}",), write=("runs/{run}",)))
    first = _call(toolkit, "memory_put", "scratch note", MemoryCallContext(run_id=run_id))
    assert first.event["status"] == "created"
    assert re.fullmatch(r"runs/x--[a-p]{24}", first.event["namespace"])
    again = _call(toolkit, "memory_search", "scratch", MemoryCallContext(run_id=run_id))
    assert (again.event["namespace"], len(again.event["hits"])) == (first.event["namespace"], 1)
    plain = _call(toolkit, "memory_put", "note", MemoryCallContext(run_id="writer-a"))
    assert plain.event["namespace"] == "runs/writer-a"
    assert plain.event["namespace"] != first.event["namespace"]


def test_a_ttl_refresh_invalidates_recorded_reads(store: MemoryStore) -> None:
    toolkit = MemoryToolkit(store)
    toolkit.call("memory_put", {"text": "kept fact"}, RUN)
    key = _call(toolkit, "memory_search", "kept").event["request_key"]
    recorded = RecordedReads("source", [_read_event(3, key, [])])
    payload = {"text": '{"text": "kept fact", "ttl_seconds": 60}'}
    refreshed = toolkit.call("memory_put", payload, RUN, recorded=recorded)
    assert refreshed.event["status"] == "unchanged"
    assert toolkit.call("memory_search", {"text": "kept"}, RUN, recorded=recorded).event["source"] == "live"


def test_a_delete_of_a_missing_key_invalidates_recorded_reads(store: MemoryStore) -> None:
    toolkit = MemoryToolkit(store)
    key = _call(toolkit, "memory_get", "gone").event["request_key"]
    old_hit = {"namespace": "default", "key": "gone", "version": 1, "text": "old"}
    recorded = RecordedReads("source", [_read_event(3, key, [old_hit])])
    assert toolkit.call("memory_delete", {"text": "gone"}, RUN, recorded=recorded).event["status"] == "missing"
    after = toolkit.call("memory_get", {"text": "gone"}, RUN, recorded=recorded)
    assert (after.event["source"], after.event["hits"]) == ("live", [])


# Review round 2 (PR #365).


def test_recorded_store_errors_are_replayed_in_forks(store: MemoryStore, monkeypatch: pytest.MonkeyPatch) -> None:
    import sqlite3

    toolkit = MemoryToolkit(store)

    def locked(*args: object, **kwargs: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "search", locked)
    failed = _call(toolkit, "memory_search", "anything")
    monkeypatch.undo()
    assert (failed.result.ok, failed.event["status"]) == (False, "error")
    assert failed.event["request"] == {"namespace": "default", "query": "anything", "limit": 5}
    event = EventRecord("source", 4, "t", EventType.MEMORY_READ.value, "acting", failed.event)
    replayed = toolkit.call("memory_search", {"text": "anything"}, RUN, recorded=RecordedReads("source", [event]))
    assert (replayed.result.ok, replayed.event["status"], replayed.event["source"]) == (False, "error", "recorded")
    assert replayed.result.content == failed.result.content


def test_direct_calls_keep_argument_types(store: MemoryStore) -> None:
    outcome = MemoryToolkit(store).call("memory_put", {"text": 5}, RUN)
    assert (outcome.result.ok, outcome.event["error"]) == (False, "argument text must be a non-empty string")
    assert store.list_items() == []


# Post-merge review of PR #365: scope templates, and what forks may reuse.


@pytest.mark.parametrize(
    "kwargs",
    [{"namespace": "agents/{bot}-{run}"}, {"read": ("teams/{bot}{run}",)}, {"write": ("a/x{run}_{bot}/notes",)}],
)
def test_one_placeholder_per_namespace_segment(kwargs: dict[str, Any]) -> None:
    with pytest.raises(MemoryScopeError, match="one placeholder per segment"):
        MemoryScope(**kwargs)
    MemoryScope(namespace="agents/{bot}/{run}", read=("agents/{bot}/*",), write=("runs/r-{run}",))


def test_a_scope_pattern_with_a_trailing_newline_is_refused() -> None:
    with pytest.raises(MemoryScopeError, match="may only use"):
        MemoryScope(read=("team\n",))


def test_every_successful_put_invalidates_recorded_reads(store: MemoryStore) -> None:
    toolkit = MemoryToolkit(store)
    key = _call(toolkit, "memory_get", "k").event["request_key"]
    recorded = RecordedReads("source", [_read_event(3, key, [])])  # the source saw no such memory
    store.put("default", "k", "added later by a human")
    put = toolkit.call("memory_put", {"text": '{"key": "k", "text": "added later by a human"}'}, RUN, recorded=recorded)
    assert put.event["status"] == "unchanged"
    after = toolkit.call("memory_get", {"text": "k"}, RUN, recorded=recorded)
    assert (after.event["source"], len(after.event["hits"])) == ("live", 1)


def test_recorded_reads_respect_the_current_result_limit(tmp_path: Path) -> None:
    from multi_bot_agentic.memory import MemoryLimits

    with MemoryStore(tmp_path / "small.sqlite", limits=MemoryLimits(max_results=2)) as small:
        toolkit = MemoryToolkit(small)
        request = {"text": '{"query": "anything", "limit": 5}'}
        key = request_key("memory_search", {"namespace": "default", "query": "anything", "limit": 5})
        hits = [{"namespace": "default", "key": f"k{n}", "version": 1, "text": "x"} for n in range(5)]
        outcome = toolkit.call(
            "memory_search", request, RUN, recorded=RecordedReads("source", [_read_event(3, key, hits)])
        )
        assert (outcome.result.ok, outcome.event["status"]) == (False, "invalid")


def test_a_withheld_recorded_read_is_reread_live_and_says_so(store: MemoryStore) -> None:
    toolkit = MemoryToolkit(store)
    key = _call(toolkit, "memory_search", "deploy").event["request_key"]
    withheld = {"guardrail": "no-secrets", "content_sha256": "0" * 64, "content_chars": 10}
    event = EventRecord(
        "source",
        7,
        "t",
        EventType.MEMORY_READ.value,
        "acting",
        {"request_key": key, "status": "ok", "withheld": withheld},
    )
    store.put("default", "runbook", "the deploy runbook, cleaned up")
    outcome = toolkit.call("memory_search", {"text": "deploy"}, RUN, recorded=RecordedReads("source", [event]))
    assert (outcome.event["source"], len(outcome.event["hits"])) == ("live", 1)
    assert outcome.event["withheld_in_source"] == {"run_id": "source", "seq": 7, "guardrail": "no-secrets"}
