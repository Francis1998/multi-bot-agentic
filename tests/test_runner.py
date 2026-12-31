"""Tests for the end-to-end Observe -> Decide -> Act runner."""

from __future__ import annotations

from pathlib import Path

from multi_bot_agentic.event_log import SQLiteEventLog
from multi_bot_agentic.llm.fake import FakeLLMAdapter
from multi_bot_agentic.models import EventType, ModelOutput, ModelRequest, RunState
from multi_bot_agentic.runner import AgentRunner, build_default_tools
from multi_bot_agentic.safety import SafetyPolicy


def test_runner_succeeds_with_fake_provider(tmp_path: Path) -> None:
    """The fake provider drives an end-to-end run with durable events."""

    log = SQLiteEventLog(tmp_path / "runs.sqlite")
    try:
        runner = AgentRunner(
            provider=FakeLLMAdapter(),
            event_log=log,
            tools=build_default_tools(root=tmp_path),
            safety_policy=SafetyPolicy(max_steps=5),
        )
        result = runner.run("Create an agent launch checklist", run_id="run-test")
        events = log.list_events("run-test")
    finally:
        log.close()

    assert result.state == RunState.SUCCEEDED
    assert result.answer.startswith("synthesized plan")
    assert EventType.DECISION.value in {event.event_type for event in events}
    assert EventType.ACTION_RESULT.value in {event.event_type for event in events}
    tool_events = [
        event
        for event in events
        if event.event_type == EventType.ACTION_RESULT.value and event.payload.get("kind") == "tool"
    ]
    assert tool_events[0].payload["tool"] == "checklist"


def test_runner_finishes_when_budget_hit_with_pending_tool_result(tmp_path: Path) -> None:
    """A tool result pending on the final step must finish, not fail on budget.

    With ``max_steps=3`` the fake provider's flow lands a tool result on the
    last step. Previously the ``tool.result-needs-synthesis`` rule fired before
    the budget check, the loop ran out, and the run failed with
    "step budget exhausted". It should finish via ``model.done-or-budget``.
    """

    log = SQLiteEventLog(tmp_path / "runs.sqlite")
    try:
        runner = AgentRunner(
            provider=FakeLLMAdapter(),
            event_log=log,
            tools=build_default_tools(root=tmp_path),
            safety_policy=SafetyPolicy(max_steps=3),
        )
        result = runner.run("Create an agent launch checklist", run_id="run-budget")
    finally:
        log.close()

    assert result.state == RunState.SUCCEEDED
    assert result.steps == 3


def test_runner_recovers_after_tool_failure(tmp_path: Path) -> None:
    """A failed tool result must not crash the run; the LLM gets another turn."""

    class ToolFailureProvider:
        """Provider that requests a missing file, then finishes after the tool error."""

        provider_name = "fake"

        def complete(self, request: ModelRequest, timeout_seconds: float) -> ModelOutput:
            del timeout_seconds
            tool_results = [
                observation for observation in request.observations if observation.source.startswith("tool:")
            ]
            if not tool_results:
                return ModelOutput(
                    provider=self.provider_name,
                    text="TOOL:readonly_file:missing.txt",
                    raw={"mode": "tool-failure-request"},
                )
            return ModelOutput(
                provider=self.provider_name,
                text="DONE: recovered after readonly_file failure",
                raw={"mode": "tool-failure-recovery"},
            )

    log = SQLiteEventLog(tmp_path / "runs.sqlite")
    try:
        runner = AgentRunner(
            provider=ToolFailureProvider(),
            event_log=log,
            tools=build_default_tools(root=tmp_path),
            safety_policy=SafetyPolicy(max_steps=5),
        )
        result = runner.run("Read deployment notes", run_id="run-tool-fail")
        events = log.list_events("run-tool-fail")
    finally:
        log.close()

    assert result.state == RunState.SUCCEEDED
    assert "recovered after readonly_file failure" in result.answer
    tool_events = [
        event
        for event in events
        if event.event_type == EventType.ACTION_RESULT.value and event.payload.get("kind") == "tool"
    ]
    assert tool_events
    assert tool_events[0].payload["ok"] is False


def test_runner_recovers_after_unreadable_file(tmp_path: Path) -> None:
    """A tool that cannot decode a file must not crash the run.

    The file exists and passes ``is_file()`` but is not valid UTF-8. The tool
    must return ``ok=False`` (not raise), so the decision engine routes back to
    the LLM for recovery instead of the run failing with a decode error.
    """

    binary_path = tmp_path / "artifact.bin"
    binary_path.write_bytes(b"\xff\xfe\x00\x01\x02\x80\x81")

    class UnreadableFileProvider:
        """Provider that reads a binary file, then finishes after the error."""

        provider_name = "fake"

        def complete(self, request: ModelRequest, timeout_seconds: float) -> ModelOutput:
            del timeout_seconds
            tool_results = [
                observation for observation in request.observations if observation.source.startswith("tool:")
            ]
            if not tool_results:
                return ModelOutput(
                    provider=self.provider_name,
                    text="TOOL:readonly_file:artifact.bin",
                    raw={"mode": "unreadable-file-request"},
                )
            return ModelOutput(
                provider=self.provider_name,
                text="DONE: recovered after unreadable file",
                raw={"mode": "unreadable-file-recovery"},
            )

    log = SQLiteEventLog(tmp_path / "runs.sqlite")
    try:
        runner = AgentRunner(
            provider=UnreadableFileProvider(),
            event_log=log,
            tools=build_default_tools(root=tmp_path),
            safety_policy=SafetyPolicy(max_steps=5),
        )
        result = runner.run("Read the build artifact", run_id="run-unreadable")
        events = log.list_events("run-unreadable")
    finally:
        log.close()

    assert result.state == RunState.SUCCEEDED
    assert "recovered after unreadable file" in result.answer
    tool_events = [
        event
        for event in events
        if event.event_type == EventType.ACTION_RESULT.value and event.payload.get("kind") == "tool"
    ]
    assert tool_events
    assert tool_events[0].payload["ok"] is False


def test_runner_fails_gracefully_on_provider_network_error(tmp_path: Path) -> None:
    """A provider network error must fail the run, not crash the caller.

    Provider adapters call the network via ``urllib``, which raises
    ``URLError`` (an ``OSError`` subclass) on connection failures. The runner
    previously caught ``TimeoutError`` but not its parent ``OSError``, so a
    connection error escaped the loop and propagated out of ``run``.
    """

    from urllib.error import URLError

    class NetworkFailureProvider:
        """Provider that always fails with a network error."""

        provider_name = "fake"

        def complete(self, request: ModelRequest, timeout_seconds: float) -> ModelOutput:
            del request, timeout_seconds
            raise URLError("connection refused")

    log = SQLiteEventLog(tmp_path / "runs.sqlite")
    try:
        runner = AgentRunner(
            provider=NetworkFailureProvider(),
            event_log=log,
            tools=build_default_tools(root=tmp_path),
            safety_policy=SafetyPolicy(max_steps=5),
        )
        result = runner.run("Summarize the deploy log", run_id="run-net-fail")
        events = log.list_events("run-net-fail")
    finally:
        log.close()

    assert result.state == RunState.FAILED
    assert result.answer == "provider fake failed: other (URLError)"
    assert EventType.RUN_FAILED.value in {event.event_type for event in events}


def test_runner_cancels_before_action(tmp_path: Path) -> None:
    """A cancellation file transitions the run to cancelled."""

    cancel_file = tmp_path / "cancel"
    cancel_file.write_text("stop", encoding="utf-8")
    log = SQLiteEventLog(tmp_path / "runs.sqlite")
    try:
        runner = AgentRunner(
            provider=FakeLLMAdapter(),
            event_log=log,
            tools=build_default_tools(root=tmp_path),
            safety_policy=SafetyPolicy(max_steps=5, cancellation_file=cancel_file),
        )
        result = runner.run("Create an agent launch checklist", run_id="run-cancel")
    finally:
        log.close()

    assert result.state == RunState.CANCELLED
