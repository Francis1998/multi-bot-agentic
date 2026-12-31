"""A provider's own error text is shown to the operator once and never recorded or exported."""

from __future__ import annotations

import json
import shlex
import sys
from collections.abc import Callable, Iterator
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import Any
from urllib.error import URLError

import pytest

from multi_bot_agentic.approval import ApprovalDecision, decide_interrupt
from multi_bot_agentic.cli import build_run_report, main
from multi_bot_agentic.delegation import SpecialistSpec, SubagentDelegationTool
from multi_bot_agentic.event_log import EventRecord, SQLiteEventLog
from multi_bot_agentic.llm.base import BilledCallError, LLMAdapter
from multi_bot_agentic.llm.claude_code_cli import ClaudeCodeCLIAdapter
from multi_bot_agentic.llm.fake import FakeLLMAdapter
from multi_bot_agentic.llm.gemini import GeminiAdapter
from multi_bot_agentic.llm.kimi import KimiAdapter
from multi_bot_agentic.llm.openai import OpenAIAdapter
from multi_bot_agentic.models import EventType, ModelOutput, ModelRequest, RunState, ToolInvocation, Usage
from multi_bot_agentic.runner import AgentRunner
from multi_bot_agentic.safety import SafetyPolicy
from multi_bot_agentic.tools.echo import EchoTool
from multi_bot_agentic.tracing import build_trace, render_mermaid, render_otlp_json
from multi_bot_agentic.tracing.privacy import redact_message, redact_text

GOAL = "Plan the launch"
VENDOR_TEXT = "vendor-text: you sent 'Plan the launch'"


class _Failing:
    """Provider that answers the scripted replies and then fails with the vendor's text."""

    provider_name = "fake"

    def __init__(self, error: Exception, *replies: str) -> None:
        self.error = error
        self.replies = list(replies)

    def complete(self, request: ModelRequest, timeout_seconds: float) -> ModelOutput:
        if not self.replies:
            raise self.error
        return ModelOutput(provider=self.provider_name, text=self.replies.pop(0), raw={})


class _Killed(BaseException):
    """Stands in for the process dying."""


class _Dies(_Failing):
    """Answers the scripted replies; then the process dies."""

    def complete(self, request: ModelRequest, timeout_seconds: float) -> ModelOutput:
        if not self.replies:
            raise _Killed
        return super().complete(request, timeout_seconds)


class _EchoingVendor(BaseHTTPRequestHandler):
    """Answers HTTP 400 with the vendor's text in the reason phrase and the body."""

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(400, VENDOR_TEXT)
        self.end_headers()
        self.wfile.write(VENDOR_TEXT.encode())

    def log_message(self, *_args: Any) -> None:
        pass


@pytest.fixture
def server_url() -> Iterator[str]:
    server = HTTPServer(("127.0.0.1", 0), _EchoingVendor)
    Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def log(tmp_path: Path) -> Iterator[SQLiteEventLog]:
    event_log = SQLiteEventLog(tmp_path / "runs.sqlite")
    yield event_log
    event_log.close()


def _runner(log: SQLiteEventLog, provider: LLMAdapter) -> AgentRunner:
    return AgentRunner(provider, log, {"echo": EchoTool()}, SafetyPolicy())


def _recorded(log: SQLiteEventLog, run_id: str) -> str:
    return json.dumps([event.payload for event in log.list_events(run_id)])


def _failure(log: SQLiteEventLog, run_id: str) -> dict[str, Any]:
    return next(event.payload for event in log.list_events(run_id) if event.event_type == "run_failed")


def _exports(events: list[EventRecord], **options: Any) -> list[str]:
    return [render_otlp_json(build_trace(events, **options)), render_mermaid(events, **options)]


def _claude(tmp_path: Path) -> ClaudeCodeCLIAdapter:
    # Claude Code gets the prompt on stdin; this one repeats it on stderr and fails.
    script = tmp_path / "claude.py"
    script.write_text(f"import sys\nsys.stderr.write({VENDOR_TEXT!r} + sys.stdin.read())\nsys.exit(1)\n")
    return ClaudeCodeCLIAdapter(f"{sys.executable} {script}")


@pytest.mark.parametrize(
    ("adapter", "reason", "provider_error"),
    [
        (
            lambda url, _: OpenAIAdapter("k", "gpt-6.2-sol", url),
            "provider openai failed: HTTP Error 400 (HTTPError)",
            {"provider": "openai", "error_class": "http_error", "status": 400, "exception": "HTTPError"},
        ),
        (
            lambda url, _: KimiAdapter("k", "kimi-k3.2-flash", url),
            "provider kimi failed: HTTP Error 400 (HTTPError)",
            {"provider": "kimi", "error_class": "http_error", "status": 400, "exception": "HTTPError"},
        ),
        (
            lambda _, tmp_path: _claude(tmp_path),
            "provider claude_code failed: other (ProviderCallError)",
            {"provider": "claude_code", "error_class": "other", "status": None, "exception": "ProviderCallError"},
        ),
    ],
    ids=["openai", "kimi", "claude_code"],
)
def test_no_adapter_error_text_is_recorded_or_exported(
    log: SQLiteEventLog,
    tmp_path: Path,
    server_url: str,
    adapter: Callable[[str, Path], LLMAdapter],
    reason: str,
    provider_error: dict[str, Any],
) -> None:
    runner = _runner(log, adapter(server_url, tmp_path))

    result = runner.run("Summarize", "r")

    assert (result.state, result.answer) == (RunState.FAILED, reason)
    failure = _failure(log, "r")
    assert (failure["reason"], failure["provider_error"]) == (reason, provider_error)
    assert "vendor-text" not in "".join([_recorded(log, "r"), *_exports(log.list_events("r"), include_content=True)])
    assert runner.provider_error is not None
    assert "vendor-text" in runner.provider_error.message
    assert "vendor-text" not in repr(runner.provider_error)


def test_a_billed_gemini_failure_keeps_its_usage_but_not_the_vendors_text(
    log: SQLiteEventLog, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = {"candidates": [{"finishReason": "vendor-text"}], "usageMetadata": {"promptTokenCount": 7}}
    monkeypatch.setattr("multi_bot_agentic.llm.gemini.post_json", lambda *_args, **_kwargs: answer)

    result = _runner(log, GeminiAdapter("k", "gemini-4-neon")).run(GOAL, "r")

    assert result.answer == "provider gemini failed: other (BilledCallError)"
    assert "vendor-text" not in _recorded(log, "r")
    usage = [event.payload["usage"] for event in log.list_events("r") if event.event_type == "llm_usage"]
    assert [item["input_tokens"] for item in usage] == [7]


def test_resume_and_fork_record_no_provider_text(log: SQLiteEventLog) -> None:
    with pytest.raises(_Killed):
        _runner(log, _Dies(OSError(), "TOOL:echo:hi")).run(GOAL, "r")
    failing = _Failing(URLError(ConnectionRefusedError(61, VENDOR_TEXT)))

    forked = _runner(log, failing).fork("r", 2, "f")
    resumed = _runner(log, failing).resume("r")

    expected = "provider fake failed: connection error (URLError)"
    assert (forked.answer, resumed.answer) == (expected, expected)
    for run_id in ("r", "f"):
        events = log.list_events(run_id)
        assert "vendor-text" not in "".join([_recorded(log, run_id), *_exports(events)])
        assert build_trace(events).spans[0].attributes["error.type"] == "connection_error"


def test_a_specialists_provider_text_reaches_neither_run_nor_the_managers_model(log: SQLiteEventLog) -> None:
    tool = SubagentDelegationTool(
        specialists={
            "helper": SpecialistSpec(
                "helper", "Helper", allowed_tools=frozenset({"echo"}), provider=_Failing(RuntimeError(VENDOR_TEXT))
            )
        },
        default_provider=FakeLLMAdapter(),
        event_log=log,
        tool_registry={"echo": EchoTool()},
        safety_policy=SafetyPolicy(),
        parent_run_id="manager",
    )

    result = tool.execute(ToolInvocation(tool_name=tool.name, arguments={"text": f"helper::{GOAL}"}))

    assert result.content == "specialist helper ended in failed: provider fake failed: other (RuntimeError)"
    assert "vendor-text" not in _recorded(log, "manager") + _recorded(log, str(result.metadata["child_run_id"]))


def _old_log(log: SQLiteEventLog, run_id: str, events: list[EventRecord], reason: str) -> list[EventRecord]:
    """Copy a failed run as an earlier version recorded it, with the provider's own text as the reason."""

    for event in events:
        payload = event.payload
        if event.event_type == "run_failed":
            payload = {"reason": reason, "steps": payload["steps"]}
        log.append(run_id, RunState(event.state), EventType(event.event_type), payload)
    return log.list_events(run_id)


@pytest.mark.parametrize(
    ("error", "raw", "exported", "error_type"),
    [
        (RuntimeError("x"), f"Claude Code exited with 1: {VENDOR_TEXT}", "unclassified error", "_OTHER"),
        (RuntimeError("x"), f"HTTP Error 503: {VENDOR_TEXT} sk-{'a' * 30}", "HTTP Error 503", "503"),
        (
            BilledCallError("x", usage=Usage(input_tokens=1, output_tokens=1, total_tokens=2)),
            f"timed out: {VENDOR_TEXT}",
            "timeout",
            "timeout",
        ),
    ],
)
def test_trace_exports_the_text_in_an_old_log_only_with_content(
    log: SQLiteEventLog, error: Exception, raw: str, exported: str, error_type: str
) -> None:
    _runner(log, _Failing(error)).run(GOAL, "new")
    events = _old_log(log, "old", log.list_events("new"), raw)

    for export in _exports(events):
        assert "vendor-text" not in export
        assert f"provider fake failed: {exported} (message withheld)" in export
    assert {span.attributes["error.type"] for span in build_trace(events).spans} == {error_type}
    for export in _exports(events, include_content=True):
        assert "vendor-text" in export
        assert "sk-a" not in export


def test_trace_keeps_the_reason_of_an_old_run_that_failed_outside_a_model_call(log: SQLiteEventLog) -> None:
    _runner(log, _Failing(OSError(), "TOOL:shell:ls")).run(GOAL, "r")
    for export in _exports(log.list_events("r")):
        assert _failure(log, "r")["reason"] in export


def test_trace_does_not_export_a_specialists_text_from_an_old_managers_log(log: SQLiteEventLog) -> None:
    _runner(log, _Failing(OSError(), "TOOL:echo:hi", "DONE: ok")).run(GOAL, "new")
    for event in log.list_events("new"):
        payload = event.payload
        if event.event_type == "action_result" and payload["kind"] == "tool":
            content = f"specialist helper ended in failed: {VENDOR_TEXT}"
            metadata = {"child_run_id": "c", "specialist_id": "helper", "child_state": "failed"}
            payload = payload | {"tool": "delegate", "ok": False, "content": content, "metadata": metadata}
        log.append("old", RunState(event.state), EventType(event.event_type), payload)

    for export in _exports(log.list_events("old")):
        assert "vendor-text" not in export
        assert "specialist helper ended in failed" in export


class _Spy(_Failing):
    """Provider that finishes the run and keeps the requests it saw."""

    def __init__(self) -> None:
        super().__init__(OSError(), "DONE: ok")
        self.seen: list[ModelRequest] = []

    def complete(self, request: ModelRequest, timeout_seconds: float) -> ModelOutput:
        self.seen.append(request)
        return super().complete(request, timeout_seconds)


def _old_delegation(payload: dict[str, Any]) -> dict[str, Any]:
    """Turn the echo tool's result into the failed delegation an earlier version recorded, wherever it is stored."""

    if payload.get("content") == "hi" and (payload.get("source") == "tool:echo" or payload.get("tool") == "echo"):
        metadata = {"child_run_id": "c", "specialist_id": "helper", "child_state": "failed"}
        return payload | {"content": f"specialist helper ended in failed: {VENDOR_TEXT}", "metadata": metadata}
    if "observations" in payload:
        return payload | {"observations": [_old_delegation(item) for item in payload["observations"]]}
    return payload


@pytest.mark.parametrize("approved", [False, True])
def test_continuing_an_old_managers_run_repeats_none_of_its_specialists_text(
    log: SQLiteEventLog, approved: bool
) -> None:
    runner = _runner(log, _Dies(OSError(), "TOOL:echo:hi"))
    if approved:
        runner = AgentRunner(
            runner.provider, log, {"echo": EchoTool()}, SafetyPolicy(require_approval=frozenset({"echo"}))
        )
        paused = runner.run(GOAL, "new")
        assert paused.interrupt is not None
        decide_interrupt(log, paused.interrupt.interrupt_id, ApprovalDecision.APPROVED, decided_by="alice")
    with pytest.raises(_Killed):
        runner.resume("new") if approved else runner.run(GOAL, "new")
    events = log.list_events("new")
    if approved:
        # The process died after the approved call's result was recorded and before the next checkpoint.
        events = events[: next(i for i, event in enumerate(events) if event.payload.get("kind") == "tool") + 1]
    for event in events:
        log.append("old", RunState(event.state), EventType(event.event_type), _old_delegation(event.payload))
    assert "vendor-text" in _recorded(log, "old")

    spy = _Spy()
    if not approved:
        assert _runner(log, spy).fork("old", 2, "fork").state is RunState.SUCCEEDED
        assert "vendor-text" not in _recorded(log, "fork")
        # The fork's record of what it inherited describes the cleaned copies.
        report = build_run_report(log.list_events("fork"))["runs"][0]
        assert report["lineage"]["parent"]["inherited_events_verified"] is True
        spy.replies = ["DONE: ok"]
    assert _runner(log, spy).resume("old").state is RunState.SUCCEEDED
    assert "vendor-text" not in json.dumps([event.payload for event in log.list_events("old")[len(events) :]])
    for request in spy.seen:
        assert request.observations[-1].content == "specialist helper ended in failed (reason withheld)"


def test_an_exception_that_cannot_be_printed_or_has_a_made_up_name_still_moves_to_the_fallback(
    log: SQLiteEventLog,
) -> None:
    def refuse(_self: object) -> str:
        raise RuntimeError(VENDOR_TEXT)

    error = type("vendor-text", (ConnectionResetError,), {"__str__": refuse})()
    runner = AgentRunner(
        _Failing(error),
        log,
        {"echo": EchoTool()},
        SafetyPolicy(),
        fallback_providers=[FakeLLMAdapter(provider_name="fake_backup", failures=["401"])],
    )
    assert runner.run(GOAL, "r").state is RunState.FAILED
    assert [attempt.provider for attempt in runner.failed_attempts] == ["fake", "fake_backup"]

    _runner(log, _Failing(error)).run(GOAL, "alone")
    assert _failure(log, "alone")["provider_error"]["exception"] == "ConnectionResetError"
    assert "vendor-text" not in _recorded(log, "alone")


@pytest.mark.parametrize("url", ["http://127.0.0.1/v1 beta?key=vendor-text", "http://127.0.0.1:vendor-text/"])
def test_an_invalid_provider_url_fails_the_run_without_repeating_the_url(log: SQLiteEventLog, url: str) -> None:
    runner = _runner(log, OpenAIAdapter("k", "gpt-6.2-sol", url))
    assert runner.run(GOAL, "r").answer == "provider openai failed: other (ValueError)"
    assert runner.provider_error is not None
    assert "vendor-text" not in runner.provider_error.message + _recorded(log, "r")

    assert _runner(log, _Failing(HTTPException(VENDOR_TEXT))).run(GOAL, "custom").state is RunState.FAILED


def test_a_reused_runner_forgets_the_last_provider_error(log: SQLiteEventLog) -> None:
    runner = _runner(log, _Failing(RuntimeError(VENDOR_TEXT), "DONE: ok"))
    runner.run(GOAL, "done")
    runner.run(GOAL, "failed")
    assert runner.provider_error is not None
    assert runner.resume("done").already_finished
    assert runner.provider_error is None


@pytest.mark.parametrize(
    "stdout",
    [
        '{"type":"result","is_error":true,"result":"vendor-text',
        '{"type":"result","is_error":"true","result":"vendor-text"}',
        '{"type":"result","is_error":false,"subtype":"error_max_turns","result":"vendor-text"}',
        '{"type":"result","is_error":false,"result":{"text":"vendor-text"}}',
        '[{"type":"result","is_error":true,"result":"vendor-text"}]',
        "vendor-text",
    ],
)
def test_an_unusable_claude_code_json_result_is_a_failure_and_not_the_answer(
    log: SQLiteEventLog, tmp_path: Path, stdout: str
) -> None:
    script = tmp_path / "claude.py"
    script.write_text(f"print({stdout!r})\n")
    for number, flag in enumerate(("--output-format json", "--output-format=json")):
        runner = _runner(log, ClaudeCodeCLIAdapter(f"{sys.executable} {script} {flag}"))
        result = runner.run(GOAL, f"r{number}")
        assert (result.state, result.answer) == (
            RunState.FAILED,
            "provider claude_code failed: other (ProviderCallError)",
        )
        assert "vendor-text" not in _recorded(log, f"r{number}")


def test_vendor_text_in_place_of_a_model_id_or_a_finish_reason_is_neither_stored_nor_exported(
    log: SQLiteEventLog, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    usage = {"inputTokens": 1, "outputTokens": 1}
    result = {"type": "result", "is_error": False, "result": "DONE: ok", "modelUsage": {VENDOR_TEXT: usage}}
    script = tmp_path / "claude.py"
    script.write_text(f"print({json.dumps(result)!r})\n")
    _runner(log, ClaudeCodeCLIAdapter(f"{sys.executable} {script}")).run(GOAL, "claude")
    choice = {"message": {"content": "DONE: ok"}, "finish_reason": VENDOR_TEXT}
    monkeypatch.setattr("multi_bot_agentic.llm.openai.post_json", lambda *_args, **_kwargs: {"choices": [choice]})
    _runner(log, OpenAIAdapter("k", "gpt-6.2-sol", "https://example.test")).run(GOAL, "openai")
    assert "vendor-text" not in _recorded(log, "claude") + _recorded(log, "openai")

    for event in log.list_events("openai"):
        payload = event.payload
        if payload.get("kind") == "llm":
            payload = payload | {"metadata": {"model": VENDOR_TEXT, "finish_reason": VENDOR_TEXT}}
        elif event.event_type == "llm_usage":
            payload = payload | {"model": VENDOR_TEXT}
        log.append("old", RunState(event.state), EventType(event.event_type), payload)
    assert "vendor-text" not in "".join(_exports(log.list_events("old")))


@pytest.mark.parametrize(
    ("message", "shown"),
    [
        (
            "HTTP 400 for https://api.example/v1:generateContent?key=plain&alt=sse",
            "generateContent?key=[REDACTED]&alt=",
        ),
        ("bad key sk-proj-" + "a1B2" * 8, "bad key [TOKEN]"),
        ("bad key sk-ant-api03-" + "a1B2" * 8, "bad key [TOKEN]"),
        ("bad key AIza" + "C" * 35, "bad key [TOKEN]"),
        ("x-api-key: plainvalue", "x-api-key: [REDACTED]"),
        ("Authorization: Basic cGxhaW46cGxhaW4=", "[REDACTED]"),
        ("proxy http://plain:plain@proxy.example failed", "proxy http://[REDACTED]@proxy.example failed"),
        ("-----BEGIN PRIVATE KEY----- plain", "[PRIVATE KEY]"),
        ('error: api_key="plain:value"', 'error: api_key="[REDACTED]"'),
        ("failed: localhost:4318/v1 token=plainvalue", "failed: localhost:4318/v1 token=[REDACTED]"),
        ('{"error": "password: plainvalue"}', '{"error": "password: [REDACTED]"}'),
        (r'{"error": "api_key=\"plainvalue x\", y"}', r'{"error": "api_key=\"[REDACTED]\", y"}'),
        (r'{"error": "{\"api_key\": \"plainvalue x\"}"}', r'{"error": "{\"api_key\": \"[REDACTED]\"}"}'),
        (r'{"e": "{\"e\": \"api_key=\\\"plainvalue\\\" y\"}"}', r"api_key=\\\"[REDACTED]\\\" y"),
        (r'{"error": "api_key=\"plainvalue x', r'{"error": "api_key=\"[REDACTED]'),
        (
            json.dumps({"e": json.dumps({"password": 'x"plainvalue', "f": "kept"})}),
            r"\"password\": \"[REDACTED]\", \"f\": \"kept",
        ),
        ("Authorization: Basic dTpw", "Authorization: [REDACTED]"),
        ("basic auth is off", "basic auth is off"),
        ('error: api_key="' + "plain: " * 1_000 + '"', 'error: api_key="[REDACTED]'),
    ],
)
def test_the_message_for_the_terminal_masks_credentials(message: str, shown: str) -> None:
    text = redact_message(message, 1_000)
    assert shown in text
    if "Authorization" in message:
        assert "Basic" not in redact_text(message)
    assert not [
        secret
        for secret in ("plain&", "plainvalue", "cGxh", "dTpw", "plain:", "KEY----- plain", "a1B2", "CCC")
        if secret in text
    ]


def test_the_message_for_the_terminal_keeps_to_its_limit() -> None:
    assert len(redact_message("x y" * 1_000, 1_000)) == 1_000
    assert redact_message("x" * 900, 1_000) == "x" * 900


def test_the_cli_shows_what_claude_code_printed_on_stdout_when_stderr_is_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    script = tmp_path / "claude.py"
    monkeypatch.setenv("CLAUDE_CODE_COMMAND", f"{sys.executable} {shlex.quote(str(script))} --output-format json")
    result = {"type": "result", "subtype": "success", "is_error": True, "result": "Please run /login"}
    for number, (stdout, code) in enumerate(
        ((json.dumps(result), 1), (json.dumps(result), 0), ("Please run /login", 1))
    ):
        script.write_text(f"import sys\nprint({stdout!r})\nsys.exit({code})\n")
        path = str(tmp_path / f"{number}.sqlite")
        assert main(["run", "--goal", GOAL, "--provider", "claude_code", "--event-log", path]) == 2
        captured = capsys.readouterr()
        assert "Please run /login" in captured.err
        assert "/login" not in captured.out


def test_the_cli_shows_the_providers_message_once_and_stores_none_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    script = tmp_path / "claude.py"
    text = "vendor-text\x1b[2J\nkey sk-" + "a" * 30
    script.write_text(f"import sys\nsys.stderr.write({text!r})\nsys.exit(1)\n")
    monkeypatch.setenv("CLAUDE_CODE_COMMAND", f"{sys.executable} {script}")
    path = str(tmp_path / "runs.sqlite")
    run = ["--goal", GOAL, "--provider", "claude_code", "--event-log", path, "--run-id"]

    for run_id, extra in (("one", []), ("two", ["--fallback-provider", "fake"])):
        assert main(["run", *run, run_id, *extra]) == 2
        captured = capsys.readouterr()
        shown = [line for line in captured.err.splitlines() if "vendor-text" in line]
        assert shown == [
            "note: message from claude_code (shown here only, not recorded): "
            "Claude Code exited with 1: vendor-text [2J key [TOKEN]"
        ]
        assert "vendor-text" not in captured.out
        for command in ("replay", "report", "history", "trace"):
            main([command, "--event-log", path, "--run-id", run_id])
        captured = capsys.readouterr()
        assert captured.out
        assert "vendor-text" not in captured.out + captured.err
