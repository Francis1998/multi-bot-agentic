# Deterministic Sub-Agent Delegation Guide (Agents-as-Tools)

`multi-bot-agentic` supports **Deterministic Sub-Agent Delegation** (`src/multi_bot_agentic/delegation.py`), inspired by **OpenAI Agents SDK** (`agents-as-tools`) and **LangGraph** subgraphs.

Whereas a `HANDOFF` permanently switches the single active loop to another bot, **Sub-Agent Delegation** lets a manager agent stay in control while dispatching focused subtasks to scoped specialist sub-agents (`TOOL:delegate:<specialist_id>::<subtask>` or JSON `{"specialist": ..., "goal": ...}`).

![multi-bot-agentic Deterministic Sub-Agent Delegation demo](../../assets/demo/subagent-delegation.gif)

*Recorded from a live offline run of `python scripts/demo_subagent_delegation.py` against the SQLite event log.*

## Key Safety & Audit Properties

- **Isolated Tool Scopes**: Each `SpecialistSpec` gets its own strict `allowed_tools` allowlist and `max_steps` ceiling; a child sub-agent can never invoke parent tools outside its scope.
- **Depth Caps & Cycle Detection**: `SubagentDelegationTool` tracks `depth` (`max_depth`, default `2`) and active `ancestry`. Cycles (`alpha -> beta -> alpha`) and depth overflows fail fast with an explicit error observation **before invoking any child LLM**.
- **Per-Specialist Model & Budget Routing**: Each specialist can override `provider` (e.g., manager on `gpt-6.2-sol`, deep-reasoning specialist on `gpt-6.3-astra`, `claude-opus-5-5`, `gemini-4-neon`, or `kimi-k3.1-pro`) and carry its own `UsageLimits` token/cost ceiling.
- **Shared Durable SQLite Lineage**: Every child run is persisted in the same SQLite `SQLiteEventLog` under `<parent_run_id>::sub::<seq>::<specialist_id>`, while the parent records `subagent_delegated` and `subagent_completed` events (with child state, steps, tokens, and USD cost).
- **No Provider Text In Failures**: when a specialist's model call fails, the manager's observation and both runs' events name the provider, the kind of failure, the HTTP status, and the exception class. The provider's own message, which can repeat the prompt, is not recorded or passed on. The result's metadata has the same facts as fields (`child_provider_error`, `null` when no model call failed). In logs of earlier versions the manager's observation holds the message: `resume`, `fork`, and `trace` replace it with `specialist <id> ended in failed (reason withheld)`.
- **Offline Tree & Mermaid Export**: `delegation_tree(event_log, root_run_id)`, `render_delegation_ascii()`, and `render_delegation_mermaid()` reconstruct the complete multi-level execution tree offline.

## Python Quickstart

```python
from pathlib import Path
from multi_bot_agentic.delegation import (
    SpecialistSpec,
    SubagentDelegationTool,
    delegation_tree,
    render_delegation_ascii,
)
from multi_bot_agentic.event_log import SQLiteEventLog
from multi_bot_agentic.runner import AgentRunner
from multi_bot_agentic.safety import SafetyPolicy
from multi_bot_agentic.tools.checklist import ChecklistTool
from multi_bot_agentic.tools.echo import EchoTool
from multi_bot_agentic.usage import UsageLimits

log = SQLiteEventLog(Path("runs.sqlite"))
specialists = {
    "planner": SpecialistSpec(
        specialist_id="planner",
        name="Release Planner",
        allowed_tools=frozenset({"checklist", "delegate"}),
        max_steps=6,
        usage_limits=UsageLimits(max_total_tokens=20_000, max_cost_usd=0.25),
    ),
    "writer": SpecialistSpec(
        specialist_id="writer",
        name="Technical Writer",
        allowed_tools=frozenset({"echo"}),
        max_steps=4,
    ),
}
base_tools = {"echo": EchoTool(), "checklist": ChecklistTool()}
policy = SafetyPolicy(allowed_tools=frozenset({"delegate", "echo", "checklist"}), max_steps=8)
delegate_tool = SubagentDelegationTool(
    specialists=specialists,
    default_provider=provider,
    event_log=log,
    tool_registry=base_tools,
    safety_policy=policy,
    max_depth=2,
    parent_run_id="launch-001",
)
runner = AgentRunner(
    provider=provider,
    event_log=log,
    tools={**base_tools, "delegate": delegate_tool},
    safety_policy=policy,
)
result = runner.run(goal="Coordinate release launch", run_id="launch-001")
print(render_delegation_ascii(delegation_tree(log, "launch-001")))
```

## Regenerating the Demo GIF

```bash
PYTHONPATH=src python scripts/demo_subagent_delegation.py
```
