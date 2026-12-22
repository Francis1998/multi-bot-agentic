"""Read-only age checks for runs still waiting on a human decision."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing
from itertools import groupby
from pathlib import Path
from typing import TypedDict

from multi_bot_agentic.approval import paused_interrupt
from multi_bot_agentic.event_log import EventRecord
from multi_bot_agentic.tracing.timeline import timestamp_to_unix_nanos

NANOS_PER_SECOND = 1_000_000_000


class OverdueApproval(TypedDict):
    """Public fields only: neither arguments nor their previews belong in CI output."""

    interrupt_id: str
    run_id: str
    tool: str
    age_seconds: int


def _snapshot_identity(path: Path) -> tuple[int, int, int, int]:
    # An immutable SQLite reader creates no sidecars, but cannot see uncheckpointed writes.
    if any(Path(f"{path}{suffix}").exists() for suffix in ("-wal", "-journal")):
        raise ValueError("WAL or journal present; close the log or use a clean SQLite backup")
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _events(db: sqlite3.Connection) -> Iterator[EventRecord]:
    rows = db.execute("SELECT run_id, seq, timestamp, event_type, state, payload_json FROM events ORDER BY run_id, seq")
    previous = None
    expected = 1
    for run_id, seq, timestamp, kind, state, raw in rows:
        if run_id != previous:
            previous, expected = run_id, 1
        if seq != expected:
            raise ValueError(f"damaged event log for run {run_id!r}: expected sequence {expected}")
        expected += 1
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError(f"invalid event payload at sequence {seq}")
        if not isinstance(timestamp, str) or not isinstance(run_id, str):
            raise ValueError(f"invalid timestamp or run id at sequence {seq}")
        yield EventRecord(run_id, seq, timestamp, kind, state, payload)


def overdue_approvals(path: Path, min_age_seconds: int) -> list[OverdueApproval]:
    """Check a closed snapshot at one instant, retaining at most one run's history at a time."""

    if min_age_seconds < 1:
        raise ValueError("minimum age must be positive")
    path = path.resolve(strict=True)
    before = _snapshot_identity(path)
    now = time.time_ns()
    pending = []
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)) as db:
        for run_id, events in groupby(_events(db), key=lambda event: event.run_id):
            record = paused_interrupt(events)
            if record is None or record.decision is not None:
                continue
            requested = timestamp_to_unix_nanos(record.requested_at)
            if now - requested >= min_age_seconds * NANOS_PER_SECOND:
                pending.append((requested, run_id, record.interrupt_id, record.tool))
    if before != _snapshot_identity(path):
        raise ValueError("event log changed during the check; retry with a clean SQLite backup")
    return [
        OverdueApproval(
            interrupt_id=interrupt_id, run_id=run_id, tool=tool, age_seconds=(now - requested) // NANOS_PER_SECOND
        )
        for requested, run_id, interrupt_id, tool in sorted(pending)
    ]


def format_overdue(rows: list[OverdueApproval]) -> str:
    """Escape control characters in log-supplied labels and keep each wait on one line."""

    if not rows:
        return "No overdue approvals."
    table = [("interrupt_id", "run_id", "tool", "age_seconds")]
    for row in rows:
        table.append(
            (
                json.dumps(row["interrupt_id"])[1:-1],
                json.dumps(row["run_id"])[1:-1],
                json.dumps(row["tool"])[1:-1],
                str(row["age_seconds"]),
            )
        )
    widths = [max(map(len, column)) for column in zip(*table, strict=True)]
    return "\n".join(
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip() for row in table
    )
