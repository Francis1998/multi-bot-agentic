# Architecture

The runtime is a deterministic control plane around LLM and tool adapters. The LLM can propose text such as `TOOL:echo:<payload>` or `DONE:<answer>`, but it never directly executes tools.

## Runtime Loop

[`AgentRunner`](../src/multi_bot_agentic/runner.py) uses the same `_run_loop` to drive a new run, a
fork, or a resumed checkpoint:

```text
Observe -> Decide -> Act -> Observe -> ...
```

For a recorded example, [follow the rollback rehearsal](use-cases/USE-CASE-gated-rollback.md#inspect-the-evidence)
from a model proposal through a state transition, a local approval, a real tool result, and schema validation.

## Observe

The runner gathers observations from the initial goal, provider outputs, and tool results. Observations are durable events.

Observation examples:

- user goal
- normalized provider output
- tool result
- cancellation signal

## Decide

The deterministic decision engine evaluates observations and safety policy. It emits a `Decision` with a `RationaleTrace` that records why an action was chosen and which alternatives were rejected.

Current deterministic rules:

- `safety.cancel-file`: cancel if the configured cancellation file exists.
- `observe.no-model-output`: call the selected provider first.
- `observe.new-user-goal`: call the provider when the user set a new goal after its latest output (a fork's
  `--goal`), so an earlier `TOOL:` or `DONE:` directive is not acted on first.
- `model.requested-tool`: call an allowlisted tool for `TOOL:<name>:<payload>`. If the tool matches the
  approval policy (`--require-approval`), the run pauses in `awaiting_approval` before the call instead.
- `tool.result-needs-synthesis`: send tool results back to the provider.
- `approval.rejected-needs-replan`: after a human rejected a tool call, ask the provider to re-plan with the
  rejection reason (an `approval:<tool>` observation) instead of running it.
- `guardrail.rejected-needs-replan`: after a `reject_call` guardrail refused a tool call, ask the provider to re-plan
  with the guardrail's reason (a `guardrail:<tool>` observation) instead of running it (see [Guardrails](#guardrails)).
- `model.done-or-budget`: finish on `DONE:<answer>` or final budget step. With an output schema
  (`--output-schema`) the answer is validated first (see [Structured Output](#structured-output)).
- `output.invalid-needs-correction`: after a final answer failed output-schema validation, ask the provider for a
  corrected answer with the validation errors (an `output:validation` observation).
- `model.needs-followup`: call the provider again for non-final text.

## Act

The decision can call the provider, request an allowlisted tool, hand off to a registered bot, finish,
fail, or cancel. A tool request may first pause for approval. The LLM never invokes a runner tool directly.

## Durable Event Log

The sqlite event log stores every lifecycle transition, observation, decision, action request, action result, model call's usage and cost (`llm_usage`), failed attempt of a run with fallback providers (`llm_attempt_failed`), usage-limit stop, human-approval interrupt and decision, output-schema validation (`output_validation_failed`, `final_output`), long-term memory read and write (`memory_read`, `memory_write`), skill load (`skill_load`), guardrail check (`guardrail_result`), and failure with a per-run sequence number. A run can be replayed without calling a provider. Its `run_leases` table holds the lease of the process currently continuing each run (see [Human-In-The-Loop Interrupts](#human-in-the-loop-interrupts)); it is operational state, not part of the replayed history. `a2a serve` adds an `a2a_tasks` table that marks the runs other agents may read (see [A2A Server](#a2a-server)).

`run` creates the log file and its directory when they are missing. Commands that read a log (`replay`, `report`, `resume`, `history`, `trace`, `view`, and `fork`) never create one: a missing `--event-log` fails with `error: event log not found: <path>` and exit code 2, so a mistyped path is not mistaken for a run that recorded nothing.

## Provider Adapters

All providers implement one interface:

```text
ModelRequest -> ModelOutput
```

Adapters normalize GPT/OpenAI, Claude Code CLI, Gemini, Kimi/Moonshot, and the deterministic fake provider.
`ModelOutput` also carries the call's normalized `Usage` (input, output, cached input, reasoning, and total tokens;
unknown counters stay `null`), the model id it is priced as, and a cost the provider reported itself (see
[Usage Accounting And Limits](#usage-accounting-and-limits)).

With `--fallback-provider`, `AgentRunner` sends a model call that failed with a retryable failure to the next provider.
`llm/fallback.py` classifies the exception by type and HTTP status, and the failed attempt and its usage are recorded
in one transaction. Between two attempts the runner checks the cancellation file and the usage limits. See the
[Fallback Providers Guide](guides/FALLBACK_PROVIDERS_GUIDE.md).

Adapters send only parameters the current models accept. The OpenAI adapter (also used for Kimi) calls Chat
Completions with `model`, `messages`, and `max_completion_tokens`, and sends no sampling parameters, reasoning effort,
or native `tools`. The tool catalog is part of the prompt and comes back as a `TOOL:` directive, so GPT-6.2, which
rejects reasoning effort `none` and calls native tools only through the Responses API, works without a Responses
client. The Gemini adapter sends only `contents`, so every Gemini 4 model, Neon included, keeps its default thinking
level. See [Provider Parameter Rules](CONFIGURATION.md#provider-parameter-rules).

## State Machine

```mermaid
stateDiagram-v2
    [*] --> created
    created --> observing
    observing --> deciding
    deciding --> acting: call_llm, handoff, or an ungated call_tool
    deciding --> awaiting_approval: call_tool that needs human approval
    awaiting_approval --> acting: approved, resume runs the call once
    awaiting_approval --> observing: rejected, the model re-plans
    acting --> observing
    deciding --> succeeded
    deciding --> validating: finish, with an output schema
    validating --> succeeded: the answer validates (final_output)
    validating --> observing: invalid, a correction round is left
    validating --> output_invalid: invalid, no round or step left
    deciding --> failed
    deciding --> cancelled
    awaiting_approval --> cancelled
    awaiting_approval --> failed
    deciding --> usage_limit_exceeded: the next call_llm would exceed a usage limit
    acting --> usage_limit_exceeded: a model call exceeded a usage limit
    usage_limit_exceeded --> observing: resume with the limit raised
    usage_limit_exceeded --> cancelled
    usage_limit_exceeded --> failed
    created --> guardrail_tripped: an input guardrail blocked the goal
    deciding --> observing: a guardrail rejected the tool call (reject_call)
    deciding --> guardrail_tripped: a tool-call or output guardrail blocked
    awaiting_approval --> guardrail_tripped: a guardrail blocked the approver's edited call
    acting --> guardrail_tripped: a tool-result guardrail blocked
    validating --> guardrail_tripped: an output guardrail blocked a valid answer
    succeeded --> [*]
    failed --> [*]
    cancelled --> [*]
    output_invalid --> [*]
    guardrail_tripped --> [*]
```

Every non-terminal state can also move to `failed` or `cancelled`. `output_invalid` is terminal (exit code 4); it
is recorded as a `run_failed` event in state `output_invalid`, so tools that only read event types still see a
failure. `guardrail_tripped` is terminal too (exit code 6), recorded the same way as a `run_failed` event in that
state, with the tripwire in its payload. `awaiting_approval` and `usage_limit_exceeded` are the states a run rests in between processes: the run
records an `interrupt` (or `usage_limit_exceeded`) event and a checkpoint, exits (code 3, or 5), and a later `resume`
continues from that state after a human decided (or with a higher limit). Invalid transitions raise
`InvalidTransitionError` and are covered
by tests.

## Replay

Replay reads sqlite events and prints them in sequence. Replay never calls providers or tools, so it is safe to run in CI and postmortems.

## Trace Export

`multi_bot_agentic.tracing` turns one run's events into an OpenTelemetry trace without calling providers or
tools:

```text
EventRecord[] -> parse_run() -> RunTimeline -> build_trace() -> Trace -> render_otlp_json() / push_otlp_json()
                                            \-> render_mermaid() -> Mermaid sequenceDiagram
```

- `timeline.py` pairs each decision with its `action_requested`/`action_result` events and tracks the active bot,
  handoffs, approvals, guardrail checks, checkpoints, resumes, fork points, and the outcome.
- `spans.py` builds the GenAI span tree: a root `invoke_agent` span, `invoke_agent {bot}` spans per bot,
  `chat`/`generate_content` spans for provider calls, and `execute_tool` spans for built-in and MCP tools. Each
  carries its decision's rule id, explanation, and rejected actions. Ids are SHA-256 digests of the run id and
  event sequence numbers, so exports are deterministic. A fork's root span links to its parent run's root span.
- `otlp.py` encodes OTLP/JSON and POSTs it with stdlib `urllib` (no redirects, header values never printed).
- `mermaid.py` draws the orchestrator, bots, tools, MCP servers, and human approver as a sequence diagram.
- `privacy.py` keeps content (goal, model inputs and outputs, tool arguments and results) opt-in and redacts
  everything exported with `ObservationRedactor` and `ToolArgumentSanitizer`.

The CLI entry point is `trace`. See [OpenTelemetry Trace Export Guide](guides/OTEL_TRACE_EXPORT_GUIDE.md).

## HTML Run Viewer

`html_view.py` lays out one run as a static page for `view`. It computes no totals of its own: the steps come from
`build_history()`, what happened in them from `parse_run()`, approvals from `collect_interrupts()`, and tokens, cost,
lineage, and fallbacks from `build_run_report()` and `UsageTotals`. `SQLiteEventLog.open_read_only()` opens the log
without creating SQLite's side files. See the [HTML Run Viewer Guide](guides/HTML_RUN_VIEWER_GUIDE.md).

## Bot Handoff

Optional `BotSpec` registries let the decision engine accept `HANDOFF:bot_id:summary`. The runner swaps
`active_bot_id` and `SafetyPolicy.allowed_tools` without changing the loop. Every `run()` starts again from
the constructor's bot. `resume()` restores the checkpoint's bot by ID from the operator's current registry,
not from a saved allowlist. On the CLI, supply it with `resume --bots PATH`.

## MCP Tool Bridge

`multi_bot_agentic.mcp` lets bots use tools from any Model Context Protocol server without new dependencies:

- `StdioMcpClient` launches a server in its own process group and speaks newline-delimited JSON-RPC over stdio.
  It is dual-era: a `server/discover` probe selects the stateless MCP 2026-07-28 protocol (per-request `_meta`,
  `-32022` version retry), and any other answer or a probe timeout falls back to the legacy
  `initialize` + `notifications/initialized` handshake. The era is cached per server process.
- `McpToolset` starts every server in a Claude-Desktop-style `mcpServers` config, follows `tools/list`
  pagination, applies `allowedTools`/`deniedTools`, and wraps each tool as `McpToolAdapter` named
  `mcp__<server>__<tool>`.
- The CLI (`run`/`resume --mcp-config`) merges these adapters into the tool registry, adds them to
  `SafetyPolicy.allowed_tools`, and passes their `ToolSpec` catalog to the runner. The runner advertises only
  the currently allowed specs in `ModelRequest.tools`, and provider prompts render them as an
  `Available tools` section.

Execution still flows through the unchanged decision engine (`TOOL:<name>:<payload>`) and event log, so MCP
calls get rationale traces, replay, and resume like any other tool. See
[MCP Tool Bridge Guide](guides/MCP_TOOLS_GUIDE.md).

## Human-In-The-Loop Interrupts

`SafetyPolicy.require_approval` (CLI `--require-approval`, env `MULTIBOT_REQUIRE_APPROVAL`) names tools whose calls
need a human decision:

```text
decision call_tool X (X gated) -> deciding -> awaiting_approval + interrupt event + checkpoint(interrupt_id) -> exit 3
                                  (one transaction: a crash leaves the whole pause or none of it)
approve / reject           -> approval_decision event (atomic: first decision wins)
resume, approved           -> awaiting_approval -> acting, action_requested (atomic claim) -> tool once -> checkpoint -> loop
resume, rejected           -> checkpoint + approval:<tool> observation -> observing -> approval.rejected-needs-replan
```

- The interrupt records the tool, bot, paused step, a redacted argument preview, and the decision's rationale.
  Decisions record who, when, the decision, the reason, and edited arguments (same keys and types as the call).
- `SQLiteEventLog.append_guarded` runs a check and its appends in one `BEGIN IMMEDIATE` transaction, so double
  decisions are refused and a resume never runs an approved call a second time.
- Single owner: `run`, `resume`, and `fork` hold the run's lease (`run_leases` table, `acquire_lease` /
  `release_lease`, also one `BEGIN IMMEDIATE` transaction) while they continue a run. Another process gets
  `RunBusyError` (CLI exit 75) before it reads or writes anything; recovery from a recorded result therefore only
  happens after the earlier resume has ended. A lease whose holder died on this host (pid gone) is taken over.
- The policy is stored in `run_created` and checkpoints, restored by `resume`, and inherited by forks. A resume that
  adds entries restates its starting checkpoint with the merged policy before it advances, so a crash cannot drop
  them. `history` shows a paused step as `approval pending` (not forkable), and `trace` exports approvals as span
  events and Mermaid arrows to a human participant, with the arguments an approved call actually ran with.

See `docs/guides/HITL_INTERRUPTS_GUIDE.md`.

## Structured Output

`run --output-schema schema.json` gives a run an output contract: its final answer must be a JSON document that
validates against a JSON Schema (a documented, dependency-free subset in `structured_output.py`).

```text
run_created {output_contract: schema, schema_sha256, source, retries}
... DONE:<answer> -> decision finish -> deciding -> validating
valid            -> final_output {output, attempt, source, output_sha256, bytes} -> succeeded (exit 0)
invalid, round   -> output_validation_failed {attempt, errors, retry: true} + checkpoint + output:validation
                    observation -> observing -> output.invalid-needs-correction -> call_llm
invalid, no more -> output_validation_failed {retry: false, stop} -> output_invalid + run_failed (exit 4)
```

- Every unsupported schema keyword is refused when the schema is loaded, so no constraint is silently ignored;
  schemas are bounded in size, nesting, and subschema count, `$ref` stays inside the schema, and `pattern` is
  checked for catastrophic-backtracking shapes.
- The answer is the whole text after `DONE:` or one fenced `json` block; anything else is an error.
- Each check is one transaction with its consequence (the correction checkpoint, or the transition and terminal
  event), so a crash never counts a check twice; `resume` verifies a finished run's recorded output before using it.
- Every model request of the run carries the schema (`ModelRequest.output_schema`), and adapters append it to the
  prompt; the provider output bound rises from 2,000 to 16,000 characters for such runs.
- `resume` reads the contract from `run_created` and counts the run's earlier failed answers. A fork's
  `run_forked` event carries its contract: the source's, or a new one from `fork --output-schema` /
  `--output-retries` (recorded under `overrides`). `replay`, `report`, `history`, `trace`, and `eval` show the
  validated output or the last errors.

See `docs/guides/STRUCTURED_OUTPUT_GUIDE.md`.

## Usage Accounting And Limits

```text
call_llm -> provider -> Usage parsed from the provider's usage block -> priced (provider cost, else price table)
         -> llm_usage event (bot, provider, model, usage, cost, priced_at, running totals) -> action_result
limits   -> before each call_llm (deciding):  totals already at a limit  -> usage_limit_exceeded, nothing recorded for the call
         -> after each call_llm (acting):     totals beyond a limit      -> usage_limit_exceeded, its checkpoint closes the step
stop     -> state_transition + usage_limit_exceeded event (limit, value, cap, phase, step) + checkpoint, one transaction -> exit 5
fallback -> before each further attempt (acting): cancelled, or totals already at a limit -> stop; the call is repeated on resume
resume   -> totals = sum of the run's llm_usage events, plus one request per failed attempt without usage; limits = recorded limits, each replaced by a --max-* flag
```

- `usage.py` parses provider usage (OpenAI-compatible `usage`, Gemini `usageMetadata`, Claude Code's JSON result),
  sums `llm_usage` events into `UsageTotals`, and checks `UsageLimits`; `pricing.py` holds the dated USD price table
  (effective-dated rates, long-context surcharges, `MULTIBOT_PRICES_FILE` overrides).
- Totals live only in `llm_usage` and `llm_attempt_failed` events, so they cannot drift: `resume` rebuilds them, and a fork, whose inherited
  events include the source's `llm_usage` events, starts from the totals at its fork point.
- Limits are recorded in `run_created` and every checkpoint (`usage_limits`), so they survive a resume; a resume
  that is still over its limit writes nothing. A limit the totals cannot measure (no tokens reported, unpriced model)
  counts as breached.
- `report` adds `usage` per run (by bot and by model; a fork's inherited calls separately) and `usage_totals`;
  `trace` adds `gen_ai.usage.*` and `multi_bot_agentic.usage.cost_usd` to model-call spans and usage notes to Mermaid.

See `docs/guides/USAGE_LIMITS_GUIDE.md`.

## Long-Term Memory

```text
TOOL:memory_*:<args> -> decision engine (allowlist) -> approval gate -> runner._execute_tool
  -> MemoryToolkit.call(tool, args, context = run, step, bot, action_requested seq; recorded reads when forking)
     -> scope check (namespace vs read/write patterns, {bot}/{run} expanded) -> refused | MemoryStore
     -> memory_read (request, request_key, hits, source live|recorded) or memory_write (item, version, redactions)
  -> memory event + action_result appended in one transaction -> observation for the model
```

- `memory/store.py` (`MemoryStore`) keeps namespaced items in their own SQLite file (`memory_items`, a Mem0-style
  `memory_history`, and an FTS5 `memory_fts` index with Porter stemming; a `LIKE` fallback without FTS5). Writes are
  validated, redacted, size-limited, and versioned under `BEGIN IMMEDIATE`; an unchanged write adds no version. Search
  ranks by BM25 and breaks ties by update time, namespace, and key. TTLs hide items at once; `prune` erases them.
- `memory/tools.py` (`MemoryToolkit`, `MemoryScope`, `RecordedReads`) turns the four tools into calls with scopes,
  provenance, and the event payloads; `memory/cli.py` adds the `--memory-*` flags and the `memory` commands.
- Determinism: `replay`, `report`, `history`, and `trace` read recorded events only. `AgentRunner.fork` hands the
  toolkit the source run's successful `memory_read` events after the fork point; a repeated read (same tool and
  arguments, in order) reuses the recorded hits, while unmatched reads, reads a guardrail withheld in the source
  (marked `withheld_in_source`), and reads of namespaces the fork wrote to or deleted from go to the live store.
  `resume` always reads the live store.
- `report` adds a per-run `memory` summary, and `trace` adds `multi_bot_agentic.memory.*` attributes to memory tool
  spans and `ok (search: N hits, live|recorded)` to Mermaid replies.

See `docs/guides/LONG_TERM_MEMORY_GUIDE.md`.

## A2A Server

- `a2a/protocol.py` holds the A2A 1.0 wire format: the agent card, the JSON-RPC envelope, request checks, and errors. It
  does no I/O.
- `a2a/service.py` maps tasks to runs. A task is one run with the same id. `TaskStore` adds the table `a2a_tasks` to the
  event-log database (task id, context id, message id, time); everything else about a task is read from the run's events.
  `AgentRunner.accept` records a run with a checkpoint before its first step, and only then the caller gets an answer.
  `TaskService` executes recorded runs with `AgentRunner.resume` on a fixed number of worker threads with a bounded queue.
  One thread looks after unfinished tasks nobody works on: it queues waiting runs and paused ones a human decided, and
  records `run_failed` for a run that lost its process. A task reads as ended only from a recorded end, and its first one
  counts. `LogLock` lets one service use an event log at a time, so it knows which tasks nobody works on. Its run leases
  have tokens that start with `a2a-`; the next service takes over those, and never a lease of anyone else.
- `a2a/server.py` is the HTTP side on `http.server`: one request per connection, and the checks on host, token, size, and
  time before anything is parsed.
- Every served run is scoped to a bot named `a2a` that holds the tool allowlist. Checkpoints record the active bot, so
  `resume` and `fork` cannot continue such a run with the wider allowlist of the command line by accident.
- Cancellation sets a flag that `ServedPolicy.is_cancelled` reads where the runner checks its cancellation file.

See `docs/guides/A2A_SERVER_GUIDE.md`.

## Agent Skills

- `skills/format.py` parses `SKILL.md` (a strict subset of YAML front matter, then Markdown) and checks it against the
  [specification](https://agentskills.io/specification).
- `skills/library.py` finds skills in the directories it is given, hashes their files, and reads each file relative to its
  open folder without following symlinks, so a read stays inside the skill's folder.
- `skills/tools.py` (`SkillToolkit`, `SkillSession`) turns `load_skill` and `read_skill_file` calls into tool results and
  `skill_load` events. The catalog is the description of the `load_skill` tool, so a bot scope without it hides the skills.
- `skills/cli.py` adds `--skills` and the `skills` commands.
- Determinism: a run records its catalog in `run_created` (a fork in `run_forked`), and `AgentRunner` rebuilds a
  `SkillSession` from it on `resume` and `fork`. A call is answered from the `skill_load` events of the run and the runs
  it was forked from, and only otherwise from disk, where the digests must match the catalog.

See `docs/guides/AGENT_SKILLS_GUIDE.md`.

## Guardrails

```text
run/fork start -> input guardrails on the goal                         -> guardrail_result (state created)
call_tool      -> tool_call guardrails, before any approval interrupt   -> guardrail_result (state deciding)
                  reject_call -> refusal observation guardrail:<tool> + checkpoint, one transaction -> re-plan
approved call  -> tool_call guardrails again when the approver edited the arguments (inside the resume's claim)
tool returns   -> tool_result guardrails, before the result is recorded -> action_result + guardrail_result, one transaction
finish         -> output guardrails, after output-schema validation     -> guardrail_result (+ final_output) + run_completed
block          -> guardrail_result + state_transition + run_failed in state guardrail_tripped, one transaction -> exit 6
```

- `guardrails.py` holds the `Guardrail` protocol, `GuardrailContext`/`GuardrailResult`, the JSON configuration
  loader, the built-in checks (`deny_patterns`, `max_chars`, `pii`, `secrets`, `tool_args`, `json_schema`,
  `custom`), and deterministic evaluation: every applicable guardrail runs in configuration order, the most severe
  failure decides (`block` > `reject_call` > `warn`), and a guardrail without a valid verdict fails closed as `block`.
- `SafetyPolicy.guardrails` is recorded with its SHA-256 digest in `run_created` (or `run_forked`), like the output
  contract. `resume` continues with exactly the recorded guardrails (a different set is refused; custom checks are
  never imported from the log, so they must be given again); `fork` inherits or replaces them.
- A blocked tool result is withheld: the `action_result` keeps a placeholder, its SHA-256 digest, and its size.
- `replay`, `report` (`guardrails`), `history`, `trace` (`multi_bot_agentic.guardrail` span events, `error.type`
  `guardrail_tripped`), and `eval` (`expected_guardrails`) read the `guardrail_result` events.

See `docs/guides/GUARDRAILS_GUIDE.md`.

## HITL Approval Gate

`HitlApprovalGate` is the lower-level, caller-driven alternative: file-backed JSON approvals
(`pending`/`approved`/`rejected`) your own code polls. `record_approval` appends a request or decision to the run's
event log as an `action_result` with `kind: approval`, so `replay` and `trace` show it.

## Parallel Fan-Out

`ParallelFanOut` optionally fans capped tasks across a thread pool with caller-supplied workers. Results preserve input order; worker exceptions map to `ok=False` without a graph runtime.

## Checkpoint resume

Durable checkpoint resume for ODA runs is available via `resume`. Only interrupted runs (no
`run_completed`/`run_failed`/`run_cancelled` event) continue; a finished run returns its recorded
outcome without executing anything. See `docs/guides/CHECKPOINT_RESUME_GUIDE.md`.

## Time-Travel Forks

`AgentRunner.fork()` (CLI `fork`) branches any recorded run after step N into a new run. `history` lists the
forkable steps. `multi_bot_agentic.fork` only reads the log:

```text
EventRecord[] -> build_history() -> RunHistory (steps, forkable steps, lineage)
              -> plan_fork() -> ForkPlan (rebuilt state + overrides + checks + first decision)  [fork --dry-run]
AgentRunner.fork(): append run_forked + copies of the source's events up to step N
                    + [bot-switch handoff] + starting checkpoint, then the normal ODA loop from step N
```

- The state after step N is the latest checkpoint recorded for step N, parsed like `resume` does
  (`snapshot_from_event`). Step 0 is the goal.
- The new run starts with a `run_forked` lineage event: parent run, fork step, SHA-256 of the fork-point event,
  number and digest of the copied (inherited) events, and the overrides. The copies make the fork's `replay`,
  `report`, and `trace` self-contained.
- Checks run before anything is written. The step must have a recorded state, and the new run id must be
  unused. Bots come from the runner's registry, never from the log, and may not widen the policy allowlist.
  The budget must leave a step. A bot switch is recorded as a handoff, so the next decision is a model call under
  the new scope. A new goal is answered first (`observe.new-user-goal`).
- `report` shows parents (with a digest check) and children. `trace` adds a span link to the parent's root
  span, `multi_bot_agentic.fork.*` attributes, and a `run.forked` event, and marks inherited spans.

See `docs/guides/RUN_FORK_GUIDE.md`.

## SharedBlackboard

In-process typed scratchpad for multi-bot coordination with revision counters and size caps. See `docs/guides/SHARED_BLACKBOARD_GUIDE.md`. It lives for one run; facts that must outlive a run go to [long-term memory](#long-term-memory).
