# Typed Bot Handoff Guide

![Bot handoff demo](../../assets/demo/bot-handoff.gif)

Did the writer actually run the tool? A run can succeed even when the writer's request was refused.
[Rehearse the handoff offline](#diagnose-a-skipped-tool-after-handoff) before changing permissions.

## Why

Single-bot allowlists cannot express planner→writer style specialization. Frameworks
like CrewAI, AutoGen, and LangGraph provide rich handoff graphs; this repo adds a
thin, auditable `HANDOFF:bot_id:summary` directive without rewriting the runner.

## What This Adds

- `BotSpec` registry (`bot_id`, `name`, `allowed_tools`)
- Decision parsing for `HANDOFF:<bot_id>:<summary>`
- Runner switches `active_bot_id` and replaces the live tool allowlist for the rest of that run
- Unknown bots are rejected (`fail`)

## Gap vs CrewAI / AutoGen / LangGraph

| Capability | multi-bot-agentic | CrewAI / AutoGen / LangGraph |
| --- | --- | --- |
| Handoff signal | `HANDOFF:bot_id:summary` text directive | Native agent/node edges |
| Tool isolation | Per-bot frozenset allowlist swap | Role tools / graph node tools |
| Orchestration | Additive ODA loop continuation | Dedicated crew/graph runtime |
| Audit | Event-log `action_result kind=handoff` | Framework-specific traces |

## Diagnose a skipped tool after handoff

The [release crew](../../examples/bots/release-crew.json) gives `checklist` to the planner and `echo`
to the writer. Keep **both** tools registered so a missing implementation cannot explain a skipped
call. Add one run-wide [guardrail](GUARDRAILS_GUIDE.md#configuration-reference) that blocks the
synthetic marker `HOLD` in any tool call. Change only the writer's request across three runs:

1. Ask for the planner's tool with `HOLD`. Which check gets there first?
2. Keep `HOLD` but ask for the writer's own tool.
3. Keep the writer's tool but replace `HOLD` with `READY` to prove the tool can run.

Use one Bash session at the repository root with Python 3.10+. The bundled `ScriptedLLMAdapter`
returns fixed directives instead of calling a live model. No installation, credentials, or network
access are needed. Each invocation creates a new SQLite log under the ignored `demo-output/` directory.

```bash
log="demo-output/handoff-$(python3 -c 'import uuid; print(uuid.uuid4().hex)').sqlite"
PYTHONPATH=src python3 - "$log" <<'PY'
import sys
from contextlib import closing
from pathlib import Path

from multi_bot_agentic.bots import load_bot_registry
from multi_bot_agentic.eval.harness import ScriptedLLMAdapter
from multi_bot_agentic.event_log import SQLiteEventLog
from multi_bot_agentic.guardrails import GuardrailSet
from multi_bot_agentic.runner import AgentRunner
from multi_bot_agentic.safety import SafetyPolicy
from multi_bot_agentic.tools.checklist import ChecklistTool
from multi_bot_agentic.tools.echo import EchoTool

bots = load_bot_registry(Path("examples/bots/release-crew.json"))
tools = {"checklist": ChecklistTool(), "echo": EchoTool()}
checks = GuardrailSet.from_config({"guardrails": [{
    "name": "hold-drafts", "type": "deny_patterns", "patterns": ["HOLD"],
    "stages": ["tool_call"], "action": "block",
}]})
policy = SafetyPolicy(max_steps=8, allowed_tools=frozenset(tools), guardrails=checks)

with closing(SQLiteEventLog(Path(sys.argv[1]))) as log:
    for run_id, request in [
        ("scope", "TOOL:checklist:HOLD"),
        ("blocked", "TOOL:echo:HOLD"),
        ("clear", "TOOL:echo:READY"),
    ]:
        script = ("HANDOFF:writer:draft notes", request, "DONE: finished")
        runner = AgentRunner(
            provider=ScriptedLLMAdapter(script), event_log=log, tools=tools,
            safety_policy=policy, bots=bots, active_bot_id="planner",
        )
        result = runner.run("Draft release notes", run_id=run_id)
        results = [e.payload["tool"] for e in log.list_events(run_id)
                   if e.event_type == "action_result" and e.payload.get("kind") == "tool"]
        print(run_id, runner.active_bot_id, result.state.value, result.steps, results)
PY
```

Expected: run ID, final bot, state, steps and tools with recorded results. The Python process
exits normally even for `blocked`: the tripwire is a run outcome, not a Python exception.

```text
scope writer succeeded 5 []
blocked writer guardrail_tripped 4 []
clear writer succeeded 6 ['echo']
```

### Identify the deciding check

Read the same log without running the tools again:

```bash
for id in scope blocked clear; do
  PYTHONPATH=src python3 -m multi_bot_agentic.cli history --event-log "$log" --run-id "$id"
  PYTHONPATH=src python3 -m multi_bot_agentic.cli replay --event-log "$log" --run-id "$id" \
    --event-type guardrail_result --format text
done
```

In all three histories, step 2 hands off to `writer` and step 3 continues as `writer`. Read
**step 4** alongside the guardrail events, not just the terminal state:

| Run | Step 4 and replay evidence | Operator action |
| --- | --- | --- |
| `scope` | `call_llm` with `model.disallowed-tool-request`; no guardrail row. The next scripted `DONE` explains the success. | Route checklist work to the planner. The writer's allowlist stopped the request before `tool_call`; changing the pattern won't help. |
| `blocked` | `call_tool` with `model.requested-tool`, then `target=echo outcome=tripped` and `guardrail=hold-drafts`. | The decision is not execution. Correct the draft and start a fresh run. Expanding the writer's scope won't clear a content block. |
| `clear` | `echo ok` and `target=echo outcome=passed`. Only this run has an `echo` result. | Use this as the positive control. If the replay row is missing, check that `guardrails=checks` is attached to the policy and the stage is `tool_call`. |

If step 2 fails, check the exact `writer` ID in the registry and the `HANDOFF:<bot_id>:<summary>`
directive. If the run finishes before step 4, restore `max_steps=8`: the budget includes model
calls and the handoff, not just tool executions. Rerun the first block for a fresh log. Keep inputs
synthetic: a tool-call check does **not** screen handoff summaries or redact the raw event log.

The handoff changes tool scope, not the provider. For live model selection, distinguish
[the provider catalogs from the configured defaults](../CONFIGURATION.md#current-model-stack).

## Safety

- Handoffs are only accepted for bots present in the registry.
- After handoff, tools outside the destination bot allowlist are blocked.
- A handoff lasts only for its own run. Every `run()` starts as the constructor's `active_bot_id`
  (here `planner`), so reusing a runner never gives a new run the tools of a bot that an earlier run
  handed off to.
- The active bot is checkpointed, so `AgentRunner.resume(run_id)` keeps the post-handoff scope.
- Step budgets, cancellation, and prompt bounds still apply.
