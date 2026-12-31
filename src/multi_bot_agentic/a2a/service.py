"""Run A2A tasks as durable runs: one task is one run in the event log, with the same id.

:class:`TaskStore` remembers which runs were started through A2A (table ``a2a_tasks`` in the event-log database).
:class:`TaskService` starts them on a bounded pool of worker threads, reads their state back from the event log, and
cancels them. Nothing about a task's outcome is kept in memory, so it can be read after a restart.
"""

from __future__ import annotations

import contextlib
import os
import socket
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from multi_bot_agentic.a2a import protocol
from multi_bot_agentic.approval import ApprovalError, paused_interrupt
from multi_bot_agentic.bots import BotSpec
from multi_bot_agentic.event_log import EventRecord, RunLease, SQLiteEventLog
from multi_bot_agentic.llm.base import LLMAdapter
from multi_bot_agentic.models import EventType, RunState
from multi_bot_agentic.pricing import PriceTable
from multi_bot_agentic.runner import AgentRunner, ResumeError, RunBusyError, terminal_state
from multi_bot_agentic.safety import SafetyPolicy
from multi_bot_agentic.tools.base import ToolAdapter

# The bot every served run is scoped to. Checkpoints record it, so a later ``resume`` or ``fork`` of the run cannot
# silently continue with the wider tool allowlist of the command line.
SERVED_BOT_ID = "a2a"
# How often paused tasks are checked for a human's decision.
APPROVAL_POLL_SECONDS = 0.5
# How long CancelTask waits for a running task to reach its next cancellation check.
CANCEL_WAIT_SECONDS = 10.0

TASKS_SQL = """
CREATE TABLE IF NOT EXISTS a2a_tasks (
  task_id TEXT PRIMARY KEY,
  context_id TEXT NOT NULL,
  message_id TEXT NOT NULL,
  accepted_at TEXT NOT NULL,
  pid INTEGER NOT NULL,
  host TEXT NOT NULL
)
"""

_TERMINAL_EVENTS = frozenset({EventType.RUN_COMPLETED.value, EventType.RUN_FAILED.value, EventType.RUN_CANCELLED.value})
# Run state -> task state and the text the caller gets. The run's recorded reason is never sent: it can hold internal
# error text, the name of a guardrail, or a path.
_ENDED: dict[RunState, tuple[str, str]] = {
    RunState.SUCCEEDED: (protocol.COMPLETED, ""),
    RunState.FAILED: (protocol.FAILED, "The agent could not finish this task."),
    RunState.OUTPUT_INVALID: (protocol.FAILED, "The agent did not produce a valid answer."),
    RunState.GUARDRAIL_TRIPPED: (protocol.REJECTED, "A safety check of this agent refused the task."),
    RunState.CANCELLED: (protocol.CANCELED, "The task was canceled."),
}
_USAGE_LIMIT_NOTE = "The task stopped at a usage limit set by the operator of this agent."
_INTERRUPTED_NOTE = "The agent stopped before it finished this task."


class BusyError(protocol.A2AError):
    """Every run slot and queue place is taken, or the server is shutting down: the caller can try again."""

    def __init__(self, detail: str) -> None:
        super().__init__(-32603, f"{detail}; try again later")


@dataclass(frozen=True)
class ServedPolicy(SafetyPolicy):
    """A safety policy whose run can also be canceled from another thread."""

    cancel: threading.Event = field(default_factory=threading.Event)

    def is_cancelled(self) -> bool:
        """Return whether ``CancelTask``, a shutdown, or the cancellation file asked the run to stop."""

        return self.cancel.is_set() or super().is_cancelled()


@dataclass(frozen=True)
class RunSettings:
    """What every served run uses. All of it comes from the operator; a caller only supplies the goal.

    Attributes:
        policy: Safety policy: step budget, usage limits, approvals, guardrails, timeouts.
        allowed_tools: Tools a run may call.
        build_providers: Builds the provider and its fallbacks for one run.
        build_tools: Builds the tool registry for one run.
        price_table: Prices for cost limits.
    """

    policy: SafetyPolicy
    allowed_tools: frozenset[str]
    build_providers: Callable[[], Sequence[LLMAdapter]]
    build_tools: Callable[[], dict[str, ToolAdapter]]
    price_table: PriceTable = field(default_factory=PriceTable)

    def runner(self, event_log: SQLiteEventLog, cancel: threading.Event) -> AgentRunner:
        """Build the runner of one run (a runner keeps state, so runs never share one)."""

        provider, *fallbacks = self.build_providers()
        shared = {item.name: getattr(self.policy, item.name) for item in fields(SafetyPolicy)}
        return AgentRunner(
            provider=provider,
            event_log=event_log,
            tools=self.build_tools(),
            safety_policy=ServedPolicy(**shared, cancel=cancel),
            bots={SERVED_BOT_ID: BotSpec(bot_id=SERVED_BOT_ID, name="A2A", allowed_tools=self.allowed_tools)},
            active_bot_id=SERVED_BOT_ID,
            price_table=self.price_table,
            fallback_providers=fallbacks,
        )


@dataclass(frozen=True)
class TaskRecord:
    """One accepted task. ``task_id`` is also the run id; ``pid`` and ``host`` name the process that accepted it."""

    task_id: str
    context_id: str
    message_id: str
    accepted_at: str
    pid: int
    host: str


class TaskStore:
    """The tasks accepted over A2A, next to the event log that holds their runs. Use it in one thread."""

    def __init__(self, path: Path) -> None:
        """Open the event log at ``path`` and create the task table if needed."""

        self.events = SQLiteEventLog(path)
        self._connection = sqlite3.connect(path)
        self._connection.execute(TASKS_SQL)
        self._connection.commit()

    def __enter__(self) -> TaskStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        """Close both connections."""

        self._connection.close()
        self.events.close()

    def add(self, record: TaskRecord) -> None:
        """Store an accepted task."""

        self._connection.execute(
            "INSERT INTO a2a_tasks (task_id, context_id, message_id, accepted_at, pid, host) VALUES (?, ?, ?, ?, ?, ?)",
            (record.task_id, record.context_id, record.message_id, record.accepted_at, record.pid, record.host),
        )
        self._connection.commit()

    def get(self, task_id: str) -> TaskRecord | None:
        """Return the task, or ``None`` when no task has this id (also for a run that was not started over A2A)."""

        row = self._connection.execute(
            "SELECT task_id, context_id, message_id, accepted_at, pid, host FROM a2a_tasks WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        return None if row is None else TaskRecord(*row)

    def last_event(self, task_id: str) -> tuple[str, str] | None:
        """Return the type and state of the run's latest event."""

        row = self._connection.execute(
            "SELECT event_type, state FROM events WHERE run_id = ? ORDER BY seq DESC LIMIT 1", (task_id,)
        ).fetchone()
        return None if row is None else (str(row[0]), str(row[1]))

    def paused(self) -> list[str]:
        """Return the tasks whose run waits for a human's decision."""

        rows = self._connection.execute(
            "SELECT task_id FROM a2a_tasks WHERE (SELECT state FROM events WHERE run_id = task_id "
            "ORDER BY seq DESC LIMIT 1) = ?",
            (RunState.AWAITING_APPROVAL.value,),
        )
        return [str(row[0]) for row in rows.fetchall()]

    def held_elsewhere(self, record: TaskRecord, events: Sequence[EventRecord]) -> bool:
        """Return whether another live process works on the task (or accepted it and has not started it)."""

        lease = self.events.current_lease(record.task_id)
        if lease is None and not events:
            lease = RunLease(record.task_id, "", record.pid, record.host, record.accepted_at)
        if lease is None or (lease.pid == os.getpid() and lease.host == socket.gethostname()):
            # A lease of this process id without a job here was left behind by an earlier process with the same id.
            return False
        return lease.holder_alive()


class _Job:
    """One pass of a task on a worker: a new run (``goal``), or the continuation of a paused one (``None``)."""

    def __init__(self, task_id: str, goal: str | None) -> None:
        self.task_id = task_id
        self.goal = goal
        self.started = False
        self.cancel = threading.Event()
        self.done = threading.Event()


class TaskService:
    """Accepts, runs, reads, and cancels tasks. Safe to call from many threads."""

    def __init__(
        self,
        path: Path,
        settings: RunSettings,
        *,
        max_concurrent: int = 2,
        max_queued: int = 8,
        log: Callable[[str], None] = lambda line: None,
        cancel_wait: float = CANCEL_WAIT_SECONDS,
    ) -> None:
        """Start the workers.

        Args:
            path: Event log.
            settings: What every run uses.
            max_concurrent: Runs executed at the same time.
            max_queued: Accepted tasks that may wait for a worker; one more is refused with :class:`BusyError`.
            log: Receives one line per event for the operator, never message text.
            cancel_wait: Seconds ``cancel`` waits for a running task to stop.

        Raises:
            sqlite3.Error: If ``path`` is not a usable SQLite database.
            OSError: If its directory cannot be created.
        """

        self._path = path
        self._settings = settings
        self._capacity = max_concurrent + max_queued
        self._log = log
        self._cancel_wait = cancel_wait
        self._changed = threading.Condition(threading.Lock())
        self._jobs: dict[str, _Job] = {}
        self._queue: deque[_Job] = deque()
        self._closing = False
        self._stopped = threading.Event()
        with TaskStore(path) as store:
            self._paused = set(store.paused())
        threads = [threading.Thread(target=self._work, name=f"a2a-run-{n}", daemon=True) for n in range(max_concurrent)]
        threads.append(threading.Thread(target=self._watch_approvals, name="a2a-approvals", daemon=True))
        for thread in threads:
            thread.start()

    @property
    def max_chars(self) -> int:
        """Longest goal a run accepts."""

        return self._settings.policy.max_prompt_chars

    def send(self, params: protocol.SendParams) -> dict[str, Any]:
        """Start a task for a message, and wait until it ends or pauses unless the caller wants it back at once.

        Raises:
            A2AError: For a message to an existing task (this agent takes one message per task).
            BusyError: When no run slot or queue place is free.
        """

        if params.task_id is not None:
            self._refuse_follow_up(params.task_id, params.context_id)
        record = TaskRecord(
            task_id=str(uuid4()),
            context_id=params.context_id or str(uuid4()),
            message_id=params.message_id,
            accepted_at=datetime.now(timezone.utc).isoformat(),
            pid=os.getpid(),
            host=socket.gethostname(),
        )
        job = _Job(record.task_id, params.text)
        with self._changed:
            if self._closing:
                raise BusyError("the agent is shutting down")
            if len(self._jobs) >= self._capacity:
                raise BusyError("the agent is busy")
            self._jobs[job.task_id] = job
        try:
            with TaskStore(self._path) as store:
                store.add(record)
        except BaseException:
            self._finish(job)
            raise
        self._enqueue(job)
        if not params.return_immediately:
            job.done.wait()
        return self.get(record.task_id, params.history_length)

    def get(self, task_id: str, history_length: int | None = None) -> dict[str, Any]:
        """Return the task as the event log has it now.

        Raises:
            A2AError: ``TaskNotFoundError`` for an id that was not accepted over A2A.
        """

        with self._changed:
            job = self._jobs.get(task_id)
            live = job is not None
        with TaskStore(self._path) as store:
            record = store.get(task_id)
            if record is None:
                raise protocol.task_not_found()
            events = store.events.list_events(task_id)
            live = live or store.held_elsewhere(record, events)
        return task_view(record, events, live=live, history_length=history_length)

    def cancel(self, task_id: str) -> dict[str, Any]:
        """Cancel a queued, running, or paused task and return it.

        A running task stops at its next step (or between two providers of a fallback chain): a model call in flight
        is not aborted. When that takes too long the task is returned as still working; it stops on its own later.

        Raises:
            A2AError: ``TaskNotFoundError``, or ``TaskNotCancelableError`` for a task that has ended or that another
                process continues.
        """

        # Read again after each miss: the task can pause, end, or be picked up between two looks.
        for _ in range(3):
            state = self.get(task_id)["status"]["state"]
            if state in protocol.TERMINAL_STATES:
                raise protocol.task_not_cancelable("it has already ended")
            job, inline = self._claim_for_cancel(task_id, paused=state == protocol.AUTH_REQUIRED)
            if job is None:
                continue
            if inline:
                self._execute(job)
            job.done.wait(self._cancel_wait)
            task = self.get(task_id)
            state = task["status"]["state"]
            if state in protocol.TERMINAL_STATES - {protocol.CANCELED}:
                raise protocol.task_not_cancelable("it ended before it could be canceled")
            if state != protocol.AUTH_REQUIRED:
                return task
        raise protocol.task_not_cancelable("another process works on it, or this server cannot continue its run")

    def close(self, timeout: float) -> int:
        """Cancel every queued and running task, and wait for them to stop.

        Args:
            timeout: Seconds to wait.

        Returns:
            Tasks that did not stop in time. Their runs have no recorded end, so they read as failed afterwards.
        """

        deadline = time.monotonic() + timeout
        with self._changed:
            self._closing = True
            for job in self._jobs.values():
                job.cancel.set()
            self._changed.notify_all()
            while self._jobs and (remaining := deadline - time.monotonic()) > 0:
                self._changed.wait(remaining)
            left = list(self._jobs.values())
        self._stopped.set()
        for job in left:
            job.done.set()
        return len(left)

    def _refuse_follow_up(self, task_id: str, context_id: str | None) -> None:
        task = self.get(task_id)
        if context_id is not None and context_id != task["contextId"]:
            raise protocol.invalid_params("message.contextId", "does not match the task")
        raise protocol.unsupported_operation(
            "a task takes one message; send a new message without taskId to start another task"
        )

    def _claim_for_cancel(self, task_id: str, *, paused: bool) -> tuple[_Job | None, bool]:
        """Ask the task's job to stop. The second value says whether the calling thread must execute the job."""

        with self._changed:
            job = self._jobs.get(task_id)
            if job is None:
                if not paused:
                    return None, False
                job = _Job(task_id, None)
                self._jobs[task_id] = job
                self._paused.discard(task_id)
                inline = True
            else:
                # A queued task is not left waiting for a worker: its run is recorded and canceled right here.
                inline = job in self._queue
                if inline:
                    self._queue.remove(job)
            job.started = job.started or inline
            job.cancel.set()
            return job, inline

    def _enqueue(self, job: _Job) -> None:
        with self._changed:
            if self._closing:
                job.cancel.set()
            self._queue.append(job)
            self._changed.notify_all()

    def _finish(self, job: _Job, *, paused: bool = False) -> None:
        with self._changed:
            self._jobs.pop(job.task_id, None)
            if paused:
                self._paused.add(job.task_id)
            self._changed.notify_all()
        job.done.set()

    def _work(self) -> None:
        while True:
            with self._changed:
                while not self._queue:
                    if self._closing and all(job.started for job in self._jobs.values()):
                        return
                    self._changed.wait()
                job = self._queue.popleft()
                job.started = True
            self._execute(job)

    def _execute(self, job: _Job) -> None:
        """Run or continue the task's run in this thread. Never raises: the event log holds the outcome."""

        paused = False
        try:
            with TaskStore(self._path) as store:
                runner = self._settings.runner(store.events, job.cancel)
                result = runner.resume(job.task_id) if job.goal is None else runner.run(job.goal, run_id=job.task_id)
                if result.state is RunState.AWAITING_APPROVAL and job.cancel.is_set():
                    result = runner.resume(job.task_id)
                paused = result.state is RunState.AWAITING_APPROVAL
            self._log(f"task {job.task_id} {result.state.value} (steps: {result.steps})")
        except RunBusyError:
            # Someone looks at the run from the command line right now; the approval watcher tries again.
            paused = job.goal is None
        except (ResumeError, ApprovalError) as error:
            self._log(f"task {job.task_id} was not continued: {error}")
        except Exception as error:
            # The message may repeat what the caller or a provider sent, so only the type is logged.
            self._log(f"task {job.task_id} stopped by {type(error).__name__}")
        finally:
            self._finish(job, paused=paused)

    def _watch_approvals(self) -> None:
        """Continue paused tasks once a human decided (``approve`` or ``reject`` in another terminal)."""

        while not self._stopped.wait(APPROVAL_POLL_SECONDS):
            with self._changed:
                waiting = list(self._paused)
            if not waiting:
                continue
            with contextlib.suppress(sqlite3.Error), TaskStore(self._path) as store:
                for task_id in waiting:
                    self._continue_if_decided(task_id, store.last_event(task_id))

    def _continue_if_decided(self, task_id: str, last: tuple[str, str] | None) -> None:
        if last is not None and last[1] == RunState.AWAITING_APPROVAL.value:
            if last[0] != EventType.APPROVAL_DECISION.value:
                return
            job = _Job(task_id, None)
            with self._changed:
                if self._closing or task_id in self._jobs or task_id not in self._paused:
                    return
                self._jobs[task_id] = job
                self._paused.discard(task_id)
            self._enqueue(job)
            return
        # The operator continued or canceled the run from the command line.
        with self._changed:
            self._paused.discard(task_id)


def task_view(
    record: TaskRecord, events: Sequence[EventRecord], *, live: bool, history_length: int | None = None
) -> dict[str, Any]:
    """Return the A2A ``Task`` object for a run.

    Args:
        record: The accepted task.
        events: Every event of its run, in order; empty when the run has not started.
        live: Whether a worker of this server, or another live process, has the task.
        history_length: Most messages to return; ``0`` leaves the history out, ``None`` returns all.
    """

    state, note = _task_state(events, live)
    status: dict[str, Any] = {
        "state": state,
        "timestamp": _timestamp(events[-1].timestamp if events else record.accepted_at),
    }
    ids = {"contextId": record.context_id, "taskId": record.task_id}
    if note:
        parts = [{"text": note, "mediaType": protocol.TEXT_PLAIN}]
        message_id = f"{record.task_id}-status-{len(events)}"
        status["message"] = {"messageId": message_id, **ids, "role": "ROLE_AGENT", "parts": parts}
    task: dict[str, Any] = {"id": record.task_id, "contextId": record.context_id, "status": status}
    if state == protocol.COMPLETED:
        answer = {"text": str(events[-1].payload.get("answer", "")), "mediaType": protocol.TEXT_PLAIN}
        task["artifacts"] = [{"artifactId": "answer", "name": "answer", "parts": [answer]}]
    if events and history_length != 0:
        goal = [{"text": str(events[0].payload.get("goal", "")), "mediaType": protocol.TEXT_PLAIN}]
        task["history"] = [{"messageId": record.message_id, **ids, "role": "ROLE_USER", "parts": goal}]
    return task


def _task_state(events: Sequence[EventRecord], live: bool) -> tuple[str, str]:
    """Return the task state and the text for the caller (empty when the state says it all)."""

    if not events:
        return (protocol.SUBMITTED, "") if live else (protocol.FAILED, _INTERRUPTED_NOTE)
    last = events[-1]
    if last.event_type in _TERMINAL_EVENTS:
        return _ENDED[terminal_state(last)]
    if live:
        return protocol.WORKING, ""
    pending = paused_interrupt(events)
    if pending is not None:
        # The specification names human approval of an action as a case for auth-required (section 7.6), and asks for
        # a message that says what must be authorized. The arguments of the call stay with the operator.
        return protocol.AUTH_REQUIRED, (
            f"A person who operates this agent must approve its call to the tool {pending.tool}. The approval is "
            "given on the agent's side; read the task again later."
        )
    if last.state == RunState.USAGE_LIMIT_EXCEEDED.value:
        return protocol.FAILED, _USAGE_LIMIT_NOTE
    return protocol.FAILED, _INTERRUPTED_NOTE


def _timestamp(value: str) -> str:
    """Return an event timestamp in the form the specification asks for: UTC, milliseconds, ``Z``."""

    moment = datetime.fromisoformat(value).astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"
