"""Tests for deterministic Sub-Agent Delegation (Agents-as-Tools)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from multi_bot_agentic.delegation import (
    SpecialistSpec,
    SubagentDelegationTool,
    delegation_tree,
    parse_delegation_argument,
    render_delegation_ascii,
    render_delegation_mermaid,
)
from multi_bot_agentic.event_log import SQLiteEventLog
from multi_bot_agentic.models import EventType, ModelOutput, ModelRequest, RunState, Usage
from multi_bot_agentic.runner import AgentRunner
from multi_bot_agentic.safety import SafetyPolicy
from multi_bot_agentic.tools.base import ToolAdapter
from multi_bot_agentic.tools.checklist import ChecklistTool
from multi_bot_agentic.tools.echo import EchoTool
from multi_bot_agentic.usage import UsageLimits


class _ScriptedLLM:
    """Deterministic scripted LLM returning queued replies."""

    provider_name = "scripted"

    def __init__(self, replies: Sequence[str], *, model: str = "gpt-6.3-astra") -> None:
        self._replies = list(replies)
        self._model = model
        self.calls = 0

    def complete(self, request: ModelRequest, timeout_seconds: float) -> ModelOutput:
        del request, timeout_seconds
        text = self._replies[min(self.calls, len(self._replies) - 1)]
        self.calls += 1
        return ModelOutput(
            provider=self.provider_name,
            text=text,
            raw={"model": self._model},
            usage=Usage(input_tokens=100, output_tokens=20, total_tokens=120),
            model=self._model,
        )


def test_manager_delegates_to_nested_specialists_with_sqlite_lineage(tmp_path: Path) -> None:
    """Manager -> Planner -> Writer delegation persists full tree in SQLite and renders ASCII/Mermaid."""
    log = SQLiteEventLog(tmp_path / "runs.sqlite")
    writer_llm = _ScriptedLLM(["TOOL:echo:release-ready", "DONE: Release notes drafted."])
    planner_llm = _ScriptedLLM(
        [
            "TOOL:checklist:Prepare release",
            "TOOL:delegate:writer::Draft concise release notes",
            "DONE: Plan and notes ready.",
        ]
    )
    manager_llm = _ScriptedLLM(
        [
            "TOOL:delegate:planner::Build release plan and notes",
            "DONE: All specialists finished cleanly.",
        ]
    )

    specialists = {
        "planner": SpecialistSpec(
            specialist_id="planner",
            name="Release Planner",
            allowed_tools=frozenset({"checklist", "delegate"}),
            max_steps=6,
            provider=planner_llm,
        ),
        "writer": SpecialistSpec(
            specialist_id="writer",
            name="Technical Writer",
            allowed_tools=frozenset({"echo"}),
            max_steps=4,
            provider=writer_llm,
        ),
    }
    base_tools: dict[str, ToolAdapter] = {"echo": EchoTool(), "checklist": ChecklistTool()}
    policy = SafetyPolicy(allowed_tools=frozenset({"delegate", "echo", "checklist"}), max_steps=6)
    delegate_tool = SubagentDelegationTool(
        specialists=specialists,
        default_provider=manager_llm,
        event_log=log,
        tool_registry=base_tools,
        safety_policy=policy,
        max_depth=2,
        parent_run_id="mgr-001",
    )

    runner = AgentRunner(
        provider=manager_llm,
        event_log=log,
        tools={**base_tools, "delegate": delegate_tool},
        safety_policy=policy,
    )
    result = runner.run(goal="Coordinate release", run_id="mgr-001")

    assert result.state is RunState.SUCCEEDED
    assert "All specialists finished cleanly" in result.answer

    # Verify parent event log recorded subagent_delegated and subagent_completed.
    parent_types = [e.event_type for e in log.list_events("mgr-001")]
    assert EventType.SUBAGENT_DELEGATED in parent_types
    assert EventType.SUBAGENT_COMPLETED in parent_types

    # Verify 3-level delegation tree reconstruction and visualization.
    tree = delegation_tree(log, "mgr-001")
    assert tree.run_id == "mgr-001"
    assert len(tree.children) == 1
    assert tree.children[0].specialist_id == "planner"
    assert len(tree.children[0].children) == 1
    assert tree.children[0].children[0].specialist_id == "writer"
    assert tree.children[0].children[0].state == "succeeded"

    ascii_tree = render_delegation_ascii(tree)
    assert "planner" in ascii_tree and "writer" in ascii_tree
    mermaid = render_delegation_mermaid(tree)
    assert mermaid.startswith("flowchart TD")
    assert "-->|delegate|" in mermaid


def test_delegation_blocks_cycles_and_depth_overflow_before_calling_llm(tmp_path: Path) -> None:
    """A -> B -> A cycles and depth > max_depth are refused before invoking any child model."""
    log = SQLiteEventLog(tmp_path / "cycle.sqlite")
    # alpha calls beta, beta attempts to call alpha back (cycle!), then finishes cleanly.
    alpha_llm = _ScriptedLLM(["TOOL:delegate:beta::Help with task", "DONE: alpha recovered."])
    beta_llm = _ScriptedLLM(["TOOL:delegate:alpha::Loop back", "DONE: beta handled refusal."])
    specialists = {
        "alpha": SpecialistSpec(
            specialist_id="alpha",
            name="Alpha",
            allowed_tools=frozenset({"delegate"}),
            provider=alpha_llm,
        ),
        "beta": SpecialistSpec(
            specialist_id="beta",
            name="Beta",
            allowed_tools=frozenset({"delegate"}),
            provider=beta_llm,
        ),
    }
    policy = SafetyPolicy(allowed_tools=frozenset({"delegate"}), max_steps=5)
    tool = SubagentDelegationTool(
        specialists=specialists,
        default_provider=alpha_llm,
        event_log=log,
        tool_registry={},
        safety_policy=policy,
        max_depth=4,
        parent_run_id="cycle-root",
    )
    runner = AgentRunner(
        provider=_ScriptedLLM(["TOOL:delegate:alpha::Start", "DONE: done"]),
        event_log=log,
        tools={"delegate": tool},
        safety_policy=policy,
    )
    result = runner.run(goal="Test cycle guard", run_id="cycle-root")
    assert result.state is RunState.SUCCEEDED
    # alpha was only invoked ONCE (never re-entered via cycle)!
    assert alpha_llm.calls == 2  # initial delegate call + DONE after beta returned

    # Depth cap = 1 prevents planner -> writer nesting.
    deep_writer = _ScriptedLLM(["DONE: should never run"])
    shallow_tool = SubagentDelegationTool(
        specialists={
            "planner": SpecialistSpec(
                specialist_id="planner",
                name="Planner",
                allowed_tools=frozenset({"delegate"}),
                provider=_ScriptedLLM(["TOOL:delegate:writer::Deep call", "DONE: blocked"]),
            ),
            "writer": SpecialistSpec(
                specialist_id="writer",
                name="Writer",
                allowed_tools=frozenset({"echo"}),
                provider=deep_writer,
            ),
        },
        default_provider=alpha_llm,
        event_log=log,
        tool_registry={"echo": EchoTool()},
        safety_policy=policy,
        max_depth=1,
        parent_run_id="depth-root",
    )
    shallow_runner = AgentRunner(
        provider=_ScriptedLLM(["TOOL:delegate:planner::Go", "DONE: done"]),
        event_log=log,
        tools={"delegate": shallow_tool},
        safety_policy=policy,
    )
    shallow_res = shallow_runner.run(goal="Test depth cap", run_id="depth-root")
    assert shallow_res.state is RunState.SUCCEEDED
    assert deep_writer.calls == 0


def test_specialist_usage_limits_and_argument_parser(tmp_path: Path) -> None:
    """Child usage limits cap sub-agent spend and JSON/colon arguments both parse cleanly."""
    assert parse_delegation_argument("writer::Summarize diff") == ("writer", "Summarize diff")
    assert parse_delegation_argument('{"specialist": "writer", "goal": "Draft"}') == (
        "writer",
        "Draft",
    )

    log = SQLiteEventLog(tmp_path / "budget.sqlite")
    expensive = _ScriptedLLM(["DONE: ok"], model="gpt-6.3-astra")
    tool = SubagentDelegationTool(
        specialists={
            "capped": SpecialistSpec(
                specialist_id="capped",
                name="Capped Specialist",
                allowed_tools=frozenset({"echo"}),
                usage_limits=UsageLimits(max_total_tokens=10),
                provider=expensive,
            )
        },
        default_provider=expensive,
        event_log=log,
        tool_registry={"echo": EchoTool()},
        safety_policy=SafetyPolicy(allowed_tools=frozenset({"delegate"}), max_steps=4),
        parent_run_id="cap-root",
    )
    runner = AgentRunner(
        provider=_ScriptedLLM(["TOOL:delegate:capped::Do work", "DONE: handled child cap"]),
        event_log=log,
        tools={"delegate": tool},
        safety_policy=SafetyPolicy(allowed_tools=frozenset({"delegate"}), max_steps=4),
    )
    res = runner.run(goal="Test child budget cap", run_id="cap-root")
    assert res.state is RunState.SUCCEEDED
    child_events = log.list_events("cap-root::sub::01::capped")
    assert any(e.event_type == EventType.USAGE_LIMIT_EXCEEDED for e in child_events)
