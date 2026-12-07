# multi-bot-agentic

[![ci](https://github.com/Francis1998/multi-bot-agentic/actions/workflows/ci.yml/badge.svg)](https://github.com/Francis1998/multi-bot-agentic/actions/workflows/ci.yml)
[![python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12-3776AB)](pyproject.toml)
[![license: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![MCP 2026-07-28 + legacy](https://img.shields.io/badge/MCP-2026--07--28%20%2B%20legacy-6E56CF)](docs/guides/MCP_TOOLS_GUIDE.md)

**A deterministic, auditable orchestrator for multi-bot AI agents.** Models propose, and a rule-based
**Observe → Decide → Act** engine decides. Every decision, tool call, and MCP call is written to a
replayable SQLite event log. It runs fully offline with a deterministic fake provider, and it works with GPT-6.2
Sol and Astra, Claude 5.5 and Fable 5.2, Gemini 4 (Hydrogen, Neon, Carbon) and 3.8 Flash, Kimi K3.1, and any
[Model Context Protocol](https://modelcontextprotocol.io) server. It is a portfolio-quality, local-first reference
implementation.

![MCP tool bridge demo: official MCP servers in both protocol eras, an MCP-calling run, and its replay](assets/demo/mcp-tools.gif)

## Why

- **The model is an input, not the control plane.** LLM output becomes an observation. A deterministic decision
  engine picks the next action and records a `RationaleTrace`: the rule, the observations it used, and the
  actions it rejected.
- **Every run is auditable.** Lifecycle transitions, observations, decisions, and tool and MCP calls are
  persisted per run. `replay`, `report`, and `trace` never call a provider, so postmortems are safe and
  deterministic.
- **Observable where you already look.** `trace` exports any recorded run as an OpenTelemetry GenAI trace for
  Jaeger, Grafana Tempo, or Langfuse, or as a Mermaid sequence diagram of who handed off to whom.
- **Tools are explicit and bounded.** Built-in and MCP tools pass the same allowlist and per-bot scopes. MCP
  calls also get per-call timeouts and result byte caps. Built-in tools run offline and in-process with
  size-limited inputs. A model can only request a tool; the engine decides whether it runs.
- **Provider-neutral.** One adapter interface covers GPT-6.2, the Claude Code CLI, Gemini 4, and Kimi K3.1, and every
  adapter sends parameters that current reasoning models accept.
- **CI-friendly.** The fake provider exercises the real runtime, so lint, types, tests, a smoke run, and
  offline evaluation need no API keys.

## How It Works

```mermaid
flowchart LR
    goal([Goal]) --> observe[Observe]
    observe --> decide{"Decide<br/>deterministic rules<br/>+ rationale trace"}
    decide -->|call_llm| llm["LLM adapter<br/>GPT-6.2 · Claude 5.5 / Fable 5.2 · Gemini 4 · Kimi K3.1 · fake"]
    decide -->|call_tool| tool["Allowlisted tool<br/>built-in or mcp__server__tool"]
    decide -->|gated call_tool| human{{"Human approval<br/>approve · edit · reject"}}
    human -->|approved| tool
    human -->|rejected| observe
    decide -->|handoff| bot["Bot handoff<br/>scoped tool allowlist"]
    decide -->|finish / fail / cancel| done([Terminal state])
    llm --> observe
    tool --> observe
    bot --> observe
    observe -.-> log[("SQLite event log<br/>replay · report · resume · fork · trace")]
    decide -.-> log
    tool -.-> log
```

The model only ever returns text: `TOOL:<name>:<payload>`, `HANDOFF:<bot>:<summary>`, or `DONE:<answer>`. It
never executes anything itself. See [Architecture](docs/ARCHITECTURE.md) and [Safety](docs/SAFETY.md).

![Observe → Decide → Act → Replay animation](docs/demo.gif)

## 60-Second Quickstart

```bash
python -m venv .venv && . .venv/bin/activate
python -m pip install -e ".[dev]"

# Offline run with the deterministic fake provider, then inspect the durable log
multi-bot-agentic run --goal "Create a launch checklist" --provider fake --event-log data/runs.sqlite --run-id demo
multi-bot-agentic replay --event-log data/runs.sqlite --run-id demo --event-type decision --format text
multi-bot-agentic report --event-log data/runs.sqlite --run-id demo

# Export the run as an OpenTelemetry GenAI trace (OTLP/JSON) or a Mermaid sequence diagram
multi-bot-agentic trace --event-log data/runs.sqlite --run-id demo --format mermaid
multi-bot-agentic trace --event-log data/runs.sqlite --run-id demo --otlp-endpoint http://localhost:4318/v1/traces

# Human in the loop: pause before a sensitive tool (exit 3), decide, then resume where it stopped
multi-bot-agentic run --goal "Create a launch checklist" --provider fake --event-log data/runs.sqlite --run-id gated \
  --require-approval checklist
multi-bot-agentic approvals list --event-log data/runs.sqlite
multi-bot-agentic approve --run-id gated --event-log data/runs.sqlite --by alice   # or: reject --reason "..."
multi-bot-agentic resume --run-id gated --event-log data/runs.sqlite

# Structured output: the final answer must be JSON that validates against a schema (invalid answers get correction
# rounds; exit 4 when none validates); the validated document is written to --output-file
multi-bot-agentic run --goal "Plan the agent launch" --provider fake --event-log data/runs.sqlite --run-id plan \
  --output-schema examples/structured-output/launch-plan.schema.json --output-file data/plan.json

# Usage limits: stop at a token or cost budget (exit 5), see what each call used, resume with a higher limit
multi-bot-agentic run --goal "Create a launch checklist" --provider fake --event-log data/runs.sqlite --run-id budget \
  --max-total-tokens 150
multi-bot-agentic replay --event-log data/runs.sqlite --run-id budget --event-type llm_usage --format text
multi-bot-agentic resume --run-id budget --event-log data/runs.sqlite --max-total-tokens 1000

# Time travel: list the forkable steps, then branch the run after step 1 with a new goal
multi-bot-agentic history --event-log data/runs.sqlite --run-id demo
multi-bot-agentic fork --event-log data/runs.sqlite --run-id demo --at-step 1 --new-run-id demo-rollback \
  --goal "Create a rollback checklist" --provider fake

# Tools from an MCP server (bundled demo server, works offline)
multi-bot-agentic mcp-tools --mcp-config examples/mcp/mcp.json
MULTIBOT_FAKE_TOOL=mcp__notes__search_notes multi-bot-agentic run --provider fake \
  --mcp-config examples/mcp/mcp.json --goal "release checklist"
```

To use a real model, export its key and pick the provider, for example
`export OPENAI_API_KEY=... && multi-bot-agentic run --provider openai --goal "..."`. For a full scenario, see the
[release-readiness walkthrough](docs/use-cases/USE-CASE-mcp-release-readiness.md).

**Time-travel forks:** `fork` branches any recorded run after any step into a new run with a new goal,
provider, bot, or step budget. It rebuilds the state from the event log without calling a provider and leaves
the original untouched, and the new run records its lineage
([Run fork guide](docs/guides/RUN_FORK_GUIDE.md)).

![Time-travel fork demo: history of a run, a fork with a new goal, a fork of the fork as another bot, refused forks, lineage, and the fork's trace](assets/demo/run-fork.gif)

**Human-in-the-loop interrupts:** `--require-approval TOOL` pauses a run durably before a sensitive tool call
(state `awaiting_approval`, exit code 3). A human approves, edits the arguments, or rejects with a reason from the
CLI, and `resume` continues exactly where the run stopped: an approved call runs once, a rejection makes the model
re-plan. Every decision is in the event log, `report`, and `trace`
([HITL interrupts guide](docs/guides/HITL_INTERRUPTS_GUIDE.md)).

![HITL interrupts demo: a run pauses before a gated tool, resume is refused until a human decides, an approval with edited arguments runs once, a rejection makes the model re-plan](assets/demo/hitl-interrupts.gif)

**Structured output:** `--output-schema schema.json` makes the final answer a JSON document that must validate
against a JSON Schema. Invalid answers go back to the model with the exact errors (`$.steps: expected at least 3
items, got 1`) for up to `--output-retries` correction rounds; then the run stops in `output_invalid` (exit code 4).
The contract is recorded in the run, so `resume` and `fork` enforce it, and `--output-file` hands the validated
document to the next pipeline step ([Structured output guide](docs/guides/STRUCTURED_OUTPUT_GUIDE.md)).

![Structured output demo: a schema, a run that needs one correction round, the validation events, the output file, a run that exits 4, a fork that rescues it, its trace, and an eval assertion](assets/demo/structured-output.gif)

**Token usage, cost, and hard usage limits:** every model call records the tokens its provider reported and what it
cost (a dated price table for GPT-6.2 Sol and Astra, Gemini 4 Neon, Hydrogen, and Carbon, and Kimi K3.1 Pro;
Claude Code's own cost) as an `llm_usage` event. `--max-requests`, `--max-input-tokens`, `--max-output-tokens`,
`--max-total-tokens`, and `--max-cost-usd` stop a run before or after a model call in the resumable
`usage_limit_exceeded` state (exit code 5), and `resume` with a higher limit continues where it stopped. `report`
shows usage per run, bot, and model; `trace` exports `gen_ai.usage.*` attributes; `eval` fixtures assert token and
cost budgets ([Usage limits guide](docs/guides/USAGE_LIMITS_GUIDE.md)).

![Usage limits demo: a run stops at its token limit, its llm_usage events, a resume refused while still over the limit, a resume with a higher limit, a cost limit, per-run usage in report, and usage notes in the Mermaid trace](assets/demo/usage-limits.gif)

## Feature Map

| Capability | What you get | Code | Docs |
| --- | --- | --- | --- |
| Deterministic ODA loop | Rule-based decisions with rationale traces and an explicit run state machine | `runner.py`, `decision.py`, `lifecycle.py` | [Architecture](docs/ARCHITECTURE.md) |
| Durable event log | Append-only SQLite log per run. `replay` and `report` never call providers | `event_log.py`, `cli.py` | [Replay diff](docs/guides/RUN_REPLAY_DIFF_GUIDE.md) |
| **OpenTelemetry trace export** | `trace` turns any recorded run into OTLP/JSON with GenAI semantic conventions (`invoke_agent`, `chat`, `execute_tool` spans with rationale attributes), pushes it to Jaeger, Tempo, or Langfuse, or draws a Mermaid sequence diagram. Deterministic ids, content off by default | `tracing/` | [Trace export](docs/guides/OTEL_TRACE_EXPORT_GUIDE.md) |
| Checkpoint & resume | Resume an interrupted run; the active bot's tool scope is restored | `checkpoint.py` | [Checkpoint resume](docs/guides/CHECKPOINT_RESUME_GUIDE.md) |
| **Time-travel forks** | `fork` branches any recorded run after any step into a new run, with a new goal, provider, bot, or budget. The state is rebuilt from the log, and bot scopes are re-checked. `history` lists the forkable steps. Lineage shows up in `report`, and `trace` adds a span link to the parent run | `fork.py`, `cli.py` | [Run fork](docs/guides/RUN_FORK_GUIDE.md) |
| Multi-bot handoffs | `HANDOFF:<bot>:<summary>` with per-bot tool allowlists | `bots.py` | [Bot handoff](docs/guides/BOT_HANDOFF_GUIDE.md) |
| **MCP tool bridge** | Tools from any MCP server, with a dual-era (2026-07-28 + legacy) stdio client and no dependencies | `mcp/` | [MCP tools](docs/guides/MCP_TOOLS_GUIDE.md) |
| Provider adapters | GPT-6.2, Claude Code CLI, Gemini 4, Kimi K3.1, and a fake provider, all sending reasoning-safe parameters | `llm/` | [Configuration](docs/CONFIGURATION.md) |
| Safety controls | Step budgets, timeouts, cancellation file, tool allowlists, prompt bounds, usage limits | `safety.py` | [Safety](docs/SAFETY.md) |
| **Human-in-the-loop interrupts** | `--require-approval TOOL[,TOOL]` pauses a run durably before matching tool calls (`awaiting_approval` state, exit 3). `approvals list/show`, `approve [--args JSON]`, and `reject --reason` record who decided what and when; `resume` runs an approved call exactly once or feeds a rejection back so the model re-plans. Shown in `replay`, `report`, `history`, and `trace`. The file-backed gate remains for caller-driven flows | `approval.py`, `runner.py`, `cli.py` | [HITL interrupts](docs/guides/HITL_INTERRUPTS_GUIDE.md), [HITL gate](docs/guides/HITL_APPROVAL_GATE_GUIDE.md) |
| **Structured output** | `--output-schema schema.json` requires a final answer that is a JSON document validating against a JSON Schema (a dependency-free subset with exact error paths; unsupported keywords are refused, never ignored). Invalid answers get correction rounds (`--output-retries`, default 2), then the run stops in `output_invalid` (exit 4). The contract is recorded, so `resume` and `fork` enforce it; `--output-file` writes the output atomically. Shown in `replay`, `report`, `history`, `trace`, and asserted by `eval` (`expected_output`, `output_schema`) | `structured_output.py`, `runner.py`, `cli.py` | [Structured output](docs/guides/STRUCTURED_OUTPUT_GUIDE.md) |
| **Usage & cost limits** | Every model call records normalized provider usage (input, output, cached, reasoning tokens) and its cost from a dated price table (or the provider's own cost) as an `llm_usage` event. `--max-requests`, `--max-*-tokens`, and `--max-cost-usd` are checked before and after each call; a breach stops the run in `usage_limit_exceeded` (exit 5), and `resume` with a higher limit continues. `report` per run/bot/model, `gen_ai.usage.*` in `trace`, eval budgets | `usage.py`, `pricing.py`, `runner.py` | [Usage limits](docs/guides/USAGE_LIMITS_GUIDE.md) |
| Parallel fan-out | Capped, order-preserving task batches | `fanout.py` | [Fan-out](docs/guides/PARALLEL_FANOUT_GUIDE.md) |
| Tool-call hygiene | Rate limits, PII redaction, result truncation, per-bot permissions | `tool_runner.py`, `observation_redactor.py`, `tool_result_truncator.py`, `tool_permission.py` | [Rate limiter](docs/guides/RATE_LIMITED_TOOL_RUNNER_GUIDE.md) |
| Offline evaluation | Golden-path fixtures scored on tool sequence, answer, and structured output | `eval/` | [Eval harness](docs/guides/EVAL_HARNESS_GUIDE.md) |
| 122 built-in tools | Offline, in-process tools for text, JSON, CSV, HTML, MIME, and encodings | `tools/` | [Tools catalog](docs/TOOLS.md) |
| Advisors & guards | 150+ offline HITL guards for multi-bot failure modes | `*_band.py` and friends | [Advisor catalog](docs/ADVISOR_CATALOG.md) |

## Current Model Stack

| Provider (`--provider`) | Adapter | Default | Also current | Credential |
| --- | --- | --- | --- | --- |
| OpenAI (`openai`) | `OpenAIAdapter` | `gpt-6.2-sol` | `gpt-6.2-astra` (flagship), `gpt-6.1-terra`, `gpt-6-luna`; the superseded `gpt-6.1-sol` and `gpt-6-astra` stay available | `OPENAI_API_KEY` |
| Anthropic via Claude Code CLI (`claude_code`) | `ClaudeCodeCLIAdapter` | the CLI's configured model (recommended: `CLAUDE_CODE_COMMAND="claude -p --model claude-opus-5-5"`; keep `-p`, print mode) | `claude-fable-5-2`, `claude-sonnet-5-5`, `claude-haiku-5-5` | local `claude` |
| Google Gemini (`gemini`) | `GeminiAdapter` | `gemini-3.8-flash` | `gemini-4-hydrogen` (Google's recommended upgrade), `gemini-4-neon` (paid tier), `gemini-4-carbon` (strongest reasoning, paid tier), `gemini-3.5-flash-lite` | `GEMINI_API_KEY` |
| Kimi / Moonshot (`kimi`) | `KimiAdapter` | `kimi-k3.1-pro` | `kimi-k3.1-pro-highspeed`, `kimi-k3` | `KIMI_API_KEY` |
| Deterministic (`fake`) | `FakeLLMAdapter` | offline, used by CI | n/a | none |

Verified on 2026-12-06 against the [OpenAI](https://developers.openai.com/api/docs/models),
[Anthropic](https://platform.claude.com/docs/en/models/overview), [Google](https://aistudio.google.com/docs/models),
and [Moonshot](https://platform.kimi.ai/docs/models.md) model pages. GPT-6.2 Sol (2026-11-17) replaces GPT-6.1 Sol as
the OpenAI default at the same price, and Gemini 4 Neon (2026-11-18) joins the Gemini 4 lineup; their limits and
prices are in [Configuration › GPT-6.2 and Gemini 4 Neon](docs/CONFIGURATION.md#gpt-62-and-gemini-4-neon). The Gemini
default stays on 3.8 Flash for now; [Configuration › Gemini default](docs/CONFIGURATION.md#gemini-default) explains
why and how to switch to Hydrogen or Neon.

> **Gemini 4 Argon is deprecated** (Google, 2026-12-01). From 2026-12-15 every `gemini-4-argon` request is served by
> Gemini 4 Carbon at the same $4 / $20 per 1M price, so `GEMINI_MODEL=gemini-4-argon` keeps working (and stays priced
> for `--max-cost-usd`), but Carbon can think longer per request. Switch to `gemini-4-carbon`, or to `gemini-4-neon` for
> faster, cheaper turns. This change, the Gemini 2.5 routing, and the Claude Sonnet 4.5 retirement are in
> [Configuration › Model lifecycle](docs/CONFIGURATION.md#model-lifecycle).
Every adapter normalizes output into `ModelOutput`, which the runner treats as an observation. `OPENAI_BASE_URL`
points the OpenAI adapter at any OpenAI-compatible Chat Completions gateway. No adapter sends `temperature`, `top_p`,
or `top_k`: current GPT-6.2, Claude 5.5 and Fable 5.2, Gemini 4 and 3.x Flash, and Kimi K3.1 models reject, fix, or
ignore them. The OpenAI adapter also sends no reasoning effort and no native tools, so GPT-6.2, which rejects effort
`none` and calls native tools only through the Responses API, works over Chat Completions
([parameter rules](docs/CONFIGURATION.md#provider-parameter-rules)).

## Documentation Map

- **Start:** [Quickstart](docs/QUICKSTART.md), [Configuration](docs/CONFIGURATION.md) (model stack, MCP, safety
  settings), and the [release-readiness walkthrough](docs/use-cases/USE-CASE-mcp-release-readiness.md)
- **Concepts:** [Architecture](docs/ARCHITECTURE.md), [Safety](docs/SAFETY.md)
- **Core guides:** [MCP tools](docs/guides/MCP_TOOLS_GUIDE.md),
  [OpenTelemetry trace export](docs/guides/OTEL_TRACE_EXPORT_GUIDE.md),
  [Bot handoff](docs/guides/BOT_HANDOFF_GUIDE.md),
  [Checkpoint resume](docs/guides/CHECKPOINT_RESUME_GUIDE.md),
  [Run fork (time travel)](docs/guides/RUN_FORK_GUIDE.md),
  [Human-in-the-loop interrupts](docs/guides/HITL_INTERRUPTS_GUIDE.md),
  [Usage & cost limits](docs/guides/USAGE_LIMITS_GUIDE.md),
  [HITL approval gate](docs/guides/HITL_APPROVAL_GATE_GUIDE.md),
  [Structured output](docs/guides/STRUCTURED_OUTPUT_GUIDE.md),
  [Parallel fan-out](docs/guides/PARALLEL_FANOUT_GUIDE.md),
  [Eval harness](docs/guides/EVAL_HARNESS_GUIDE.md),
  [Rate-limited tool runner](docs/guides/RATE_LIMITED_TOOL_RUNNER_GUIDE.md),
  [Observation redactor](docs/guides/OBSERVATION_REDACTOR_GUIDE.md)
- **Catalogs:** [Built-in tools](docs/TOOLS.md), [Advisor & guard catalog](docs/ADVISOR_CATALOG.md),
  [All guides](docs/guides/), [Use cases](docs/use-cases/README.md)
- **Project:** [CHANGELOG](CHANGELOG.md) and demo assets ([`assets/demo/`](assets/demo/); `docs/demo.gif` is
  rendered by `scripts/render_demo_gif.py`, tool-guide demos by `scripts/render_guide_demos.py`, and
  `docs/demo.svg` is a static architecture card)

## Use Cases

These are the problems the project was built for. Each one is explained in
[Problems this solves](docs/use-cases/PROBLEMS_THIS_SOLVES.md), and the
[issue index](docs/use-cases/README.md) links regression stories from real fixes.

1. "My agent did something, but I can't explain why." Rationale traces and replay answer that.
2. "I don't want the model executing tools directly." Text directives go through an allowlisted engine.
3. "The same agent flow must work across GPT-6.2, Claude, Gemini, and Kimi." One adapter interface covers them.
4. "I need a safe demo path without API keys." The deterministic fake provider runs the real runtime.
5. "Runs fail silently or leave no audit trail." Every run gets a durable SQLite event log plus `report`.
6. "The agent loops or burns tokens." Step budgets, timeouts, and cancellation stop it.
7. "I want to compare providers without rewriting orchestration." Swap `--provider`; nothing else changes.
8. "Agents should produce artifacts, not just chat." Allowlisted tools with recorded results do the work.
9. "I need a clean example of agent architecture." Each module has one clear job.
10. "CI must prove the agent works without credentials." `scripts/check.sh` runs on Python 3.10–3.12.
11. "I want to see agent runs in our tracing backend, not a terminal." `trace` exports OpenTelemetry GenAI spans.
12. "I want to retry from the middle of a run with another goal, bot, or provider, without re-running the start."
    `fork` branches any recorded step into a new run.
13. "A person must sign off before the agent deploys, pays, or writes." `--require-approval` pauses the run before
    the call; `approve`/`reject` and `resume` continue it, with every decision audited.
14. "The next step of my pipeline needs JSON, not prose." `--output-schema` validates the final answer, corrects it
    with the model, and writes it with `--output-file`, or exits 4.

## Repository Layout

```text
src/multi_bot_agentic/   runtime, decision engine, event log, adapters (llm/), tools (tools/), MCP bridge (mcp/),
                         trace export (tracing/)
tests/                   deterministic unit and integration tests (MCP server fixtures in tests/fixtures/mcp/)
examples/mcp/            demo MCP server and mcpServers configs (bundled + official servers)
examples/structured-output/  output schema used by the structured-output guide and check.sh
scripts/                 check, demo, and GIF rendering scripts
migrations/              sqlite schema scaffold
docs/                    architecture, safety, configuration, quickstart, guides, catalogs, use cases
.github/workflows/       CI for lint, format, typecheck, tests, demo smoke
```

## Verification

```bash
scripts/check.sh
```

`scripts/check.sh` runs `ruff check`, `ruff format --check`, `mypy src tests`, `pytest`, and a fake-provider
smoke run with replay, report, and trace (OTLP/JSON and Mermaid), then lists its steps with `history`, forks it,
and reports and traces the fork, pauses a run at a human-approval interrupt, approves it, and resumes it, and
runs with an output schema (one correction round, a validated output file) and checks that a run without
correction rounds exits 4, and finally stops a run at a token limit (exit 5) and resumes it with a higher one. CI
runs the same script on Python 3.10, 3.11, and 3.12. For a richer local demo, run `scripts/run_demo.sh`.

## Contributing

- Run `scripts/check.sh` before pushing. It's exactly what CI runs.
- **New advisor, guard, or limiter entries go in [`docs/ADVISOR_CATALOG.md`](docs/ADVISOR_CATALOG.md), not in
  this README.** Use a `### ClassName` heading, a demo GIF, a one-paragraph summary, and a guide link.
- New built-in tools need four things: registration in `build_default_tools()`, an entry in the
  `SafetyPolicy.allowed_tools` default, an entry in [`docs/TOOLS.md`](docs/TOOLS.md), and a guide in
  `docs/guides/`.
- A tool guide's demo GIF shows its own example running. Give the guide a self-contained python code block that
  prints its result and embed `![<name> demo](../../assets/demo/<name>.gif)`. Then run
  `python scripts/render_guide_demos.py` (stdlib only, offline). It runs every example whose GIF is missing or a
  placeholder and draws the code and its real output. To redraw one guide's GIF after you edit its example,
  pass the guide's path. `tests/test_demo_gifs_real.py` fails on any missing, corrupt, or placeholder GIF that a
  README or docs page embeds.
- Keep this README a short showcase. Link new guides from the Documentation Map only if they're core.

## License

MIT. See [LICENSE](LICENSE).
