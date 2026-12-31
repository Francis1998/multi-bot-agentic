"""Observe -> Decide -> Act runner."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any
from uuid import uuid4

from multi_bot_agentic.approval import (
    ApprovalDecision,
    ApprovalError,
    AwaitingApprovalError,
    InterruptRecord,
    collect_interrupts,
    find_interrupt,
    interrupt_payload,
    new_interrupt_id,
    rejection_observation,
)
from multi_bot_agentic.bots import BotSpec
from multi_bot_agentic.checkpoint import CheckpointSnapshot, load_latest_checkpoint, save_checkpoint
from multi_bot_agentic.decision import DeterministicDecisionEngine
from multi_bot_agentic.event_log import EventRecord, RunLease, SQLiteEventLog
from multi_bot_agentic.fork import ForkError, ForkPlan, parse_lineage, plan_fork
from multi_bot_agentic.guardrails import (
    GUARDRAILS_KEY,
    INPUT,
    OUTPUT,
    REJECTED,
    TOOL_CALL,
    TOOL_RESULT,
    TRIPPED,
    GuardrailConfigError,
    GuardrailContext,
    GuardrailEvaluation,
    GuardrailTrip,
    argument_text,
    content_digest,
    continued_guardrails,
    recorded_trip,
    withheld_content,
)
from multi_bot_agentic.guardrails import rejection_observation as guardrail_refusal
from multi_bot_agentic.lifecycle import InvalidTransitionError, RunStateMachine
from multi_bot_agentic.llm.base import BilledCallError, LLMAdapter
from multi_bot_agentic.llm.fallback import (
    CALL_ERRORS,
    FALLBACK_KEY,
    PROVIDER_ERROR_KEY,
    CallFailure,
    FailedAttempt,
    classify_error,
    failure_reason,
    without_provider_text,
)
from multi_bot_agentic.memory.tools import MemoryCallContext, MemoryTool, MemoryToolkit, RecordedReads, guarded_text
from multi_bot_agentic.models import (
    Decision,
    EventType,
    ModelOutput,
    ModelRequest,
    Observation,
    RationaleTrace,
    RunState,
    ToolInvocation,
    ToolResult,
    ToolSpec,
)
from multi_bot_agentic.pricing import PriceTable, price_call
from multi_bot_agentic.safety import SafetyError, SafetyPolicy
from multi_bot_agentic.skills.library import SkillError
from multi_bot_agentic.skills.tools import (
    SKILL_TOOL_NAMES,
    SKILLS_KEY,
    SkillContinuationError,
    SkillSession,
    SkillTool,
    SkillToolkit,
    check_catalog,
    recorded_skills,
    withheld_event,
)
from multi_bot_agentic.structured_output import (
    CONTRACT_KEY,
    CORRECTION_SOURCE,
    MAX_ANSWER_CHARS,
    FinalOutput,
    OutputContract,
    OutputSchema,
    SchemaError,
    check_output,
    correction_text,
    failed_attempts,
    recorded_contract,
    recorded_output,
    sha256_of,
    verified_output,
)
from multi_bot_agentic.tools.base import ToolAdapter
from multi_bot_agentic.usage import AFTER_CALL, BEFORE_CALL, LimitBreach, UsageLimits, UsageTotals


@dataclass(frozen=True)
class RunResult:
    """Final run result.

    Attributes:
        run_id: Run identifier.
        state: Terminal lifecycle state.
        answer: Final answer, or the failure/cancellation reason.
        steps: Number of loop steps the run took.
        already_finished: True when ``resume`` found the run already finished and returned
            its recorded outcome without executing anything.
        interrupt: The interrupt the run paused at when ``state`` is ``awaiting_approval``.
        output: The validated final output of a succeeded run with an output schema.
        output_errors: Validation errors of the last answer when ``state`` is ``output_invalid``.
        usage: Running usage totals the run's limits count (a fork's include its inherited calls).
        usage_limit: The limit that stopped the run when ``state`` is ``usage_limit_exceeded``.
        still_stopped: True when ``resume`` found the run still over that limit and wrote nothing.
        guardrail: The tripwire that stopped the run when ``state`` is ``guardrail_tripped``.
    """

    run_id: str
    state: RunState
    answer: str
    steps: int
    already_finished: bool = False
    interrupt: InterruptRecord | None = None
    output: FinalOutput | None = None
    output_errors: tuple[str, ...] = ()
    usage: UsageTotals | None = None
    usage_limit: LimitBreach | None = None
    still_stopped: bool = False
    guardrail: GuardrailTrip | None = None


class ResumeError(ValueError):
    """Raised when ``AgentRunner.resume`` cannot continue a run; nothing is executed or appended.

    It subclasses ``ValueError``, which ``resume`` raised before, so existing handlers keep working.
    """


class RunNotFoundError(ResumeError):
    """Raised when the event log holds no events for the run id to resume."""


class RunBusyError(ResumeError):
    """Raised when another live process is continuing the run; nothing is written.

    ``run``, ``resume`` and ``fork`` hold the run's lease in the event log while they continue it, so
    two processes never both append a run's next steps (duplicating provider calls or tool side effects).

    Attributes:
        holder: Lease of the process that is continuing the run.
    """

    def __init__(self, run_id: str, holder: RunLease) -> None:
        super().__init__(
            f"run {run_id} is being continued by process {holder.pid} on {holder.host} "
            f"(since {holder.acquired_at}); nothing was written. Resume again after it finishes; if that "
            "process is gone but still holds the run (for example it ran on another host), fork the run "
            "to continue it under a new id"
        )
        self.holder = holder


class RunExistsError(ValueError):
    """Raised when ``AgentRunner.run`` gets a run id the event log already holds; nothing is appended."""


class _TripwireError(Exception):
    """A tool-result guardrail blocked: the run loop stops the run with ``entries`` written first.

    Deliberately not a ``RuntimeError``/``ValueError``, so it never ends up as an ordinary failure.
    """

    def __init__(self, evaluation: GuardrailEvaluation, entries: list[tuple[RunState, EventType, dict[str, Any]]]):
        super().__init__(f"guardrail tripwire at the {evaluation.stage} stage")
        self.evaluation = evaluation
        self.entries = entries


class _ModelCallHaltedError(Exception):
    """A model call stopped between two providers: at a usage limit, or cancelled (``breach`` is ``None``).

    Deliberately not a ``RuntimeError``/``ValueError``, so it never ends up as an ordinary failure.
    """

    def __init__(self, breach: LimitBreach | None) -> None:
        super().__init__("model call halted before the next provider")
        self.breach = breach


class _ModelCallFailedError(Exception):
    """No provider answered a model call: the run loop fails the run with ``entries`` written first.

    ``reason`` names providers, error classes, statuses, and exception classes only. The provider's own message is
    not recorded: it can repeat the prompt, and a run's failure reason is part of its default trace export.
    """

    def __init__(
        self, reason: str, entries: list[tuple[RunState, EventType, dict[str, Any]]], attempt: FailedAttempt
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.entries = entries
        self.attempt = attempt


# Event types that end a run, mapped to the terminal state they record.
_TERMINAL_EVENT_STATES: dict[str, RunState] = {
    EventType.RUN_COMPLETED.value: RunState.SUCCEEDED,
    EventType.RUN_FAILED.value: RunState.FAILED,
    EventType.RUN_CANCELLED.value: RunState.CANCELLED,
}


def skill_history(event_log: SQLiteEventLog, run_id: str) -> list[EventRecord]:
    """Return the ``skill_load`` events of a run, then those of the runs it was forked from (nearest first).

    A fork can reuse a text its source loaded after the fork point, and so can a later resume of that fork.
    """

    history: list[EventRecord] = []
    seen: set[str] = set()
    current: str | None = run_id
    while current is not None and current not in seen:
        seen.add(current)
        events = event_log.list_events(current)
        history += (event for event in events if event.event_type == EventType.SKILL_LOAD.value)
        lineage = parse_lineage(events[0]) if events else None
        current = lineage.parent_run_id if lineage is not None else None
    return history


def recorded_outcome(event_log: SQLiteEventLog, run_id: str) -> RunResult | None:
    """Return the recorded outcome of a run that already reached a terminal state.

    Terminal lifecycle states have no outgoing transitions; reading them from the durable
    log enforces that across processes, where a fresh state machine cannot. Needs only the
    event log, so callers can check before starting providers or MCP servers.

    Args:
        event_log: Durable event log.
        run_id: Run identifier.

    Returns:
        The outcome stored by the run's latest terminal event (``already_finished=True``),
        or ``None`` when the run has not finished. A run with an output contract also gets its
        final output (verified: see :func:`verified_output`) or its last validation errors.

    Raises:
        ResumeError: If the run's recorded output contract or final output was changed after the
            run recorded it.
    """

    events = event_log.list_events(run_id)
    terminal: EventRecord | None = None
    for event in events:
        if event.event_type in _TERMINAL_EVENT_STATES:
            terminal = event
    if terminal is None:
        return None
    state = terminal_state(terminal)
    answer = terminal.payload.get("answer" if state is RunState.SUCCEEDED else "reason", "")
    steps = terminal.payload.get("steps")
    try:
        contract = recorded_contract(events)
        output = verified_output(events) if state is RunState.SUCCEEDED else None
    except SchemaError as error:
        raise ResumeError(f"cannot use the recorded outcome of run {run_id}: {error}") from error
    errors: tuple[str, ...] = ()
    if state is RunState.OUTPUT_INVALID and contract is not None:
        _, errors = recorded_output(events, schema_sha256=contract.schema.sha256)
    return RunResult(
        run_id=run_id,
        state=state,
        answer=str(answer),
        steps=steps if isinstance(steps, int) else 0,
        already_finished=True,
        output=output,
        output_errors=errors,
        usage=UsageTotals.from_events(events),
        guardrail=recorded_trip(events) if state is RunState.GUARDRAIL_TRIPPED else None,
    )


def terminal_state(event: EventRecord) -> RunState:
    """Return the state a terminal event recorded.

    A run whose final answer never validated ends with a ``run_failed`` event in state
    ``output_invalid``, and a run a guardrail stopped with one in state ``guardrail_tripped``; every
    other terminal event type maps to one state.
    """

    if event.state == RunState.OUTPUT_INVALID.value:
        return RunState.OUTPUT_INVALID
    if event.state == RunState.GUARDRAIL_TRIPPED.value:
        return RunState.GUARDRAIL_TRIPPED
    return _TERMINAL_EVENT_STATES[event.event_type]


class AgentRunner:
    """Runs an auditable Observe -> Decide -> Act loop."""

    def __init__(
        self,
        provider: LLMAdapter,
        event_log: SQLiteEventLog,
        tools: dict[str, ToolAdapter],
        safety_policy: SafetyPolicy,
        bots: dict[str, BotSpec] | None = None,
        active_bot_id: str | None = None,
        tool_specs: Sequence[ToolSpec] = (),
        price_table: PriceTable | None = None,
        memory: MemoryToolkit | None = None,
        skills: SkillToolkit | None = None,
        fallback_providers: Sequence[LLMAdapter] = (),
    ) -> None:
        """Initialize the runner.

        Args:
            provider: LLM provider adapter.
            event_log: Durable event log.
            tools: Registered tool adapters by name.
            safety_policy: Runtime safety controls.
            bots: Optional registered bots for typed handoffs.
            active_bot_id: Optional bot that is active when each run starts.
            tool_specs: Optional tool catalog advertised to the provider (for example MCP
                tools). Only specs for registered tools allowed by the live safety policy
                are sent, so bot handoffs also narrow what the model sees.
            price_table: Prices for the cost each ``llm_usage`` event records (default: built-in).
            memory: Long-term memory: its ``memory_*`` tools are registered and advertised (allow them in
                ``safety_policy``, for example with ``MemoryToolkit.allow``), and the run records its store
                and namespace scope. Every memory tool call is recorded as a ``memory_read`` or
                ``memory_write`` event next to its ``action_result``.
            skills: Agent Skills: the ``load_skill`` and ``read_skill_file`` tools are registered and advertised
                (allow them in ``safety_policy``, for example with ``SkillToolkit.allow``), and the run records
                its skill catalog. Every call is recorded as a ``skill_load`` event with the text it returned.
                Defaults to the toolkit of a skill tool in ``tools`` (a delegated specialist's).
            fallback_providers: Providers tried in order when ``provider`` fails a model call with a
                connection error, a timeout, or HTTP 408, 429, or 5xx. Every call starts at ``provider``
                again, and each attempt gets the policy's whole ``timeout_seconds``. Each failed attempt is
                recorded as an ``llm_attempt_failed`` event and counts as a request.

        Raises:
            ValueError: If a memory tool name collides, ``active_bot_id`` is unknown, or two providers
                share a name (the event log could not tell them apart).
        """

        self.provider = provider
        self.fallback_providers = tuple(fallback_providers)
        names = [item.provider_name for item in (provider, *self.fallback_providers)]
        if len(set(names)) != len(names):
            raise ValueError(f"fallback providers must differ from the provider and each other, got {', '.join(names)}")
        # Failed attempts of the current run in this process, for the CLI's summary.
        self.failed_attempts: list[FailedAttempt] = []
        # The model call that failed the current run. Its message is in memory only: the CLI shows it on stderr.
        self.provider_error: FailedAttempt | None = None
        self.price_table = price_table or PriceTable()
        self.event_log = event_log
        self.tools = tools
        self.safety_policy = safety_policy
        self.bots = dict(bots or {})
        self.active_bot_id = active_bot_id
        self.tool_specs = tuple(tool_specs)
        self.memory = memory
        if memory is not None:
            clashes = sorted(
                name for name in memory.tool_names if name in tools and not isinstance(tools[name], MemoryTool)
            )
            if clashes:
                raise ValueError(f"memory tool names collide with registered tools: {', '.join(clashes)}")
            self.tools = {**tools, **memory.adapters()}
            advertised = {spec.name for spec in self.tool_specs}
            self.tool_specs += tuple(spec for spec in memory.specs() if spec.name not in advertised)
        if skills is None:
            skills = next((tool.toolkit for tool in tools.values() if isinstance(tool, SkillTool)), None)
        self.skills = skills
        if skills is not None:
            clashes = sorted(
                name for name in skills.tool_names if name in tools and not isinstance(tools[name], SkillTool)
            )
            if clashes:
                raise ValueError(f"skill tool names collide with registered tools: {', '.join(clashes)}")
            self.tools = {**self.tools, **skills.adapters()}
        # The current run's skills: its recorded catalog and the texts it loaded (set by run, resume, and fork).
        self._skills: SkillSession | None = None
        # Reads a fork reuses from its source run instead of the live memory store (None: live).
        self._recorded_reads: RecordedReads | None = None
        # The allowlist before any bot scope; forks never run with tools outside it.
        self._policy_allowed_tools = safety_policy.allowed_tools
        if self.active_bot_id is not None:
            if self.active_bot_id not in self.bots:
                raise ValueError(f"active_bot_id is not registered: {self.active_bot_id}")
            self.safety_policy = replace(
                self.safety_policy,
                allowed_tools=self.bots[self.active_bot_id].allowed_tools,
            )
        self._initial_bot_id = self.active_bot_id
        self._initial_allowed_tools = self.safety_policy.allowed_tools
        self._initial_require_approval = self.safety_policy.require_approval
        # The output contract of the current run (set by run, resume, and fork) and its failed answers.
        self._contract: OutputContract | None = None
        self._output_failures = 0
        self._initial_usage_limits = self.safety_policy.usage_limits
        self._usage = UsageTotals()
        # The guardrails this runner was given, and those of the current run (a resume and a fork can
        # continue with a run's recorded guardrails when the runner was given none).
        self._initial_guardrails = self.safety_policy.guardrails
        self._guardrails = self._initial_guardrails
        self.decision_engine = DeterministicDecisionEngine(
            provider_name=provider.provider_name,
            bots=self.bots or None,
        )

    def run(self, goal: str, run_id: str | None = None, *, output_contract: OutputContract | None = None) -> RunResult:
        """Execute one bounded agent run.

        Every run starts with the constructor's ``active_bot_id`` and tool scope. A
        handoff lasts only for the run that made it, so a reused runner never starts a
        run with the scope an earlier ``run`` or ``resume`` left behind.

        With an ``output_contract`` the final answer must be a JSON document that validates
        against its schema. The contract is recorded in the ``run_created`` event, and every
        invalid answer is fed back to the model for another round, up to ``retries`` rounds;
        then the run ends in state ``output_invalid``.

        The guardrails of ``SafetyPolicy.guardrails`` are recorded in the ``run_created`` event and check
        the goal before the first model call, every tool call (before an approval interrupt), every tool
        result (before the model sees it), and the final answer. A ``block`` failure ends the run in state
        ``guardrail_tripped``; a ``reject_call`` failure feeds a refusal back to the model instead of
        running the tool; every check is recorded as a ``guardrail_result`` event.

        Args:
            goal: User goal.
            run_id: Optional run identifier; one the event log already holds is refused, so a
                second run is never appended to a recorded one (``resume`` continues a run).
            output_contract: Optional output schema and correction-round budget.

        Returns:
            Final run result.

        Raises:
            RunExistsError: If the event log already holds events for ``run_id``.
            SkillError: If a skill is no longer valid on disk or a tool-result guardrail blocks what the catalog
                says about it; nothing was written.
            RunBusyError: If another live process holds ``run_id``'s lease; nothing was written.
        """

        self.safety_policy.validate_goal(goal)
        selected_run_id = run_id or str(uuid4())
        with self._sole_owner(selected_run_id):
            # A previous owner may have finished and released the lease after the CLI's preflight.
            if self.event_log.list_events(selected_run_id):
                raise RunExistsError(
                    f"run {selected_run_id} already exists in event log {self.event_log.path}; "
                    "choose a new run id (resume continues an interrupted run)"
                )
            state_machine = RunStateMachine()
            observations: tuple[Observation, ...] = (Observation(source="user", content=goal),)
            self.event_log.append_guarded(
                selected_run_id, self._creation_entries(selected_run_id, goal, output_contract)
            )
            tripped = self._check_input(selected_run_id, state_machine, goal, step=0)
            if tripped is not None:
                return tripped
            return self._run_loop(selected_run_id, goal, observations, state_machine, start_step=0)

    def accept(self, goal: str, run_id: str) -> None:
        """Record a run without executing it; ``resume`` executes it, also in another process after a crash.

        The creation event and a checkpoint before the first step are one transaction, so a run that is waiting to
        be executed is never lost and never half recorded. The goal's input guardrails run when it is executed.

        Args:
            goal: User goal.
            run_id: Identifier of the new run.

        Raises:
            SafetyError: If the goal is empty or too long.
            RunExistsError: If the event log already holds events for ``run_id``.
            SkillError: As for :meth:`run`.
        """

        self.safety_policy.validate_goal(goal)
        with self._sole_owner(run_id):
            if self.event_log.list_events(run_id):
                raise RunExistsError(f"run {run_id} already exists in event log {self.event_log.path}")
            entries = self._creation_entries(run_id, goal, None)
            start = CheckpointSnapshot(
                run_id=run_id,
                goal=goal,
                step=0,
                state=RunState.CREATED,
                observations=(Observation(source="user", content=goal),),
                active_bot_id=self.active_bot_id,
                require_approval=tuple(sorted(self.safety_policy.require_approval)),
                usage_limits=self.safety_policy.usage_limits,
            )
            self.event_log.append_guarded(run_id, [*entries, (start.state, EventType.CHECKPOINT, start.to_payload())])

    def _creation_entries(
        self, run_id: str, goal: str, output_contract: OutputContract | None
    ) -> list[tuple[RunState, EventType, dict[str, Any]]]:
        """Reset this runner for a new run and return the run's first events: its settings and catalog checks."""

        self._restore_initial_scope()
        self._contract, self._output_failures = output_contract, 0
        created: dict[str, Any] = {"goal": goal, "provider": self.provider.provider_name}
        if self.fallback_providers:
            created[FALLBACK_KEY] = self._fallback_names()
        if self.safety_policy.require_approval:
            created["require_approval"] = sorted(self.safety_policy.require_approval)
        if output_contract is not None:
            created[CONTRACT_KEY] = output_contract.to_payload()
        if self.safety_policy.usage_limits.active:
            created["usage_limits"] = self.safety_policy.usage_limits.to_dict()
        if self.memory is not None:
            created["memory"] = self.memory.describe()
        self._guardrails = self._initial_guardrails
        self._skills = self.skills.session() if self.skills is not None else None
        catalog_checks: list[tuple[RunState, EventType, dict[str, Any]]] = []
        if self._skills is not None:
            catalog_checks = self._check_catalog(run_id, self._skills)
            created[SKILLS_KEY] = self._skills.describe()
        if self._guardrails:
            created[GUARDRAILS_KEY] = self._guardrails.to_record()
        self._usage = UsageTotals()
        self._recorded_reads = None
        return [(RunState.CREATED, EventType.RUN_CREATED, created), *catalog_checks]

    def resume(self, run_id: str, *, reset_usage_limits: bool = False) -> RunResult:
        """Resume an interrupted run from its latest checkpoint.

        Only a run without a terminal event (``run_completed``, ``run_failed`` or
        ``run_cancelled``) is continued, for example after its process was killed. A
        finished run is never re-executed: its recorded outcome is returned with
        ``already_finished=True`` and no events are appended, so ``resume`` is idempotent.

        The bot that was active when the checkpoint was written is restored, so a
        resumed run keeps that bot's tool scope instead of the constructor's. A
        checkpoint without a bot resumes with the constructor's scope, never with one
        left behind by an earlier run on this runner. The approval policy recorded in the
        checkpoint stays in force (this runner's ``require_approval`` can only add to it); a resume
        that adds entries records the merged policy in a checkpoint before it advances, so a crash
        never drops them. The output contract recorded when the run started stays in force too,
        with the correction rounds the run already used.

        A run paused at a human-approval interrupt continues exactly where it stopped: an
        approved call runs once, with the approver's edited arguments if any, and a rejected
        call is fed back to the model as an ``approval:<tool>`` observation so it re-plans.
        With the cancellation file present, the paused run is cancelled instead.

        Only one process continues a run at a time: ``resume`` holds the run's lease in the event
        log while it reads and continues the run, and a second ``resume`` (or one racing the ``run``
        or ``fork`` still executing it) is refused without writing. A lease left behind by a process
        that died is taken over, so a crashed run can still be resumed.

        Usage totals continue from the run's ``llm_usage`` events. The usage limits recorded in the
        checkpoint stay in force; each limit this runner sets replaces the recorded one, so a run
        stopped at a usage limit continues once it is resumed with a higher limit. While the limit
        that stopped it still holds, ``resume`` returns the stop again and writes nothing.

        The guardrails the run recorded stay in force and cannot change: a runner with guardrails must
        have exactly the recorded ones (same digest); a runner without any rebuilds the recorded ones
        (built-in types only: custom checks are never imported from an event log). A run that tripped a
        guardrail is finished, so ``resume`` returns its recorded outcome.

        The skill catalog the run recorded stays in force too. Skill texts the run loaded come from the event
        log; one it did not load comes from this runner's ``skills`` directories, and only while its digest
        still matches the recorded catalog (otherwise the call fails with a message that says what changed).

        Args:
            run_id: Existing run identifier.
            reset_usage_limits: Drop the recorded usage limits, so only this runner's apply.

        Returns:
            Final run result after continuation, or the recorded outcome of a finished run.

        Raises:
            RunNotFoundError: If the event log holds no events for ``run_id``.
            RunBusyError: If another live process is continuing the run. Nothing was written.
            AwaitingApprovalError: If the run is paused at an interrupt nobody decided yet.
            ApprovalError: If an earlier resume claimed the approved call but recorded no result, or the
                approved tool is not registered or allowed in this resume. Nothing was written.
            ResumeError: If an unfinished run has no usable checkpoint, the
                checkpoint's active bot is not registered on this runner, the run's recorded
                output contract is unusable, this runner's guardrails differ from the recorded ones
                (or the recorded ones cannot be rebuilt), or only one of the run and this runner has skills.
        """

        self.provider_error = None
        recorded = recorded_outcome(self.event_log, run_id)
        if recorded is not None:
            return recorded
        with self._sole_owner(run_id):
            return self._resume_owned(run_id, reset_usage_limits=reset_usage_limits)

    def _resume_owned(self, run_id: str, *, reset_usage_limits: bool) -> RunResult:
        """Continue ``run_id`` while holding its lease; everything is read again under the lease."""

        recorded = recorded_outcome(self.event_log, run_id)
        if recorded is not None:
            return recorded
        snapshot = load_latest_checkpoint(self.event_log, run_id)
        if snapshot is None:
            if not self.event_log.list_events(run_id):
                raise RunNotFoundError(f"run {run_id} not found in event log {self.event_log.path}")
            raise ResumeError(
                f"cannot resume run {run_id}: it has no checkpoint (it stopped before its first step finished)"
            )
        if not snapshot.goal.strip():
            raise ResumeError(f"cannot resume run {run_id}: its checkpoint is missing a goal")
        if not snapshot.observations:
            raise ResumeError(f"cannot resume run {run_id}: its checkpoint has no observations")

        self.safety_policy.validate_goal(snapshot.goal)
        self._restore_initial_scope()
        # A resume continues against the live memory store (and records its reads).
        self._recorded_reads = None
        events = self.event_log.list_events(run_id)
        try:
            self._contract = recorded_contract(events)
        except SchemaError as error:
            raise ResumeError(f"cannot resume run {run_id}: {error}") from error
        self._output_failures = failed_attempts(events, self._contract.schema.sha256) if self._contract else 0
        try:
            self._guardrails = continued_guardrails(events, self._initial_guardrails, run_id=run_id)
        except GuardrailConfigError as error:
            raise ResumeError(f"cannot resume run {run_id}: {error}") from error
        try:
            self._skills = self._continued_skills(run_id, events)
        except SkillContinuationError as error:
            raise ResumeError(f"cannot resume run {run_id}: {error}") from error
        if self._skills is None and self.skills is not None:
            raise ResumeError(
                f"cannot resume run {run_id}: it started without skills, and a resume never adds any; "
                "fork the run with skills to continue it with them"
            )
        unchecked = self._unchecked_goal(events, snapshot)
        if unchecked is not None:
            # The run (a fork that died before its starting state was written) never checked its goal.
            goal, start = unchecked
            tripped = self._check_input(run_id, RunStateMachine(), goal, step=start)
            if tripped is not None:
                return tripped
        if snapshot.active_bot_id is not None:
            bot = self.bots.get(snapshot.active_bot_id)
            if bot is None:
                raise ResumeError(
                    f"cannot resume run {run_id}: checkpoint active bot is not registered: {snapshot.active_bot_id}"
                )
            self.active_bot_id = bot.bot_id
            self.safety_policy = replace(self.safety_policy, allowed_tools=bot.allowed_tools)
        if snapshot.require_approval:
            recorded_policy = self.safety_policy.require_approval | frozenset(snapshot.require_approval)
            self.safety_policy = replace(self.safety_policy, require_approval=recorded_policy)
        recorded_limits = UsageLimits() if reset_usage_limits else snapshot.usage_limits
        limits = recorded_limits.override(self.safety_policy.usage_limits)
        self.safety_policy = replace(self.safety_policy, usage_limits=limits)
        events = self.event_log.list_events(run_id)
        self._usage = UsageTotals.from_events(events)
        if snapshot.interrupt_id is not None:
            return self._resume_interrupt(run_id, snapshot)
        state_machine = RunStateMachine()
        if snapshot.state is RunState.USAGE_LIMIT_EXCEEDED:
            # Still over the limit that stopped it: report the stop again and write nothing.
            breach = limits.check(self._usage, _stop_phase(events))
            if breach is not None and not self.safety_policy.is_cancelled():
                return RunResult(
                    run_id=run_id,
                    state=RunState.USAGE_LIMIT_EXCEEDED,
                    answer=f"stopped: {breach.message}",
                    steps=snapshot.step,
                    usage=self._usage,
                    usage_limit=breach,
                    still_stopped=True,
                )
            state_machine = RunStateMachine(RunState.USAGE_LIMIT_EXCEEDED)
        restated = self._with_merged_policy(snapshot)
        if restated is not None:
            self.event_log.append(run_id, restated.state, EventType.CHECKPOINT, restated.to_payload())
        return self._run_loop(
            run_id,
            snapshot.goal,
            snapshot.observations,
            state_machine,
            start_step=max(0, snapshot.step),
        )

    def fork(
        self,
        source_run_id: str,
        at_step: int,
        new_run_id: str,
        *,
        goal: str | None = None,
        bot_id: str | None = None,
        output_schema: OutputSchema | None = None,
        output_retries: int | None = None,
        reset_usage_limits: bool = False,
    ) -> RunResult:
        """Branch a recorded run after ``at_step`` into a new run and continue it.

        The state after ``at_step`` is rebuilt from the event log alone (the latest checkpoint
        recorded for that step; step 0 of an original run is its goal), without calling the
        provider. The new run starts with a ``run_forked`` lineage event, then copies of the
        source's events up to that point, then a checkpoint of its own starting state, then its
        own steps from ``at_step`` on, with this runner's provider and step budget
        (``SafetyPolicy.max_steps`` counts the inherited steps). The source run is not modified,
        and it does not need to be finished. Usage totals start from the source's totals at the
        fork point (its inherited ``llm_usage`` events); the usage limits recorded there apply,
        each replaced by a limit this runner sets. The fork runs under this runner's guardrails, or,
        when it has none, under the source's recorded ones; either way they are recorded in the
        ``run_forked`` event, and the fork's goal is checked by its input guardrails before its first step.
        A source's skill catalog stays in force the same way, and every skill text the source loaded, before or
        after the fork point, is reused from the event log; only a source without skills gets this runner's.

        Every check in :func:`multi_bot_agentic.fork.plan_fork` runs under the destination lease
        before any events are written, so the new run id stays available until the fork starts.

        Args:
            source_run_id: Run to branch from.
            at_step: Step to branch after (``0`` starts over from the goal).
            new_run_id: Run id of the fork; it must not exist yet.
            goal: New goal; the provider answers it before acting on earlier directives.
            bot_id: Registered bot to continue as. The switch is recorded as a handoff, so
                the first new step is a model call under that bot's scope.
            output_schema: New output schema; by default the fork keeps the source's contract.
            output_retries: New correction-round budget (inherited failed answers count).
            reset_usage_limits: Drop the usage limits recorded at the fork point, so only this
                runner's apply.

        Returns:
            Final result of the fork.

        Raises:
            ForkError: If the fork is not allowed; nothing has been written.
            RunBusyError: If another live process holds ``new_run_id``'s lease; nothing has been written.
        """

        self._restore_initial_scope()
        with self._sole_owner(new_run_id):
            plan = plan_fork(
                self.event_log,
                source_run_id,
                at_step,
                new_run_id,
                provider=self.provider.provider_name,
                policy=replace(self.safety_policy, allowed_tools=self._policy_allowed_tools),
                bots=self.bots,
                goal=goal,
                bot_id=bot_id,
                output_schema=output_schema,
                output_retries=output_retries,
                guardrails=self._initial_guardrails,
                fallback_providers=self._fallback_names(),
            )
            catalog_checks = []
            try:
                self._skills = self._continued_skills(source_run_id, plan.point.prefix)
                if self._skills is None and self.skills is not None:
                    self._skills = self.skills.session()
                self._guardrails = plan.guardrails
                self.active_bot_id = plan.bot
                if self._skills is not None:
                    catalog_checks = self._check_catalog(new_run_id, self._skills)
            except (SkillContinuationError, SkillError) as error:
                raise ForkError(f"cannot fork run {source_run_id}: {error}") from error
            return self._start_fork(new_run_id, plan, catalog_checks, reset_usage_limits=reset_usage_limits)

    def _start_fork(
        self,
        new_run_id: str,
        plan: ForkPlan,
        catalog_checks: Sequence[tuple[RunState, EventType, dict[str, Any]]],
        *,
        reset_usage_limits: bool,
    ) -> RunResult:
        """Write a planned fork's first events and run it, while holding its lease."""

        lineage = dict(plan.lineage)
        if self.memory is not None:
            lineage["memory"] = self.memory.describe()
        # The fork reuses the memory reads its source recorded after the fork point (it sees what the source saw).
        source_events = self.event_log.list_events(plan.point.run_id)
        if self._skills is not None:
            lineage[SKILLS_KEY] = self._skills.describe()
            if recorded_skills(source_events) is None:
                added = {SKILLS_KEY: {"sha256": lineage[SKILLS_KEY]["sha256"]}}
                lineage["overrides"] = {**lineage.get("overrides", {}), **added}
        self._recorded_reads = RecordedReads(
            plan.point.run_id, (event for event in source_events if event.seq > plan.point.event.seq)
        )
        self.event_log.append(new_run_id, RunState.CREATED, EventType.RUN_FORKED, lineage)
        for event in plan.point.prefix:
            self.event_log.append(new_run_id, RunState(event.state), EventType(event.event_type), event.payload)
        if plan.handoff is not None:
            self.event_log.append(new_run_id, RunState.CREATED, EventType.ACTION_RESULT, dict(plan.handoff))
        self._usage, limits = fork_usage(plan, self.safety_policy.usage_limits, reset=reset_usage_limits)
        # The fork's own starting state: a fork that dies in its first step resumes with its overrides.
        start = CheckpointSnapshot(
            run_id=new_run_id,
            goal=plan.goal,
            step=plan.at_step,
            state=RunState.CREATED,
            observations=plan.observations,
            active_bot_id=plan.bot,
            require_approval=tuple(sorted(set(plan.require_approval))),
            usage_limits=limits,
        )
        self.active_bot_id = plan.bot
        self.safety_policy = replace(
            self.safety_policy,
            allowed_tools=plan.allowed_tools,
            require_approval=frozenset(plan.require_approval),
            usage_limits=limits,
        )
        self._contract = plan.output_contract
        self._output_failures = (
            failed_attempts(plan.point.prefix, self._contract.schema.sha256) if self._contract else 0
        )
        self._guardrails = plan.guardrails
        state_machine = RunStateMachine()
        # The goal's check is written with the starting checkpoint, so the fork never resumes from its own
        # starting state without it (a resume also checks a fork whose starting state was never written).
        evaluation = self._evaluate(INPUT, new_run_id, plan.at_step, plan.goal)
        checks = list(catalog_checks)
        if evaluation is not None:
            checks.append((RunState.CREATED, EventType.GUARDRAIL_RESULT, evaluation.to_payload()))
        if evaluation is not None and evaluation.outcome == TRIPPED:
            return self._trip(new_run_id, state_machine, checks, evaluation, steps=plan.at_step)
        self.event_log.append_guarded(
            new_run_id, [*checks, (RunState.CREATED, EventType.CHECKPOINT, start.to_payload())]
        )
        return self._run_loop(new_run_id, plan.goal, plan.observations, state_machine, start_step=plan.at_step)

    def _run_loop(
        self,
        run_id: str,
        goal: str,
        observations: tuple[Observation, ...],
        state_machine: RunStateMachine,
        start_step: int,
    ) -> RunResult:
        """Drive Observe -> Decide -> Act iterations shared by ``run`` and ``resume``.

        Args:
            run_id: Run identifier.
            goal: User goal.
            observations: Observations accumulated so far.
            state_machine: Run state machine for this invocation.
            start_step: Zero-based step to start from.

        Returns:
            Final run result.
        """

        try:
            for step in range(start_step, self.safety_policy.max_steps):
                self.safety_policy.validate_step(step)
                if self.safety_policy.is_cancelled():
                    return self._cancel(run_id, state_machine, step, "cancellation requested")

                self._transition(run_id, state_machine, RunState.OBSERVING)
                for observation in observations:
                    self.event_log.append(
                        run_id,
                        state_machine.state,
                        EventType.OBSERVATION,
                        observation.to_dict(),
                    )

                self._transition(run_id, state_machine, RunState.DECIDING)
                decision = self.decision_engine.decide(observations, step, self.safety_policy)
                if decision.action == "call_llm":
                    # Checked before the decision is recorded, so the stop leaves no half-done step behind.
                    breach = self.safety_policy.usage_limits.check(self._usage, BEFORE_CALL)
                    if breach is not None:
                        return self._stop_for_usage(run_id, state_machine, goal, observations, step, breach)
                self.event_log.append(
                    run_id,
                    state_machine.state,
                    EventType.DECISION,
                    decision.to_dict(),
                )

                if decision.action == "finish":
                    if self._contract is None:
                        answer = str(decision.payload.get("answer", ""))
                        tripped = self._check_output(run_id, state_machine, answer, step + 1)
                        if tripped is not None:
                            return tripped
                        return self._succeed(run_id, state_machine, step + 1, decision)
                    checked = self._check_final_answer(
                        run_id, state_machine, goal, observations, decision, step, self._contract
                    )
                    if isinstance(checked, RunResult):
                        return checked
                    # Another round: the validation errors are the next observation.
                    observations = checked
                    continue
                if decision.action == "cancel":
                    return self._cancel(
                        run_id,
                        state_machine,
                        step + 1,
                        str(decision.payload.get("reason", "cancelled")),
                    )
                if decision.action == "fail":
                    return self._fail(
                        run_id,
                        state_machine,
                        step + 1,
                        str(decision.payload.get("reason", "failed")),
                    )

                if decision.action == "call_tool":
                    # Checked before a human is asked to approve the call and before it runs.
                    tool_check = self._check_tool_call(run_id, state_machine, goal, observations, decision, step)
                    if isinstance(tool_check, RunResult):
                        return tool_check
                    if tool_check is not None:
                        # Rejected: the refusal is the next observation, so the model re-plans.
                        observations = tool_check
                        continue
                    matched = self._approval_patterns(decision)
                    if matched:
                        return self._interrupt(run_id, state_machine, goal, observations, decision, step, matched)

                self._transition(run_id, state_machine, RunState.ACTING)
                if decision.action == "handoff":
                    new_observation = self._handoff(run_id, state_machine.state, decision)
                else:
                    try:
                        new_observation = self._act(run_id, state_machine.state, goal, observations, decision, step)
                    except _TripwireError as tripwire:
                        return self._trip(run_id, state_machine, tripwire.entries, tripwire.evaluation, steps=step + 1)
                    except _ModelCallHaltedError as halted:
                        # The step has no answer, so a resume repeats it from its first provider.
                        if halted.breach is None:
                            return self._cancel(run_id, state_machine, step, "cancellation requested")
                        return self._stop_for_usage(run_id, state_machine, goal, observations, step, halted.breach)
                    except _ModelCallFailedError as failed:
                        self.provider_error = failed.attempt
                        return self._fail(
                            run_id,
                            state_machine,
                            self.safety_policy.max_steps,
                            failed.reason,
                            entries=failed.entries,
                            details={PROVIDER_ERROR_KEY: failed.attempt.to_dict()},
                        )
                observations = (*observations, new_observation)
                if decision.action == "call_llm":
                    breach = self.safety_policy.usage_limits.check(self._usage, AFTER_CALL)
                    if breach is not None:
                        # The stop's checkpoint closes this step, in the same transaction as the stop.
                        return self._stop_for_usage(run_id, state_machine, goal, observations, step + 1, breach)
                save_checkpoint(
                    self.event_log,
                    run_id=run_id,
                    goal=goal,
                    step=step + 1,
                    state=state_machine.state,
                    observations=observations,
                    active_bot_id=self.active_bot_id,
                    require_approval=self.safety_policy.require_approval,
                    usage_limits=self.safety_policy.usage_limits,
                )

        except (InvalidTransitionError, SafetyError, OSError, RuntimeError, ValueError) as error:
            return self._fail(run_id, state_machine, self.safety_policy.max_steps, str(error))

        return self._fail(run_id, state_machine, self.safety_policy.max_steps, "step budget exhausted")

    def _check_catalog(self, run_id: str, session: SkillSession) -> list[tuple[RunState, EventType, dict[str, Any]]]:
        """Check the catalog with the tool-result guardrails: the model sees it, and the log stores it, up front.

        Returns:
            The ``guardrail_result`` events to write after the catalog.

        Raises:
            SkillError: If a skill is blocked. It is raised before the catalog is written to the event log.
        """

        payloads = check_catalog(session, self._guardrails, run_id=run_id, bot=self.active_bot_id)
        return [(RunState.CREATED, EventType.GUARDRAIL_RESULT, payload) for payload in payloads]

    def _continued_skills(self, run_id: str, own_events: Sequence[EventRecord]) -> SkillSession | None:
        """Return the skills ``run_id`` recorded, with the texts it and the runs it was forked from loaded.

        Args:
            run_id: Run to continue (resume) or to branch from (fork).
            own_events: Events the continuation starts from; the skills loaded there count as loaded.

        Raises:
            SkillContinuationError: If the run recorded skills and this runner has none, or the record is damaged.
        """

        events = self.event_log.list_events(run_id)
        record = recorded_skills(events)
        if record is None:
            return None
        if self.skills is None:
            raise SkillContinuationError(
                "it recorded skills and this runner has none; pass skills=SkillToolkit.from_events(events)"
            )
        return self.skills.continued(record, skill_history(self.event_log, run_id), own_events)

    @contextmanager
    def _sole_owner(self, run_id: str) -> Iterator[None]:
        """Hold ``run_id``'s lease while continuing it, so no other process continues it at the same time.

        Raises:
            RunBusyError: If a live process holds the lease; nothing was written.
        """

        lease, acquired = self.event_log.acquire_lease(run_id)
        if not acquired:
            raise RunBusyError(run_id, lease)
        try:
            yield
        finally:
            self.event_log.release_lease(lease)

    def _restore_initial_scope(self) -> None:
        """Return to the constructor's active bot and tool allowlist before a run starts or resumes.

        Handoffs and ``resume`` change ``active_bot_id``, the live allowlist, the approval policy,
        and the usage limits for the current run only. Only ``allowed_tools``, ``require_approval``,
        and ``usage_limits`` are reset, so other policy fields keep their current values.
        The failed model call attempts of an earlier run are cleared too.
        """

        self.failed_attempts = []
        self.provider_error = None
        self.active_bot_id = self._initial_bot_id
        self.safety_policy = replace(
            self.safety_policy,
            allowed_tools=self._initial_allowed_tools,
            require_approval=self._initial_require_approval,
            usage_limits=self._initial_usage_limits,
        )

    def _approval_patterns(self, decision: Decision) -> tuple[str, ...]:
        """Return the ``require_approval`` entries that match a ``call_tool`` decision's tool."""

        if decision.target is None:
            return ()
        return tuple(
            sorted(pattern for pattern in self.safety_policy.require_approval if fnmatchcase(decision.target, pattern))
        )

    def _interrupt(
        self,
        run_id: str,
        state_machine: RunStateMachine,
        goal: str,
        observations: tuple[Observation, ...],
        decision: Decision,
        step: int,
        matched: tuple[str, ...],
    ) -> RunResult:
        """Pause the run before a tool call that needs a human decision.

        The tool is checked against the allowlist and registry first, so a human is never asked
        to approve a call that could not run. Nothing is executed: the run moves to
        ``awaiting_approval``, records an ``interrupt`` event, and checkpoints the paused step, all in
        one transaction, so a process that dies while pausing never leaves an interrupt without the
        checkpoint (and approval policy) that resume restores.

        Args:
            run_id: Run identifier.
            state_machine: Run state machine (``deciding``).
            goal: User goal.
            observations: Observations the decision used.
            decision: The gated ``call_tool`` decision.
            step: Zero-based loop step being paused.
            matched: Policy entries that matched the tool.

        Returns:
            Result in state ``awaiting_approval`` with the interrupt.
        """

        self._tool_for(decision)
        previous, current = state_machine.transition_to(RunState.AWAITING_APPROVAL)
        interrupt_id = new_interrupt_id()
        checkpoint = CheckpointSnapshot(
            run_id=run_id,
            goal=goal,
            step=step,
            state=current,
            observations=observations,
            active_bot_id=self.active_bot_id,
            require_approval=tuple(sorted(self.safety_policy.require_approval)),
            interrupt_id=interrupt_id,
            usage_limits=self.safety_policy.usage_limits,
        )
        self.event_log.append_guarded(
            run_id,
            [
                (current, EventType.STATE_TRANSITION, {"from": previous.value, "to": current.value}),
                (
                    current,
                    EventType.INTERRUPT,
                    interrupt_payload(
                        decision, interrupt_id=interrupt_id, step=step + 1, bot=self.active_bot_id, policy=matched
                    ),
                ),
                (current, EventType.CHECKPOINT, checkpoint.to_payload()),
            ],
        )
        return RunResult(
            run_id=run_id,
            state=state_machine.state,
            answer=f"paused: {decision.target} needs human approval (interrupt {interrupt_id})",
            steps=step,
            interrupt=find_interrupt(self.event_log, interrupt_id, run_id=run_id),
            usage=self._usage,
        )

    def _resume_interrupt(self, run_id: str, snapshot: CheckpointSnapshot) -> RunResult:
        """Continue a run from the interrupt its latest checkpoint paused at.

        The caller holds the run's lease, and the first write is also an atomic claim (it fails if
        anything happened since the pause), so the approved call never runs twice. A resume that finds
        an earlier claim (by a resume that has since stopped) never executes the call again: it
        continues from the recorded tool result, or refuses when no result was recorded.

        Args:
            run_id: Run identifier.
            snapshot: The interrupt checkpoint (``step`` is the paused zero-based step).

        Returns:
            Final (or next paused) run result.
        """

        events = self.event_log.list_events(run_id)
        record = next(
            (item for item in collect_interrupts(events) if item.interrupt_id == snapshot.interrupt_id),
            None,
        )
        if record is None:
            raise ApprovalError(f"checkpoint of run {run_id} references unknown interrupt {snapshot.interrupt_id}")
        step = snapshot.step
        if not record.paused:
            return self._recover_interrupt(run_id, snapshot, record, events)
        state_machine = RunStateMachine(RunState.AWAITING_APPROVAL)
        if self.safety_policy.is_cancelled():
            return self._cancel(run_id, state_machine, step, "cancellation requested")
        if record.decision is None:
            raise AwaitingApprovalError(record)
        try:
            self.safety_policy.validate_step(step)
        except SafetyError as error:
            return self._fail(run_id, state_machine, step, str(error))

        if record.decision.decision is ApprovalDecision.REJECTED:
            observations = (*snapshot.observations, rejection_observation(record))
            checkpoint = self._next_checkpoint(snapshot, state_machine.state, observations)
            self._claim(run_id, record, [(state_machine.state, EventType.CHECKPOINT, checkpoint.to_payload())])
            return self._run_loop(run_id, snapshot.goal, observations, state_machine, start_step=step + 1)

        interrupt_event = next(event for event in events if event.seq == record.seq)
        decision = Decision(
            action="call_tool",
            target=record.tool,
            payload=dict(record.effective_arguments),
            rationale=_rationale(interrupt_event.payload.get("rationale")),
        )
        try:
            self._tool_for(decision)
        except (SafetyError, ValueError) as error:
            raise ApprovalError(
                f"cannot run approved interrupt {record.interrupt_id}: {error}; "
                "resume with the same tools as the run (for example the same --mcp-config)"
            ) from error
        checks: list[tuple[RunState, EventType, dict[str, Any]]] = []
        if record.decision.args_edited:
            # The approver's arguments were never checked: the tool-call guardrails see them before they run.
            evaluation = self._evaluate(
                TOOL_CALL,
                run_id,
                step + 1,
                argument_text(decision.payload),
                tool=decision.target,
                arguments=decision.payload,
            )
            if evaluation is not None:
                checks.append((state_machine.state, EventType.GUARDRAIL_RESULT, evaluation.to_payload()))
                if evaluation.outcome == TRIPPED:
                    guard = self._claim_guard(run_id, record)
                    return self._trip(run_id, state_machine, checks, evaluation, steps=step + 1, guard=guard)
                if evaluation.outcome == REJECTED:
                    observations = (*snapshot.observations, guardrail_refusal(evaluation))
                    checkpoint = self._next_checkpoint(snapshot, state_machine.state, observations)
                    closing = (state_machine.state, EventType.CHECKPOINT, checkpoint.to_payload())
                    self._claim(run_id, record, [*checks, closing])
                    return self._run_loop(run_id, snapshot.goal, observations, state_machine, start_step=step + 1)
        if self._skills is not None and decision.target in SKILL_TOOL_NAMES:
            blocked = self._skills.prepare(decision.target, decision.payload)
            if blocked is not None:
                # Refused before the approval is used up, so the call can still run once the skill is back.
                # Otherwise the text is already read, and the call returns it even if the file changes now.
                raise ApprovalError(f"cannot run approved interrupt {record.interrupt_id}: {blocked}")
        previous, current = state_machine.transition_to(RunState.ACTING)
        requested = decision.to_dict() | {"interrupt_id": record.interrupt_id}
        restated = self._with_merged_policy(snapshot)
        policy = [] if restated is None else [(restated.state, EventType.CHECKPOINT, restated.to_payload())]
        claimed = self._claim(
            run_id,
            record,
            [
                *policy,
                *checks,
                (current, EventType.STATE_TRANSITION, {"from": previous.value, "to": current.value}),
                (current, EventType.ACTION_REQUESTED, requested),
            ],
        )
        try:
            observation = self._execute_tool(
                run_id,
                current,
                decision,
                step,
                interrupt_id=record.interrupt_id,
                requested_seq=claimed[-1].seq,
            )
        except _TripwireError as tripwire:
            return self._trip(run_id, state_machine, tripwire.entries, tripwire.evaluation, steps=step + 1)
        except (InvalidTransitionError, SafetyError, OSError, RuntimeError, ValueError) as error:
            return self._fail(run_id, state_machine, step + 1, str(error))
        observations = (*snapshot.observations, observation)
        self.event_log.append(
            run_id,
            current,
            EventType.CHECKPOINT,
            self._next_checkpoint(snapshot, current, observations).to_payload(),
        )
        return self._run_loop(run_id, snapshot.goal, observations, state_machine, start_step=step + 1)

    def _recover_interrupt(
        self,
        run_id: str,
        snapshot: CheckpointSnapshot,
        record: InterruptRecord,
        events: Sequence[EventRecord],
    ) -> RunResult:
        """Continue after an earlier resume of this interrupt stopped before its next checkpoint.

        Only the lease holder gets here, so that resume is known to have ended (it died or failed)
        rather than to be still running. An approved call whose result was recorded is never executed
        again: the recorded result becomes the observation. Anything else (the call started but
        recorded no result, so its outcome is unknown) is refused without writing.
        """

        result = next(
            (
                event
                for event in reversed(events)
                if event.event_type == EventType.ACTION_RESULT.value
                and event.payload.get("interrupt_id") == record.interrupt_id
            ),
            None,
        )
        if record.decision is None or record.decision.decision is not ApprovalDecision.APPROVED or result is None:
            raise ApprovalError(
                f"interrupt {record.interrupt_id} of run {run_id} was already resumed and recorded no result; "
                "an approved call is never executed twice. If that resume crashed, fork the run after "
                f"step {snapshot.step} to try again"
            )
        payload = without_provider_text(result.payload)
        metadata = payload.get("metadata")
        observation = ToolResult(
            tool_name=str(payload.get("tool") or record.tool),
            ok=bool(payload.get("ok")),
            content=str(payload.get("content", "")),
            metadata=dict(metadata) if isinstance(metadata, dict) else {},
        ).to_observation()
        state_machine = RunStateMachine(RunState.ACTING)
        observations = (*snapshot.observations, observation)
        self.event_log.append(
            run_id,
            state_machine.state,
            EventType.CHECKPOINT,
            self._next_checkpoint(snapshot, state_machine.state, observations).to_payload(),
        )
        return self._run_loop(run_id, snapshot.goal, observations, state_machine, start_step=snapshot.step + 1)

    def _unchecked_goal(self, events: Sequence[EventRecord], snapshot: CheckpointSnapshot) -> tuple[str, int] | None:
        """Return the goal and step of a run's own input check when its guardrails require one it never recorded.

        A fork's inherited checks are the parent's, so only checks after its inherited events count.
        """

        if not self._guardrails.applicable(INPUT):
            return None
        ordered = sorted(events, key=lambda event: event.seq)
        lineage = parse_lineage(ordered[0])
        own_after = ordered[0].seq + lineage.inherited_events if lineage is not None else 0
        for event in ordered:
            if (
                event.seq > own_after
                and event.event_type == EventType.GUARDRAIL_RESULT.value
                and event.payload.get("stage") == INPUT
            ):
                return None
        if lineage is not None:
            return (lineage.goal or snapshot.goal), lineage.fork_step
        return snapshot.goal, 0

    def _with_merged_policy(self, snapshot: CheckpointSnapshot) -> CheckpointSnapshot | None:
        """Return ``snapshot`` restated with this resume's approval policy and usage limits, or ``None``.

        ``None`` means neither changed. A resume records the restated checkpoint before it advances
        (inside the claim at an interrupt), so ``require_approval`` entries it added and usage limits it
        set or reset survive a crash before its next checkpoint.
        """

        merged = tuple(sorted(self.safety_policy.require_approval))
        limits = self.safety_policy.usage_limits
        if set(merged) == set(snapshot.require_approval) and limits == snapshot.usage_limits:
            return None
        return replace(snapshot, require_approval=merged, usage_limits=limits)

    def _next_checkpoint(
        self,
        snapshot: CheckpointSnapshot,
        state: RunState,
        observations: tuple[Observation, ...],
    ) -> CheckpointSnapshot:
        """Return the checkpoint that closes a paused step."""

        return CheckpointSnapshot(
            run_id=snapshot.run_id,
            goal=snapshot.goal,
            step=snapshot.step + 1,
            state=state,
            observations=observations,
            active_bot_id=self.active_bot_id,
            require_approval=tuple(sorted(self.safety_policy.require_approval)),
            usage_limits=self.safety_policy.usage_limits,
        )

    def _claim(
        self,
        run_id: str,
        record: InterruptRecord,
        entries: Sequence[tuple[RunState, EventType, dict[str, Any]]],
    ) -> list[EventRecord]:
        """Append the first events of a resume only if the run is still paused at ``record``.

        Returns:
            The appended records.

        Raises:
            ApprovalError: If another process resumed the interrupt first.
        """

        return self.event_log.append_guarded(run_id, entries, self._claim_guard(run_id, record))

    @staticmethod
    def _claim_guard(run_id: str, record: InterruptRecord) -> Callable[[list[EventRecord]], None]:
        """Return the check that a run is still paused at ``record`` (see :meth:`_claim`)."""

        def guard(events: list[EventRecord]) -> None:
            current = next(
                (item for item in collect_interrupts(events) if item.interrupt_id == record.interrupt_id), None
            )
            if current is None or not current.paused:
                raise ApprovalError(
                    f"interrupt {record.interrupt_id} of run {run_id} was resumed by another process; "
                    "nothing was executed here"
                )

        return guard

    def _handoff(self, run_id: str, state: RunState, decision: Decision) -> Observation:
        """Switch the active bot and scoped tool allowlist.

        Args:
            run_id: Run identifier.
            state: Current state.
            decision: Handoff decision.

        Returns:
            Observation describing the handoff.

        Raises:
            ValueError: If the target bot is missing or unregistered.
        """

        if decision.target is None:
            raise ValueError("handoff decision requires a target bot id")
        bot = self.bots.get(decision.target)
        if bot is None:
            raise ValueError(f"handoff target bot is not registered: {decision.target}")
        previous = self.active_bot_id
        self.active_bot_id = bot.bot_id
        self.safety_policy = replace(self.safety_policy, allowed_tools=bot.allowed_tools)
        summary = str(decision.payload.get("summary", ""))
        self.event_log.append(
            run_id,
            state,
            EventType.ACTION_RESULT,
            {
                "kind": "handoff",
                "from_bot": previous,
                "to_bot": bot.bot_id,
                "summary": summary,
                "allowed_tools": sorted(bot.allowed_tools),
            },
        )
        return Observation(
            source=f"handoff:{bot.bot_id}",
            content=f"HANDED_OFF:{bot.bot_id}:{summary}",
            metadata={"from_bot": previous, "to_bot": bot.bot_id, "summary": summary},
        )

    def _act(
        self,
        run_id: str,
        state: RunState,
        goal: str,
        observations: tuple[Observation, ...],
        decision: Decision,
        step: int,
    ) -> Observation:
        """Execute a provider or tool action.

        Args:
            run_id: Run identifier.
            state: Current state.
            goal: User goal.
            observations: Current observations.
            decision: Selected decision.
            step: Zero-based loop step; tool provenance and guardrail events use one-based numbering.

        Returns:
            New observation produced by the action.

        Raises:
            _TripwireError: If a tool-result guardrail blocked the tool's result (nothing was written yet).
            _ModelCallHaltedError: If a usage limit or a cancellation stopped the call before its next provider.
            _ModelCallFailedError: If no provider answered.
        """

        requested = self.event_log.append(run_id, state, EventType.ACTION_REQUESTED, decision.to_dict())
        if decision.action == "call_llm":
            request = ModelRequest(goal=goal, observations=observations, tools=self._visible_tool_specs())
            if self._contract is not None:
                request = replace(request, output_schema=self._contract.schema.value, max_output_chars=MAX_ANSWER_CHARS)
            output, answered = self._call_model(run_id, state, request, step=step)
            self._record_usage(run_id, state, output)
            observation = output.to_observation()
            self.event_log.append(
                run_id,
                state,
                EventType.ACTION_RESULT,
                {"kind": "llm", "output": output.text, "metadata": output.raw, **answered},
            )
            return observation

        if decision.action == "call_tool":
            return self._execute_tool(run_id, state, decision, step=step, requested_seq=requested.seq)

        raise ValueError(f"unsupported action for _act: {decision.action}")

    def _fallback_names(self) -> list[str]:
        """Return the names of the fallback providers, in order."""

        return [item.provider_name for item in self.fallback_providers]

    def _call_model(
        self, run_id: str, state: RunState, request: ModelRequest, *, step: int
    ) -> tuple[ModelOutput, dict[str, Any]]:
        """Send a request to the provider, and after a retryable failure to each fallback provider in turn.

        Args:
            run_id: Run identifier.
            state: Current state.
            request: The model request; every provider gets the same one.
            step: Zero-based loop step.

        Returns:
            The first answer, and the ``provider`` and ``attempt`` its ``action_result`` records (empty for
            a run without fallback providers).

        Raises:
            _ModelCallHaltedError: If a usage limit or a cancellation applies before the next attempt.
            _ModelCallFailedError: If a provider failed with a failure that is not retryable, or the last
                provider failed.
        """

        providers = (self.provider, *self.fallback_providers)
        failed: list[FailedAttempt] = []
        for attempt, provider in enumerate(providers, start=1):
            if failed:
                if self.safety_policy.is_cancelled():
                    raise _ModelCallHaltedError(None)
                breach = self.safety_policy.usage_limits.check(self._usage, BEFORE_CALL)
                if breach is not None:
                    raise _ModelCallHaltedError(breach)
            try:
                output = provider.complete(request, timeout_seconds=self.safety_policy.timeout_seconds)
            except CALL_ERRORS as error:
                failure = classify_error(error)
                following = providers[attempt].provider_name if failure.retryable and attempt < len(providers) else None
                entries = self._failed_attempt_entries(state, provider, error, failure, step, attempt, following)
                failed.append(FailedAttempt.from_error(provider.provider_name, failure, error))
                if following is None:
                    # Written together with the end of the run, so a crash never leaves a failure that must
                    # stop the run in a run that can be resumed.
                    reason = failure_reason(failed, has_fallbacks=bool(self.fallback_providers))
                    raise _ModelCallFailedError(reason, entries, failed[-1]) from error
                self.event_log.append_guarded(run_id, entries)
                continue
            return output, ({"provider": provider.provider_name, "attempt": attempt} if self.fallback_providers else {})
        raise AssertionError("unreachable: the last failed attempt raises")

    def _failed_attempt_entries(
        self,
        state: RunState,
        provider: LLMAdapter,
        error: Exception,
        failure: CallFailure,
        step: int,
        attempt: int,
        next_provider: str | None,
    ) -> list[tuple[RunState, EventType, dict[str, Any]]]:
        """Count a failed model call and return the events that record it, without its message.

        A call whose provider reported usage gets its ``llm_usage`` event. A run with fallback providers
        also records the ``llm_attempt_failed`` event. The caller writes them in one transaction, so a process
        that dies here never leaves the attempt counted twice or half recorded.
        """

        entries: list[tuple[RunState, EventType, dict[str, Any]]] = []
        model = getattr(provider, "model", None)
        billed = isinstance(error, BilledCallError)
        if isinstance(error, BilledCallError):
            output = ModelOutput(
                provider=provider.provider_name,
                text="",
                usage=error.usage,
                model=error.model,
                cost_usd=error.cost_usd,
            )
            entries.append((state, EventType.LLM_USAGE, self._count_usage(output)))
            model = error.model or model
        if self.fallback_providers:
            if not billed:
                self._usage = self._usage.add_failed_request()
            self.failed_attempts.append(FailedAttempt(provider.provider_name, failure))
            payload = {
                "step": step + 1,
                "attempt": attempt,
                "bot": self.active_bot_id,
                "provider": provider.provider_name,
                "model": model if isinstance(model, str) else None,
                "error_class": failure.error_class,
                "status": failure.status,
                "retryable": failure.retryable,
                "usage_reported": billed,
                "next_provider": next_provider,
                "totals": self._usage.to_dict(),
            }
            entries.append((state, EventType.LLM_ATTEMPT_FAILED, payload))
        return entries

    def _record_usage(self, run_id: str, state: RunState, output: ModelOutput) -> None:
        """Record an ``llm_usage`` event for one answered model call (see :meth:`_count_usage`)."""

        self.event_log.append(run_id, state, EventType.LLM_USAGE, self._count_usage(output))

    def _count_usage(self, output: ModelOutput) -> dict[str, Any]:
        """Price one model call, add it to the running totals, and return its ``llm_usage`` payload.

        Args:
            output: The provider's output, with the usage it reported.
        """

        # The UTC day whose prices applied; payloads hold no wall-clock time, so logs stay deterministic.
        priced_on = _utc_now().date()
        cost = price_call(
            output.usage,
            model=output.model,
            provider_cost=output.cost_usd,
            table=self.price_table,
            on=priced_on,
        )
        self._usage = self._usage.add(output.usage, cost.usd)
        return {
            "bot": self.active_bot_id,
            "provider": output.provider,
            "model": output.model,
            "usage": output.usage.to_dict() if output.usage is not None else None,
            "cost": cost.to_dict(),
            "priced_at": priced_on.isoformat(),
            "totals": self._usage.to_dict(),
        }

    def _stop_for_usage(
        self,
        run_id: str,
        state_machine: RunStateMachine,
        goal: str,
        observations: tuple[Observation, ...],
        steps: int,
        breach: LimitBreach,
    ) -> RunResult:
        """Stop the run at a usage limit: record the breach and checkpoint, so ``resume`` continues.

        The transition, the ``usage_limit_exceeded`` event, and the checkpoint are one transaction, so
        a process that dies while stopping leaves none of them: ``resume`` then continues from the
        previous checkpoint, where the before-call check stops the run again.

        Args:
            run_id: Run identifier.
            state_machine: Run state machine (``deciding`` before a call, ``acting`` after one).
            goal: User goal.
            observations: Observations to resume with (they include the output of a call that
                exceeded the limit, so it is never repeated).
            steps: Steps completed.
            breach: The limit that was breached.

        Returns:
            Result in state ``usage_limit_exceeded``.
        """

        previous, current = state_machine.transition_to(RunState.USAGE_LIMIT_EXCEEDED)
        step = steps + 1 if breach.phase == BEFORE_CALL else steps
        payload = breach.to_dict() | {
            "step": step,
            "limits": self.safety_policy.usage_limits.to_dict(),
            "totals": self._usage.to_dict(),
        }
        checkpoint = CheckpointSnapshot(
            run_id=run_id,
            goal=goal,
            step=steps,
            state=current,
            observations=observations,
            active_bot_id=self.active_bot_id,
            require_approval=tuple(sorted(self.safety_policy.require_approval)),
            usage_limits=self.safety_policy.usage_limits,
        )
        self.event_log.append_guarded(
            run_id,
            [
                (current, EventType.STATE_TRANSITION, {"from": previous.value, "to": current.value}),
                (current, EventType.USAGE_LIMIT_EXCEEDED, payload),
                (current, EventType.CHECKPOINT, checkpoint.to_payload()),
            ],
        )
        return RunResult(
            run_id=run_id,
            state=state_machine.state,
            answer=f"stopped: {breach.message}",
            steps=steps,
            usage=self._usage,
            usage_limit=breach,
        )

    def _tool_for(self, decision: Decision) -> ToolAdapter:
        """Return the registered, allowlisted tool a ``call_tool`` decision targets.

        Raises:
            SafetyError: If the tool is not allowlisted.
            ValueError: If the decision has no target or the tool is not registered.
        """

        if decision.target is None:
            raise ValueError("tool decision requires a target")
        self.safety_policy.validate_tool(decision.target)
        tool = self.tools.get(decision.target)
        if tool is None:
            raise ValueError(f"tool is not registered: {decision.target}")
        return tool

    def _execute_tool(
        self,
        run_id: str,
        state: RunState,
        decision: Decision,
        step: int,
        interrupt_id: str | None = None,
        *,
        requested_seq: int | None = None,
    ) -> Observation:
        """Execute a tool call and record its result (tagged with the interrupt it was approved in).

        The tool-result guardrails check the result before it is recorded; their verdict is written in the
        same transaction as the result. A result a guardrail blocked is withheld: the event records only its
        SHA-256 digest and size, and the model never sees it.

        Args:
            run_id: Run identifier.
            state: Current state.
            decision: ``call_tool`` decision.
            step: Zero-based loop step.
            interrupt_id: Interrupt that approved the call, if any.
            requested_seq: Sequence number of the call's ``action_requested`` event.

        Returns:
            Observation of the tool result.

        Raises:
            _TripwireError: If a tool-result guardrail blocked the result (nothing was written yet).
        """

        tool = self._tool_for(decision)
        if isinstance(tool, MemoryTool):
            context = MemoryCallContext(
                run_id=run_id,
                step=step + 1,
                bot=self.active_bot_id,
                event_seq=requested_seq,
            )
            return self._record_memory_call(run_id, state, tool, decision, context, step, interrupt_id)
        if isinstance(tool, SkillTool) and self._skills is not None:
            return self._record_skill_call(run_id, state, tool, self._skills, decision, step, interrupt_id)
        result = tool.execute(ToolInvocation(tool_name=str(decision.target), arguments=decision.payload))
        payload: dict[str, Any] = {
            "kind": "tool",
            "tool": result.tool_name,
            "ok": result.ok,
            "content": result.content,
            "metadata": result.metadata,
        }
        if interrupt_id is not None:
            payload["interrupt_id"] = interrupt_id
        evaluation = self._evaluate(
            TOOL_RESULT,
            run_id,
            step + 1,
            result.content,
            tool=str(decision.target),
            ok=result.ok,
            metadata=result.metadata,
        )
        if evaluation is None:
            self.event_log.append(run_id, state, EventType.ACTION_RESULT, payload)
            return result.to_observation()
        trip = GuardrailTrip.from_evaluation(evaluation)
        if trip is not None:
            # Metadata can hold a second copy of the content (extracted values), so it is withheld too.
            payload["content"] = withheld_content(trip)
            payload["metadata"] = {}
            payload["withheld"] = {
                "guardrail": trip.guardrail,
                "content_sha256": content_digest(result.content),
                "content_chars": len(result.content),
            }
        entries = [
            (state, EventType.ACTION_RESULT, payload),
            (state, EventType.GUARDRAIL_RESULT, evaluation.to_payload()),
        ]
        if trip is not None:
            raise _TripwireError(evaluation, entries)
        self.event_log.append_guarded(run_id, entries)
        return result.to_observation()

    def _record_memory_call(
        self,
        run_id: str,
        state: RunState,
        tool: MemoryTool,
        decision: Decision,
        context: MemoryCallContext,
        step: int,
        interrupt_id: str | None,
    ) -> Observation:
        """Run a memory tool call and record its ``memory_read``/``memory_write`` event with its result.

        Both events are one transaction. A fork's reads come from its source's recorded reads when one
        matches (``self._recorded_reads``); everything else uses the live store.
        """

        outcome = tool.toolkit.call(tool.name, decision.payload, context, recorded=self._recorded_reads)
        result = outcome.result
        payload: dict[str, Any] = {
            "kind": "tool",
            "tool": result.tool_name,
            "ok": result.ok,
            "content": result.content,
            "metadata": result.metadata,
        }
        if interrupt_id is not None:
            payload["interrupt_id"] = interrupt_id
        # The guardrails check everything the memory event persists, not only the text the model sees.
        evaluation = self._evaluate(
            TOOL_RESULT,
            run_id,
            step + 1,
            guarded_text(outcome),
            tool=tool.name,
            ok=result.ok,
            metadata=result.metadata,
        )
        memory_event = outcome.event
        trip = GuardrailTrip.from_evaluation(evaluation) if evaluation is not None else None
        if trip is not None:
            payload["content"] = withheld_content(trip)
            payload["metadata"] = {}
            payload["withheld"] = {
                "guardrail": trip.guardrail,
                "content_sha256": content_digest(result.content),
                "content_chars": len(result.content),
            }
            # The memory event holds the same content (hits, or the stored text): withhold it there too.
            withheld_fields = {"hits", "text", "metadata", "error"}
            memory_event = {name: value for name, value in memory_event.items() if name not in withheld_fields}
            memory_event["withheld"] = dict(payload["withheld"])
        entries = [(state, outcome.event_type, memory_event), (state, EventType.ACTION_RESULT, payload)]
        if evaluation is not None:
            entries.append((state, EventType.GUARDRAIL_RESULT, evaluation.to_payload()))
        if trip is not None and evaluation is not None:
            raise _TripwireError(evaluation, entries)
        self.event_log.append_guarded(run_id, entries)
        return result.to_observation()

    def _record_skill_call(
        self,
        run_id: str,
        state: RunState,
        tool: SkillTool,
        session: SkillSession,
        decision: Decision,
        step: int,
        interrupt_id: str | None,
    ) -> Observation:
        """Run a skill tool call and record its ``skill_load`` event with its result, in one transaction.

        The event holds the exact text the call returned, so a resume or fork never reads it from disk again.
        """

        outcome = session.call(tool.name, decision.payload, bot=self.active_bot_id, step=step + 1)
        result = outcome.result
        payload: dict[str, Any] = {
            "kind": "tool",
            "tool": result.tool_name,
            "ok": result.ok,
            "content": result.content,
            "metadata": result.metadata,
        }
        if interrupt_id is not None:
            payload["interrupt_id"] = interrupt_id
        # The guardrails check everything the skill event persists, the original file included.
        evaluation = GuardrailEvaluation.merge(
            self._evaluate(TOOL_RESULT, run_id, step + 1, text, tool=tool.name, ok=result.ok, metadata=result.metadata)
            for text in outcome.guarded
        )
        skill_event = outcome.event
        trip = GuardrailTrip.from_evaluation(evaluation) if evaluation is not None else None
        if trip is not None:
            payload["content"] = withheld_content(trip)
            payload["metadata"] = {}
            payload["withheld"] = {
                "guardrail": trip.guardrail,
                "content_sha256": content_digest(result.content),
                "content_chars": len(result.content),
            }
            skill_event = withheld_event(skill_event, payload["withheld"])
        entries = [(state, EventType.SKILL_LOAD, skill_event), (state, EventType.ACTION_RESULT, payload)]
        if evaluation is not None:
            entries.append((state, EventType.GUARDRAIL_RESULT, evaluation.to_payload()))
        if trip is not None and evaluation is not None:
            raise _TripwireError(evaluation, entries)
        session.note(self.event_log.append_guarded(run_id, entries)[0])
        return result.to_observation()

    def _visible_tool_specs(self) -> tuple[ToolSpec, ...]:
        """Return advertised tool specs that are registered and currently allowed.

        Returns:
            Tool specs the provider may see for the next model call.
        """

        allowed = self.safety_policy.allowed_tools
        specs = self.tool_specs
        if self._skills is not None:
            # The run's own catalog replaces a spec passed in ``tool_specs`` under the same name.
            others = (spec for spec in specs if spec.name not in SKILL_TOOL_NAMES)
            specs = (*others, *self._skills.specs())
        return tuple(spec for spec in specs if spec.name in allowed and spec.name in self.tools)

    def _transition(
        self,
        run_id: str,
        state_machine: RunStateMachine,
        next_state: RunState,
    ) -> None:
        """Transition and persist state-machine movement.

        Args:
            run_id: Run identifier.
            state_machine: Run state machine.
            next_state: Desired state.
        """

        previous_state, current_state = state_machine.transition_to(next_state)
        self.event_log.append(
            run_id,
            current_state,
            EventType.STATE_TRANSITION,
            {"from": previous_state.value, "to": current_state.value},
        )

    def _check_final_answer(
        self,
        run_id: str,
        state_machine: RunStateMachine,
        goal: str,
        observations: tuple[Observation, ...],
        decision: Decision,
        step: int,
        contract: OutputContract,
    ) -> RunResult | tuple[Observation, ...]:
        """Validate a ``finish`` decision's answer against the run's output contract.

        The run moves to ``validating``. A valid answer is checked by the output guardrails, then
        recorded as a ``final_output`` event and the run succeeds (a ``block`` failure ends the run in
        ``guardrail_tripped`` instead, without a ``final_output``). An invalid one is recorded as an
        ``output_validation_failed`` event, followed by the checkpoint that holds the correction
        observation when a round is left, or by the end of the run in ``output_invalid``. A round needs
        a correction budget and two more steps: the model's corrected answer and the decision that
        checks it.

        Each outcome is written in one transaction with what follows from it, so a crash never
        records a check without its checkpoint or end: a resume either checks the same answer
        again, with nothing counted yet, or continues after the recorded outcome.

        Args:
            run_id: Run identifier.
            state_machine: Run state machine (``deciding``).
            goal: User goal.
            observations: Observations the ``finish`` decision used.
            decision: The ``finish`` decision.
            step: Zero-based loop step.
            contract: Output contract of the run.

        Returns:
            The final result, or the observations of the next round (ending with the correction).
        """

        self._transition(run_id, state_machine, RunState.VALIDATING)
        check = check_output(str(decision.payload.get("answer", "")), contract.schema)
        attempt = self._output_failures + 1
        steps = step + 1
        if check.valid:
            output = FinalOutput(
                value=check.value,
                attempt=attempt,
                source=check.source or "answer",
                output_sha256=sha256_of(check.value),
                output_bytes=check.output_bytes,
                schema_sha256=contract.schema.sha256,
            )
            answer = str(decision.payload.get("answer", ""))
            evaluation = self._evaluate(OUTPUT, run_id, steps, answer, value=check.value)
            checks = []
            if evaluation is not None:
                checks.append((RunState.VALIDATING, EventType.GUARDRAIL_RESULT, evaluation.to_payload()))
            if evaluation is not None and evaluation.outcome == TRIPPED:
                return self._trip(run_id, state_machine, checks, evaluation, steps=steps)
            self._finish_validating(
                run_id,
                state_machine,
                [*checks, (RunState.VALIDATING, EventType.FINAL_OUTPUT, output.to_payload())],
                (RunState.SUCCEEDED, EventType.RUN_COMPLETED, {"answer": answer, "steps": steps}),
            )
            return RunResult(
                run_id=run_id, state=state_machine.state, answer=answer, steps=steps, output=output, usage=self._usage
            )
        self._output_failures = attempt
        rounds_left = attempt <= contract.retries
        steps_left = self.safety_policy.max_steps - steps >= 2
        failure: dict[str, Any] = {
            "attempt": attempt,
            "max_attempts": contract.max_attempts,
            "errors": list(check.errors),
            "schema_sha256": contract.schema.sha256,
            "retry": rounds_left and steps_left,
        }
        if not rounds_left:
            failure["stop"] = "retries_exhausted"
        elif not steps_left:
            failure["stop"] = "step_budget"
        if rounds_left and steps_left:
            correction = Observation(
                source=CORRECTION_SOURCE,
                content=correction_text(check.errors, attempt=attempt, contract=contract),
                metadata={"attempt": attempt, "schema_sha256": contract.schema.sha256},
            )
            next_observations = (*observations, correction)
            checkpoint = CheckpointSnapshot(
                run_id=run_id,
                goal=goal,
                step=steps,
                state=RunState.VALIDATING,
                observations=next_observations,
                active_bot_id=self.active_bot_id,
                require_approval=tuple(sorted(self.safety_policy.require_approval)),
                usage_limits=self.safety_policy.usage_limits,
            )
            self.event_log.append_guarded(
                run_id,
                [
                    (RunState.VALIDATING, EventType.OUTPUT_VALIDATION_FAILED, failure),
                    (RunState.VALIDATING, EventType.CHECKPOINT, checkpoint.to_payload()),
                ],
            )
            return next_observations
        # The reason is exported in traces, so it never quotes the answer; the errors are in the event.
        if not rounds_left:
            count = len(check.errors)
            reason = (
                f"the final answer failed output validation after {attempt} attempt{'' if attempt == 1 else 's'} "
                f"({count} error{'' if count == 1 else 's'} in the last answer)"
            )
        else:
            reason = (
                "the final answer failed output validation and no steps are left for a correction round "
                "(raise --max-steps)"
            )
        self._finish_validating(
            run_id,
            state_machine,
            [(RunState.VALIDATING, EventType.OUTPUT_VALIDATION_FAILED, failure)],
            (RunState.OUTPUT_INVALID, EventType.RUN_FAILED, {"reason": reason, "steps": steps}),
        )
        return RunResult(
            run_id=run_id,
            state=state_machine.state,
            answer=reason,
            steps=steps,
            output_errors=check.errors,
            usage=self._usage,
        )

    def _finish_validating(
        self,
        run_id: str,
        state_machine: RunStateMachine,
        checks: Sequence[tuple[RunState, EventType, dict[str, Any]]],
        end: tuple[RunState, EventType, dict[str, Any]],
    ) -> None:
        """End a run from ``validating`` in one transaction: the checks' events, the transition, the end.

        The state machine moves to the terminal state of ``end`` only after the write succeeded.
        """

        final_state = end[0]
        transition = {"from": state_machine.state.value, "to": final_state.value}
        self.event_log.append_guarded(run_id, [*checks, (final_state, EventType.STATE_TRANSITION, transition), end])
        state_machine.transition_to(final_state)

    def _evaluate(
        self,
        stage: str,
        run_id: str,
        step: int,
        text: str,
        *,
        tool: str | None = None,
        arguments: dict[str, Any] | None = None,
        ok: bool | None = None,
        metadata: dict[str, Any] | None = None,
        value: Any = None,
    ) -> GuardrailEvaluation | None:
        """Run the current run's guardrails for one stage; ``None`` when none applies (nothing to record)."""

        if not self._guardrails:
            return None
        context = GuardrailContext(
            stage=stage,
            text=text,
            run_id=run_id,
            step=step,
            tool=tool,
            arguments=dict(arguments or {}),
            ok=ok,
            metadata=dict(metadata or {}),
            value=value,
            bot=self.active_bot_id,
        )
        return self._guardrails.evaluate(context)

    def _check_input(self, run_id: str, state_machine: RunStateMachine, goal: str, *, step: int) -> RunResult | None:
        """Check the goal of a run (or fork) before its first step; return the result when a tripwire stopped it."""

        evaluation = self._evaluate(INPUT, run_id, step, goal)
        if evaluation is None:
            return None
        entry = (state_machine.state, EventType.GUARDRAIL_RESULT, evaluation.to_payload())
        if evaluation.outcome == TRIPPED:
            return self._trip(run_id, state_machine, [entry], evaluation, steps=step)
        self.event_log.append(*(run_id, *entry))
        return None

    def _check_tool_call(
        self,
        run_id: str,
        state_machine: RunStateMachine,
        goal: str,
        observations: tuple[Observation, ...],
        decision: Decision,
        step: int,
    ) -> RunResult | tuple[Observation, ...] | None:
        """Check a ``call_tool`` decision before it is approved or run.

        Returns:
            The result when a tripwire stopped the run; the next step's observations (ending with the
            refusal) when a guardrail rejected the call, written with the checkpoint that closes this
            step in one transaction; ``None`` when the call may go ahead.
        """

        evaluation = self._evaluate(
            TOOL_CALL,
            run_id,
            step + 1,
            argument_text(decision.payload),
            tool=decision.target,
            arguments=decision.payload,
        )
        if evaluation is None:
            return None
        entry = (state_machine.state, EventType.GUARDRAIL_RESULT, evaluation.to_payload())
        if evaluation.outcome == TRIPPED:
            return self._trip(run_id, state_machine, [entry], evaluation, steps=step + 1)
        if evaluation.outcome == REJECTED:
            next_observations = (*observations, guardrail_refusal(evaluation))
            checkpoint = CheckpointSnapshot(
                run_id=run_id,
                goal=goal,
                step=step + 1,
                state=state_machine.state,
                observations=next_observations,
                active_bot_id=self.active_bot_id,
                require_approval=tuple(sorted(self.safety_policy.require_approval)),
                usage_limits=self.safety_policy.usage_limits,
            )
            self.event_log.append_guarded(
                run_id, [entry, (state_machine.state, EventType.CHECKPOINT, checkpoint.to_payload())]
            )
            return next_observations
        self.event_log.append(*(run_id, *entry))
        return None

    def _check_output(self, run_id: str, state_machine: RunStateMachine, answer: str, steps: int) -> RunResult | None:
        """Check the final answer of a run without an output schema; return the result when a tripwire stopped it."""

        evaluation = self._evaluate(OUTPUT, run_id, steps, answer)
        if evaluation is None:
            return None
        entry = (state_machine.state, EventType.GUARDRAIL_RESULT, evaluation.to_payload())
        if evaluation.outcome == TRIPPED:
            return self._trip(run_id, state_machine, [entry], evaluation, steps=steps)
        self.event_log.append(*(run_id, *entry))
        return None

    def _trip(
        self,
        run_id: str,
        state_machine: RunStateMachine,
        entries: Sequence[tuple[RunState, EventType, dict[str, Any]]],
        evaluation: GuardrailEvaluation,
        *,
        steps: int,
        guard: Callable[[list[EventRecord]], None] | None = None,
    ) -> RunResult:
        """Stop the run at a guardrail tripwire.

        ``entries`` (the check, and a withheld tool result), the transition to ``guardrail_tripped``, and the
        ``run_failed`` event are one transaction, so a crash never records a trip without the end of the run
        (or the reverse). The state machine moves only after the write succeeded.

        Returns:
            Result in state ``guardrail_tripped`` with the tripwire.
        """

        trip = GuardrailTrip.from_evaluation(evaluation)
        if trip is None:
            raise ValueError(f"the {evaluation.stage} guardrail evaluation did not trip")
        # Validate the transition before writing anything.
        previous, current = RunStateMachine(state_machine.state).transition_to(RunState.GUARDRAIL_TRIPPED)
        # The reason is exported in traces, so it names the guardrail but not its check's reason.
        end = {"reason": trip.summary, "steps": steps, "guardrail": trip.to_dict()}
        self.event_log.append_guarded(
            run_id,
            [
                *entries,
                (current, EventType.STATE_TRANSITION, {"from": previous.value, "to": current.value}),
                (current, EventType.RUN_FAILED, end),
            ],
            guard,
        )
        state_machine.transition_to(RunState.GUARDRAIL_TRIPPED)
        return RunResult(
            run_id=run_id,
            state=state_machine.state,
            answer=trip.summary,
            steps=steps,
            usage=self._usage,
            guardrail=trip,
        )

    def _succeed(
        self,
        run_id: str,
        state_machine: RunStateMachine,
        steps: int,
        decision: Decision,
    ) -> RunResult:
        """Mark a run as succeeded.

        Args:
            run_id: Run identifier.
            state_machine: Run state machine.
            steps: Step count.
            decision: Finish decision.

        Returns:
            Successful run result.
        """

        self._transition(run_id, state_machine, RunState.SUCCEEDED)
        answer = str(decision.payload.get("answer", ""))
        self.event_log.append(
            run_id,
            state_machine.state,
            EventType.RUN_COMPLETED,
            {"answer": answer, "steps": steps},
        )
        return RunResult(run_id=run_id, state=state_machine.state, answer=answer, steps=steps, usage=self._usage)

    def _cancel(
        self,
        run_id: str,
        state_machine: RunStateMachine,
        steps: int,
        reason: str,
    ) -> RunResult:
        """Mark a run as cancelled.

        Args:
            run_id: Run identifier.
            state_machine: Run state machine.
            steps: Step count.
            reason: Cancellation reason.

        Returns:
            Cancelled run result.
        """

        self._transition(run_id, state_machine, RunState.CANCELLED)
        self.event_log.append(
            run_id,
            state_machine.state,
            EventType.RUN_CANCELLED,
            {"reason": reason, "steps": steps},
        )
        return RunResult(run_id=run_id, state=state_machine.state, answer=reason, steps=steps, usage=self._usage)

    def _fail(
        self,
        run_id: str,
        state_machine: RunStateMachine,
        steps: int,
        reason: str,
        *,
        entries: Sequence[tuple[RunState, EventType, dict[str, Any]]] = (),
        details: Mapping[str, Any] | None = None,
    ) -> RunResult:
        """Mark a run as failed.

        Args:
            run_id: Run identifier.
            state_machine: Run state machine.
            steps: Step count.
            reason: Failure reason. It is recorded and exported, so it must not hold a provider's own text.
            details: Further fields of the ``run_failed`` event.
            entries: Events that must not be recorded without the end of the run: they, the transition, and
                the ``run_failed`` event are one transaction.

        Returns:
            Failed run result.
        """

        end = {"reason": reason, "steps": steps, **(details or {})}
        if entries:
            previous, current = RunStateMachine(state_machine.state).transition_to(RunState.FAILED)
            transition = {"from": previous.value, "to": current.value}
            self.event_log.append_guarded(
                run_id,
                [*entries, (current, EventType.STATE_TRANSITION, transition), (current, EventType.RUN_FAILED, end)],
            )
            state_machine.transition_to(RunState.FAILED)
            return RunResult(run_id=run_id, state=state_machine.state, answer=reason, steps=steps, usage=self._usage)
        if not state_machine.is_terminal():
            self._transition(run_id, state_machine, RunState.FAILED)
        self.event_log.append(
            run_id,
            state_machine.state,
            EventType.RUN_FAILED,
            end,
        )
        return RunResult(run_id=run_id, state=state_machine.state, answer=reason, steps=steps, usage=self._usage)


def fork_usage(plan: ForkPlan, configured: UsageLimits, *, reset: bool = False) -> tuple[UsageTotals, UsageLimits]:
    """Return the usage totals a fork starts from and the usage limits it runs with.

    Args:
        plan: The fork plan.
        configured: Limits set for the fork; each replaces the one recorded at the fork point.
        reset: Drop the recorded limits, so only ``configured`` applies.

    Returns:
        The totals of the inherited ``llm_usage`` events and the effective limits.
    """

    recorded = UsageLimits() if reset else UsageLimits.from_dict(plan.point.event.payload.get("usage_limits"))
    return UsageTotals.from_events(plan.point.prefix), recorded.override(configured)


def _stop_phase(events: Sequence[EventRecord]) -> str:
    """Return the phase (``before_call`` or ``after_call``) of the run's latest usage-limit stop."""

    for event in reversed(events):
        if event.event_type == EventType.USAGE_LIMIT_EXCEEDED.value:
            return AFTER_CALL if event.payload.get("phase") == AFTER_CALL else BEFORE_CALL
    return BEFORE_CALL


def _utc_now() -> datetime:
    """Return the current UTC time; its date selects effective-dated prices (``priced_at``)."""

    return datetime.now(timezone.utc)


def _rationale(value: Any) -> RationaleTrace:
    """Rebuild the rationale trace an ``interrupt`` event recorded for the paused decision."""

    payload = value if isinstance(value, dict) else {}
    used = payload.get("observations_used")
    rejected = payload.get("rejected_actions")
    return RationaleTrace(
        rule_id=str(payload.get("rule_id", "")),
        observations_used=tuple(str(item) for item in used) if isinstance(used, list) else (),
        rejected_actions=tuple(str(item) for item in rejected) if isinstance(rejected, list) else (),
        explanation=str(payload.get("explanation", "")),
    )


def build_default_tools(root: Path) -> dict[str, ToolAdapter]:
    """Build default allowlisted tools.

    Args:
        root: Root directory for read-only file access.

    Returns:
        Tool registry.
    """

    from multi_bot_agentic.tools.base32_encode import Base32EncodeTool
    from multi_bot_agentic.tools.base58 import Base58Tool
    from multi_bot_agentic.tools.base64_codec import Base64Tool
    from multi_bot_agentic.tools.base85 import Base85Tool
    from multi_bot_agentic.tools.braille import BrailleTool
    from multi_bot_agentic.tools.caesar_cipher import CaesarCipherTool
    from multi_bot_agentic.tools.calculator import CalculatorTool
    from multi_bot_agentic.tools.checklist import ChecklistTool
    from multi_bot_agentic.tools.content_type_sniff import ContentTypeSniffTool
    from multi_bot_agentic.tools.crc32 import Crc32Tool
    from multi_bot_agentic.tools.cron_next import CronNextTool
    from multi_bot_agentic.tools.csv_diff import CsvDiffTool
    from multi_bot_agentic.tools.csv_fillna import CsvFillnaTool
    from multi_bot_agentic.tools.csv_filter import CsvFilterTool
    from multi_bot_agentic.tools.csv_groupby import CsvGroupbyTool
    from multi_bot_agentic.tools.csv_join import CsvJoinTool
    from multi_bot_agentic.tools.csv_melt import CsvMeltTool
    from multi_bot_agentic.tools.csv_parse import CsvParseTool
    from multi_bot_agentic.tools.csv_pivot import CsvPivotTool
    from multi_bot_agentic.tools.csv_select_columns import CsvSelectColumnsTool
    from multi_bot_agentic.tools.csv_sort import CsvSortTool
    from multi_bot_agentic.tools.csv_stack import CsvStackTool
    from multi_bot_agentic.tools.csv_to_json import CsvToJsonTool
    from multi_bot_agentic.tools.csv_transpose import CsvTransposeTool
    from multi_bot_agentic.tools.csv_tsv import CsvTsvTool
    from multi_bot_agentic.tools.csv_unique import CsvUniqueTool
    from multi_bot_agentic.tools.csv_window import CsvWindowTool
    from multi_bot_agentic.tools.datetime_normalize import DateTimeTool
    from multi_bot_agentic.tools.diff_text import DiffTool
    from multi_bot_agentic.tools.duration_parse import DurationTool
    from multi_bot_agentic.tools.echo import EchoTool
    from multi_bot_agentic.tools.filesystem_readonly import ReadOnlyFileTool
    from multi_bot_agentic.tools.geohash import GeohashTool
    from multi_bot_agentic.tools.hashing import HashTool
    from multi_bot_agentic.tools.hex_encode import HexEncodeTool
    from multi_bot_agentic.tools.hmac_sign import HmacSignTool
    from multi_bot_agentic.tools.html_attr_extract import HtmlAttrExtractTool
    from multi_bot_agentic.tools.html_entities import HtmlEntitiesTool
    from multi_bot_agentic.tools.html_links_extract import HtmlLinksExtractTool
    from multi_bot_agentic.tools.html_markdown import HtmlMarkdownTool
    from multi_bot_agentic.tools.html_strip import HtmlStripTool
    from multi_bot_agentic.tools.html_table import HtmlTableTool
    from multi_bot_agentic.tools.html_table_csv import HtmlTableCsvTool
    from multi_bot_agentic.tools.iban_check import IbanCheckTool
    from multi_bot_agentic.tools.ics_parse import IcsParseTool
    from multi_bot_agentic.tools.ini_parse import IniParseTool
    from multi_bot_agentic.tools.isbn13 import Isbn13Tool
    from multi_bot_agentic.tools.jaro_winkler import JaroWinklerTool
    from multi_bot_agentic.tools.json_diff_paths import JsonDiffPathsTool
    from multi_bot_agentic.tools.json_flatten import JsonFlattenTool
    from multi_bot_agentic.tools.json_format import JsonFormatTool
    from multi_bot_agentic.tools.json_merge_patch import JsonMergePatchTool
    from multi_bot_agentic.tools.json_patch_apply import JsonPatchApplyTool
    from multi_bot_agentic.tools.json_path import JsonPathTool
    from multi_bot_agentic.tools.json_pointer import JsonPointerTool
    from multi_bot_agentic.tools.json_query import JsonQueryTool
    from multi_bot_agentic.tools.json_unflatten import JsonUnflattenTool
    from multi_bot_agentic.tools.jsonl_parse import JsonlParseTool
    from multi_bot_agentic.tools.jwt_decode import JwtDecodeTool
    from multi_bot_agentic.tools.jwt_encode import JwtEncodeTool
    from multi_bot_agentic.tools.levenshtein import LevenshteinTool
    from multi_bot_agentic.tools.line_number import LineNumberTool
    from multi_bot_agentic.tools.luhn import LuhnTool
    from multi_bot_agentic.tools.markdown_table import MarkdownTableTool
    from multi_bot_agentic.tools.markdown_toc import MarkdownTocTool
    from multi_bot_agentic.tools.metaphone import MetaphoneTool
    from multi_bot_agentic.tools.mime_attachment_cid_map import MimeAttachmentCidMapTool
    from multi_bot_agentic.tools.mime_attachment_ctypes import MimeAttachmentCtypesTool
    from multi_bot_agentic.tools.mime_attachment_disposition import MimeAttachmentDispositionTool
    from multi_bot_agentic.tools.mime_attachment_encoding import MimeAttachmentEncodingTool
    from multi_bot_agentic.tools.mime_attachment_filenames_unique import MimeAttachmentFilenamesUniqueTool
    from multi_bot_agentic.tools.mime_attachment_names import MimeAttachmentNamesTool
    from multi_bot_agentic.tools.mime_attachment_sizes import MimeAttachmentSizesTool
    from multi_bot_agentic.tools.mime_multipart import MimeMultipartTool
    from multi_bot_agentic.tools.mime_multipart_flatten import MimeMultipartFlattenTool
    from multi_bot_agentic.tools.mime_part_headers import MimePartHeadersTool
    from multi_bot_agentic.tools.morse import MorseTool
    from multi_bot_agentic.tools.nato_phonetic import NatoPhoneticTool
    from multi_bot_agentic.tools.pluralize import PluralizeTool
    from multi_bot_agentic.tools.punycode import PunycodeTool
    from multi_bot_agentic.tools.redaction import RedactionTool
    from multi_bot_agentic.tools.regex_extract import RegexExtractTool
    from multi_bot_agentic.tools.regex_replace import RegexReplaceTool
    from multi_bot_agentic.tools.roman_numeral import RomanNumeralTool
    from multi_bot_agentic.tools.rot13 import Rot13Tool
    from multi_bot_agentic.tools.semver_compare import SemverCompareTool
    from multi_bot_agentic.tools.slugify import SlugifyTool
    from multi_bot_agentic.tools.soundex import SoundexTool
    from multi_bot_agentic.tools.spreadsheet_slice import SpreadsheetSliceTool
    from multi_bot_agentic.tools.template_render import TemplateRenderTool
    from multi_bot_agentic.tools.text_case import TextCaseTool
    from multi_bot_agentic.tools.text_center_lines import TextCenterLinesTool
    from multi_bot_agentic.tools.text_collapse_blank import TextCollapseBlankTool
    from multi_bot_agentic.tools.text_dedent import TextDedentTool
    from multi_bot_agentic.tools.text_indent import TextIndentTool
    from multi_bot_agentic.tools.text_justify_lines import TextJustifyLinesTool
    from multi_bot_agentic.tools.text_margin_lines import TextMarginLinesTool
    from multi_bot_agentic.tools.text_outdent import TextOutdentTool
    from multi_bot_agentic.tools.text_pad_lines import TextPadLinesTool
    from multi_bot_agentic.tools.text_slug_lines import TextSlugLinesTool
    from multi_bot_agentic.tools.text_sort_lines import TextSortLinesTool
    from multi_bot_agentic.tools.text_squeeze_ws import TextSqueezeWsTool
    from multi_bot_agentic.tools.text_title_lines import TextTitleLinesTool
    from multi_bot_agentic.tools.text_truncate import TextTruncateTool
    from multi_bot_agentic.tools.text_unique_lines import TextUniqueLinesTool
    from multi_bot_agentic.tools.text_wrap import TextWrapTool
    from multi_bot_agentic.tools.toml_format import TomlFormatTool
    from multi_bot_agentic.tools.toml_json import TomlJsonTool
    from multi_bot_agentic.tools.tsv_format import TsvFormatTool
    from multi_bot_agentic.tools.ulid import UlidTool
    from multi_bot_agentic.tools.unicode_normalize import UnicodeNormalizeTool
    from multi_bot_agentic.tools.url_encode import UrlEncodeTool
    from multi_bot_agentic.tools.url_normalize import UrlNormalizeTool
    from multi_bot_agentic.tools.url_parse import UrlParseTool
    from multi_bot_agentic.tools.uuid4 import Uuid4Tool
    from multi_bot_agentic.tools.uuid5 import Uuid5Tool
    from multi_bot_agentic.tools.uuid_nil import UuidNilTool
    from multi_bot_agentic.tools.xml_escape import XmlEscapeTool
    from multi_bot_agentic.tools.xml_parse import XmlParseTool
    from multi_bot_agentic.tools.yaml_format import YamlFormatTool
    from multi_bot_agentic.tools.yaml_to_json import YamlToJsonTool
    from multi_bot_agentic.tools.zip_list import ZipListTool

    return {
        "base32_encode": Base32EncodeTool(),
        "base58": Base58Tool(),
        "base64": Base64Tool(),
        "base85": Base85Tool(),
        "braille": BrailleTool(),
        "caesar_cipher": CaesarCipherTool(),
        "calculator": CalculatorTool(),
        "checklist": ChecklistTool(),
        "content_type_sniff": ContentTypeSniffTool(),
        "crc32": Crc32Tool(),
        "cron_next": CronNextTool(),
        "csv": CsvParseTool(),
        "csv_diff": CsvDiffTool(),
        "csv_fillna": CsvFillnaTool(),
        "csv_filter": CsvFilterTool(),
        "csv_groupby": CsvGroupbyTool(),
        "csv_join": CsvJoinTool(),
        "csv_melt": CsvMeltTool(),
        "csv_pivot": CsvPivotTool(),
        "csv_select_columns": CsvSelectColumnsTool(),
        "csv_sort": CsvSortTool(),
        "csv_stack": CsvStackTool(),
        "csv_to_json": CsvToJsonTool(),
        "csv_transpose": CsvTransposeTool(),
        "csv_tsv": CsvTsvTool(),
        "csv_unique": CsvUniqueTool(),
        "csv_window": CsvWindowTool(),
        "datetime": DateTimeTool(),
        "diff": DiffTool(),
        "duration": DurationTool(),
        "echo": EchoTool(),
        "geohash": GeohashTool(),
        "hash": HashTool(),
        "hex_encode": HexEncodeTool(),
        "hmac_sign": HmacSignTool(),
        "html_attr_extract": HtmlAttrExtractTool(),
        "html_entities": HtmlEntitiesTool(),
        "html_links_extract": HtmlLinksExtractTool(),
        "html_markdown": HtmlMarkdownTool(),
        "html_strip": HtmlStripTool(),
        "html_table": HtmlTableTool(),
        "html_table_csv": HtmlTableCsvTool(),
        "iban_check": IbanCheckTool(),
        "ics_parse": IcsParseTool(),
        "ini_parse": IniParseTool(),
        "isbn13": Isbn13Tool(),
        "jaro_winkler": JaroWinklerTool(),
        "json_diff_paths": JsonDiffPathsTool(),
        "json_flatten": JsonFlattenTool(),
        "json_format": JsonFormatTool(),
        "json_merge_patch": JsonMergePatchTool(),
        "json_patch_apply": JsonPatchApplyTool(),
        "json_path": JsonPathTool(),
        "json_pointer": JsonPointerTool(),
        "json_query": JsonQueryTool(),
        "json_unflatten": JsonUnflattenTool(),
        "jsonl_parse": JsonlParseTool(),
        "jwt_decode": JwtDecodeTool(),
        "jwt_encode": JwtEncodeTool(),
        "levenshtein": LevenshteinTool(),
        "line_number": LineNumberTool(),
        "luhn": LuhnTool(),
        "markdown_table": MarkdownTableTool(),
        "markdown_toc": MarkdownTocTool(),
        "metaphone": MetaphoneTool(),
        "mime_attachment_cid_map": MimeAttachmentCidMapTool(),
        "mime_attachment_ctypes": MimeAttachmentCtypesTool(),
        "mime_attachment_disposition": MimeAttachmentDispositionTool(),
        "mime_attachment_encoding": MimeAttachmentEncodingTool(),
        "mime_attachment_filenames_unique": MimeAttachmentFilenamesUniqueTool(),
        "mime_attachment_names": MimeAttachmentNamesTool(),
        "mime_attachment_sizes": MimeAttachmentSizesTool(),
        "mime_multipart": MimeMultipartTool(),
        "mime_multipart_flatten": MimeMultipartFlattenTool(),
        "mime_part_headers": MimePartHeadersTool(),
        "morse": MorseTool(),
        "nato_phonetic": NatoPhoneticTool(),
        "pluralize": PluralizeTool(),
        "punycode": PunycodeTool(),
        "readonly_file": ReadOnlyFileTool(root=root),
        "redact": RedactionTool(),
        "regex": RegexExtractTool(),
        "regex_replace": RegexReplaceTool(),
        "roman_numeral": RomanNumeralTool(),
        "rot13": Rot13Tool(),
        "semver_compare": SemverCompareTool(),
        "slugify": SlugifyTool(),
        "soundex": SoundexTool(),
        "spreadsheet_slice": SpreadsheetSliceTool(),
        "template_render": TemplateRenderTool(),
        "text_case": TextCaseTool(),
        "text_center_lines": TextCenterLinesTool(),
        "text_collapse_blank": TextCollapseBlankTool(),
        "text_dedent": TextDedentTool(),
        "text_indent": TextIndentTool(),
        "text_justify_lines": TextJustifyLinesTool(),
        "text_margin_lines": TextMarginLinesTool(),
        "text_outdent": TextOutdentTool(),
        "text_pad_lines": TextPadLinesTool(),
        "text_slug_lines": TextSlugLinesTool(),
        "text_sort_lines": TextSortLinesTool(),
        "text_squeeze_ws": TextSqueezeWsTool(),
        "text_title_lines": TextTitleLinesTool(),
        "text_unique_lines": TextUniqueLinesTool(),
        "text_wrap": TextWrapTool(),
        "toml_format": TomlFormatTool(),
        "toml_json": TomlJsonTool(),
        "truncate": TextTruncateTool(),
        "tsv_format": TsvFormatTool(),
        "ulid": UlidTool(),
        "unicode_normalize": UnicodeNormalizeTool(),
        "url_encode": UrlEncodeTool(),
        "url_normalize": UrlNormalizeTool(),
        "url_parse": UrlParseTool(),
        "uuid4": Uuid4Tool(),
        "uuid5": Uuid5Tool(),
        "uuid_nil": UuidNilTool(),
        "xml_escape": XmlEscapeTool(),
        "xml_parse": XmlParseTool(),
        "yaml_format": YamlFormatTool(),
        "yaml_to_json": YamlToJsonTool(),
        "zip_list": ZipListTool(),
    }
