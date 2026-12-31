"""Tests for ``a2a serve``: real HTTP requests against a server on a free port, with offline providers."""

from __future__ import annotations

import http.client
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from multi_bot_agentic import cli
from multi_bot_agentic.a2a.cli import EXCLUDED_TOOLS, served_tools
from multi_bot_agentic.a2a.server import A2AServer, ServeError, ServerConfig
from multi_bot_agentic.a2a.service import RunSettings, TaskRecord, TaskService, TaskStore
from multi_bot_agentic.approval import ApprovalDecision, decide_interrupt
from multi_bot_agentic.event_log import SQLiteEventLog
from multi_bot_agentic.guardrails import GuardrailSet
from multi_bot_agentic.llm.fake import FakeLLMAdapter
from multi_bot_agentic.models import EventType, ModelOutput, ModelRequest, RunState
from multi_bot_agentic.runner import build_default_tools
from multi_bot_agentic.safety import SafetyPolicy
from multi_bot_agentic.usage import UsageLimits

ROOT = Path(__file__).resolve().parents[1]
GOAL = "Create a launch checklist"
TOKEN = "test-token-0123456789"
SECRET = "sk-internal-0123456789"


class _GatedProvider(FakeLLMAdapter):
    """Fake provider whose calls wait for ``release``; it counts them."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.goals: list[str] = []

    def complete(self, request: ModelRequest, timeout_seconds: float) -> ModelOutput:
        self.goals.append(request.goal)
        self.entered.set()
        assert self.release.wait(10)
        return super().complete(request, timeout_seconds)


class _FailingProvider(FakeLLMAdapter):
    def complete(self, request: ModelRequest, timeout_seconds: float) -> ModelOutput:
        raise RuntimeError(f"POST https://internal.example/v1?key={SECRET} failed for {request.goal}")


class _Agent:
    """A served agent under test."""

    def __init__(self, path: Path, provider: FakeLLMAdapter | None = None, **options: Any) -> None:
        self.path = path
        self.lines: list[str] = []
        self.stopped = False
        policy: SafetyPolicy = options.pop("policy", SafetyPolicy())
        allowed: frozenset[str] = options.pop("allowed_tools", policy.allowed_tools - EXCLUDED_TOOLS)
        concurrent, queued = options.pop("max_concurrent", 2), options.pop("max_queued", 8)
        config = ServerConfig(port=0, **options)
        self.service = TaskService(
            path,
            RunSettings(
                policy=policy,
                allowed_tools=allowed,
                build_providers=lambda: (provider or FakeLLMAdapter(),),
                build_tools=lambda: build_default_tools(root=ROOT),
            ),
            max_concurrent=concurrent,
            max_queued=queued,
            log=self.lines.append,
            cancel_wait=5.0,
        )
        self.server = A2AServer(config, self.service, max_waiting=concurrent + queued, log=self.lines.append)
        self.port = self.server.server_port
        self.service.start()
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def stop(self) -> int:
        """Stop the server once; a test may stop it before the fixture does."""

        stopped, self.stopped = self.stopped, True
        return 0 if stopped else self.server.stop(5.0)

    def request(
        self, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None
    ) -> tuple[int, dict[str, str], Any]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        with closing(connection):
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            content = response.read()
            return response.status, dict(response.getheaders()), json.loads(content) if content else None

    def post(self, body: bytes, **headers: str) -> tuple[int, dict[str, str], Any]:
        sent = {"Content-Type": "application/json", "A2A-Version": "1.0"}
        sent.update({name.replace("_", "-"): value for name, value in headers.items()})
        return self.request("POST", "/", body, sent)

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        status, _, answer = self.post(
            json.dumps({"jsonrpc": "2.0", "id": 7, "method": method, "params": params or {}}).encode()
        )
        assert status == 200, answer
        assert answer["jsonrpc"] == "2.0" and answer["id"] == 7
        assert isinstance(answer, dict)
        return answer

    def send(self, text: str = GOAL, **configuration: Any) -> dict[str, Any]:
        answer = self.call("SendMessage", {"message": _message(text), "configuration": configuration})
        task = answer["result"]["task"]
        assert isinstance(task, dict)
        return task

    def state(self, task_id: str) -> str:
        return str(self.call("GetTask", {"id": task_id})["result"]["status"]["state"])

    def wait_for(self, task_id: str, state: str) -> dict[str, Any]:
        _until(lambda: self.state(task_id) == state)
        result = self.call("GetTask", {"id": task_id})["result"]
        assert isinstance(result, dict)
        return result


def _message(text: str = GOAL, **fields: Any) -> dict[str, Any]:
    return {"messageId": "msg-1", "role": "ROLE_USER", "parts": [{"text": text}], **fields}


def _until(condition: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


Start = Callable[..., _Agent]


@pytest.fixture
def start(tmp_path: Path) -> Iterator[Start]:
    agents: list[_Agent] = []

    def _start(provider: FakeLLMAdapter | None = None, **options: Any) -> _Agent:
        agents.append(_Agent(tmp_path / "runs.sqlite", provider, **options))
        return agents[-1]

    yield _start
    for agent in agents:
        agent.stop()


def _foreign_lease(
    path: Path, run_id: str, *, held: bool, token: str = "foreign", host: str = socket.gethostname()
) -> None:
    """Let another live process (the parent of this one) hold the run's lease, or give it back."""

    with closing(sqlite3.connect(path)) as connection:
        connection.execute("DELETE FROM run_leases WHERE run_id = ?", (run_id,))
        if held:
            row = (run_id, token, os.getppid(), host, "2026-12-31T00:00:00+00:00")
            connection.execute("INSERT INTO run_leases VALUES (?, ?, ?, ?, ?)", row)
        connection.commit()


def _started_task(path: Path, task_id: str) -> None:
    """Record a task whose run took a step and has no end, as a killed server leaves it."""

    with TaskStore(path) as store:
        store.add(TaskRecord(task_id, "ctx", "msg", "2026-12-31T00:00:00+00:00"))
        store.events.append(task_id, RunState.CREATED, EventType.RUN_CREATED, {"goal": GOAL})
        store.events.append(
            task_id, RunState.OBSERVING, EventType.STATE_TRANSITION, {"from": "created", "to": "observing"}
        )


def _approve(path: Path, run_id: str) -> None:
    with closing(SQLiteEventLog(path)) as log:
        decide_interrupt(log, None, ApprovalDecision.APPROVED, decided_by="ops", run_id=run_id)


def _events(path: Path, run_id: str) -> list[str]:
    with closing(SQLiteEventLog(path)) as log:
        return [event.event_type for event in log.list_events(run_id)]


def test_agent_card_declares_only_what_is_implemented(start: Start) -> None:
    agent = start(name="Planner", description="Plans launches.", version="1.2.3")
    status, headers, card = agent.request("GET", "/.well-known/agent-card.json")

    assert status == 200
    assert headers["Content-Type"] == "application/json"
    assert card == {
        "name": "Planner",
        "description": "Plans launches.",
        "version": "1.2.3",
        "supportedInterfaces": [
            {"url": f"http://127.0.0.1:{agent.port}/", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
        ],
        "capabilities": {"streaming": False, "pushNotifications": False, "extendedAgentCard": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": card["skills"],
    }
    unchanged = agent.request("GET", "/.well-known/agent-card.json", headers={"If-None-Match": headers["ETag"]})
    assert unchanged[0] == 304 and unchanged[2] is None


def test_message_runs_once_and_is_readable_after_a_restart(
    start: Start, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = start()
    task = first.send()

    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    assert "message" not in task["status"]
    assert task["status"]["timestamp"].endswith("Z") and len(task["status"]["timestamp"]) == 24
    assert task["artifacts"] == [
        {
            "artifactId": "answer",
            "name": "answer",
            "parts": [{"text": "synthesized plan from 3 observations", "mediaType": "text/plain"}],
        }
    ]
    assert task["history"] == [
        {
            "messageId": "msg-1",
            "contextId": task["contextId"],
            "taskId": task["id"],
            "role": "ROLE_USER",
            "parts": [{"text": GOAL, "mediaType": "text/plain"}],
        }
    ]
    assert first.stop() == 0

    second = start()
    assert second.call("GetTask", {"id": task["id"]})["result"] == task
    assert "history" not in second.call("GetTask", {"id": task["id"], "historyLength": 0})["result"]
    # The task is an ordinary run: the command line reads it by the same id.
    assert cli.main(["report", "--event-log", str(tmp_path / "runs.sqlite"), "--run-id", task["id"]]) == 0
    assert json.loads(capsys.readouterr().out)["runs"][0]["final_state"] == "succeeded"
    trace = ["trace", "--event-log", str(tmp_path / "runs.sqlite"), "--run-id", task["id"], "--format", "mermaid"]
    assert cli.main(trace) == 0
    assert "resumed" not in capsys.readouterr().out


def test_return_immediately_and_context(start: Start) -> None:
    provider = _GatedProvider()
    agent = start(provider)
    answer = agent.call(
        "SendMessage",
        {"message": _message(contextId="ctx-1"), "configuration": {"returnImmediately": True}},
    )
    task = answer["result"]["task"]
    assert task["contextId"] == "ctx-1"
    assert task["status"]["state"] in {"TASK_STATE_SUBMITTED", "TASK_STATE_WORKING"}
    assert provider.entered.wait(5)
    assert agent.state(task["id"]) == "TASK_STATE_WORKING"
    provider.release.set()
    assert agent.wait_for(task["id"], "TASK_STATE_COMPLETED")["contextId"] == "ctx-1"


def test_specified_errors_for_methods(start: Start) -> None:
    agent = start()
    expected = {
        "SendStreamingMessage": -32004,
        "SubscribeToTask": -32004,
        "ListTasks": -32004,
        "GetExtendedAgentCard": -32004,
        "CreateTaskPushNotificationConfig": -32003,
        "GetTaskPushNotificationConfig": -32003,
        "ListTaskPushNotificationConfigs": -32003,
        "DeleteTaskPushNotificationConfig": -32003,
        "message/send": -32601,
        "sendMessage": -32601,
    }
    assert {method: agent.call(method)["error"]["code"] for method in expected} == expected
    error = agent.call("GetTask", {"id": "unknown"})["error"]
    assert error["code"] == -32001
    assert error["data"][0]["reason"] == "TASK_NOT_FOUND" and error["data"][0]["domain"] == "a2a-protocol.org"
    assert agent.call("CancelTask", {"id": "unknown"})["error"]["code"] == -32001


@pytest.mark.parametrize(
    ("params", "code"),
    [
        ({}, -32602),
        ({"message": _message(role="ROLE_AGENT")}, -32602),
        ({"message": _message(role="user")}, -32602),
        ({"message": _message(messageId="")}, -32602),
        ({"message": _message(messageId="a\ud800")}, -32602),
        ({"message": _message(contextId="has space")}, -32602),
        ({"message": _message(parts=[])}, -32602),
        ({"message": _message(parts=[{}])}, -32602),
        ({"message": _message(parts=[{"text": "a", "url": "https://example.com"}])}, -32602),
        ({"message": _message(parts=[{"text": 1}])}, -32602),
        ({"message": _message("  \n")}, -32602),
        ({"message": _message("x" * 4001)}, -32602),
        ({"message": _message("broken \ud800")}, -32602),
        ({"message": _message(), "tenant": "other"}, -32602),
        ({"message": _message(), "configuration": {"historyLength": -1}}, -32602),
        ({"message": _message(), "configuration": {"historyLength": 10**400}}, -32602),
        ({"message": _message(), "configuration": {"returnImmediately": "yes"}}, -32602),
        ({"message": _message(), "metadata": 42}, -32602),
        ({"message": _message(metadata=[])}, -32602),
        ({"message": _message(referenceTaskIds="task")}, -32602),
        ({"message": _message(referenceTaskIds=[1])}, -32602),
        ({"message": _message(extensions={"a": 1})}, -32602),
        ({"message": _message(parts=[{"text": "a", "metadata": "x"}])}, -32602),
        ({"message": _message(parts=[{"text": "a", "filename": 0}])}, -32602),
        ({"message": _message(parts=[{"raw": "aGk="}])}, -32005),
        ({"message": _message(parts=[{"text": "a"}, {"url": "file:///etc/passwd"}])}, -32005),
        ({"message": _message(parts=[{"data": None}])}, -32005),
        ({"message": _message(parts=[{"text": "<b>", "mediaType": "text/html"}])}, -32005),
        ({"message": _message(), "configuration": {"acceptedOutputModes": ["image/png"]}}, -32005),
        ({"message": _message(), "configuration": {"taskPushNotificationConfig": {"url": "https://x"}}}, -32003),
        ({"message": _message(taskId="unknown")}, -32001),
    ],
)
def test_invalid_messages_start_no_run(start: Start, params: dict[str, Any], code: int) -> None:
    agent = start()
    assert agent.call("SendMessage", params)["error"]["code"] == code
    with TaskStore(agent.path) as store:
        assert store.events.list_events() == []


@pytest.mark.parametrize(
    ("body", "code", "request_id"),
    [
        (b"{", -32700, None),
        (b"\xff\xfe", -32700, None),
        (b"[" * 100_000, -32700, None),
        (b'{"jsonrpc":"2.0","id":1,"method":"GetTask","params":{"id":NaN}}', -32700, None),
        (b'{"jsonrpc":"2.0","id":1,"id":2,"method":"GetTask"}', -32700, None),
        (b'[{"jsonrpc":"2.0","id":1,"method":"GetTask"}]', -32600, None),
        (b'{"jsonrpc":"2.0","method":"GetTask"}', -32600, None),
        (b'{"jsonrpc":"2.0","id":true,"method":"GetTask"}', -32600, None),
        (b'{"jsonrpc":"1.0","id":3,"method":"GetTask"}', -32600, 3),
        (b'{"jsonrpc":"2.0","id":"a","method":"GetTask","params":[1]}', -32600, "a"),
    ],
)
def test_malformed_requests(start: Start, body: bytes, code: int, request_id: int | str | None) -> None:
    status, _, answer = start().post(body)
    assert (status, answer["error"]["code"], answer["id"]) == (200, code, request_id)


def test_only_version_1_0_is_served(start: Start) -> None:
    agent = start()
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "GetTask", "params": {"id": "x"}}).encode()
    codes = {
        version: agent.post(body, A2A_Version=version)[2]["error"]["code"] for version in ("", "0.3", "1.1", "1.0.1")
    }
    # Without a version the specification assumes 0.3; the patch number does not matter.
    assert codes == {"": -32009, "0.3": -32009, "1.1": -32009, "1.0.1": -32001}
    query = agent.request("POST", "/?A2A-Version=1.0", body, {"Content-Type": "application/json"})
    assert query[2]["error"]["code"] == -32001


def test_message_to_an_existing_task_is_refused(start: Start) -> None:
    agent = start()
    task = agent.send()
    assert agent.call("CancelTask", {"id": task["id"], "metadata": 42})["error"]["code"] == -32602
    follow_up = agent.call("SendMessage", {"message": _message(taskId=task["id"])})
    assert follow_up["error"]["code"] == -32004
    mismatch = agent.call("SendMessage", {"message": _message(taskId=task["id"], contextId="other")})
    assert mismatch["error"]["code"] == -32602


def test_cancel_running_queued_and_finished_tasks(start: Start) -> None:
    provider = _GatedProvider()
    agent = start(provider, max_concurrent=1)
    running = agent.send("first", returnImmediately=True)["id"]
    assert provider.entered.wait(5)
    queued = agent.send("second", returnImmediately=True)["id"]
    assert agent.state(queued) == "TASK_STATE_SUBMITTED"

    canceled = agent.call("CancelTask", {"id": queued})["result"]
    assert canceled["status"]["state"] == "TASK_STATE_CANCELED"
    assert _events(agent.path, queued)[-1] == "run_cancelled"

    with ThreadPoolExecutor(1) as pool:
        answer = pool.submit(agent.call, "CancelTask", {"id": running})
        _until(lambda: agent.service._jobs[running].cancel.is_set())
        provider.release.set()
        assert answer.result(10)["result"]["status"]["state"] == "TASK_STATE_CANCELED"
    assert provider.goals == ["first"]
    assert agent.call("CancelTask", {"id": running})["error"]["code"] == -32002


def test_approval_pause_continues_after_a_human_decides(start: Start) -> None:
    policy = SafetyPolicy(require_approval=frozenset({"checklist"}))
    first = start(policy=policy)
    task = first.send()
    assert task["status"]["state"] == "TASK_STATE_AUTH_REQUIRED"
    note = task["status"]["message"]
    assert note["role"] == "ROLE_AGENT" and "checklist" in note["parts"][0]["text"]
    assert GOAL not in note["parts"][0]["text"]
    first.stop()

    # The pause outlives the server; the decision is made on the command line.
    second = start(policy=policy)
    assert second.state(task["id"]) == "TASK_STATE_AUTH_REQUIRED"
    # A command line that holds the run right then only delays the continuation.
    _foreign_lease(second.path, task["id"], held=True)
    _approve(second.path, task["id"])
    time.sleep(0.7)
    assert second.state(task["id"]) == "TASK_STATE_SUBMITTED"
    assert _events(second.path, task["id"])[-1] == "approval_decision"
    _foreign_lease(second.path, task["id"], held=False)
    done = second.wait_for(task["id"], "TASK_STATE_COMPLETED")
    assert done["artifacts"][0]["parts"][0]["text"].startswith("synthesized plan")

    other = second.send()
    canceled = second.call("CancelTask", {"id": other["id"]})["result"]
    assert canceled["status"]["state"] == "TASK_STATE_CANCELED"


def test_failure_guardrail_and_limit_states_hide_internal_text(start: Start, tmp_path: Path) -> None:
    failing = start(_FailingProvider())
    failed = failing.send("a private goal")
    failing.stop()
    assert failed["status"]["state"] == "TASK_STATE_FAILED"
    assert SECRET not in json.dumps(failed) and "internal.example" not in json.dumps(failed)

    config = tmp_path / "guardrails.json"
    check = {"type": "max_chars", "name": "no-secret-project", "stages": ["input"], "max_chars": 5, "action": "block"}
    config.write_text(json.dumps({"guardrails": [check]}), encoding="utf-8")
    guarded = start(policy=SafetyPolicy(guardrails=GuardrailSet.load(config)))
    blocked = guarded.send("tell me about falcon")
    guarded.stop()
    assert blocked["status"]["state"] == "TASK_STATE_REJECTED"
    assert "no-secret-project" not in json.dumps(blocked)

    limited = start(policy=SafetyPolicy(usage_limits=UsageLimits(max_requests=1))).send()
    assert limited["status"]["state"] == "TASK_STATE_FAILED"
    assert "usage limit" in limited["status"]["message"]["parts"][0]["text"]


CRASHING_SERVER = """
import os, sys, threading
from pathlib import Path
from multi_bot_agentic.a2a import protocol
from multi_bot_agentic.a2a.service import RunSettings, TaskService
from multi_bot_agentic.llm.fake import FakeLLMAdapter
from multi_bot_agentic.runner import build_default_tools
from multi_bot_agentic.safety import SafetyPolicy

entered = threading.Event()

class Blocked(FakeLLMAdapter):
    def complete(self, request, timeout_seconds):
        entered.set()
        threading.Event().wait()

policy = SafetyPolicy()
settings = RunSettings(
    policy=policy,
    allowed_tools=policy.allowed_tools,
    build_providers=lambda: (Blocked(),),
    build_tools=lambda: build_default_tools(root=Path.cwd()),
)
service = TaskService(Path(sys.argv[1]), settings, max_concurrent=1)
service.start()
for goal in ("first", "second"):
    message = {"messageId": goal, "role": "ROLE_USER", "parts": [{"text": goal}]}
    params = {"message": message, "configuration": {"returnImmediately": True}}
    print(service.send(protocol.parse_send(params, max_chars=100))["id"], flush=True)
    assert entered.wait(10)
os._exit(9)
"""


def test_crash_loses_no_accepted_task(start: Start, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log = tmp_path / "runs.sqlite"
    environment = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    crashed = subprocess.run(
        [sys.executable, "-c", CRASHING_SERVER, str(log)], env=environment, capture_output=True, text=True, timeout=30
    )
    assert crashed.returncode == 9, crashed.stderr
    running, queued = crashed.stdout.split()

    # The queued task is a recorded run although no worker ever took it.
    assert cli.main(["report", "--event-log", str(log), "--run-id", queued]) == 0
    assert json.loads(capsys.readouterr().out)["runs"][0]["run_id"] == queued
    agent = start()
    assert agent.wait_for(queued, "TASK_STATE_COMPLETED")["history"][0]["parts"][0]["text"] == "second"
    # The task that was running is not executed twice: its run gets a recorded end.
    agent.wait_for(running, "TASK_STATE_FAILED")
    assert _events(log, running)[-1] == "run_failed"
    assert cli.main(["resume", "--event-log", str(log), "--run-id", running, "--provider", "fake"]) != 0
    assert agent.state(running) == "TASK_STATE_FAILED"


def test_failed_is_reported_only_after_a_recorded_end(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
    agent = start()
    for task_id in ("finishing", "dead"):
        _started_task(agent.path, task_id)
        _foreign_lease(agent.path, task_id, held=True)
    agent.stop()
    acquire = SQLiteEventLog.acquire_lease

    def finish_first(self: SQLiteEventLog, run_id: str) -> Any:
        # The other process ends its run and gives the lease back right before this server looks at the lease.
        if run_id == "finishing" and "run_completed" not in _events(agent.path, run_id):
            with closing(SQLiteEventLog(agent.path)) as other:
                other.append(run_id, RunState.SUCCEEDED, EventType.RUN_COMPLETED, {"answer": "done", "steps": 1})
            _foreign_lease(agent.path, run_id, held=False)
        return acquire(self, run_id)

    again = start()
    assert {again.state("finishing"), again.state("dead")} == {"TASK_STATE_WORKING"}
    monkeypatch.setattr(SQLiteEventLog, "acquire_lease", finish_first)
    seen: list[str] = []
    while "TASK_STATE_COMPLETED" not in seen and len(seen) < 5000:
        seen.append(again.state("finishing"))
    assert set(seen) <= {"TASK_STATE_WORKING", "TASK_STATE_COMPLETED"} and seen[-1] == "TASK_STATE_COMPLETED"
    assert _events(agent.path, "finishing").count("run_failed") == 0

    assert again.state("dead") == "TASK_STATE_WORKING"
    assert again.call("CancelTask", {"id": "dead"})["error"]["code"] == -32002
    _foreign_lease(agent.path, "dead", held=False)
    again.wait_for("dead", "TASK_STATE_FAILED")
    assert _events(agent.path, "dead")[-1] == "run_failed"


def test_only_the_lease_of_an_earlier_server_is_taken_over(start: Start, tmp_path: Path) -> None:
    log = tmp_path / "runs.sqlite"
    for task_id in ("server", "resumed-here", "resumed-elsewhere"):
        _started_task(log, task_id)
    # An earlier server is gone for sure, whatever its process id and host name say (a recreated container).
    _foreign_lease(log, "server", held=True, token="a2a-0", host="old-container")
    _foreign_lease(log, "resumed-elsewhere", held=True)
    with closing(SQLiteEventLog(log)) as same_process:
        lease, acquired = same_process.acquire_lease("resumed-here")
        assert acquired
        agent = start()
        agent.wait_for("server", "TASK_STATE_FAILED")
        time.sleep(0.7)
        for task_id in ("resumed-here", "resumed-elsewhere"):
            assert agent.state(task_id) == "TASK_STATE_WORKING"
            assert "run_failed" not in _events(log, task_id)
        assert same_process.current_lease("resumed-here") == lease
        same_process.release_lease(lease)
    agent.wait_for("resumed-here", "TASK_STATE_FAILED")
    # Runs the operator started without A2A stay invisible.
    with closing(SQLiteEventLog(log)) as events:
        events.append("operator-run", RunState.CREATED, EventType.RUN_CREATED, {"goal": "private"})
    assert agent.call("GetTask", {"id": "operator-run"})["error"]["code"] == -32001


def test_one_server_per_event_log(
    start: Start, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("MULTIBOT_A2A_TOKEN", raising=False)
    first = start()
    (tmp_path / "alias.sqlite").symlink_to(first.path)
    for name in ("runs.sqlite", "alias.sqlite"):
        assert cli.main(["a2a", "serve", "--port", "0", "--event-log", str(tmp_path / name)]) == 2
        assert "another a2a server uses the event log" in capsys.readouterr().err
    # Other commands keep working next to the server, and stopping it frees the log.
    task = first.send()
    assert cli.main(["report", "--event-log", str(first.path), "--run-id", task["id"]]) == 0
    first.stop()
    assert start().state(task["id"]) == "TASK_STATE_COMPLETED"


def test_failed_start_leaves_accepted_tasks_alone(
    start: Start, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("MULTIBOT_A2A_TOKEN", raising=False)
    log = tmp_path / "runs.sqlite"
    settings = RunSettings(
        policy=SafetyPolicy(),
        allowed_tools=frozenset({"checklist"}),
        build_providers=lambda: (FakeLLMAdapter(),),
        build_tools=lambda: build_default_tools(root=ROOT),
    )
    with TaskStore(log) as store:
        store.add(TaskRecord("waiting", "ctx", "msg", "2026-12-31T00:00:00+00:00"))
        settings.runner(store.events, threading.Event()).accept(GOAL, "waiting")
    accepted = _events(log, "waiting")
    with socket.create_server(("127.0.0.1", 0)) as occupied:
        port = str(occupied.getsockname()[1])
        assert cli.main(["a2a", "serve", "--port", port, "--provider", "fake", "--event-log", str(log)]) == 2
    assert "cannot listen on" in capsys.readouterr().err
    # Nothing ran, and nothing was canceled: the next server that starts executes the task.
    assert _events(log, "waiting") == accepted
    start().wait_for("waiting", "TASK_STATE_COMPLETED")


def test_decision_made_while_no_server_runs_is_picked_up(start: Start) -> None:
    policy = SafetyPolicy(require_approval=frozenset({"checklist"}))
    first = start(policy=policy)
    task_id = first.send()["id"]
    first.stop()
    _approve(first.path, task_id)
    start(policy=policy).wait_for(task_id, "TASK_STATE_COMPLETED")


def test_approved_tasks_wait_for_room(start: Start) -> None:
    provider = _GatedProvider()
    provider.release.set()
    policy = SafetyPolicy(require_approval=frozenset({"checklist"}))
    agent = start(provider, policy=policy, max_concurrent=1, max_queued=0)
    paused = [agent.send(f"goal {n}")["id"] for n in range(4)]
    provider.release.clear()
    # The runs above set this before they paused; from here on it means that an approved run is in a model call.
    provider.entered.clear()
    for task_id in paused:
        _approve(agent.path, task_id)
    _until(lambda: agent.service._backlog == 3)
    assert len(agent.service._jobs) == 1
    assert provider.entered.wait(5)
    states = sorted(agent.state(task_id) for task_id in paused)
    assert states == ["TASK_STATE_SUBMITTED"] * 3 + ["TASK_STATE_WORKING"]
    # New messages wait behind the approved tasks, also when a run has just ended.
    body = json.dumps({"jsonrpc": "2.0", "id": 9, "method": "SendMessage", "params": {"message": _message()}}).encode()
    assert agent.post(body)[0] == 503
    most = [0]

    def all_completed() -> bool:
        most.append(len(agent.service._jobs))
        return all(agent.state(task_id) == "TASK_STATE_COMPLETED" for task_id in paused)

    provider.release.set()
    _until(all_completed)
    assert max(most) <= 1
    _until(lambda: agent.post(body)[0] == 200)


def test_shutdown_cancels_what_waits_and_reports_what_does_not_stop(start: Start) -> None:
    provider = _GatedProvider()
    policy = SafetyPolicy(require_approval=frozenset({"checklist"}))
    provider.release.set()
    agent = start(provider, policy=policy, max_concurrent=1, max_queued=1)
    undecided, approved = agent.send("undecided")["id"], agent.send("approved")["id"]
    provider.release.clear()
    provider.entered.clear()
    with ThreadPoolExecutor(2) as pool:
        stuck = pool.submit(agent.call, "SendMessage", {"message": _message("stuck")})
        assert provider.entered.wait(5)
        queued = pool.submit(agent.send, "queued")
        _until(lambda: len(agent.service._jobs) == 2)
        _approve(agent.path, approved)
        _until(lambda: agent.service._backlog == 1)
        agent.stopped = True
        assert agent.server.stop(0.3) == 1

        # The task in a model call may still end, so its caller only hears that the server stopped first.
        error = stuck.result(10)["error"]
        assert error["code"] == -32603 and error["data"][0]["reason"] == "TASK_INTERRUPTED"
        stuck_id = error["data"][0]["metadata"]["taskId"]
        assert not set(_events(agent.path, stuck_id)) & {"run_failed", "run_cancelled", "run_completed"}
        # What had not started is canceled for good: the next server does not run it.
        task = queued.result(10)
        assert task["status"]["state"] == "TASK_STATE_CANCELED"
        for task_id in (task["id"], approved):
            assert _events(agent.path, task_id)[-1] == "run_cancelled"
        assert "llm_usage" not in _events(agent.path, task["id"])
        provider.release.set()
        _until(lambda: not agent.service._jobs)
    again = start(policy=policy)
    assert again.state(undecided) == "TASK_STATE_AUTH_REQUIRED"
    assert again.state(task["id"]) == again.state(approved) == "TASK_STATE_CANCELED"


def test_caller_cannot_choose_provider_tools_or_files(start: Start) -> None:
    agent = start(FakeLLMAdapter(tool_name="readonly_file"))
    settings = {"provider": "openai", "allowed_tools": ["readonly_file"], "event_log": "/x", "max_steps": 99}
    answer = agent.call(
        "SendMessage", {"message": _message("README.md", metadata=settings), "metadata": settings, **settings}
    )
    task = answer["result"]["task"]
    with closing(SQLiteEventLog(agent.path)) as log:
        events = log.list_events(task["id"])
    assert events[0].payload == {"goal": "README.md", "provider": "fake"}
    # The default scope leaves out the tool that reads files, so the model's requests for it are never run.
    decisions = [event.payload["rationale"]["rule_id"] for event in events if event.event_type == "decision"]
    assert "model.disallowed-tool-request" in decisions
    assert not [event for event in events if event.payload.get("kind") == "tool"]


def test_failed_task_never_starts_again(start: Start, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    agent = start(policy=SafetyPolicy(usage_limits=UsageLimits(max_requests=1)))
    failed = agent.send()
    assert failed["status"]["state"] == "TASK_STATE_FAILED"
    log = ["--event-log", str(agent.path), "--run-id", failed["id"], "--provider", "fake", "--max-requests", "9"]
    # The command line does not continue a served run with its own, wider tool allowlist.
    assert cli.main(["resume", *log]) != 0
    assert "active bot is not registered: a2a" in capsys.readouterr().err
    assert cli.main(["fork", *log, "--at-step", "0", "--new-run-id", "wider"]) != 0
    assert "ran as bot a2a, which is not registered" in capsys.readouterr().err
    bots = tmp_path / "bots.json"
    bots.write_text(json.dumps({"bots": {"a2a": {"allowed_tools": ["checklist"]}}}), encoding="utf-8")
    assert cli.main(["fork", *log, "--at-step", "1", "--new-run-id", "retry", "--bots", str(bots)]) == 0
    # Even when the operator resumes the run, the ended task keeps the state its caller was told.
    assert cli.main(["resume", *log, "--bots", str(bots)]) == 0
    assert _events(agent.path, failed["id"])[-1] == "run_completed"
    assert agent.call("GetTask", {"id": failed["id"]})["result"] == failed


def test_host_origin_token_and_content_type_are_checked(start: Start) -> None:
    agent = start(token=TOKEN, public_url="https://agent.example.com/planner/")
    card = agent.request("GET", "/.well-known/agent-card.json", headers={"Host": "agent.example.com"})[2]
    assert card["supportedInterfaces"][0]["url"] == "https://agent.example.com/planner/"
    assert card["securitySchemes"] == {"bearer": {"httpAuthSecurityScheme": {"scheme": "Bearer"}}}
    assert card["securityRequirements"] == [{"schemes": {"bearer": {"list": []}}}]

    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": _message()}}).encode()
    good = {"Authorization": f"Bearer {TOKEN}"}
    statuses = {
        "no token": agent.post(body)[0],
        "wrong token": agent.post(body, Authorization=f"Bearer {TOKEN}x")[0],
        "other scheme": agent.post(body, Authorization=f"Basic {TOKEN}")[0],
        "non-ascii token": agent.post(body, Authorization="Bearer \xe9")[0],
        "rebinding": agent.post(body, Host=f"evil.example:{agent.port}", **good)[0],
        "other port": agent.post(body, Host="127.0.0.1:1", **good)[0],
        "web page": agent.post(body, Origin=f"http://127.0.0.1:{agent.port}", **good)[0],
        "form": agent.post(body, Content_Type="text/plain", **good)[0],
        "path": agent.request("POST", "/rpc", body, good)[0],
        "verb": agent.request("GET", "/", headers=good)[0],
        "unknown verb": agent.request("PUT", "/", body, good)[0],
    }
    assert statuses == {
        "no token": 401,
        "wrong token": 401,
        "other scheme": 401,
        "non-ascii token": 401,
        "rebinding": 403,
        "other port": 403,
        "web page": 403,
        "form": 415,
        "path": 404,
        "verb": 405,
        "unknown verb": 501,
    }
    assert agent.post(body)[1]["WWW-Authenticate"] == "Bearer"
    with TaskStore(agent.path) as store:
        assert store.events.list_events() == []
    assert agent.post(body, **good)[2]["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED"


@pytest.mark.parametrize(
    "options",
    [
        {"host": "0.0.0.0", "public_url": "http://10.0.0.5:8765/"},
        {"host": "192.168.1.5"},
        {"host": "::"},
        {"host": "0.0.0.0", "token": TOKEN},
        {"host": "example.com", "token": TOKEN},
        {"public_url": "https://agent.example.com/"},
        {"public_url": "http://10.0.0.5/"},
        {"token": "short"},
        {"token": "has a space in the middle"},
        {"public_url": "ftp://agent.example.com/", "token": TOKEN},
        {"public_url": "https://user:pw@agent.example.com/", "token": TOKEN},
        {"public_url": "https://agent.example.com:99999/", "token": TOKEN},
    ],
)
def test_unsafe_server_settings_are_refused(options: dict[str, Any]) -> None:
    with pytest.raises(ServeError):
        ServerConfig(**options)
    assert ServerConfig(host="0.0.0.0", token=TOKEN, public_url="https://agent.example.com/").exposed
    assert not ServerConfig(host="::1", public_url="http://localhost:9000/agent/").exposed


def _raw(agent: _Agent, data: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", agent.port), timeout=10) as connection:
        connection.sendall(data)
        received = b""
        while chunk := connection.recv(65536):
            received += chunk
    return received


def test_size_length_and_read_time_are_bounded(start: Start) -> None:
    agent = start(max_request_bytes=2048, read_seconds=0.5)
    head = f"POST / HTTP/1.1\r\nHost: 127.0.0.1:{agent.port}\r\nContent-Type: application/json\r\n".encode()
    assert agent.post(b"x" * 100_000)[0] == 413
    assert b" 413 " in _raw(agent, head + b"Content-Length: " + b"9" * 30 + b"\r\n\r\n").split(b"\r\n")[0]
    for headers in (b"", b"Content-Length: -1\r\n", b"Content-Length: 5\r\nContent-Length: 6\r\n"):
        assert b" 411 " in _raw(agent, head + headers + b"\r\n").split(b"\r\n")[0]
    chunked = head + b"Transfer-Encoding: chunked\r\nContent-Length: 5\r\n\r\n0\r\n\r\n"
    assert b" 411 " in _raw(agent, chunked).split(b"\r\n")[0]

    # Bytes that keep trickling in do not extend the deadline.
    begun = time.monotonic()
    with socket.create_connection(("127.0.0.1", agent.port), timeout=10) as connection:
        connection.sendall(head + b"Content-Length: 1000\r\n\r\n")
        connection.settimeout(0.1)
        received = b""
        while time.monotonic() - begun < 5 and not received:
            connection.sendall(b"x")
            try:
                received = connection.recv(65536)
            except TimeoutError:
                continue
    assert b" 408 " in received.split(b"\r\n")[0]


def test_runs_queue_and_connections_are_bounded(start: Start) -> None:
    provider = _GatedProvider()
    agent = start(provider, max_concurrent=1, max_queued=1, spare_connections=1)
    running = agent.send(returnImmediately=True)["id"]
    queued = agent.send(returnImmediately=True)["id"]
    body = json.dumps({"jsonrpc": "2.0", "id": 9, "method": "SendMessage", "params": {"message": _message()}}).encode()
    status, headers, answer = agent.post(body)
    assert (status, headers["Retry-After"], answer["id"], answer["error"]["code"]) == (503, "5", 9, -32603)

    idle = [socket.create_connection(("127.0.0.1", agent.port)) for _ in range(3)]
    try:
        _until(lambda: agent.request("GET", "/.well-known/agent-card.json")[0] == 503)
    finally:
        for connection in idle:
            connection.close()
    _until(lambda: agent.request("GET", "/.well-known/agent-card.json")[0] == 200)
    provider.release.set()
    agent.wait_for(running, "TASK_STATE_COMPLETED")
    agent.wait_for(queued, "TASK_STATE_COMPLETED")


def test_parallel_callers_get_their_own_runs(start: Start) -> None:
    agent = start(max_concurrent=4, max_queued=12)
    with ThreadPoolExecutor(12) as pool:
        tasks = list(pool.map(lambda n: agent.send(f"goal {n}"), range(12)))
    assert len({task["id"] for task in tasks}) == 12
    assert {task["status"]["state"] for task in tasks} == {"TASK_STATE_COMPLETED"}
    assert [task["history"][0]["parts"][0]["text"] for task in tasks] == [f"goal {n}" for n in range(12)]
    for task in tasks:
        assert _events(agent.path, task["id"]).count("run_created") == 1


def test_log_names_methods_and_ids_but_no_caller_text(start: Start) -> None:
    agent = start(_FailingProvider())
    agent.send("a private goal")
    agent.call("private-method")
    agent.request("GET", "/private-path")
    agent.post(b'{"private-json"')
    log = "\n".join(agent.lines)
    assert "SendMessage 200" in log and "unknown-method 200 error=-32601" in log and "404" in log
    assert "private" not in log and SECRET not in log


def test_stop_cancels_running_and_queued_tasks_and_answers_waiting_callers(start: Start) -> None:
    provider = _GatedProvider()
    agent = start(provider, max_concurrent=1)
    with ThreadPoolExecutor(2) as pool:
        waiting = pool.submit(agent.send, "first")
        assert provider.entered.wait(5)
        queued = agent.send("second", returnImmediately=True)["id"]
        stopping = pool.submit(agent.stop)
        _until(lambda: agent.service._closing)
        provider.release.set()
        assert stopping.result(10) == 0
        assert waiting.result(10)["status"]["state"] == "TASK_STATE_CANCELED"
    assert start().state(queued) == "TASK_STATE_CANCELED"
    assert provider.goals == ["first"]


def test_allow_tool_values() -> None:
    policy = SafetyPolicy()
    registered = set(build_default_tools(root=ROOT))
    default = served_tools(None, policy, registered)
    assert default == policy.allowed_tools - {"readonly_file", "regex", "regex_replace"}
    assert default < policy.allowed_tools and default <= registered
    assert served_tools(["checklist, echo", "csv"], policy, registered) == {"checklist", "echo", "csv"}
    assert not served_tools(["none"], policy, registered) & registered
    for values in (["checklst"], [""], ["none,echo"], ["*"]):
        with pytest.raises(ServeError):
            served_tools(values, policy, registered)


@pytest.mark.parametrize(
    ("argv", "environment", "message"),
    [
        (["--host", "0.0.0.0"], {}, "a token is required"),
        ([], {"MULTIBOT_A2A_TOKEN": " "}, "is set but empty"),
        (["--allow-tool", "checklst"], {}, "not a built-in tool: checklst"),
        (["--allow-tool", "echo", "--require-approval", "checklist"], {}, "matches no registered tool: checklist"),
        (["--provider", "nope"], {}, "unsupported provider"),
        (["--provider", "claude_code"], {}, "does not run claude_code"),
        (["--fallback-provider", "claude_code"], {}, "does not run claude_code"),
        (["--max-steps", "0"], {}, "max_steps"),
    ],
)
def test_serve_refuses_unusable_settings(
    argv: list[str],
    environment: dict[str, str],
    message: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("MULTIBOT_A2A_TOKEN", raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    assert cli.main(["a2a", "serve", "--port", "0", "--event-log", str(tmp_path / "x.sqlite"), *argv]) == 2
    assert message in capsys.readouterr().err


@pytest.mark.skipif(os.name == "nt", reason="sends SIGINT")
def test_command_serves_and_stops_on_ctrl_c(tmp_path: Path) -> None:
    environment = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    environment.pop("MULTIBOT_A2A_TOKEN", None)
    command = [sys.executable, "-m", "multi_bot_agentic.cli", "a2a", "serve", "--port", "0", "--provider", "fake"]
    process = subprocess.Popen(
        [*command, "--event-log", str(tmp_path / "runs.sqlite")],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        line = process.stdout.readline()
        port = int(line.split("http://127.0.0.1:")[1].split("/")[0])
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        with closing(connection):
            body = json.dumps(
                {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": _message()}}
            ).encode()
            connection.request("POST", "/", body, {"Content-Type": "application/json", "A2A-Version": "1.0"})
            task = json.loads(connection.getresponse().read())["result"]["task"]
        assert task["status"]["state"] == "TASK_STATE_COMPLETED"
        process.send_signal(signal.SIGINT)
        _, errors = process.communicate(timeout=15)
    finally:
        process.kill()
    assert process.returncode == 0
    assert "Traceback" not in errors and errors.rstrip().endswith("stopped")
