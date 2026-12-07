"""Tests for the long-term memory store: CRUD, history, TTLs, search ranking, limits, and redaction."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from multi_bot_agentic.memory import (
    SEARCH_FTS5,
    SEARCH_LIKE,
    MemoryLimits,
    MemoryStore,
    MemoryStoreError,
    Provenance,
    derive_key,
    fts5_available,
    query_words,
)

START = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
needs_fts5 = pytest.mark.skipif(not fts5_available(), reason="this SQLite build has no FTS5")


class Clock:
    """A settable clock for TTL tests."""

    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture(params=["auto", "like"])
def store(request: pytest.FixtureRequest, tmp_path: Path, clock: Clock) -> Iterator[MemoryStore]:
    """A store with FTS5 when available, and one forced onto the LIKE fallback."""

    memory = MemoryStore(tmp_path / "memory.sqlite", clock=clock, use_fts=None if request.param == "auto" else False)
    try:
        yield memory
    finally:
        memory.close()


def test_put_get_update_and_history(store: MemoryStore, clock: Clock) -> None:
    writer = Provenance("run", run_id="run-1", step=2, bot="writer", event_seq=9)
    created = store.put("users/alice", "format", "Prefers Markdown tables", metadata={"tag": "ui"}, provenance=writer)
    assert (created.status, created.item.version) == ("created", 1)
    assert created.item.provenance == writer

    clock.advance(5)
    same = store.put("users/alice", "format", "Prefers Markdown tables", metadata={"tag": "ui"})
    assert (same.status, same.item.version) == ("unchanged", 1)
    assert same.item.provenance == writer  # the content still comes from run-1

    clock.advance(5)
    updated = store.put("users/alice", "format", "Prefers bullet lists", provenance=Provenance("cli", by="ops"))
    assert (updated.status, updated.item.version) == ("updated", 2)
    item = store.get("users/alice", "format")
    assert item is not None
    assert item.text == "Prefers bullet lists"
    assert item.created_at < item.updated_at
    assert item.provenance.to_dict() == {"source": "cli", "by": "ops"}

    history = store.history("users/alice", "format")
    assert [(entry.version, entry.op, entry.text) for entry in history] == [
        (1, "put", "Prefers Markdown tables"),
        (2, "put", "Prefers bullet lists"),
    ]
    assert history[0].provenance.run_id == "run-1"


def test_delete_records_history_and_versions_continue(store: MemoryStore) -> None:
    store.put("team", "release", "Ship on Fridays")
    deleted = store.delete("team", "release", provenance=Provenance("cli", by="ops"))
    assert (deleted.deleted, deleted.version) == (True, 2)
    assert store.get("team", "release") is None
    assert store.delete("team", "release").deleted is False

    again = store.put("team", "release", "Ship on Tuesdays")
    assert (again.status, again.item.version) == ("created", 3)
    assert [entry.op for entry in store.history("team", "release")] == ["put", "delete", "put"]


def test_purge_erases_the_history(store: MemoryStore) -> None:
    store.put("team", "release", "Ship on Fridays")
    store.put("team", "release", "Ship on Tuesdays")
    result = store.delete("team", "release", purge=True)
    assert (result.deleted, result.purged) == (True, 2)
    assert store.history("team", "release") == []
    assert store.search("team", "ship") == []


def test_ttl_expiry_prune_and_refresh(store: MemoryStore, clock: Clock) -> None:
    store.put("session", "token-hint", "Use the staging cluster", ttl_seconds=60)
    store.put("session", "keep", "Never expires")
    clock.advance(30)
    refreshed = store.put("session", "token-hint", "Use the staging cluster", ttl_seconds=60)
    assert refreshed.status == "unchanged"
    assert refreshed.item.expires_at == (START + timedelta(seconds=90)).isoformat(timespec="microseconds")

    clock.advance(59)
    assert store.get("session", "token-hint") is not None
    clock.advance(2)
    assert store.get("session", "token-hint") is None
    assert store.get("session", "token-hint", include_expired=True) is not None
    assert store.search("session", "staging cluster") == []
    assert [item.key for item in store.list_items("session")] == ["keep"]

    assert [item.key for item in store.prune(dry_run=True).items] == ["token-hint"]
    assert store.get("session", "token-hint", include_expired=True) is not None
    assert [item.key for item in store.prune().items] == ["token-hint"]
    assert store.get("session", "token-hint", include_expired=True) is None
    assert store.history("session", "token-hint") == []  # retention erases the history too
    assert store.prune().items == []


def test_update_without_ttl_keeps_the_expiry_and_expired_keys_are_recreated(store: MemoryStore, clock: Clock) -> None:
    first = store.put("session", "note", "draft one", ttl_seconds=100)
    second = store.put("session", "note", "draft two")
    assert second.item.expires_at == first.item.expires_at
    clock.advance(101)
    recreated = store.put("session", "note", "draft three")
    assert (recreated.status, recreated.item.version, recreated.item.expires_at) == ("created", 1, None)
    # The expired versions are erased as prune would erase them; prune never sees a key that is live again.
    assert [(entry.version, entry.text) for entry in store.history("session", "note")] == [(1, "draft three")]


def test_deleting_an_expired_key_erases_it_like_prune(store: MemoryStore, clock: Clock) -> None:
    store.put("session", "note", "secret draft", ttl_seconds=10)
    clock.advance(11)
    result = store.delete("session", "note")
    assert (result.deleted, result.version) == (False, None)
    assert store.history("session", "note") == []
    assert store.get("session", "note", include_expired=True) is None


def test_search_is_scoped_ranked_and_deterministic(store: MemoryStore, clock: Clock) -> None:
    store.put("users/alice/prefs", "format", "Alice prefers answers as Markdown tables")
    clock.advance(1)
    store.put("users/alice/prefs", "tone", "Alice prefers a formal tone in answers")
    clock.advance(1)
    store.put("users/bob", "format", "Bob prefers answers as Markdown tables")
    clock.advance(1)
    store.put("users/alice", "editor", "Alice uses vim keybindings")

    hits = store.search("users/alice", "markdown tables answers")
    assert [hit.item.key for hit in hits] == ["format", "tone"]  # bob is outside the prefix
    assert hits[0].score > hits[1].score
    assert [hit.rank for hit in hits] == [1, 2]
    assert [(hit.item.namespace, hit.item.key) for hit in store.search("", "markdown tables")] == [
        ("users/bob", "format"),  # equal relevance: the newest update wins the tie
        ("users/alice/prefs", "format"),
    ]
    again = [(hit.item.namespace, hit.item.key, hit.score) for hit in store.search("", "markdown tables")]
    assert again == [(hit.item.namespace, hit.item.key, hit.score) for hit in store.search("", "markdown tables")]
    assert len(store.search("", "prefers", limit=2)) == 2
    assert store.search("users/carol", "markdown") == []


def test_search_ties_fall_back_to_namespace_and_key(store: MemoryStore) -> None:
    for key in ("b", "a", "c"):
        store.put("tie", key, "identical memory text")
    assert [hit.item.key for hit in store.search("tie", "identical")] == ["a", "b", "c"]


def test_query_words_drop_stopwords_unless_nothing_else_is_left() -> None:
    assert query_words("What does the user PREFER?") == ("user", "prefer")
    assert query_words("what is it") == ("what", "is", "it")
    assert query_words("!!!") == ()


def test_search_refuses_empty_queries_and_bad_limits(store: MemoryStore) -> None:
    with pytest.raises(MemoryStoreError, match="no words"):
        store.search("", "?!")
    with pytest.raises(MemoryStoreError, match="limit"):
        store.search("", "x", limit=0)
    with pytest.raises(MemoryStoreError, match="limit"):
        store.search("", "x", limit=21)


@needs_fts5
def test_fts5_mode_stems_words(tmp_path: Path) -> None:
    with MemoryStore(tmp_path / "memory.sqlite") as memory:
        assert memory.search_mode == SEARCH_FTS5
        memory.put("u", "pref", "The user preferred concise summaries")
        assert [hit.item.key for hit in memory.search("u", "prefers summary")] == ["pref"]


def test_like_fallback_matches_whole_words_and_plurals(tmp_path: Path) -> None:
    with MemoryStore(tmp_path / "memory.sqlite", use_fts=False) as memory:
        assert memory.search_mode == SEARCH_LIKE
        memory.put("u", "pref", "The user prefers tables")
        memory.put("u", "other", "Stable builds only")  # contains "table" only inside a word
        assert [hit.item.key for hit in memory.search("u", "table")] == ["pref"]
        assert [hit.item.key for hit in memory.search("u", "PREFER tables")] == ["pref"]


@needs_fts5
def test_fts_index_is_rebuilt_after_writes_without_fts5(tmp_path: Path) -> None:
    path = tmp_path / "memory.sqlite"
    with MemoryStore(path) as memory:
        memory.put("u", "first", "alpha fact")
    with MemoryStore(path, use_fts=False) as memory:
        memory.put("u", "second", "beta fact")
        memory.delete("u", "first")
    with MemoryStore(path) as memory:
        assert [hit.item.key for hit in memory.search("u", "alpha beta")] == ["second"]


def test_writes_are_redacted_and_sensitive_identifiers_refused(store: MemoryStore) -> None:
    result = store.put(
        "users/alice",
        "contact",
        "Email alice@example.com or call 415-555-0134; key sk-abcdefghijklmnopqrstu",
        metadata={"owner": "bob@example.com", "nested": ["ssn 123-45-6789"], "n": 3},
    )
    assert result.item.text == "Email [EMAIL] or call [PHONE]; key [TOKEN]"
    assert result.item.metadata == {"n": 3, "nested": ["ssn [SSN]"], "owner": "[EMAIL]"}
    assert result.redactions.to_dict() == {"count": 5, "categories": ["email", "phone", "ssn", "token"]}
    assert store.history("users/alice", "contact")[0].text == result.item.text
    with pytest.raises(MemoryStoreError, match="personal data"):
        store.put("users/alice", "415-555-0134", "x")
    with pytest.raises(MemoryStoreError, match="personal data"):
        store.put("users/555-123-4567", "k", "x")
    assert store.list_items() == [result.item]


@pytest.mark.parametrize(
    ("namespace", "key", "message"),
    [
        ("", "k", "invalid namespace"),
        ("a//b", "k", "invalid namespace"),
        ("/".join(["x"] * 9), "k", "invalid namespace"),
        ("with space", "k", "invalid namespace"),
        ("ok", "", "invalid key"),
        ("ok", "a/b", "invalid key"),
        ("ok", "x" * 129, "invalid key"),
    ],
)
def test_invalid_namespaces_and_keys_are_refused(store: MemoryStore, namespace: str, key: str, message: str) -> None:
    with pytest.raises(MemoryStoreError, match=message):
        store.put(namespace, key, "text")


def test_limits_are_enforced(tmp_path: Path) -> None:
    limits = MemoryLimits(max_text_chars=20, max_metadata_bytes=20, max_items_per_namespace=2, max_ttl_seconds=60)
    with MemoryStore(tmp_path / "memory.sqlite", limits=limits) as memory:
        with pytest.raises(MemoryStoreError, match="the limit is 20"):
            memory.put("n", "k", "x" * 21)
        with pytest.raises(MemoryStoreError, match="metadata is"):
            memory.put("n", "k", "x", metadata={"long": "y" * 30})
        with pytest.raises(MemoryStoreError, match="metadata must be a JSON object"):
            memory.put("n", "k", "x", metadata=["not", "an", "object"])  # type: ignore[arg-type]
        with pytest.raises(MemoryStoreError, match="ttl_seconds"):
            memory.put("n", "k", "x", ttl_seconds=61)
        with pytest.raises(MemoryStoreError, match="ttl_seconds"):
            memory.put("n", "k", "x", ttl_seconds=0)
        with pytest.raises(MemoryStoreError, match="non-empty"):
            memory.put("n", "k", "   ")
        memory.put("n", "one", "1")
        memory.put("n", "two", "2")
        with pytest.raises(MemoryStoreError, match="already holds 2 items"):
            memory.put("n", "three", "3")
        assert memory.put("n", "two", "2 again").status == "updated"  # updates are not new items
        assert memory.put("other", "three", "3").status == "created"
    with pytest.raises(ValueError, match="max_results"):
        MemoryLimits(max_results=0)


def test_derived_keys_are_stable(store: MemoryStore) -> None:
    first = store.put("notes", None, "  Remember the launch date  ")
    assert first.item.key == derive_key("Remember the launch date")
    assert store.put("notes", None, "Remember the launch date").status == "unchanged"


def test_export_import_round_trip_is_all_or_nothing(tmp_path: Path, clock: Clock) -> None:
    with MemoryStore(tmp_path / "source.sqlite", clock=clock) as source:
        source.put("users/alice", "format", "Markdown tables", metadata={"tag": "ui"}, ttl_seconds=3600)
        source.put("users/bob", "format", "Plain text")
        records = source.export_items()
    assert [record["key"] for record in records] == ["format", "format"]

    with MemoryStore(tmp_path / "target.sqlite", clock=clock) as target:
        summary = target.import_items(records, provenance=Provenance("import", by="ops"))
        assert summary.to_dict() == {"created": 2, "updated": 0, "unchanged": 0, "skipped_expired": 0, "redactions": 0}
        item = target.get("users/alice", "format")
        assert item is not None
        assert (item.metadata, item.expires_at, item.provenance.by) == ({"tag": "ui"}, records[0]["expires_at"], "ops")
        assert target.import_items(records).unchanged == 2

        bad = [*records, {"namespace": "users/carol", "key": "k"}]
        with pytest.raises(MemoryStoreError, match="record 3: text must be a non-empty string"):
            target.import_items(bad)
        expired = {"namespace": "x", "key": "k", "text": "old", "expires_at": "2000-01-01T00:00:00Z"}
        assert target.import_items([expired]).skipped_expired == 1
        assert [item.namespace for item in target.list_items()] == ["users/alice", "users/bob"]


def test_newer_schema_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "memory.sqlite"
    MemoryStore(path).close()
    import sqlite3

    connection = sqlite3.connect(path)
    connection.execute("PRAGMA user_version = 99")
    connection.commit()
    connection.close()
    with pytest.raises(MemoryStoreError, match="schema version 99"):
        MemoryStore(path)


# Review round 1 (PR #365): retention, redaction, isolation, and index consistency.


def test_unrelated_sqlite_files_are_refused_unchanged(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "runs.sqlite"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE events (run_id TEXT)")
    connection.commit()
    connection.close()
    with pytest.raises(MemoryStoreError, match="not a memory store"):
        MemoryStore(path)
    connection = sqlite3.connect(path)
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
    journal = connection.execute("PRAGMA journal_mode").fetchone()[0]
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    connection.close()
    assert (tables, journal, version) == ({"events"}, "delete", 0)


def test_prune_erases_expired_versions_of_deleted_keys(store: MemoryStore, clock: Clock) -> None:
    store.put("session", "note", "temporary secret plan", ttl_seconds=10)
    store.delete("session", "note")
    clock.advance(11)
    store.prune()
    assert [entry.text for entry in store.history("session", "note")] == [None]  # only the delete remains


def test_a_refreshed_ttl_also_extends_the_versions_retention(store: MemoryStore, clock: Clock) -> None:
    store.put("session", "note", "keep while in use", ttl_seconds=10)
    clock.advance(5)
    store.put("session", "note", "keep while in use", ttl_seconds=10)
    clock.advance(6)
    store.prune()
    assert [entry.version for entry in store.history("session", "note")] == [1]


@pytest.mark.parametrize("metadata", [{"alice@example.com": "contact"}, {"a": {"sk-abcdefghijklmnopqrstu": 1}}])
def test_metadata_keys_that_look_sensitive_are_refused(store: MemoryStore, metadata: dict[str, object]) -> None:
    with pytest.raises(MemoryStoreError, match="metadata key"):
        store.put("n", "k", "text", metadata=metadata)
    assert store.list_items() == []


def _database_contains(path: Path, needle: str) -> bool:
    import sqlite3

    connection = sqlite3.connect(path)
    try:
        # Virtual tables are skipped: their shadow tables hold the raw data.
        query = "SELECT name FROM sqlite_master WHERE type = 'table' AND sql NOT LIKE 'CREATE VIRTUAL TABLE%'"
        tables = [row[0] for row in connection.execute(query)]
        for table in tables:
            for row in connection.execute(f'SELECT * FROM "{table}"'):
                for value in row:
                    data = value.encode() if isinstance(value, str) else value
                    if isinstance(data, bytes) and needle.encode() in data:
                        return True
        return False
    finally:
        connection.close()


@needs_fts5
def test_purge_and_prune_leave_no_copy_in_the_search_index(tmp_path: Path, clock: Clock) -> None:
    path = tmp_path / "memory.sqlite"
    with MemoryStore(path, clock=clock) as memory:
        memory.put("n", "k", "the zebra codeword")
        memory.put("n", "t", "the quokka codeword", ttl_seconds=5)
        memory.put("n", "keep", "an ordinary memory")
    with MemoryStore(path, clock=clock, use_fts=False) as memory:
        memory.delete("n", "k", purge=True)
        clock.advance(6)
        memory.prune()
    assert not _database_contains(path, "zebra")
    assert not _database_contains(path, "quokka")
    with MemoryStore(path, clock=clock) as memory:
        assert [hit.item.key for hit in memory.search("n", "ordinary")] == ["keep"]


@needs_fts5
def test_writes_without_fts5_reach_fts5_readers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from multi_bot_agentic.memory import store as store_module

    path = tmp_path / "memory.sqlite"
    monkeypatch.setattr(store_module, "fts5_available", lambda: False)
    fallback = MemoryStore(path)
    monkeypatch.undo()
    reader = MemoryStore(path)
    try:
        fallback.put("n", "k", "a quokka was seen")
        assert [hit.item.key for hit in reader.search("n", "quokka")] == ["k"]
        fallback.delete("n", "k", purge=True)
        assert reader.search("n", "quokka") == []
    finally:
        fallback.close()
        reader.close()


def test_namespace_prefixes_are_case_sensitive(store: MemoryStore) -> None:
    store.put("agents/Writer/secret", "k", "private draft notes")
    store.put("agents/writer/notes", "k", "public draft notes")
    assert [hit.item.namespace for hit in store.search("agents/writer", "draft notes")] == ["agents/writer/notes"]
    assert [item.namespace for item in store.list_items("agents/writer")] == ["agents/writer/notes"]
    assert [record["namespace"] for record in store.export_items("agents/writer")] == ["agents/writer/notes"]


def test_derived_keys_that_look_like_numbers_stay_usable(store: MemoryStore, tmp_path: Path) -> None:
    put = store.put("n", None, "fact 1201")
    assert put.item.key == "m-445500249487"
    assert store.get("n", put.item.key) is not None
    assert [entry.version for entry in store.history("n", put.item.key)] == [1]
    with MemoryStore(tmp_path / "copy.sqlite") as copy:
        assert copy.import_items(store.export_items()).created == 1
    assert store.delete("n", put.item.key).deleted is True


def test_import_refuses_an_expiry_beyond_the_ttl_limit(tmp_path: Path, clock: Clock) -> None:
    with MemoryStore(tmp_path / "memory.sqlite", clock=clock, limits=MemoryLimits(max_ttl_seconds=60)) as memory:
        far = (START + timedelta(seconds=120)).isoformat()
        with pytest.raises(MemoryStoreError, match="record 1: expires_at is more than 60 seconds away"):
            memory.import_items([{"namespace": "n", "key": "k", "text": "x", "expires_at": far}])
        assert memory.list_items() == []


def test_import_with_a_null_expiry_clears_the_expiry(store: MemoryStore) -> None:
    store.put("n", "same", "unchanged text", ttl_seconds=60)
    store.put("n", "changed", "old text", ttl_seconds=60)
    records = [
        {"namespace": "n", "key": "same", "text": "unchanged text", "expires_at": None},
        {"namespace": "n", "key": "changed", "text": "new text", "expires_at": None},
    ]
    store.import_items(records)
    assert [item.expires_at for item in store.list_items("n")] == [None, None]


@needs_fts5
def test_a_store_opened_without_fts5_discards_the_index_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from multi_bot_agentic.memory import store as store_module

    path = tmp_path / "memory.sqlite"
    with MemoryStore(path) as memory:
        memory.put("n", "k", "the zebra codeword")
        memory.put("n", "keep", "an ordinary memory")
    monkeypatch.setattr(store_module, "fts5_available", lambda: False)
    with MemoryStore(path) as memory:
        assert memory.search_mode == SEARCH_LIKE
        memory.delete("n", "k", purge=True)
    assert not _database_contains(path, "zebra")
    monkeypatch.undo()
    with MemoryStore(path) as memory:
        assert [hit.item.key for hit in memory.search("n", "ordinary memory")] == ["keep"]


# Post-merge review of PR #365: identifiers, timing, purge counts, updates, and metadata types.


@pytest.mark.parametrize(("namespace", "key"), [("team\n", "k"), ("team", "k\n")])
def test_identifiers_with_a_trailing_newline_are_refused(store: MemoryStore, namespace: str, key: str) -> None:
    with pytest.raises(MemoryStoreError, match="invalid"):
        store.put(namespace, key, "text")
    assert store.list_items() == []


def test_the_ttl_starts_when_the_write_lock_is_held(tmp_path: Path) -> None:
    import sqlite3
    import threading
    import time

    path = tmp_path / "memory.sqlite"
    with MemoryStore(path) as memory:
        locked = threading.Event()

        def hold_the_write_lock() -> None:
            other = sqlite3.connect(path)
            other.execute("BEGIN IMMEDIATE")
            locked.set()
            time.sleep(1.5)
            other.rollback()
            other.close()

        holder = threading.Thread(target=hold_the_write_lock)
        holder.start()
        locked.wait()
        memory.put("n", "k", "short-lived note", ttl_seconds=1)
        holder.join()
        assert memory.get("n", "k") is not None


def test_purging_an_expired_key_counts_the_erased_history(store: MemoryStore, clock: Clock) -> None:
    store.put("n", "k", "expiring note", ttl_seconds=10)
    clock.advance(11)
    result = store.delete("n", "k", purge=True)
    assert (result.deleted, result.purged) == (False, 1)
    assert store.history("n", "k") == []


def test_a_derived_key_can_be_updated_and_reimported(store: MemoryStore) -> None:
    key = store.put("n", None, "fact 1201").item.key
    assert key == "m-445500249487"
    updated = store.put("n", key, "fact 1202, corrected")
    assert (updated.status, updated.item.version) == ("updated", 2)
    record = {"namespace": "n", "key": key, "text": "fact 1203"}
    assert store.import_items([record]).updated == 1
    with pytest.raises(MemoryStoreError, match="personal data"):
        store.put("other", key, "a new key that looks like a phone number")


def test_metadata_changes_of_json_type_are_new_versions(store: MemoryStore) -> None:
    store.put("n", "k", "feature flag", metadata={"enabled": True})
    changed = store.put("n", "k", "feature flag", metadata={"enabled": 1})
    assert changed.status == "updated"
    item = store.get("n", "k")
    assert item is not None
    assert item.metadata == {"enabled": 1} and item.metadata["enabled"] is not True


@pytest.mark.parametrize("metadata", [{"phone": 4155550134}, {"nested": [{"cell": 4155550134}]}])
def test_numeric_metadata_that_looks_sensitive_is_refused(store: MemoryStore, metadata: dict[str, object]) -> None:
    with pytest.raises(MemoryStoreError, match="metadata value"):
        store.put("n", "k", "contact card", metadata=metadata)
    assert store.put("n", "k", "contact card", metadata={"count": 3, "ratio": 0.5, "ok": True}).status == "created"


# Post-merge review of PR #365: erased text in the WAL, and FTS5 / non-FTS5 handles on one store.


def _files_contain(directory: Path, needle: str) -> bool:
    return any(needle.encode() in path.read_bytes() for path in directory.iterdir() if path.is_file())


def test_purge_and_prune_truncate_the_wal(tmp_path: Path, clock: Clock) -> None:
    import sqlite3

    directory = tmp_path / "store"
    path = directory / "memory.sqlite"
    with MemoryStore(path, clock=clock) as memory:
        memory.put("n", "keep", "an ordinary memory")
        memory.put("n", "k", "the zebra codeword")
        purged = memory.delete("n", "k", purge=True)
        assert purged.wal_cleared is True
        assert not _files_contain(directory, "zebra codeword")

        memory.put("n", "t", "the quokka codeword", ttl_seconds=5)
        reader = sqlite3.connect(path)
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM memory_items").fetchone()
        clock.advance(6)
        pinned = memory.prune()
        assert [item.key for item in pinned.items] == ["t"]
        assert pinned.wal_cleared is False  # the open reader still needs the old WAL frames
        reader.rollback()
        reader.close()
        assert memory.prune().wal_cleared is True
        assert not _files_contain(directory, "quokka codeword")


def _fallback_store(path: Path, monkeypatch: pytest.MonkeyPatch) -> MemoryStore:
    from multi_bot_agentic.memory import store as store_module

    monkeypatch.setattr(store_module, "fts5_available", lambda: False)
    try:
        return MemoryStore(path)
    finally:
        monkeypatch.undo()


@needs_fts5
def test_a_purge_without_fts5_leaves_no_tokens_in_a_rebuilt_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "memory.sqlite"
    reader = MemoryStore(path)
    reader.put("n", "keep", "an ordinary memory")
    reader.put("n", "k", "the zebra codeword")
    fallback = _fallback_store(path, monkeypatch)
    try:
        assert [hit.item.key for hit in reader.search("n", "zebra")] == ["k"]  # the index is rebuilt
        fallback.delete("n", "k", purge=True)
        assert not _database_contains(path, "zebra")
        assert reader.search("n", "zebra") == []
    finally:
        fallback.close()
        reader.close()


@needs_fts5
def test_an_fts5_write_after_another_handle_emptied_the_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "memory.sqlite"
    writer = MemoryStore(path)
    for number in range(40):
        writer.put("n", f"k{number}", f"ordinary memory {number}")
    _fallback_store(path, monkeypatch).close()  # empties the index segments and marks the index stale
    try:
        writer.put("n", "new", "a fresh walrus memory")
        writer.delete("n", "k1", purge=True)
        assert [hit.item.key for hit in writer.search("n", "walrus")] == ["new"]
        assert len(writer.search("n", "ordinary", limit=20)) == 20
    finally:
        writer.close()


@needs_fts5
def test_a_search_never_mixes_index_and_items_of_different_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "memory.sqlite"
    reader = MemoryStore(path)
    reader.put("n", "a", "alpha original text")
    fallback = _fallback_store(path, monkeypatch)
    reader.search("n", "alpha")  # rebuild after the fallback store marked the index stale
    original_check = reader._index_stale
    changed: list[bool] = []

    def check_then_let_another_writer_commit() -> bool:
        stale = original_check()
        if not changed:
            changed.append(True)
            fallback.put("n", "a", "beta replacement text")
        return stale

    monkeypatch.setattr(reader, "_index_stale", check_then_let_another_writer_commit)
    try:
        hits = reader.search("n", "alpha")
        assert all("alpha" in hit.item.text for hit in hits)
    finally:
        fallback.close()
        reader.close()
