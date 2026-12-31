"""Render one recorded run as a self-contained HTML page (the ``view`` command).

The page is a step-by-step timeline of the event log: decisions with their rules, model and tool calls,
approvals, guardrails, memory reads, skill loads, delegations, and running token and cost totals. It has no
script, loads nothing, and carries a Content-Security-Policy that forbids both, so it opens offline.

Numbers come from the functions behind ``report``, ``history``, and ``trace``; this module only lays them
out. Everything read from the log is untrusted: it is escaped into text nodes and never placed in an
attribute, an id, a link, or the style sheet. Content (goal, answers, tool arguments and results, ...) is
left out unless ``include_content`` is set, and is always redacted, as in ``trace``.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import os
import re
import sqlite3
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Final

from multi_bot_agentic.approval import InterruptRecord, collect_interrupts
from multi_bot_agentic.event_log import EventRecord, SQLiteEventLog, log_files
from multi_bot_agentic.fork import HistoryStep, RunHistory, build_history
from multi_bot_agentic.structured_output import write_text_atomically
from multi_bot_agentic.tracing.privacy import MAX_CONTENT_CHARS, MAX_ERROR_CHARS, redact_text, redact_value
from multi_bot_agentic.tracing.spans import (
    OTHER_ERROR,
    mcp_identity,
    memory_label,
    memory_operation,
    model_directive,
    run_error_type,
    skill_label,
    tool_arguments,
    tool_error_type,
)
from multi_bot_agentic.tracing.timeline import (
    Approval,
    Checkpoint,
    FinalDecision,
    Fork,
    GuardrailVerdict,
    Handoff,
    ModelCall,
    Outcome,
    OutputValidation,
    Resume,
    RunTimeline,
    Step,
    ToolCall,
    UsageLimitStop,
    nanos_between,
    parse_run,
    select_latest_run,
    timestamp_to_unix_nanos,
)
from multi_bot_agentic.usage import UsageTotals, continue_hint, format_number

# A longer timeline keeps its start and its end (where the run stopped); the page states what it left out.
HEAD_ENTRIES: Final[int] = 200
TAIL_ENTRIES: Final[int] = 400
# Longest identifier (run id, tool, model, bot) shown before it is cut.
MAX_NAME_CHARS: Final[int] = 200
# Longest list of identifiers, such as a bot's tools.
MAX_NAMES: Final[int] = 30
# Rows shown in the tables of forks, sub-agents, models, and bots.
MAX_TABLE_ROWS: Final[int] = 100
_TRUNCATED: Final[str] = "...[truncated]"
# Events shown from the log itself: the typed timeline does not carry them, or not all they record.
_EVENT_ENTRIES: Final[frozenset[str]] = frozenset(
    {"decision", "memory_read", "memory_write", "skill_load", "subagent_delegated", "subagent_completed"}
)
SQLITE_SIDE_FILES: Final[tuple[str, ...]] = ("-wal", "-shm", "-journal")
NOT_REPORTED: Final[str] = "not reported"
# How often a log is read again when a process that started and ended during the read changed it.
READ_ATTEMPTS: Final[int] = 5
_BAR_UNITS: Final[int] = 1000
_EPOCH: Final[datetime] = datetime(1970, 1, 1, tzinfo=timezone.utc)

# Characters that are invisible, reorder text, or are not allowed in HTML. They are shown as [U+XXXX]:
# control characters except tab and newline, bidirectional controls, zero-width space, word joiner and
# other invisible operators, byte order mark, line separators, lone surrogates, tag characters, noncharacters.
_UNSAFE: Final[re.Pattern[str]] = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f\u00ad\u061c\u200b\u200e\u200f\u2028-\u202e\u2060-\u206f\ufeff\ufff9-\ufffb"
    "\ufdd0-\ufdef\ufffe\uffff\ud800-\udfff\U000e0000-\U000e007f]"
)

STATE_TEXT: Final[Mapping[str, tuple[str, str, str]]] = {
    "succeeded": ("good", "Succeeded", "The run finished with an answer."),
    "failed": ("bad", "Failed", "The run stopped with an error."),
    "cancelled": ("warn", "Cancelled", "The run was cancelled before it finished."),
    "output_invalid": ("bad", "Output invalid", "The final answer never matched the run's output schema."),
    "guardrail_tripped": (
        "bad",
        "Stopped by a guardrail",
        "A guardrail stopped the run. It cannot be resumed; fork an earlier step to continue.",
    ),
    "awaiting_approval": ("wait", "Waiting for a human", "The run is paused until a person decides on a tool call."),
    "usage_limit_exceeded": (
        "warn",
        "Stopped at a usage limit",
        "The run reached a limit on its model usage before it was done.",
    ),
    "unfinished": (
        "warn",
        "No end recorded",
        "The log has no final event: the run was still going, or its process stopped.",
    ),
}

STYLE: Final[str] = """
:root{color-scheme:light dark;--bg:#fff;--panel:#f6f8fa;--text:#1c2128;--muted:#57606a;--line:#d0d7de;
--link:#0550ae;--good:#116329;--bad:#a40e26;--warn:#7d4e00;--wait:#6639ba;--bar:#0969da}
@media (prefers-color-scheme:dark){:root{--bg:#0d1117;--panel:#161b22;--text:#e6edf3;--muted:#a3adb8;
--line:#3d444d;--link:#79b8ff;--good:#56d364;--bad:#ff8a80;--warn:#e3b341;--wait:#c8a5ff;--bar:#58a6ff}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:1rem/1.5 system-ui,sans-serif;overflow-wrap:anywhere}
header,main,footer{max-width:64rem;margin:0 auto;padding:1rem}
main{padding-top:0}
main>section:first-child h2{margin-top:.5rem}
h1{font-size:1.5rem;line-height:1.25;margin:0 0 .5rem}
h2{font-size:1.2rem;margin:2rem 0 .5rem}
h3,h4{font-size:1rem;margin:0}
h4,.label{font-size:.95rem;font-weight:600}
p{margin:.4rem 0}
a{color:var(--link)}
a:focus-visible,summary:focus-visible,pre:focus-visible,.scroll:focus-visible{outline:3px solid var(--link);
outline-offset:2px}
.skip{position:absolute;left:-999rem}
.skip:focus{position:static}
nav ul{display:flex;flex-wrap:wrap;gap:.25rem 1.25rem;list-style:none;margin:.75rem 0 0;padding:0}
nav a{display:inline-block;padding:.25rem 0}
.state{display:inline-block;border:2px solid;border-radius:.4rem;padding:.1rem .6rem;font-weight:600}
.good{color:var(--good)}.bad{color:var(--bad)}.warn{color:var(--warn)}.wait{color:var(--wait)}
.muted{color:var(--muted)}
.notice{border-left:.25rem solid var(--line);background:var(--panel);padding:.5rem .75rem;margin:.75rem 0}
dl.facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(9rem,1fr));gap:.75rem 1rem;margin:1rem 0}
dt{color:var(--muted);font-size:.875rem}
dd{margin:0}
pre{background:var(--panel);border:1px solid var(--line);border-radius:.4rem;margin:.25rem 0 .5rem;padding:.6rem;
max-height:24rem;overflow:auto;white-space:pre-wrap;font:.875rem/1.45 ui-monospace,monospace}
.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:.9rem;overflow-wrap:break-word}
caption{text-align:left;color:var(--muted);padding:.25rem 0}
th,td{border-bottom:1px solid var(--line);padding:.35rem .75rem .35rem 0;text-align:left;vertical-align:top}
.num{text-align:right;font-variant-numeric:tabular-nums}
ol.steps,ul.entries{list-style:none;margin:0;padding:0}
.steps>li{border:1px solid var(--line);border-radius:.5rem;margin:.5rem 0}
.steps>li.gap{border-style:dashed;padding:.6rem .75rem;color:var(--muted)}
summary{padding:.6rem .75rem;cursor:pointer}
summary h3{display:inline}
.line{display:flex;flex-wrap:wrap;gap:0 1rem;padding-left:1.1rem;font-size:.9rem}
svg{display:block;width:100%;height:.35rem;margin-top:.4rem}
.track{fill:var(--line)}.bar{fill:var(--bar)}
.body{padding:0 .75rem .6rem}
.entries>li{border-top:1px solid var(--line);padding:.6rem 0}
.total{border-top:1px solid var(--line);padding-top:.6rem;font-size:.9rem}
footer{color:var(--muted);font-size:.875rem;border-top:1px solid var(--line);margin-top:2rem}
@media print{:root{color-scheme:light;--bg:#fff;--panel:#fff;--text:#000;--muted:#444;--line:#999;--link:#000;
--good:#116329;--bad:#a40e26;--warn:#7d4e00;--wait:#6639ba;--bar:#444}nav,.skip{display:none}
details::details-content{content-visibility:visible;block-size:auto}pre{max-height:none}
summary,h2,h3,h4,.label{break-after:avoid}}
""".strip()
_STYLE_HASH: Final[str] = base64.b64encode(hashlib.sha256(STYLE.encode("utf-8")).digest()).decode("ascii")
CONTENT_SECURITY_POLICY: Final[str] = (
    f"default-src 'none'; style-src 'sha256-{_STYLE_HASH}'; base-uri 'none'; form-action 'none'"
)


@dataclass(frozen=True)
class RecordedRun:
    """The events needed to render one run.

    Attributes:
        run_id: The run.
        events: Its events; empty when the log does not hold the run.
        first_events: The first event of every run in the log, to find the run's forks.
    """

    run_id: str
    events: list[EventRecord]
    first_events: list[EventRecord]


@dataclass(frozen=True)
class _ForkPoint:
    """Where copied events end: the fork, the event that recorded it, and the run that was forked."""

    fork: Fork
    event: EventRecord
    run_id: str


@dataclass(frozen=True)
class _Happened:
    """One thing that happened, before it is rendered: an event, a typed timeline step, or the outcome."""

    seq: int
    item: EventRecord | Step | Outcome | _ForkPoint


@dataclass(frozen=True)
class _Spent:
    """Tokens and cost of some model calls, with the calls these numbers leave out.

    Attributes:
        totals: The recorded usage, summed as ``report`` does.
        silent: Failed attempts, counted in ``totals.requests``, that reported no usage.
        unrecorded: Calls without any usage event, such as one that failed in a run without fallback providers.
    """

    totals: UsageTotals = field(default_factory=UsageTotals)
    silent: int = 0
    unrecorded: int = 0

    @property
    def calls(self) -> int:
        """Return the number of model calls."""

        return self.totals.requests + self.unrecorded

    def tokens(self) -> str:
        """Return the total tokens, and how many calls reported none."""

        missing = self.totals.unreported.get("total_tokens", 0) + self.silent + self.unrecorded
        return self._with_missing(_number(self.totals.total_tokens) if self.calls else "0", missing)

    def cost(self) -> str:
        """Return the cost, and how many calls have no price or reported none."""

        if not self.calls:
            return "$0"
        priced = _with_unpriced(self.totals.cost_usd, self.totals.unpriced_requests)
        return self._with_missing(priced, self.silent + self.unrecorded)

    def in_words(self) -> str:
        """Return tokens and cost for a sentence."""

        number, plus, missing = self.tokens().partition(" + ")
        tokens = f"tokens {number}" if number == NOT_REPORTED else f"{number} tokens{plus}{missing}"
        cost = self.cost()
        return f"{tokens}, cost {cost}" if cost == NOT_REPORTED else f"{tokens}, {cost}"

    @staticmethod
    def _with_missing(value: str, missing: int) -> str:
        if not missing or value == NOT_REPORTED:
            return value
        return f"{value} + {_count(missing, 'call')} that reported none"


@dataclass(frozen=True)
class _Entry:
    """One thing that happened, already rendered: a list item inside its step."""

    seq: int
    at: str
    title: str
    body: str = ""
    tone: str = ""


def add_view_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Add the ``view`` subcommand."""

    parser = subparsers.add_parser("view", help="write a recorded run as one HTML page that opens offline")
    parser.add_argument("--event-log", type=Path, required=True, help="sqlite event log path (opened read-only)")
    parser.add_argument("--run-id", default=None, help="run id (default: the most recently active run)")
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        metavar="PATH",
        help="HTML file to write (atomically; replaced if present)",
    )
    parser.add_argument(
        "--include-content",
        action="store_true",
        help="also show the goal, answers, model outputs, tool arguments and results, handoff summaries, and "
        "approval reasons (redacted)",
    )


def load_run(path: Path, run_id: str | None) -> RecordedRun | None:
    """Read one run without writing to the event log.

    Args:
        path: Event log.
        run_id: Run to read, or ``None`` for the most recently active one.

    Returns:
        The run, or ``None`` when no run id was given and the log has no runs.

    Raises:
        OSError: If the log does not exist.
        sqlite3.DatabaseError: If it cannot be read.
        ValueError: If an event is not a JSON object, or other processes changed the log during every attempt.
    """

    for _ in range(READ_ATTEMPTS):
        before = log_files(path)
        try:
            run, consistent = _read_run(path, run_id)
        except (sqlite3.DatabaseError, FileNotFoundError):
            if log_files(path) == before:
                raise
            continue
        if consistent or log_files(path) == before:
            return run
    raise ValueError("other processes keep changing the event log; try again")


def _read_run(path: Path, run_id: str | None) -> tuple[RecordedRun | None, bool]:
    """Read one run, and return whether SQLite kept writers from changing it meanwhile (see :func:`load_run`)."""

    log = SQLiteEventLog.open_read_only(path)
    try:
        selected = run_id if run_id is not None else select_latest_run(log.last_event_timestamps())
        if selected is None:
            return None, log.sees_writers
        run = RecordedRun(selected, log.list_events(selected), log.list_first_events())
    finally:
        log.close()
    for event in (*run.events, *run.first_events):
        if not isinstance(event.payload, dict):
            raise ValueError(f"event {event.seq} of run {event.run_id} is not a JSON object")
    return run, log.sees_writers


def check_page_target(path: Path) -> os.stat_result | None:
    """Refuse an output path that is, or belongs to, a SQLite database such as a memory store or another log.

    Returns:
        The state of the file the page will replace, or ``None`` when there is none (see :func:`write_page`).

    Raises:
        ValueError: If writing to ``path`` could destroy a database.
    """

    names = {path.name.casefold(), path.resolve().name.casefold()}
    if any(name.endswith(SQLITE_SIDE_FILES) for name in names):
        raise ValueError(f"--output {path} is named like a file SQLite keeps beside a database; choose another path")
    if any(Path(f"{path}{suffix}").exists() for suffix in SQLITE_SIDE_FILES):
        raise ValueError(f"--output {path} is a SQLite database; choose another path")
    try:
        state = path.lstat()
    except FileNotFoundError:
        return None
    if path.exists():
        if not path.is_file():
            raise ValueError(f"--output {path} is not a regular file; choose another path")
        with path.open("rb") as stream:
            if stream.read(16) == b"SQLite format 3\x00":
                raise ValueError(f"--output {path} is a SQLite database; choose another path")
    return state


def write_page(path: Path, page: str, replaced: os.stat_result | None) -> None:
    """Write the page as a whole, and only where :func:`check_page_target` found nothing else.

    Args:
        path: HTML file to write.
        page: The page.
        replaced: What :func:`check_page_target` returned for ``path`` before the page was rendered.

    Raises:
        ValueError: If something was created at ``path``, or changed there, since that check.
        OSError: If the file cannot be written.
    """

    changed = f"--output {path} was created or changed by another process while the page was being written"

    def publish(temporary: Path, target: Path) -> None:
        if replaced is not None and os.path.lexists(target):
            if _identity(target.lstat()) != _identity(replaced):
                raise ValueError(changed)
            check_page_target(target)
            os.replace(temporary, target)
            return
        try:
            os.link(temporary, target)
        except FileExistsError as error:
            raise ValueError(changed) from error
        except OSError:
            _create(target, temporary.read_bytes(), changed)

    write_text_atomically(path, page, publish)


def _create(path: Path, data: bytes, exists: str) -> None:
    """Write a new file on a file system without hard links; a reader can see it before it is complete."""

    try:
        handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    except FileExistsError as error:
        raise ValueError(exists) from error
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _identity(state: os.stat_result) -> tuple[int, ...]:
    """Return what tells a file from another, or from a later version of itself."""

    return state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns


def escape_text(text: str) -> str:
    """Escape untrusted text for an HTML text node.

    Characters that are invisible, reorder the text around them, or cannot be encoded are written as
    ``[U+202E]``, so the page shows them and is always valid UTF-8.
    """

    normalized = text.replace("\r\n", "\n")
    return html.escape(_UNSAFE.sub(lambda match: f"[U+{ord(match.group()):04X}]", normalized), quote=True)


def render_html(events: Sequence[EventRecord], report: Mapping[str, Any], *, include_content: bool = False) -> str:
    """Render one run as an HTML document.

    Args:
        events: Every event of exactly one run.
        report: The run's entry of ``build_run_report`` (usage, lineage, and fallback summaries).
        include_content: Show the goal, answers, tool arguments and results, and other content (redacted).

    Returns:
        A complete HTML document; the same events always give the same document.

    Raises:
        TraceInputError: If the events are empty, mix runs, or carry invalid timestamps.
    """

    return _Page(events, report, include_content=include_content).render()


class _Page:
    """Lays out one run."""

    def __init__(self, events: Sequence[EventRecord], report: Mapping[str, Any], *, include_content: bool) -> None:
        self.include_content = include_content
        self.report = report
        self.timeline = parse_run(events)
        self.events = sorted(events, key=lambda event: event.seq)
        self.history = build_history(events)
        self.steps, self.step_ends = _recorded_steps(self.history, self.events)
        self.unrecorded = _calls_without_usage(self.timeline, self.events)
        self.interrupts = {record.interrupt_id: record for record in collect_interrupts(events)}
        self.tone, self.state_label, self.state_text = STATE_TEXT.get(
            self.timeline.final_state, ("warn", self.timeline.final_state, "")
        )

    def render(self) -> str:
        """Return the document."""

        run_id = _name(self.timeline.run_id)
        related = self._related()
        links = [("#summary", "Summary"), ("#usage", "Tokens and cost")]
        links += [("#related", "Related runs")] if related else []
        last = "Last step" if self.timeline.final_state == "succeeded" else "Where it stopped"
        links += [("#timeline", "Timeline"), (f"#step-{self._stop_step()}", last)]
        nav = "".join(f'<li><a href="{target}">{label}</a></li>' for target, label in links)
        return "\n".join(
            [
                "<!DOCTYPE html>",
                '<html lang="en">',
                "<head>",
                '<meta charset="utf-8">',
                f'<meta http-equiv="Content-Security-Policy" content="{CONTENT_SECURITY_POLICY}">',
                '<meta name="referrer" content="no-referrer">',
                '<meta name="viewport" content="width=device-width, initial-scale=1">',
                f"<title>Run {_name(self.timeline.run_id, plain=True)}: {escape_text(self.state_label)}</title>",
                f"<style>{STYLE}</style>",
                "</head>",
                "<body>",
                '<a class="skip" href="#timeline">Skip to the timeline</a>',
                "<header>",
                f"<h1>Run {run_id}</h1>",
                f'<p><span class="state {self.tone}">{escape_text(self.state_label)}</span></p>',
                f'<nav aria-label="On this page"><ul>{nav}</ul></nav>',
                "</header>",
                "<main>",
                self._summary(),
                self._usage(),
                related,
                self._steps(),
                "</main>",
                f"<footer><p>Written by <code>multi-bot-agentic view</code> from {_count(len(self.events), 'event')} "
                "of the run's event log. This page is a copy: it does not change when the run continues. "
                "#N is an event's sequence number, as printed by <code>replay</code>. Times are UTC.</p></footer>",
                "</body>",
                "</html>",
                "",
            ]
        )

    # Summary -----------------------------------------------------------------------------------------

    def _stop_step(self) -> int:
        return self.steps[-1].step

    def _summary(self) -> str:
        """Return why the run stopped, its goal and answer, and the key facts."""

        timeline = self.timeline
        parts = ['<section aria-labelledby="summary"><h2 id="summary">Summary</h2>']
        if self.state_text:
            parts.append(f"<p>{self.state_text}</p>")
        parts.append(self._stop_reason())
        if not self.include_content:
            parts.append(
                '<p class="notice">Content is left out: the goal, answers, model outputs, tool arguments and results, '
                "handoff summaries, approval reasons, and the messages of failed calls. Write the page again "
                "with <code>--include-content</code> to show the content, redacted.</p>"
            )
        parts.append(self._content("Goal", timeline.goal))
        if timeline.outcome is not None and timeline.outcome.answer is not None:
            parts.append(self._content("Answer", timeline.outcome.answer))
        start, end = nanos_between(timeline.started_at, timeline.ended_at)
        usage = self._spent(self.events)
        models = [_mapping(row) for row in _list(self.report.get("usage"), "by_model")]
        names = sorted({str(row["model"]) for row in models if row.get("model") is not None})
        cut_off = self._stop_step() > self.history.last_step
        finished = f" finished, step {self._stop_step()} cut off" if cut_off else ""
        copied = ", copied calls included" if timeline.fork is not None else ""
        facts = [
            ("Provider", _name(timeline.provider or "not recorded")),
            ("Model", _names(names) or "not recorded"),
            ("Steps", f"{self.history.last_step:,}{finished}"),
            ("Duration, first to last event", _duration(end - start)),
            ("Started", _time(timeline.started_at)),
            ("Last event", _time(timeline.ended_at)),
            (f"Tokens{copied}", usage.tokens()),
            (f"Cost{copied}", usage.cost()),
        ]
        fallback = self.report.get("fallback")
        if isinstance(fallback, Mapping):
            providers = _names(_list(fallback, "providers")) or "none configured"
            facts.append(("Fallback providers", providers))
            unbilled = fallback.get("attempts_without_usage")
            note = f" ({unbilled:,} reported no usage and may still be billed)" if unbilled else ""
            facts.append(("Failed attempts", f"{len(_list(fallback, 'failed_attempts')):,}{note}"))
        parts.append(_facts(facts))
        parts.append("</section>")
        return "\n".join(part for part in parts if part)

    def _stop_reason(self) -> str:
        """Return the recorded reason and, for a paused run, what it waits for."""

        timeline, step = self.timeline, self._stop_step()
        link = f'<a href="#step-{step}">step {step}</a>'
        paused = next((record for record in self.interrupts.values() if record.paused), None)
        if timeline.awaiting_approval and paused is not None:
            asked = f"{link} wants to call {_name(paused.tool)} and asked at {_time(paused.requested_at)}."
            if paused.decision is None:
                return (
                    f'<p class="notice"><strong>Waiting:</strong> {asked} Nobody has decided yet. Decide with '
                    "<code>multi-bot-agentic approve</code> or <code>reject</code>, then run <code>resume</code>.</p>"
                )
            return (
                f'<p class="notice"><strong>Decided, not resumed:</strong> {asked} {self._decided(paused)}. '
                "Run <code>multi-bot-agentic resume</code> to continue.</p>"
            )
        stops = [item for item in timeline.steps if isinstance(item, UsageLimitStop)]
        reason = _limit_message(stops[-1]) if timeline.usage_limit_exceeded and stops else self._outcome_reason()
        if reason:
            how = ""
            if timeline.usage_limit_exceeded and stops:
                hint = _name(continue_hint(stops[-1].limit, stops[-1].value))
                how = f"<p>To continue with <code>multi-bot-agentic resume</code>: {hint}.</p>"
            return f"<p><strong>Reason:</strong> {reason} (last step: {link})</p>{how}"
        return f"<p>Last step: {link}.</p>"

    def _outcome_reason(self) -> str:
        """Return why the run ended, or only the kind of failure when a provider or a tool wrote the text.

        A run that failed on an exception records the exception's text, and a provider's can repeat the prompt.
        """

        outcome = self.timeline.outcome
        if outcome is None or not outcome.reason:
            return ""
        if self.include_content or self._runner_wrote_reason(outcome.reason):
            return _message(outcome.reason)
        return self._withheld(run_error_type(self.timeline) or OTHER_ERROR, outcome.reason)

    def _runner_wrote_reason(self, reason: str) -> bool:
        """Return whether the runner composed the failure reason from fixed words, names, and status codes."""

        outcome = self.timeline.outcome
        if outcome is None or outcome.state != "failed" or reason == "step budget exhausted":
            return True
        ended = next(event for event in self.events if event.seq == outcome.seq)
        calls = [step for step in self.timeline.steps if isinstance(step, ModelCall)]
        return isinstance(ended.payload.get("provider_error"), Mapping) or (
            # Every attempt of a run with fallback providers is recorded with its kind of failure.
            bool(calls) and calls[-1].error_type is not None
        )

    def _withheld(self, kind: str, message: str) -> str:
        """Return the kind of a failure whose message is content."""

        shown = "not classified" if kind == OTHER_ERROR else f"HTTP {kind}" if kind.isdigit() else kind
        return f"{_name(shown)}. Its message is not shown ({_count(len(message), 'character')})."

    def _spent(self, events: Sequence[EventRecord], before: _Spent | None = None) -> _Spent:
        """Return what ``events`` add to ``before``. All events of a fork include the calls it inherited."""

        spent = before or _Spent()
        totals, silent, unrecorded = spent.totals, spent.silent, spent.unrecorded
        for event in events:
            totals = totals.add_event(event)
            silent += _is_silent(event)
            if event.seq in self.unrecorded:
                unrecorded += 1
        return _Spent(totals, silent, unrecorded)

    def _usage(self) -> str:
        """Return tokens and cost by model and by bot, as computed by ``report``."""

        usage = _mapping(self.report.get("usage"))
        parts = ['<section aria-labelledby="usage"><h2 id="usage">Tokens and cost</h2>']
        spent = self._spent(self.events)
        if not spent.calls:
            return parts[0] + "\n<p>No model call was recorded.</p>\n</section>"
        rows: list[list[str]] = []
        by_bot = False
        boundary = self.timeline.inherited_through_seq
        silent = [event for event in self.events if _is_silent(event)]
        own = [event.payload for event in silent if event.seq > boundary]
        for title, key in (("model", "by_model"), ("bot", "by_bot")):
            entries = [_mapping(row) for row in _list(usage, key)]
            by_bot = key == "by_bot" and any(entry.get("bot") is not None for entry in entries)
            if key == "by_bot" and not by_bot:
                continue
            for entry in entries[:MAX_TABLE_ROWS]:
                label = entry.get(title)
                shown = _name(str(label)) if label is not None else f"no {title} recorded"
                if key == "by_model":
                    shown = f"{_name(str(entry.get('provider')))} / {shown}"
                names = ("provider", "model") if key == "by_model" else ("bot",)
                missing = sum(all(payload.get(name) == entry.get(name) for name in names) for payload in own)
                rows.append([f"{title.capitalize()}: {shown}", *_usage_cells(entry, missing)])
        rows.append(["This run's own calls", *_usage_cells(usage, len(own))])
        copied = (("Calls copied from the parent run", "inherited", len(silent) - len(own)),)
        for label, key, missing in (*copied, ("Total with copied calls", "running", len(silent))):
            if isinstance(usage.get(key), Mapping):
                rows.append([label, *_usage_cells(usage[key], missing)])
        head = ("Calls of", "Calls", "Input", "Cached", "Output", "Total tokens", "Cost")
        note = " Rows by bot count the same calls as rows by model." if by_bot else ""
        if any(len(_list(usage, key)) > MAX_TABLE_ROWS for key in ("by_model", "by_bot")):
            note += f" Only the first {MAX_TABLE_ROWS} models and bots are listed."
        if spent.totals.requests:
            parts.append(_table(f"Cached tokens are part of the input.{note}", head, rows))
        unknown = [f"{_count(spent.unrecorded, 'model call')} without a usage record"] if spent.unrecorded else []
        unknown += [f"{_count(spent.silent, 'failed call')} that reported no usage"] if spent.silent else []
        if unknown:
            parts.append(
                f"<p>Unknown: {' and '.join(unknown)}. No total includes their tokens and cost, and the provider may "
                "still bill for them.</p>"
            )
        if self._has_children():
            parts.append(
                "<p>Sub-agent runs record their own calls. Their tokens and cost are listed under Related runs and are "
                "not part of these totals.</p>"
            )
        parts.append("</section>")
        return "\n".join(parts)

    # Related runs ------------------------------------------------------------------------------------

    def _has_children(self) -> bool:
        return any(event.event_type == "subagent_delegated" for event in self.events)

    def _related(self) -> str:
        """Return the fork parent, the forks of this run, and its sub-agent runs."""

        parts: list[str] = []
        lineage = _mapping(self.report.get("lineage"))
        parent = lineage.get("parent")
        if isinstance(parent, Mapping):
            verified = parent.get("inherited_events_verified") is True
            digest = "match" if verified else '<strong class="bad">do not match</strong>'
            parts.append(
                f"<p>Forked from {_name(str(parent.get('parent_run_id')))} after step "
                f"{_number(parent.get('fork_step'))}. {_number(parent.get('inherited_events'))} copied events {digest} "
                "the digest recorded at the fork. Copied steps are marked, and their times are when the fork was "
                "created.</p>"
            )
        children = [_mapping(child) for child in _list(lineage, "children")]
        if children:
            rows = [
                [
                    _name(str(child.get("run_id"))),
                    _number(child.get("fork_step")),
                    _names(sorted(_mapping(child.get("overrides")))) or "nothing",
                ]
                for child in children[:MAX_TABLE_ROWS]
            ]
            parts.append(_table(_shown("Forks of this run", len(children)), ("Run", "After step", "Changed"), rows))
        delegated = [event.payload for event in self.events if event.event_type == "subagent_delegated"]
        if delegated:
            finished = {
                str(event.payload.get("child_run_id")): event.payload
                for event in self.events
                if event.event_type == "subagent_completed"
            }
            rows = []
            for payload in delegated[:MAX_TABLE_ROWS]:
                child_id = str(payload.get("child_run_id"))
                result = finished.get(child_id, {})
                rows.append(
                    [
                        _name(str(payload.get("specialist_id"))),
                        _name(child_id),
                        _name(str(result.get("state", "not finished"))),
                        _number(result.get("steps")),
                        _number(result.get("total_tokens")),
                        _usd(result.get("cost_usd")),
                    ]
                )
            head = ("Specialist", "Run", "State", "Steps", "Tokens", "Cost")
            parts.append(_table(_shown("Sub-agent runs started by this run", len(delegated)), head, rows))
        if not parts:
            return ""
        return "\n".join(
            ['<section aria-labelledby="related"><h2 id="related">Related runs</h2>', *parts, "</section>"]
        )

    # Timeline ----------------------------------------------------------------------------------------

    def _steps(self) -> str:
        """Return every step with what happened in it, or the start and the end of a long run."""

        steps = self.steps
        happened = self._happened()
        long = len(happened) > HEAD_ENTRIES + TAIL_ENTRIES
        omitted = happened[HEAD_ENTRIES : len(happened) - TAIL_ENTRIES] if long else []
        left_out = {id(item) for item in omitted}
        groups = _by_step(self.step_ends, happened)
        event_groups = _by_step(self.step_ends, self.events)
        run_start, run_end = nanos_between(self.timeline.started_at, self.timeline.ended_at)
        totals = _Spent()
        items: list[str] = []
        gap_marked = False
        for step, group, events in zip(steps, groups, event_groups, strict=True):
            before = totals
            totals = self._spent(events, before)
            shown = [self._entry(item) for item in group if id(item) not in left_out]
            if group and not shown:
                if not gap_marked:
                    items.append(f'<li class="gap">{_count(len(omitted), "entry")} left out here.</li>')
                    gap_marked = True
                continue
            if step.step == 0 and not group and len(steps) > 1:
                continue
            items.append(self._step(step, shown, len(group) - len(shown), events, before, totals, run_start, run_end))
        parts = [
            '<section aria-labelledby="timeline"><h2 id="timeline">Timeline</h2>',
            '<p class="muted">Open a step to see its decision and what it did. The bar shows when the step ran within '
            "the run.</p>",
        ]
        if omitted:
            parts.append(
                f'<p class="notice">This run has {_count(len(happened), "timeline entry")}. The page shows the first '
                f"{HEAD_ENTRIES:,} and the last {TAIL_ENTRIES:,}; <strong>{len(omitted):,} in between are left out"
                f"</strong> (events #{omitted[0].seq} to #{omitted[-1].seq}). Totals still count them. "
                "<code>multi-bot-agentic replay</code> prints every event.</p>"
            )
        parts += ['<ol class="steps">', *items, "</ol>", "</section>"]
        return "\n".join(parts)

    def _step(
        self,
        step: HistoryStep,
        entries: Sequence[_Entry],
        missing: int,
        events: Sequence[EventRecord],
        before: _Spent,
        after: _Spent,
        run_start: int,
        run_end: int,
    ) -> str:
        """Return one step as a disclosure: closed unless the run stopped there or something went wrong."""

        last = step.step == self._stop_step()
        title = "Start" if step.step == 0 else f"Step {step.step}: {_name(step.action or 'no decision recorded')}"
        if step.target is not None:
            title += f" {_name(step.target)}"
        if step.answered_by is not None:
            title += f", answered by {_name(step.answered_by)}"
        outcome = step.outcome
        if not self.include_content and step.action == "call_tool":
            # For a skill file the outcome names the file, which counts as content.
            outcome = outcome.partition(" (")[0]
        line = [f"<span>{_name(redact_text(outcome))}</span>"] if step.step else []
        if step.bot is not None:
            line.append(f'<span class="muted">bot {_name(step.bot)}</span>')
        if step.inherited:
            line.append('<span class="muted">copied from the parent run</span>')
        bar = ""
        if events:
            start, end = nanos_between(events[0].timestamp, events[-1].timestamp)
            line.append(f'<span class="muted">{_duration(end - start)}</span>')
            bar = _bar(start - run_start, end - run_start, run_end - run_start)
        spent = self._spent(events)
        if spent.calls:
            line.append(f'<span class="muted">{spent.in_words()}</span>')
        if last:
            line.append(f'<strong class="{self.tone}">{escape_text(self.state_label)}</strong>')
        opened = " open" if last or any(entry.tone in {"bad", "warn"} for entry in entries) else ""
        body = [f'<ul class="entries">{"".join(_item(entry) for entry in entries)}</ul>'] if entries else []
        if missing:
            body.append(f'<p class="muted">{_count(missing, "entry")} of this step left out.</p>')
        if after.calls:
            changed = "" if after != before else " (unchanged)"
            body.append(
                f'<p class="total">Running total after this step{changed}: {_count(after.calls, "model call")}, '
                f"{after.in_words()}.</p>"
            )
        return (
            f'<li id="step-{step.step}"><details{opened}><summary><h3>{title}</h3>'
            f'<span class="line">{"".join(line)}</span>{bar}</summary>'
            f'<div class="body">{"".join(body)}</div></details></li>'
        )

    def _happened(self) -> list[_Happened]:
        """Return everything the timeline can show, in event order, before any of it is rendered."""

        items: list[_Happened] = [
            _Happened(event.seq, event) for event in self.events if event.event_type in _EVENT_ENTRIES
        ]
        for step in self.timeline.steps:
            if isinstance(step, (ModelCall, ToolCall)):
                items.append(_Happened(step.requested_seq, step))
            elif not isinstance(step, (Checkpoint, FinalDecision, Fork)):
                items.append(_Happened(step.seq, step))
        items += [_Happened(point.fork.seq, point) for point in self._fork_points()]
        if self.timeline.outcome is not None:
            items.append(_Happened(self.timeline.outcome.seq, self.timeline.outcome))
        # The sort is stable, so a decision event stays ahead of a refused handoff that shares its number.
        return sorted(items, key=lambda item: item.seq)

    def _fork_points(self) -> list[_ForkPoint]:
        """Return this run's fork point and those of its ancestors, whose ``run_forked`` events it copied."""

        forks = [step for step in self.timeline.steps if isinstance(step, Fork)]
        points: list[_ForkPoint] = []
        run_id = self.timeline.run_id
        for event in self.events:
            if event.event_type != "run_forked":
                continue
            fork = next((item for item in forks if item.seq == event.seq + item.inherited_events), None)
            if fork is not None:
                forks.remove(fork)
                points.append(_ForkPoint(fork, event, run_id))
            # A copied fork event belongs to the parent: the next one tells where that parent was forked from.
            run_id = str(event.payload.get("parent_run_id"))
        # Oldest first where several end at the same event.
        return points[::-1]

    def _entry(self, happened: _Happened) -> _Entry:
        """Render one item."""

        item = happened.item
        if isinstance(item, EventRecord):
            return self._event_entry(item)
        if isinstance(item, _ForkPoint):
            fork, whose = item.fork, "This run" if item.fork.own else _name(item.run_id)
            title = f"{whose} was forked from {_name(fork.parent_run_id)} after step {fork.fork_step}"
            changed = _names(fork.overrides) or "nothing"
            body = f"<p>{_count(fork.inherited_events, 'event')} copied. Changed: {changed}.</p>"
            return _Entry(item.event.seq, item.event.timestamp, title, body)
        if isinstance(item, Outcome):
            reason = f"<p>{self._outcome_reason()}</p>" if item.reason else ""
            return _Entry(item.seq, item.at, f"Run ended: {_name(item.state)}", reason, self.tone)
        return self._step_entry(item)

    def _event_entry(self, event: EventRecord) -> _Entry:
        """Return the entry of an event the typed timeline does not carry."""

        payload = event.payload
        kind = event.event_type
        if kind == "decision":
            return _decision_entry(event)
        if kind in {"memory_read", "memory_write"}:
            hits = payload.get("hits")
            label = memory_label({**payload, "hits": len(hits)} if isinstance(hits, list) else payload)
            body = _recorded_from(payload)
            if self.include_content:
                where = [
                    f"{name} {_name(redact_text(str(payload[name])))}"
                    for name in ("namespace", "key")
                    if payload.get(name)
                ]
                body += f"<p>{', '.join(where)}</p>" if where else ""
            verb = "read" if kind == "memory_read" else "write"
            return _Entry(event.seq, event.timestamp, f"Memory {verb}: {_name(label)}", body)
        if kind == "skill_load":
            failed = payload.get("status") != "ok"
            name = _name(skill_label(payload)) if not failed else _name(redact_text(str(payload.get("skill"))))
            body = _recorded_from(payload)
            if failed:
                body += f"<p>Status: {_name(str(payload.get('status')))}</p>"
            if payload.get("path") is not None:
                body += self._content("File", str(payload.get("path")))
            return _Entry(event.seq, event.timestamp, f"Skill load: {name}", body, "bad" if failed else "")
        if kind == "subagent_delegated":
            tools = _names(_list(payload, "allowed_tools")) or "none"
            child = _name(str(payload.get("child_run_id")))
            body = f"<p>Run {child}, depth {_number(payload.get('depth'))}. Tools: {tools}.</p>"
            body += self._content("Sub-agent goal", payload.get("goal"))
            return _Entry(
                event.seq, event.timestamp, f"Delegated to sub-agent {_name(str(payload.get('specialist_id')))}", body
            )
        if kind == "subagent_completed":
            state = str(payload.get("state"))
            body = (
                f"<p>{_number(payload.get('steps'))} steps, {_number(payload.get('total_tokens'))} tokens, "
                f"{_usd(payload.get('cost_usd'))}, recorded in run {_name(str(payload.get('child_run_id')))}.</p>"
            )
            title = f"Sub-agent {_name(str(payload.get('specialist_id')))} ended: {_name(state)}"
            return _Entry(event.seq, event.timestamp, title, body, "" if state == "succeeded" else "bad")
        raise ValueError(f"no view for event type {kind}")

    def _step_entry(self, item: Step) -> _Entry:
        """Return the entry of one typed timeline step."""

        if isinstance(item, ModelCall):
            return self._model_call(item)
        if isinstance(item, ToolCall):
            return self._tool_call(item)
        if isinstance(item, Approval):
            return self._approval(item)
        if isinstance(item, GuardrailVerdict):
            return self._guardrail(item)
        if isinstance(item, Handoff):
            source = _name(item.from_bot) if item.from_bot is not None else "the start bot"
            verb = "Handoff" if item.completed else "Handoff refused"
            tools = _names(item.allowed_tools)
            body = f"<p>Tools of {_name(item.to_bot)}: {tools}.</p>" if tools else ""
            body += self._content("Summary", item.summary)
            title = f"{verb}: {source} to {_name(item.to_bot)}"
            return _Entry(item.seq, item.at, title, body, "" if item.completed else "bad")
        if isinstance(item, OutputValidation):
            attempt = "" if item.attempt is None else f" (answer {item.attempt})"
            if item.valid:
                return _Entry(item.seq, item.at, f"Final answer matches the output schema{attempt}", "", "good")
            body = self._content("Validation errors", "\n".join(item.errors))
            retry = "The model gets another try." if item.retry else "No tries are left."
            title = f"Final answer does not match the output schema{attempt}: {_count(len(item.errors), 'error')}"
            return _Entry(item.seq, item.at, title, f"<p>{retry}</p>{body}", "warn" if item.retry else "bad")
        if isinstance(item, UsageLimitStop):
            return _Entry(
                item.seq, item.at, f"Usage limit {_name(item.limit)}", f"<p>{_limit_message(item)}</p>", "warn"
            )
        if isinstance(item, Resume):
            return _Entry(item.seq, item.at, "Run resumed")
        raise TypeError(f"no view for {type(item).__name__}")

    def _model_call(self, call: ModelCall) -> _Entry:
        """Return a model call with its tokens, cost, time, and result."""

        model = call.model or call.metadata.get("model")
        title = f"Model call: {_name(call.provider)}" + (f" / {_name(str(model))}" if model else "")
        start, end = nanos_between(call.started_at, call.ended_at)
        usage = call.usage or {}
        attempt = f"Attempt {call.attempt}. " if call.attempt is not None else ""
        if call.usage is None and call.cost_usd is None:
            spent = "Tokens and cost not reported."
        else:
            cached = usage.get("cached_input_tokens")
            cached = cached if isinstance(cached, int) and not isinstance(cached, bool) and cached > 0 else None
            spent = (
                f"{_number(usage.get('input_tokens'))} input tokens{f' ({cached:,} cached)' if cached else ''}, "
                f"{_number(usage.get('output_tokens'))} output tokens, "
                f"{'no known price' if call.cost_usd is None else f'cost {_usd(call.cost_usd)}'}."
            )
        body = f"<p>{attempt}{spent} Took {_duration(end - start)}.</p>"
        tone = ""
        if call.output is not None:
            reply = {"tool": "asks for a tool", "handoff": "asks for a handoff", "done": "final answer", "text": "text"}
            body += f"<p>Reply: {reply[model_directive(call.output)[0]]}.</p>" + self._content("Output", call.output)
        elif call.failure is not None:
            tone = "bad"
            # Without a recorded kind of failure, the text is the failure reason of the run.
            known = call.error_type is not None or call.interrupted
            body += f"<p>No answer: {_message(call.failure) if known else self._outcome_reason()}</p>"
        else:
            tone = "warn"
            body += "<p>No result was recorded.</p>"
        return _Entry(call.requested_seq, call.started_at, title, body, tone)

    def _tool_call(self, call: ToolCall) -> _Entry:
        """Return a tool call with its arguments and result."""

        mcp = mcp_identity(call)
        title = f"Tool call: {_name(call.tool)}" + (f" (MCP server {_name(mcp[0])})" if mcp is not None else "")
        start, end = nanos_between(call.started_at, call.ended_at)
        error_type = tool_error_type(call)
        memory = memory_operation(call)
        tone, result = "", "ok"
        if call.ok:
            result = "ok, but a guardrail withheld the result from the model" if call.withheld else "ok"
        elif error_type is not None:
            tone, result = "bad", f"error ({_name(error_type)})"
        else:
            tone, result = "warn", "no result was recorded"
        if memory is not None and call.ok:
            result += f" ({_name(memory_label(memory))})"
        body = f"<p>Result: {result}. Took {_duration(end - start)}.</p>"
        body += self._content("Arguments", json.dumps(redact_value(tool_arguments(call)), indent=2, ensure_ascii=False))
        if call.ok:
            body += self._content("Tool result", call.content)
        elif call.interrupted:
            body += f"<p>{_message(str(call.failure))}</p>"
        else:
            body += self._content("Error message", call.content or call.failure)
        return _Entry(call.requested_seq, call.started_at, title, body, tone)

    def _approval(self, item: Approval) -> _Entry:
        """Return an approval request, or the decision with who made it, when, and why."""

        record = self.interrupts.get(item.request_id) if item.request_id is not None else None
        if item.status == "pending":
            waiting = record is None or (record.paused and record.decision is None)
            body = ""
            if record is not None:
                policy = _names(record.policy)
                body = f"<p>Approval policy: {policy or 'not recorded'}. Status: {record.status}.</p>"
                body += self._content("Arguments", _json(record.arguments))
            title = f"Paused: {_name(item.tool)} needs a human decision"
            return _Entry(item.seq, item.at, title, body, "warn" if waiting else "")
        if record is None or record.decision is None:
            return _Entry(item.seq, item.at, f"Approval of {_name(item.tool)}: {_name(item.status)}")
        decision = record.decision
        body = f"<p>{self._decided(record)}.</p>" + self._content("Reason", decision.reason)
        if decision.arguments is not None:
            body += "<p>The person changed the arguments.</p>" + self._content(
                "New arguments", _json(decision.arguments)
            )
        tone = "good" if record.status == "approved" else "warn"
        return _Entry(item.seq, item.at, f"Human decision on {_name(item.tool)}: {_name(item.status)}", body, tone)

    @staticmethod
    def _decided(record: InterruptRecord) -> str:
        """Return who decided what, and when."""

        if record.decision is None:
            return "Nobody has decided yet"
        decision = record.decision
        verb = decision.decision.value.capitalize()
        return f"{verb} by {_name(decision.decided_by)} at {_time(decision.decided_at)}"

    def _guardrail(self, item: GuardrailVerdict) -> _Entry:
        """Return the guardrails checked at one stage."""

        target = f" of {_name(item.target)}" if item.target is not None else ""
        names = _names(item.names) or "none"
        body = f"<p>Checked: {names}. Failed: {item.failed}.</p>"
        if item.guardrail is not None:
            body += (
                f"<p>{_name(item.guardrail)} decided the outcome (action {_name(item.action or 'not recorded')}).</p>"
            )
            body += self._content("Guardrail reason", item.reason)
        tone = {"passed": "", "warned": "warn"}.get(item.outcome, "bad")
        stage = item.stage.replace("_", " ")
        return _Entry(item.seq, item.at, f"Guardrails on {_name(stage)}{target}: {_name(item.outcome)}", body, tone)

    def _content(self, label: str, text: Any) -> str:
        """Return redacted content, cut with its real length stated, or only its length by default."""

        if not isinstance(text, str) or not text:
            return ""
        size = _count(len(text), "character")
        if not self.include_content:
            return f'<p class="muted">{label}: not shown ({size}).</p>'
        redacted = _redact_content(text)
        cut = redacted.endswith(_TRUNCATED) and max(len(text), len(redacted)) > MAX_CONTENT_CHARS
        note = f'<p class="muted">Cut here: the full text has {size}.</p>' if cut else ""
        return f'<p class="label">{label}</p><pre dir="auto" tabindex="0">{escape_text(redacted)}</pre>{note}'


def _recorded_steps(history: RunHistory, events: Sequence[EventRecord]) -> tuple[list[HistoryStep], list[int | None]]:
    """Return the steps of ``history`` and the event that first ended each one.

    A step that a usage limit cut off is not in the history, which lists finished steps and the paused or
    failed one; it is added here, so its calls are not shown under the step before it. ``event_seq`` of a
    history step can be a later checkpoint that repeats the same state, for example after such a stop.
    """

    first_ends: dict[int, int] = {}
    for event in events:
        step = event.payload.get("step")
        if event.event_type == "run_created":
            first_ends.setdefault(0, event.seq)
        elif event.event_type == "checkpoint" and isinstance(step, int) and not event.payload.get("interrupt_id"):
            first_ends.setdefault(step, event.seq)
    steps = list(history.steps) or [HistoryStep(0, None, None, None, None, "start", False, False, None)]
    ends = [None if step.event_seq is None else first_ends.get(step.step, step.event_seq) for step in steps]
    last = ends[-1]
    if last is not None:
        rest = [event for event in events if event.seq > last]
        decision = next((event.payload for event in reversed(rest) if event.event_type == "decision"), None)
        if decision is not None or any(event.event_type == "usage_limit_exceeded" for event in rest):
            decided = decision or {}
            action, target = decided.get("action"), decided.get("target")
            rule = _mapping(decided.get("rationale")).get("rule_id")
            cut_off = HistoryStep(
                step=steps[-1].step + 1,
                bot=None,
                action=action if isinstance(action, str) else None,
                target=target if isinstance(target, str) else None,
                rule_id=rule if isinstance(rule, str) else None,
                outcome="not finished",
                forkable=False,
                inherited=False,
                event_seq=None,
            )
            steps.append(cut_off)
            ends.append(None)
    return steps, ends


def _calls_without_usage(timeline: RunTimeline, events: Sequence[EventRecord]) -> frozenset[int]:
    """Return the first event of every model call that has neither a usage event nor a recorded failure."""

    recorded = [event.seq for event in events if event.event_type in {"llm_usage", "llm_attempt_failed"}]
    starts = sorted(step.requested_seq for step in timeline.steps if isinstance(step, ModelCall))
    missing = set()
    for start, following in zip(starts, [*starts[1:], events[-1].seq], strict=False):
        index = bisect_right(recorded, start)
        if index == len(recorded) or recorded[index] > following:
            missing.add(start)
    return frozenset(missing)


def _redact_content(text: str) -> str:
    """Redact text, and the JSON document in it, if any, by its keys as well.

    Patterns in plain text do not cover a list or an object under a key such as ``password``. A document without
    such a key is shown as it was recorded.
    """

    start = min((index for index in (text.find("{"), text.find("[")) if index >= 0), default=-1)
    end = max(text.rfind("}"), text.rfind("]"))
    if 0 <= start < end:
        repeated: list[bool] = []

        def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
            if len(dict(items)) != len(items):
                repeated.append(True)
            return dict(items)

        try:
            document = json.loads(text[start : end + 1], object_pairs_hook=pairs)
        except (ValueError, RecursionError):
            return redact_text(text)
        redacted = redact_value(document)
        if repeated or redacted != document:
            # Python keeps the last value of a repeated key, so the earlier ones could not be checked.
            note = "\n[repeated keys: only the last value is shown]" if repeated else ""
            text = text[:start] + json.dumps(redacted, indent=2, ensure_ascii=False) + text[end + 1 :] + note
    return redact_text(text)


def _by_step(ends: Sequence[int | None], items: Sequence[Any]) -> list[list[Any]]:
    """Split items with a ``seq`` into the steps whose end they come before; the rest join the last step."""

    groups: list[list[Any]] = [[] for _ in ends]
    index = 0
    for item in items:
        while index < len(ends) - 1:
            end = ends[index]
            if end is None or item.seq <= end:
                break
            index += 1
        groups[index].append(item)
    return groups


def _decision_entry(event: EventRecord) -> _Entry:
    """Return a decision with its rule and rationale."""

    payload = event.payload
    rationale = _mapping(payload.get("rationale"))
    title = f"Decision: {_name(str(payload.get('action')))}"
    if isinstance(payload.get("target"), str):
        title += f" {_name(payload['target'])}"
    explanation = _message(str(rationale.get("explanation") or "no rationale recorded"))
    body = f"<p>Rule {_name(str(rationale.get('rule_id')))}: {explanation}</p>"
    rejected = _names(_list(rationale, "rejected_actions"))
    if rejected:
        body += f'<p class="muted">Not chosen: {rejected}.</p>'
    return _Entry(event.seq, event.timestamp, title, body)


def _recorded_from(payload: Mapping[str, Any]) -> str:
    """Return where a fork found a result it reused instead of asking again."""

    origin = payload.get("recorded_from")
    if not isinstance(origin, Mapping):
        return ""
    return f"<p>Reused from run {_name(str(origin.get('run_id')))}, event #{_number(origin.get('seq'))}.</p>"


def _item(entry: _Entry) -> str:
    """Return an entry as a list item."""

    tone = f' class="{entry.tone}"' if entry.tone else ""
    return f'<li><h4{tone}>{entry.title}</h4><p class="muted">#{entry.seq} at {_time(entry.at)}</p>{entry.body}</li>'


def _bar(start: int, end: int, total: int) -> str:
    """Return a step's place in the run as a small bar (decorative: the duration is in the text)."""

    left = _BAR_UNITS * max(0, start) // total if total > 0 else 0
    right = _BAR_UNITS * max(0, end) // total if total > 0 else _BAR_UNITS
    left = min(left, _BAR_UNITS - 4)
    width = max(4, min(right, _BAR_UNITS) - left)
    return (
        f'<svg viewBox="0 0 {_BAR_UNITS} 6" preserveAspectRatio="none" aria-hidden="true" focusable="false">'
        f'<rect class="track" y="2" width="{_BAR_UNITS}" height="2"/>'
        f'<rect class="bar" x="{left}" width="{width}" height="6"/></svg>'
    )


def _facts(facts: Sequence[tuple[str, str]]) -> str:
    """Return a description list of labels and rendered values."""

    return (
        '<dl class="facts">' + "".join(f"<div><dt>{name}</dt><dd>{value}</dd></div>" for name, value in facts) + "</dl>"
    )


def _table(caption: str, head: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    """Return a table whose first column names the row; it scrolls sideways on a narrow screen."""

    numeric = {"Calls", "Input", "Cached", "Output", "Total tokens", "Cost", "Steps", "Tokens", "After step"}
    kinds = [' class="num"' if name in numeric else "" for name in head]
    header = "".join(f'<th scope="col"{kind}>{name}</th>' for name, kind in zip(head, kinds, strict=True))
    body = "".join(
        f'<tr><th scope="row">{row[0]}</th>'
        + "".join(f"<td{kind}>{cell}</td>" for cell, kind in zip(row[1:], kinds[1:], strict=True))
        + "</tr>"
        for row in rows
    )
    return (
        '<div class="scroll" tabindex="0" role="group" aria-label="Scrollable table">'
        f"<table><caption>{caption}</caption>"
        f"<thead><tr>{header}</tr></thead><tbody>{body}</tbody></table></div>"
    )


def _shown(caption: str, total: int) -> str:
    """Return a table caption that states how many rows were left out, if any."""

    return caption if total <= MAX_TABLE_ROWS else f"{caption} (first {MAX_TABLE_ROWS} of {total:,})"


def _is_silent(event: EventRecord) -> bool:
    """Return whether the event is a failed attempt that ``report`` counts as a call without tokens or cost."""

    return event.event_type == "llm_attempt_failed" and event.payload.get("usage_reported") is not True


def _usage_cells(row: Mapping[str, Any], silent: int) -> list[str]:
    """Return calls, tokens, and cost of one row of ``report``'s usage, with the calls each number leaves out."""

    unreported = _mapping(row.get("unreported"))

    def partial(value: str, missing: int) -> str:
        return value if not missing or value == NOT_REPORTED else f"{value} + {_count(missing, 'call')} not reported"

    def tokens(name: str) -> str:
        return partial(_number(row.get(name)), int(unreported.get(name, 0)) + silent)

    cost = _with_unpriced(row.get("cost_usd"), row.get("unpriced_requests"))
    return [
        _number(row.get("requests")),
        tokens("input_tokens"),
        _number(row.get("cached_input_tokens")),
        tokens("output_tokens"),
        tokens("total_tokens"),
        partial(cost, silent),
    ]


def _with_unpriced(cost: Any, unpriced: Any) -> str:
    """Return a cost and how many calls it leaves out."""

    if not isinstance(unpriced, int) or unpriced <= 0:
        return _usd(cost)
    calls = _count(unpriced, "call")
    return f"{calls} without a price" if cost is None else f"{_usd(cost)} + {calls} without a price"


def _usd(value: Any) -> str:
    """Return a recorded USD amount."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return NOT_REPORTED
    return f"${format_number(value)}"


def _number(value: Any) -> str:
    """Return a recorded counter with thousands separators."""

    return f"{value:,}" if isinstance(value, int) and not isinstance(value, bool) else NOT_REPORTED


def _count(number: int, noun: str) -> str:
    """Return ``1 call``, ``2 calls``, or ``2 entries``."""

    if number != 1:
        noun = f"{noun[:-1]}ies" if noun.endswith("ry") else f"{noun}s"
    return f"{number:,} {noun}"


def _duration(nanos: int) -> str:
    """Return a duration in the largest useful unit."""

    millis = nanos // 1_000_000
    if millis < 1_000:
        return f"{nanos / 1_000_000:.1f} ms" if millis < 10 else f"{millis} ms"
    if millis < 60_000:
        return f"{millis / 1_000:.1f} s"
    minutes, seconds = divmod(millis // 1_000, 60)
    hours, minutes = divmod(minutes, 60)
    if not hours:
        return f"{minutes} min {seconds} s"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} h" if days else f"{hours} h {minutes} min"


def _time(timestamp: str) -> str:
    """Return an event timestamp in UTC; one that is not ISO 8601 is shown as recorded."""

    try:
        moment = _EPOCH + timedelta(microseconds=timestamp_to_unix_nanos(timestamp) // 1_000)
    except (ValueError, OverflowError):
        return _name(timestamp)
    return f"{moment:%Y-%m-%d %H:%M:%S}.{moment.microsecond // 1_000:03d}"


def _name(text: str, *, plain: bool = False) -> str:
    """Return an identifier from the log, isolated from the text direction around it and cut when very long."""

    shown = escape_text(text[:MAX_NAME_CHARS])
    if len(text) > MAX_NAME_CHARS:
        shown += f"... ({len(text):,} characters)"
    return shown if plain else f"<bdi>{shown}</bdi>"


def _names(names: Sequence[Any]) -> str:
    """Return identifiers separated by commas, with the number left out of a very long list."""

    shown = ", ".join(_name(str(name)) for name in names[:MAX_NAMES])
    return shown if len(names) <= MAX_NAMES else f"{shown}, and {len(names) - MAX_NAMES:,} more"


def _limit_message(stop: UsageLimitStop) -> str:
    """Return which usage limit was reached. Not redacted: ``total_tokens=246`` would read as a secret."""

    return _name(stop.message or f"{stop.limit} reached")


def _message(text: str) -> str:
    """Return a sentence the runner wrote, or any message with content: redacted and cut."""

    shown = f"<bdi>{escape_text(redact_text(text, MAX_ERROR_CHARS))}</bdi>"
    return f"{shown} (cut from {len(text):,} characters)" if len(text) > MAX_ERROR_CHARS else shown


def _json(value: Mapping[str, Any]) -> str:
    """Return redacted arguments as readable JSON."""

    return json.dumps(redact_value(value), indent=2, ensure_ascii=False)


def _mapping(value: Any) -> Mapping[str, Any]:
    """Return a JSON object, or an empty one."""

    return value if isinstance(value, Mapping) else {}


def _list(value: Any, key: str) -> list[Any]:
    """Return the array under ``key`` of a JSON object, or an empty one."""

    item = _mapping(value).get(key)
    return item if isinstance(item, list) else []
