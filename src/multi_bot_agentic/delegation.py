"""Deterministic sub-agent delegation (Agents-as-Tools) with depth caps, cycle detection, and SQLite lineage.

Inspired by OpenAI Agents SDK (``agents-as-tools``) and LangGraph subgraphs:
a manager agent delegates focused subtasks to named specialist sub-agents via
``TOOL:delegate:<specialist_id>::<subtask>`` (or a JSON object ``{"specialist": ..., "goal": ...}``).

Each delegated call executes an isolated child :class:`~multi_bot_agentic.runner.AgentRunner`
scoped strictly to the specialist's ``allowed_tools``, ``max_steps``, and optional
:class:`~multi_bot_agentic.usage.UsageLimits`, writes its complete trace into the
shared SQLite :class:`~multi_bot_agentic.event_log.SQLiteEventLog` under a linked
``child_run_id``, and records ``subagent_delegated`` / ``subagent_completed`` events
on the parent run so replay, postmortem audit, and tree rendering work fully offline.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from multi_bot_agentic.event_log import SQLiteEventLog
from multi_bot_agentic.llm.base import LLMAdapter
from multi_bot_agentic.llm.fallback import CHILD_PROVIDER_ERROR_KEY
from multi_bot_agentic.models import EventType, RunState, ToolInvocation, ToolResult
from multi_bot_agentic.pricing import PriceTable
from multi_bot_agentic.runner import AgentRunner
from multi_bot_agentic.safety import SafetyPolicy
from multi_bot_agentic.tools.base import ToolAdapter
from multi_bot_agentic.usage import UsageLimits

DELEGATE_TOOL_NAME = "delegate"
DEFAULT_MAX_DEPTH = 2
MAX_SUBTASK_CHARS = 4_000


class DelegationConfigError(ValueError):
    """Raised when specialist delegation configuration is malformed."""


@dataclass(frozen=True)
class SpecialistSpec:
    """Configuration of one callable specialist sub-agent."""

    specialist_id: str
    name: str
    allowed_tools: frozenset[str]
    description: str = ""
    max_steps: int = 4
    usage_limits: UsageLimits | None = None
    provider: LLMAdapter | None = None

    def __post_init__(self) -> None:
        if not self.specialist_id.strip() or ":" in self.specialist_id:
            raise DelegationConfigError(f"invalid specialist_id {self.specialist_id!r}: must be non-empty without ':'")
        if not self.name.strip():
            raise DelegationConfigError(f"specialist {self.specialist_id!r} needs a non-empty name")
        if not self.allowed_tools:
            raise DelegationConfigError(f"specialist {self.specialist_id!r} needs at least one allowed tool")
        if self.max_steps < 1:
            raise DelegationConfigError(f"specialist {self.specialist_id!r} max_steps must be >= 1")


@dataclass(frozen=True)
class DelegationNode:
    """One node in a reconstructed parent -> child sub-agent delegation tree."""

    run_id: str
    specialist_id: str
    depth: int
    state: str
    steps: int
    total_tokens: int
    cost_usd: float | None
    goal: str
    children: tuple[DelegationNode, ...] = field(default_factory=tuple)


def parse_delegation_argument(raw: str) -> tuple[str, str]:
    """Parse ``<specialist_id>::<subtask>`` or JSON ``{"specialist": ..., "goal": ...}``."""
    stripped = raw.strip()
    if not stripped:
        raise ValueError("delegate argument must be '<specialist_id>::<subtask>' or JSON")
    if stripped.startswith("{"):
        try:
            payload: Any = json.loads(stripped)
        except ValueError as error:
            raise ValueError(f"delegate JSON argument is invalid: {error}") from error
        if not isinstance(payload, dict):
            raise ValueError("delegate JSON argument must be an object")
        specialist = payload.get("specialist")
        goal = payload.get("goal")
        if not isinstance(specialist, str) or not specialist.strip():
            raise ValueError("delegate JSON requires non-empty string 'specialist'")
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("delegate JSON requires non-empty string 'goal'")
        return specialist.strip(), goal.strip()
    if "::" not in stripped:
        raise ValueError("delegate argument must use '<specialist_id>::<subtask>' format")
    specialist, goal = stripped.split("::", 1)
    if not specialist.strip() or not goal.strip():
        raise ValueError("delegate requires both a specialist id and a non-empty subtask")
    return specialist.strip(), goal.strip()


def load_specialists(path: Path) -> dict[str, SpecialistSpec]:
    """Load specialist definitions from a JSON file."""
    try:
        document: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise DelegationConfigError(f"cannot read specialists file {path}: {error}") from error
    raw_items = document.get("specialists") if isinstance(document, dict) else None
    if not isinstance(raw_items, dict) or not raw_items:
        raise DelegationConfigError(f"{path} must contain a non-empty 'specialists' object")
    specs: dict[str, SpecialistSpec] = {}
    for sid, item in raw_items.items():
        if not isinstance(item, dict):
            raise DelegationConfigError(f"specialist {sid!r} must be an object")
        tools = item.get("allowed_tools")
        if not isinstance(tools, list) or not all(isinstance(t, str) and t.strip() for t in tools):
            raise DelegationConfigError(f"specialist {sid!r} needs a list of allowed_tools")
        max_steps = item.get("max_steps", 4)
        if isinstance(max_steps, bool) or not isinstance(max_steps, int) or max_steps < 1:
            raise DelegationConfigError(f"specialist {sid!r} max_steps must be an integer >= 1")
        specs[sid] = SpecialistSpec(
            specialist_id=sid,
            name=str(item.get("name") or sid),
            description=str(item.get("description") or ""),
            allowed_tools=frozenset(t.strip() for t in tools),
            max_steps=max_steps,
        )
    return specs


class SubagentDelegationTool:
    """First-class ``ToolAdapter`` enabling deterministic Agents-as-Tools delegation."""

    name = DELEGATE_TOOL_NAME

    def __init__(
        self,
        *,
        specialists: Mapping[str, SpecialistSpec],
        default_provider: LLMAdapter,
        event_log: SQLiteEventLog,
        tool_registry: Mapping[str, ToolAdapter],
        safety_policy: SafetyPolicy,
        price_table: PriceTable | None = None,
        max_depth: int = DEFAULT_MAX_DEPTH,
        depth: int = 0,
        ancestry: tuple[str, ...] = (),
        parent_run_id: str | None = None,
    ) -> None:
        if max_depth < 1:
            raise DelegationConfigError("max_depth must be >= 1")
        self._specialists = dict(specialists)
        self._default_provider = default_provider
        self._event_log = event_log
        self._tool_registry = dict(tool_registry)
        self._safety_policy = safety_policy
        self._price_table = price_table
        self._max_depth = max_depth
        self._depth = depth
        self._ancestry = ancestry
        self._parent_run_id = parent_run_id
        self._counter = 0
        self._lock = threading.Lock()
        names = ", ".join(sorted(self._specialists))
        self.description = (
            f"Delegate a focused subtask to a specialist sub-agent "
            f"(format: '<specialist>::<goal>'; specialists: {names})."
        )

    def execute(self, invocation: ToolInvocation) -> ToolResult:
        """Run the requested specialist sub-agent under strict depth, cycle, and tool bounds."""
        raw_arg = str(invocation.arguments.get("text", ""))
        try:
            specialist_id, subtask = parse_delegation_argument(raw_arg)
        except ValueError as error:
            return ToolResult(tool_name=self.name, ok=False, content=str(error))

        if len(subtask) > MAX_SUBTASK_CHARS:
            return ToolResult(
                tool_name=self.name,
                ok=False,
                content=f"subtask exceeds {MAX_SUBTASK_CHARS} characters",
            )
        spec = self._specialists.get(specialist_id)
        if spec is None:
            known = ", ".join(sorted(self._specialists))
            return ToolResult(
                tool_name=self.name,
                ok=False,
                content=f"unknown specialist {specialist_id!r}; available: {known}",
            )
        if specialist_id in self._ancestry:
            chain = " -> ".join((*self._ancestry, specialist_id))
            return ToolResult(
                tool_name=self.name,
                ok=False,
                content=f"delegation cycle detected: {chain}",
            )
        next_depth = self._depth + 1
        if next_depth > self._max_depth:
            return ToolResult(
                tool_name=self.name,
                ok=False,
                content=(
                    f"delegation depth limit reached ({self._max_depth}): "
                    f"cannot delegate to {specialist_id!r} at depth {next_depth}"
                ),
            )

        with self._lock:
            self._counter += 1
            seq = self._counter

        parent_id = self._parent_run_id or "root"
        child_run_id = f"{parent_id}::sub::{seq:02d}::{specialist_id}"

        # Build isolated child tool map restricted strictly to specialist's allowed_tools.
        child_tools: dict[str, ToolAdapter] = {
            name: adapter
            for name, adapter in self._tool_registry.items()
            if name in spec.allowed_tools and name != self.name
        }
        if self.name in spec.allowed_tools:
            child_tools[self.name] = SubagentDelegationTool(
                specialists=self._specialists,
                default_provider=self._default_provider,
                event_log=self._event_log,
                tool_registry=self._tool_registry,
                safety_policy=self._safety_policy,
                price_table=self._price_table,
                max_depth=self._max_depth,
                depth=next_depth,
                ancestry=(*self._ancestry, specialist_id),
                parent_run_id=child_run_id,
            )

        child_policy = replace(
            self._safety_policy,
            allowed_tools=frozenset(child_tools),
            max_steps=min(self._safety_policy.max_steps, spec.max_steps),
            usage_limits=spec.usage_limits or UsageLimits(),
        )
        if self._parent_run_id is not None:
            self._event_log.append(
                self._parent_run_id,
                RunState.ACTING,
                EventType.SUBAGENT_DELEGATED,
                {
                    "parent_run_id": self._parent_run_id,
                    "child_run_id": child_run_id,
                    "specialist_id": specialist_id,
                    "specialist_name": spec.name,
                    "depth": next_depth,
                    "goal": subtask,
                    "allowed_tools": sorted(child_tools),
                },
            )

        child_runner = AgentRunner(
            provider=spec.provider or self._default_provider,
            event_log=self._event_log,
            tools=child_tools,
            safety_policy=child_policy,
            price_table=self._price_table,
        )
        child_result = child_runner.run(
            goal=subtask,
            run_id=child_run_id,
        )

        child_tokens = child_result.usage.total_tokens if child_result.usage is not None else 0
        child_cost = child_result.usage.cost_usd if child_result.usage is not None else None

        if self._parent_run_id is not None:
            self._event_log.append(
                self._parent_run_id,
                RunState.ACTING,
                EventType.SUBAGENT_COMPLETED,
                {
                    "parent_run_id": self._parent_run_id,
                    "child_run_id": child_run_id,
                    "specialist_id": specialist_id,
                    "depth": next_depth,
                    "state": child_result.state.value,
                    "steps": child_result.steps,
                    "total_tokens": child_tokens,
                    "cost_usd": child_cost,
                },
            )

        succeeded = child_result.state is RunState.SUCCEEDED
        provider_error = child_runner.provider_error
        content = (
            child_result.answer
            if succeeded
            else f"specialist {specialist_id} ended in {child_result.state.value}: {child_result.answer}"
        )
        return ToolResult(
            tool_name=self.name,
            ok=succeeded,
            content=content,
            metadata={
                "child_run_id": child_run_id,
                "specialist_id": specialist_id,
                "depth": next_depth,
                "child_state": child_result.state.value,
                "child_steps": child_result.steps,
                "child_tokens": child_tokens,
                "child_cost_usd": child_cost,
                CHILD_PROVIDER_ERROR_KEY: provider_error.to_dict() if provider_error is not None else None,
            },
        )


def delegation_tree(event_log: SQLiteEventLog, root_run_id: str) -> DelegationNode:
    """Reconstruct the full parent -> child delegation hierarchy from the SQLite event log."""
    return _build_node(event_log, root_run_id, specialist_id="root", depth=0)


def _build_node(
    event_log: SQLiteEventLog,
    run_id: str,
    *,
    specialist_id: str,
    depth: int,
) -> DelegationNode:
    events = event_log.list_events(run_id)
    goal = ""
    state = "unknown"
    steps = 0
    total_tokens = 0
    cost_usd: float | None = 0.0
    cost_known = False
    child_refs: list[tuple[str, str, int]] = []

    for event in events:
        if event.event_type == EventType.RUN_CREATED:
            goal = str(event.payload.get("goal", ""))
        elif event.event_type == EventType.LLM_USAGE:
            usage = event.payload.get("usage")
            if isinstance(usage, dict) and isinstance(usage.get("total_tokens"), int):
                total_tokens += usage["total_tokens"]
            cost = event.payload.get("cost")
            if isinstance(cost, dict) and isinstance(cost.get("usd"), (int, float)):
                cost_usd = (cost_usd or 0.0) + float(cost["usd"])
                cost_known = True
        elif event.event_type == EventType.SUBAGENT_DELEGATED:
            child_refs.append(
                (
                    str(event.payload["child_run_id"]),
                    str(event.payload["specialist_id"]),
                    int(event.payload.get("depth", depth + 1)),
                )
            )
        elif event.event_type in (
            EventType.RUN_COMPLETED,
            EventType.RUN_FAILED,
            EventType.RUN_CANCELLED,
        ):
            state = event.state
            raw_steps = event.payload.get("steps")
            if isinstance(raw_steps, int):
                steps = raw_steps

    children = tuple(_build_node(event_log, cid, specialist_id=sid, depth=cdepth) for cid, sid, cdepth in child_refs)
    return DelegationNode(
        run_id=run_id,
        specialist_id=specialist_id,
        depth=depth,
        state=state,
        steps=steps,
        total_tokens=total_tokens,
        cost_usd=round(cost_usd, 8) if cost_known and cost_usd is not None else None,
        goal=goal,
        children=children,
    )


def render_delegation_ascii(node: DelegationNode, *, _prefix: str = "", _is_last: bool = True) -> str:
    """Render a delegation tree as a concise ASCII hierarchy for CLI postmortems."""
    connector = "" if node.depth == 0 else ("`-- " if _is_last else "|-- ")
    cost_str = f" ${node.cost_usd:.4f}" if node.cost_usd is not None else ""
    line = (
        f"{_prefix}{connector}{node.specialist_id} ({node.run_id}) "
        f"[{node.state}, steps={node.steps}, tokens={node.total_tokens}{cost_str}]"
    )
    lines = [line]
    child_prefix = "" if node.depth == 0 else (_prefix + ("    " if _is_last else "|   "))
    for idx, child in enumerate(node.children):
        lines.append(render_delegation_ascii(child, _prefix=child_prefix, _is_last=(idx == len(node.children) - 1)))
    return "\n".join(lines)


def render_delegation_mermaid(root: DelegationNode) -> str:
    """Render a delegation tree as a Mermaid ``flowchart TD`` diagram."""
    lines = ["flowchart TD"]
    counter = [0]

    def _visit(node: DelegationNode) -> str:
        counter[0] += 1
        nid = f"n{counter[0]}"
        label = f"{node.specialist_id}<br/>{node.state} · {node.steps} steps · {node.total_tokens} tok"
        lines.append(f'    {nid}["{label}"]')
        for child in node.children:
            cid = _visit(child)
            lines.append(f"    {nid} -->|delegate| {cid}")
        return nid

    _visit(root)
    return "\n".join(lines) + "\n"
