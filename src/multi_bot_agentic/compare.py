"""Compare the control paths of two recorded runs, never their prompts or raw payloads."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, get_args

from multi_bot_agentic.event_log import EventRecord
from multi_bot_agentic.fork import RUN_FORKED, HistoryStep, RunHistory, build_history, inherited_events_intact
from multi_bot_agentic.models import DecisionAction, EventType


@dataclass(frozen=True)
class RunSummary:
    run_id: str
    final_state: str
    parent_run_id: str | None
    fork_step: int | None

    @classmethod
    def from_history(cls, history: RunHistory) -> RunSummary:
        lineage = history.lineage
        return cls(
            history.run_id,
            history.final_state,
            lineage.parent_run_id if lineage else None,
            lineage.fork_step if lineage else None,
        )


@dataclass(frozen=True)
class StepDifference:
    step: int
    fields: tuple[str, ...]
    left: dict[str, str | None] | None
    right: dict[str, str | None] | None


@dataclass(frozen=True)
class Comparison:
    left: RunSummary
    right: RunSummary
    differences: tuple[StepDifference, ...]

    @property
    def equal(self) -> bool:
        return not self.differences and self.left.final_state == self.right.final_state

    @property
    def first_divergence_step(self) -> int | None:
        return self.differences[0].step if self.differences else None

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "equal": self.equal, "first_divergence_step": self.first_divergence_step}


def _decision(step: HistoryStep) -> dict[str, str | None]:
    # History names a proposed tool/bot only if it was used later. A shorter fork can
    # therefore render the very same inherited reply differently. Compare the directive
    # here and the actual target at the step where the runner chooses it.
    outcome = step.outcome
    if step.action == "call_llm" and outcome.startswith(("TOOL ", "HANDOFF ")):
        outcome = outcome.partition(" ")[0]
    decision = {
        "bot": step.bot,
        "action": step.action,
        "target": step.target,
        "rule_id": step.rule_id,
        "outcome": outcome,
    }
    # Only when a fallback provider answered, so other runs compare as before.
    return decision if step.answered_by is None else {**decision, "answered_by": step.answered_by}


def compare_histories(left: RunHistory, right: RunHistory) -> Comparison:
    """Align by logical step, ignoring step zero (setup), provenance and event offsets."""

    baseline = {s.step: _decision(s) for s in left.steps if s.step}
    candidate = {s.step: _decision(s) for s in right.steps if s.step}
    changes = []
    for step in sorted(baseline.keys() | candidate.keys()):
        a, b = baseline.get(step), candidate.get(step)
        if a == b:
            continue
        fields = (
            ("presence",)
            if a is None or b is None
            else tuple(k for k in dict.fromkeys((*a, *b)) if a.get(k) != b.get(k))
        )
        changes.append(StepDifference(step, fields, a, b))
    return Comparison(RunSummary.from_history(left), RunSummary.from_history(right), tuple(changes))


def _valid_decision(payload: dict[str, Any]) -> bool:
    """Check the fields history would otherwise silently coerce to missing values."""

    action = payload.get("action")
    rationale = payload.get("rationale")
    if action not in get_args(DecisionAction) or not isinstance(rationale, dict):
        return False
    rule = rationale.get("rule_id")
    if not isinstance(rule, str) or not rule.strip():
        return False
    target = payload.get("target")
    if action in ("call_llm", "call_tool", "handoff"):
        return isinstance(target, str) and bool(target.strip())
    return target is None


def _history(db: sqlite3.Connection, run_id: str) -> RunHistory:
    rows = db.execute(
        "SELECT seq, timestamp, event_type, state, payload_json FROM events WHERE run_id = ? ORDER BY seq", (run_id,)
    )
    events: list[EventRecord] = []
    for expected, (seq, timestamp, kind, state, raw) in enumerate(rows, start=1):
        if seq != expected:
            raise ValueError(f"damaged event log for run {run_id!r}: expected sequence {expected}")
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError(f"invalid event payload at sequence {seq}")
        if kind == EventType.DECISION.value:
            # History keeps only the last pending decision. Even a resumed attempt
            # records a new state transition before deciding again.
            if events and events[-1].event_type == kind:
                raise ValueError(f"consecutive decisions in run {run_id!r} at sequence {seq}")
            if not _valid_decision(payload):
                raise ValueError(f"invalid decision in run {run_id!r} at sequence {seq}")
        events.append(EventRecord(run_id, seq, timestamp, kind, state, payload))
    if not events:
        raise ValueError(f"unknown run {run_id!r}")
    history = build_history(events)
    if events[0].event_type == RUN_FORKED and (
        history.lineage is None or not inherited_events_intact(events, history.lineage)
    ):
        raise ValueError(f"damaged lineage or inherited events in run {run_id!r}")
    return history


def _require_closed_log(path: Path) -> None:
    # Immutable SQLite reads create no sidecars but cannot see uncheckpointed WAL data.
    if any(Path(f"{path}{suffix}").exists() for suffix in ("-wal", "-journal")):
        raise ValueError("WAL or journal present; close the log or compare a clean SQLite backup")


def compare_runs(path: Path, left: str, right: str) -> Comparison:
    """Read a closed SQLite snapshot without initializing a writer or changing its files."""

    path = path.resolve(strict=True)
    _require_closed_log(path)
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)) as db:
        result = compare_histories(_history(db, left), _history(db, right))
    _require_closed_log(path)
    return result


def _display(value: str | None) -> str:
    return "-" if value is None else json.dumps(value)[1:-1]


def format_comparison(result: Comparison) -> str:
    """Show the changed fields side by side, including the surviving side of missing steps."""

    lines = []
    for label, run in (("left", result.left), ("right", result.right)):
        line = f"{label}: {_display(run.run_id)} ({run.final_state})"
        if run.parent_run_id is not None:
            line += f" from {_display(run.parent_run_id)} after step {run.fork_step}"
        lines.append(line)
    if not result.differences:
        lines.append("No differences" if result.equal else "Only the final state differs")
        return "\n".join(lines)
    lines.append(f"First divergence: step {result.first_divergence_step}")
    rows = [("step", "field", "left", "right")]
    for change in result.differences:
        a, b = change.left, change.right
        fields = change.fields if a and b else tuple(k for k, v in (a or b or {}).items() if v is not None)
        for field in fields:
            rows.append(
                (
                    str(change.step),
                    field,
                    _display(a.get(field)) if a else "<absent>",
                    _display(b.get(field)) if b else "<absent>",
                )
            )
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    for row in rows:
        lines.append("  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip())
    return "\n".join(lines)
