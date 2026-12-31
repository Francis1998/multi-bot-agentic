# Changelog

## Unreleased

### Added

- [HTML run viewer](docs/guides/HTML_RUN_VIEWER_GUIDE.md) (demo `assets/demo/html-run-viewer.gif`): `view --event-log LOG
  --output run.html` writes one recorded run, finished or not, as a self-contained page that opens offline. It shows why
  the run stopped or which approval it waits for, every step with its rule, model and tool calls, approvals, guardrails,
  fallbacks, memory reads, skill loads, delegations, and fork lineage, and running tokens and cost that match `report`.
  The page has no JavaScript and forbids scripts and requests in its Content-Security-Policy. The event log is opened
  read-only. Goals, answers, arguments, results, and error messages of providers and tools are left out unless
  `--include-content` is given. Runs with more than 600 timeline entries show the first 200 and the last 400 and say
  how many are left out.
- [A2A server](docs/guides/A2A_SERVER_GUIDE.md) (demo `assets/demo/a2a-server.gif`): `a2a serve` answers other agents over
  the Agent2Agent protocol 1.0 (specification 1.0.1, JSON-RPC binding) with `SendMessage`, `GetTask`, and `CancelTask`,
  and an agent card at `/.well-known/agent-card.json`. Every message starts one durable run with the task's id in the
  event log, so `report`, `replay`, and `trace` work on it and a task can be read after a restart. Approval pauses show as
  `TASK_STATE_AUTH_REQUIRED` and continue once a human decides; guardrail blocks show as rejected; failures and usage
  limits show as failed, without internal error text, and an ended task never changes again. A task is recorded before it
  is acknowledged, so a crash loses no accepted work (`AgentRunner.accept` records a run that `resume` executes later).
  One server uses an event log at a time, and `claude_code` is not served. The server binds to loopback, needs `MULTIBOT_A2A_TOKEN` for any
  other address, checks the `Host` header, and bounds request size, receive time, connections, runs, and the queue.
  Callers cannot choose the provider, tools, limits, or files. Standard library only.
- [Fallback providers](docs/guides/FALLBACK_PROVIDERS_GUIDE.md) (demo `assets/demo/fallback-providers.gif`):
  `--fallback-provider NAME` on `run`, `resume`, and `fork` (repeatable, `AgentRunner(fallback_providers=...)`) sends a
  model call that failed with a connection error, a timeout, or HTTP 408, 429, or 5xx to the next provider. Every call
  starts at `--provider` again. Other failures stop the run as before. Each failed attempt is recorded as an
  `llm_attempt_failed` event without the prompt or the error message and counts toward `--max-requests`; usage it
  reported is counted once at the price of the provider that failed. `replay`, `report`, `history`, `trace`, and
  `compare` show who answered. `MULTIBOT_FAKE_FAILURES` and the second offline provider `fake_backup` rehearse it
  without network access. Runs without the flag write the same events as before.
- [Agent Skills](docs/guides/AGENT_SKILLS_GUIDE.md): `run`, `resume`, and `fork --skills DIR` offer folders in the open
  `SKILL.md` format. The model sees names and descriptions, loads instructions with `load_skill`, and reads bundled text
  files with `read_skill_file`; nothing is executed and `allowed-tools` grants nothing. `skill_load` events hold the exact
  text with its SHA-256, and `resume` and `fork` reuse it. `skills list` and `skills validate` check folders (exit 1 when
  a skill is invalid). Symlinks inside a skill are refused, and skills are read from disk on Linux and macOS only.
  Example: `examples/skills/release-notes`.
- Security Scan workflow: `pip-audit` and `bandit -r src -ll` on every pull request to `main`, on `main`, and every Monday.
- Kimi K3.2 Flash (`kimi-k3.2-flash`, on Moonshot's API since December 2026) has a built-in price: $0.30 input / $0.006
  cached / $1.20 output per 1M tokens, verified 2026-12-29. Before, a run with `--max-cost-usd` on it stopped after its
  first billed call because the call had no price. The Kimi default stays `kimi-k3.1-pro`.
- Gemini Helium (`gemini-helium`, released 2026-12-18, successor of `gemini-4-hydrogen`) has a built-in price: $1.50
  input / $0.075 cached / $7.50 output per 1M tokens, thinking tokens included in the output. Before, a run with
  `--max-cost-usd` on Helium stopped after its first billed call because the call had no price. The docs recommend it
  for everyday and sub-agent work. All built-in prices were checked again on 2026-12-24. The Usage Limits guide
  explains why the Gemini 4 cache-write charge that starts on 2027-01-12 is not priced and how to bound it.
- [Compare recorded runs](docs/guides/COMPARE_RUNS_GUIDE.md): `compare` aligns decisions by step, highlights
  the first divergence and changed fields, and supports `--format json` and `--fail-on-change` for CI.
- Model stack refresh (verified 2026-12-13): added OpenAI `gpt-6.3-astra` ($8.00 input / $0.40 cached / $40.00 output per 1M, 2x/1.5x above 272K input tokens) to `BUILTIN_PRICES` in `src/multi_bot_agentic/pricing.py` (`PRICES_VERIFIED = "2026-12-13"`), updated docs and `.env.example`, and added adapter & pricing contract tests.
- Long-term memory across runs (`docs/guides/LONG_TERM_MEMORY_GUIDE.md`, demo `assets/demo/long-term-memory.gif`).
  `run`, `resume`, and `fork --memory-db PATH` (or `MULTIBOT_MEMORY_DB`) open a SQLite memory store, separate from
  the event log, and register, allowlist, and advertise four tools: `memory_search`, `memory_get`, `memory_put`, and
  `memory_delete`. `memory/store.py` keeps namespaced items (namespace paths, keys, text, JSON metadata, created and
  updated times, version, `expires_at`, provenance: run, step, bot, and the `action_requested` event of the call, or
  the `--by` name of a human write) with a Mem0-style history of every version, FTS5/BM25 keyword search with Porter
  stemming and deterministic tie-breaks (newest update, namespace, key), a whole-word `LIKE` fallback for SQLite
  builds without FTS5, TTLs, size limits (2,000 characters, 2,048 metadata bytes, 1,000 live items per namespace, 20
  results), redaction of every write with the observation redactor (keys and namespaces that look like personal data
  are refused), and idempotent `unchanged` writes. Namespace scopes (`--memory-namespace`, `--memory-read`,
  `--memory-write`, `--memory-ttl-seconds`, with `{bot}`/`{run}` placeholders) refuse out-of-scope calls on top of
  the allowlist, bot scopes, and `--require-approval`. Every call appends a `memory_read` (request, `request_key`, full
  hits) or `memory_write` (stored item, version, redactions) event with its `action_result` in one transaction; a
  `fork` reuses its source's recorded reads after the fork point (`source: recorded`, `recorded_from`) instead of
  querying the live store, except for reads of namespaces the fork changed, and `resume` reads the live store. The new
  `memory list|search|show|put|delete|export|import|prune` commands (`--format json` for list, search, and show) let
  humans manage the store; `--purge` erases a key's history and `prune` erases expired items with theirs. `replay
  --format text` summarizes memory events, `report` adds a per-run `memory` summary, `trace` adds
  `multi_bot_agentic.memory.*` span attributes (namespace and key only with `--include-content`), `error.type`
  `memory_<status>`, and Mermaid replies such as `ok (search: 1 hit, live)`, and the fake provider answers from a
  memory result after a memory tool call. `fork --dry-run` checks the memory settings without creating or opening the
  store. Review hardening: SQLite files that are not memory stores are refused untouched, `--memory-db` and
  `--output-file` may not name the event log, the store, or their SQLite files, blank scope variables fail closed,
  namespace prefixes match case-sensitively, `{bot}`/`{run}` ids that are not safe segments are encoded collision-free
  instead of rewritten, forks replay reads that failed in their source, memory events record the store and scope
  they ran with (`report` lists differing ones under `configs_used`), metadata keys that look like personal data are refused, prune erases history entries whose own expiry
  passed, imports respect the TTL limit and can clear an expiry, deletes use `secure_delete` and purges compact the
  FTS5 index (kept current even when search uses `LIKE`, and rebuilt after writes without FTS5), derived keys stay
  readable, TTL refreshes and deletes invalidate a fork's recorded reads, and `trace --include-content` redacts memory
  namespaces and keys. A memory result a guardrail tripwire blocks is withheld from its memory event as well as its
  `action_result`. `examples/memory/team-notes.jsonl` seeds a store, `scripts/check.sh` smoke-tests recall across runs, the
  recorded read, and a fork that reuses it, and `.env.example`, `QUICKSTART`, `CONFIGURATION`, `SAFETY`,
  `ARCHITECTURE`, and `TOOLS` describe it.
- Offline [rollback review demo](docs/use-cases/USE-CASE-gated-rollback.md): `scripts/run_demo.sh`
  leaves a fresh SQLite log, schema-validated plan, report, and Mermaid trace. `resume --bots PATH`
  can now continue an approved bot-scoped fork under the supplied registry. Trace file exports
  refuse the event database and its SQLite sidecars rather than overwriting the review history.
- Structured output: `run --output-schema schema.json` makes the final answer a JSON document that must validate
  against a JSON Schema (`docs/guides/STRUCTURED_OUTPUT_GUIDE.md`, demo `assets/demo/structured-output.gif`). A
  dependency-free validator (`structured_output.py`) implements a documented subset (`type`, `enum`, `const`,
  `properties`, `required`, `additionalProperties`, `items`, item counts, `uniqueItems`, string lengths, `pattern`,
  numeric bounds, `allOf`/`anyOf`/`oneOf`, local `$ref` into `$defs`) with error paths such as
  `$.items[2].price: expected number, got string`; any other keyword is refused when the schema is loaded, and
  schemas are bounded in size, nesting, subschema count, reference cycles, and `pattern` shape. The answer is the
  whole text after `DONE:` or exactly one fenced `json` block, parsed strictly. An invalid answer appends an
  `output_validation_failed` event and an `output:validation` observation with the errors, and the new rule
  `output.invalid-needs-correction` asks the model again, up to `--output-retries N` rounds (default 2); then the
  run ends in the new terminal state `output_invalid` (exit code 4, a `run_failed` event in that state). A valid
  answer appends a `final_output` event (document, attempt, digest, size), the run succeeds through the new
  `validating` state, and `--output-file PATH` writes the document atomically. The contract (schema, SHA-256,
  source, retries) is recorded in `run_created`; `resume` enforces it and continues the attempt count, forks
  inherit it, and `fork --output-schema` / `--output-retries` replace it (recorded in the lineage `overrides`).
  Every provider prompt carries the schema, and runs with a schema allow 16,000-character answers. `replay`,
  `report` (per-run `output`), `history` (`output invalid` outcomes), `trace` (output span events and attributes,
  `error.type` `output_invalid`, Mermaid notes), and `eval` (`output_schema`, `expected_output` with `exact` or
  `subset` matching, `output_score`, `mean_output_score`) show it. `scripts/check.sh` smoke-tests a validated
  output file and the exit code 4. Review hardening: `--output-file` may not name the event log or its SQLite files,
  shared references are bounded (10,000 subschemas per value, 500,000 validation steps per answer), out-of-range
  numbers and unpaired surrogates are invalid answers, each check is recorded atomically with its checkpoint or
  the run's end, `resume` verifies a recorded output before publishing it, and `report`/`trace` count only checks
  against the run's own schema.
- Token usage and cost accounting with hard usage limits (`docs/guides/USAGE_LIMITS_GUIDE.md`, demo
  `assets/demo/usage-limits.gif`). Every adapter now parses its provider's usage into a normalized `Usage`
  (requests, input, output, cached input, reasoning, and total tokens; unknown counters stay `null`): OpenAI and Kimi
  `usage` (Chat Completions and Responses shapes), Gemini `usageMetadata` (thinking tokens count as output), Claude
  Code `--output-format json` results (`modelUsage`/`usage` and its own `total_cost_usd`), and deterministic usage
  from the fake and scripted providers. Each model call is priced (provider-reported cost first, else a dated price
  table for `gpt-6.2-sol`, `gpt-6.2-astra`, `gemini-4-neon`, `gemini-4-hydrogen`, `gemini-4-carbon` (effective-dated
  2026-12-01 price change), and `kimi-k3.1-pro`; unpriced models get a `null` cost and a note; `MULTIBOT_PRICES_FILE`
  adds or replaces prices) and recorded as an `llm_usage` event. `run`, `resume`, and `fork` accept
  `--max-requests`, `--max-input-tokens`, `--max-output-tokens`, `--max-total-tokens`, and `--max-cost-usd`
  (`SafetyPolicy.usage_limits` in the Python API): checked before every model call and after it, a breach moves the
  run to the new resumable `usage_limit_exceeded` state, appends a `usage_limit_exceeded` event naming the limit,
  value, and cap, checkpoints (one transaction, so a crash while stopping cannot lose the stop), and exits with code
  5. A limit whose counter a call did not report (or an unpriced call, for `--max-cost-usd`) counts as breached, and
  a call that fails after its provider reported usage (`BilledCallError`) is still recorded. Limits are recorded in `run_created` and checkpoints, so
  `resume` keeps them (a flag replaces one, `--reset-usage-limits` drops them; a resume that changes them records
  them before it advances) and writes nothing while the run is still over its limit; `resume` with a higher limit continues without repeating the call that crossed it. Totals are
  the sum of a run's `llm_usage` events, so `resume` continues them and a fork starts from the totals at its fork
  point. `report` adds `usage` per run (by bot and by model, a fork's inherited calls separately) and `usage_totals`;
  `replay --format text` and `history` show calls and stops; `trace` adds `gen_ai.usage.input_tokens`,
  `gen_ai.usage.output_tokens`, cache and reasoning token attributes, and `multi_bot_agentic.usage.cost_usd` to
  model-call spans, a span event per stop, and usage notes to Mermaid diagrams; eval fixtures accept
  `max_total_tokens`, `max_cost_usd`, and `model`, and the eval summary reports usage. `MULTIBOT_FAKE_MODEL` prices
  the fake provider's usage as a real model to rehearse cost limits offline. `scripts/check.sh` smokes a limit stop
  and a resume with a higher limit.
- Human-in-the-loop interrupts: a run pauses durably when the decision engine selects a tool that needs approval,
  and a human approves, edits, or rejects the call from the CLI before the run resumes exactly where it stopped
  (`docs/guides/HITL_INTERRUPTS_GUIDE.md`, demo `assets/demo/hitl-interrupts.gif`). `run`, `fork`, and `resume`
  accept `--require-approval TOOL[,TOOL]` (names or `fnmatch` patterns such as `mcp__*`; also
  `MULTIBOT_REQUIRE_APPROVAL`); entries that match no registered tool are refused. The runner checks the tool is
  allowed and registered, moves the run to the new `awaiting_approval` state, appends an `interrupt` event (tool,
  bot, step, redacted and truncated argument preview, rationale) and a checkpoint, and exits with code 3 without
  executing the tool. New commands: `approvals list [--run-id] [--all]`, `approvals show`, `approve [--args JSON]
  [--by] [--reason]`, and `reject --reason`, which append `approval_decision` events (who, when, decision, reason,
  whether the arguments were edited; edits keep the call's keys and types). `resume` then runs an approved call
  exactly once with the effective arguments, or feeds a rejection back as an `approval:<tool>` observation so the
  model re-plans (new rule `approval.rejected-needs-replan`). Double decisions, unknown or expired interrupts,
  resuming before a decision (exit 3), and concurrent resumes are refused with clean errors; checks and appends
  run in one SQLite write transaction (`SQLiteEventLog.append_guarded`), and a crashed resume never re-executes the
  call. A pause (transition, `interrupt`, checkpoint) is written in one transaction, and a resume that adds
  `--require-approval` entries records the merged policy in a checkpoint before it advances, so a crash never drops a
  gate. `run`, `resume`, and `fork` hold the run's lease (new `run_leases` table, `SQLiteEventLog.acquire_lease`)
  while they continue it: a second process is refused with `RunBusyError` and exit code 75 before it writes
  anything, and the lease of a process that died on the same host is taken over. `approvals show` prints the
  original and edited arguments complete (redacted, never truncated), `approve --args null` is refused, and `trace`
  exports the edited arguments an approved call ran with. The cancellation file and step budget are checked before
  acting. The policy is recorded in `run_created` and checkpoints, kept by `resume`, and inherited by forks
  (`fork --dry-run` shows `needs_approval`). `replay`,
  `report` (per-run `interrupts`), `history` (`approval pending`, `rejected by human`), and `trace` (approval span
  events, Mermaid arrows to a human approver, `awaiting_approval` run state) show interrupts and decisions.
  `scripts/check.sh` smoke-tests interrupt, approve, and resume. The file-backed `HitlApprovalGate` API is
  unchanged.
- Guardrails with tripwires (`docs/guides/GUARDRAILS_GUIDE.md`, demo `assets/demo/guardrails.gif`, examples in
  `examples/guardrails/`). `run`, `resume`, and `fork` accept `--guardrails FILE` (Python: `SafetyPolicy.guardrails`,
  a `GuardrailSet`): JSON-configured checks on the goal (`input`, before the first model call), every tool call
  (`tool_call`, before an approval interrupt and before it runs, and again when an approver edited its arguments),
  every tool result (`tool_result`, before it is recorded or shown to the model), and the final answer (`output`,
  after output-schema validation). Built-in types are `deny_patterns` (labelled, never quoted), `max_chars`, `pii`,
  `secrets`, `tool_args` (path-prefix and URL-host allowlists for named tools, reading MCP-style JSON arguments),
  `json_schema` (the output-schema validator), and `custom` (`module:function` or `file.py:function`, with
  `options`); unknown fields are errors and `tools` patterns must match registered tools. Every applicable guardrail
  runs in configuration order and the most severe failure decides: `block` ends the run in the new terminal state
  `guardrail_tripped` (exit code 6, a `run_failed` event in that state with the tripwire, written in one transaction
  with the check; a blocked tool result is withheld and recorded only by its SHA-256 digest and size),
  `reject_call` skips the call and feeds a `guardrail:<tool>` refusal to the model (new rule
  `guardrail.rejected-needs-replan`; the fake provider re-plans), and `warn` records. A guardrail that raises or
  returns no valid verdict fails closed as `block`. Every stage evaluation is a new `guardrail_result` event (passes
  compact, failures with reason and metadata). The guardrails and their SHA-256 digest are recorded in `run_created`
  and `run_forked`: `resume` keeps them (a different set is refused, and custom checks are never imported from an
  event log), and `fork` inherits or replaces them (lineage `overrides.guardrails`) and checks its goal. `replay`
  (text summaries), `report` (per-run `guardrails`), `history` (the tripping guardrail, `rejected by guardrail`
  outcomes), `trace` (`multi_bot_agentic.guardrail` span events, root attributes, `error.type`
  `guardrail_tripped`, withheld tool results, Mermaid notes), and `eval` (`guardrails`, `expected_guardrails`,
  `guardrail_score`, the packaged `guardrail_reject_then_replan` scenario) show them. `scripts/check.sh`
  smoke-tests a rejected call that recovers and an output tripwire (exit 6). Review hardening: deny patterns may hold
  one unbounded repetition and search at most 65,536 characters (longer text fails closed); `tool_args` checks
  arguments exactly as the tool receives them (no trimming, backslashes and control characters refused, nested
  arrays and objects walked, a plain-text MCP payload checked as the named argument) and `path_root` follows
  symlinks; URLs with backslashes or whitespace are refused; `json_schema` records error counts only; a crashing
  check is recorded by exception type (`GuardrailUnavailableError` carries a content-free message) and NaN or cyclic
  metadata fails closed; a withheld tool result drops its metadata; the run's failure reason (and trace status) no
  longer carries the check's reason; normalized duplicate prefixes and hosts survive the run record;
  `custom_guardrail` accepts any callable; a fork's input check is written with its starting checkpoint and resume
  checks a fork that died before it; eval scenarios with an output schema can expect a tripwire.

### Changed

- Refreshed the model stack to the lineup verified on 2026-12-06. Google deprecated Gemini 4 Argon
  (`gemini-4-argon`) on 2026-12-01: from 2026-12-15 it can't be selected in Google AI Studio and every API request
  to it is served by Gemini 4 Carbon at Carbon rates (the same $4 / $20 Standard price). The README,
  `docs/CONFIGURATION.md`, `.env.example`, and use-case docs no longer list Argon as a current model. The new
  `docs/CONFIGURATION.md#model-lifecycle` table records it with Google's replacements (Carbon, or Gemini 4 Neon for
  faster turns) and the other lifecycle changes since 2026-11-26: `gemini-2.5-pro` and `gemini-2.5-flash` are routed
  to `gemini-3.8-flash` and `gemini-3.5-flash-lite` (2026-12-01), Claude Sonnet 4.5 retired on 2026-11-30, Claude
  Opus 4.5 retires on 2027-01-22, and Kimi K2.6 and K2.7 Code retire at the end of December 2026. No default
  changed: none pointed at Argon, `gemini-3.8-flash` stays the Gemini default, and `GEMINI_MODEL=gemini-4-argon`
  keeps working. The "GPT-6 Astra / Claude Opus 5.5 / Gemini 4 Argon / Kimi K3.1 Pro" phrase of guides, catalogs,
  and module docstrings (583 occurrences in 463 files) now names the current flagships, "GPT-6.2 Astra / Claude Opus
  5.5 / Gemini 4 Carbon / Kimi K3.1 Pro", and `tests/test_docs_model_stack_current.py` flags Gemini 4 Argon, GPT-6
  Astra, the routed Gemini 2.5 ids, and the Claude 4.5 ids in model lists.
- Refreshed the model stack to the lineup verified against the providers' model pages on 2026-11-19. GPT-6.2 Sol
  (`gpt-6.2-sol`, released 2026-11-17) is the new `OPENAI_MODEL` default, replacing `gpt-6.1-sol` at the same
  price, and GPT-6.2 Astra (`gpt-6.2-astra`) is listed as OpenAI's flagship. The superseded `gpt-6.1-sol` and
  `gpt-6-astra` stay available. Gemini 4 Neon (`gemini-4-neon`, released 2026-11-18, paid tier only) joins the
  Gemini 4 lineup. `gemini-3.8-flash` stays the Gemini default, because Neon's migration checklist repeats
  Hydrogen's warning about raw-text tool calls with no declared tools (`docs/CONFIGURATION.md#gemini-default`).
  `docs/CONFIGURATION.md` now lists the limits and prices of the three new models (including GPT-6.2's surcharge
  for requests over 272K input tokens) and GPT-6.2's API rules: reasoning effort `none` is rejected (`minimal`
  should become `low`), `temperature`, `top_p`, `logprobs`, and `top_logprobs` must be omitted on Chat Completions,
  and tool calling requires the Responses API. The adapters already comply: the OpenAI adapter sends only `model`,
  `messages`, and `max_completion_tokens` to Chat Completions and puts the tool catalog in the prompt, and the
  Gemini adapter sends only `contents`. New tests pin this for `gpt-6.2-sol`, `gpt-6.2-astra`, and
  `gemini-4-neon`. `tests/test_docs_model_stack_current.py` also checks that the README, Configuration,
  Quickstart, `.env.example`, and use-case docs state the defaults the adapters really use.
- Refreshed the model stack to the lineup verified against the providers' model pages on 2026-11-12 (README,
  `docs/CONFIGURATION.md`, `docs/QUICKSTART.md`, `.env.example`, use-case docs). `claude-fable-5-2` replaces the
  superseded `claude-fable-5-1`. `gemini-4-hydrogen` (Google's recommended upgrade from 3.8 Flash) and
  `gemini-4-carbon` (strongest reasoning) join `gemini-4-argon`, and Kimi references name the K3.1 lineup (the K2 series
  closed to new users on 2026-10-31 and retires by the end of December 2026). The parameter rules now cover Fable 5.2
  and Gemini 4 thinking levels (Hydrogen defaults to `high` and adds `xhigh`, Carbon and Argon default to `medium`).
  No default changed. `gemini-3.8-flash` stays the Gemini default on purpose, because Hydrogen's migration guide warns
  that raw-text tool calls with no declared tools, which is this adapter's `TOOL:` protocol, can end in
  `MALFORMED_FUNCTION_CALL` (see `docs/CONFIGURATION.md#gemini-default`). A Gemini candidate without text now fails
  with its `finishReason` in the run's failure reason, for example
  `Gemini candidate did not include content (finishReason=MALFORMED_FUNCTION_CALL)`.
  `tests/test_docs_model_stack_current.py` now also scans `.env.example`, matches backticked model IDs, and flags
  Claude Fable 5.1 and the Kimi K2 series in model lists.
- Guides, `docs/ADVISOR_CATALOG.md` `Stack:` lines, `docs/TOOLS.md`, and module docstrings no longer list the retired "GPT-5.5 (or 5.4) / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2" stack (about 780 changed lines across 464 files). They now name the provider flagships verified on 2026-11-07: GPT-6 Astra, Claude Opus 5.5, Gemini 4 Argon, and Kimi K3.1 Pro. The catalog's "model names are historical" note now says what changed. Old names used as tool sample data (CSV rows, YAML lists, sorted lines, base-N inputs) are unchanged, so documented outputs stay exact. `tests/test_docs_model_stack_current.py` fails if a retired name reappears inside a model list.
- `docs/TOOLS.md`: the `uuid4` and `yaml_to_json` entries had been spliced together by a bad rebase (2026-08-08), which left the `yaml_to_json` description truncated mid-sentence. Both entries are restored, and the `yaml_to_json` entry is checked against the tool (sorted keys, 2-space indent, anchors/aliases/tags/constructors and non-finite numbers rejected). Three advisor entries that sat above the `# Changelog` title moved under Unreleased → Added.
- README restructured into a short showcase: pitch with badges, hero GIF, why, an ODA mermaid diagram,
  60-second quickstart (including MCP tools), feature map, current model stack, documentation map, condensed
  use cases, and a contributing note. Templated advisor/guard sections moved verbatim to
  `docs/ADVISOR_CATALOG.md`, the built-in tool list to `docs/TOOLS.md`, and the long-form use cases to
  `docs/use-cases/PROBLEMS_THIS_SOLVES.md`. Only relative image and link paths were re-anchored; nothing was
  deleted. New end-to-end walkthrough: `docs/use-cases/USE-CASE-mcp-release-readiness.md`.
- Refreshed provider defaults to the current model stack (verified 2026-11-06): `OPENAI_MODEL=gpt-6.1-sol`,
  `GEMINI_MODEL=gemini-3.8-flash`, and `KIMI_MODEL=kimi-k3.1-pro` (Kimi K2 is being retired). Docs name
  `claude-opus-5-5` and `claude-sonnet-5-5` for the Claude Code CLI. The OpenAI/Kimi adapter now sends
  `max_completion_tokens` (32768, which covers reasoning plus visible output) instead of the deprecated
  `max_tokens: 500`. That cap could be spent entirely on reasoning by GPT-6 and Kimi K3. The adapter never
  sends `temperature`/`top_p`/`n`/penalties, which GPT-6 rejects while reasoning and which K3 fixes. Set the
  budget with `OPENAI_MAX_COMPLETION_TOKENS` / `KIMI_MAX_COMPLETION_TOKENS` for model overrides with smaller
  output limits.
- Documented the provider parameter rules for GPT-6, Claude 5.5, Gemini 3.x, and Kimi K3 in
  `docs/CONFIGURATION.md#provider-parameter-rules`. Every adapter is now guarded by a test against sending
  `temperature`/`top_p`/`top_k`/`n`/penalties/logprobs (the Gemini and Claude Code adapters are newly covered).

### Fixed

- Privacy: when a model call failed in a run without fallback providers, `run_failed` stored the provider's own error
  text, and `trace` exported it by default. That text can repeat the prompt, and for Claude Code it holds the command's
  stderr. `run`, `resume`, `fork`, and sub-agents now record the provider, the kind of failure, the HTTP status, and the
  exception class, for example `provider openai failed: HTTP Error 503 (HTTPError)`, and the same as fields in
  `provider_error`. The CLI shows the text once on stderr, with credentials masked. `trace` no longer exports the text
  that older logs hold, unless `--include-content` is given, and `resume` and `fork` no longer send a failed
  sub-agent's text from such a log to a model or copy it into new events. The `error.type` of such runs is now `connection_error` or `tls_verification`
  where it was `_OTHER`, and it no longer depends on the wording of an exception.
- Claude Code with `--output-format json`: truncated output, `is_error` that is not true or false, or a result without
  text fails the call. Before, such output became the model's answer, error message included. A failure that Claude
  Code explains only on stdout, such as a missing login, is now shown.
- A provider URL with a space or an invalid port fails the run with a reason. Before, `run` ended with a traceback that
  repeated the URL and left the run unfinished.
- Trace exports and approval previews mask more credential formats: `sk-proj-...` and `sk-ant-...` keys, Google, AWS,
  GitHub, and Slack keys, private keys, and values of `x-api-key`. A model id or finish reason that is not shaped like
  one is neither recorded nor exported.
- Redaction takes time in proportion to the length of the text. Before, it grew with the square of a long word (80,000
  characters without a space took about 2.6 seconds), which slowed down MCP tool results, memory writes, the `redact`
  tool, and `approvals show`. What is redacted did not change.
- `fork` ran the guardrails on every skill of the catalog twice, so a custom guardrail was called twice per text.
- An approved `read_skill_file` call whose skill folder was replaced by a symlink is refused with status `changed`. It
  was refused before too, but as `missing`, with the advice to pass `--skills`.
- A provider answer that is cut off midway fails the run with a recorded reason. Before, `run`, `resume`, and `fork`
  ended with a traceback and left the run unfinished.
- A Claude Code command that prints its JSON result and then hangs until the timeout keeps the cost of that result in
  the run's usage. Before, the cost was lost. The root span of `trace` also counts failed calls that reported only a
  cost.
- Provider calls refuse redirects and URLs that are not `http`/`https`. Before, an endpoint set with
  `OPENAI_BASE_URL` or `KIMI_BASE_URL` that answered with a redirect could send the API key to another host, because
  Python's `urlopen` repeats the `Authorization` header there; a `file://` URL was read as a model answer.
- `xml_parse` refuses documents with NUL characters. The parser reads such text as UTF-16, so a `DOCTYPE` with entity
  declarations written that way passed the check that refuses them, and its entities were expanded.
- `xml_parse` no longer fails a run with `maximum recursion depth exceeded` on a document that nests about 1,000 levels
  deep. It returns the depth-limited summary, as for other deep documents.
- Usage limits stay in force through a correction round of a run with `--output-schema`. The checkpoint written after an
  invalid final answer left the limits out, so `fork --at-step` at that step, or `resume` after the process died while
  the model was correcting its answer, continued without `--max-cost-usd` and the other `--max-*` limits. Event logs
  recorded before this fix still lack them at that step: pass the limits again when you fork or resume there.
- Long-term memory, post-merge review of #365. Data integrity: keys, namespaces, and scope patterns that end in a
  newline are refused (`fullmatch`); a write's TTL counts from when it holds the write lock; `memory delete --purge`
  of an expired key reports the history it erased instead of exiting 2; a derived `m-` key whose digits look like a
  phone number can be updated; metadata whose JSON type changes (`true` to `1`) is a new version instead of
  `unchanged`; metadata numbers that look like personal data are refused. Erasure: purges and prunes checkpoint and
  truncate the write-ahead log and report `wal_cleared` (`false`, with a CLI note, while another connection still
  reads an older snapshot). Store handles with and without FTS5 now coordinate under the write lock: an erasure
  without FTS5 clears the index copy, an FTS5 write first rebuilds a stale index inside its own transaction (no more
  `database disk image is malformed`), and a search checks staleness and queries in one snapshot, so it never matches
  an item's new text by its old terms or misses a fresh item.
  Scopes and forks: a namespace segment holds at most one placeholder (`agents/{bot}-{run}` let two id pairs share a
  namespace); every successful write, an `unchanged` one too, invalidates a fork's overlapping recorded reads; a
  recorded search is reused only within the fork's result limit; and a read a guardrail withheld in the source is
  read live with `withheld_in_source` instead of being dropped silently. Guardrails: `tool_result` checks cover hit
  metadata and provenance and a write's stored text and metadata, so a secret there trips the guardrail instead of
  reaching the event log, and a blocked failed call's `error` is withheld from its memory event. CLI: a store path
  under a regular file and an export to a directory or unwritable path exit 2 with an error instead of a traceback,
  and `run`, `resume`, and `fork` (also `--dry-run` and `resume` of a finished run) compare `--memory-db` with the
  event log by path before opening it, so an aliased store is no longer written to or deleted as the log's `-wal`.
- An output schema's `pattern` can no longer hide a catastrophic-backtracking shape from the check that refuses such patterns when the schema is loaded. The check scanned the pattern without reading comments, so for `(?#[)(a+)+]` it took the `[` inside the `(?#...)` comment for a character class and skipped `)(a+)+` up to the final `]`, while Python's `re` compiles a comment, the nested quantifier `(a+)+`, and a literal `]`: `run --output-schema` accepted the schema, and checking an answer of 28 `a`s against it took about 10 seconds, each further `a` roughly doubling that (`re` has no timeout), so one short answer could stall a run for hours. `#` comments and whitespace in verbose mode (`(?x)`, `(?x:...)`), a comment or global flags such as `(?i)` between a group and its quantifier, verbose mode switched on mid-pattern (Python 3.10 still accepts that), and the `{,n}` and `{,}` quantifiers got past the check the same way, and a comment could hide a backreference. The check now reads a pattern as `re` does (comments, verbose-mode whitespace, and global flags add nothing, and scoped flags such as `(?x:...)` and `(?-x:...)` switch verbose mode per group), so these patterns are refused with `the pattern repeats a group whose content varies in length ...` before anything runs, and a safe pattern whose comment mentions `(a+)+` is no longer refused. See `docs/guides/STRUCTURED_OUTPUT_GUIDE.md#safety`.
- A run on the deprecated `gemini-4-argon` can be cost-limited again. The price table had no entry for it, so with
  `GEMINI_MODEL=gemini-4-argon` (or `MULTIBOT_FAKE_MODEL=gemini-4-argon`) and `--max-cost-usd` every run stopped after
  its first model call with `max_cost_usd=1 cannot be enforced: 1 model call(s) reported no cost (unpriced model)`
  (exit code 5). Argon is now priced from 2026-12-01 at the $4 / $0.20 cached / $20 Standard rates it shares with
  Gemini 4 Carbon, which Google keeps billing after it routes Argon to Carbon on 2026-12-15; earlier calls stay
  unpriced because Argon's introductory price is not in the table. A price entry can now carry a lifecycle note, and
  every priced Argon call records `gemini-4-argon is deprecated (2026-12-01): from 2026-12-15 Google serves it with
  gemini-4-carbon at the same rates` in `cost.notes`, also when a `MULTIBOT_PRICES_FILE` entry replaces its rate.
- Cache hits on Gemini 4 Carbon (from 2026-12-01), Gemini 4 Hydrogen, and Kimi K3.1 Pro are priced at their published
  cached-input rates ($0.20, $0.075, and $0.20 per 1M tokens, verified 2026-12-06) instead of at the full input rate
  as an upper bound. Gemini 4 implicit cache hits are more frequent since durable (SSD) caching for up to 12 hours
  launched on 2026-12-04. Gemini prices now cite the Gemini API pricing page, and `PRICES_VERIFIED` is 2026-12-06.
- An output schema's `pattern` anchored with `^...$` no longer accepts a string with a trailing newline. Validation searched with Python's `re`, whose `$` also matches just before a final newline, so `{"currency": "USD\n"}` validated against `"pattern": "^[A-Z]{3}$"`: the run ended `succeeded` on its first answer, recorded that value as its `final_output`, and wrote it to `--output-file`, although the structured-output guide promises that `^...$` is a full match and JSON Schema patterns follow ECMA-262, where `$` matches only at the end of the input. Patterns are now compiled with each `$` anchor rewritten to `\Z` (the end of the string), so such an answer fails with `$.currency: does not match pattern "^[A-Z]{3}$"` and gets a correction round. A `$` in a character class or a comment, an escaped `\$`, and a `$` under the multi-line flag (`(?m)`, `(?m:...)`) keep their meaning, and errors still quote the pattern as written. `resume` re-checks a recorded output against its schema, so a finished run whose recorded output relied on the old behaviour now reports that it no longer validates. See `docs/guides/STRUCTURED_OUTPUT_GUIDE.md#limitations-and-roadmap`.
- `run --run-id <id>` no longer appends a second run to a run the event log already holds. Running the README quickstart twice against the same `--event-log` exited 0 and added the second run's events to `demo`, so `demo` held two `run_created` events: `history` showed the first run's goal next to the second run's steps, `report` counted both runs' decisions and tool calls, and `fork --at-step 1` branched from the second run's state while inheriting the first run's `run_completed` event. Like `fork --new-run-id`, `run` now refuses an id the log already holds with one line, `error: run <id> already exists in event log <path>; choose a new --run-id (resume continues an interrupted run)`, and exit code 2, before it starts MCP servers or builds the provider, and writes nothing. `AgentRunner.run` raises the new `RunExistsError` (a `ValueError`) for library callers. A run without `--run-id` still gets a fresh UUID. See `docs/QUICKSTART.md`.
- A `--run-id` that the event log doesn't hold is now a clean error in every command that takes one. `resume --run-id <unknown>` crashed with a Python traceback (`ValueError: no checkpoint found for run_id=...`, exit code 1), and it did so after starting MCP servers and building the provider. `replay --run-id <unknown>` printed nothing and `report --run-id <unknown>` printed `{"runs": []}`, both with exit code 0, as if the run existed but was empty. `resume`, `replay`, `report`, `history`, `trace`, and `fork` now print one line, `error: run <id> not found in event log <path> (recent runs: ...)`, that names up to five of the log's most recently active runs, exit with code 2, and write nothing. `resume` checks the run before it starts MCP servers or builds the provider. `resume` also no longer crashes on a run it cannot continue: a run killed before its first checkpoint, or a checkpoint that records a bot the CLI can't register (an interrupted `fork --bot`), is one `error: cannot resume run <id>: ...` line with exit code 2. `AgentRunner.resume` raises the new `RunNotFoundError` for an unknown run and `ResumeError` for the other refusals. Both subclass `ValueError`, which it raised before. A `replay --event-type` filter that matches no events still exits 0. See `docs/guides/CHECKPOINT_RESUME_GUIDE.md#which-runs-resume` and `docs/QUICKSTART.md`.
- `replay`, `report`, and `resume` no longer create a missing event log. Opening a log creates the file and its parent directories, so a mistyped `--event-log` path became a new, empty log file: `replay` printed nothing and `report` printed `{"runs": []}`, both with exit code `0`, as if the run had recorded nothing, and `resume` created the file and then crashed with a `ValueError` traceback. Like `history`, `trace`, and `fork`, these commands now check the path first and fail with one `error: event log not found: <path>` line and exit code `2`, writing nothing. Only `run` and `eval` create a log.
- `eval` no longer passes a scenario whose run called tools beyond its `expected_tools`. The tool-sequence score divided the longest common prefix by the number of expected tools, so calls after the expected ones never lowered it. A scenario expecting `["echo"]` scored `1.0` and passed (exit code `0`) when its run called `["echo", "rot13"]` or `["echo", "echo"]`, while a scenario expecting no tools failed on any call. The score now divides by the longer of the two sequences, so it is `1.0` only for exactly the expected calls in order (`0.5` in both examples). Fixtures must list every tool call the run should make, including repeats. The bundled fixtures already do. See `docs/guides/EVAL_HARNESS_GUIDE.md#scoring`.
- `trace --otlp-endpoint` no longer crashes with a Python traceback or reports a misleading error when the endpoint isn't an OTLP/HTTP receiver or the URL can't be sent. urllib doesn't wrap `http.client` errors, so a gRPC port served by gRPC C-core (which answers with HTTP/2 frames), a broken chunked answer, a non-numeric port, a space, or non-ASCII text in the path raised `BadStatusLine`, `IncompleteRead`, `InvalidURL`, or `UnicodeEncodeError`. A grpc-go OTLP/gRPC port such as Jaeger's 4317 showed only `cannot reach ...: Connection reset by peer`. Credentials in the URL never worked: with a port they looked like a DNS failure, and without one the traceback printed the password (`nonnumeric port: '<password>@host'`). Push failures are now `error: OTLP export failed: ...` with exit code 1. When the server doesn't answer with HTTP/1.x, the message says to use the OTLP/HTTP port 4318 instead of the OTLP/gRPC port 4317. An endpoint with credentials, an invalid port, or characters it must percent-encode is rejected as an invalid argument (exit code 2) before anything is read or sent, and the message never repeats the credentials. The OTEL trace export guide has a new Troubleshooting section.
- `trace --format mermaid` no longer prints model output by default. A model's reply arrow named the target of its `TOOL:`/`HANDOFF:` directive, which is whatever the model wrote before the next colon. For a malformed directive such as `TOOL: look up <customer email> with <API key>`, that target is raw model text, so the default diagram (made for pasting into GitHub) showed it without `--include-content` and without redaction, and `--include-content` showed it unredacted as well. A target is now shown by default only when it names a tool the run called or a bot it ran. Any other target appears only with `--include-content`, redacted like every other snippet. OTLP/JSON exports were not affected: they record only the directive kind (`multi_bot_agentic.llm.directive`).
- `eval` no longer scores events from earlier evaluations. Each scenario used its `scenario_id` as the run id in `<event-log-dir>/<scenario_id>.sqlite`, so running `eval` again into the same directory (the default `data/eval-logs`) appended to the earlier run, and scoring read that run's tool calls first. A regression that made a scenario call the wrong tool still passed with exit code `0` (`actual_tools` showed `["echo", "rot13"]`), and a scenario fixed after a failure kept failing until the log directory was deleted. Every scenario execution is now a new run with id `<scenario_id>-<12 hex chars>`, scores use only that run's events, and the report returns the id as `details.run_id` so the scored run can be replayed. Earlier evaluations stay in the log as separate runs.
- A bot handoff no longer outlives its run. `AgentRunner` kept the handed-off bot (`active_bot_id` and its tool allowlist) after `run()` or `resume()` returned, so the next `run()` on the same runner started as that bot instead of the constructor's `active_bot_id`. That run could call the bot's tools (for example a reader bot's `readonly_file`) although no handoff in its own event log allowed them, and its checkpoints recorded the wrong bot. Resuming a checkpoint without a bot inherited the leftover scope as well. Each `run()` and `resume()` now starts from the constructor's bot and allowlist, so a reused runner behaves like a freshly constructed one.
- 99 tool-guide demo GIFs showed nothing. 97 were 1×1-pixel, 34–43 byte placeholders, and `html-strip.gif` (160×48) and `yaml-format.gif` (160×90) were undersized with corrupt LZW data. Each one is now a terminal transcript rendered by the new `scripts/render_guide_demos.py`. The script runs the guide's python example for real (`PYTHONPATH=src`, timeout, sockets disabled) and draws the code and its actual stdout, at 960 px wide and 9–20 KB per GIF. It needs only the standard library and only replaces missing or placeholder GIFs unless you name a guide. `tests/test_demo_gifs_real.py` fails if a README or docs page embeds a GIF that is missing, structurally invalid, smaller than 200×100 px, or under 2 KB.
- 37 of those guides had a usage example that did not run or printed nothing. 25 were bare `tool.execute(...)` fragments that raised `NameError` (no imports, no `tool`; the `mime_multipart_flatten` guide also used an undefined `mime_text`). They now import the tool and `ToolInvocation`, build a sample message where needed, and print the result. 12 examples only asserted a value; they now also print it. Their prose and asserts already matched what the tools return, so no documented output changed.
- The `FanInBarrierStallAdvisor`, `OrchestratorHeartbeatGapAdvisor`, and `PlannerToolMismatchBandAdvisor` guides linked their GIFs as `../assets/demo/…`, which resolves to a nonexistent `docs/assets/`. They now link `../../assets/demo/…`.
- `resume` no longer re-executes a finished run. It used to restart the loop from the latest checkpoint with a fresh state machine, which bypassed the rule that terminal states are final. Resuming a succeeded run appended a second `run_completed`. Resuming a failed or cancelled run called the provider again (a cancelled run even executed its pending tool call) and then logged `run_completed`, so the run appeared to have succeeded. Now a run with a `run_completed`, `run_failed`, or `run_cancelled` event returns its recorded outcome idempotently (`RunResult.already_finished=True`, also available as `multi_bot_agentic.runner.recorded_outcome(event_log, run_id)`) without appending events. The CLI prints `"resumed": false` and a stderr note, keeps the 0/2 exit code of the recorded state, and reads the outcome before starting MCP servers or the provider, so it works even if those are unavailable. Interrupted runs (no terminal event) still resume from their latest checkpoint. To retry a failed or cancelled run, start a new `run`.
- The `claude_code` provider now defaults to `CLAUDE_CODE_COMMAND="claude -p"`, Claude Code's non-interactive print mode. The adapter writes the prompt to stdin and reads the reply from stdout, but the previous default (`claude`) starts an interactive session, so it could not answer. A blank `CLAUDE_CODE_COMMAND` now falls back to the default instead of failing with "command cannot be empty". If you set the variable yourself, include `-p` (e.g. `claude -p --model claude-opus-5-5`).
- `AgentRunner.resume()` now restores the bot that was active when the checkpoint was written (checkpoints record `active_bot_id`) and executes `HANDOFF:` decisions. Previously a resumed multi-bot run silently reverted to the constructor's bot scope (so a `writer`-scoped run could call planner-only tools) and failed with `unsupported action for _act: handoff`. Resuming a bot-scoped checkpoint on a runner without that bot registered now fails closed with a `ValueError`.

### Added

- **Time-travel forks** (`multi_bot_agentic.fork`, new `fork` and `history` commands, `AgentRunner.fork`).
  `fork --run-id SRC --at-step N --new-run-id DST` branches any recorded run (finished, failed, or interrupted)
  after step N into a new run. It can change the goal (`--goal`), provider (`--provider`), bot (`--bot` with a
  `--bots` registry JSON), and budget (`--max-steps`), and leaves the source untouched. The state after step N
  is rebuilt from the event log alone, without calling a provider, using the checkpoint parser `resume` uses
  (new `checkpoint.snapshot_from_event`). The fork's first event, `run_forked`, records the parent run, the fork
  step, the fork-point event's seq and SHA-256, the overrides, and a digest of the copied events. The fork then
  copies the source's events up to that point, so its `replay`, `report`, and `trace` are self-contained, and
  checkpoints its own starting state, so a fork that dies in its first step resumes with its overrides.
  `--dry-run` prints the rebuilt state, the overrides, and the first decision, and writes nothing. `history`
  lists each step's bot, action, rule, and outcome, and whether it can be forked. Every check fails closed
  before anything is written: steps beyond the last step, the terminal step, and interrupted steps are refused,
  and so are existing run ids. Bot scopes come from the registry, not the log, and may not widen the
  safety-policy allowlist. A bot switch is recorded as a handoff, so a tool request the previous bot was refused
  never runs under the new bot. `max_steps` counts the inherited steps. A new goal is answered by the model
  before earlier directives (new `observe.new-user-goal` decision rule). `report` shows each run's parent (with
  an `inherited_events_verified` digest check) and children. `trace` links a fork's root span to the parent
  run's root span with an OpenTelemetry span link, adds `multi_bot_agentic.fork.*` attributes and
  `run.forked` events, marks inherited spans, and no longer counts a fork's start as a resume. Mermaid
  diagrams mark fork points. Adds `examples/bots/release-crew.json`, `bots.load_bot_registry`, and
  `history`/`fork` smoke steps in `scripts/check.sh`. Gap vs LangGraph time travel, `crewai replay -t`, and
  `temporal workflow reset`: the original is kept, lineage is verifiable, scopes are re-checked, and it works
  offline. See `docs/guides/RUN_FORK_GUIDE.md`.
- **OpenTelemetry trace export** (`multi_bot_agentic.tracing`, new `trace` command): exports any recorded run,
  without calling a provider or tool, as an OTLP/JSON `ExportTraceServiceRequest` that follows the OpenTelemetry
  GenAI semantic conventions (semantic-conventions-genai `e6658f14c9`, 2026-11-06). A run becomes a root
  `invoke_agent` span, `invoke_agent {bot}` spans per bot, `chat {model}` (`generate_content` for Gemini) spans
  with provider, model, finish reason, and token usage when recorded, and `execute_tool {tool}` spans with MCP
  attributes. Handoffs, approvals, checkpoints, resumes, and terminal decisions are span events. Errors set status
  ERROR and `error.type`, and every span carries its decision's rule id, explanation, and rejected actions. Trace
  and span ids are SHA-256 digests of the run id and event sequence numbers, so the same run exports
  byte-identical output. `--format mermaid` draws a GitHub-renderable `sequenceDiagram` of the orchestrator,
  bots, tools, MCP servers, and human approver. `--otlp-endpoint` (with repeatable `--otlp-header`, `${VAR}`
  expansion, and `--otlp-timeout`) pushes the trace over OTLP/HTTP with stdlib `urllib`, refuses redirects, and
  never prints header values. Prompts, outputs, and tool payloads are opt-in (`--include-content`) and always
  redacted with `ObservationRedactor` and `ToolArgumentSanitizer`. Also adds `record_approval` (HITL decisions
  in the event log), `SQLiteEventLog.last_event_timestamps`, `scripts/render_terminal_gif.py`, and `trace` smoke
  steps in `scripts/check.sh`. Verified against Jaeger 2.23.0 and Mermaid 11.17.2. Gap vs OpenAI Agents SDK
  tracing, LangSmith, and CrewAI + OpenLLMetry: post-hoc, deterministic, and content-off by default. See
  `docs/guides/OTEL_TRACE_EXPORT_GUIDE.md`.
- `AgentMemoryPoisonBandAdvisor` (`agent_memory_poison_band.py`): HITL `poison_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen agent-memory poison monitors. Distinct from `SharedMemoryConflictBandAdvisor` / `PromptLeakBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/AGENT_MEMORY_POISON_BAND_ADVISOR_GUIDE.md`.
- `SharedStateWriteSkewBandAdvisor` (`shared_state_write_skew_band.py`): HITL `write_skew_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen shared-state write-skew monitors. Distinct from `SharedMemoryQuotaThrashBandAdvisor` / `SharedLockContentionBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/SHARED_STATE_WRITE_SKEW_BAND_ADVISOR_GUIDE.md`.
- `ToolResultTruncationBandAdvisor` (`tool_result_truncation_band.py`): HITL `truncation_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen tool-result truncation monitors. Distinct from `ToolResultSchemaDriftBandAdvisor` / `ToolBudgetExhaustionBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_RESULT_TRUNCATION_BAND_ADVISOR_GUIDE.md`.
- `ToolPermissionBounceBandAdvisor` (`tool_permission_bounce_band.py`): HITL tool permission bounce_ratio band guard (never auto-acts). Gap vs LangGraph/CrewAI/AutoGen tool-permission bounce monitors. Distinct from `ToolPermissionEscalationBandAdvisor` / `ToolSandboxEscapeAttemptBandAdvisor`. Stack: GPT-6.1 / Claude Sonnet 5.5 / Gemini 3.x / Kimi K3. See `docs/guides/TOOL_PERMISSION_BOUNCE_BAND_ADVISOR_GUIDE.md`.
- `AgentCapabilityDriftBandAdvisor` (`agent_capability_drift_band.py`): HITL agent capability drift_ratio band guard (never auto-acts). Gap vs LangGraph/CrewAI/AutoGen agent capability-drift monitors. Distinct from `BotCapabilityDriftAdvisor` / `ToolSchemaCompatBandAdvisor`. Stack: GPT-6.1 / Claude Sonnet 5.5 / Gemini 3.x / Kimi K3. See `docs/guides/AGENT_CAPABILITY_DRIFT_BAND_ADVISOR_GUIDE.md`.
- `SupervisorFanoutSkewBandAdvisor` (`supervisor_fanout_skew_band.py`): HITL supervisor fanout skew_ratio band guard (never auto-acts). Gap vs LangGraph/CrewAI/AutoGen supervisor fanout-skew monitors. Distinct from `OrchestratorFanoutBudgetBandAdvisor` / `CriticFanoutSkewAdvisor`. Stack: GPT-6.1 / Claude Sonnet 5.5 / Gemini 3.x / Kimi K3. See `docs/guides/SUPERVISOR_FANOUT_SKEW_BAND_ADVISOR_GUIDE.md`.
- **MCP tool bridge** (`multi_bot_agentic.mcp`): dependency-free stdio MCP client that is dual-era. A
  `server/discover` probe selects MCP 2026-07-28 with per-request `_meta` and `-32022` version retry; otherwise
  it falls back to the legacy `initialize` handshake (2025-11-25/2025-06-18/2025-03-26/2024-11-05). The era is
  cached per server process. It loads Claude-Desktop-compatible `mcpServers` configs with per-server
  `allowedTools`/`deniedTools`, call/startup timeouts, `maxResultBytes`, `redactResults`, `${VAR}` expansion, and
  a least-privilege environment. Tools are exposed as namespaced `mcp__<server>__<tool>` `ToolAdapter`s.
  New CLI: `mcp-tools`, plus `run`/`resume --mcp-config`. Provider prompts list the allowed tool catalog
  (`ModelRequest.tools`; unchanged when empty), `MULTIBOT_FAKE_TOOL` drives offline demos, and text replay shows
  MCP calls. Inspired by OpenAI Agents SDK `MCPServerStdio`, smolagents `ToolCollection.from_mcp`, PydanticAI,
  CrewAI `MCPServerAdapter`, and LangGraph `langchain-mcp-adapters`. See `docs/guides/MCP_TOOLS_GUIDE.md`.
- `HitlApprovalStarvationBandAdvisor` (`hitl_approval_starvation_band.py`): HITL `starvation_ratio` band guard (never auto-acts). Gap vs LangGraph/CrewAI/AutoGen HITL approval-starvation monitors. Distinct from `HitlTimeoutCascadeBandAdvisor` / `HitlApprovalGate`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/HITL_APPROVAL_STARVATION_BAND_ADVISOR_GUIDE.md`.
- `ToolSideEffectOrphanBandAdvisor` (`tool_side_effect_orphan_band.py`): HITL `orphan_ratio` band guard (never auto-acts). Gap vs LangGraph/CrewAI/AutoGen tool side-effect orphan monitors. Distinct from `ToolSideEffectLedgerAdvisor` / `ToolSideEffectReplayBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_SIDE_EFFECT_ORPHAN_BAND_ADVISOR_GUIDE.md`.
- `BlackboardWriteContentionBandAdvisor` (`blackboard_write_contention_band.py`): HITL `contention_ratio` band guard (never auto-acts). Gap vs LangGraph/CrewAI/AutoGen blackboard write-contention monitors. Distinct from `SharedBlackboardWriteLease` / `SharedLockContentionBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/BLACKBOARD_WRITE_CONTENTION_BAND_ADVISOR_GUIDE.md`.
- `SupervisorHandoffLoopBandAdvisor` (`supervisor_handoff_loop_band.py`): HITL `loop_ratio` band guard (never auto-acts). Gap vs LangGraph/CrewAI/AutoGen supervisor handoff-loop monitors. Distinct from `AgentHandoffLoopBandAdvisor` / `HandoffSchemaDriftBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/SUPERVISOR_HANDOFF_LOOP_BAND_ADVISOR_GUIDE.md`.


- `MemoryCompactionLagBandAdvisor` (`memory_compaction_lag_band.py`): HITL `lag_ratio` band guard (never auto-acts). Gap vs LangGraph/CrewAI/AutoGen memory-compaction lag monitors. Distinct from `SharedMemoryQuotaThrashBandAdvisor` / `SharedKvLeaseExpiryBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/MEMORY_COMPACTION_LAG_BAND_ADVISOR_GUIDE.md`.


- `HitlTimeoutCascadeBandAdvisor` (`hitl_timeout_cascade_band.py`): HITL `cascade_ratio` band guard (never auto-acts). Gap vs LangGraph/CrewAI/AutoGen HITL timeout-cascade monitors. Distinct from `HandoffTimeoutBandAdvisor` / `ToolTimeoutCascadeBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/HITL_TIMEOUT_CASCADE_BAND_ADVISOR_GUIDE.md`.


- `SubgraphRetryAmplificationBandAdvisor` (`subgraph_retry_amplification_band.py`): HITL `amplification_ratio` band guard (never auto-acts). Gap vs LangGraph/CrewAI/AutoGen subgraph retry-amplification monitors. Distinct from `ToolRetryBudgetBandGuard` / `ToolTimeoutCascadeBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/SUBGRAPH_RETRY_AMPLIFICATION_BAND_ADVISOR_GUIDE.md`.

- `AgentAffinityDecayBandAdvisor` (`agent_affinity_decay_band.py`): HITL `decay_ratio` band guard (never auto-acts). Gap vs LangGraph/CrewAI/AutoGen agent affinity-decay monitors. Distinct from `AgentAffinitySkewBandAdvisor` / `StickyBotAffinityStore`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/AGENT_AFFINITY_DECAY_BAND_ADVISOR_GUIDE.md`.

- `WorkerMailboxOverflowBandAdvisor` (`worker_mailbox_overflow_band.py`): HITL `overflow_ratio` band guard (never auto-acts). Gap vs LangGraph/CrewAI/AutoGen worker mailbox overflow monitors. Distinct from `WorkerQueueDepthBandAdvisor` / `WorkerStarvationBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/WORKER_MAILBOX_OVERFLOW_BAND_ADVISOR_GUIDE.md`.

- `CriticScoreInflationBandAdvisor` (`critic_score_inflation_band.py`): HITL `inflation_ratio` band guard (never auto-acts). Gap vs LangGraph/CrewAI/AutoGen critic score-inflation monitors. Distinct from `CriticCalibrationDriftBandAdvisor` / `CriticCollusionBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CRITIC_SCORE_INFLATION_BAND_ADVISOR_GUIDE.md`.

- `AgentTokenBudgetSkewBandAdvisor` (`agent_token_budget_skew_band.py`): HITL `skew_ratio` band guard (never auto-acts). Gap vs LangGraph/CrewAI/AutoGen agent token-budget skew monitors. Distinct from `SessionTokenBudgetLedger` / `CriticTokenBudgetBandGuard`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/AGENT_TOKEN_BUDGET_SKEW_BAND_ADVISOR_GUIDE.md`.

- `ToolSchemaCompatBandAdvisor` (`tool_schema_compat_band.py`): HITL `compat_ratio` band guard (never auto-acts). Gap vs LangGraph/CrewAI/AutoGen tool-schema compatibility monitors. Distinct from `ToolResultSchemaDriftBandAdvisor` / `ToolBudgetExhaustionBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_SCHEMA_COMPAT_BAND_ADVISOR_GUIDE.md`.

- `SharedKvLeaseExpiryBandAdvisor` (`shared_kv_lease_expiry_band.py`): HITL `expiry_ratio` band guard (never auto-acts). Gap vs LangGraph/CrewAI/AutoGen shared-KV lease-expiry monitors. Distinct from `BlackboardWriteLeaseAdvisor` / `SharedLockContentionBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/SHARED_KV_LEASE_EXPIRY_BAND_ADVISOR_GUIDE.md`.
- `PlannerGoalChurnBandAdvisor` (`planner_goal_churn_band.py`): HITL `churn_ratio` band guard (never auto-acts). Gap vs LangGraph/CrewAI/AutoGen planner goal-churn monitors. Distinct from `PlannerContextOverflowBandAdvisor` / `PlanGoalContradictionBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/PLANNER_GOAL_CHURN_BAND_ADVISOR_GUIDE.md`.
- `CriticCalibrationDriftBandAdvisor` (`critic_calibration_drift_band.py`): HITL `drift_ratio` band guard (never auto-acts). Gap vs LangGraph/CrewAI/AutoGen critic-calibration drift monitors. Distinct from `CriticCollusionBandAdvisor` / `CriticLatencySkewBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CRITIC_CALIBRATION_DRIFT_BAND_ADVISOR_GUIDE.md`.
- `AgentAffinitySkewBandAdvisor` (`agent_affinity_skew_band.py`): HITL `skew_ratio` band guard (never auto-acts). Gap vs LangGraph/CrewAI/AutoGen agent-affinity skew monitors. Distinct from `FanInSkewBandAdvisor` / `SharedStateWriteSkewBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/AGENT_AFFINITY_SKEW_BAND_ADVISOR_GUIDE.md`.
- `HandoffSchemaDriftBandAdvisor` (`handoff_schema_drift_band.py`): HITL `drift_ratio` band guard (never auto-acts). Gap vs LangGraph/CrewAI/AutoGen handoff-schema drift monitors. Distinct from `ToolResultSchemaDriftBandAdvisor` / `AgentHandoffLoopBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/HANDOFF_SCHEMA_DRIFT_BAND_ADVISOR_GUIDE.md`.
- `WorkerQueueDepthBandAdvisor` (`worker_queue_depth_band.py`): HITL `queue_depth_ratio` band guard (never auto-acts). Gap vs LangGraph/CrewAI/AutoGen worker-queue depth monitors. Distinct from `WorkerStarvationBandAdvisor` / `WorkerHeartbeatMissBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/WORKER_QUEUE_DEPTH_BAND_ADVISOR_GUIDE.md`.
- `OrchestratorPriorityInversionBandAdvisor` (`orchestrator_priority_inversion_band.py`): offline HITL `inversion_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen orchestrator priority-inversion monitors. Distinct from `OrchestratorFanInStallBandAdvisor` / `OrchestratorRetryStormBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/ORCHESTRATOR_PRIORITY_INVERSION_BAND_ADVISOR_GUIDE.md`.
- `ConsensusVoteLatencySkewBandAdvisor` (`consensus_vote_latency_skew_band.py`): offline HITL `skew_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen consensus vote latency-skew monitors. Distinct from `ConsensusQuorumStallAdvisor` / `ConsensusConfidenceBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CONSENSUS_VOTE_LATENCY_SKEW_BAND_ADVISOR_GUIDE.md`.
- `PlannerToolMismatchCascadeBandAdvisor` (`planner_tool_mismatch_cascade_band.py`): offline HITL `mismatch_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen planner-tool mismatch cascade monitors. Distinct from `PlannerToolMismatchBandAdvisor` / `PlanGoalContradictionBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/PLANNER_TOOL_MISMATCH_CASCADE_BAND_ADVISOR_GUIDE.md`.
### Added
- `SharedMemoryQuotaThrashBandAdvisor` (`shared_memory_quota_thrash_band.py`): offline HITL `thrash_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen shared-memory quota thrash monitors. Distinct from `SharedKvWriteAmplificationAdvisor` / `BlackboardReadStalenessAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/SHARED_MEMORY_QUOTA_THRASH_BAND_ADVISOR_GUIDE.md`.
- `MessageBusPartitionBandAdvisor` (`message_bus_partition_band.py`): offline HITL `partition_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen message-bus partition monitors. Distinct from `OrchestratorFanInStallBandAdvisor` / `SharedLockContentionBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/MESSAGE_BUS_PARTITION_BAND_ADVISOR_GUIDE.md`.
- `ToolIdempotencyCollisionBandAdvisor` (`tool_idempotency_collision_band.py`): offline HITL `collision_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen tool idempotency-collision monitors. Distinct from `ToolSideEffectReplayBandAdvisor` / `ToolResultSchemaDriftBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_IDEMPOTENCY_COLLISION_BAND_ADVISOR_GUIDE.md`.
- `OrchestratorFanInStallBandAdvisor` (`orchestrator_fan_in_stall_band.py`): offline HITL `stall_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen orchestrator fan-in stall monitors. Distinct from `AgentHandoffLoopBandAdvisor` / `ConsensusQuorumStallAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/ORCHESTRATOR_FAN_IN_STALL_BAND_ADVISOR_GUIDE.md`.
- `ToolBudgetExhaustionBandAdvisor` (`tool_budget_exhaustion_band.py`): offline HITL `exhaustion_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen tool budget-exhaustion monitors. Distinct from `ToolCallQuotaGuard` / `ToolRetryBudgetBandGuard`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_BUDGET_EXHAUSTION_BAND_ADVISOR_GUIDE.md`.
- `ToolSandboxEscapeAttemptBandAdvisor` (`tool_sandbox_escape_attempt_band.py`): offline HITL `attempt_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen tool sandbox-escape attempt monitors. Distinct from `ToolResultSchemaDriftBandAdvisor` / `ToolPermissionEscalationBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_SANDBOX_ESCAPE_ATTEMPT_BAND_ADVISOR_GUIDE.md`.
- `WorkerHeartbeatMissBandAdvisor` (`worker_heartbeat_miss_band.py`): offline HITL `miss_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen worker heartbeat-miss monitors. Distinct from `SupervisorRestartThrashAdvisor` / `SupervisorIdleSkewAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/WORKER_HEARTBEAT_MISS_BAND_ADVISOR_GUIDE.md`.
- `AgentHandoffLoopBandAdvisor` (`agent_handoff_loop_band.py`): offline HITL `loop_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen agent handoff-loop monitors. Distinct from `SubgraphCancelLeakAdvisor` / `PlannerGoalDriftGuard`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/AGENT_HANDOFF_LOOP_BAND_ADVISOR_GUIDE.md`.
- `CriticMajorityCaptureBandAdvisor` (`critic_majority_capture_band.py`): offline HITL `capture_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen critic majority-capture monitors. Distinct from `CriticCollusionBandAdvisor` / `CriticFanoutSkewAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CRITIC_MAJORITY_CAPTURE_BAND_ADVISOR_GUIDE.md`.
- `ToolResultSchemaDriftBandAdvisor` (`tool_result_schema_drift_band.py`): offline HITL `drift_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen tool-result schema-drift monitors. Distinct from `ToolArgSchemaDriftGuard` / `ToolResultSchemaLagAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_RESULT_SCHEMA_DRIFT_BAND_ADVISOR_GUIDE.md`.
- `SupervisorRestartThrashAdvisor` (`supervisor_restart_thrash.py`): offline HITL `restart_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen supervisor restart-thrash monitors. Distinct from `SupervisorIdleSkewAdvisor` / `OrchestratorRetryStormBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/SUPERVISOR_RESTART_THRASH_ADVISOR_GUIDE.md`.
- `ConsensusQuorumStallAdvisor` (`consensus_quorum_stall.py`): offline HITL `stall_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen consensus quorum-stall monitors. Distinct from `ConsensusQuorumBandGuard` / `ConsensusTimeoutBandGuard`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CONSENSUS_QUORUM_STALL_ADVISOR_GUIDE.md`.
- `SubgraphCancelLeakAdvisor` (`subgraph_cancel_leak.py`): offline HITL `leak_ratio` bands (never auto-acts). Gap vs LangGraph/CrewAI/AutoGen subgraph cancel-leak monitors. Distinct from `MemoryNamespaceLeakAdvisor` / `AgentLoopTokenBleedAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/SUBGRAPH_CANCEL_LEAK_ADVISOR_GUIDE.md`.
- `SharedLockContentionBandAdvisor` (`shared_lock_contention_band.py`): offline HITL `contention_ratio` bands (never auto-acts). Gap vs LangGraph/CrewAI/AutoGen shared-lock contention monitors. Distinct from `FanInBarrierStallAdvisor` / `SupervisorIdleSkewAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/SHARED_LOCK_CONTENTION_BAND_ADVISOR_GUIDE.md`.
- `CriticFanoutSkewAdvisor` (`critic_fanout_skew.py`): offline HITL `skew_ratio` bands (never auto-acts). Gap vs LangGraph/CrewAI/AutoGen critic-fanout skew monitors. Distinct from `PlannerCriticOscillationBandAdvisor` / `PlannerToolMismatchBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CRITIC_FANOUT_SKEW_ADVISOR_GUIDE.md`.
- `PlannerToolMismatchBandAdvisor` (`planner_tool_mismatch_band.py`): offline HITL `mismatch_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen planner-tool mismatch monitors. Distinct from `PlanGoalContradictionBandAdvisor` / `ToolPermissionDriftAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/PLANNER_TOOL_MISMATCH_BAND_ADVISOR_GUIDE.md`.
- `OrchestratorHeartbeatGapAdvisor` (`orchestrator_heartbeat_gap.py`): offline HITL `heartbeat_gap_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen orchestrator heartbeat monitors. Distinct from `SupervisorIdleSkewAdvisor` / `AgentHandoffLatencyAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/ORCHESTRATOR_HEARTBEAT_GAP_ADVISOR_GUIDE.md`.
- `FanInBarrierStallAdvisor` (`fan_in_barrier_stall.py`): offline HITL `stall_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen fan-in barrier stall monitors. Distinct from `SupervisorIdleSkewAdvisor` / `WorkerStarvationBandAdvisor`. Stack: GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/FAN_IN_BARRIER_STALL_ADVISOR_GUIDE.md`.
- `ToolSideEffectReplayBandAdvisor` (`tool_side_effect_replay_band.py`): offline HITL `replay_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen tool side-effect replay monitors. Distinct from `ToolTimeoutCascadeBandAdvisor` / `ActorMailboxOverflowAdvisor`. Optional later polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_SIDE_EFFECT_REPLAY_BAND_ADVISOR_GUIDE.md`.
- `BlackboardReadStalenessAdvisor` (`blackboard_read_staleness.py`): offline HITL `staleness_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen blackboard read-staleness monitors. Distinct from `BlackboardStaleEntryAdvisor` / `BlackboardLeaseThrashAdvisor`. Optional later polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/BLACKBOARD_READ_STALENESS_ADVISOR_GUIDE.md`.
- `SupervisorIdleSkewAdvisor` (`supervisor_idle_skew.py`): offline HITL `idle_skew_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen supervisor idle-skew monitors. Distinct from `WorkerStarvationBandAdvisor` / `OrchestratorRetryStormBandAdvisor`. Optional later polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/SUPERVISOR_IDLE_SKEW_ADVISOR_GUIDE.md`.
- `AgentLoopTokenBleedAdvisor` (`agent_loop_token_bleed.py`): offline HITL `token_bleed_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen agent-loop token-bleed monitors. Distinct from `PlannerCriticOscillationBandAdvisor` / `MemoryNamespaceLeakAdvisor`. Optional later polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/AGENT_LOOP_TOKEN_BLEED_ADVISOR_GUIDE.md`.
- `HandoffPayloadBloatAdvisor` (`handoff_payload_bloat.py`): offline HITL `payload_bloat_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen handoff payload-bloat monitors. Distinct from `HandoffTimeoutBandAdvisor` / `ToolTimeoutCascadeBandAdvisor`. Optional later polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/HANDOFF_PAYLOAD_BLOAT_ADVISOR_GUIDE.md`.
- `SharedKvWriteAmplificationAdvisor` (`shared_kv_write_amplification.py`): offline HITL `write_amp_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen shared-KV write-amplification monitors. Distinct from `BlackboardLeaseThrashAdvisor` / `BlackboardStaleEntryAdvisor`. Optional later polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/SHARED_KV_WRITE_AMPLIFICATION_ADVISOR_GUIDE.md`.
- `ActorMailboxOverflowAdvisor` (`actor_mailbox_overflow.py`): offline HITL `mailbox_depth_ratio` bands. Gap vs Ray/Akka/Orleans actor-mailbox overflow monitors. Distinct from `WorkerStarvationBandAdvisor` / `OrchestratorRetryStormBandAdvisor`. Optional later polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/ACTOR_MAILBOX_OVERFLOW_ADVISOR_GUIDE.md`.
- `ToolTimeoutCascadeBandAdvisor` (`tool_timeout_cascade_band.py`): offline HITL `cascade_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen tool-timeout cascade monitors. Distinct from `HandoffTimeoutBandAdvisor` / `CriticTimeoutBandAdvisor`. Optional later polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_TIMEOUT_CASCADE_BAND_ADVISOR_GUIDE.md`.
- `PlannerCriticOscillationBandAdvisor` (`planner_critic_oscillation_band.py`): offline HITL `oscillation_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen planner-critic oscillation monitors. Distinct from `PlannerReplanThrashAdvisor` / `CriticCollusionBandAdvisor`. Optional later polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/PLANNER_CRITIC_OSCILLATION_BAND_ADVISOR_GUIDE.md`.
- `ConsensusParticipationSkewAdvisor` (`consensus_participation_skew.py`): offline HITL `skew_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen consensus participation-skew monitors. Distinct from `CriticDisagreementSpreadAdvisor` / `WorkerStarvationBandAdvisor`. Optional later polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CONSENSUS_PARTICIPATION_SKEW_ADVISOR_GUIDE.md`.
- `OrchestratorRetryStormBandAdvisor` (`orchestrator_retry_storm_band.py`): offline HITL `retry_storm_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen orchestrator retry-storm band monitors. Distinct from `HandoffTimeoutBandAdvisor` / `CriticDisagreementSpreadAdvisor`. Optional later polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/ORCHESTRATOR_RETRY_STORM_BAND_ADVISOR_GUIDE.md`.
- `MemoryNamespaceLeakAdvisor` (`memory_namespace_leak.py`): offline HITL `leak_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen memory-namespace leak monitors. Distinct from `BlackboardLeaseThrashAdvisor` / `WorkerStarvationBandAdvisor`. Optional later polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/MEMORY_NAMESPACE_LEAK_ADVISOR_GUIDE.md`.
- `BlackboardLeaseThrashAdvisor` (`blackboard_lease_thrash.py`): offline HITL `thrash_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen blackboard lease-thrash monitors. Distinct from `BlackboardWriteLease` / `BlackboardStaleEntryAdvisor`. Optional later polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/BLACKBOARD_LEASE_THRASH_ADVISOR_GUIDE.md`.
- `ToolPermissionDriftAdvisor` (`tool_permission_drift.py`): offline HITL `drift_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen tool-permission drift monitors. Distinct from `ToolPermissionEscalationBandAdvisor` / `BotCapabilityDriftAdvisor`. Optional later polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_PERMISSION_DRIFT_ADVISOR_GUIDE.md`.
- `WorkerStarvationBandAdvisor` (`worker_starvation_band.py`): offline HITL `starvation_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen worker-starvation band monitors. Distinct from `OrchestratorFairnessAgingAdvisor` / `HandoffTimeoutBandAdvisor`. Optional later polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/WORKER_STARVATION_BAND_ADVISOR_GUIDE.md`.
- `HandoffTimeoutBandAdvisor` (`handoff_timeout_band.py`): offline HITL `timeout_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen handoff-timeout band monitors. Distinct from `AgentHandoffLatencyTracker` / `CriticTimeoutBandGuard`. Optional later polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/HANDOFF_TIMEOUT_BAND_ADVISOR_GUIDE.md`.
- `CriticDisagreementSpreadAdvisor` (`critic_disagreement_spread.py`): offline HITL `disagreement_ratio` bands. Gap vs AutoGen/CrewAI/LangGraph critic disagreement-spread monitors. Distinct from `CriticAgreementEntropyGate` / `CriticPairwiseKappaGate`. Optional later polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CRITIC_DISAGREEMENT_SPREAD_ADVISOR_GUIDE.md`.
- `ToolSideEffectLedgerAdvisor` (`tool_side_effect_ledger.py`): offline HITL `side_effect_ratio` bands. Gap vs LangGraph/CrewAI/AutoGen tool side-effect ledger monitors. Distinct from `ToolCallQuotaGuard` / `ToolIdempotencyCache`. Optional later polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_SIDE_EFFECT_LEDGER_ADVISOR_GUIDE.md`.
- `SubgraphRecursionCapAdvisor` (`src/multi_bot_agentic/subgraph_recursion_cap.py`): Flag recursion_depth_ratio vs soft/hard budgets with HITL bands (never network I/O). Gap vs LangGraph/CrewAI subgraph recursion-cap monitors. Distinct from `PlannerStepBudgetBandAdvisor` / `ToolCallQuotaGuard`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/SUBGRAPH_RECURSION_CAP_ADVISOR_GUIDE.md`.
- `ToolResultSchemaLagAdvisor` (`src/multi_bot_agentic/tool_result_schema_lag.py`): Flag lag_ratio vs soft/hard budgets with HITL bands (never network I/O). Gap vs LangGraph/CrewAI/AutoGen tool-result schema lag monitors. Distinct from `ToolArgSchemaDriftGuard` / `ToolResultSchemaHashAdvisor`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_RESULT_SCHEMA_LAG_ADVISOR_GUIDE.md`.
- `ParallelToolCollisionAdvisor` (`src/multi_bot_agentic/parallel_tool_collision.py`): Flag collision_ratio vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph parallel tool-collision monitors. Distinct from `ToolCallWaveAdvisor` / `ToolResultDeduper`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/PARALLEL_TOOL_COLLISION_ADVISOR_GUIDE.md`.
- `PlannerReplanThrashAdvisor` (`src/multi_bot_agentic/planner_replan_thrash.py`): Flag replan_thrash_ratio vs soft/hard budgets with HITL bands (never network I/O). Gap vs LangGraph/CrewAI/AutoGen planner replan-thrash monitors. Distinct from `PlannerHorizonBandAdvisor` / `PlannerStepBudgetBandAdvisor`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/PLANNER_REPLAN_THRASH_ADVISOR_GUIDE.md`.
- `OrchestratorFanoutBudgetBandAdvisor` (`src/multi_bot_agentic/orchestrator_fanout_budget.py`): Flag fanout_ratio vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph orchestrator fan-out budget monitors. Distinct from `OrchestratorCascadeFailureAdvisor` / `OrchestratorFairnessAgingAdvisor`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/ORCHESTRATOR_FANOUT_BUDGET_BAND_ADVISOR_GUIDE.md`.
- `CriticQuorumHysteresisAdvisor` (`src/multi_bot_agentic/critic_quorum_hysteresis.py`): Flag hysteresis_score vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph critic-quorum hysteresis monitors. Distinct from `ConsensusQuorumBandGuard` / `CriticSelfConsistencyBandGuard`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CRITIC_QUORUM_HYSTERESIS_ADVISOR_GUIDE.md`.
- `ToolPermissionEscalationBandAdvisor` (`src/multi_bot_agentic/tool_permission_escalation_band.py`): Flag escalation_score vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph tool-permission escalation monitors. Distinct from `ToolPermissionAllowlist` / `AgentCapabilityRevocationBandAdvisor`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_PERMISSION_ESCALATION_BAND_ADVISOR_GUIDE.md`.
- `PlannerHorizonBandAdvisor` (`src/multi_bot_agentic/planner_horizon_band.py`): Flag horizon_steps_ratio vs soft/hard budgets with HITL bands (never network I/O). Gap vs LangGraph/CrewAI/AutoGen planner-horizon monitors. Distinct from `PlannerStepBudgetBandAdvisor` / `PlannerDepthCapAdvisor`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/PLANNER_HORIZON_BAND_ADVISOR_GUIDE.md`.
- `BlackboardCasWriteSkewGuard` (`src/multi_bot_agentic/blackboard_cas_write_skew.py`): Flag write_skew_score vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph shared-blackboard CAS/write-skew guards. Distinct from `SharedBlackboardWriteLease` / `BlackboardWriteAmplificationGuard`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/BLACKBOARD_CAS_WRITE_SKEW_GUARD_GUIDE.md`.
- `ToolArgSchemaDriftGuard` (`src/multi_bot_agentic/tool_arg_schema_drift.py`): Flag schema_drift_score vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph tool-argument schema-drift guards. Distinct from `SchemaValidate` / `ToolResultSizeBombGuard`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_ARG_SCHEMA_DRIFT_GUARD_GUIDE.md`.
- `PlannerStepBudgetBandAdvisor` (`src/multi_bot_agentic/planner_step_budget_band.py`): Flag steps_used_ratio vs soft/hard budgets with HITL bands (never network I/O). Gap vs LangGraph/CrewAI/AutoGen planner step-budget monitors. Distinct from `PlannerDepthCapAdvisor` / `PlannerReplanBudgetAdvisor`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/PLANNER_STEP_BUDGET_BAND_ADVISOR_GUIDE.md`.
- `ToolSandboxSyscallDenylistGuard` (`src/multi_bot_agentic/tool_sandbox_syscall_denylist.py`): Flag denied_syscall_rate vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph tool-sandbox syscall denylist guards. Distinct from `ToolSandboxEgressGuard` / `ToolSandboxNetworkExfilGuard`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_SANDBOX_SYSCALL_DENYLIST_GUARD_GUIDE.md`.
- `AgentCapabilityRevocationBandAdvisor` (`src/multi_bot_agentic/agent_capability_revocation.py`): Flag revocation_score vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph agent-capability revocation band advisors. Distinct from `ToolSandboxDnsRebindGuard` / `OrphanTaskSweeperGuard`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/AGENT_CAPABILITY_REVOCATION_ADVISOR_GUIDE.md`.
- `ConsensusVoteStuffingBandAdvisor` (`src/multi_bot_agentic/consensus_vote_stuffing.py`): Flag stuffing_score vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph consensus vote-stuffing band advisors. Distinct from `CriticCollusionBandAdvisor` / `CriticAgreementEntropyAdvisor`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CONSENSUS_VOTE_STUFFING_ADVISOR_GUIDE.md`.
- `CriticTimeoutCascadeGuard` (`src/multi_bot_agentic/critic_timeout_cascade.py`): Flag cascade_score vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph critic-timeout cascade guards. Distinct from `CriticTimeoutBandAdvisor` / `OrchestratorCascadeFailureAdvisor`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CRITIC_TIMEOUT_CASCADE_GUARD_GUIDE.md`.
- `PlanGoalContradictionBandAdvisor` (`src/multi_bot_agentic/plan_goal_contradiction_band.py`): Flag contradiction_score vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph plan-goal contradiction band advisors. Distinct from `PlannerGoalDriftGuard` / `PlanStepCycleDetectorGuard`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/PLAN_GOAL_CONTRADICTION_BAND_ADVISOR_GUIDE.md`.
- `ToolResultSizeBombGuard` (`src/multi_bot_agentic/tool_result_size_bomb.py`): Flag result_bytes vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph tool-result size-bomb guards. Distinct from `ToolArgByteBudgetGuard` / `ToolResultPoisoningGuard`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_RESULT_SIZE_BOMB_GUARD_GUIDE.md`.
- `MessageBusPoisonPillGuard` (`src/multi_bot_agentic/message_bus_poison_pill.py`): Flag poison_score vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph message-bus poison-pill guards. Distinct from `MessageBusBackpressureAdvisor` / `SharedMemoryPoisoningGuard`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/MESSAGE_BUS_POISON_PILL_GUARD_GUIDE.md`.
- `CriticCollusionBandAdvisor` (`src/multi_bot_agentic/critic_collusion_band.py`): Flag collusion_score vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph critic-collusion band advisors. Distinct from `CriticAgreementEntropyAdvisor` / `CriticVerdictDiversityAdvisor`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CRITIC_COLLUSION_BAND_ADVISOR_GUIDE.md`.
- `ToolSandboxDnsRebindGuard` (`src/multi_bot_agentic/tool_sandbox_dns_rebind.py`): Flag rebind_score vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph tool-sandbox DNS-rebinding guards. Distinct from `ToolSandboxNetworkExfilGuard` / `ToolSandboxEgressGuard`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_SANDBOX_DNS_REBIND_GUARD_GUIDE.md`.
- `OrphanTaskSweeperGuard` (`src/multi_bot_agentic/orphan_task_sweeper.py`): Flag orphan_count vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph orphan-task sweepers. Distinct from `DeadLetterToolQueue` / `RunDeadlineWatchdog`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/ORPHAN_TASK_SWEEPER_GUARD_GUIDE.md`.
- `PromptLeakBandAdvisor` (`src/multi_bot_agentic/prompt_leak_band.py`): Flag leak_score vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph prompt-leak band advisors. Distinct from `ArgumentSanitizer` / `ToolResultPoisoningGuard`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/PROMPT_LEAK_BAND_ADVISOR_GUIDE.md`.
- `AgentDeadlockDetectorGuard` (`src/multi_bot_agentic/agent_deadlock_detector.py`): Flag deadlock_score vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph agent-deadlock detectors. Distinct from `PlanStepCycleDetectorGuard` / `OrchestratorCascadeFailureAdvisor`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/AGENT_DEADLOCK_DETECTOR_GUARD_GUIDE.md`.
- `ToolSandboxNetworkExfilGuard` (`src/multi_bot_agentic/tool_sandbox_network_exfil.py`): Flag exfil_score vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph tool-sandbox network-exfil guards. Distinct from `ToolSandboxDiskQuotaGuard` / `ToolSandboxMemoryQuotaGuard`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_SANDBOX_NETWORK_EXFIL_GUARD_GUIDE.md`.
- `SharedMemoryPoisoningGuard` (`src/multi_bot_agentic/shared_memory_poisoning.py`): Flag shared-memory poison_score vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph shared-memory poisoning guards. Distinct from `SharedMemoryConflictBandAdvisor` / `ToolResultPoisoningGuard`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/SHARED_MEMORY_POISONING_GUARD_GUIDE.md`.
- `AgentHandoffLatencyAdvisor` (`src/multi_bot_agentic/agent_handoff_latency.py`): Advise agent handoff latency_ms vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph agent-handoff latency advisors. Distinct from `AgentHandoffDepthLimiter` / `MultiBotLatencyBudgetAdvisor`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/AGENT_HANDOFF_LATENCY_ADVISOR_GUIDE.md`.
- `PlanStepCycleDetectorGuard` (`src/multi_bot_agentic/plan_step_cycle_detector.py`): Flag plan-step cycle_score vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph plan-step cycle detectors. Distinct from `PlannerDepthCapAdvisor` / `PlanStepDependencyAdvisor`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/PLAN_STEP_CYCLE_DETECTOR_GUARD_GUIDE.md`.
- `ToolResultPoisoningGuard` (`src/multi_bot_agentic/tool_result_poisoning.py`): Flag tool-result poison_score vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph tool-result poisoning guards. Distinct from `ToolResultPiiGate` / `ToolResultSchemaHashGate`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_RESULT_POISONING_GUARD_GUIDE.md`.
- `ConsensusQuorumBandGuard` (`src/multi_bot_agentic/consensus_quorum_band.py`): Flag consensus shortfall_ratio vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph consensus quorum band guards. Distinct from `VoteTieBreakAdvisor` / `CriticSelfConsistencyBandGuard`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CONSENSUS_QUORUM_BAND_GUARD_GUIDE.md`.
- `BotCapabilityDriftAdvisor` (`src/multi_bot_agentic/bot_capability_drift.py`): Advise bot capability drift_ratio vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph bot capability-drift advisors. Distinct from `StickyBotAffinityAdvisor` / `BotTurnFairnessAdvisor`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/BOT_CAPABILITY_DRIFT_ADVISOR_GUIDE.md`.
- `BlackboardStaleEntryAdvisor` (`src/multi_bot_agentic/blackboard_stale_entry.py`): Advise blackboard stale-entry age with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph blackboard stale-entry advisors. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/BLACKBOARD_STALE_ENTRY_ADVISOR_GUIDE.md`.
- `PlannerDepthCapAdvisor` (`src/multi_bot_agentic/planner_depth_cap.py`): Advise planner plan_depth vs soft/hard caps with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph planner depth caps. Distinct from `PlannerCostCeilingAdvisor` / `PlannerBeamWidthLimiter`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/PLANNER_DEPTH_CAP_ADVISOR_GUIDE.md`.
- `ToolRetryBudgetBandGuard` (`src/multi_bot_agentic/tool_retry_budget.py`): Flag tool retry_count vs soft/hard budgets with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph tool-retry budget guards. Distinct from `retry_backoff` / `TurnBudgetLimiter`. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_RETRY_BUDGET_BAND_GUARD_GUIDE.md`.
- `MessageBusBackpressureAdvisor` (`src/multi_bot_agentic/message_bus_backpressure.py`): Advise message-bus queue-depth backpressure with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph message-bus backpressure. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/MESSAGE_BUS_BACKPRESSURE_ADVISOR_GUIDE.md`.
- `OrchestratorCascadeFailureAdvisor` (`src/multi_bot_agentic/orchestrator_cascade_failure.py`): Advise orchestrator cascade-failure depth with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph cascade-failure controls. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/ORCHESTRATOR_CASCADE_FAILURE_ADVISOR_GUIDE.md`.
- `CriticSelfConsistencyBandGuard` (`src/multi_bot_agentic/critic_self_consistency.py`): Flag critic self-consistency (disagreement rate) with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph critic self-consistency. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CRITIC_SELF_CONSISTENCY_BAND_GUARD_GUIDE.md`.
- `CriticTokenBudgetBandGuard` (`src/multi_bot_agentic/critic_token_budget.py`): Flag critic token-budget pressure with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph critic token budgets. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CRITIC_TOKEN_BUDGET_BAND_GUARD_GUIDE.md`.
- `ToolSandboxDiskQuotaGuard` (`src/multi_bot_agentic/tool_sandbox_disk_quota.py`): Flag tool-sandbox disk quota pressure with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph tool-sandbox disk quotas. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_SANDBOX_DISK_QUOTA_GUARD_GUIDE.md`.
- `OrchestratorFairnessAgingAdvisor` (`src/multi_bot_agentic/orchestrator_fairness_aging.py`): Advise orchestrator fairness aging (wait age) with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph fairness-aging controls. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/ORCHESTRATOR_FAIRNESS_AGING_ADVISOR_GUIDE.md`.
- `PlannerCostCeilingAdvisor` (`src/multi_bot_agentic/planner_cost_ceiling.py`): Advise planner USD cost vs ceiling with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph planner cost ceilings. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/PLANNER_COST_CEILING_ADVISOR_GUIDE.md`.
- `CriticLatencySloBandGuard` (`src/multi_bot_agentic/critic_latency_slo.py`): Flag critic-pass latency vs SLO with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph critic latency SLOs. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CRITIC_LATENCY_SLO_BAND_GUARD_GUIDE.md`.
- `ToolSandboxMemoryQuotaGuard` (`src/multi_bot_agentic/tool_sandbox_memory_quota.py`): Flag tool-sandbox memory quota pressure with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph tool-sandbox memory quotas. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_SANDBOX_MEMORY_QUOTA_GUARD_GUIDE.md`.
- `CriticPairwiseKappaGate` (`src/multi_bot_agentic/critic_pairwise_kappa.py`): Gate critic pairwise Cohen-kappa agreement with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph critic pairwise kappa. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CRITIC_PAIRWISE_KAPPA_GATE_GUIDE.md`.
- `ToolSandboxCpuQuotaGuard` (`src/multi_bot_agentic/tool_sandbox_cpu_quota.py`): Flag tool-sandbox CPU quota pressure with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph sandbox CPU quotas. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_SANDBOX_CPU_QUOTA_GUARD_GUIDE.md`.
- `SharedMemoryTtlEvictionAdvisor` (`src/multi_bot_agentic/shared_memory_ttl_eviction.py`): Advise shared-memory TTL eviction pressure with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph shared-memory TTL eviction. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/SHARED_MEMORY_TTL_EVICTION_ADVISOR_GUIDE.md`.
- `MultiBotLatencyBudgetAllocator` (`src/multi_bot_agentic/multi_bot_latency_budget.py`): Allocate per-bot latency shares vs a session budget with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph multi-bot latency budget allocators. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/MULTI_BOT_LATENCY_BUDGET_ALLOCATOR_GUIDE.md`.
- `ToolResultCardinalityGate` (`src/multi_bot_agentic/tool_result_cardinality.py`): Gate tool-result cardinality with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph tool-result cardinality controls. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_RESULT_CARDINALITY_GATE_GUIDE.md`.
- `PlannerBeamWidthLimiter` (`src/multi_bot_agentic/planner_beam_width.py`): Cap planner beam width with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph planner beam-width controls. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/PLANNER_BEAM_WIDTH_LIMITER_GUIDE.md`.
- `ToolSandboxEgressClassGuard` (`src/multi_bot_agentic/tool_sandbox_egress.py`): Classify tool sandbox egress with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph sandbox egress classes. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_SANDBOX_EGRESS_CLASS_GUARD_GUIDE.md`.
- `CriticAgreementEntropyGate` (`src/multi_bot_agentic/critic_agreement_entropy.py`): Gate critic agreement entropy with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph critic agreement entropy. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CRITIC_AGREEMENT_ENTROPY_GATE_GUIDE.md`.
- `BlackboardWriteAmplificationBandGuard` (`src/multi_bot_agentic/blackboard_write_amplification.py`): Flag blackboard write-amplification with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph write amplification. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/BLACKBOARD_WRITE_AMPLIFICATION_BAND_GUARD_GUIDE.md`.
- `ToolInvocationDeadlineGuard` (`src/multi_bot_agentic/tool_invocation_deadline.py`): Flag per-tool invocation deadline pressure with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph tool deadlines. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_INVOCATION_DEADLINE_GUARD_GUIDE.md`.
- `CriticTimeoutBandGuard` (`src/multi_bot_agentic/critic_timeout_band.py`): Flag critic-pass waits vs timeout with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph critic timeouts. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CRITIC_TIMEOUT_BAND_GUARD_GUIDE.md`.
- `FanInSkewBandGuard` (`src/multi_bot_agentic/fan_in_skew_band.py`): Flag fan-in completion-time skew with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph fan-in skew. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/FAN_IN_SKEW_BAND_GUARD_GUIDE.md`.
- `PlannerGoalDriftGuard` (`src/multi_bot_agentic/planner_goal_drift.py`): Flag planner step goal drift with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph planner goal drift. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/PLANNER_GOAL_DRIFT_GUARD_GUIDE.md`.
- `ToolResultSchemaHashGate` (`src/multi_bot_agentic/tool_result_schema_hash.py`): Flag tool-result schema hash drift with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph schema drift. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_RESULT_SCHEMA_HASH_GATE_GUIDE.md`.
- `ConsensusTimeoutBandGuard` (`src/multi_bot_agentic/consensus_timeout_band.py`): Flag consensus waits vs timeout with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph consensus timeouts. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CONSENSUS_TIMEOUT_BAND_GUARD_GUIDE.md`.
- `ToolResultPiiRedactionGate` (`src/multi_bot_agentic/tool_result_pii_gate.py`): Gate tool-result PII patterns with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph tool-result PII controls. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_RESULT_PII_REDACTION_GATE_GUIDE.md`.
- `SharedMemoryConflictBandGuard` (`src/multi_bot_agentic/shared_memory_conflict_band.py`): Flag shared-memory version-skew conflicts with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph CRDT conflict surfacing. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/SHARED_MEMORY_CONFLICT_BAND_GUARD_GUIDE.md`.- `PlannerReplanBudgetLimiter` (`src/multi_bot_agentic/planner_replan_budget.py`): Cap planner replan attempts with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph unbounded replans. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/PLANNER_REPLAN_BUDGET_LIMITER_GUIDE.md`.
- `OrchestratorStallWatchdog` (`src/multi_bot_agentic/orchestrator_stall_watchdog.py`): Flag stalled orchestrator loops from seconds-since-progress with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph stuck orchestrators. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/ORCHESTRATOR_STALL_WATCHDOG_GUIDE.md`.
- `ConsensusQuorumFloorGuard` (`src/multi_bot_agentic/consensus_quorum_floor.py`): Require a minimum yes-vote floor before consensus with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph thin-quorum consensus. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CONSENSUS_QUORUM_FLOOR_GUARD_GUIDE.md`.
- `AgentHandoffDepthLimiter` (`src/multi_bot_agentic/agent_handoff_depth.py`): Cap chained bot-to-bot handoff depth with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph unbounded nested handoffs. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/AGENT_HANDOFF_DEPTH_LIMITER_GUIDE.md`.
- `BotSpawnBudgetLimiter` (`src/multi_bot_agentic/bot_spawn_budget.py`): Cap dynamic bot spawns per session with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph unbounded agent spawning. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/BOT_SPAWN_BUDGET_LIMITER_GUIDE.md`.
- `CriticVerdictDiversityGate` (`src/multi_bot_agentic/critic_verdict_diversity.py`): Flag low-diversity / echo-chamber critic verdicts with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph critic echo chambers. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CRITIC_VERDICT_DIVERSITY_GATE_GUIDE.md`.
- `ToolArgByteBudgetGuard` (`src/multi_bot_agentic/tool_arg_byte_budget.py`): Cap serialized tool-argument bytes with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph unbounded tool-arg payloads. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_ARG_BYTE_BUDGET_GUARD_GUIDE.md`.
- `SharedMemoryQuotaGuard` (`src/multi_bot_agentic/shared_memory_quota.py`): Per-bot shared-blackboard write quota with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph unbounded shared-state writes. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/SHARED_MEMORY_QUOTA_GUARD_GUIDE.md`.
- `VoteTieBreakPolicy` (`src/multi_bot_agentic/vote_tie_break.py`): Deterministic vote tie-break with HITL bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph voting ties. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/VOTE_TIE_BREAK_POLICY_GUIDE.md`.
- `CriticPassBudgetLimiter` (`src/multi_bot_agentic/critic_pass_budget.py`): Cap critic re-pass loops with HITL exhaust bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph unbounded critic revisions. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CRITIC_PASS_BUDGET_LIMITER_GUIDE.md`.
- `ToolOutputSchemaGate` (`src/multi_bot_agentic/tool_output_schema_gate.py`): Gate tool outputs against required keys with HITL pass/fail (never network I/O). Gap vs AutoGen/CrewAI/LangGraph tool-result schema checks. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_OUTPUT_SCHEMA_GATE_GUIDE.md`.
- `BotIdleTimeoutEvictor` (`src/multi_bot_agentic/bot_idle_timeout.py`): Evict idle bots with HITL timeout bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph idle worker cleanup. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/BOT_IDLE_TIMEOUT_EVICTOR_GUIDE.md`.
- `DebateRoundLimiter` (`src/multi_bot_agentic/debate_round_limiter.py`): Cap multi-bot debate rounds with HITL exhaust bands (never network I/O). Gap vs AutoGen/CrewAI/LangGraph unbounded debate loops. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/DEBATE_ROUND_LIMITER_GUIDE.md`.
- `ConsensusConfidenceBandAdvisor` (`src/multi_bot_agentic/consensus_confidence_band.py`): Map winning vote share into HITL confidence bands (never network I/O) Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CONSENSUS_CONFIDENCE_BAND_ADVISOR_GUIDE.md`.
- `DeterministicRunSeedGuard` (`src/multi_bot_agentic/deterministic_run_seed.py`): Pin/validate deterministic run seeds for reproducible multi-bot runs (never network I/O) Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/DETERMINISTIC_RUN_SEED_GUARD_GUIDE.md`.
- `ToolCallWaveScheduler` (`src/multi_bot_agentic/tool_call_wave.py`): Dependency-depth parallel tool-call waves (advisory/hard; never network I/O) Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_CALL_WAVE_SCHEDULER_GUIDE.md`.
- `BotHeartbeatLivenessWatchdog` (`src/multi_bot_agentic/bot_heartbeat.py`): Per-bot heartbeat liveness (alive/stale/unknown; never network I/O) Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/BOT_HEARTBEAT_LIVENESS_WATCHDOG_GUIDE.md`.
- `SharedBlackboardWriteLease` (`src/multi_bot_agentic/blackboard_write_lease.py`): Exclusive time-bounded blackboard write leases (advisory/hard; never network I/O) Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/SHARED_BLACKBOARD_WRITE_LEASE_GUIDE.md`.
- `FanInBarrierGate` (`src/multi_bot_agentic/fanin_barrier.py`): Fan-in barrier releasing after N distinct bot arrivals (advisory/hard; never network I/O) Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/FAN_IN_BARRIER_GATE_GUIDE.md`.
- `BlackboardEntryTtlEvictor` (`src/multi_bot_agentic/blackboard_ttl.py`): Per-key TTL tracking/eviction for shared blackboard entries (never network I/O) Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/BLACKBOARD_ENTRY_TTL_EVICTOR_GUIDE.md`.
- `PlanStepDependencyResolver` (`src/multi_bot_agentic/plan_step_dependency.py`): Topological plan-step ordering with cycle/missing-dep detection (never network I/O) Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/PLAN_STEP_DEPENDENCY_RESOLVER_GUIDE.md`.
- `BotRoleConflictDetector` (`src/multi_bot_agentic/bot_role_conflict.py`): Exclusive role-tag collision detector per session (advisory/hard; never network I/O) Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/BOT_ROLE_CONFLICT_DETECTOR_GUIDE.md`.
- `ToolResultFingerprintDeduper` (`src/multi_bot_agentic/tool_result_deduper.py`): Fingerprint-hash tool-result dedupe per session to avoid re-injecting identical observations (never network I/O) Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_RESULT_FINGERPRINT_DEDUPER_GUIDE.md`.
- `HitlEscalationCooldownGate` (`src/multi_bot_agentic/hitl_escalation_cooldown.py`): Cooldown after HITL deny/reject to block immediate re-escalation (advisory/hard; never network I/O) Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/HITL_ESCALATION_COOLDOWN_GATE_GUIDE.md`.
- `BotTurnFairnessScheduler` (`src/multi_bot_agentic/bot_turn_fairness.py`): Per-session least-served bot turn fairness with advisory/hard skew cap (never network I/O) Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/BOT_TURN_FAIRNESS_SCHEDULER_GUIDE.md`.
- `ToolCallQuotaGuard` (`src/multi_bot_agentic/tool_call_quota.py`): Per-tool call quota per session with advisory/hard deny after N calls (never network I/O). Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_CALL_QUOTA_GUARD_GUIDE.md`.
- `BotSkillTagRouter` (`src/multi_bot_agentic/bot_skill_router.py`): Route tasks to best bot_id by skill-tag overlap (ranked matches / winner). Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/BOT_SKILL_TAG_ROUTER_GUIDE.md`.
- `SessionTokenBudgetLedger` (`src/multi_bot_agentic/session_token_budget.py`): Soft/hard cumulative token budget per session (ok/soft/hard status; never kills processes). Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/SESSION_TOKEN_BUDGET_LEDGER_GUIDE.md`.
- `BotVoteConsensusAggregator` (`src/multi_bot_agentic/bot_vote.py`): Majority/plurality vote across bot answers for HITL consensus. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/BOT_VOTE_CONSENSUS_AGGREGATOR_GUIDE.md`.
- `SessionTtlExpirer` (`src/multi_bot_agentic/session_ttl.py`): Per-session idle TTL with advisory/hard expiry (resets on activity). Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/SESSION_TTL_EXPIRER_GUIDE.md`.
- `ToolCallLatencyTracker` (`src/multi_bot_agentic/tool_latency.py`): Per-tool latency samples with advisory p50/p95 (never kills tools). Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_CALL_LATENCY_TRACKER_GUIDE.md`.
- `CriticBotVerdictGate` (`src/multi_bot_agentic/critic_verdict.py`): Critic accept/revise/reject verdict gate. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CRITIC_BOT_VERDICT_GUIDE.md`.
- `ConversationTurnBudgetGuard` (`src/multi_bot_agentic/turn_budget.py`): Max turns per session advisory/hard gate. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/CONVERSATION_TURN_BUDGET_GUIDE.md`.
- `ToolPermissionAllowlist` (`src/multi_bot_agentic/tool_permission.py`): Per-bot tool ACL allow/deny gate. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_PERMISSION_ALLOWLIST_GUIDE.md`.
- `StickyBotAffinityStore` (`src/multi_bot_agentic/sticky_bot_affinity.py`): pin session_id→bot_id for multi-bot continuity. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/STICKY_BOT_AFFINITY_GUIDE.md`.
- `RunDeadlineWatchdog` (`src/multi_bot_agentic/run_deadline.py`): advisory wall-clock deadline with remaining/expired status (never kills processes). Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/RUN_DEADLINE_WATCHDOG_GUIDE.md`.
- `ToolCallIdempotencyCache` (`src/multi_bot_agentic/tool_idempotency_cache.py`): retry-safe tool result cache by hash(tool+canonical args). Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/TOOL_CALL_IDEMPOTENCY_CACHE_GUIDE.md`.
- `BotHandoffReceiptStore`: see `docs/guides/BOT_HANDOFF_RECEIPT_GUIDE.md`.
- `DeadLetterToolQueue` (`src/multi_bot_agentic/dead_letter_tool_queue.py`): offline HITL feature. Optional polish via GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x / Kimi K2. See `docs/guides/DEAD_LETTER_TOOL_QUEUE_GUIDE.md`.
- `ToolResultTruncator`: soft mid-string truncation for oversized tool result strings before LLM context (AutoGen/CrewAI/LangGraph unbounded payload gap; distinct from user-facing `truncate` tool). See `docs/guides/TOOL_RESULT_TRUNCATOR_GUIDE.md`.
- `AdaptiveConcurrencyLimiter`: global in-flight tool cap with optional adaptive shrink on errors (AutoGen unbounded fanout gap; distinct from RateLimitedToolRunner / ParallelFanOut). See `docs/guides/ADAPTIVE_CONCURRENCY_LIMITER_GUIDE.md`.
- `RunReplayDiff`: compare two event-log runs for drift on event_type/state/payload while ignoring timestamps (AutoGen/CrewAI run-to-run drift gap; distinct from EventLogCompactor). See `docs/guides/RUN_REPLAY_DIFF_GUIDE.md`.
- `ToolArgumentSanitizer`: scrub secrets from tool args dicts before execute (AutoGen/CrewAI raw-args gap; distinct from ObservationRedactor). See `docs/guides/TOOL_ARGUMENT_SANITIZER_GUIDE.md`.
- `SpeculativeToolPrefetch`: rank likely next tools without executing (LangGraph parallel-node / CrewAI async gap). See `docs/guides/SPECULATIVE_TOOL_PREFETCH_GUIDE.md`.
- `EventLogCompactor`: bounded head/tail compaction for long event lists/JSONL (LangSmith/Langfuse retention gap). See `docs/guides/EVENT_LOG_COMPACTOR_GUIDE.md`.
- `ToolRetryBackoffPolicy`: jittered exponential retries for transient tool failures (distinct from circuit breaker; LangGraph/CrewAI gap). See `docs/guides/TOOL_RETRY_BACKOFF_GUIDE.md`.
- `ObservationRedactor`: scrub emails/phones/SSN-like/API tokens from observations before event logs (AutoGen/CrewAI gap). See `docs/guides/OBSERVATION_REDACTOR_GUIDE.md`.
- `ToolCircuitBreaker`: per-tool closed/open/half-open failure isolation (LangGraph/CrewAI gap). See `docs/guides/TOOL_CIRCUIT_BREAKER_GUIDE.md`.
- `BudgetedStepPlanner`: token/cost-aware step caps before LLM calls (LangGraph unbounded-loop gap). See `docs/guides/BUDGETED_STEP_PLANNER_GUIDE.md`.
- `ToolResultSchemaValidator`: post-tool result schema guard (required metadata keys + type checks). See `docs/guides/TOOL_RESULT_SCHEMA_VALIDATOR_GUIDE.md`.
- `ConversationSummarizer`: extractive head/tail + keyword rolling summary for long multi-bot transcripts (CrewAI/LangChain summary-memory gap). See `docs/guides/CONVERSATION_SUMMARIZER_GUIDE.md`.
- `RateLimitedToolRunner`: per-tool sliding-window rate limit around `ToolAdapter.execute` with retry_after (CrewAI/AutoGen concurrency gap). See `docs/guides/RATE_LIMITED_TOOL_RUNNER_GUIDE.md`.
- `SharedBlackboard`: cross-bot key/value scratchpad with revision tracking and size caps (CrewAI/AutoGen shared-memory gap). See `docs/guides/SHARED_BLACKBOARD_GUIDE.md`.
- Parallel fan-out: `ParallelFanOut` / `FanOutTask` / `FanOutResult` with order-preserving `ThreadPoolExecutor` batches and `merge_answers` (guide `PARALLEL_FANOUT_GUIDE.md`). Gap vs CrewAI/AutoGen crews and LangGraph parallel nodes: callable workers, no graph runtime.
- HITL approval gate: `HitlApprovalGate` / `ApprovalRequest` / `ApprovalDecision` with file-backed `request`/`resolve`/`poll` for sensitive tools (guide `HITL_APPROVAL_GATE_GUIDE.md`). Gap vs LangGraph interrupt and CrewAI/AutoGen human-input nodes: JSON files, no runner rewiring required for v1.
- Typed bot handoff: `BotSpec` registry, `HANDOFF:bot_id:summary` decision parsing, runner allowlist swap, unknown-bot rejection (guide `BOT_HANDOFF_GUIDE.md`). Gap vs CrewAI/AutoGen/LangGraph: thin directive handoff without a separate crew/graph runtime.
- `jaro_winkler`: Jaro-Winkler similarity 0..1 between `a`/`b` (max 2000 chars each); guide `JARO_WINKLER_TOOL_GUIDE.md`.
- `braille`: ASCII↔Unicode Braille encode/decode (`mode` encode|decode; U+2800 block; max 2000 chars); guide `BRAILLE_TOOL_GUIDE.md`.
- `geohash`: encode lat/lon to geohash or decode geohash to lat/lon (`mode` encode|decode; precision 1..12); guide `GEOHASH_TOOL_GUIDE.md`.
- `ulid`: ULID generate/validate (`mode` generate|validate; Crockford Base32 length 26; max 2000 chars); guide `ULID_TOOL_GUIDE.md`.
- `roman_numeral`: Roman encode/decode (`mode` encode|decode; `text`/`value`/`number`; 1..3999; max 2000 chars); guide `ROMAN_NUMERAL_TOOL_GUIDE.md`.
- `isbn13`: ISBN-13 validate/check-digit (`mode` validate|check_digit; `text` or `isbn`; max 2000 chars); guide `ISBN13_TOOL_GUIDE.md`.
- `iban_check`: IBAN mod-97 validation (`iban` or `text`; strips spaces/dashes; returns valid/invalid + country; max 2000 chars); guide `IBAN_CHECK_TOOL_GUIDE.md`.
- `caesar_cipher`: Caesar cipher shift (`shift` default 13; preserves case; non-alpha passthrough; max 20_000 chars); guide `CAESAR_CIPHER_TOOL_GUIDE.md`.
- `nato_phonetic`: NATO phonetic alphabet encode/decode (`mode` encode|decode; `text`; non-alpha passthrough; max 2000 chars); guide `NATO_PHONETIC_TOOL_GUIDE.md`.
- `luhn`: Luhn validate/check-digit (`mode` validate|check_digit; `text` or `number`; max 2000 chars); guide `LUHN_TOOL_GUIDE.md`.
- `morse`: International Morse encode/decode (`mode` encode|decode; `text` or `data`; max 20_000 chars); guide `MORSE_TOOL_GUIDE.md`.
- `rot13`: ROT13 self-inverse transform (`text` or `data`; max 20_000 chars); guide `ROT13_TOOL_GUIDE.md`.
- `base85`: Adobe ASCII85/Base85 encode/decode (`mode` encode|decode; `text` or `data`; max 20_000 chars); guide `BASE85_TOOL_GUIDE.md`.
- `punycode`: Punycode/IDNA encode/decode (`mode` encode|decode; `text` or `domain`; max 2000 chars); guide `PUNYCODE_TOOL_GUIDE.md`.
- `pluralize`: English pluralize/singularize (`mode` pluralize|singularize; `text` or `word`; common irregulars; max 2000 chars); guide `PLURALIZE_TOOL_GUIDE.md`.
- `csv_to_json`: header-required CSV → JSON array-of-objects (capped); no network. See `docs/guides/CSV_TO_JSON_TOOL_GUIDE.md`.
- `metaphone`: classic Metaphone phonetic code tool (max 2000 chars); no network. See `docs/guides/METAPHONE_TOOL_GUIDE.md`.
- `base58`: Bitcoin-alphabet Base58 encode/decode (`mode` encode|decode; `text` or `data`; max 20_000 chars); guide `BASE58_TOOL_GUIDE.md`.
- `JwtEncodeTool` (`jwt_encode`): HS256 JWT encode (stdlib hmac/hashlib/base64); companion to jwt_decode; no network. See `docs/guides/JWT_ENCODE_TOOL_GUIDE.md`.
- `crc32`: unsigned CRC32 hex digest of UTF-8 text (max 100_000 chars); guide `CRC32_TOOL_GUIDE.md`.
- `soundex`: American Soundex phonetic code for `text` (max 2000 chars); guide `SOUNDEX_TOOL_GUIDE.md`.
- `ini_parse`: parse INI/CFG into pretty JSON via stdlib configparser; guide `INI_PARSE_TOOL_GUIDE.md`.
- `url_normalize`: canonicalize URL scheme/host/ports/fragments; guide `URL_NORMALIZE_TOOL_GUIDE.md`.
- `levenshtein`: classic edit distance between `a`/`b` (max 2000 chars); guide `LEVENSHTEIN_TOOL_GUIDE.md`.
- `xml_escape`: escape/unescape XML special chars via `xml.sax.saxutils` (`mode` escape|unescape; max 20_000 chars); guide `XML_ESCAPE_TOOL_GUIDE.md`.
- `uuid_nil`: RFC 4122 nil UUID (or max when `mode=max`) for placeholder ids; guide `UUID_NIL_TOOL_GUIDE.md`.
- `base32_encode`: encode/decode via stdlib Base32 (`mode` encode|decode; max 20_000 chars); guide `BASE32_ENCODE_TOOL_GUIDE.md`.
- `jsonl_parse`: parse JSON Lines into a pretty JSON array (`mode` objects|any; max 500 lines / 20_000 chars); guide `JSONL_PARSE_TOOL_GUIDE.md`.
- `hmac_sign`: HMAC digest of text with a secret key (`sha256`/`sha1`/`sha512`; output hex|base64; never logs secret); guide `HMAC_SIGN_TOOL_GUIDE.md`.
- `cron_next`: next N UTC fire times for a 5-field cron expression (`count` default 5 max 20; optional `from_iso`; stdlib only); guide `CRON_NEXT_TOOL_GUIDE.md`.
- `semver_compare`: compare two SemVer versions (`-1`/`0`/`1` + human relation; sentinel `<<<SEMVER_COMPARE>>>`); guide `SEMVER_COMPARE_TOOL_GUIDE.md`.
- `csv_fillna`: fill empty CSV cells with a constant (`fill_value`, optional `columns`; sentinel `<<<CSV_FILLNA>>>`); guide `CSV_FILLNA_TOOL_GUIDE.md`.
- `ics_parse`: parse iCalendar VEVENT SUMMARY/DTSTART/DTEND/UID/LOCATION as JSON Lines (stdlib only; max 20_000 chars, 100 events); guide `ICS_PARSE_TOOL_GUIDE.md`.
- `html_links_extract`: extract HTML anchor href+text as JSON (`max_links` default 100); rejects script/style; guide `HTML_LINKS_EXTRACT_TOOL_GUIDE.md`.
- `markdown_toc`: nested Markdown TOC from ATX headings (`max_level` default 3); sentinel `<<<MARKDOWN_TOC>>>`; guide `MARKDOWN_TOC_TOOL_GUIDE.md`.
- `text_unique_lines`: order-preserving line dedupe (optional strip); sentinel `<<<TEXT_UNIQUE_LINES>>>`; guide `TEXT_UNIQUE_LINES_TOOL_GUIDE.md`.
- `mime_multipart_flatten`: recursively flatten nested multipart MIME to leaf metadata JSON without payloads; guide `MIME_MULTIPART_FLATTEN_TOOL_GUIDE.md`.
- `csv_transpose`: transpose CSV rows↔columns with padding; guide `CSV_TRANSPOSE_TOOL_GUIDE.md`.
- `text_collapse_blank`: collapse consecutive blank lines to a bounded `max_blank` (default 1); sentinel `<<<TEXT_COLLAPSE_BLANK>>>`; guide `TEXT_COLLAPSE_BLANK_TOOL_GUIDE.md`.
- Added the `mime_attachment_cid_map` safe tool for mapping MIME Content-ID tokens to attachment filename/content-type metadata without payloads (max 20_000 chars); guide + demo GIF.
- Added the `csv_window` safe tool for sliding CSV row windows with a preserved header (`window_size`/`step`/`start_row`/`index`; max 20_000 chars, 500 rows, 64 columns); guide + demo GIF.
- Added the `text_title_lines` safe tool for per-line title-casing with preserved line endings and optional lowercase-first handling (max 20_000 chars); guide + demo GIF.
- Added the `csv_stack` safe tool for vertically concatenating CSV documents with identical headers (`csvs` list or `<<<CSV_STACK>>>`; max 20_000 chars, 500 rows, 64 columns); guide + demo GIF.
- Added the `text_slug_lines` safe tool for per-line ASCII slugification with preserved line endings and configurable separator/casing/empty-line handling (max 20_000 chars); guide + demo GIF.
- Added the `text_justify_lines` safe tool for left/right/center/full line justification (default width 80, max 500, max 20_000 chars); guide + demo GIF.
- Added the `mime_attachment_encoding` safe tool for listing named MIME attachment Content-Transfer-Encoding values without decoding or returning payloads (max 20_000 chars); guide + demo GIF.
- Added the `json_patch_apply` safe tool for bounded RFC 6902 `add`/`remove`/`replace`/`move`/`copy`/`test` operations (max 20_000 chars, 200 operations); guide + demo GIF.
- Added the `text_margin_lines` safe tool for left/right ASCII margins on non-empty lines (max 20_000 chars); guide + demo GIF.
- Added the `json_diff_paths` safe tool for returning sorted dotted/bracket paths that differ between two JSON documents (max 20_000 chars per document, 2000 paths); guide + demo GIF.
- Added the `mime_attachment_disposition` safe tool for listing MIME Content-Disposition filenames and attachment/inline disposition types without returning payloads (max 20_000 chars); guide + demo GIF.
- Added the `text_pad_lines` safe tool for padding non-empty lines to a target width with ASCII spaces (default width 80, side right; max 20_000 chars); guide + demo GIF.
  equals/contains predicates; guide + demo GIF.
  (distinct from `json_path`); guide + demo GIF.
  identifier(s) (optional `count` 1..16) for GPT-5.5 / Claude Sonnet 4.6 /
  Gemini 3.x / Kimi K2 agent workflows. Opaque ids only — not cryptographic
  secrets.
  selected 1-based table index, into markdown or CSV with bounded chars, rows,
  columns, and structured metadata for GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x /
  Kimi K2 agent workflows.
  equals/contains predicates; guide + demo GIF.
  (distinct from `json_path`); guide + demo GIF.
  identifier(s) (optional `count` 1..16) for GPT-5.5 / Claude Sonnet 4.6 /
  Gemini 3.x / Kimi K2 agent workflows. Opaque ids only — not cryptographic
  secrets.
  selected 1-based table index, into markdown or CSV with bounded chars, rows,
  columns, and structured metadata for GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x /
  Kimi K2 agent workflows.
- Added the `json_flatten` safe tool for flattening nested JSON into dotted/bracket keys (max 20_000 chars input, 2000 keys); guide + demo GIF.
  equals/contains predicates; guide + demo GIF.
  (distinct from `json_path`); guide + demo GIF.
  identifier(s) (optional `count` 1..16) for GPT-5.5 / Claude Sonnet 4.6 /
  Gemini 3.x / Kimi K2 agent workflows. Opaque ids only — not cryptographic
  secrets.
  selected 1-based table index, into markdown or CSV with bounded chars, rows,
  columns, and structured metadata for GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x /
  Kimi K2 agent workflows.
- Added the `mime_attachment_sizes` safe tool for listing MIME attachment filenames with byte sizes without returning payloads (max 20_000 chars); guide + demo GIF.
- `text_outdent` safe tool: remove up to N leading spaces per non-empty line. See `docs/guides/TEXT_OUTDENT_TOOL_GUIDE.md`.
-  safe tool: unpivot wide CSV to long form (id_vars/value_vars). See .
- Added the `mime_attachment_names` safe tool for listing MIME attachment filenames without returning payloads (max 20_000 chars); guide + demo GIF.
- Added the `url_encode` safe tool for percent-encoding text via `urllib.parse.quote` (optional safe chars / plus-for-space; max 20_000 chars); guide + demo GIF.
- Added the `csv_unique` safe tool for deduplicating CSV rows by named column(s) (keep first; max 500 rows, 64 columns); guide + demo GIF.
- Added the `text_indent` safe tool for indenting non-empty lines by N spaces (default 2, max 32; optional skip_first; max 20_000 chars); guide + demo GIF.
- Added the `csv_sort` safe tool for sorting CSV rows by a named column (optional descending/numeric; max 500 rows, 64 columns); guide + demo GIF.
- Added the `text_squeeze_ws` safe tool for collapsing whitespace runs (optional preserve_newlines; max 20_000 chars); guide + demo GIF.
- Added the `hex_encode` safe tool for UTF-8 text → hex encoding (optional uppercase; max 20_000 chars); guide + demo GIF.
- Added the `csv_select_columns` safe tool for selecting/reordering CSV columns by name (max 500 rows, 64 columns); guide + demo GIF.
- Added the `text_case` safe tool for lower/upper/title/snake/kebab/camel conversion (max 20_000 chars); guide + demo GIF.
- Added the `jwt_decode` safe tool for base64url-decoding JWT header+payload claims without signature verification (never trust output); guide + demo GIF.
- Added the `csv_filter` safe tool for filtering CSV rows by named-column
  equals/contains predicates; guide + demo GIF.
- Added the `json_pointer` safe tool for RFC 6901 JSON Pointer extraction
  (distinct from `json_path`); guide + demo GIF.


## Unreleased

### Added
- `base58`: Bitcoin-alphabet Base58 encode/decode (`mode` encode|decode; `text` or `data`; max 20_000 chars); guide `BASE58_TOOL_GUIDE.md`.
- Added the `yaml_to_json` safe tool for converting a constrained YAML subset

- Added the `uuid4` safe tool for generating random version-4 UUID
  identifier(s) (optional `count` 1..16) for GPT-5.5 / Claude Sonnet 4.6 /
  Gemini 3.x / Kimi K2 agent workflows. Opaque ids only — not cryptographic
  secrets.
- Added the `html_table` safe tool for extracting the first HTML table, or a
  selected 1-based table index, into markdown or CSV with bounded chars, rows,
  columns, and structured metadata for GPT-5.5 / Claude Sonnet 4.6 / Gemini 3.x /
  Kimi K2 agent workflows.

## Checkpoint resume

Durable checkpoint resume for ODA runs is available via `resume`.
