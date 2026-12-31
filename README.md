# multi-bot-agentic

[![ci](https://github.com/Francis1998/multi-bot-agentic/actions/workflows/ci.yml/badge.svg)](https://github.com/Francis1998/multi-bot-agentic/actions/workflows/ci.yml)
[![Security Scan](https://github.com/Francis1998/multi-bot-agentic/actions/workflows/security.yml/badge.svg)](https://github.com/Francis1998/multi-bot-agentic/actions/workflows/security.yml)
[![python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12-3776AB)](pyproject.toml)
[![license: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![MCP 2026-07-28 + legacy](https://img.shields.io/badge/MCP-2026--07--28%20%2B%20legacy-6E56CF)](docs/guides/MCP_TOOLS_GUIDE.md)

**Models propose; the runner decides.** A Python Observe → Decide → Act loop turns model text into
rule-checked actions and records the reasons in SQLite. You can inspect a decision, stop before a tool
runs, and continue in a different process without losing the evidence.

## 60-Second Quickstart

**Rehearse a billing portal rollback.** Keep the original launch run, fork it as a planner that
can only call `checklist`, and require sign-off. The demo plays the local reviewer: it edits the
checklist subject, approves the call, and resumes. The fake model's first final answer isn't JSON;
watch the real runner reject it and produce a schema-validated plan on the second attempt.

From the checkout, with Bash and Python 3.10+ on `PATH` (`python`). **No install, `.env`, API key,
MCP server, or network is needed.** Use a shell with default `MULTIBOT_*` safety settings.

```bash
bash scripts/run_demo.sh demo-output/release-review
PYTHONPATH=src python -m multi_bot_agentic.cli replay \
  --event-log demo-output/release-review/runs.sqlite --run-id rollback --event-type decision --format text
```

Three rows from that replay:

```text
033 deciding   decision action=call_tool rule=model.requested-tool
079 deciding   decision action=call_llm rule=output.invalid-needs-correction
096 deciding   decision action=finish rule=model.done-or-budget
```

Open `demo-output/release-review/`:

| File | What to check |
| --- | --- |
| `plan.json` | The first step is **“Define scope for the previous billing portal version”**: the tool used the *edited* arguments. This is a draft, not a deployment. |
| `report.json` | `rollback` succeeded after the gate; one `checklist` call, two output attempts, and a verified inherited prefix from `launch`. |
| `trace.mmd` | A Mermaid sequence diagram of the planner, the local approval, the tool, and the correction round. |
| `runs.sqlite` | The source for all three views. `replay --format json` includes each decision's observation IDs, explanation, and rejected alternatives. |

The directory must be new. For another rehearsal, omit the directory argument and the script prints a
fresh path. **Only the model replies and human sign-off are scripted**; the engine, tool, validation,
checkpoints, and event log run locally. [Drive the gate yourself and follow the evidence into the code](docs/use-cases/USE-CASE-gated-rollback.md).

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
- **Provider-neutral.** The runner consumes the same `ModelOutput` from OpenAI, the Claude Code CLI,
  Gemini, Kimi/Moonshot, or the fake. The offline demo doesn't make a claim about live model quality.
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
never executes anything itself. Optional [guardrails](docs/guides/GUARDRAILS_GUIDE.md) check the goal, every tool call
and tool result, and the final answer on the way. See [Architecture](docs/ARCHITECTURE.md) and [Safety](docs/SAFETY.md).

![Observe → Decide → Act → Replay animation](docs/demo.gif)

**Long-term memory across runs:** `--memory-db` gives bots scoped, redacted memory that they search and write through
`memory_*` tools, with provenance (run, step, bot, event) and a version history. Every recall is recorded in the event
log, so `replay` shows it and a `fork` reuses it after the store has changed
([Long-term memory guide](docs/guides/LONG_TERM_MEMORY_GUIDE.md)).

![Long-term memory demo: run 1 stores a preference, run 2 recalls it, memory search shows its provenance, replay shows the recorded read, a human changes the memory, a fork of run 2 reuses the recorded read, and memory show lists the version history](assets/demo/long-term-memory.gif)

## Feature Map

| Capability | What you get | Code | Docs |
| --- | --- | --- | --- |
| Deterministic ODA loop | Rule-based decisions with rationale traces and an explicit run state machine | `runner.py`, `decision.py`, `lifecycle.py` | [Architecture](docs/ARCHITECTURE.md) |
| Durable event log | Append-only SQLite log per run. `replay` and `report` never call providers | `event_log.py`, `cli.py` | [Replay diff](docs/guides/RUN_REPLAY_DIFF_GUIDE.md) |
| **OpenTelemetry trace export** | `trace` turns any recorded run into OTLP/JSON with GenAI semantic conventions (`invoke_agent`, `chat`, `execute_tool` spans with rationale attributes), pushes it to Jaeger, Tempo, or Langfuse, or draws a Mermaid sequence diagram. Deterministic ids, content off by default | `tracing/` | [Trace export](docs/guides/OTEL_TRACE_EXPORT_GUIDE.md) |
| **HTML run viewer** | `view` writes any recorded run, finished or not, as one HTML page: why it stopped or whom it waits for, every step with its rule, calls, approvals, and guardrails, and running tokens and cost. Opens offline, without a server, an account, or JavaScript. Content off by default | `html_view.py`, `cli.py` | [HTML run viewer](docs/guides/HTML_RUN_VIEWER_GUIDE.md) ([demo GIF](assets/demo/html-run-viewer.gif)) |
| Checkpoint & resume | Resume an interrupted run; the active bot's tool scope is restored | `checkpoint.py` | [Checkpoint resume](docs/guides/CHECKPOINT_RESUME_GUIDE.md) |
| **Time-travel forks** | `fork` branches any recorded run after any step into a new run, with a new goal, provider, bot, or budget. The state is rebuilt from the log, and bot scopes are re-checked. `history` lists the forkable steps. Lineage shows up in `report`, and `trace` adds a span link to the parent run | `fork.py`, `cli.py` | [Run fork](docs/guides/RUN_FORK_GUIDE.md) |
| **Compare recorded runs** | `compare` shows where two decision paths first diverge, with rules, actions and outcomes side by side. Read-only, with JSON and an optional CI exit code | `compare.py`, `cli.py` | [Compare two forks offline](docs/guides/COMPARE_RUNS_GUIDE.md) |
| Multi-bot handoffs | `HANDOFF:<bot>:<summary>` with per-bot tool allowlists | `bots.py` | [Bot handoff](docs/guides/BOT_HANDOFF_GUIDE.md) |
| **MCP tool bridge** | Tools from configured stdio servers, with a dual-era (2026-07-28 + legacy) client and no dependencies | `mcp/` | [MCP tools](docs/guides/MCP_TOOLS_GUIDE.md) |
| Provider adapters | GPT-6.2, Claude Code CLI, Gemini 4, Kimi K3.1, and a fake provider, all sending reasoning-safe parameters | `llm/` | [Configuration](docs/CONFIGURATION.md) |
| **Fallback providers** | `--fallback-provider NAME` (repeatable) sends a model call that failed with a connection error, a timeout, or HTTP 408, 429, or 5xx to the next provider. Bad requests, bad keys, guardrails, and limits still stop the run. Each failed attempt is an `llm_attempt_failed` event and counts toward `--max-requests`; `report`, `history`, `trace`, and `compare` show who answered | `llm/fallback.py`, `runner.py` | [Fallback providers](docs/guides/FALLBACK_PROVIDERS_GUIDE.md) ([demo GIF](assets/demo/fallback-providers.gif)) |
| Safety controls | Step budgets, provider timeouts, cancellation file, tool allowlists, goal-size bounds, usage limits, guardrails | `safety.py` | [Safety](docs/SAFETY.md) |
| **Human-in-the-loop interrupts** | `--require-approval TOOL[,TOOL]` pauses a run durably before matching tool calls (`awaiting_approval` state, exit 3). `approvals list/show`, `approve [--args JSON]`, and `reject --reason` record who decided what and when; `resume` runs an approved call exactly once or feeds a rejection back so the model re-plans. Shown in `replay`, `report`, `history`, and `trace`. The file-backed gate remains for caller-driven flows | `approval.py`, `runner.py`, `cli.py` | [HITL interrupts](docs/guides/HITL_INTERRUPTS_GUIDE.md), [HITL gate](docs/guides/HITL_APPROVAL_GATE_GUIDE.md) |
| **Overdue approvals** | `approvals overdue --min-age-seconds 900` shows pending calls waiting at least 15 minutes, oldest first. Read-only text or JSON, no arguments, exit 1 when a reviewer is needed | `approval_inbox.py`, `cli.py` | [Check the approval queue](docs/guides/APPROVALS_OVERDUE_GUIDE.md) ([demo GIF](assets/demo/approvals-overdue.gif)) |
| **Structured output** | `--output-schema schema.json` requires a final answer that is a JSON document validating against a JSON Schema (a dependency-free subset with exact error paths; unsupported keywords are refused, never ignored). Invalid answers get correction rounds (`--output-retries`, default 2), then the run stops in `output_invalid` (exit 4). The contract is recorded, so `resume` and `fork` enforce it; `--output-file` writes the output atomically. Shown in `replay`, `report`, `history`, `trace`, and asserted by `eval` (`expected_output`, `output_schema`) | `structured_output.py`, `runner.py`, `cli.py` | [Structured output](docs/guides/STRUCTURED_OUTPUT_GUIDE.md) |
| **Usage & cost limits** | Every model call records normalized provider usage (input, output, cached, reasoning tokens) and its cost from a dated price table (or the provider's own cost) as an `llm_usage` event. `--max-requests`, `--max-*-tokens`, and `--max-cost-usd` are checked before and after each call; a breach stops the run in `usage_limit_exceeded` (exit 5), and `resume` with a higher limit continues. `report` per run/bot/model, `gen_ai.usage.*` in `trace`, eval budgets | `usage.py`, `pricing.py`, `runner.py` | [Usage limits](docs/guides/USAGE_LIMITS_GUIDE.md) |
| **Long-term memory** | `--memory-db` opens a namespaced SQLite memory store shared across runs: `memory_search` (FTS5/BM25, deterministic ties), `memory_get`, `memory_put`, and `memory_delete` tools under the allowlist, approval gates, and `{bot}`/`{run}` namespace scopes; versions and history, TTLs, provenance (run, step, bot, event), redaction on write. Reads are recorded (`memory_read`), so `replay` shows them and forks reuse them; `memory list/search/show/put/delete/export/import/prune` for humans; `report` and `trace` show memory use | `memory/`, `runner.py` | [Long-term memory](docs/guides/LONG_TERM_MEMORY_GUIDE.md) |
| **Guardrails** | `--guardrails FILE` checks the goal, every tool call (before approval and execution), every tool result (before the model sees it), and the final answer with deterministic built-ins (`deny_patterns`, `max_chars`, `pii`, `secrets`, `tool_args` path/URL allowlists, `json_schema`) and `custom` `module:function` checks. `block` stops the run in `guardrail_tripped` (exit 6, a blocked tool result is withheld), `reject_call` makes the model re-plan, `warn` records. Fail-closed on errors; every check is a `guardrail_result` event; recorded in the run for `resume` and `fork`; in `replay`, `report`, `history`, `trace`, and `eval` (`expected_guardrails`) | `guardrails.py`, `runner.py`, `cli.py` | [Guardrails](docs/guides/GUARDRAILS_GUIDE.md) ([demo GIF](assets/demo/guardrails.gif)) |
| **Agent Skills** | `--skills DIR` offers folders in the open [`SKILL.md` format](https://agentskills.io/specification). The model sees names and descriptions, loads one skill's instructions with `load_skill`, and reads its files with `read_skill_file`. Nothing is executed, no tool is granted, and symlinks are refused. The log keeps the loaded text, so `resume` and `fork` do not depend on the files | `skills/` | [Agent Skills](docs/guides/AGENT_SKILLS_GUIDE.md) |
| **A2A server** | `a2a serve` lets agents built with other frameworks call this one over the open [Agent2Agent protocol](https://a2a-protocol.org), version 1.0 (JSON-RPC: `SendMessage`, `GetTask`, `CancelTask`). Every message starts one durable run whose id is the task id, so `report`, `replay`, and `trace` work on it and a task can be read after a restart. An approval pause shows as auth-required and continues once a human decides. Loopback by default; a bearer token is required on any other address; callers never choose the provider, tools, limits, or files | `a2a/` | [A2A server](docs/guides/A2A_SERVER_GUIDE.md) ([demo GIF](assets/demo/a2a-server.gif)) |
| **Sub-agent delegation** | Agents-as-Tools (`SubagentDelegationTool`, `TOOL:delegate:<specialist>::<goal>`): a manager delegates focused subtasks to isolated specialist `AgentRunner`s with scoped `allowed_tools`, per-specialist providers and `UsageLimits`, `max_depth` caps, cycle detection before any child LLM call, shared SQLite parent-child lineage (`subagent_delegated`/`subagent_completed`), and offline ASCII / Mermaid tree export | `delegation.py`, `models.py` | [Sub-agent delegation](docs/guides/SUBAGENT_DELEGATION_GUIDE.md) ([demo GIF](assets/demo/subagent-delegation.gif)) |
| Parallel fan-out | Capped, order-preserving task batches | `fanout.py` | [Fan-out](docs/guides/PARALLEL_FANOUT_GUIDE.md) |
| Tool-call hygiene | Rate limits, PII redaction, result truncation, per-bot permissions | `tool_runner.py`, `observation_redactor.py`, `tool_result_truncator.py`, `tool_permission.py` | [Rate limiter](docs/guides/RATE_LIMITED_TOOL_RUNNER_GUIDE.md) |
| Offline evaluation | Golden-path fixtures scored on tool sequence, answer, and structured output | `eval/` | [Eval harness](docs/guides/EVAL_HARNESS_GUIDE.md) |
| 122 built-in tools | Offline, in-process tools for text, JSON, CSV, HTML, MIME, and encodings | `tools/` | [Tools catalog](docs/TOOLS.md) |
| Advisors & guards | 150+ offline HITL guards for multi-bot failure modes | `*_band.py` and friends | [Advisor catalog](docs/ADVISOR_CATALOG.md) |

## Current Model Stack

| `--provider` | Adapter | Default here | What it needs |
| --- | --- | --- | --- |
| `fake` | `FakeLLMAdapter` | deterministic text directives; synthetic usage priced at $0 | Nothing |
| `openai` (GPT) | `OpenAIAdapter` | `gpt-6.2-sol` | Chat Completions endpoint and `OPENAI_API_KEY` |
| `claude_code` | `ClaudeCodeCLIAdapter` | `claude -p`, using the local CLI's model setting | Installed, configured Claude Code CLI (not an Anthropic HTTP adapter) |
| `gemini` | `GeminiAdapter` | `gemini-3.8-flash` | Gemini `generateContent` API and `GEMINI_API_KEY` |
| `kimi` | `KimiAdapter` | `kimi-k3.1-pro` | Moonshot Chat Completions endpoint and `KIMI_API_KEY` |

The [provider catalogs](docs/CONFIGURATION.md#current-model-stack) checked by 2026-12-29 include GPT-6.3 Astra,
Claude Opus 5.6 and Sonnet 5.6, Gemini Helium and Gemini 4 Carbon, and Kimi K3.1 Pro and K3.2 Flash. These choices don't change the
[adapter defaults](src/multi_bot_agentic/config.py) or guarantee access. The demo and CI need no vendor accounts.

Set `CLAUDE_CODE_COMMAND="claude -p --model claude-sonnet-5-6 --output-format json"` to select a version and
[record usage and estimated cost](docs/guides/USAGE_LIMITS_GUIDE.md#provider-usage-mapping). Before choosing
`claude-opus-5-6`, check its [retention requirements](docs/CONFIGURATION.md#provider-commands).
See [`.env.example`](.env.example) for other overrides.

> **Gemini 4 Argon is deprecated** (Google, 2026-12-01). From 2026-12-15 every `gemini-4-argon` request is served by
> Gemini 4 Carbon at the same $4 / $20 per 1M price, so `GEMINI_MODEL=gemini-4-argon` keeps working (and stays priced
> for `--max-cost-usd`), but Carbon can think longer per request. Switch to `gemini-4-carbon`, or to `gemini-4-neon` for
> faster, cheaper turns. This change, the Gemini 2.5 routing, and the Claude Sonnet 4.5 retirement are in
> [Configuration › Model lifecycle](docs/CONFIGURATION.md#model-lifecycle).

## Documentation Map

- **Start:** [Gated rollback: commands, artifacts, and reviewer guide](docs/use-cases/USE-CASE-gated-rollback.md),
  [Quickstart](docs/QUICKSTART.md), [Configuration](docs/CONFIGURATION.md), and the
  [local MCP release-readiness walkthrough](docs/use-cases/USE-CASE-mcp-release-readiness.md)
- **Concepts:** [Architecture](docs/ARCHITECTURE.md), [Safety](docs/SAFETY.md)
- **Core guides:** [MCP tools](docs/guides/MCP_TOOLS_GUIDE.md),
  [OpenTelemetry trace export](docs/guides/OTEL_TRACE_EXPORT_GUIDE.md),
  [HTML run viewer](docs/guides/HTML_RUN_VIEWER_GUIDE.md),
  [Bot handoff](docs/guides/BOT_HANDOFF_GUIDE.md),
  [Checkpoint resume](docs/guides/CHECKPOINT_RESUME_GUIDE.md),
  [Run fork (time travel)](docs/guides/RUN_FORK_GUIDE.md),
  [Human-in-the-loop interrupts](docs/guides/HITL_INTERRUPTS_GUIDE.md),
  [Usage & cost limits](docs/guides/USAGE_LIMITS_GUIDE.md),
  [Fallback providers](docs/guides/FALLBACK_PROVIDERS_GUIDE.md),
  [Long-term memory](docs/guides/LONG_TERM_MEMORY_GUIDE.md),
  [Guardrails](docs/guides/GUARDRAILS_GUIDE.md),
  [Agent Skills](docs/guides/AGENT_SKILLS_GUIDE.md),
  [A2A server](docs/guides/A2A_SERVER_GUIDE.md),
  [Sub-agent delegation](docs/guides/SUBAGENT_DELEGATION_GUIDE.md),
  [HITL approval gate](docs/guides/HITL_APPROVAL_GATE_GUIDE.md),
  [Structured output](docs/guides/STRUCTURED_OUTPUT_GUIDE.md),
  [Parallel fan-out](docs/guides/PARALLEL_FANOUT_GUIDE.md),
  [Eval harness](docs/guides/EVAL_HARNESS_GUIDE.md),
  [Rate-limited tool runner](docs/guides/RATE_LIMITED_TOOL_RUNNER_GUIDE.md),
  [Observation redactor](docs/guides/OBSERVATION_REDACTOR_GUIDE.md)
- **Catalogs:** [Built-in tools](docs/TOOLS.md), [Advisor & guard catalog](docs/ADVISOR_CATALOG.md),
  [All guides](docs/guides/), [Use cases](docs/use-cases/README.md)
- **Project:** [CHANGELOG](CHANGELOG.md) and demo assets ([`assets/demo/`](assets/demo/); `docs/demo.gif` is
  rendered by `scripts/render_demo_gif.py`, tool-guide demos by `scripts/render_guide_demos.py`, HTML pages by
  `scripts/render_page_gif.py`, and
  `docs/demo.svg` is a static architecture card)

## Use Cases

- **Sign off on a draft, then explain it.** [Run the gated rollback review](docs/use-cases/USE-CASE-gated-rollback.md);
  inspect who approved the tool call and how that edit reached the JSON plan.
- **Look up a release note without trusting a model to execute tools.** [Use the bundled stdio MCP server](docs/use-cases/USE-CASE-mcp-release-readiness.md);
  compare an allowed lookup with a refused request.
- **Remember a user's preference across runs, and see where it came from.** [Store, recall, and fork with long-term memory](docs/guides/LONG_TERM_MEMORY_GUIDE.md#quickstart);
  `memory show` names the run, step, and event that wrote each version.
- **Rehearse a budget stop without a bill.** [Cap deterministic fake usage and resume](docs/QUICKSTART.md#cap-tokens-and-cost).
- **Keep a model out of files, secrets, and personal data.** [Add guardrails](docs/QUICKSTART.md#add-guardrails):
  a read outside `docs/` is rejected and the model re-plans, and a final answer that carries an email address stops
  the run (exit 6). The [guardrails guide](docs/guides/GUARDRAILS_GUIDE.md) shows it in a demo GIF.
  More [problems this solves](docs/use-cases/PROBLEMS_THIS_SOLVES.md) and [regression stories](docs/use-cases/README.md).

## Repository Layout

```text
src/multi_bot_agentic/   runtime, decision engine, event log, adapters (llm/), tools (tools/), MCP bridge (mcp/),
                         trace export (tracing/)
tests/                   deterministic unit and integration tests (MCP server fixtures in tests/fixtures/mcp/)
examples/mcp/            demo MCP server and mcpServers configs (bundled + official servers)
examples/bots/           release-crew bot identities and tool scopes
examples/structured-output/  output schema used by the structured-output guide and check.sh
examples/memory/         seed memories for the long-term memory guide (memory import)
examples/guardrails/     guardrails files (and a custom check) used by the guardrails guide and check.sh
scripts/                 check, demo, and GIF rendering scripts
migrations/              sqlite schema scaffold
docs/                    architecture, safety, configuration, quickstart, guides, catalogs, use cases
.github/workflows/       CI for lint, format, typecheck, tests, demo smoke; weekly and per-PR security scan
```

## Verification

For development, [install the dev extra](docs/QUICKSTART.md#install), then run [`bash scripts/check.sh`](scripts/check.sh).
The [CI matrix](.github/workflows/ci.yml) runs it on Python 3.10, 3.11, and 3.12: Ruff lint/format, strict mypy,
pytest (including the [actual demo script](tests/test_portfolio_agentic_contract.py)), and fake-provider CLI
smokes for replay, trace, fork, approval, schema correction, usage limits, fallback providers, long-term memory (recall across runs
and a fork that reuses a recorded read), and guardrails. No live LLM calls.

The [security scan](.github/workflows/security.yml) runs on every pull request to `main`, on `main` itself, and every
Monday. It checks the installed packages for known vulnerabilities with `pip-audit` and the source with
`bandit -r src -ll` (medium severity and higher). To run the source check locally:
`pip install bandit && bandit -r src -ll`.

## Contributing

- Run `scripts/check.sh` before pushing. It's exactly what the `ci` workflow runs.
- Fix what the security scan reports. For a false positive, add `# nosec BXXX` with that one rule id and the reason
  next to the flagged line; never skip a rule or a file.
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
