# Release review: approve a rollback checklist

A release lead has a launch rehearsal on record. They want a rollback draft for the **previous**
billing portal version without altering that record. The planner can use one tool, `checklist`;
a reviewer must see and approve its input before the tool runs. The deliverable is a JSON plan
for review, not a change to a billing system.

**Quick tour:** from the checkout, run `bash scripts/run_demo.sh`. It prints the pending call, plays
the reviewer locally, and leaves a fresh directory containing `runs.sqlite`, `plan.json`, `report.json`,
and `trace.mmd`. To make the decisions yourself instead, follow the steps below.

## Drive the gate yourself

Use one Bash session at the repository root with Python 3.10+ and no custom `MULTIBOT_*` settings.
The runtime has no package dependencies. The function below calls the real CLI straight from `src/`.

```bash
mba() { PYTHONPATH=src MULTIBOT_FAKE_TOOL=checklist MULTIBOT_FAKE_MODEL=fake python -m multi_bot_agentic.cli "$@"; }
packet="demo-output/manual-$(python -c 'from uuid import uuid4; print(uuid4().hex[:8])')"
log="$packet/runs.sqlite"
crew=examples/bots/release-crew.json
mba run --event-log "$log" --run-id launch --provider fake --max-steps 6 --goal "Launch the billing portal"
```

The baseline succeeds in four steps. Branch **after step 1**, when the model has proposed a tool
but has not called it. The new goal must get a fresh decision. The source run's events stay unchanged.

```bash
status=0
mba fork --event-log "$log" --run-id launch --at-step 1 --new-run-id rollback \
  --goal "Rehearse a billing portal rollback" --bot planner --bots "$crew" \
  --provider fake --max-steps 8 --require-approval checklist \
  --output-schema examples/structured-output/launch-plan.schema.json || status=$?
test "$status" -eq 3

mba approvals list --event-log "$log" --run-id rollback
mba report --event-log "$log" --run-id rollback | python -c \
  'import json, sys; r = json.load(sys.stdin)["runs"][0]; print(r["final_state"], r["tool_calls"])'
```

**Stop and inspect:** the exit code `3` means paused, not failed. The pending row names `planner`,
step `3`, tool `checklist`, and the proposed text `Rehearse a billing portal rollback`. The last
command prints `awaiting_approval []`: no tool result has been recorded for the fork. An undecided
`resume` also exits 3; it cannot approve its own call.

```bash
mba approve --event-log "$log" --run-id rollback --by local-reviewer --reason "Checklist draft only" \
  --args '{"text":"the previous billing portal version"}'
mba resume --event-log "$log" --run-id rollback --bots "$crew" --provider fake --max-steps 8 \
  --output-file "$packet/plan.json"
cat "$packet/plan.json"
```

`approve` records the edit; **`resume` executes it**. Supply the trusted registry again: the checkpoint
keeps the bot's ID, not authority to call its old tools. Without the planner in the registry, resume
refuses the run rather than adopting the default tool set. Set the step budget on both commands:
the inherited step and the schema correction count toward the total.

The new plan has five steps. The first is `Define scope for the previous billing portal version`,
while the title is still `Rehearse a billing portal rollback`. The edited tool input and original
goal reached different fields. `risk: "low"` and `owner_count: 5` are example values from the fake
adapter, **not** a risk analysis or a count of people.

## Inspect the evidence

```bash
mba history --event-log "$log" --run-id rollback
mba replay --event-log "$log" --run-id rollback --event-type decision --format json
mba report --event-log "$log" --run-id rollback > "$packet/report.json"
mba trace --event-log "$log" --run-id rollback --format mermaid --output "$packet/trace.mmd"
```

| Observed in the rehearsal | Where to check |
| --- | --- |
| The parent isn't rerun. The fork inherits 10 events through step 1 and begins its own decisions under `planner`. | `history` marks inherited steps with `*`. The report's `runs[0].lineage.parent` names `launch`, `fork_step: 1`, and `inherited_events_verified: true`. |
| The new goal replaces the old directive. The tool proposal isn't permission to execute. | `replay` shows `observe.new-user-goal`, then `model.requested-tool`. Each decision's `payload.rationale` records `observations_used`, `rejected_actions`, and `explanation`. |
| Approval changes what runs. | `runs[0].interrupts[0]` is approved by `local-reviewer`, with `args_edited` and `executed` true. `tool_calls` lists one successful `checklist`; the edited subject appears in `plan.json`. |
| The first answer wasn't JSON. The runtime requests a correction; only the validated answer is published. | History steps 5–7: `output invalid`, `output.invalid-needs-correction`, `succeeded`. The report shows `output.attempts: 2`, `output.valid: true`, and the same document as `plan.json`. |
| No collector or vendor was involved. | `trace.mmd` draws the local approval before the tool and marks the validation attempts. `runs[0].usage` separates three new fake calls from one inherited call; cost is $0. |

The decisions are repeatable. Timestamps, observation IDs, interrupt IDs, and digests of the
individual run aren't. Read `runs.sqlite` with `replay`, `report`, or `trace` to inspect it without
calling a model or tool. The raw log contains goals, observations, and tool content; treat it and
the derived artifacts as local working data, not sanitized records for publication.

## Reviewer guide: from output to code

1. **Authority:** read the [decision rules](../../src/multi_bot_agentic/decision.py) next to the
   [planner's registry entry](../../examples/bots/release-crew.json). The bot switch here is an
   *operator-selected fork*, not the fake model autonomously delegating work.
2. **Lifecycle:** follow the [runner](../../src/multi_bot_agentic/runner.py) and its
   [transition table](../../src/multi_bot_agentic/lifecycle.py). This run uses `created`, `observing`,
   `deciding`, `acting`, `awaiting_approval`, `validating`, and `succeeded`. The other supported states
   are resumable `usage_limit_exceeded` and terminal `failed`, `cancelled`, `output_invalid`, and
   [`guardrail_tripped`](../guides/GUARDRAILS_GUIDE.md#how-it-works).
3. **Storage:** [SQLiteEventLog](../../src/multi_bot_agentic/event_log.py) stores ordered rows keyed
   by `(run_id, seq)` in `events`; checkpoints and approval decisions are events, not separate services.
   `run_leases` handles continuation ownership. The log is not encrypted or tamper-proof. This rehearsal
   does not use a [long-term memory store](../guides/LONG_TERM_MEMORY_GUIDE.md#how-it-works);
   its evidence comes entirely from the run log.
4. **Model boundary:** compare the [fake adapter](../../src/multi_bot_agentic/llm/fake.py) with the
   [adapter constructors](../../src/multi_bot_agentic/config.py). The live choices are `openai`,
   `claude_code`, `gemini`, and `kimi`. This rehearses orchestration, not a vendor connection or model
   quality. `--by` is a local audit label, not an authenticated human identity.
5. **Reproduce the checks:** [the script test](../../tests/test_portfolio_agentic_contract.py) opens the
   generated packet; [the approval tests](../../tests/test_hitl_cli.py) exercise refusal with a missing
   or narrowed scope; [the trace tests](../../tests/test_tracing_cli.py) guard against exporting over
   SQLite's own files.

For a different boundary, [try the bundled MCP release-notes server](USE-CASE-mcp-release-readiness.md).
