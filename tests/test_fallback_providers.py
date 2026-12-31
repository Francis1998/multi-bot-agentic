"""Fallback providers: failure classes, attempts in the log, usage and limits, resume, fork, trace, compare, CLI."""

from __future__ import annotations

import errno
import http.client
import json
import socket
import ssl
import sys
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from email.message import Message
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
from pathlib import Path
from threading import Thread
from typing import Any
from urllib.error import HTTPError, URLError

import pytest

from multi_bot_agentic.cli import build_run_report, main
from multi_bot_agentic.compare import compare_histories
from multi_bot_agentic.event_log import EventRecord, SQLiteEventLog
from multi_bot_agentic.fork import build_history
from multi_bot_agentic.llm.base import BilledCallError, LLMAdapter, ProviderCallError
from multi_bot_agentic.llm.claude_code_cli import ClaudeCodeCLIAdapter
from multi_bot_agentic.llm.fake import FakeLLMAdapter
from multi_bot_agentic.llm.fallback import classify_error
from multi_bot_agentic.llm.http import post_json
from multi_bot_agentic.llm.openai import OpenAIAdapter
from multi_bot_agentic.models import (
    EventType,
    ModelOutput,
    ModelRequest,
    Observation,
    RunState,
    ToolInvocation,
    ToolResult,
)
from multi_bot_agentic.pricing import PriceTable
from multi_bot_agentic.runner import AgentRunner
from multi_bot_agentic.safety import SafetyPolicy
from multi_bot_agentic.tracing import build_trace, parse_run, render_mermaid, render_otlp_json
from multi_bot_agentic.tracing.timeline import ModelCall
from multi_bot_agentic.usage import UsageLimits, UsageTotals

GOAL = "Create a launch checklist"
REQUEST = ModelRequest(goal=GOAL, observations=(Observation(source="user", content=GOAL),))
PRIMARY_MODEL = "gpt-6.2-sol"
BACKUP_MODEL = "gpt-6.3-astra"


class Checklist:
    name = "checklist"
    description = "offline checklist"

    def execute(self, invocation: ToolInvocation) -> ToolResult:
        return ToolResult(tool_name=self.name, ok=True, content="- one\n- two")


class SpyProvider(FakeLLMAdapter):
    """Fake provider that records the timeout of every call and can act before one."""

    def __init__(self, name: str, *failures: str, model: str = "fake", before: Callable[[int], None] | None = None):
        super().__init__(model=model, provider_name=name, failures=failures)
        self.timeouts: list[float] = []
        self.before = before

    def complete(self, request: ModelRequest, timeout_seconds: float) -> ModelOutput:
        self.timeouts.append(timeout_seconds)
        if self.before is not None:
            self.before(len(self.timeouts))
        return super().complete(request, timeout_seconds)


class _Killed(BaseException):
    """Simulates the process dying: the runner does not catch it."""


@pytest.fixture
def event_log(tmp_path: Path) -> Iterator[SQLiteEventLog]:
    log = SQLiteEventLog(tmp_path / "runs.sqlite")
    yield log
    log.close()


def runner_for(
    log: SQLiteEventLog,
    primary: LLMAdapter,
    *fallbacks: LLMAdapter,
    limits: UsageLimits | None = None,
    cancellation_file: Path | None = None,
    timeout_seconds: float = 30.0,
) -> AgentRunner:
    policy = SafetyPolicy(
        usage_limits=limits or UsageLimits(), cancellation_file=cancellation_file, timeout_seconds=timeout_seconds
    )
    return AgentRunner(primary, log, {"checklist": Checklist()}, policy, fallback_providers=fallbacks)


def payloads(events: Sequence[EventRecord], kind: str) -> list[dict[str, Any]]:
    return [event.payload for event in events if event.event_type == kind]


def http_error(status: int) -> HTTPError:
    return HTTPError("https://api.example/v1", status, "reason", Message(), BytesIO())


@pytest.mark.parametrize(
    ("error", "error_class", "status", "retryable"),
    [
        (http_error(408), "http_error", 408, True),
        (http_error(HTTPStatus.SERVICE_UNAVAILABLE), "http_error", 503, True),
        (http_error(429), "http_error", 429, True),
        (http_error(500), "http_error", 500, True),
        (http_error(529), "http_error", 529, True),
        (http_error(302), "http_error", 302, False),
        (http_error(400), "http_error", 400, False),
        (http_error(401), "http_error", 401, False),
        (http_error(403), "http_error", 403, False),
        (http_error(404), "http_error", 404, False),
        (URLError(ConnectionRefusedError(61, "refused")), "connection_error", None, True),
        (URLError(socket.gaierror(8, "unknown host")), "connection_error", None, True),
        (URLError(TimeoutError("timed out")), "timeout", None, True),
        (URLError(ssl.SSLCertVerificationError(1, "self-signed")), "tls_verification", None, False),
        (URLError(OSError(errno.EHOSTUNREACH, "no route")), "connection_error", None, True),
        (URLError(http_error(401)), "http_error", 401, False),
        (URLError(PermissionError(errno.EACCES, "denied")), "other", None, False),
        (URLError(OSError(errno.EMFILE, "too many open files")), "other", None, False),
        (URLError("no host given"), "other", None, False),
        (TimeoutError("The read operation timed out"), "timeout", None, True),
        (http.client.RemoteDisconnected("closed"), "connection_error", None, True),
        (ProviderCallError("slow", timed_out=True), "timeout", None, True),
        (ProviderCallError("slow", timed_out=True, status=401), "http_error", 401, False),
        (BilledCallError("overloaded", usage=None, cost_usd=0.1, status=529), "http_error", 529, True),
        (BilledCallError("no text", usage=None), "other", None, False),
        (FileNotFoundError("claude"), "other", None, False),
        (ValueError("OpenAI response did not include choices"), "other", None, False),
        # The message is never read: this text describes a retryable failure, the type does not.
        (RuntimeError("HTTP Error 503: timed out"), "other", None, False),
    ],
)
def test_failures_are_classified_by_type_and_status(
    error: Exception, error_class: str, status: int | None, retryable: bool
) -> None:
    failure = classify_error(error)

    assert (failure.error_class, failure.status, failure.retryable) == (error_class, status, retryable)


def test_every_call_starts_at_the_primary_and_each_failed_attempt_is_recorded(event_log: SQLiteEventLog) -> None:
    primary, backup = SpyProvider("fake", "503"), SpyProvider("fake_backup")

    result = runner_for(event_log, primary, backup).run(GOAL, "r")

    events = event_log.list_events("r")
    assert result.state is RunState.SUCCEEDED
    # Call 1 falls back, call 2 is answered by the primary again; each attempt gets the whole timeout.
    assert (primary.timeouts, backup.timeouts) == ([30.0, 30.0], [30.0])
    assert payloads(events, "run_created")[0]["fallback_providers"] == ["fake_backup"]
    (failed,) = payloads(events, "llm_attempt_failed")
    assert failed.pop("totals")["requests"] == 1
    assert failed == {
        "step": 1,
        "attempt": 1,
        "bot": None,
        "provider": "fake",
        "model": "fake",
        "error_class": "http_error",
        "status": 503,
        "retryable": True,
        "usage_reported": False,
        "next_provider": "fake_backup",
    }
    answers = [(p["provider"], p["attempt"]) for p in payloads(events, "action_result") if p["kind"] == "llm"]
    assert answers == [("fake_backup", 2), ("fake", 1)]
    assert [p["provider"] for p in payloads(events, "llm_usage")] == ["fake_backup", "fake"]


@pytest.mark.parametrize("script", ["400", "401", "403"])
def test_a_failure_another_provider_would_hide_stops_the_run_as_without_fallback(
    event_log: SQLiteEventLog, script: str
) -> None:
    backup = SpyProvider("fake_backup")

    result = runner_for(event_log, SpyProvider("fake", script), backup).run(GOAL, "with")
    alone = runner_for(event_log, SpyProvider("fake", script)).run(GOAL, "without")

    assert (result.state, alone.state, backup.timeouts) == (RunState.FAILED, RunState.FAILED, [])
    assert result.answer == f"provider fake failed: HTTP Error {script}; not sent to another provider"
    assert result.steps == alone.steps
    (failed,) = payloads(event_log.list_events("with"), "llm_attempt_failed")
    assert (failed["status"], failed["retryable"], failed["next_provider"]) == (int(script), False, None)


def test_a_run_without_fallback_providers_is_recorded_as_before(event_log: SQLiteEventLog) -> None:
    runner_for(event_log, SpyProvider("fake", "ok", "503+billed")).run(GOAL, "r")

    events = event_log.list_events("r")
    assert payloads(events, "llm_attempt_failed") == []
    assert set(payloads(events, "run_created")[0]) == {"goal", "provider"}
    assert set(payloads(events, "action_result")[0]) == {"kind", "output", "metadata"}
    assert len(payloads(events, "llm_usage")) == 2
    assert "fallback" not in build_run_report(events)["runs"][0]


def test_the_run_fails_when_every_provider_failed(event_log: SQLiteEventLog) -> None:
    result = runner_for(event_log, SpyProvider("fake", "429"), SpyProvider("fake_backup", "timeout")).run(GOAL, "r")

    events = event_log.list_events("r")
    assert result.state is RunState.FAILED
    assert result.answer == "every provider failed: fake (HTTP 429), fake_backup (timeout)"
    assert [p["next_provider"] for p in payloads(events, "llm_attempt_failed")] == ["fake_backup", None]
    root, *calls = build_trace(events).spans
    assert root.attributes["error.type"] == "all_providers_failed"
    assert [span.attributes["error.type"] for span in calls] == ["429", "timeout"]


def test_a_billed_failure_is_counted_once_at_the_price_of_its_provider(event_log: SQLiteEventLog) -> None:
    primary = SpyProvider("fake", "529+billed", "timeout", model=PRIMARY_MODEL)
    result = runner_for(event_log, primary, SpyProvider("fake_backup", model=BACKUP_MODEL)).run(GOAL, "r")

    events = event_log.list_events("r")
    calls = payloads(events, "llm_usage")
    assert [(p["provider"], p["model"]) for p in calls] == [
        ("fake", PRIMARY_MODEL),
        ("fake_backup", BACKUP_MODEL),
        ("fake_backup", BACKUP_MODEL),
    ]
    table = PriceTable()
    for call in calls:
        price = table.get(call["model"])
        assert price is not None
        rate = price.rates[-1]
        expected = (call["usage"]["input_tokens"] * rate.input + call["usage"]["output_tokens"] * rate.output) / 1e6
        assert call["cost"]["usd"] == pytest.approx(expected)
    assert [p["usage_reported"] for p in payloads(events, "llm_attempt_failed")] == [True, False]
    assert result.usage is not None
    # Two calls, two failed attempts: four requests, three of them with usage.
    assert result.usage.requests == 4
    assert result.usage.cost_usd == pytest.approx(sum(call["cost"]["usd"] for call in calls))
    assert result.usage.total_tokens == sum(call["usage"]["total_tokens"] for call in calls)
    assert UsageTotals.from_events(events) == result.usage

    report = build_run_report(events)["runs"][0]
    assert {(row["provider"], row["requests"]) for row in report["usage"]["by_model"]} == {
        ("fake", 2),
        ("fake_backup", 2),
    }
    assert report["fallback"]["attempts_without_usage"] == 1
    assert report["fallback"]["answered_by"] == {"fake_backup": 2}


def test_limits_are_checked_before_each_attempt_and_resume_repeats_the_call(event_log: SQLiteEventLog) -> None:
    backup = SpyProvider("fake_backup")
    stopped = runner_for(event_log, SpyProvider("fake", "503"), backup, limits=UsageLimits(max_requests=1)).run(
        GOAL, "r"
    )

    assert stopped.state is RunState.USAGE_LIMIT_EXCEEDED
    assert (stopped.steps, backup.timeouts) == (0, [])
    assert stopped.usage_limit is not None and stopped.usage_limit.phase == "before_call"
    events = event_log.list_events("r")
    assert build_history(events).final_state == "usage_limit_exceeded"
    # The backup was never called, so the trace shows the failed attempt only.
    calls = [step for step in parse_run(events).steps if isinstance(step, ModelCall)]
    assert [(call.provider, call.error_type) for call in calls] == [("fake", "503")]

    resumed = runner_for(event_log, SpyProvider("fake"), backup, limits=UsageLimits(max_requests=3)).resume("r")

    assert resumed.state is RunState.SUCCEEDED
    assert resumed.usage is not None and resumed.usage.requests == 3
    assert backup.timeouts == []
    calls = [step for step in parse_run(event_log.list_events("r")).steps if isinstance(step, ModelCall)]
    assert [(call.provider, call.output is not None) for call in calls] == [
        ("fake", False),
        ("fake", True),
        ("fake", True),
    ]


def test_a_billed_failure_over_the_cost_limit_stops_before_the_next_provider(event_log: SQLiteEventLog) -> None:
    backup = SpyProvider("fake_backup", model=BACKUP_MODEL)
    primary = SpyProvider("fake", "503+billed", model=PRIMARY_MODEL)

    result = runner_for(event_log, primary, backup, limits=UsageLimits(max_cost_usd=0.00001)).run(GOAL, "r")

    assert (result.state, backup.timeouts) == (RunState.USAGE_LIMIT_EXCEEDED, [])


def test_a_cancellation_during_a_failed_attempt_stops_before_the_next_provider(
    event_log: SQLiteEventLog, tmp_path: Path
) -> None:
    cancel = tmp_path / "cancel"
    primary = SpyProvider("fake", "timeout", before=lambda call: cancel.touch())
    backup = SpyProvider("fake_backup")

    result = runner_for(event_log, primary, backup, cancellation_file=cancel).run(GOAL, "r")

    assert (result.state, backup.timeouts) == (RunState.CANCELLED, [])
    calls = [step for step in parse_run(event_log.list_events("r")).steps if isinstance(step, ModelCall)]
    assert [call.provider for call in calls] == ["fake"]


def test_a_run_killed_in_its_fallback_attempt_resumes_with_the_failed_attempt_counted(
    event_log: SQLiteEventLog,
) -> None:
    def die(call: int) -> None:
        raise _Killed

    with pytest.raises(_Killed):
        runner_for(event_log, SpyProvider("fake", "503"), SpyProvider("fake_backup", before=die)).run(GOAL, "r")
    # A checkpoint is written after each finished step, so fork the start instead of resuming step 0.
    forked = runner_for(event_log, SpyProvider("fake"), SpyProvider("fake_backup")).fork("r", 0, "from-start")
    assert forked.usage is not None and forked.usage.requests == 2

    killed_later = SpyProvider("fake_backup", before=die)
    with pytest.raises(_Killed):
        runner_for(event_log, SpyProvider("fake", "ok", "503"), killed_later).run(GOAL, "later")
    resumed = runner_for(event_log, SpyProvider("fake"), SpyProvider("fake_backup")).resume("later")

    events = event_log.list_events("later")
    assert resumed.state is RunState.SUCCEEDED
    assert resumed.usage == UsageTotals.from_events(events)
    assert resumed.usage is not None and resumed.usage.requests == 3
    calls = [step for step in parse_run(events).steps if isinstance(step, ModelCall)]
    assert [(call.provider, call.interrupted) for call in calls] == [
        ("fake", False),
        ("fake", False),
        ("fake_backup", True),
        ("fake", False),
    ]


def test_a_fork_inherits_failed_attempts_and_records_its_own_providers(event_log: SQLiteEventLog) -> None:
    runner_for(event_log, SpyProvider("fake", "503"), SpyProvider("fake_backup")).run(GOAL, "r")

    fork = runner_for(event_log, SpyProvider("fake")).fork("r", 1, "f")

    events = event_log.list_events("f")
    assert fork.usage is not None and fork.usage.requests == 3
    lineage = events[0].payload
    assert lineage["overrides"] == {"fallback_providers": []}
    assert "fallback_providers" not in lineage
    report = {run["run_id"]: run for run in build_run_report(event_log.list_events())["runs"]}
    # The inherited attempt belongs to the source run: the fork made one request of its own.
    assert report["f"]["usage"]["requests"] == 1
    assert report["f"]["usage"]["inherited"]["requests"] == 2
    assert "fallback" not in report["f"]
    kept = runner_for(event_log, SpyProvider("fake"), SpyProvider("fake_backup")).fork("r", 1, "g")
    assert kept.state is RunState.SUCCEEDED
    assert event_log.list_events("g")[0].payload["overrides"] == {}


def test_trace_gives_each_attempt_its_own_span_and_lane(event_log: SQLiteEventLog) -> None:
    primary = SpyProvider("fake", "503+billed", model=PRIMARY_MODEL)
    runner_for(event_log, primary, SpyProvider("fake_backup", model=BACKUP_MODEL)).run(GOAL, "r")

    events = event_log.list_events("r")
    root, *spans = build_trace(events).spans
    calls = [span for span in spans if span.attributes["gen_ai.operation.name"] == "chat"]
    seen = [
        (
            span.attributes["gen_ai.provider.name"],
            span.attributes["multi_bot_agentic.llm.attempt"],
            span.attributes.get("error.type"),
        )
        for span in calls
    ]
    assert seen == [("fake", 1, "503"), ("fake_backup", 2, None), ("fake", 1, None)]
    assert len({span.span_id for span in calls}) == 3
    assert calls[0].end_time_unix_nano <= calls[1].start_time_unix_nano
    assert "gen_ai.request.model" not in root.attributes
    diagram = render_mermaid(events)
    assert "participant F1 as LLM fake_backup" in diagram
    assert "A1--xO: error (503)" in diagram
    assert "O->>F1: call_llm fake_backup" in diagram


def test_compare_shows_which_calls_a_fallback_provider_answered(event_log: SQLiteEventLog) -> None:
    runner_for(event_log, SpyProvider("fake")).run(GOAL, "alone")
    runner_for(event_log, SpyProvider("fake"), SpyProvider("fake_backup")).run(GOAL, "unused")
    runner_for(event_log, SpyProvider("fake", "ok", "503"), SpyProvider("fake_backup")).run(GOAL, "used")
    alone, unused, used = (build_history(event_log.list_events(run)) for run in ("alone", "unused", "used"))

    assert compare_histories(alone, unused).equal
    (difference,) = compare_histories(alone, used).differences
    assert (difference.step, difference.fields) == (3, ("answered_by",))
    assert difference.left is not None and "answered_by" not in difference.left
    assert difference.right is not None and difference.right["answered_by"] == "fake_backup"
    assert compare_histories(used, alone).differences[0].fields == ("answered_by",)


def test_two_providers_with_one_name_are_refused(event_log: SQLiteEventLog) -> None:
    with pytest.raises(ValueError, match="must differ"):
        runner_for(event_log, SpyProvider("fake"), SpyProvider("fake"))


class _Overloaded(BaseHTTPRequestHandler):
    """Answers 529 with a body that must never reach the event log, or cuts the connection mid-answer."""

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["content-length"]))
        if self.path == "/cut":
            self.send_response(200)
            self.send_header("content-length", "100")
            self.end_headers()
            self.wfile.write(b'{"cho')
            return
        self.send_response(529, "secret-reason")
        self.end_headers()
        self.wfile.write(b"secret-body")

    def log_message(self, *args: Any) -> None:
        return


@pytest.fixture
def server_url() -> Iterator[str]:
    server = HTTPServer(("127.0.0.1", 0), _Overloaded)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.mark.parametrize(
    ("path", "expected"), [("/overloaded", ("http_error", 529)), ("/cut", ("connection_error", None))]
)
def test_a_real_http_failure_falls_back_without_leaking_the_key_or_the_answer(
    event_log: SQLiteEventLog, server_url: str, path: str, expected: tuple[str, int | None]
) -> None:
    openai = OpenAIAdapter(api_key="sk-secret-key", model=PRIMARY_MODEL, base_url=server_url + path)

    result = runner_for(event_log, openai, SpyProvider("fake")).run(GOAL, "r")

    events = event_log.list_events("r")
    assert result.state is RunState.SUCCEEDED
    failed = payloads(events, "llm_attempt_failed")
    assert [(p["error_class"], p["status"], p["model"]) for p in failed] == [(*expected, PRIMARY_MODEL)] * 2
    assert "secret" not in json.dumps([event.payload for event in events])


def test_an_answer_cut_off_mid_body_is_a_connection_error(server_url: str) -> None:
    with pytest.raises(ConnectionError, match="closed the connection early"):
        post_json(f"{server_url}/cut", {}, {}, timeout_seconds=5)


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ({"api_error_status": 529, "total_cost_usd": 0.02}, ("http_error", 529, True)),
        ({"api_error_status": 401}, ("http_error", 401, False)),
        ({"api_error_status": None}, ("other", None, False)),
        ({"api_error_status": True}, ("other", None, False)),
    ],
)
def test_claude_code_failures_carry_the_status_of_the_api_error(
    tmp_path: Path, result: dict[str, Any], expected: tuple[str, int | None, bool]
) -> None:
    script = tmp_path / "claude.py"
    body = json.dumps({"type": "result", "subtype": "success", "is_error": True, **result})
    script.write_text(f"print({body!r})\n", encoding="utf-8")

    with pytest.raises(ProviderCallError) as raised:
        ClaudeCodeCLIAdapter(f"{sys.executable} {script}").complete(REQUEST, 30)

    failure = classify_error(raised.value)
    assert (failure.error_class, failure.status, failure.retryable) == expected
    assert isinstance(raised.value, BilledCallError) == ("total_cost_usd" in result)


def test_a_claude_code_timeout_is_retryable(tmp_path: Path) -> None:
    script = tmp_path / "claude.py"
    script.write_text("import time; time.sleep(30)\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="timed out after") as raised:
        ClaudeCodeCLIAdapter(f"{sys.executable} {script}").complete(REQUEST, 0.2)

    assert classify_error(raised.value).error_class == "timeout"


def claude_script(tmp_path: Path, body: str) -> ClaudeCodeCLIAdapter:
    script = tmp_path / "claude.sh"
    script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    return ClaudeCodeCLIAdapter(f"/bin/sh {script}")


@pytest.mark.parametrize(
    ("status", "state"), [(401, RunState.FAILED), (529, RunState.USAGE_LIMIT_EXCEEDED), (None, RunState.SUCCEEDED)]
)
def test_a_claude_code_result_printed_before_a_hang_keeps_its_cost_and_status(
    event_log: SQLiteEventLog, tmp_path: Path, status: int | None, state: RunState
) -> None:
    result = {"type": "result", "is_error": True, "total_cost_usd": 0.25, "api_error_status": status}
    claude = claude_script(tmp_path, f"echo '{json.dumps(result)}'\nexec sleep 30")
    backup = SpyProvider("fake")
    limits = UsageLimits(max_cost_usd=10 if status is None else 0.1)

    outcome = runner_for(event_log, claude, backup, limits=limits, timeout_seconds=1.0).run(GOAL, "r")

    assert outcome.state is state
    assert bool(backup.timeouts) is (status is None)
    failed = payloads(event_log.list_events("r"), "llm_attempt_failed")
    assert {(p["error_class"], p["status"], p["usage_reported"]) for p in failed} == {
        ("timeout" if status is None else "http_error", status, True)
    }
    assert outcome.usage is not None and outcome.usage.cost_usd == pytest.approx(0.25 * len(failed))


def test_the_failure_reason_never_repeats_what_the_provider_printed(event_log: SQLiteEventLog, tmp_path: Path) -> None:
    # Claude Code gets the prompt on stdin; this one echoes it to stderr and fails.
    claude = claude_script(tmp_path, "cat >&2\nexit 1")

    result = runner_for(event_log, claude, SpyProvider("fake")).run("private-goal", "r")

    events = event_log.list_events("r")
    assert result.answer == "provider claude_code failed: other; not sent to another provider"
    assert payloads(events, "run_failed")[0]["reason"] == result.answer
    assert "private-goal" not in render_otlp_json(build_trace(events))


class _DiesWhileFailing(SQLiteEventLog):
    """Dies (like a killed process) when the run's transition to ``failed`` is written."""

    def _insert(self, run_id: str, state: RunState, event_type: EventType, payload: dict[str, Any]) -> EventRecord:
        if payload.get("to") == "failed":
            raise _Killed
        return super()._insert(run_id, state, event_type, payload)


@pytest.mark.parametrize("backup", ["401+billed", "503"])
def test_a_failure_that_ends_the_run_is_never_recorded_without_the_end_of_the_run(tmp_path: Path, backup: str) -> None:
    log = _DiesWhileFailing(tmp_path / "killed.sqlite")
    with pytest.raises(_Killed):
        runner_for(log, SpyProvider("fake", "503"), SpyProvider("fake_backup", backup)).run(GOAL, "r")
    events = log.list_events("r")
    log.close()

    assert [p["next_provider"] for p in payloads(events, "llm_attempt_failed")] == ["fake_backup"]
    assert payloads(events, "llm_usage") == []


def test_the_trace_total_includes_a_failed_call_that_reported_only_a_cost(event_log: SQLiteEventLog) -> None:
    class CostOnly(SpyProvider):
        def complete(self, request: ModelRequest, timeout_seconds: float) -> ModelOutput:
            raise BilledCallError("overloaded", usage=None, cost_usd=0.25, status=529)

    runner_for(event_log, CostOnly("fake"), SpyProvider("fake_backup")).run(GOAL, "r")

    root = build_trace(event_log.list_events("r")).spans[0]
    assert root.attributes["multi_bot_agentic.usage.cost_usd"] == pytest.approx(0.5)


@pytest.mark.parametrize(("backup_model", "expected"), [("model-b", None), ("model-a", "model-a")])
def test_the_root_span_names_a_model_only_when_every_attempt_used_it(
    event_log: SQLiteEventLog, backup_model: str, expected: str | None
) -> None:
    class NamesItsModel(SpyProvider):
        def complete(self, request: ModelRequest, timeout_seconds: float) -> ModelOutput:
            output = super().complete(request, timeout_seconds)
            return replace(output, raw={"model": self.model})

    primary = NamesItsModel("fake", "503+billed", "503+billed", model="model-a")
    runner_for(event_log, primary, NamesItsModel("fake_backup", model=backup_model)).run(GOAL, "r")

    assert build_trace(event_log.list_events("r")).spans[0].attributes.get("gen_ai.request.model") == expected


class _DiesBeforeTheAnswer(SQLiteEventLog):
    """Dies (like a killed process) when the first model answer is written, after its usage."""

    def _insert(self, run_id: str, state: RunState, event_type: EventType, payload: dict[str, Any]) -> EventRecord:
        if payload.get("kind") == "llm":
            raise _Killed
        return super()._insert(run_id, state, event_type, payload)


def test_a_fallback_answer_lost_in_a_crash_keeps_its_usage_in_the_trace(tmp_path: Path) -> None:
    path, cancel = tmp_path / "killed.sqlite", tmp_path / "cancel"
    log = SQLiteEventLog(path)
    limits = UsageLimits(max_requests=1)
    runner_for(log, SpyProvider("fake", "503"), SpyProvider("fake_backup"), limits=limits).run(GOAL, "r")
    log.close()
    dying = _DiesBeforeTheAnswer(path)
    with pytest.raises(_Killed):
        runner_for(
            dying, SpyProvider("fake", "503"), SpyProvider("fake_backup"), limits=UsageLimits(max_requests=9)
        ).resume("r")
    dying.close()
    cancel.touch()
    log = SQLiteEventLog(path)
    cancelled = runner_for(log, SpyProvider("fake"), SpyProvider("fake_backup"), cancellation_file=cancel).resume("r")
    events = log.list_events("r")
    log.close()

    assert cancelled.state is RunState.CANCELLED
    calls = [step for step in parse_run(events).steps if isinstance(step, ModelCall)]
    assert [(call.provider, call.usage is not None) for call in calls] == [
        ("fake", False),
        ("fake", False),
        ("fake_backup", True),
    ]


def test_answers_after_a_resume_without_fallbacks_are_attributed_to_their_provider(event_log: SQLiteEventLog) -> None:
    limits = UsageLimits(max_requests=2)
    runner_for(event_log, SpyProvider("fake", "503"), SpyProvider("fake_backup"), limits=limits).run(GOAL, "r")

    runner_for(event_log, SpyProvider("other"), limits=UsageLimits(max_requests=9)).resume("r")

    events = event_log.list_events("r")
    assert build_run_report(events)["runs"][0]["fallback"]["answered_by"] == {"fake_backup": 1, "other": 1}
    diagram = render_mermaid(events)
    assert "participant F2 as LLM other" in diagram
    assert "O->>F2: call_llm other" in diagram
    assert "F2-->>O: DONE" in diagram


@pytest.mark.parametrize("command", ["run", "resume"])
def test_cli_refuses_an_invalid_failure_script_without_fallbacks_too(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = str(tmp_path / "runs.sqlite")
    base = ["--event-log", path, "--run-id", "r", "--provider", "fake"]
    if command == "resume":
        main(["run", "--goal", GOAL, "--max-requests", "1", *base])
    monkeypatch.setenv("MULTIBOT_FAKE_FAILURES", "flaky")

    assert main([command, *(["--goal", GOAL] if command == "run" else []), *base]) == 2
    assert "error: --provider fake: invalid scripted failure 'flaky'" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (["fake"], "--fallback-provider fake is already the run's provider"),
        (["fake_backup", "fake_backup"], "--fallback-provider fake_backup is given more than once"),
        (["openai"], "--fallback-provider openai: missing required environment variable: OPENAI_API_KEY"),
        (["claude_code"], "--fallback-provider claude_code: the CLAUDE_CODE_COMMAND executable was not found"),
        (["fake_backup,openai"], "unsupported provider: fake_backup,openai"),
    ],
)
@pytest.mark.parametrize("command", ["run", "resume", "fork"])
def test_cli_refuses_a_bad_chain_before_anything_is_written(
    command: str,
    flags: list[str],
    message: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_COMMAND", str(tmp_path / "missing-claude"))
    path = tmp_path / "runs.sqlite"
    base = ["--event-log", str(path), "--provider", "fake"]
    if command != "run":
        main(["run", "--goal", GOAL, "--run-id", "r", "--max-requests", "1", *base])
    before = path.read_bytes() if path.exists() else None
    capsys.readouterr()
    extra = {
        "run": ["--goal", GOAL],
        "resume": ["--run-id", "r"],
        "fork": ["--run-id", "r", "--at-step", "1", "--new-run-id", "f"],
    }[command]

    code = main([command, *extra, *base, *(part for name in flags for part in ("--fallback-provider", name))])

    assert code == 2
    assert message in capsys.readouterr().err
    assert (path.read_bytes() if path.exists() else None) == before


def test_cli_run_falls_back_and_resume_reminds_of_the_recorded_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MULTIBOT_FAKE_FAILURES", "503,503")
    path = str(tmp_path / "runs.sqlite")
    chain = ["--provider", "fake", "--fallback-provider", "fake_backup"]

    code = main(["run", "--goal", GOAL, "--run-id", "r", "--event-log", path, "--max-requests", "2", *chain])

    captured = capsys.readouterr()
    assert code == 5
    assert "note: 1 model call attempt failed: fake (HTTP 503)" in captured.err
    assert main(["replay", "--event-log", path, "--event-type", "llm_attempt_failed", "--format", "text"]) == 0
    assert (
        capsys.readouterr()
        .out.strip()
        .endswith(
            "llm_attempt_failed step=1 attempt=1 provider=fake model=fake error=http_error status=503 "
            "usage_reported=false next=fake_backup"
        )
    )
    monkeypatch.delenv("MULTIBOT_FAKE_FAILURES")
    assert main(["resume", "--run-id", "r", "--event-log", path, "--provider", "fake", "--max-requests", "9"]) == 0
    assert "started with --fallback-provider fake_backup; this resume has no fallback" in capsys.readouterr().err


@pytest.mark.parametrize("script", ["200", "600", "503+paid", "ok+billed", "503,,ok", "flaky", "connection+billed"])
def test_an_invalid_failure_script_is_refused(script: str) -> None:
    with pytest.raises(ValueError, match="invalid scripted failure"):
        FakeLLMAdapter(failures=script.split(","))
