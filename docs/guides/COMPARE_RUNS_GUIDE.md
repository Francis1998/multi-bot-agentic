# Compare two recorded runs

Two forks both succeeded. Did they do the same work? `compare` shows the first step where
their decisions or outcomes differ. It reads a **closed** SQLite event log, without running
the agent, opening a memory store or calling a provider, tool, or custom guardrail.

![A regular fork matches its parent. A limited fork finishes at step 2 instead of calling checklist.](../../assets/demo/compare-runs.gif)

## Try it offline

From the checkout root, use Bash, Python 3.10+ (`python`) and the default `MULTIBOT_*` settings.
No installation, network, credentials or `.env` file is needed. Only `run` and `fork` below write
to the log. They use synthetic data, the fake provider and the built-in `checklist` tool.

```bash
export PYTHONPATH=src
cli() { python -m multi_bot_agentic.cli "$@"; }
log="demo-output/compare-$(python -c 'import uuid; print(uuid.uuid4().hex)').sqlite"
compare() { cli compare --event-log "$log" "$@"; }

cli run --event-log "$log" --provider fake --goal 'Plan a release' --run-id base
cli fork --event-log "$log" --run-id base --at-step 1 --new-run-id regular --provider fake
cli fork --event-log "$log" --run-id base --at-step 1 --new-run-id limited --max-steps 2 --provider fake

compare --left base --right regular
compare --left regular --right limited
```

The first comparison prints `No differences`: the fork added lineage and a checkpoint, not a
different decision. The second comparison starts with:

```text
left: regular (succeeded) from base after step 1
right: limited (succeeded) from base after step 1
First divergence: step 2
step  field    left                         right
2     action   call_tool                    finish
2     target   checklist                    -
2     rule_id  model.requested-tool         model.done-or-budget
2     outcome  checklist ok                 succeeded
```

The two-step budget **includes** inherited step 1. At step 2 the limited fork must finish,
while the regular fork runs `checklist`. Steps 3 and 4 are `<absent>` on the right.
`-` means a step exists but has no value for that field. A model call that a
[fallback provider](FALLBACK_PROVIDERS_GUIDE.md) answered in only one run differs in `answered_by`. For the recorded explanation,
inspect `cli replay --event-log "$log" --run-id limited --event-type decision --format json`
locally; unlike `compare`, replay can include raw content.

Already ran the [README rehearsal](../../README.md#60-second-quickstart)? From the same shell:

```bash
cli compare --event-log demo-output/release-review/runs.sqlite --left launch --right rollback
```

Look for `model.requested-tool` versus `observe.new-user-goal` at step 2.

## Use a comparison in CI

The default exit status is **0** for a successful comparison, including a difference.
With `--fail-on-change`, a difference returns **1** after printing the report. Input errors
return **2** with a diagnostic on stderr, not a valid report.

```bash
compare --left regular --right limited --format json | python -c '
import json, sys
report = json.load(sys.stdin)
assert not report["equal"] and report["first_divergence_step"] == 2
print(report["differences"][0]["fields"])'

status=0
compare --left regular --right limited --fail-on-change || status=$?
test "$status" -eq 1
```

`left` and `right` identify the runs, final states and immediate fork parents and steps (or
`null` for originals). `differences` is ordered by step. Each entry gives the step, changed
`fields` and both decision summaries. A missing step has `fields: ["presence"]` and a `null`
side. If only the final states differ, `equal` is false but `first_divergence_step` is `null`:
an input guardrail, for example, can stop a run before any decision.

## What the comparison means

- Use any two run IDs in **one** snapshot. [History](RUN_FORK_GUIDE.md) supplies the logical
  steps, including inherited ones. `compare` skips setup step 0 and compares bot, action,
  target, rule ID and summarized outcome by step number. It does not realign later steps
  after an insertion. A proposed `TOOL` or `HANDOFF` is compared by directive; the actual
  target is compared when the runner selects it.
- IDs, lineage, timestamps, checkpoint offsets, goals, arguments, answer text and costs do
  not decide equality. Matching paths do **not** guarantee matching outputs, prices or safety.
  Run, tool, bot and guardrail names may be visible; review them before sharing a report.
  For positional event and payload differences, use [RunReplayDiff](RUN_REPLAY_DIFF_GUIDE.md).
- Keep the file unchanged throughout the comparison. The command uses SQLite read-only,
  immutable mode so it does not initialize a schema or create WAL/SHM files. It refuses
  a `-wal` or `-journal` sidecar rather than silently missing updates. Close writers or
  use a consistent SQLite backup; **never delete sidecars** or copy a live main file alone.
  Check the path and both IDs if the log or run is missing. Each run's event sequence
  must start at 1 and have no gaps. A gap or damaged fork prefix is an input error
  (exit 2); use an intact backup.
- `compare` also returns **2** for back-to-back `decision` events or a malformed decision:
  the action must be recognized and the rule ID nonblank. Model calls, tool calls and
  handoffs need a nonblank target; finish, fail and cancel have no target. Check the
  run ID and sequence on stderr rather than treating a missing report as a match.
  These checks cannot detect every truncated log or prove authenticity.
- [LangGraph checkpoint forks](https://docs.langchain.com/oss/python/langgraph/use-time-travel#fork)
  explore alternatives by continuing execution, which can repeat external calls.
  Here `fork` creates the alternative; `compare` only inspects already recorded evidence.

## Model scope

Public model IDs checked **2026-12-19 Pacific** against the linked catalogs and this project's
[adapter selection](../../src/multi_bot_agentic/config.py). No live calls or access checks were
performed. Comparison reads recorded provider targets, not the model catalog; a model change
behind the same provider is not by itself a path difference.

| Catalog | What the runner actually uses |
| --- | --- |
| [GPT-6.3 Astra](https://developers.openai.com/api/docs/models/gpt-6.3-astra) | `openai` sends text to Chat Completions; `gpt-6.3-astra` is an override, not the `gpt-6.2-sol` default. |
| [Claude Opus 5.5 and Fable 5.2](https://platform.claude.com/docs/en/models/overview#latest-models) | `claude_code` invokes the local CLI in print mode. Selection of `claude-opus-5-5` or `claude-fable-5-2` depends on that CLI and account, not a direct Anthropic API adapter. |
| [Gemini 4 Carbon and Neon](https://aistudio.google.com/docs/models#gemini-4) | `gemini` uses `generateContent`; `gemini-4-carbon` and `gemini-4-neon` are overrides. The default is `gemini-3.8-flash`. |
| [Kimi K3.1 Pro](https://platform.kimi.ai/docs/models.md) | `kimi` defaults to `kimi-k3.1-pro` through Moonshot's Chat Completions endpoint. |

The [recorded transcript](../../assets/demo/compare-runs.txt) contains the two `compare`
calls above. To render it again with `ffmpeg` on `PATH`:

```bash
python scripts/render_terminal_gif.py assets/demo/compare-runs.txt assets/demo/compare-runs.gif \
  --columns 72 --rows 21 --title 'multi-bot-agentic  /  compare  /  two forks, one step budget change'
```
