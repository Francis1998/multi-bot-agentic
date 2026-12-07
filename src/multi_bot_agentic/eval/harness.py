"""Offline golden-path evaluation harness for Observe-Decide-Act runs.

Compares tool sequences, DONE answers, and structured outputs (``output_schema`` /
``expected_output``) against fixtures using Fake / scripted LLM adapters, and can assert a token and
cost budget per scenario (``max_total_tokens`` / ``max_cost_usd``) and the guardrail checks that should
fail (``guardrails`` / ``expected_guardrails``). Intentionally local and deterministic — not a hosted
LangSmith / CrewAI evaluation cloud.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

from multi_bot_agentic.event_log import SQLiteEventLog
from multi_bot_agentic.guardrails import (
    BLOCK,
    REJECT_CALL,
    STAGES,
    WARN,
    GuardrailConfigError,
    GuardrailSet,
    evaluations,
)
from multi_bot_agentic.llm.fake import FAKE_MODEL, FakeLLMAdapter
from multi_bot_agentic.models import EventType, ModelOutput, ModelRequest
from multi_bot_agentic.runner import AgentRunner, build_default_tools
from multi_bot_agentic.safety import SafetyPolicy
from multi_bot_agentic.structured_output import (
    DEFAULT_OUTPUT_RETRIES,
    MAX_OUTPUT_RETRIES,
    OutputContract,
    OutputExtractionError,
    OutputSchema,
    extract_json,
    json_key,
)
from multi_bot_agentic.usage import UsageTotals, estimate_usage

OUTPUT_MATCHES = ("exact", "subset")
# Outcome of a failed guardrail check, by its action.
GUARDRAIL_OUTCOMES = {BLOCK: "tripped", REJECT_CALL: "rejected", WARN: "warned"}


@dataclass(frozen=True)
class ExpectedGuardrail:
    """A guardrail check a scenario expects to fail.

    Attributes:
        guardrail: Guardrail name.
        stage: Stage it fails at.
        outcome: ``warned``, ``rejected``, or ``tripped`` (the outcome of its action).
    """

    guardrail: str
    stage: str
    outcome: str

    def to_dict(self) -> dict[str, str]:
        """Return a JSON-serializable representation."""

        return {"guardrail": self.guardrail, "stage": self.stage, "outcome": self.outcome}


@dataclass(frozen=True)
class ExpectedOutput:
    """The JSON output a scenario expects.

    Attributes:
        value: Expected JSON value.
        match: ``exact`` (JSON equality: ``1`` equals ``1.0``, key order is ignored) or ``subset``
            (every expected object key must be present with a matching value, arrays must have the
            same length and match item by item, other values must be equal).
    """

    value: Any
    match: str = "exact"


@dataclass(frozen=True)
class EvalScenario:
    """One golden-path evaluation scenario.

    Attributes:
        scenario_id: Stable fixture identifier.
        goal: User goal passed to the runner.
        scripted_responses: Ordered Fake-LLM outputs (`TOOL:` / `DONE:`).
        expected_tools: Every tool the run is expected to call, in order; any other call fails the scenario.
        expected_answer_contains: Optional substring that must appear in DONE answer.
        expected_answer: Optional exact DONE answer.
        max_steps: Step budget for the scenario.
        output_schema: Optional output schema; the run must end with an output that validates.
        output_retries: Correction rounds of the run when ``output_schema`` is set.
        expected_output: Optional expected JSON output (read from the answer when there is no schema).
        max_total_tokens: Optional budget: the run's total tokens must not exceed it.
        max_cost_usd: Optional budget: the run's cost must be known and not exceed it.
        model: Model id the offline usage is priced as (default ``fake``, which costs nothing).
        guardrails: Guardrails the run checks (inline ``{"guardrails": [...]}`` or a file path).
        expected_guardrails: Every guardrail check expected to fail, in order; ``None`` asserts nothing
            (then a run a guardrail stopped still fails the scenario). A ``tripped`` entry means the run
            must end in ``guardrail_tripped`` instead of ``succeeded``.
    """

    scenario_id: str
    goal: str
    scripted_responses: tuple[str, ...]
    expected_tools: tuple[str, ...] = ()
    expected_answer_contains: str | None = None
    expected_answer: str | None = None
    max_steps: int = 6
    output_schema: OutputSchema | None = None
    output_retries: int = DEFAULT_OUTPUT_RETRIES
    expected_output: ExpectedOutput | None = None
    max_total_tokens: int | None = None
    max_cost_usd: float | None = None
    model: str = FAKE_MODEL
    guardrails: GuardrailSet = field(default_factory=GuardrailSet)
    expected_guardrails: tuple[ExpectedGuardrail, ...] | None = None


@dataclass(frozen=True)
class ScenarioScore:
    """Scores for one scenario.

    ``details`` holds the run's final ``state``, its ``steps``, the ``run_id`` that was scored
    in ``<event_log_dir>/<scenario_id>.sqlite``, its ``usage``, ``budget_checks`` when the
    scenario sets ``max_total_tokens`` or ``max_cost_usd``, and ``guardrail_failures`` (every failed
    guardrail check) when the scenario has guardrails.
    """

    scenario_id: str
    tool_sequence_score: float
    answer_score: float
    passed: bool
    actual_tools: tuple[str, ...]
    actual_answer: str
    details: dict[str, Any]
    output_score: float = 1.0
    actual_output: Any = None
    usage: UsageTotals = field(default_factory=UsageTotals)
    guardrail_score: float = 1.0


@dataclass(frozen=True)
class HarnessReport:
    """Aggregate evaluation report (``usage_totals`` sums every scenario's model calls)."""

    scenarios: tuple[ScenarioScore, ...]
    pass_rate: float
    mean_tool_sequence_score: float
    mean_answer_score: float
    mean_output_score: float = 1.0
    usage_totals: UsageTotals = field(default_factory=UsageTotals)
    mean_guardrail_score: float = 1.0


class ScriptedLLMAdapter:
    """LLM adapter that returns fixture-scripted responses in order.

    Compatible with GPT-6.2 Astra / Claude Opus 5.5 / Gemini 4 Carbon / Kimi K3.1 Pro
    directive formats (`TOOL:` / `DONE:`) used by the decision engine.
    """

    provider_name = "fake"

    def __init__(self, responses: tuple[str, ...], model: str = FAKE_MODEL) -> None:
        """Initialize with ordered scripted responses.

        Args:
            responses: Model output texts to emit sequentially.
            model: Model id the deterministic usage is priced as.
        """

        if not responses:
            raise ValueError("responses must be non-empty")
        self._responses = responses
        self._index = 0
        self.model = model

    def complete(self, request: ModelRequest, timeout_seconds: float) -> ModelOutput:
        """Return the next scripted response.

        Args:
            request: Normalized model request.
            timeout_seconds: Provider timeout budget.

        Returns:
            Scripted model output with deterministic usage.
        """

        if self._index >= len(self._responses):
            text = "DONE: scripted responses exhausted"
        else:
            text = self._responses[self._index]
            self._index += 1
        return ModelOutput(
            provider=self.provider_name,
            text=text,
            raw={"timeout_seconds": timeout_seconds, "scripted_index": self._index},
            usage=estimate_usage(request, text),
            model=self.model,
        )


def score_tool_sequence(actual: tuple[str, ...], expected: tuple[str, ...]) -> float:
    """Score tool-sequence fidelity in ``[0.0, 1.0]``.

    Uses the longest common prefix length divided by the length of the longer sequence, so
    missing calls and calls beyond ``expected`` both lower the score. Only a run that called
    exactly ``expected``, in order, scores ``1.0``; two empty sequences also score ``1.0``.

    Args:
        actual: Tools invoked during the run.
        expected: Expected tool names in order.

    Returns:
        Sequence score.
    """

    longest = max(len(actual), len(expected))
    if longest == 0:
        return 1.0
    matched = 0
    for left, right in zip(actual, expected, strict=False):
        if left != right:
            break
        matched += 1
    return matched / longest


def score_answer(
    actual_answer: str,
    *,
    expected_answer: str | None = None,
    expected_answer_contains: str | None = None,
) -> float:
    """Score the DONE answer.

    Args:
        actual_answer: Final run answer.
        expected_answer: Optional exact match.
        expected_answer_contains: Optional required substring.

    Returns:
        ``1.0`` on match, otherwise ``0.0``. When neither expectation is set, ``1.0``.
    """

    if expected_answer is None and expected_answer_contains is None:
        return 1.0
    if expected_answer is not None and actual_answer.strip() != expected_answer.strip():
        return 0.0
    if expected_answer_contains is not None and expected_answer_contains not in actual_answer:
        return 0.0
    return 1.0


def json_subset(expected: Any, actual: Any) -> bool:
    """Return whether ``actual`` contains ``expected`` (see :class:`ExpectedOutput`)."""

    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            key in actual and json_subset(value, actual[key]) for key, value in expected.items()
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(expected) == len(actual)
            and all(json_subset(item, other) for item, other in zip(expected, actual, strict=True))
        )
    return bool(json_key(expected) == json_key(actual))


def score_output(
    *,
    has_schema: bool,
    output: Any,
    output_found: bool,
    expected: ExpectedOutput | None,
) -> float:
    """Score a run's structured output.

    Args:
        has_schema: Whether the scenario set ``output_schema``.
        output: The run's validated output, or the JSON read from its answer.
        output_found: Whether there is such an output.
        expected: Expected output, if any.

    Returns:
        ``1.0`` when nothing is asserted, or when the output exists (it validated, with a schema)
        and matches ``expected``; otherwise ``0.0``.
    """

    if not has_schema and expected is None:
        return 1.0
    if not output_found:
        return 0.0
    if expected is None:
        return 1.0
    if expected.match == "subset":
        return 1.0 if json_subset(expected.value, output) else 0.0
    return 1.0 if json_key(expected.value) == json_key(output) else 0.0


def load_scenario(path: Path) -> EvalScenario:
    """Load one scenario fixture from JSON.

    Args:
        path: Fixture file path (``.json``).

    Returns:
        Parsed scenario.
    """

    payload = json.loads(path.read_text(encoding="utf-8"))
    raw_schema = payload.get("output_schema")
    schema: OutputSchema | None = None
    if isinstance(raw_schema, str):
        schema = OutputSchema.load(path.parent / raw_schema)
    elif raw_schema is not None:
        schema = OutputSchema.from_value(raw_schema, source=f"{path.name}#output_schema")
    expected: ExpectedOutput | None = None
    if "expected_output" in payload:
        match = payload.get("expected_output_match", "exact")
        if match not in OUTPUT_MATCHES:
            raise ValueError(f"{path}: expected_output_match must be one of {', '.join(OUTPUT_MATCHES)}, got {match!r}")
        expected = ExpectedOutput(value=payload["expected_output"], match=match)
    retries = payload.get("output_retries", DEFAULT_OUTPUT_RETRIES)
    if isinstance(retries, bool) or not isinstance(retries, int) or not 0 <= retries <= MAX_OUTPUT_RETRIES:
        raise ValueError(f"{path}: output_retries must be an integer from 0 to {MAX_OUTPUT_RETRIES}, got {retries!r}")
    return EvalScenario(
        scenario_id=str(payload["scenario_id"]),
        goal=str(payload["goal"]),
        scripted_responses=tuple(str(item) for item in payload.get("scripted_responses", [])),
        expected_tools=tuple(str(item) for item in payload.get("expected_tools", [])),
        expected_answer_contains=payload.get("expected_answer_contains"),
        expected_answer=payload.get("expected_answer"),
        max_steps=int(payload.get("max_steps", 6)),
        output_schema=schema,
        output_retries=retries,
        expected_output=expected,
        max_total_tokens=_budget(path, payload, "max_total_tokens", integer=True),
        max_cost_usd=_budget(path, payload, "max_cost_usd", integer=False),
        model=str(payload.get("model") or FAKE_MODEL),
        guardrails=_guardrails(path, payload),
        expected_guardrails=_expected_guardrails(path, payload),
    )


def _guardrails(path: Path, payload: dict[str, Any]) -> GuardrailSet:
    """Return a fixture's guardrails: an inline configuration, or a file path relative to the fixture.

    Raises:
        ValueError: If the configuration is invalid.
    """

    raw = payload.get("guardrails")
    if raw is None:
        return GuardrailSet()
    try:
        if isinstance(raw, str):
            return GuardrailSet.load(path.parent / raw)
        return GuardrailSet.from_config(raw, base_dir=path.parent)
    except GuardrailConfigError as error:
        raise ValueError(f"{path.name}: {error}") from None


def _expected_guardrails(path: Path, payload: dict[str, Any]) -> tuple[ExpectedGuardrail, ...] | None:
    """Return a fixture's ``expected_guardrails``: a list of ``{guardrail, stage, outcome}`` objects.

    Raises:
        ValueError: If the list or an entry is malformed.
    """

    raw = payload.get("expected_guardrails")
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ValueError(f"{path.name}: expected_guardrails must be a list of {{guardrail, stage, outcome}} objects")
    expected: list[ExpectedGuardrail] = []
    outcomes = sorted(GUARDRAIL_OUTCOMES.values())
    for number, item in enumerate(raw, 1):
        valid = (
            isinstance(item, dict)
            and set(item) == {"guardrail", "stage", "outcome"}
            and isinstance(item["guardrail"], str)
            and item["stage"] in STAGES
            and item["outcome"] in outcomes
        )
        if not valid:
            raise ValueError(
                f"{path.name}: expected_guardrails entry {number} must be {{guardrail, stage, outcome}} with a stage "
                f"in {', '.join(STAGES)} and an outcome in {', '.join(outcomes)}"
            )
        expected.append(ExpectedGuardrail(item["guardrail"], item["stage"], item["outcome"]))
    return tuple(expected)


def _budget(path: Path, payload: dict[str, Any], key: str, *, integer: bool) -> Any:
    """Return an optional non-negative budget from a fixture.

    Raises:
        ValueError: If the value is not a non-negative number (an integer for token budgets).
    """

    value = payload.get(key)
    if value is None:
        return None
    valid = not isinstance(value, bool) and (
        isinstance(value, int) if integer else isinstance(value, (int, float)) and math.isfinite(value)
    )
    if not valid or value < 0:
        kind = "an integer" if integer else "a number"
        raise ValueError(f"{path.name}: {key} must be {kind} >= 0, got {value!r}")
    return int(value) if integer else float(value)


def load_scenarios(directory: Path) -> tuple[EvalScenario, ...]:
    """Load all ``*.json`` scenarios from a directory.

    Args:
        directory: Fixture directory.

    Returns:
        Scenarios sorted by scenario_id.
    """

    files = sorted(directory.glob("*.json"))
    return tuple(load_scenario(path) for path in files)


class EvaluationHarness:
    """Run fixture scenarios against Fake/scripted LLM + allowlisted tools.

    Gap vs LangSmith / CrewAI evals: fully offline, fixture-driven, scores only
    tool order + DONE answer — no hosted traces, dataset UI, or LLM-as-judge.
    """

    def __init__(self, scenarios: tuple[EvalScenario, ...]) -> None:
        """Create a harness.

        Args:
            scenarios: Evaluation scenarios.

        Raises:
            ValueError: If scenarios is empty.
        """

        if not scenarios:
            raise ValueError("scenarios must be non-empty")
        self.scenarios = scenarios

    def run(self, root: Path, event_log_dir: Path) -> HarnessReport:
        """Execute all scenarios and return an aggregate report.

        Args:
            root: Workspace root for readonly tools.
            event_log_dir: Directory for per-scenario sqlite logs. Every execution is logged
                as a new run, so earlier evaluations in the same directory never affect scores.

        Returns:
            Aggregate harness report.
        """

        event_log_dir.mkdir(parents=True, exist_ok=True)
        scores: list[ScenarioScore] = []
        for scenario in self.scenarios:
            scores.append(self._run_one(scenario, root=root, event_log_dir=event_log_dir))
        pass_rate = sum(1 for item in scores if item.passed) / len(scores)
        mean_tools = sum(item.tool_sequence_score for item in scores) / len(scores)
        mean_answer = sum(item.answer_score for item in scores) / len(scores)
        mean_output = sum(item.output_score for item in scores) / len(scores)
        mean_guardrails = sum(item.guardrail_score for item in scores) / len(scores)
        usage = UsageTotals()
        for item in scores:
            usage = usage.merge(item.usage)
        return HarnessReport(
            scenarios=tuple(scores),
            pass_rate=pass_rate,
            mean_tool_sequence_score=mean_tools,
            mean_answer_score=mean_answer,
            mean_output_score=mean_output,
            usage_totals=usage,
            mean_guardrail_score=mean_guardrails,
        )

    def _run_one(self, scenario: EvalScenario, *, root: Path, event_log_dir: Path) -> ScenarioScore:
        """Run a single scenario under a fresh run id and score only that run's events."""

        provider: FakeLLMAdapter | ScriptedLLMAdapter
        if not scenario.scripted_responses:
            provider = FakeLLMAdapter(model=scenario.model)
        else:
            provider = ScriptedLLMAdapter(scenario.scripted_responses, model=scenario.model)
        log_path = event_log_dir / f"{scenario.scenario_id}.sqlite"
        # The log may already hold earlier evaluations of this scenario. Reusing their run id
        # would append to them, and scoring would read their tool calls first.
        run_id = f"{scenario.scenario_id}-{uuid4().hex[:12]}"
        event_log = SQLiteEventLog(log_path)
        try:
            tools = build_default_tools(root=root)
            allowed = frozenset(tools) | frozenset(scenario.expected_tools)
            runner = AgentRunner(
                provider=provider,
                event_log=event_log,
                tools=tools,
                safety_policy=SafetyPolicy(
                    max_steps=scenario.max_steps, allowed_tools=allowed, guardrails=scenario.guardrails
                ),
            )
            contract = None
            if scenario.output_schema is not None:
                contract = OutputContract(schema=scenario.output_schema, retries=scenario.output_retries)
            result = runner.run(scenario.goal, run_id=run_id, output_contract=contract)
            events = event_log.list_events(result.run_id)
        finally:
            event_log.close()

        actual_tools = tuple(
            str(event.payload.get("tool"))
            for event in events
            if event.event_type == EventType.ACTION_RESULT.value
            and event.payload.get("kind") == "tool"
            and event.payload.get("tool")
        )
        tool_score = score_tool_sequence(actual_tools, scenario.expected_tools)
        answer_score = score_answer(
            result.answer,
            expected_answer=scenario.expected_answer,
            expected_answer_contains=scenario.expected_answer_contains,
        )
        failures = guardrail_failures(events)
        expected = scenario.expected_guardrails
        guardrail_score = 1.0 if expected is None or failures == [item.to_dict() for item in expected] else 0.0
        tripwire_expected = expected is not None and any(item.outcome == "tripped" for item in expected)
        expected_state = "guardrail_tripped" if tripwire_expected else "succeeded"
        output, found = _actual_output(scenario, result.output, result.answer)
        if tripwire_expected and scenario.expected_output is None:
            # A run a guardrail stopped accepts no output: its absence is what the scenario expects.
            output_score = 1.0 if result.output is None else 0.0
        else:
            output_score = score_output(
                has_schema=scenario.output_schema is not None,
                output=output,
                output_found=found,
                expected=scenario.expected_output,
            )
        usage = UsageTotals.from_events(events)
        checks = _budget_checks(scenario, usage)
        passed = tool_score >= 1.0 and answer_score >= 1.0 and output_score >= 1.0 and guardrail_score >= 1.0
        passed = passed and result.state.value == expected_state and all(check["passed"] for check in checks)
        details: dict[str, Any] = {
            "state": result.state.value,
            "steps": result.steps,
            "run_id": result.run_id,
            "usage": usage.to_dict(),
        }
        if result.output is not None:
            details["output_attempts"] = result.output.attempt
        if result.output_errors:
            details["output_errors"] = list(result.output_errors)
        if checks:
            details["budget_checks"] = checks
        if scenario.guardrails or failures:
            details["guardrail_failures"] = failures
        return ScenarioScore(
            scenario_id=scenario.scenario_id,
            tool_sequence_score=tool_score,
            answer_score=answer_score,
            passed=passed,
            actual_tools=actual_tools,
            actual_answer=result.answer,
            details=details,
            output_score=output_score,
            actual_output=output,
            usage=usage,
            guardrail_score=guardrail_score,
        )


def guardrail_failures(events: list[Any]) -> list[dict[str, str]]:
    """Return every failed guardrail check of a run, in order, as ``{guardrail, stage, outcome}``."""

    failures: list[dict[str, str]] = []
    for evaluation in evaluations(events):
        for check in evaluation.checks:
            if not check.passed:
                outcome = GUARDRAIL_OUTCOMES.get(check.action, "tripped")
                failures.append({"guardrail": check.guardrail, "stage": evaluation.stage, "outcome": outcome})
    return failures


def _actual_output(scenario: EvalScenario, validated: Any, answer: str) -> tuple[Any, bool]:
    """Return the output to score and whether there is one.

    With a schema it is the run's validated output; without one, ``expected_output`` is compared
    with the JSON read from the answer by the same rules (:func:`extract_json`).
    """

    if scenario.output_schema is not None:
        return (validated.value, True) if validated is not None else (None, False)
    if scenario.expected_output is None:
        return None, False
    try:
        value, _ = extract_json(answer)
    except OutputExtractionError:
        return None, False
    return value, True


def _budget_checks(scenario: EvalScenario, usage: UsageTotals) -> list[dict[str, Any]]:
    """Compare the run's usage with the scenario's budgets; an unknown total fails its budget."""

    total_known = not usage.unreported.get("total_tokens")
    budgets = (
        ("max_total_tokens", scenario.max_total_tokens, (usage.total_tokens or 0) if total_known else None),
        ("max_cost_usd", scenario.max_cost_usd, None if usage.unpriced_requests else usage.cost_usd or 0.0),
    )
    return [
        {"budget": name, "value": value, "cap": cap, "passed": value is not None and value <= cap}
        for name, cap, value in budgets
        if cap is not None
    ]


def default_fixture_dir() -> Path:
    """Return the packaged fixture directory.

    Returns:
        Path to ``eval/fixtures``.
    """

    return Path(__file__).resolve().parent / "fixtures"
