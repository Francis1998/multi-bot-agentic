"""Durable SQLite long-term memory shared across runs.

Bots remember facts between runs through namespaced items, like the LangGraph store (namespaces with
``put``/``get``/``search``/``delete``), Letta archival memory, Mem0 (add/search/update/delete with a
history), and CrewAI memory. Every item records who wrote it (run, step, bot, and the event that
requested the write, or the human behind a CLI write), keeps a version history, and may expire.

Search is keyword search: SQLite FTS5 with BM25 ranking (Porter stemming) where the SQLite build has
FTS5, else a whole-word ``LIKE`` match ranked by matched query words. Both break ties the same way
(newest update first, then namespace, then key), so a search over the same store always returns the
same order.

Every write is redacted with :class:`~multi_bot_agentic.observation_redactor.ObservationRedactor`
(emails, phone numbers, SSN-like numbers, API tokens) before it is stored, and refused when a key or
namespace itself looks like such data. Nothing here calls a provider or the network.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Final

from multi_bot_agentic.observation_redactor import ObservationRedactor

SCHEMA_VERSION: Final[int] = 1
SEARCH_FTS5: Final[str] = "fts5"
SEARCH_LIKE: Final[str] = "like"
# Namespace paths are 1-8 slash-separated segments; keys are one segment-like token.
# Used with fullmatch: a "$" anchor would also accept a trailing newline.
_SEGMENT: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_KEY: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
MAX_NAMESPACE_DEPTH: Final[int] = 8
MAX_NAMESPACE_CHARS: Final[int] = 200
_WORD: Final[re.Pattern[str]] = re.compile(r"\w+")
MAX_QUERY_WORDS: Final[int] = 32
# Common English words dropped from queries (kept when a query has nothing else), so a question such as
# "what does the user prefer?" ranks by "user" and "prefer".
_STOPWORD_TEXT: Final[str] = """a about am an and any are as at be been but by can could did do does for from had has
have how i if in into is it its me my no not of on or our please should so than that the their them then there these
they this to us was we were what when where which who why will with would you your"""
STOPWORDS: Final[frozenset[str]] = frozenset(_STOPWORD_TEXT.split())

SCHEMA_SQL: Final[str] = """
CREATE TABLE IF NOT EXISTS memory_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  namespace TEXT NOT NULL,
  key TEXT NOT NULL,
  text TEXT NOT NULL,
  metadata_json TEXT NOT NULL,
  version INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  expires_at TEXT,
  provenance_json TEXT NOT NULL,
  UNIQUE (namespace, key)
);
CREATE INDEX IF NOT EXISTS idx_memory_items_expires ON memory_items (expires_at);
CREATE TABLE IF NOT EXISTS memory_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  namespace TEXT NOT NULL,
  key TEXT NOT NULL,
  version INTEGER NOT NULL,
  op TEXT NOT NULL,
  text TEXT,
  metadata_json TEXT,
  expires_at TEXT,
  changed_at TEXT NOT NULL,
  provenance_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_history_item ON memory_history (namespace, key, id);
CREATE TABLE IF NOT EXISTS memory_meta (
  name TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""
_FTS_SQL: Final[str] = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(namespace UNINDEXED, key, text, "
    "tokenize = 'porter unicode61')"
)
_ITEM_COLUMNS: Final[str] = (
    "namespace, key, text, metadata_json, version, created_at, updated_at, expires_at, provenance_json"
)


class MemoryStoreError(ValueError):
    """Raised when a memory operation is refused (invalid input, a limit, or redaction); nothing was written."""


@dataclass(frozen=True)
class MemoryLimits:
    """Size limits applied to every write and search.

    Attributes:
        max_text_chars: Longest text one item may hold (after redaction).
        max_metadata_bytes: Largest metadata object, as compact JSON in UTF-8.
        max_items_per_namespace: Live (unexpired) items one namespace may hold; a write of a new key
            beyond it is refused.
        max_results: Most hits one search or list may return.
        max_ttl_seconds: Longest time-to-live a write may set.
    """

    max_text_chars: int = 2000
    max_metadata_bytes: int = 2048
    max_items_per_namespace: int = 1000
    max_results: int = 20
    max_ttl_seconds: int = 10 * 365 * 24 * 3600

    def __post_init__(self) -> None:
        """Refuse non-positive limits."""

        names = ("max_text_chars", "max_metadata_bytes", "max_items_per_namespace", "max_results", "max_ttl_seconds")
        for name in names:
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer, got {value!r}")


@dataclass(frozen=True)
class Provenance:
    """Who wrote a memory item version.

    Attributes:
        source: ``run`` (a bot's tool call), ``cli`` (a human with ``memory put``/``delete``), ``import``
            (``memory import``), or ``api`` (direct Python use).
        run_id: Run whose tool call wrote it.
        step: Step of that run (1 is its first Observe -> Decide -> Act iteration).
        bot: Bot active during the call, if any.
        event_seq: Sequence number of the ``action_requested`` event of the call, in ``run_id``.
        by: Human (or service) behind a ``cli``/``import`` write.
    """

    source: str
    run_id: str | None = None
    step: int | None = None
    bot: str | None = None
    event_seq: int | None = None
    by: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return the provenance without empty fields."""

        payload: dict[str, Any] = {"source": self.source}
        for name in ("run_id", "step", "bot", "event_seq", "by"):
            value = getattr(self, name)
            if value is not None:
                payload[name] = value
        return payload

    @classmethod
    def from_dict(cls, value: Any) -> Provenance:
        """Rebuild provenance stored by :meth:`to_dict`; malformed fields are dropped."""

        data = value if isinstance(value, dict) else {}
        step, seq = data.get("step"), data.get("event_seq")
        return cls(
            source=str(data.get("source") or "unknown"),
            run_id=_optional_str(data.get("run_id")),
            step=step if isinstance(step, int) and not isinstance(step, bool) else None,
            bot=_optional_str(data.get("bot")),
            event_seq=seq if isinstance(seq, int) and not isinstance(seq, bool) else None,
            by=_optional_str(data.get("by")),
        )


@dataclass(frozen=True)
class MemoryItem:
    """The current version of one memory.

    Attributes:
        namespace: Slash-separated namespace path, such as ``users/alice/preferences``.
        key: Key, unique within the namespace.
        text: Remembered text (redacted when written).
        metadata: JSON metadata (string values redacted when written).
        version: Version number; every changed write and every delete of the key adds one.
        created_at: When the key was first written (UTC, ISO 8601).
        updated_at: When this version was written.
        expires_at: When the item expires, or ``None`` when it never does.
        provenance: Who wrote this version.
    """

    namespace: str
    key: str
    text: str
    metadata: dict[str, Any]
    version: int
    created_at: str
    updated_at: str
    expires_at: str | None
    provenance: Provenance

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation."""

        return {
            "namespace": self.namespace,
            "key": self.key,
            "text": self.text,
            "metadata": self.metadata,
            "version": self.version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "expires_at": self.expires_at,
            "provenance": self.provenance.to_dict(),
        }


@dataclass(frozen=True)
class MemoryHit:
    """One search result.

    Attributes:
        item: The matching item.
        score: Relevance; higher is better (BM25 with FTS5, matched query words with ``LIKE``).
        rank: 1-based position in the result list.
    """

    item: MemoryItem
    score: float
    rank: int

    def to_dict(self) -> dict[str, Any]:
        """Return the item with its score and rank."""

        return self.item.to_dict() | {"score": self.score, "rank": self.rank}


@dataclass(frozen=True)
class HistoryEntry:
    """One recorded change of a key (Mem0-style history).

    Attributes:
        namespace: Namespace of the key.
        key: The key.
        version: Version this change produced.
        op: ``put`` or ``delete``.
        text: Text written by a ``put`` (``None`` for a delete).
        metadata: Metadata written by a ``put``.
        expires_at: Expiry written by a ``put``.
        changed_at: When the change happened.
        provenance: Who made it.
    """

    namespace: str
    key: str
    version: int
    op: str
    text: str | None
    metadata: dict[str, Any] | None
    expires_at: str | None
    changed_at: str
    provenance: Provenance

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation."""

        return {
            "namespace": self.namespace,
            "key": self.key,
            "version": self.version,
            "op": self.op,
            "text": self.text,
            "metadata": self.metadata,
            "expires_at": self.expires_at,
            "changed_at": self.changed_at,
            "provenance": self.provenance.to_dict(),
        }


@dataclass(frozen=True)
class Redactions:
    """What redaction replaced in one write.

    Attributes:
        count: Replacements made in the text and the metadata.
        categories: Categories replaced (``email``, ``token``, ``ssn``, ``phone``), sorted.
    """

    count: int = 0
    categories: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation."""

        return {"count": self.count, "categories": list(self.categories)}


@dataclass(frozen=True)
class PutResult:
    """Outcome of a write.

    Attributes:
        item: The item after the write.
        status: ``created`` (new key), ``updated`` (new version), or ``unchanged`` (same text and metadata;
            no new version, only a given TTL is refreshed).
        redactions: What redaction replaced before storing.
    """

    item: MemoryItem
    status: str
    redactions: Redactions = field(default_factory=Redactions)


@dataclass(frozen=True)
class DeleteResult:
    """Outcome of a delete.

    Attributes:
        namespace: Namespace of the key.
        key: The key.
        deleted: Whether a live item was removed.
        version: Version the delete recorded (``None`` when nothing was deleted).
        purged: Number of history entries erased (``purge=True``).
        wal_cleared: For a purge, whether the write-ahead log was checkpointed and truncated, so the erased
            text has no copy left in the store's ``-wal`` file; ``False`` while another connection's open read
            transaction still needs older frames (purge or prune again once it is closed).
    """

    namespace: str
    key: str
    deleted: bool
    version: int | None
    purged: int = 0
    wal_cleared: bool | None = None


@dataclass(frozen=True)
class PruneResult:
    """Outcome of :meth:`MemoryStore.prune`.

    Attributes:
        items: Expired items erased (or, in a dry run, that would be), ordered by namespace and key.
        history_entries: History entries erased with them or because their own expiry passed.
        wal_cleared: Whether the write-ahead log was checkpointed and truncated after the erasure (``None`` for a
            dry run); see :attr:`DeleteResult.wal_cleared`.
    """

    items: list[MemoryItem]
    history_entries: int
    wal_cleared: bool | None = None


@dataclass(frozen=True)
class ImportSummary:
    """Outcome of :meth:`MemoryStore.import_items`.

    Attributes:
        created: Keys written for the first time (or again after expiring or being deleted).
        updated: Keys that got a new version.
        unchanged: Keys whose text and metadata were already stored.
        skipped_expired: Records whose ``expires_at`` had already passed.
        redactions: Replacements redaction made across all records.
    """

    created: int = 0
    updated: int = 0
    unchanged: int = 0
    skipped_expired: int = 0
    redactions: int = 0

    def to_dict(self) -> dict[str, int]:
        """Return a JSON-serializable representation."""

        return {
            "created": self.created,
            "updated": self.updated,
            "unchanged": self.unchanged,
            "skipped_expired": self.skipped_expired,
            "redactions": self.redactions,
        }


def fts5_available() -> bool:
    """Return whether this Python's SQLite library was built with the FTS5 extension."""

    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("CREATE VIRTUAL TABLE probe USING fts5(text)")
    except sqlite3.OperationalError:
        return False
    finally:
        connection.close()
    return True


def validate_namespace(namespace: Any) -> str:
    """Return ``namespace`` when it is a valid namespace path, such as ``users/alice/preferences``.

    Raises:
        MemoryStoreError: If it is not 1-8 ``/``-separated segments of letters, digits, ``_``, ``.``, ``-``
            (at most 200 characters), or looks like personal data or a secret.
    """

    if not isinstance(namespace, str):
        raise MemoryStoreError("namespace must be a string")
    segments = namespace.split("/")
    if (
        not namespace
        or len(namespace) > MAX_NAMESPACE_CHARS
        or len(segments) > MAX_NAMESPACE_DEPTH
        or not all(_SEGMENT.fullmatch(segment) for segment in segments)
    ):
        raise MemoryStoreError(
            f"invalid namespace {namespace[:80]!r}: use 1-{MAX_NAMESPACE_DEPTH} '/'-separated segments of letters, "
            f"digits, '_', '.', '-' (at most {MAX_NAMESPACE_CHARS} characters)"
        )
    _refuse_sensitive("namespace", namespace)
    return namespace


def validate_prefix(prefix: Any) -> str:
    """Return a namespace prefix for search, list, and export: ``""`` (every namespace) or a namespace."""

    if prefix == "":
        return ""
    return validate_namespace(prefix)


def validate_key(key: Any, *, check_sensitive: bool = True) -> str:
    """Return ``key`` when it is a valid key (1-128 letters, digits, ``_``, ``.``, ``:``, ``-``).

    Args:
        key: The key.
        check_sensitive: Refuse a key that looks like personal data or a secret (writes); lookups skip it,
            so every stored key (including a derived one) can be read and deleted.

    Raises:
        MemoryStoreError: If it is invalid (or, when checked, looks like personal data or a secret).
    """

    if not isinstance(key, str) or not _KEY.fullmatch(key):
        shown = key[:80] if isinstance(key, str) else key
        raise MemoryStoreError(f"invalid key {shown!r}: use 1-128 letters, digits, '_', '.', ':', '-'")
    if check_sensitive:
        _refuse_sensitive("key", key)
    return key


def derive_key(text: str) -> str:
    """Return the key a write without one gets: ``m-`` and 12 hex digits of the text's SHA-256."""

    return "m-" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def query_words(query: str) -> tuple[str, ...]:
    """Return the lower-cased words of a search query, without stopwords (unless nothing else is left)."""

    words = list(dict.fromkeys(word.lower() for word in _WORD.findall(query)))
    kept = [word for word in words if word not in STOPWORDS] or words
    return tuple(kept[:MAX_QUERY_WORDS])


def namespace_matches(namespace: str, prefix: str) -> bool:
    """Return whether ``namespace`` is ``prefix`` or one of its descendants (``""`` matches every namespace)."""

    return prefix == "" or namespace == prefix or namespace.startswith(prefix + "/")


def _refuse_sensitive(field_name: str, value: str) -> None:
    """Refuse an identifier that the redactor would scrub (it would otherwise be stored verbatim)."""

    found = ObservationRedactor().redact(value)
    if found.redaction_count:
        raise MemoryStoreError(
            f"{field_name} looks like it contains personal data or a secret ({', '.join(found.categories)}); "
            "use an identifier without it"
        )


def _optional_str(value: Any) -> str | None:
    """Return a non-empty string, else ``None``."""

    return value if isinstance(value, str) and value else None


def _utc_now() -> datetime:
    """Return the current UTC time."""

    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    """Format a UTC timestamp with a fixed width, so stored timestamps sort as text."""

    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


def parse_timestamp(value: Any, field_name: str = "expires_at") -> datetime | None:
    """Parse an ISO 8601 timestamp (``None`` stays ``None``); one without a time zone is UTC.

    Raises:
        MemoryStoreError: If the value is not an ISO 8601 timestamp.
    """

    if value is None:
        return None
    if not isinstance(value, str):
        raise MemoryStoreError(f"{field_name} must be an ISO 8601 timestamp or null")
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise MemoryStoreError(f"{field_name} is not an ISO 8601 timestamp: {value[:40]!r}") from error
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def _like_pattern(fragment: str) -> str:
    """Return a ``LIKE ... ESCAPE '\\'`` pattern matching ``fragment`` anywhere."""

    escaped = fragment.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _light_stem(word: str) -> str:
    """Fold a simple plural (``answers`` -> ``answer``) for the ``LIKE`` fallback, which has no stemmer."""

    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


class MemoryStore:
    """Namespaced long-term memory in one SQLite file, shared by runs, bots, and humans.

    Args:
        path: SQLite file (created with its parent directories when missing).
        clock: Returns the current time (UTC); tests inject one to exercise TTLs.
        limits: Size limits (defaults: :class:`MemoryLimits`).
        use_fts: ``None`` uses FTS5 when the SQLite build has it, else the ``LIKE`` fallback; ``False``
            forces the fallback; ``True`` requires FTS5.

    Raises:
        MemoryStoreError: If ``use_fts=True`` without FTS5, or the file was written by a newer schema.
        sqlite3.DatabaseError: If ``path`` is not a SQLite database.
    """

    def __init__(
        self,
        path: Path,
        *,
        clock: Callable[[], datetime] | None = None,
        limits: MemoryLimits | None = None,
        use_fts: bool | None = None,
    ) -> None:
        if str(path) != ":memory:":
            path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.limits = limits or MemoryLimits()
        self._clock = clock or _utc_now
        self._redactor = ObservationRedactor()
        self._connection = sqlite3.connect(path)
        try:
            # Refuse another application's database before changing anything in it.
            tables = {
                str(row[0]) for row in self._connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            if tables and "memory_items" not in tables:
                raise MemoryStoreError(f"{path} is not a memory store (it holds other tables); use a separate file")
            self._connection.execute("PRAGMA journal_mode=WAL")
            # Deleted memories are overwritten on disk, not just unlinked.
            self._connection.execute("PRAGMA secure_delete=ON")
            version = int(self._connection.execute("PRAGMA user_version").fetchone()[0])
            if version > SCHEMA_VERSION:
                raise MemoryStoreError(
                    f"memory store {path} uses schema version {version}; this version reads {SCHEMA_VERSION}"
                )
            self._connection.executescript(SCHEMA_SQL)
            self._connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            # With FTS5 the index is kept current even when use_fts=False only switches search to LIKE.
            self._fts_module = fts5_available()
            if use_fts is True and not self._fts_module:
                raise MemoryStoreError("SQLite FTS5 is not available in this Python build; use the LIKE fallback")
            self._connection.commit()
            if self._fts_module:
                self._refresh_index()
            else:
                self._discard_index_copy()
            self.search_mode = SEARCH_FTS5 if self._fts_module and use_fts is not False else SEARCH_LIKE
        except BaseException:
            self._connection.close()
            raise

    def __enter__(self) -> MemoryStore:
        """Return the open store."""

        return self

    def __exit__(self, *exc_info: object) -> None:
        """Close the store."""

        self.close()

    def close(self) -> None:
        """Close the SQLite connection."""

        self._connection.close()

    def now(self) -> datetime:
        """Return the store clock's current time (UTC)."""

        moment = self._clock()
        return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)

    def put(
        self,
        namespace: str,
        key: str | None,
        text: str,
        *,
        metadata: Mapping[str, Any] | None = None,
        ttl_seconds: int | None = None,
        provenance: Provenance | None = None,
    ) -> PutResult:
        """Store ``text`` under ``namespace``/``key``: create the key or add a version.

        The text and the metadata's string values are redacted first. Writing the same text and metadata
        again adds no version (status ``unchanged``; a given TTL is refreshed), so re-running a step is
        harmless. Without ``ttl_seconds`` a new key never expires and an update keeps the key's expiry.

        Args:
            namespace: Namespace path.
            key: Key, or ``None`` to derive one from the text (:func:`derive_key`).
            text: Text to remember.
            metadata: JSON object stored with the text.
            ttl_seconds: Seconds until the item expires.
            provenance: Who writes (default: ``source=api``).

        Returns:
            The stored item, the write status, and what redaction replaced.

        Raises:
            MemoryStoreError: If an argument is invalid or a limit is exceeded; nothing was written.
        """

        ttl = None if ttl_seconds is None else self._ttl(ttl_seconds)
        prepared = self._prepare(namespace, key, text, metadata)
        with self._write_transaction():
            # The clock starts once the write lock is held, so waiting for it never shortens the TTL.
            now = self.now()
            expires = None if ttl is None else now + timedelta(seconds=ttl)
            writer = provenance or Provenance("api")
            return self._write(prepared, expires, now, writer, explicit_expiry=ttl is not None)

    def get(self, namespace: str, key: str, *, include_expired: bool = False) -> MemoryItem | None:
        """Return the item stored under ``namespace``/``key``, or ``None`` (expired items count as missing)."""

        validate_namespace(namespace)
        validate_key(key, check_sensitive=False)
        row = self._connection.execute(
            f"SELECT {_ITEM_COLUMNS} FROM memory_items "  # nosec B608  # constant column list; values are bound
            "WHERE namespace = ? AND key = ?",
            (namespace, key),
        ).fetchone()
        if row is None:
            return None
        item = _item(row)
        return item if include_expired or not self._expired(item) else None

    def search(
        self, namespace_prefix: str, query: str, *, limit: int = 5, include_expired: bool = False
    ) -> list[MemoryHit]:
        """Return the items under ``namespace_prefix`` that best match the words of ``query``.

        Ranking is BM25 with FTS5 (else the number of matched words); ties go to the newest update, then
        namespace and key, so the same store always returns the same order.

        Args:
            namespace_prefix: Namespace to search with its descendants; ``""`` searches every namespace.
            query: Free text; its words are matched (any of them), stopwords dropped.
            limit: Most hits to return (1 to ``limits.max_results``).
            include_expired: Also match expired items that were not pruned yet.

        Raises:
            MemoryStoreError: If the prefix or limit is invalid or the query has no words.
        """

        prefix, words, count = self.check_search(namespace_prefix, query, limit)
        if self.search_mode == SEARCH_FTS5:
            return self._search_fts(prefix, words, count, include_expired)
        return self._search_like(prefix, words, count, include_expired)

    def check_search(self, namespace_prefix: str, query: Any, limit: Any) -> tuple[str, tuple[str, ...], int]:
        """Validate a search request without running it (forks check recorded reads with it).

        Returns:
            The prefix, the query words, and the result count.

        Raises:
            MemoryStoreError: If the prefix or limit is invalid or the query has no words.
        """

        prefix = validate_prefix(namespace_prefix)
        count = self._limit(limit)
        if not isinstance(query, str):
            raise MemoryStoreError("query must be a string")
        words = query_words(query)
        if not words:
            raise MemoryStoreError("query has no words to search for")
        return prefix, words, count

    def list_items(
        self, namespace_prefix: str = "", *, limit: int | None = None, include_expired: bool = False
    ) -> list[MemoryItem]:
        """Return the items under ``namespace_prefix`` (``""``: all), ordered by namespace and key."""

        prefix = validate_prefix(namespace_prefix)
        sql = f"SELECT {_ITEM_COLUMNS} FROM memory_items WHERE {_PREFIX_SQL}"  # nosec B608  # constants, bound values
        params: list[Any] = _prefix_params(prefix)
        if not include_expired:
            sql += " AND (expires_at IS NULL OR expires_at > ?)"
            params.append(_iso(self.now()))
        sql += " ORDER BY namespace, key"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(max(0, int(limit)))
        return [_item(row) for row in self._connection.execute(sql, params).fetchall()]

    def history(self, namespace: str, key: str) -> list[HistoryEntry]:
        """Return every recorded change of ``namespace``/``key``, oldest first (empty after a purge)."""

        validate_namespace(namespace)
        validate_key(key, check_sensitive=False)
        rows = self._connection.execute(
            "SELECT namespace, key, version, op, text, metadata_json, expires_at, changed_at, provenance_json "
            "FROM memory_history WHERE namespace = ? AND key = ? ORDER BY id",
            (namespace, key),
        ).fetchall()
        return [
            HistoryEntry(
                namespace=row[0],
                key=row[1],
                version=int(row[2]),
                op=row[3],
                text=row[4],
                metadata=json.loads(row[5]) if row[5] is not None else None,
                expires_at=row[6],
                changed_at=row[7],
                provenance=Provenance.from_dict(json.loads(row[8])),
            )
            for row in rows
        ]

    def delete(
        self, namespace: str, key: str, *, provenance: Provenance | None = None, purge: bool = False
    ) -> DeleteResult:
        """Delete ``namespace``/``key``; the delete is recorded in its history unless ``purge`` erases that too.

        An expired item counts as missing: it is erased with its history, as ``prune`` would erase it.

        Args:
            namespace: Namespace path.
            key: Key.
            provenance: Who deletes (default: ``source=api``).
            purge: Also erase every recorded version of the key (right to be forgotten).

        Returns:
            Whether an item was deleted, the version the delete recorded, and how many history entries a
            purge erased.
        """

        validate_namespace(namespace)
        validate_key(key, check_sensitive=False)
        with self._write_transaction():
            now = self.now()
            row = self._connection.execute(
                "SELECT id, version, expires_at FROM memory_items WHERE namespace = ? AND key = ?", (namespace, key)
            ).fetchone()
            version: int | None = None
            erased = 0
            if row is not None:
                self._remove(int(row[0]))
                if row[2] is not None and row[2] <= _iso(now):
                    erased = self._erase_history(namespace, key)
                    self._compact_index()
                    row = None
                else:
                    version = int(row[1]) + 1
                    if not purge:
                        writer = provenance or Provenance("api")
                        self._record(namespace, key, version, "delete", None, None, None, now, writer)
            # A purge counts the history it erased, also when the key had already expired.
            purged = erased + self._erase_history(namespace, key) if purge else 0
            if purge:
                self._compact_index()
        wal_cleared = self._truncate_wal() if purge else None
        return DeleteResult(
            namespace=namespace,
            key=key,
            deleted=row is not None,
            version=version,
            purged=purged,
            wal_cleared=wal_cleared,
        )

    def prune(self, *, dry_run: bool = False) -> PruneResult:
        """Erase expired items with their history, and every expired version left in a history (retention).

        A version's retention is the expiry it was written with, so the text of a deleted or rewritten key is
        erased once its expiry passes too. ``dry_run`` reports what would be erased and changes nothing.

        Returns:
            The expired items (ordered by namespace and key) and the number of history entries erased.
        """

        if self._connection.in_transaction:
            self._connection.commit()
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            now = _iso(self.now())
            rows = self._connection.execute(
                f"SELECT id, {_ITEM_COLUMNS} FROM memory_items "  # nosec B608  # constant column list; values are bound
                "WHERE expires_at IS NOT NULL AND expires_at <= ? ORDER BY namespace, key",
                (now,),
            ).fetchall()
            items = [_item(row[1:]) for row in rows]
            erased = 0
            for row, item in zip(rows, items, strict=True):
                self._remove(int(row[0]))
                erased += self._erase_history(item.namespace, item.key)
            erased += int(
                self._connection.execute(
                    "DELETE FROM memory_history WHERE expires_at IS NOT NULL AND expires_at <= ?", (now,)
                ).rowcount
            )
            if (items or erased) and not dry_run:
                self._compact_index()
        except BaseException:
            self._connection.rollback()
            raise
        if dry_run:
            self._connection.rollback()
            return PruneResult(items=items, history_entries=erased)
        self._connection.commit()
        return PruneResult(items=items, history_entries=erased, wal_cleared=self._truncate_wal())

    def export_items(self, namespace_prefix: str = "") -> list[dict[str, Any]]:
        """Return the live items under ``namespace_prefix`` as dictionaries (for ``memory export`` JSONL)."""

        return [item.to_dict() for item in self.list_items(namespace_prefix)]

    def import_items(self, records: Iterable[Any], *, provenance: Provenance | None = None) -> ImportSummary:
        """Write exported records (``namespace``, ``key``, ``text``, ``metadata``, ``expires_at``) with ``put``'s rules.

        Every record is checked before anything is written, and all writes are one transaction, so a bad
        record leaves the store unchanged. Records that already expired are skipped. Other fields of an
        export (version, timestamps, provenance) are not imported: the import is the new version's writer.

        Raises:
            MemoryStoreError: If a record is invalid (its 1-based position is named); nothing was written.
        """

        now = self.now()
        prepared: list[tuple[_Prepared, datetime | None]] = []
        skipped = 0
        for index, record in enumerate(records, 1):
            try:
                if not isinstance(record, Mapping):
                    raise MemoryStoreError("must be a JSON object")
                expires = parse_timestamp(record.get("expires_at"))
                entry = self._prepare(
                    record.get("namespace"), record.get("key"), record.get("text"), record.get("metadata")
                )
            except MemoryStoreError as error:
                raise MemoryStoreError(f"record {index}: {error}") from error
            if expires is not None and expires <= now:
                skipped += 1
                continue
            if expires is not None and (expires - now).total_seconds() > self.limits.max_ttl_seconds:
                raise MemoryStoreError(
                    f"record {index}: expires_at is more than {self.limits.max_ttl_seconds} seconds away "
                    "(the TTL limit)"
                )
            prepared.append((entry, expires))
        statuses: dict[str, int] = {"created": 0, "updated": 0, "unchanged": 0}
        redactions = 0
        with self._write_transaction():
            for index, (entry, expires) in enumerate(prepared, 1):
                try:
                    writer = provenance or Provenance("import")
                    result = self._write(entry, expires, now, writer, explicit_expiry=True)
                except MemoryStoreError as error:
                    raise MemoryStoreError(f"record {index}: {error}") from error
                statuses[result.status] += 1
                redactions += result.redactions.count
        return ImportSummary(skipped_expired=skipped, redactions=redactions, **statuses)

    def _prepare(self, namespace: Any, key: Any, text: Any, metadata: Any) -> _Prepared:
        """Validate and redact one write."""

        validate_namespace(namespace)
        if not isinstance(text, str) or not text.strip():
            raise MemoryStoreError("text must be a non-empty string")
        scrubbed = self._redactor.redact(text.strip())
        clean = scrubbed.redacted_text
        if len(clean) > self.limits.max_text_chars:
            raise MemoryStoreError(f"text has {len(clean)} characters; the limit is {self.limits.max_text_chars}")
        values, count, categories = self._redact_metadata(metadata)
        metadata_json = json.dumps(values, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        size = len(metadata_json.encode("utf-8"))
        if size > self.limits.max_metadata_bytes:
            raise MemoryStoreError(f"metadata is {size} bytes as JSON; the limit is {self.limits.max_metadata_bytes}")
        derived = derive_key(clean)
        # A key equal to the text's digest is not personal data, even when its digits look like a phone number,
        # and neither is a key the store already holds (a derived key updated with new text): only new keys
        # are checked for personal data.
        if key is None or key == derived:
            resolved = derived
        else:
            resolved = validate_key(key, check_sensitive=False)
            if not self._known_key(namespace, resolved):
                validate_key(resolved)
        redactions = Redactions(
            count=scrubbed.redaction_count + count,
            categories=tuple(sorted(set(scrubbed.categories) | categories)),
        )
        return _Prepared(namespace, resolved, clean, values, metadata_json, redactions)

    def _redact_metadata(self, metadata: Any) -> tuple[dict[str, Any], int, set[str]]:
        """Return metadata as normalized JSON with its string values redacted, the count, and the categories."""

        if metadata is None:
            return {}, 0, set()
        if not isinstance(metadata, Mapping):
            raise MemoryStoreError("metadata must be a JSON object")
        try:
            normalized = json.loads(json.dumps(dict(metadata), sort_keys=True, allow_nan=False))
        except (TypeError, ValueError, RecursionError) as error:
            raise MemoryStoreError(f"metadata must be JSON-serializable: {error}") from error
        found: list[int] = []
        categories: set[str] = set()

        def scrub(value: Any) -> Any:
            if isinstance(value, str):
                result = self._redactor.redact(value)
                found.append(result.redaction_count)
                categories.update(result.categories)
                return result.redacted_text
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                found_in_number = self._redactor.redact(str(value))
                if found_in_number.redaction_count:
                    # Redacting would turn the number into text, so it is refused instead.
                    raise MemoryStoreError(
                        "a metadata value looks like personal data or a secret "
                        f"({', '.join(found_in_number.categories)}); numbers are refused rather than redacted"
                    )
                return value
            if isinstance(value, list):
                return [scrub(item) for item in value]
            if isinstance(value, dict):
                for name in value:
                    found_in_key = self._redactor.redact(name)
                    if found_in_key.redaction_count:
                        raise MemoryStoreError(
                            "a metadata key looks like it contains personal data or a secret "
                            f"({', '.join(found_in_key.categories)}); rename it"
                        )
                return {name: scrub(item) for name, item in value.items()}
            return value

        return scrub(normalized), sum(found), categories

    def _write(
        self,
        entry: _Prepared,
        expires: datetime | None,
        now: datetime,
        provenance: Provenance,
        *,
        explicit_expiry: bool,
    ) -> PutResult:
        """Create or update one prepared item inside a write transaction.

        With ``explicit_expiry`` the write sets the expiry to ``expires`` (``None``: never); without it an
        existing key keeps its expiry.
        """

        row = self._connection.execute(
            f"SELECT id, {_ITEM_COLUMNS} FROM memory_items "  # nosec B608  # constant column list; values are bound
            "WHERE namespace = ? AND key = ?",
            (entry.namespace, entry.key),
        ).fetchone()
        current = _item(row[1:]) if row is not None else None
        if row is not None and current is not None and self._expired(current):
            # Erase the expired item as prune would, so its old versions never outlive it in the history.
            self._remove(int(row[0]))
            self._erase_history(entry.namespace, entry.key)
            self._compact_index()
            row = current = None
        stamp = _iso(now)
        if row is not None and current is not None:
            item_id = int(row[0])
            wanted = _iso(expires) if expires is not None else None
            # Canonical JSON, not dict equality: true and 1 are different JSON values.
            if current.text == entry.text and _json(current.metadata) == entry.metadata_json:
                if explicit_expiry and wanted != current.expires_at:
                    current = replace(current, expires_at=wanted)
                    self._connection.execute("UPDATE memory_items SET expires_at = ? WHERE id = ?", (wanted, item_id))
                    # The current version's retention moves with the item's.
                    self._connection.execute(
                        "UPDATE memory_history SET expires_at = ? WHERE namespace = ? AND key = ? AND version = ? "
                        "AND op = 'put'",
                        (wanted, entry.namespace, entry.key, current.version),
                    )
                return PutResult(item=current, status="unchanged", redactions=entry.redactions)
            version, created_at, status = current.version + 1, current.created_at, "updated"
            expires_at = wanted if explicit_expiry else current.expires_at
            self._connection.execute(
                "UPDATE memory_items SET text = ?, metadata_json = ?, version = ?, updated_at = ?, expires_at = ?, "
                "provenance_json = ? WHERE id = ?",
                (entry.text, entry.metadata_json, version, stamp, expires_at, _json(provenance.to_dict()), item_id),
            )
        else:
            live = self._connection.execute(
                "SELECT COUNT(*) FROM memory_items WHERE namespace = ? AND (expires_at IS NULL OR expires_at > ?)",
                (entry.namespace, stamp),
            ).fetchone()[0]
            if int(live) >= self.limits.max_items_per_namespace:
                raise MemoryStoreError(
                    f"namespace {entry.namespace} already holds {live} items; "
                    f"the limit is {self.limits.max_items_per_namespace} (delete or prune items first)"
                )
            version = int(
                self._connection.execute(
                    "SELECT COALESCE(MAX(version), 0) + 1 FROM memory_history WHERE namespace = ? AND key = ?",
                    (entry.namespace, entry.key),
                ).fetchone()[0]
            )
            created_at, status = stamp, "created"
            expires_at = _iso(expires) if expires is not None else None
            cursor = self._connection.execute(
                f"INSERT INTO memory_items ({_ITEM_COLUMNS}) "  # nosec B608  # constant column list; values are bound
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    entry.namespace,
                    entry.key,
                    entry.text,
                    entry.metadata_json,
                    version,
                    created_at,
                    stamp,
                    expires_at,
                    _json(provenance.to_dict()),
                ),
            )
            item_id = int(cursor.lastrowid or 0)
        self._index(item_id, entry)
        self._record(
            entry.namespace, entry.key, version, "put", entry.text, entry.metadata_json, expires_at, now, provenance
        )
        item = MemoryItem(
            namespace=entry.namespace,
            key=entry.key,
            text=entry.text,
            metadata=entry.metadata,
            version=version,
            created_at=created_at,
            updated_at=stamp,
            expires_at=expires_at,
            provenance=provenance,
        )
        return PutResult(item=item, status=status, redactions=entry.redactions)

    def _search_fts(self, prefix: str, words: Sequence[str], count: int, include_expired: bool) -> list[MemoryHit]:
        """Rank matches with FTS5 BM25 (any query word matches)."""

        match = " OR ".join('"' + word.replace('"', '""') + '"' for word in words)
        columns = ", ".join(f"i.{name.strip()}" for name in _ITEM_COLUMNS.split(","))
        sql = (
            f"SELECT {columns}, bm25(memory_fts) AS relevance FROM memory_fts "  # nosec B608  # constants, bound values
            "JOIN memory_items AS i ON i.id = memory_fts.rowid "
            f"WHERE memory_fts MATCH ? AND {_PREFIX_SQL.replace('namespace', 'i.namespace')}"
        )
        params: list[Any] = [match, *_prefix_params(prefix)]
        if not include_expired:
            sql += " AND (i.expires_at IS NULL OR i.expires_at > ?)"
            params.append(_iso(self.now()))
        sql += " ORDER BY relevance, i.updated_at DESC, i.namespace, i.key LIMIT ?"
        params.append(count)
        rows = self._read_index_consistently(sql, params)
        # bm25() is lower for better matches; report it negated (4 significant digits) so higher is better.
        return [
            MemoryHit(item=_item(row[:9]), score=float(f"{-float(row[9]):.4g}") + 0.0, rank=index)
            for index, row in enumerate(rows, 1)
        ]

    def _search_like(self, prefix: str, words: Sequence[str], count: int, include_expired: bool) -> list[MemoryHit]:
        """Rank ``LIKE`` matches by matched query words, then their occurrences (no FTS5)."""

        stems = list(dict.fromkeys(_light_stem(word) for word in words))
        matches = " OR ".join("(lower(key) || ' ' || lower(text)) LIKE ? ESCAPE '\\'" for _ in stems)
        # ``matches`` repeats one constant condition per word; the words themselves are bound.
        sql = f"SELECT {_ITEM_COLUMNS} FROM memory_items WHERE {_PREFIX_SQL} AND ({matches})"  # nosec B608
        params: list[Any] = [*_prefix_params(prefix), *(_like_pattern(stem) for stem in stems)]
        if not include_expired:
            sql += " AND (expires_at IS NULL OR expires_at > ?)"
            params.append(_iso(self.now()))
        scored: list[tuple[int, int, MemoryItem]] = []
        for row in self._connection.execute(sql, params).fetchall():
            item = _item(row)
            counts: dict[str, int] = {}
            for word in _WORD.findall(f"{item.key} {item.text}".lower()):
                stem = _light_stem(word)
                counts[stem] = counts.get(stem, 0) + 1
            matched = [stem for stem in stems if stem in counts]
            if matched:
                scored.append((len(matched), sum(counts[stem] for stem in matched), item))
        # Stable sorts, least significant key first: namespace/key, then newest update, then relevance.
        scored.sort(key=lambda entry: (entry[2].namespace, entry[2].key))
        scored.sort(key=lambda entry: entry[2].updated_at, reverse=True)
        scored.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
        return [
            MemoryHit(item=item, score=float(matched), rank=index)
            for index, (matched, _, item) in enumerate(scored[:count], 1)
        ]

    def _remove(self, item_id: int) -> None:
        """Delete one item row and its search index entry."""

        self._connection.execute("DELETE FROM memory_items WHERE id = ?", (item_id,))
        self._unindex(item_id)

    def _unindex(self, item_id: int) -> None:
        """Remove one item from the FTS5 index (without FTS5: its stored copy, and mark the index stale)."""

        if self._fts_module:
            # Another handle may have emptied or outdated the index: rebuild it first (in this transaction).
            self._ensure_index_locked()
            self._connection.execute("DELETE FROM memory_fts WHERE rowid = ?", (item_id,))
            return
        self._mark_index_stale()
        if self._has_table("memory_fts_content"):
            self._connection.execute("DELETE FROM memory_fts_content WHERE id = ?", (item_id,))

    def _known_key(self, namespace: str, key: str) -> bool:
        """Return whether ``namespace``/``key`` is stored or has history (it passed the checks when created)."""

        row = self._connection.execute(
            "SELECT 1 FROM memory_items WHERE namespace = ? AND key = ? "
            "UNION ALL SELECT 1 FROM memory_history WHERE namespace = ? AND key = ? LIMIT 1",
            (namespace, key, namespace, key),
        ).fetchone()
        return row is not None

    def _erase_history(self, namespace: str, key: str) -> int:
        """Delete every history entry of one key and return how many there were."""

        return int(
            self._connection.execute(
                "DELETE FROM memory_history WHERE namespace = ? AND key = ?", (namespace, key)
            ).rowcount
        )

    def _index(self, item_id: int, entry: _Prepared) -> None:
        """Replace the search index entry of one item."""

        self._unindex(item_id)
        if self._fts_module:
            self._connection.execute(
                "INSERT INTO memory_fts (rowid, namespace, key, text) VALUES (?, ?, ?, ?)",
                (item_id, entry.namespace, entry.key, entry.text),
            )

    def _mark_index_stale(self) -> None:
        """Note that the FTS5 index missed a change, so the next FTS5 search or open rebuilds it."""

        self._connection.execute("INSERT OR REPLACE INTO memory_meta (name, value) VALUES ('fts_stale', '1')")

    def _index_stale(self) -> bool:
        """Return whether a writer without FTS5 changed items since the index was built."""

        row = self._connection.execute("SELECT value FROM memory_meta WHERE name = 'fts_stale'").fetchone()
        return row is not None and row[0] == "1"

    def _compact_index(self) -> None:
        """Leave no tokens of erased text in the index: merge the FTS5 segments, or without FTS5 empty them."""

        if self._fts_module:
            self._ensure_index_locked()
            self._connection.execute("INSERT INTO memory_fts (memory_fts) VALUES ('optimize')")
        else:
            self._wipe_index_locked()

    def _truncate_wal(self) -> bool:
        """Checkpoint the write-ahead log into the database and truncate it, after a commit that erased text.

        Returns:
            ``False`` when another connection's open read transaction kept older frames (and their text) alive.
        """

        row = self._connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        return row is None or int(row[0]) == 0

    def _read_index_consistently(self, sql: str, params: Sequence[Any]) -> list[Any]:
        """Run an FTS5 query and the staleness check in one read snapshot, rebuilding a stale index first.

        Raises:
            MemoryStoreError: If writers without FTS5 kept changing the store during three attempts.
        """

        for _ in range(3):
            self._refresh_index()
            if self._connection.in_transaction:
                self._connection.commit()
            self._connection.execute("BEGIN")
            try:
                if not self._has_table("memory_fts") or self._index_stale():
                    continue
                return list(self._connection.execute(sql, params).fetchall())
            finally:
                self._connection.rollback()
        raise MemoryStoreError("the search index kept changing during the search; try again")

    def _record(
        self,
        namespace: str,
        key: str,
        version: int,
        op: str,
        text: str | None,
        metadata_json: str | None,
        expires_at: str | None,
        now: datetime,
        provenance: Provenance,
    ) -> None:
        """Append one history entry."""

        self._connection.execute(
            "INSERT INTO memory_history (namespace, key, version, op, text, metadata_json, expires_at, changed_at, "
            "provenance_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (namespace, key, version, op, text, metadata_json, expires_at, _iso(now), _json(provenance.to_dict())),
        )

    @contextmanager
    def _write_transaction(self) -> Iterator[None]:
        """Run a read-modify-write under SQLite's write lock (``BEGIN IMMEDIATE``): all of it or nothing."""

        if self._connection.in_transaction:
            self._connection.commit()
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._connection.rollback()
            raise
        self._connection.commit()

    def _ttl(self, ttl_seconds: Any) -> int:
        """Validate a time-to-live in seconds."""

        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds < 1:
            raise MemoryStoreError(f"ttl_seconds must be a positive integer, got {ttl_seconds!r}")
        if ttl_seconds > self.limits.max_ttl_seconds:
            raise MemoryStoreError(f"ttl_seconds={ttl_seconds} exceeds the limit of {self.limits.max_ttl_seconds}")
        return ttl_seconds

    def _limit(self, limit: Any) -> int:
        """Validate a result count."""

        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= self.limits.max_results:
            raise MemoryStoreError(f"limit must be an integer from 1 to {self.limits.max_results}, got {limit!r}")
        return limit

    def _expired(self, item: MemoryItem) -> bool:
        """Return whether ``item`` has expired by the store clock."""

        return item.expires_at is not None and item.expires_at <= _iso(self.now())

    def _has_table(self, name: str) -> bool:
        """Return whether the database defines a table (or virtual table) called ``name``."""

        row = self._connection.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (name,)).fetchone()
        return row is not None

    def _refresh_index(self) -> None:
        """Create the FTS5 index, or rebuild it from the items after a writer without FTS5 changed them."""

        if self._has_table("memory_fts") and not self._index_stale():
            return
        with self._write_transaction():
            self._ensure_index_locked()

    def _ensure_index_locked(self) -> None:
        """Inside a write transaction (never committing it): create or rebuild a missing or stale FTS5 index."""

        exists = self._has_table("memory_fts")
        if exists and not self._index_stale():
            return
        if exists:
            self._connection.execute("DROP TABLE memory_fts")
        self._connection.execute(_FTS_SQL)
        self._connection.execute(
            "INSERT INTO memory_fts (rowid, namespace, key, text) SELECT id, namespace, key, text FROM memory_items"
        )
        self._connection.execute("INSERT OR REPLACE INTO memory_meta (name, value) VALUES ('fts_stale', '0')")

    def _discard_index_copy(self) -> None:
        """Without FTS5, empty an FTS5 index written elsewhere (it cannot be kept current); it is rebuilt later."""

        if not any(self._has_table(name) for name in _FTS_SHADOW_TABLES):
            return
        with self._write_transaction():
            self._wipe_index_locked()

    def _wipe_index_locked(self) -> None:
        """Without FTS5, empty an FTS5 index written elsewhere and mark it stale (inside a write transaction)."""

        shadows = [name for name in _FTS_SHADOW_TABLES if self._has_table(name)]
        if not shadows:
            return
        for name in shadows:
            # FTS5 must still be able to open the table to drop it later: keep its text-free averages (id 1)
            # and structure (id 10) records, and erase the segments that hold the indexed words.
            where = " WHERE id NOT IN (1, 10)" if name == "memory_fts_data" else ""
            # ``name`` is one of _FTS_SHADOW_TABLES and ``where`` a literal; SQL cannot bind a table name.
            self._connection.execute(f"DELETE FROM {name}{where}")  # nosec B608
        self._mark_index_stale()


@dataclass(frozen=True)
class _Prepared:
    """A validated, redacted write."""

    namespace: str
    key: str
    text: str
    metadata: dict[str, Any]
    metadata_json: str
    redactions: Redactions


# Matches a namespace prefix (see _prefix_params), case-sensitively like the scope checks; LIKE would not be.
_PREFIX_SQL: Final[str] = "(? = '' OR namespace = ? OR substr(namespace, 1, length(?)) = ?)"
# Tables FTS5 stores the index of memory_fts in (memory_fts_config holds settings only).
_FTS_SHADOW_TABLES: Final[tuple[str, ...]] = (
    "memory_fts_data",
    "memory_fts_idx",
    "memory_fts_content",
    "memory_fts_docsize",
)


def _prefix_params(prefix: str) -> list[Any]:
    """Return the parameters of :data:`_PREFIX_SQL`: the prefix twice, then its descendants' start twice."""

    return [prefix, prefix, prefix + "/", prefix + "/"]


def _item(row: Sequence[Any]) -> MemoryItem:
    """Build an item from a row of :data:`_ITEM_COLUMNS`."""

    return MemoryItem(
        namespace=str(row[0]),
        key=str(row[1]),
        text=str(row[2]),
        metadata=json.loads(row[3]),
        version=int(row[4]),
        created_at=str(row[5]),
        updated_at=str(row[6]),
        expires_at=row[7],
        provenance=Provenance.from_dict(json.loads(row[8])),
    )


def _json(value: Any) -> str:
    """Serialize compactly with sorted keys."""

    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
