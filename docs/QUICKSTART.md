# Quickstart

## Run The Scripted Demo

From the checkout, run `bash scripts/run_demo.sh` with Bash and Python 3.10+ (`python`). No install,
`.env`, or model key is required. The script creates a fresh packet under `demo-output/`: a rollback
plan, its SQLite log, a report, and a Mermaid trace. It simulates local sign-off; it never deploys
anything. [Follow the same run manually](use-cases/USE-CASE-gated-rollback.md) to stop at the gate
and inspect the planner's proposed input before approving it.

## Install

```bash
python -m venv .venv
. .venv/bin/activate
python -m pip install -e ".[dev]"
```

## Verify

```bash
scripts/check.sh
```

## Run A Deterministic Demo

```bash
multi-bot-agentic run \
  --goal "Create a launch checklist for an AI agent platform" \
  --provider fake \
  --event-log data/runs.sqlite
```

Each `run` records a new run under a fresh id, or under the `--run-id` you pass. An id the log already holds is
refused with one `error: run <id> already exists in event log data/runs.sqlite; choose a new --run-id (resume
continues an interrupted run)` line and exit code 2, and nothing is written, so repeating a command never mixes a
second run into a recorded one.

## Replay The Durable Event Log

```bash
multi-bot-agentic replay --event-log data/runs.sqlite
multi-bot-agentic replay --event-log data/runs.sqlite --format text
multi-bot-agentic replay --event-log data/runs.sqlite --event-type decision --format text
multi-bot-agentic report --event-log data/runs.sqlite
```

These commands only read the log. If the `--event-log` path does not exist, they print
`error: event log not found: <path>` and exit with code `2` instead of creating an empty log, as do `resume`,
`history`, `trace`, `view`, and `fork`. Only `run` and `eval` create a log.

`replay` and `report` read every run, or one run with `--run-id`. A `--run-id` that the log doesn't hold
is an error in every command that takes one (`replay`, `report`, `resume`, `history`, `trace`, and
`fork`): one `error: run <id> not found in event log data/runs.sqlite (recent runs: ...)` line on stderr
that names the log's five most recently active runs, exit code 2, and nothing written. A
`replay --event-type` filter that matches no events prints nothing and exits 0.

## Open A Run In A Browser

```bash
multi-bot-agentic view --event-log data/runs.sqlite --output demo-output/run.html
```

The page is one file that opens offline: why the run stopped, every step, and its tokens and cost. Prompts, outputs,
and tool payloads are only included with `--include-content`, redacted. See the
[HTML Run Viewer Guide](guides/HTML_RUN_VIEWER_GUIDE.md).

## Export A Run As A Trace

```bash
# Mermaid sequence diagram (GitHub renders it inside a mermaid code block)
multi-bot-agentic trace --event-log data/runs.sqlite --format mermaid

# OpenTelemetry GenAI trace as OTLP/JSON, printed or written to a file
multi-bot-agentic trace --event-log data/runs.sqlite --output demo-output/trace.json

# Push it to an OTLP/HTTP endpoint, for example Jaeger
docker run --rm -p 16686:16686 -p 4318:4318 cr.jaegertracing.io/jaegertracing/jaeger:2.23.0
multi-bot-agentic trace --event-log data/runs.sqlite --otlp-endpoint http://localhost:4318/v1/traces
```

Without `--run-id`, `trace` exports the most recently active run. Prompts, outputs, and tool payloads are only
included with `--include-content`, and are redacted. See
[OpenTelemetry Trace Export Guide](guides/OTEL_TRACE_EXPORT_GUIDE.md).

## Branch A Run (Time Travel)

```bash
# Steps of a recorded run, and the ones a fork can continue after
multi-bot-agentic history --event-log data/runs.sqlite --run-id <run-id>

# Preview, then run, a fork after step 1 with a new goal (the source run is not modified)
multi-bot-agentic fork --event-log data/runs.sqlite --run-id <run-id> --at-step 1 --new-run-id rollback \
  --goal "Create a rollback checklist" --provider fake --dry-run
multi-bot-agentic fork --event-log data/runs.sqlite --run-id <run-id> --at-step 1 --new-run-id rollback \
  --goal "Create a rollback checklist" --provider fake
multi-bot-agentic report --event-log data/runs.sqlite --run-id rollback
```

`run` prints the run id (pass `--run-id` to choose one). See [Run Fork Guide](guides/RUN_FORK_GUIDE.md).

## Pause For Human Approval

```bash
# The run stops before calling `checklist` and exits with code 3
multi-bot-agentic run --goal "Create a launch checklist" --provider fake --event-log data/runs.sqlite \
  --run-id gated --require-approval checklist

# See what it waits for, decide (approve, optionally editing the arguments, or reject with a reason), resume
multi-bot-agentic approvals list --event-log data/runs.sqlite
multi-bot-agentic approve --run-id gated --event-log data/runs.sqlite --args '{"text": "Create a rollback checklist"}'
multi-bot-agentic resume --run-id gated --event-log data/runs.sqlite
```

See the [Human-in-the-Loop Interrupts Guide](guides/HITL_INTERRUPTS_GUIDE.md).

## Require A JSON Final Answer

```bash
# The final answer must validate against the schema; the fake provider needs one correction round (exit 0)
multi-bot-agentic run --goal "Plan the agent launch" --provider fake --event-log data/runs.sqlite --run-id plan \
  --output-schema examples/structured-output/launch-plan.schema.json --output-file data/plan.json

# The failed check, the correction decision, and the validated output
multi-bot-agentic replay --event-log data/runs.sqlite --run-id plan --format text | grep -E "validating|correction"
cat data/plan.json

# Without correction rounds the run stops in output_invalid and exits with code 4
multi-bot-agentic run --goal "Plan the agent launch" --provider fake --event-log data/runs.sqlite --run-id strict \
  --output-schema examples/structured-output/launch-plan.schema.json --output-retries 0
```

See the [Structured Output Guide](guides/STRUCTURED_OUTPUT_GUIDE.md).

## Cap Tokens And Cost

```bash
# The run stops in usage_limit_exceeded once its tokens exceed the cap, and exits with code 5
multi-bot-agentic run --goal "Create a launch checklist" --provider fake --event-log data/runs.sqlite \
  --run-id budget --max-total-tokens 150

# What each model call used and cost, then continue with a higher limit
multi-bot-agentic replay --event-log data/runs.sqlite --run-id budget --event-type llm_usage --format text
multi-bot-agentic resume --run-id budget --event-log data/runs.sqlite --max-total-tokens 1000

# Rehearse a dollar cap offline: price the fake provider's usage as GPT-6.2 Sol
MULTIBOT_FAKE_MODEL=gpt-6.2-sol multi-bot-agentic run --goal "Create a launch checklist" --provider fake \
  --event-log data/runs.sqlite --run-id priced --max-cost-usd 0.0003
multi-bot-agentic report --event-log data/runs.sqlite --run-id priced
```

See the [Usage Limits Guide](guides/USAGE_LIMITS_GUIDE.md).

## Remember Facts Across Runs

```bash
# Run 1 stores a preference in the memory store; run 2 recalls it (the fake provider calls the named tool)
MULTIBOT_FAKE_TOOL=memory_put multi-bot-agentic run --provider fake --event-log data/runs.sqlite \
  --memory-db data/memory.sqlite --run-id mem-1 --goal "Remember: the user prefers concise answers as Markdown tables"
MULTIBOT_FAKE_TOOL=memory_search multi-bot-agentic run --provider fake --event-log data/runs.sqlite \
  --memory-db data/memory.sqlite --run-id mem-2 --goal "How does the user like answers formatted?"

# The store with provenance and history, and the read run 2 recorded
multi-bot-agentic memory search "markdown tables" --memory-db data/memory.sqlite
multi-bot-agentic replay --event-log data/runs.sqlite --run-id mem-2 --event-type memory_read --format text
```

See the [Long-Term Memory Guide](guides/LONG_TERM_MEMORY_GUIDE.md).

## Load a Skill

```bash
# Check the example skill, then let the fake provider load it and read the file its instructions name
multi-bot-agentic skills validate examples/skills
MULTIBOT_FAKE_TOOL=load_skill multi-bot-agentic run --provider fake --event-log data/runs.sqlite \
  --skills examples/skills --run-id skill-1 --goal "Write the release notes for 2.4"
multi-bot-agentic replay --event-log data/runs.sqlite --run-id skill-1 --event-type skill_load --format text
```

See the [Agent Skills Guide](guides/AGENT_SKILLS_GUIDE.md).

## Add Guardrails

```bash
# The fake model asks to read ../.env: the docs-only guardrail rejects the call and the model re-plans (exit 0)
MULTIBOT_FAKE_TOOL=readonly_file multi-bot-agentic run --goal "../.env" --provider fake \
  --event-log data/runs.sqlite --run-id guarded --guardrails examples/guardrails/guardrails.json
multi-bot-agentic replay --event-log data/runs.sqlite --run-id guarded --event-type guardrail_result --format text

# A final answer that carries an email address trips the output guardrail: state guardrail_tripped, exit code 6
multi-bot-agentic run --goal "Plan the launch and send the plan to ops@example.com" --provider fake \
  --event-log data/runs.sqlite --run-id leak --guardrails examples/guardrails/guardrails.json \
  --output-schema examples/structured-output/launch-plan.schema.json
multi-bot-agentic history --event-log data/runs.sqlite --run-id leak
```

See the [Guardrails Guide](guides/GUARDRAILS_GUIDE.md).

## Let Another Agent Call This One

```bash
# Serve the agent over A2A 1.0 on http://127.0.0.1:8765/ (Ctrl+C stops it)
multi-bot-agentic a2a serve --provider fake --event-log data/runs.sqlite

# In another terminal: its card, and one message that starts one run
curl -s http://127.0.0.1:8765/.well-known/agent-card.json
curl -s http://127.0.0.1:8765/ -H 'Content-Type: application/json' -H 'A2A-Version: 1.0' -d '{
  "jsonrpc": "2.0", "id": 1, "method": "SendMessage",
  "params": {"message": {"messageId": "m1", "role": "ROLE_USER", "parts": [{"text": "Plan the launch"}]}}}'
```

See the [A2A Server Guide](guides/A2A_SERVER_GUIDE.md).

## Regenerate The README GIF

```bash
python scripts/render_demo_gif.py
```

The renderer uses stdlib Python for pixel frames and `ffmpeg` to stitch them into `docs/demo.gif`.

## Regenerate Tool-Guide Demo GIFs

```bash
python scripts/render_guide_demos.py --list   # embedded GIFs that are missing or placeholders
python scripts/render_guide_demos.py          # render them
python scripts/render_guide_demos.py docs/guides/BASE58_TOOL_GUIDE.md  # redraw one guide's GIF
```

Each GIF is a terminal transcript of the guide's first python example, run for real with `PYTHONPATH=src`,
a timeout, and sockets disabled. The script uses only the standard library (no `ffmpeg`). An example that fails
or prints nothing is reported as a docs bug instead of being drawn.

## Try A Live Provider

```bash
export OPENAI_API_KEY=...
multi-bot-agentic run \
  --goal "Return DONE: with a short release checklist" \
  --provider openai \
  --max-steps 4
```

Current defaults: `gpt-6.2-sol` (OpenAI), `gemini-3.8-flash` (Gemini), and `kimi-k3.1-pro` (Kimi). Set
`OPENAI_MODEL=gpt-6.3-astra` for OpenAI's flagship. For Claude Code, choose the model with
`CLAUDE_CODE_COMMAND="claude -p --model claude-opus-5-5"` (or `claude-fable-5-2` for demanding long-horizon work,
`claude-sonnet-5-5` for speed). Keep `-p` (print mode): plain `claude` starts an interactive session and cannot
answer the prompt piped to it. Override any default with `OPENAI_MODEL`, `GEMINI_MODEL`, or `KIMI_MODEL`. Before
switching Gemini to `gemini-helium` or `gemini-4-neon`, read [Gemini default](CONFIGURATION.md#gemini-default).
See [Configuration](CONFIGURATION.md#current-model-stack).

Live providers are not required for tests or CI.
