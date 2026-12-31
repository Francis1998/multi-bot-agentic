"""Durable sqlite event log for replayable agent runs."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import sqlite3
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from multi_bot_agentic.models import EventType, RunState

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
  run_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  timestamp TEXT NOT NULL,
  event_type TEXT NOT NULL,
  state TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  PRIMARY KEY (run_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_events_run_id_seq ON events (run_id, seq);

CREATE TABLE IF NOT EXISTS run_leases (
  run_id TEXT PRIMARY KEY,
  token TEXT NOT NULL,
  pid INTEGER NOT NULL,
  host TEXT NOT NULL,
  acquired_at TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class EventRecord:
    """One durable event-log entry."""

    run_id: str
    seq: int
    timestamp: str
    event_type: str
    state: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class RunLease:
    """A process's exclusive claim on continuing a run: only the holder appends the run's next steps.

    Attributes:
        run_id: Run identifier.
        token: Random identifier of this claim; only its holder releases it.
        pid: Process id of the holder.
        host: Host name of the holder.
        acquired_at: When the claim was taken (UTC, ISO 8601).
    """

    run_id: str
    token: str
    pid: int
    host: str
    acquired_at: str

    def holder_alive(self) -> bool:
        """Return ``False`` only when the holder is known to have exited.

        A holder on this host is probed by its pid. This process (another thread or runner) and a holder
        on another host count as alive, so a lease is never taken from an owner that may still be running.
        """

        if self.host != socket.gethostname() or self.pid == os.getpid():
            return True
        if os.name == "nt":
            # os.kill(pid, 0) would terminate the process on Windows.
            return True
        try:
            os.kill(self.pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            # For example PermissionError: the pid exists but belongs to another user.
            return True
        return True


def log_in_use(path: Path) -> bool:
    """Return whether SQLite's ``-wal`` or ``-journal`` file exists: a process has the log open, or crashed."""

    path = path.resolve()
    return any(Path(f"{path}{suffix}").exists() for suffix in ("-wal", "-journal"))


def log_files(path: Path) -> tuple[tuple[int, ...] | None, ...]:
    """Return what tells the current files of a log from any later version of them."""

    path = path.resolve()
    states: list[tuple[int, ...] | None] = []
    for suffix in ("", "-wal", "-journal"):
        try:
            state = os.stat(f"{path}{suffix}")
        except FileNotFoundError:
            states.append(None)
        else:
            states.append((state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns, state.st_ctime_ns))
    return tuple(states)


def _copy_database(path: Path, folder: Path) -> Path:
    """Copy a database with its ``-wal`` or ``-journal`` file into ``folder``, and return the copy's path."""

    for suffix in ("-wal", "-journal", ""):
        source = Path(f"{path}{suffix}")
        if source.exists():
            shutil.copyfile(source, folder / source.name)
    return folder / path.name


class SQLiteEventLog:
    """Append-only sqlite event log with per-run monotonic sequence numbers."""

    # Holds the copy that a log opened with open_read_only is read from, if it needed one.
    _copy: tempfile.TemporaryDirectory[str] | None = None
    # False for a log read as immutable or copied: SQLite then does not notice a process that writes meanwhile.
    sees_writers: bool = True
    # Set by __init__ only: a log opened with open_read_only takes no leases.
    _lease_prefix: str = ""

    def __init__(self, path: Path, *, lease_prefix: str = "") -> None:
        """Initialize the event log.

        Args:
            path: Path to sqlite database.
            lease_prefix: Start of the token of every lease taken through this object, so its owner can tell its
                leases from those of other programs.
        """

        self._lease_prefix = lease_prefix

        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._connection = sqlite3.connect(path)
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.executescript(SCHEMA_SQL)
        self._connection.commit()

    @classmethod
    def open_read_only(cls, path: Path) -> SQLiteEventLog:
        """Open an existing event log for reading without creating, migrating, or writing anything.

        A closed log (no ``-wal`` or ``-journal`` file beside it) is opened as immutable, so SQLite creates no
        such file either. A log another process has open is read through its WAL. A copied or crashed log, whose
        WAL has no ``-shm`` file beside it, is read from a temporary copy, because SQLite would create that file.

        Everything read until :meth:`close` comes from the moment of the first read. That is only certain when
        ``sees_writers`` is true; otherwise compare :func:`log_files` before and after reading.

        Args:
            path: Path to an existing sqlite database.

        Raises:
            OSError: If the file does not exist.
            sqlite3.DatabaseError: If it cannot be opened.
        """

        path = path.resolve(strict=True)
        log = cls.__new__(cls)
        log.path = path
        log.sees_writers = False
        if not log_in_use(path):
            source = f"{path.as_uri()}?mode=ro&immutable=1"
        elif Path(f"{path}-shm").exists():
            source = f"{path.as_uri()}?mode=ro"
            log.sees_writers = True
        else:
            log._copy = tempfile.TemporaryDirectory(prefix="multi-bot-agentic-")
            source = _copy_database(path, Path(log._copy.name)).as_uri()
        try:
            log._connection = sqlite3.connect(source, uri=True)
            log._connection.execute("BEGIN")
        except BaseException:
            if log._copy is not None:
                log._copy.cleanup()
            raise
        return log

    def append(
        self,
        run_id: str,
        state: RunState,
        event_type: EventType,
        payload: dict[str, Any],
    ) -> EventRecord:
        """Append one event and return the persisted record.

        Args:
            run_id: Run identifier.
            state: State at event time.
            event_type: Event category.
            payload: JSON-serializable payload.

        Returns:
            Persisted event record.
        """

        record = self._insert(run_id, state, event_type, payload)
        self._connection.commit()
        return record

    def append_guarded(
        self,
        run_id: str,
        entries: Sequence[tuple[RunState, EventType, dict[str, Any]]],
        guard: Callable[[list[EventRecord]], None] | None = None,
    ) -> list[EventRecord]:
        """Atomically check a run's events and append events, or append nothing.

        The check and the inserts run in one ``BEGIN IMMEDIATE`` transaction, which holds
        SQLite's write lock, so two processes cannot both pass the same check (for example two
        decisions on one interrupt, or two resumes executing one approved tool call). Without a
        guard the events are still all-or-nothing: a process that dies midway leaves none of them.

        Args:
            run_id: Run identifier.
            entries: ``(state, event_type, payload)`` of each event to append, in order.
            guard: Called with the run's events; raises to abort without appending. ``None`` skips
                the check.

        Returns:
            The persisted records.
        """

        if self._connection.in_transaction:
            self._connection.commit()
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            if guard is not None:
                guard(self.list_events(run_id))
            records = [self._insert(run_id, state, event_type, payload) for state, event_type, payload in entries]
        except BaseException:
            self._connection.rollback()
            raise
        self._connection.commit()
        return records

    def acquire_lease(self, run_id: str) -> tuple[RunLease, bool]:
        """Atomically make this process the only one continuing ``run_id``.

        The check and the claim run in one ``BEGIN IMMEDIATE`` transaction, so two processes cannot
        both take a run's lease. A lease whose holder has exited (it died without releasing it) is taken
        over, so a crashed run can still be resumed.

        Args:
            run_id: Run identifier.

        Returns:
            ``(lease, True)`` when this process now holds the run, or ``(holder, False)`` with the lease
            of the live process that does (then nothing was written).
        """

        if self._connection.in_transaction:
            self._connection.commit()
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            row = self._connection.execute(
                "SELECT token, pid, host, acquired_at FROM run_leases WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is not None:
                holder = RunLease(run_id, str(row[0]), int(row[1]), str(row[2]), str(row[3]))
                if holder.holder_alive():
                    self._connection.rollback()
                    return holder, False
            lease = RunLease(
                run_id=run_id,
                token=f"{self._lease_prefix}{uuid4().hex}",
                pid=os.getpid(),
                host=socket.gethostname(),
                acquired_at=datetime.now(timezone.utc).isoformat(),
            )
            self._connection.execute(
                "INSERT OR REPLACE INTO run_leases (run_id, token, pid, host, acquired_at) VALUES (?, ?, ?, ?, ?)",
                (lease.run_id, lease.token, lease.pid, lease.host, lease.acquired_at),
            )
        except BaseException:
            self._connection.rollback()
            raise
        self._connection.commit()
        return lease, True

    def current_lease(self, run_id: str) -> RunLease | None:
        """Return the lease recorded for ``run_id``, if any (its holder may have exited: see ``holder_alive``)."""

        row = self._connection.execute(
            "SELECT token, pid, host, acquired_at FROM run_leases WHERE run_id = ?", (run_id,)
        ).fetchone()
        return None if row is None else RunLease(run_id, str(row[0]), int(row[1]), str(row[2]), str(row[3]))

    def release_lease(self, lease: RunLease) -> None:
        """Give up a lease taken with :meth:`acquire_lease`.

        Best effort: a lease that cannot be deleted here is taken over once this process has exited.

        Args:
            lease: The lease to release.
        """

        with contextlib.suppress(sqlite3.Error):
            self._connection.execute(
                "DELETE FROM run_leases WHERE run_id = ? AND token = ?", (lease.run_id, lease.token)
            )
            self._connection.commit()

    def _insert(self, run_id: str, state: RunState, event_type: EventType, payload: dict[str, Any]) -> EventRecord:
        """Insert one event without committing."""

        seq = self._next_sequence(run_id)
        timestamp = datetime.now(timezone.utc).isoformat()
        payload_json = json.dumps(payload, sort_keys=True)
        self._connection.execute(
            """
            INSERT INTO events (run_id, seq, timestamp, event_type, state, payload_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (run_id, seq, timestamp, event_type.value, state.value, payload_json),
        )
        return EventRecord(
            run_id=run_id,
            seq=seq,
            timestamp=timestamp,
            event_type=event_type.value,
            state=state.value,
            payload=payload,
        )

    def list_events(self, run_id: str | None = None) -> list[EventRecord]:
        """List events ordered by run and sequence.

        Args:
            run_id: Optional run identifier filter.

        Returns:
            Ordered event records.
        """

        if run_id is None:
            cursor = self._connection.execute(
                "SELECT run_id, seq, timestamp, event_type, state, payload_json FROM events ORDER BY run_id, seq"
            )
        else:
            cursor = self._connection.execute(
                "SELECT run_id, seq, timestamp, event_type, state, payload_json FROM events "
                "WHERE run_id = ? ORDER BY seq",
                (run_id,),
            )
        return _records(cursor)

    def list_first_events(self) -> list[EventRecord]:
        """Return the first event of every run, which records the parent of a fork, ordered by run."""

        return _records(
            self._connection.execute(
                "SELECT run_id, seq, timestamp, event_type, state, payload_json FROM events "
                "WHERE seq = 1 ORDER BY run_id"
            )
        )

    def close(self) -> None:
        """Close the sqlite connection."""

        self._connection.close()
        if self._copy is not None:
            self._copy.cleanup()

    def last_event_timestamps(self) -> dict[str, str]:
        """Return each run's latest event timestamp (the event with the highest sequence number).

        Returns:
            Timestamps keyed by run id; empty when the log has no events.
        """

        cursor = self._connection.execute(
            "SELECT events.run_id, events.timestamp FROM events "
            "JOIN (SELECT run_id, MAX(seq) AS seq FROM events GROUP BY run_id) AS latest "
            "ON events.run_id = latest.run_id AND events.seq = latest.seq"
        )
        return {str(row[0]): str(row[1]) for row in cursor.fetchall()}

    def _next_sequence(self, run_id: str) -> int:
        """Return the next sequence number for a run.

        Args:
            run_id: Run identifier.

        Returns:
            Next event sequence number.
        """

        row = self._connection.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM events WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        return int(row[0])


def _records(cursor: sqlite3.Cursor) -> list[EventRecord]:
    """Read ``(run_id, seq, timestamp, event_type, state, payload_json)`` rows as event records."""

    return [
        EventRecord(
            run_id=row[0],
            seq=row[1],
            timestamp=row[2],
            event_type=row[3],
            state=row[4],
            payload=json.loads(row[5]),
        )
        for row in cursor.fetchall()
    ]
