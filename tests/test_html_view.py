"""Tests for ``view``: one recorded run as a self-contained HTML page."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest

from multi_bot_agentic.cli import build_run_report, main
from multi_bot_agentic.delegation import SpecialistSpec, SubagentDelegationTool
from multi_bot_agentic.event_log import EventRecord, SQLiteEventLog
from multi_bot_agentic.html_view import HEAD_ENTRIES, TAIL_ENTRIES, render_html
from multi_bot_agentic.models import EventType, ModelOutput, ModelRequest, RunState, Usage
from multi_bot_agentic.runner import AgentRunner
from multi_bot_agentic.safety import SafetyPolicy
from multi_bot_agentic.tools.echo import EchoTool
from multi_bot_agentic.tracing.privacy import MAX_CONTENT_CHARS

GOAL = "Create a launch checklist for an AI agent platform"
ROOT = Path(__file__).parents[1]
Event = tuple[RunState, EventType, dict[str, Any]]


class _Parsed(HTMLParser):
    """The elements and the text of a page, as a browser's parser would split them."""

    def __init__(self, page: str) -> None:
        super().__init__()
        self.elements: list[tuple[str, tuple[tuple[str, str | None], ...]]] = []
        self.chunks: list[str] = []
        self.feed(page)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.elements.append((tag, tuple(attrs)))

    def handle_data(self, data: str) -> None:
        if self.elements[-1:] != [("style", ())]:
            self.chunks.append(data)

    @property
    def text(self) -> str:
        """Return the visible text with single spaces."""

        return " ".join(" ".join(self.chunks).split())


def _cli(*args: str, code: int = 0) -> None:
    assert main(list(args)) == code


def _run(log: Path, run_id: str, *args: str, goal: str = GOAL, code: int = 0) -> None:
    _cli("run", "--goal", goal, "--provider", "fake", "--run-id", run_id, "--event-log", str(log), *args, code=code)


def _view(log: Path, run_id: str, *args: str) -> str:
    output = log.parent / f"{run_id}.html"
    _cli("view", "--event-log", str(log), "--run-id", run_id, "--output", str(output), *args)
    return output.read_text(encoding="utf-8")


def _record(log: Path, run_id: str, events: Sequence[Event]) -> None:
    event_log = SQLiteEventLog(log)
    event_log.append_guarded(run_id, events)
    # Fixed times, one second apart, so two runs of the same shape differ only in their text.
    moment = "strftime('%Y-%m-%dT%H:%M:%S+00:00', '2026-12-31', seq || ' seconds')"
    event_log._connection.execute(f"UPDATE events SET timestamp = {moment} WHERE run_id = ?", (run_id,))
    event_log._connection.commit()
    event_log.close()


def _decision(action: str, target: str | None, payload: Mapping[str, Any], text: str = "why") -> dict[str, Any]:
    rationale = {"rule_id": f"rule {text}", "explanation": text, "rejected_actions": [text], "observations_used": []}
    return {"action": action, "target": target, "payload": dict(payload), "rationale": rationale}


def _shaped_run(text: str) -> list[Event]:
    """Return a run with ``text`` in every place a user, a model, a tool, or an approver can write to."""

    tool = f"tool {text}"
    call = _decision("call_tool", tool, {"text": text, text: [text]}, text)
    ask = _decision("call_llm", text, {}, text)
    usage = {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7}
    interrupt = {"interrupt_id": "int-1", "step": 2, "tool": tool, "bot": text, "arguments": {"text": text}}
    decided = {"interrupt_id": "int-1", "tool": tool, "decision": "approved", "decided_by": text, "reason": text}
    check = {"guardrail": text, "passed": False, "action": "warn", "reason": text}
    child = {"child_run_id": text, "specialist_id": text, "depth": 1, "goal": text, "allowed_tools": [text]}
    done = {"child_run_id": text, "specialist_id": text, "state": text, "steps": 1, "total_tokens": 3, "cost_usd": 0.5}
    acting, result = RunState.ACTING, EventType.ACTION_RESULT
    return [
        (RunState.CREATED, EventType.RUN_CREATED, {"goal": text, "provider": text}),
        (RunState.DECIDING, EventType.DECISION, ask),
        (acting, EventType.ACTION_REQUESTED, ask),
        (
            acting,
            EventType.LLM_USAGE,
            {"provider": text, "model": text, "bot": text, "usage": usage, "cost": {"usd": 1.5}},
        ),
        (acting, result, {"kind": "llm", "output": f"TOOL:{text}", "metadata": {"model": text}}),
        (acting, EventType.CHECKPOINT, {"step": 1, "active_bot_id": text}),
        (RunState.DECIDING, EventType.DECISION, call),
        (RunState.AWAITING_APPROVAL, EventType.INTERRUPT, interrupt | {"require_approval": [text], "policy": [text]}),
        (RunState.AWAITING_APPROVAL, EventType.APPROVAL_DECISION, decided | {"arguments": {"text": text}}),
        (acting, EventType.ACTION_REQUESTED, call),
        (acting, EventType.MEMORY_READ, {"op": text, "status": text, "namespace": text, "key": text, "hits": [text]}),
        (acting, EventType.SKILL_LOAD, {"op": "load", "skill": text, "path": text, "status": "ok", "source": text}),
        (acting, EventType.SUBAGENT_DELEGATED, child),
        (acting, EventType.SUBAGENT_COMPLETED, done),
        (acting, result, {"kind": "tool", "tool": tool, "ok": True, "content": text, "metadata": {"mcp_server": text}}),
        (
            acting,
            EventType.GUARDRAIL_RESULT,
            {"stage": text, "target": text, "outcome": "warned", "checks": [check]} | check,
        ),
        (
            acting,
            result,
            {"kind": "handoff", "from_bot": text, "to_bot": text, "summary": text, "allowed_tools": [text]},
        ),
        (acting, EventType.OUTPUT_VALIDATION_FAILED, {"attempt": 1, "errors": [text], "retry": True}),
        (RunState.FAILED, EventType.RUN_FAILED, {"reason": text, "steps": 2}),
    ]


HOSTILE = {
    "script": "</script><script>alert(1)</script>",
    "markup": "</pre></style></title><img src=x onerror=alert(1)><!--",
    "attribute": '" onmouseover="alert(1)" x=\'',
    "entity": "&lt;b&gt;&#60;&quot",
    "bidi": "\u202eevil\u2066\u200f",
    "surrogate": "\ud800 and \udfff",
    "control": "nul\x00 esc\x1b[31m\x85\r",
    "invisible": "a\u200bb\ufeff\U000e0041\uffff",
}


@pytest.mark.parametrize("content", [False, True], ids=["default", "content"])
@pytest.mark.parametrize("text", HOSTILE.values(), ids=HOSTILE)
def test_log_text_never_becomes_markup(tmp_path: Path, text: str, content: bool) -> None:
    """A hostile log gives the same elements and attributes as a harmless one; only the text differs."""

    log = tmp_path / "runs.sqlite"
    _record(log, "harmless", _shaped_run("plain"))
    _record(log, "hostile", _shaped_run(text))
    flags = ["--include-content"] if content else []

    harmless, hostile = _Parsed(_view(log, "harmless", *flags)), _Parsed(_view(log, "hostile", *flags))

    assert hostile.elements == harmless.elements
    assert not re.search(
        "[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff]", hostile.text
    )


def test_hostile_characters_are_shown_by_code_point(tmp_path: Path) -> None:
    log = tmp_path / "runs.sqlite"
    _record(log, "r", _shaped_run("x\u202ey\x00z\ud800"))

    assert "x[U+202E]y[U+0000]z[U+D800]" in _Parsed(_view(log, "r", "--include-content")).text


def test_page_is_self_contained_and_forbids_scripts(tmp_path: Path) -> None:
    log = tmp_path / "runs.sqlite"
    _run(log, "r")
    page = _view(log, "r", "--include-content")

    elements = _Parsed(page).elements
    policy = next(
        dict(attrs)["content"] for tag, attrs in elements if ("http-equiv", "Content-Security-Policy") in attrs
    )
    style = re.search("<style>(.*)</style>", page, re.DOTALL)
    assert style is not None and policy is not None
    digest = base64.b64encode(hashlib.sha256(style.group(1).encode()).digest()).decode()
    assert policy == f"default-src 'none'; style-src 'sha256-{digest}'; base-uri 'none'; form-action 'none'"
    assert not {tag for tag, _ in elements} & {"script", "link", "img", "iframe", "form", "object", "base"}
    names = {name for _, attrs in elements for name, _ in attrs}
    assert not {name for name in names if name.startswith("on") or name in {"src", "style", "srcset"}}
    targets = {dict(attrs)["href"] for tag, attrs in elements if tag == "a"}
    ids = {f"#{dict(attrs)['id']}" for _, attrs in elements if "id" in dict(attrs)}
    assert targets <= ids
    assert "url(" not in page and "@import" not in page


def test_totals_match_the_report_and_run_up_step_by_step(tmp_path: Path) -> None:
    log = tmp_path / "runs.sqlite"
    _run(log, "r")
    event_log = SQLiteEventLog(log)
    events = event_log.list_events("r")
    event_log.close()
    report = build_run_report(events)["runs"][0]

    text = _Parsed(render_html(events, report)).text

    usage = report["usage"]
    running = re.findall(r"Running total after this step(?: \(unchanged\))?: (\d+) model calls?, (\d+) tokens", text)
    assert running == [("1", "83"), ("1", "83"), ("2", "246"), ("2", "246")]
    assert (usage["requests"], usage["total_tokens"]) == (2, 246)
    assert "Rule model.requested-tool : The latest model output requested an allowlisted tool action." in text
    assert render_html(events, report) == render_html(list(reversed(events)), report)


def test_content_is_hidden_by_default_and_redacted_with_the_flag(tmp_path: Path) -> None:
    log = tmp_path / "runs.sqlite"
    goal = "Rotate sk-FAKEdemo0123456789abcdef and tell ops@example.com"
    _run(log, "r", "--require-approval", "checklist", goal=goal, code=3)
    _cli("approve", "--event-log", str(log), "--run-id", "r", "--by", "dana", "--reason", "looks harmless")

    hidden = _view(log, "r")
    shown = _view(log, "r", "--include-content")

    assert "Rotate" not in hidden and "looks harmless" not in hidden
    assert f"Goal: not shown ({len(goal)} characters)." in hidden
    assert "Reason: not shown (14 characters)." in hidden
    assert "Rotate [TOKEN] and tell [EMAIL]" in shown and "looks harmless" in shown
    assert "sk-FAKE" not in shown and "ops@example.com" not in shown


@pytest.mark.parametrize(
    ("result", "shown"),
    [
        ('{"password": ["swordfish"], "user": "dana"}', "[REDACTED]"),
        ('[{"token": {"value": "swordfish"}}]', "[REDACTED]"),
        ('{"user": {"password": ["swordfish"]}, "user": "dana"}', "[repeated keys: only the last value is shown]"),
    ],
)
def test_json_content_is_redacted_by_key(tmp_path: Path, result: str, shown: str) -> None:
    """A secret in a list or an object under a sensitive key is not visible to patterns that scan text."""

    call = _decision("call_tool", "echo", {"text": "x"})
    ask = _decision("call_llm", "fake", {})
    events = [
        *START,
        (RunState.DECIDING, EventType.DECISION, call),
        (RunState.ACTING, EventType.ACTION_REQUESTED, call),
        (RunState.ACTING, EventType.ACTION_RESULT, {"kind": "tool", "tool": "echo", "ok": True, "content": result}),
        (RunState.ACTING, EventType.CHECKPOINT, {"step": 1}),
        (RunState.DECIDING, EventType.DECISION, ask),
        (RunState.ACTING, EventType.ACTION_REQUESTED, ask),
        (RunState.ACTING, EventType.ACTION_RESULT, {"kind": "llm", "output": f"DONE: {result}"}),
        (RunState.SUCCEEDED, EventType.RUN_COMPLETED, {"answer": result, "steps": 2}),
    ]
    log = tmp_path / "runs.sqlite"
    _record(log, "r", events)

    page = _view(log, "r", "--include-content")

    assert "swordfish" not in page
    # The answer, the model's output, and the tool result.
    assert page.count(shown) == 3


def test_harmless_json_is_shown_as_recorded(tmp_path: Path) -> None:
    result = '{"b": 1.50,   "a": [1e3]}'
    log = tmp_path / "runs.sqlite"
    _record(log, "r", [*START, (RunState.SUCCEEDED, EventType.RUN_COMPLETED, {"answer": result, "steps": 0})])

    assert "{&quot;b&quot;: 1.50,   &quot;a&quot;: [1e3]}" in _view(log, "r", "--include-content")


def test_skill_file_names_are_redacted_in_the_step_summary(tmp_path: Path) -> None:
    log = tmp_path / "runs.sqlite"
    call = _decision("call_tool", "read_skill_file", {"text": "x"})
    skill = {
        "op": "read_file",
        "skill": "s",
        "path": "references/ops@example.com.txt",
        "status": "ok",
        "sha256": "0" * 64,
    }
    result = {"kind": "tool", "tool": "read_skill_file", "ok": True, "content": "x", "metadata": {"skill": skill}}
    decided = [(RunState.DECIDING, EventType.DECISION, call), (RunState.ACTING, EventType.ACTION_REQUESTED, call)]
    closed = (RunState.ACTING, EventType.CHECKPOINT, {"step": 1})
    _record(log, "r", [*START, *decided, (RunState.ACTING, EventType.ACTION_RESULT, result), closed])

    page = _view(log, "r", "--include-content")

    assert "ops@example.com" not in page and "references/[EMAIL]" in page


@pytest.mark.parametrize("cached", ["7", [7], True, -7, None])
def test_malformed_cached_tokens_do_not_stop_the_export(tmp_path: Path, cached: Any) -> None:
    ask = _decision("call_llm", "fake", {})
    usage = {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7, "cached_input_tokens": cached}
    log = tmp_path / "runs.sqlite"
    events = [
        *START,
        (RunState.DECIDING, EventType.DECISION, ask),
        (RunState.ACTING, EventType.ACTION_REQUESTED, ask),
        (RunState.ACTING, EventType.LLM_USAGE, {"usage": usage, "cost": {"usd": 1}}),
        (RunState.ACTING, EventType.ACTION_RESULT, {"kind": "llm", "output": "DONE: x"}),
    ]
    _record(log, "r", events)

    assert "5 input tokens, 2 output tokens" in _Parsed(_view(log, "r")).text


def test_table_cells_state_how_many_calls_they_leave_out(tmp_path: Path) -> None:
    """A failed attempt, a complete answer, and one without its input tokens share a row."""

    log = tmp_path / "runs.sqlite"
    events = list(START)
    full = {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7, "cached_input_tokens": 0}
    failed = {"provider": "p", "model": "m", "error_class": "timeout", "attempt": 1, "usage_reported": False}
    for number, usage in enumerate((full, {"output_tokens": 3}), start=1):
        ask = _decision("call_llm", "p", {})
        events.append((RunState.DECIDING, EventType.DECISION, ask))
        events.append((RunState.ACTING, EventType.ACTION_REQUESTED, ask))
        if number == 1:
            events.append((RunState.ACTING, EventType.LLM_ATTEMPT_FAILED, failed | {"next_provider": "p"}))
        events.append(
            (RunState.ACTING, EventType.LLM_USAGE, {"provider": "p", "model": "m", "usage": usage, "cost": {"usd": 1}})
        )
        events.append((RunState.ACTING, EventType.ACTION_RESULT, {"kind": "llm", "output": "x"}))
        events.append((RunState.ACTING, EventType.CHECKPOINT, {"step": number}))
    _record(log, "r", events)

    text = _Parsed(_view(log, "r")).text

    cells = "3 5 + 2 calls not reported 0 5 + 1 call not reported 7 + 2 calls not reported $2 + 1 call not reported"
    assert f"Model: p / m {cells}" in text and f"This run's own calls {cells}" in text


def test_skill_file_names_count_as_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MULTIBOT_FAKE_TOOL", "load_skill")
    log = tmp_path / "runs.sqlite"
    _run(log, "r", "--skills", str(ROOT / "examples/skills"), goal="Write the release notes for 2.4")

    assert "references/style.md" not in _view(log, "r")
    assert "Skill load: <bdi>release-notes" in _view(log, "r")
    assert "references/style.md" in _view(log, "r", "--include-content")


def test_pending_and_decided_approvals_name_the_tool_the_person_and_the_time(tmp_path: Path) -> None:
    log = tmp_path / "runs.sqlite"
    _run(log, "r", "--require-approval", "checklist", code=3)
    waiting = _Parsed(_view(log, "r")).text
    _cli("approve", "--event-log", str(log), "--run-id", "r", "--by", "dana")
    decided = _Parsed(_view(log, "r")).text
    _cli("resume", "--event-log", str(log), "--run-id", "r")
    resumed = _Parsed(_view(log, "r")).text

    assert "Waiting for a human" in waiting and "Nobody has decided yet." in waiting
    assert re.search(
        r"Waiting: step 2 wants to call checklist and asked at \d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}\.", waiting
    )
    assert "Decided, not resumed:" in decided
    assert re.search(r"Approved by dana at \d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}", decided)
    assert "Succeeded" in resumed and "Run resumed" in resumed and "Approved by dana at" in resumed


START: list[Event] = [(RunState.CREATED, EventType.RUN_CREATED, {"goal": "g", "provider": "fake"})]
STOP: dict[str, tuple[list[Event], str]] = {
    "failed": (
        [(RunState.FAILED, EventType.RUN_FAILED, {"reason": "step budget exhausted"})],
        "Reason: step budget exhausted",
    ),
    "cancelled": ([(RunState.CANCELLED, EventType.RUN_CANCELLED, {"reason": "file found"})], "Reason: file found"),
    "limit": (
        [
            (
                RunState.USAGE_LIMIT_EXCEEDED,
                EventType.USAGE_LIMIT_EXCEEDED,
                {"limit": "max_requests", "message": "total_tokens=246 exceeded max_total_tokens=100"},
            )
        ],
        "Reason: total_tokens=246 exceeded max_total_tokens=100",
    ),
    "unfinished": ([], "No end recorded"),
}


@pytest.mark.parametrize(("events", "expected"), STOP.values(), ids=STOP)
def test_every_kind_of_stop_is_explained(tmp_path: Path, events: list[Event], expected: str) -> None:
    log = tmp_path / "runs.sqlite"
    _record(log, "r", START + events)

    assert expected in _Parsed(_view(log, "r")).text


def test_messages_a_provider_or_a_tool_wrote_count_as_content(tmp_path: Path) -> None:
    """Only the kind of failure is shown by default: the text of an exception can repeat the prompt."""

    log = tmp_path / "runs.sqlite"
    echo = "HTTP Error 400: bad prompt 'my secret plan'"
    ask, call = _decision("call_llm", "fake", {}), _decision("call_tool", "echo", {"text": "x"})
    failed = {"kind": "tool", "tool": "echo", "ok": False, "content": "no file my secret plan"}
    events = [
        *START,
        (RunState.DECIDING, EventType.DECISION, call),
        (RunState.ACTING, EventType.ACTION_REQUESTED, call),
        (RunState.ACTING, EventType.ACTION_RESULT, failed),
        (RunState.ACTING, EventType.CHECKPOINT, {"step": 1}),
        (RunState.DECIDING, EventType.DECISION, ask),
        (RunState.ACTING, EventType.ACTION_REQUESTED, ask),
    ]
    _record(log, "old", [*events, (RunState.FAILED, EventType.RUN_FAILED, {"reason": echo})])
    described = {"provider": "fake", "error_class": "http_error", "status": 400, "exception": "HTTPError"}
    reason = "provider fake failed: HTTP Error 400 (HTTPError)"
    _record(
        log, "new", [*events, (RunState.FAILED, EventType.RUN_FAILED, {"reason": reason, "provider_error": described})]
    )

    page = _view(log, "old")
    assert "my secret plan" not in page
    withheld = f"HTTP 400 . Its message is not shown ({len(echo)} characters)."
    text = _Parsed(page).text
    assert f"Reason: {withheld}" in text and f"No answer: {withheld}" in text
    assert "Result: error ( tool_error )." in text and "Error message: not shown (22 characters)." in text
    assert _view(log, "old", "--include-content").count("my secret plan") == 4
    assert f"Reason: {reason}" in _Parsed(_view(log, "new")).text


def test_long_runs_keep_both_ends_and_state_what_is_left_out(tmp_path: Path) -> None:
    steps = 1_000
    result = "r" * (MAX_CONTENT_CHARS + 1_000)
    events = list(START)
    for number in range(1, steps + 1):
        ask = _decision("call_llm", "fake", {})
        events.append((RunState.DECIDING, EventType.DECISION, ask))
        events.append((RunState.ACTING, EventType.ACTION_REQUESTED, ask))
        events.append(
            (
                RunState.ACTING,
                EventType.LLM_USAGE,
                {"usage": {"input_tokens": 1, "output_tokens": 1}, "cost": {"usd": 1}},
            )
        )
        events.append((RunState.ACTING, EventType.ACTION_RESULT, {"kind": "llm", "output": result}))
        events.append((RunState.ACTING, EventType.CHECKPOINT, {"step": number}))
    log = tmp_path / "runs.sqlite"
    _record(log, "r", events)

    page = _view(log, "r", "--include-content")

    text = _Parsed(page).text
    left_out = 2 * steps - HEAD_ENTRIES - TAIL_ENTRIES
    assert (
        f"This run has 2,000 timeline entries. The page shows the first 200 and the last 400; {left_out:,} in" in text
    )
    assert [int(step) for step in re.findall('<li id="step-([0-9]+)"', page)] == [*range(1, 101), *range(801, 1_001)]
    assert f"Cut here: the full text has {len(result):,} characters." in text
    assert "Running total after this step: 1,000 model calls, 2,000 tokens, $1000." in text
    assert "r" * (MAX_CONTENT_CHARS + 1) not in page


def test_fork_shows_its_parent_and_keeps_copied_calls_apart(tmp_path: Path) -> None:
    log = tmp_path / "runs.sqlite"
    _run(log, "base")
    fork = ("--at-step", "1", "--new-run-id", "branch", "--provider", "fake", "--goal", "Create a rollback checklist")
    _cli("fork", "--event-log", str(log), "--run-id", "base", *fork)

    branch = _Parsed(_view(log, "branch")).text

    assert "Forked from base after step 1." in branch
    assert "copied events match the digest recorded at the fork." in branch
    assert "TOOL checklist copied from the parent run" in branch
    own, copied, total = (
        re.search(rf"{label} (\d+) \d+ 0 \d+ (\d+) \$0", branch)
        for label in ("This run's own calls", "Calls copied from the parent run", "Total with copied calls")
    )
    assert own is not None and copied is not None and total is not None
    assert (own.groups(), copied.groups(), total.groups()) == (("2", "270"), ("1", "83"), ("3", "353"))
    assert "Running total after this step (unchanged): 3 model calls, 353 tokens, $0." in branch
    assert "Forks of this run Run After step Changed branch 1 goal" in _Parsed(_view(log, "base")).text


def test_forks_of_forks_name_each_ancestor_with_its_event(tmp_path: Path) -> None:
    log = tmp_path / "runs.sqlite"
    _run(log, "base")
    for parent, child in (("base", "one"), ("one", "two"), ("two", "three")):
        fork = ("--at-step", "1", "--new-run-id", child, "--provider", "fake")
        _cli("fork", "--event-log", str(log), "--run-id", parent, *fork)
    event_log = SQLiteEventLog(log)
    forked = [event.seq for event in event_log.list_events("three") if event.event_type == "run_forked"]
    event_log.close()

    text = _Parsed(_view(log, "three")).text

    assert forked == [1, 2, 3]
    assert re.search(r"This run was forked from two after step 1 #1 at ", text)
    assert re.search(r"two was forked from one after step 1 #2 at ", text)
    assert re.search(r"one was forked from base after step 1 #3 at ", text)


def _steps(page: str) -> dict[int, str]:
    """Return the text of each step of the timeline."""

    parts = re.split(r'<li id="step-(\d+)">', page)[1:]
    return {int(number): _Parsed(part).text for number, part in zip(parts[::2], parts[1::2], strict=True)}


def test_a_step_that_a_limit_cut_off_keeps_its_own_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MULTIBOT_FAKE_FAILURES", "ok,503+billed")
    log = tmp_path / "runs.sqlite"
    _run(log, "r", "--fallback-provider", "fake_backup", "--max-requests", "2", code=5)
    stopped = _view(log, "r")
    monkeypatch.delenv("MULTIBOT_FAKE_FAILURES")
    _cli("resume", "--event-log", str(log), "--run-id", "r", "--max-requests", "9")
    resumed = _steps(_view(log, "r"))

    steps = _steps(stopped)
    assert list(steps) == [1, 2, 3]
    assert "HTTP 503" not in steps[2] and "Usage limit" not in steps[2]
    assert "Step 3: call_llm fake" in steps[3] and "HTTP 503" in steps[3] and "Usage limit max_requests" in steps[3]
    assert "2 finished, step 3 cut off" in _Parsed(stopped).text
    assert "raise it with --max-requests <N>" in _Parsed(stopped).text
    assert list(resumed) == [1, 2, 3, 4]
    assert "HTTP 503" in resumed[3] and "Run resumed" in resumed[3] and "Reply: final answer." in resumed[3]


def test_calls_without_a_usage_record_are_unknown_not_free(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "runs.sqlite"
    monkeypatch.setenv("MULTIBOT_FAKE_FAILURES", "401")
    _run(log, "first", code=2)
    monkeypatch.setenv("MULTIBOT_FAKE_FAILURES", "ok,401")
    _run(log, "second", code=2)

    first, second = _Parsed(_view(log, "first")).text, _Parsed(_view(log, "second")).text

    assert "No model call was recorded" not in first
    assert "Tokens not reported Cost not reported" in first
    assert "Unknown: 1 model call without a usage record." in first
    assert "Running total after this step: 1 model call, tokens not reported, cost not reported." in first
    assert "Tokens 83 + 1 call that reported none Cost $0 + 1 call that reported none" in second


def test_a_cost_limit_without_a_price_is_not_answered_with_a_higher_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MULTIBOT_FAKE_MODEL", "model-without-a-price")
    log = tmp_path / "runs.sqlite"
    _run(log, "r", "--max-cost-usd", "1", code=5)
    hint = "--max-cost-usd cannot be measured for this provider; drop it with --reset-usage-limits"
    assert hint in capsys.readouterr().err

    text = _Parsed(_view(log, "r")).text

    assert hint in text and "higher limit" not in text and "raise it" not in text


def test_fallbacks_guardrails_and_memory_are_part_of_the_timeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "runs.sqlite"
    monkeypatch.setenv("MULTIBOT_FAKE_FAILURES", "503")
    monkeypatch.setenv("MULTIBOT_FAKE_TOOL", "memory_search")
    guardrails = str(ROOT / "examples/guardrails/guardrails.json")
    memory = str(tmp_path / "memory.sqlite")
    _run(log, "r", "--fallback-provider", "fake_backup", "--guardrails", guardrails, "--memory-db", memory)

    text = _Parsed(_view(log, "r")).text

    assert "Attempt 1. Tokens and cost not reported." in text and "No answer: HTTP 503" in text
    assert "answered by fake_backup" in text and "1 (1 reported no usage and may still be billed)" in text
    assert "Guardrails on input : passed" in text
    assert "Memory read: search: 0 hits, live" in text


class _Script:
    """A provider that answers from a list."""

    provider_name = "scripted"

    def __init__(self, *replies: str) -> None:
        self.replies = list(replies)

    def complete(self, request: ModelRequest, timeout_seconds: float) -> ModelOutput:
        del request, timeout_seconds
        usage = Usage(input_tokens=100, output_tokens=20, total_tokens=120)
        return ModelOutput(self.provider_name, self.replies.pop(0), {}, usage=usage, model="gpt-6.3-astra")


def test_delegations_link_the_child_run_without_adding_its_cost(tmp_path: Path) -> None:
    log = tmp_path / "runs.sqlite"
    event_log = SQLiteEventLog(log)
    policy = SafetyPolicy(allowed_tools=frozenset({"delegate", "echo"}))
    writer = SpecialistSpec("writer", "Writer", frozenset({"echo"}), provider=_Script("DONE: notes"))
    delegate = SubagentDelegationTool(
        specialists={"writer": writer},
        default_provider=_Script(),
        event_log=event_log,
        tool_registry={"echo": EchoTool()},
        safety_policy=policy,
        parent_run_id="manager",
    )
    manager = _Script("TOOL:delegate:writer::Draft the notes", "DONE: finished")
    AgentRunner(manager, event_log, {"delegate": delegate, "echo": EchoTool()}, policy).run("Ship it", run_id="manager")
    event_log.close()

    text = _Parsed(_view(log, "manager")).text

    assert "Delegated to sub-agent writer" in text and "Sub-agent writer ended: succeeded" in text
    assert re.search(r"Sub-agent runs started by this run .* writer manager::sub::\S+ succeeded \d+ 120 ", text)
    assert "This run's own calls 2 200" in text and "not part of these totals" in text


def test_view_never_writes_to_the_log(tmp_path: Path) -> None:
    log = tmp_path / "logs" / "runs.sqlite"
    _run(log, "r")
    before = log.read_bytes()
    output = tmp_path / "page.html"

    _cli("view", "--event-log", str(log), "--output", str(output))
    _cli("view", "--event-log", str(log), "--run-id", "nope", "--output", str(output), code=2)

    assert log.read_bytes() == before
    assert [path.name for path in log.parent.iterdir()] == ["runs.sqlite"]


def test_backup_with_unmerged_changes_is_read_without_touching_it(tmp_path: Path) -> None:
    """A copied database can have a WAL without a -shm file; SQLite would create one to read it."""

    log, backup = tmp_path / "runs.sqlite", tmp_path / "backup"
    writer = SQLiteEventLog(log)
    writer.append_guarded("live", START)
    backup.mkdir()
    for name in ("runs.sqlite", "runs.sqlite-wal"):
        (backup / name).write_bytes((tmp_path / name).read_bytes())
    writer.close()
    before = {path.name: path.read_bytes() for path in backup.iterdir()}

    _cli("view", "--event-log", str(backup / "runs.sqlite"), "--output", str(tmp_path / "live.html"))

    assert "No end recorded" in (tmp_path / "live.html").read_text(encoding="utf-8")
    assert {path.name: path.read_bytes() for path in backup.iterdir()} == before


def test_log_written_by_a_short_lived_process_during_the_read_is_read_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The writer is gone before and after the read, so no -wal file gives it away."""

    log = tmp_path / "runs.sqlite"
    _record(log, "r", START)
    read = SQLiteEventLog.list_events
    calls = []

    def interrupted(self: SQLiteEventLog, run_id: str | None = None) -> list[EventRecord]:
        events = read(self, run_id)
        calls.append(run_id)
        if len(calls) == 1:
            writer = SQLiteEventLog(log)
            writer.append("r", RunState.FAILED, EventType.RUN_FAILED, {"reason": "step budget exhausted"})
            writer.close()
        return events

    monkeypatch.setattr(SQLiteEventLog, "list_events", interrupted)
    assert "step budget exhausted" in _view(log, "r")


def test_one_page_shows_one_moment_of_a_live_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "runs.sqlite"
    writer = SQLiteEventLog(log)
    _run(log, "base")
    read = SQLiteEventLog.list_first_events

    def late(self: SQLiteEventLog) -> list[EventRecord]:
        fork = ("--at-step", "1", "--new-run-id", "late", "--provider", "fake")
        _cli("fork", "--event-log", str(log), "--run-id", "base", *fork)
        return read(self)

    monkeypatch.setattr(SQLiteEventLog, "list_first_events", late)
    page = _view(log, "base")
    writer.close()

    assert "Forks of this run" not in page


def test_view_reads_a_run_another_process_is_still_writing(tmp_path: Path) -> None:
    log = tmp_path / "runs.sqlite"
    writer = SQLiteEventLog(log)
    writer.append_guarded("live", START)

    assert "No end recorded" in _view(log, "live")
    writer.close()


@pytest.mark.parametrize(
    "target", ["runs.sqlite", "runs.sqlite-wal", "other.sqlite", "other.sqlite-wal", "Other.sqlite-SHM", "folder"]
)
def test_output_never_replaces_a_database_or_a_folder(
    tmp_path: Path, target: str, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "runs.sqlite"
    _run(log, "r")
    _run(tmp_path / "other.sqlite", "r")
    (tmp_path / "folder").mkdir()
    (tmp_path / "other.sqlite-wal").write_bytes(b"committed rows")
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir() if path.is_file()}

    _cli("view", "--event-log", str(log), "--output", str(tmp_path / target), code=2)

    assert f"--output {tmp_path / target} is" in capsys.readouterr().err
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir() if path.is_file()} == before


@pytest.mark.parametrize("existing", [False, True], ids=["new file", "existing page"])
def test_a_database_created_while_the_page_is_written_survives(
    tmp_path: Path, existing: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    log, target = tmp_path / "runs.sqlite", tmp_path / "target"
    _run(log, "r")
    if existing:
        target.write_text("old page", encoding="utf-8")

    def slow(*args: Any, **options: Any) -> str:
        target.unlink(missing_ok=True)
        _run(target, "other")
        return render_html(*args, **options)

    monkeypatch.setattr("multi_bot_agentic.cli.render_html", slow)
    _cli("view", "--event-log", str(log), "--output", str(target), code=2)

    assert "while the page was being written" in capsys.readouterr().err
    assert target.read_bytes().startswith(b"SQLite format 3")
    assert sorted(path.name for path in tmp_path.iterdir()) == ["runs.sqlite", "target"]


def test_existing_page_is_replaced_whole_or_not_at_all(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "runs.sqlite"
    _run(log, "r")
    page = tmp_path / "r.html"
    page.write_text("old", encoding="utf-8")

    def fail(*_: object) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr("os.replace", fail)
        _cli("view", "--event-log", str(log), "--output", str(page), code=2)
    assert page.read_text(encoding="utf-8") == "old"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["r.html", "runs.sqlite"]

    assert _view(log, "r").startswith("<!DOCTYPE html>")


@pytest.mark.parametrize("payload", ["[]", "{", "[" * 100_000, json.dumps({"usage": {"input_tokens": 5}, "bot": []})])
def test_damaged_events_are_one_line_errors(tmp_path: Path, payload: str, capsys: pytest.CaptureFixture[str]) -> None:
    log = tmp_path / "runs.sqlite"
    _record(log, "r", [*START, (RunState.ACTING, EventType.LLM_USAGE, {})])
    event_log = SQLiteEventLog(log)
    event_log._connection.execute("UPDATE events SET payload_json = ? WHERE seq = 2", (payload,))
    event_log._connection.commit()
    event_log.close()

    _cli("view", "--event-log", str(log), "--output", str(tmp_path / "r.html"), code=2)

    assert capsys.readouterr().err.count("\n") == 1
    assert not (tmp_path / "r.html").exists()
