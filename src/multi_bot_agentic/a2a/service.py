"""Run A2A tasks as durable runs: one task is one run in the event log, with the same id.

:class:`TaskStore` remembers which runs were started through A2A (table ``a2a_tasks`` in the event-log database).
:class:`TaskService` executes them on a bounded pool of worker threads, reads their state back from the event log, and
cancels them. Three rules keep what callers read true:

- A task is recorded as a run before it is acknowledged, so a crash never loses accepted work.
- One service owns an event log at a time (:class:`LogLock`), so it knows which tasks nobody works on.
- A task is reported as ended only when its run has recorded an end, and the first recorded end stays its state. A run
  that lost its process gets a recorded end (``run_failed``) before anyone reads it as failed.
"""

from __future__ import annotations

import json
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
from multi_bot_agentic.event_log import EventRecord, SQLiteEventLog
from multi_bot_agentic.llm.base import LLMAdapter
from multi_bot_agentic.models import EventType, RunState
from multi_bot_agentic.pricing import PriceTable
from multi_bot_agentic.runner import AgentRunner, ResumeError, RunBusyError, terminal_state
from multi_bot_agentic.safety import SafetyPolicy
from multi_bot_agentic.tools.base import ToolAdapter

# The bot every served run is scoped to. Checkpoints record it, so a later ``resume`` or ``fork`` of the run cannot
# silently continue with the wider tool allowlist of the command line.
SERVED_BOT_ID = "a2a"
# How often tasks without a worker are looked at: paused ones for a human's decision, others for room or their end.
POLL_SECONDS = 0.5
# Start of the token of every run lease a server takes.
LEASE_PREFIX = "a2a-"
# How long CancelTask waits for a running task to reach its next cancellation check.
CANCEL_WAIT_SECONDS = 10.0

TASKS_SQL = """
CREATE TABLE IF NOT EXISTS a2a_tasks (
  task_id TEXT PRIMARY KEY,
  context_id TEXT NOT NULL,
  message_id TEXT NOT NULL,
  accepted_at TEXT NOT NULL
)
"""

# Events that end a task. A usage limit ends it although the run could be resumed: a failed task never starts again.
_END_EVENTS = (
    EventType.RUN_COMPLETED.value,
    EventType.RUN_FAILED.value,
    EventType.RUN_CANCELLED.value,
    EventType.USAGE_LIMIT_EXCEEDED.value,
)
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
_ABANDONED_REASON = "the server stopped before the run finished"


class BusyError(protocol.A2AError):
    """Every run slot and queue place is taken, or the server is shutting down: the caller can try again."""

    def __init__(self, detail: str) -> None:
        super().__init__(-32603, f"{detail}; try again later")


class LogInUseError(ValueError):
    """Another server already serves this event log."""


class LogLock:
    """Exclusive use of an event log by one server, given up by the operating system when the process ends.

    The lock is an open exclusive transaction on an empty SQLite file next to the log (``<log>.a2a-lock``), which works
    on every platform. Other commands do not take it: they read the log, decide approvals, and hold run leases as usual.
    """

    def __init__(self, event_log: Path) -> None:
        """Take the lock.

        Raises:
            LogInUseError: If another server holds it.
            sqlite3.Error: If the lock file cannot be used.
        """

        path = f"{event_log.resolve()}.a2a-lock"
        self._connection = sqlite3.connect(path, timeout=0, isolation_level=None, check_same_thread=False)
        try:
            self._connection.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as error:
            self._connection.close()
            if "locked" not in str(error):
                raise
            raise LogInUseError(
                f"another a2a server uses the event log {event_log}; stop it, or give this one its own --event-log"
            ) from None

    def release(self) -> None:
        """Give the lock up."""

        self._connection.close()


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
    """One accepted task. ``task_id`` is also the run id."""

    task_id: str
    context_id: str
    message_id: str
    accepted_at: str


class TaskStore:
    """The tasks accepted over A2A, next to the event log that holds their runs. Use it in one thread."""

    def __init__(self, path: Path, *, lease_prefix: str = "") -> None:
        """Open the event log at ``path`` and create the task table if needed."""

        self.events = SQLiteEventLog(path, lease_prefix=lease_prefix)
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
        """Mark a run as an A2A task. It becomes readable once its run is recorded."""

        self._connection.execute(
            "INSERT INTO a2a_tasks (task_id, context_id, message_id, accepted_at) VALUES (?, ?, ?, ?)",
            (record.task_id, record.context_id, record.message_id, record.accepted_at),
        )
        self._connection.commit()

    def get(self, task_id: str) -> TaskRecord | None:
        """Return the task, or ``None`` when no task has this id (also for a run that was not started over A2A)."""

        row = self._connection.execute(
            "SELECT task_id, context_id, message_id, accepted_at FROM a2a_tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
        return None if row is None else TaskRecord(*row)

    def unfinished(self) -> list[str]:
        """Return the tasks whose run is recorded and has not ended, oldest first."""

        marks = ", ".join("?" for _ in _END_EVENTS)
        rows = self._connection.execute(
            "SELECT task_id FROM a2a_tasks WHERE EXISTS (SELECT 1 FROM events WHERE run_id = task_id) AND NOT EXISTS "
            f"(SELECT 1 FROM events WHERE run_id = task_id AND event_type IN ({marks})) "  # nosec B608 - only marks
            "ORDER BY accepted_at",
            _END_EVENTS,
        )
        return [str(row[0]) for row in rows.fetchall()]

    def waits_for_human(self, task_id: str) -> bool:
        """Return whether the run is paused and nobody decided yet (without reading all of its events)."""

        row = self._connection.execute(
            "SELECT event_type, payload_json FROM events WHERE run_id = ? ORDER BY seq DESC LIMIT 1", (task_id,)
        ).fetchone()
        # A pause ends with the checkpoint that names its interrupt; a decision is a later event.
        return row is not None and row[0] == EventType.CHECKPOINT.value and "interrupt_id" in json.loads(row[1])

    def clear_server_lease(self, task_id: str) -> None:
        """Remove the run lease a dead server left behind. Call it only for the task of a job of this service.

        Servers mark their leases, and :class:`LogLock` proves that every earlier server is gone, so this also holds
        where a process id says nothing: after a restart in a container, or on Windows. A lease of anyone else, also
        of a ``resume`` in this process, is never touched; the event log takes it over once its process is dead.
        """

        lease = self.events.current_lease(task_id)
        if lease is not None and lease.token.startswith(LEASE_PREFIX):
            self.events.release_lease(lease)

    def end_abandoned(self, task_id: str) -> bool:
        """Record the end of a started run that nobody works on, so it reads as failed from now on.

        The run's lease is held meanwhile and its events are read again under it, so a run that another process
        continues, or has just finished, is left alone.

        Returns:
            Whether the run has an end now.
        """

        lease, acquired = self.events.acquire_lease(task_id)
        if not acquired:
            return False
        try:
            events = self.events.list_events(task_id)
            if _end_of(events) is not None:
                return True
            if paused_interrupt(events) is not None:
                return False
            steps = sum(1 for event in events if event.event_type == EventType.DECISION.value)
            failed = RunState.FAILED
            self.events.append_guarded(
                task_id,
                [
                    (failed, EventType.STATE_TRANSITION, {"from": events[-1].state, "to": failed.value}),
                    (failed, EventType.RUN_FAILED, {"reason": _ABANDONED_REASON, "steps": steps}),
                ],
            )
            return True
        finally:
            self.events.release_lease(lease)


class _Job:
    """The work this service does on one task right now. At most one job exists per task."""

    def __init__(self, task_id: str) -> None:
        self.task_id = task_id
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
        """Take the event log. Nothing runs before :meth:`start`, so a caller can first see whether it can serve.

        Args:
            path: Event log.
            settings: What every run uses.
            max_concurrent: Runs executed at the same time.
            max_queued: Tasks that may wait for a worker; one more is refused with :class:`BusyError`.
            log: Receives one line per event for the operator, never message text.
            cancel_wait: Seconds ``cancel`` waits for a running task to stop.

        Raises:
            LogInUseError: If another server uses the event log.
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
        # Tasks that are ready to run but found no room. New messages wait behind them.
        self._backlog = 0
        self._closing = False
        self._stopped = threading.Event()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = LogLock(path)
        try:
            with self._store() as store:
                # Unfinished tasks without a job, oldest first (a dict keeps the order).
                self._unattended = dict.fromkeys(store.unfinished())
        except BaseException:
            self._lock.release()
            raise
        self._threads = [
            threading.Thread(target=self._work, name=f"a2a-run-{n}", daemon=True) for n in range(max_concurrent)
        ]
        self._threads.append(threading.Thread(target=self._tend, name="a2a-tend", daemon=True))
        self._started = False

    def start(self) -> None:
        """Start the workers, once; tasks an earlier server left unfinished are picked up."""

        self._started = True
        for thread in self._threads:
            thread.start()

    @property
    def max_chars(self) -> int:
        """Longest goal a run accepts."""

        return self._settings.policy.max_prompt_chars

    def send(self, params: protocol.SendParams) -> dict[str, Any]:
        """Start a task for a message, and wait until it ends or pauses unless the caller wants it back at once.

        Raises:
            A2AError: For a message to an existing task (this agent takes one message per task), or when the server
                stops while the caller waits.
            BusyError: When no run slot or queue place is free.
        """

        if params.task_id is not None:
            self._refuse_follow_up(params.task_id, params.context_id)
        record = TaskRecord(
            task_id=str(uuid4()),
            context_id=params.context_id or str(uuid4()),
            message_id=params.message_id,
            accepted_at=datetime.now(timezone.utc).isoformat(),
        )
        job = _Job(record.task_id)
        with self._changed:
            if self._closing:
                raise BusyError("the agent is shutting down")
            if len(self._jobs) + self._backlog >= self._capacity:
                raise BusyError("the agent is busy")
            self._jobs[job.task_id] = job
        try:
            with self._store() as store:
                store.add(record)
                self._settings.runner(store.events, job.cancel).accept(params.text, record.task_id)
        except BaseException:
            self._finish(job)
            raise
        self._enqueue(job)
        if params.return_immediately:
            return self.get(record.task_id, params.history_length)
        job.done.wait()
        task = self.get(record.task_id, params.history_length)
        while task["status"]["state"] in protocol.ACTIVE_STATES:
            # The server stops, or a command line works on the run right now.
            if self._stopped.wait(POLL_SECONDS):
                raise protocol.task_interrupted(record.task_id)
            task = self.get(record.task_id, params.history_length)
        return task

    def get(self, task_id: str, history_length: int | None = None) -> dict[str, Any]:
        """Return the task as the event log has it now.

        Raises:
            A2AError: ``TaskNotFoundError`` for an id that was not accepted over A2A.
        """

        with self._changed:
            live = task_id in self._jobs
        with self._store() as store:
            record = store.get(task_id)
            events = store.events.list_events(task_id) if record is not None else []
        if record is None or not events:
            raise protocol.task_not_found()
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
            idle = state in (protocol.AUTH_REQUIRED, protocol.SUBMITTED)
            job, inline = self._claim_for_cancel(task_id, idle=idle)
            if job is None:
                continue
            if inline:
                self._execute(job)
            job.done.wait(self._cancel_wait)
            task = self.get(task_id)
            state = task["status"]["state"]
            if state in protocol.TERMINAL_STATES - {protocol.CANCELED}:
                raise protocol.task_not_cancelable("it ended before it could be canceled")
            if state == protocol.CANCELED or not job.done.is_set():
                return task
        raise protocol.task_not_cancelable("another process works on it, or this server cannot continue its run")

    def close(self, timeout: float) -> int:
        """Cancel every task except those that wait for a human's decision; without :meth:`start`, change none.

        Tasks that have not started are recorded as canceled before this returns, so no later server runs them. A
        running task stops at its next cancellation check.

        Args:
            timeout: Seconds to wait for running tasks.

        Returns:
            Tasks that did not stop in time. The next server on this event log records them as failed.
        """

        deadline = time.monotonic() + timeout
        if not self._started:
            self._lock.release()
            return 0
        with self._changed:
            self._closing = True
            for job in self._jobs.values():
                job.cancel.set()
            queued = list(self._queue)
            self._queue.clear()
            for job in queued:
                job.started = True
            self._changed.notify_all()
        # The workers may all be busy, so this thread cancels what waits. It makes no model call.
        for job in queued:
            self._execute(job)
        self._cancel_waiting()
        with self._changed:
            while self._jobs and (remaining := deadline - time.monotonic()) > 0:
                self._changed.wait(remaining)
            left = list(self._jobs.values())
            self._stopped.set()
            if not left:
                self._lock.release()
        for job in left:
            job.done.set()
        return len(left)

    def _cancel_waiting(self) -> None:
        """Cancel the tasks that wait for room: accepted ones, and paused ones a human has decided."""

        with self._changed:
            waiting = list(self._unattended)
        try:
            with self._store() as store:
                for task_id in waiting:
                    if store.waits_for_human(task_id) or not _runnable(store.events.list_events(task_id)):
                        continue
                    job = _Job(task_id)
                    job.started = True
                    job.cancel.set()
                    with self._changed:
                        if self._jobs.setdefault(task_id, job) is not job:
                            continue
                        self._unattended.pop(task_id, None)
                    self._execute(job)
        except (sqlite3.Error, OSError) as error:
            self._log(f"waiting tasks could not be canceled: {type(error).__name__}")

    def _store(self) -> TaskStore:
        return TaskStore(self._path, lease_prefix=LEASE_PREFIX)

    def _refuse_follow_up(self, task_id: str, context_id: str | None) -> None:
        task = self.get(task_id)
        if context_id is not None and context_id != task["contextId"]:
            raise protocol.invalid_params("message.contextId", "does not match the task")
        raise protocol.unsupported_operation(
            "a task takes one message; send a new message without taskId to start another task"
        )

    def _claim_for_cancel(self, task_id: str, *, idle: bool) -> tuple[_Job | None, bool]:
        """Ask the task's job to stop. The second value says whether the calling thread must execute the job."""

        with self._changed:
            job = self._jobs.get(task_id)
            if job is None:
                if not idle or self._closing:
                    return None, False
                job = _Job(task_id)
                self._jobs[task_id] = job
                self._unattended.pop(task_id, None)
                inline = True
            else:
                # A queued task is not left waiting for a worker: its run is canceled right here.
                inline = job in self._queue
                if inline:
                    self._queue.remove(job)
            job.started = job.started or inline
            job.cancel.set()
            return job, inline

    def _enqueue(self, job: _Job) -> None:
        with self._changed:
            closing = self._closing
            if closing:
                job.started = True
                job.cancel.set()
            else:
                self._queue.append(job)
                self._changed.notify_all()
        if closing:
            self._execute(job)

    def _finish(self, job: _Job, *, unattended: bool = False) -> None:
        with self._changed:
            self._jobs.pop(job.task_id, None)
            if unattended:
                self._unattended[job.task_id] = None
            if self._stopped.is_set() and not self._jobs:
                # The last run that outlived the shutdown has ended.
                self._lock.release()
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
        """Execute the task's recorded run in this thread. Never raises: the event log holds the outcome."""

        unattended = False
        try:
            with self._store() as store:
                store.clear_server_lease(job.task_id)
                runner = self._settings.runner(store.events, job.cancel)
                result = runner.resume(job.task_id)
                if result.state is RunState.AWAITING_APPROVAL and job.cancel.is_set():
                    result = runner.resume(job.task_id)
                unattended = result.state is RunState.AWAITING_APPROVAL
            self._log(f"task {job.task_id} {result.state.value} (steps: {result.steps})")
        except RunBusyError:
            # A command line works on the run right now; look again later.
            unattended = True
        except Exception as error:
            # Only these two explain a wrong setting; other messages may repeat what the caller or a provider sent.
            detail = f": {error}" if isinstance(error, (ResumeError, ApprovalError)) else ""
            self._log(f"task {job.task_id} stopped by {type(error).__name__}{detail}")
            unattended = not self._settle(job.task_id)
        finally:
            self._finish(job, unattended=unattended)

    def _settle(self, task_id: str) -> bool:
        """After an error, record the end of the task's run. Returns whether nothing is left to do for it.

        A paused task that could not be continued keeps its approval: a server with the right settings can continue it.
        """

        try:
            with self._store() as store:
                return paused_interrupt(store.events.list_events(task_id)) is not None or store.end_abandoned(task_id)
        except (sqlite3.Error, OSError) as error:
            self._log(f"task {task_id} could not be recorded as failed yet: {type(error).__name__}")
            return False

    def _tend(self) -> None:
        """Look after unfinished tasks that have no job, until the service stops."""

        while True:
            try:
                self._tend_once()
            except Exception as error:
                self._log(f"unfinished tasks could not be checked: {type(error).__name__}")
            if self._stopped.wait(POLL_SECONDS):
                return

    def _tend_once(self) -> None:
        with self._changed:
            waiting = list(self._unattended)
        backlog = 0
        if waiting:
            with self._store() as store:
                for task_id in waiting:
                    if not store.waits_for_human(task_id):
                        backlog += self._attend(store, task_id)
        with self._changed:
            self._backlog = backlog

    def _attend(self, store: TaskStore, task_id: str) -> int:
        """Queue a task that can run, or record the end of one that lost its process.

        Returns:
            ``1`` when the task could run and there is no room for it, else ``0``.
        """

        events = store.events.list_events(task_id)
        if _end_of(events) is not None:
            with self._changed:
                self._unattended.pop(task_id, None)
            return 0
        runnable = _runnable(events)
        if not runnable and paused_interrupt(events) is not None:
            return 0
        job = _Job(task_id)
        with self._changed:
            if self._closing or task_id in self._jobs or task_id not in self._unattended:
                return 0
            if runnable and len(self._jobs) >= self._capacity:
                return 1
            self._unattended.pop(task_id)
            self._jobs[task_id] = job
            job.started = not runnable
        if runnable:
            self._enqueue(job)
            return 0
        ended = False
        try:
            store.clear_server_lease(task_id)
            ended = store.end_abandoned(task_id)
        finally:
            self._finish(job, unattended=not ended)
        if ended:
            self._log(f"task {task_id} had no process and is recorded as failed")
        return 0


def _end_of(events: Sequence[EventRecord]) -> int | None:
    """Return the index of the first event that ended the task, if any."""

    return next((index for index, event in enumerate(events) if event.event_type in _END_EVENTS), None)


def _started(events: Sequence[EventRecord]) -> bool:
    """Return whether a worker took a step of the run; a recorded run without one only waits."""

    return any(event.event_type == EventType.STATE_TRANSITION.value for event in events)


def _runnable(events: Sequence[EventRecord]) -> bool:
    """Return whether the run only waits for a worker: it has not started, or a human decided its pause."""

    if _end_of(events) is not None:
        return False
    pending = paused_interrupt(events)
    return not _started(events) if pending is None else pending.decision is not None


def task_view(
    record: TaskRecord, events: Sequence[EventRecord], *, live: bool, history_length: int | None = None
) -> dict[str, Any]:
    """Return the A2A ``Task`` object for a run.

    Args:
        record: The accepted task.
        events: Every event of its run, in order; at least one. Those after the event that ended the task are ignored.
        live: Whether this server works on the task.
        history_length: Most messages to return; ``0`` leaves the history out, ``None`` returns all.
    """

    end = _end_of(events)
    seen = events if end is None else events[: end + 1]
    last = seen[-1]
    state, note = _open_state(seen, live) if end is None else _end_state(last)
    status: dict[str, Any] = {"state": state, "timestamp": _timestamp(last.timestamp)}
    ids = {"contextId": record.context_id, "taskId": record.task_id}
    if note:
        parts = [{"text": note, "mediaType": protocol.TEXT_PLAIN}]
        message_id = f"{record.task_id}-status-{len(seen)}"
        status["message"] = {"messageId": message_id, **ids, "role": "ROLE_AGENT", "parts": parts}
    task: dict[str, Any] = {"id": record.task_id, "contextId": record.context_id, "status": status}
    if state == protocol.COMPLETED:
        answer = {"text": str(last.payload.get("answer", "")), "mediaType": protocol.TEXT_PLAIN}
        task["artifacts"] = [{"artifactId": "answer", "name": "answer", "parts": [answer]}]
    if history_length != 0:
        goal = [{"text": str(events[0].payload.get("goal", "")), "mediaType": protocol.TEXT_PLAIN}]
        task["history"] = [{"messageId": record.message_id, **ids, "role": "ROLE_USER", "parts": goal}]
    return task


def _end_state(event: EventRecord) -> tuple[str, str]:
    """Return the task state and the text for the caller of a task that ended with ``event``."""

    if event.event_type == EventType.USAGE_LIMIT_EXCEEDED.value:
        return protocol.FAILED, _USAGE_LIMIT_NOTE
    return _ENDED[terminal_state(event)]


def _open_state(events: Sequence[EventRecord], live: bool) -> tuple[str, str]:
    """Return the task state and the text for the caller of a task that has not ended."""

    if _runnable(events):
        return protocol.SUBMITTED, ""
    pending = paused_interrupt(events)
    if pending is not None and not live:
        # The specification names human approval of an action as a case for auth-required (section 7.6), and asks for
        # a message that says what must be authorized. The arguments of the call stay with the operator.
        return protocol.AUTH_REQUIRED, (
            f"A person who operates this agent must approve its call to the tool {pending.tool}. The approval is "
            "given on the agent's side; read the task again later."
        )
    return protocol.WORKING, ""


def _timestamp(value: str) -> str:
    """Return an event timestamp in the form the specification asks for: UTC, milliseconds, ``Z``."""

    moment = datetime.fromisoformat(value).astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"
