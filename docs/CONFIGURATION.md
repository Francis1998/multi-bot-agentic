# Configuration

Where both exist, explicit CLI flags take precedence over exported environment variables. The CLI does
**not** load `.env` files. [`.env.example`](../.env.example) is a reference, not required setup. Use
your shell or secret manager to export live-provider credentials; keep them out of the checkout.
The [rollback rehearsal](use-cases/USE-CASE-gated-rollback.md) needs no environment file or credentials.

## Providers

- `fake`: deterministic provider used by tests and demos. `fake_backup` is a second one, for
  [rehearsing fallbacks](guides/FALLBACK_PROVIDERS_GUIDE.md#rehearse-a-failure-offline).
- `openai`: calls the OpenAI chat completions API using `OPENAI_API_KEY`. `OPENAI_BASE_URL` must be a Chat
  Completions endpoint (default `https://api.openai.com/v1/chat/completions`); the adapter doesn't call the
  Responses API. Give the final `http://` or `https://` URL: redirects are refused so that the API key stays with that
  host. The same holds for `KIMI_BASE_URL`.
- `claude_code`: invokes the local Claude Code CLI configured by `CLAUDE_CODE_COMMAND` (default `claude -p`). The
  prompt is written to the command's stdin, so the command must run Claude Code in print mode (`-p`/`--print`, its
  non-interactive mode); plain `claude` starts an interactive session.
- `gemini`: calls the Gemini `generateContent` API using `GEMINI_API_KEY`.
- `kimi`: calls the Moonshot/Kimi chat completions API using `KIMI_API_KEY`.

## Fallback Providers

`--fallback-provider NAME` on `run`, `resume`, and `fork` names a provider that answers a model call when the ones
before it fail with a connection error, a timeout, or HTTP 408, 429, or 5xx. Repeat the flag to add more; they are
tried in order, and every model call starts at `--provider` again. Other failures (HTTP 400, 401, 403, ...) stop the
run. An unknown, repeated, or unconfigured provider is refused before the run starts. Each attempt gets the full
`MULTIBOT_TIMEOUT_SECONDS`, so a step can wait up to `(1 + number of fallback providers) x timeout`. There is no
environment variable for the chain, and `resume` and `fork` do not inherit it, just as they do not inherit
`--provider`. See the [Fallback Providers Guide](guides/FALLBACK_PROVIDERS_GUIDE.md).

## Current Model Stack

Without `--provider` or `MULTIBOT_PROVIDER`, the CLI uses `fake`. The **Default here** column comes
from the [adapter configuration](../src/multi_bot_agentic/config.py), not the vendors' recommendations.
The linked catalogs were checked on 2026-12-22 (Pacific) for GPT-6.3 Astra, Claude Opus 5.6 and
Sonnet 5.6, Gemini 4 Carbon, and Kimi K3.1 Pro, on 2026-12-24 for Gemini Helium, and on 2026-12-29 for Kimi K3.2 Flash. Selecting `claude_code`
leaves model selection to Claude Code unless you specify a model in its command.

Override defaults with the environment variables below. For prices, see each provider's pricing page; the models added on
2026-11-19 are summarized in [GPT-6.2 and Gemini 4 Neon](#gpt-62-and-gemini-4-neon), and deprecated or retired models
in [Model lifecycle](#model-lifecycle).

| Provider | Default here | Other current models | Notes |
| --- | --- | --- | --- |
| OpenAI ([models](https://developers.openai.com/api/docs/models)) | `gpt-6.2-sol` | `gpt-6.3-astra` (current flagship for the hardest work, verified 2026-12-13; supersedes `gpt-6.2-astra` and `gpt-6-astra`), `gpt-6.1-terra` (fast), `gpt-6-luna` (fastest, lowest cost). `gpt-6.2-astra`, `gpt-6.1-sol`, and `gpt-6-astra` stay available | Reasoning models: the adapter calls Chat Completions with `max_completion_tokens` (default 32768, which covers reasoning and visible output; set it with `OPENAI_MAX_COMPLETION_TOKENS`) and no `temperature`/`top_p`, reasoning effort, or native tools |
| Anthropic via Claude Code CLI ([models](https://platform.claude.com/docs/en/models/overview)) | the CLI's own setting | `claude-opus-5-6` (recommended starting point), `claude-sonnet-5-6`, `claude-fable-5-2` (demanding reasoning and long-horizon agentic work), `claude-haiku-5-5` | See [Provider Commands](#provider-commands) for explicit selection and Opus 5.6 retention. [Fable 5.2](https://platform.claude.com/docs/en/models/fable-5-2/overview) supersedes Fable 5.1 and requires 30-day data retention |
| Google Gemini ([models](https://ai.google.dev/gemini-api/docs/models)) | `gemini-3.8-flash` | `gemini-helium` (everyday and sub-agent work, Google's recommended upgrade from 3.8 Flash), `gemini-4-neon` (frontier-level quality with fast task completion, between Helium and Carbon, paid tier only), `gemini-4-carbon` (strongest reasoning, paid tier only), `gemini-3.5-flash-lite` (fastest, lowest cost). `gemini-4-hydrogen`, which Helium succeeds, still works at the same price | `generateContent` API. Helium and the other Gemini 4 models share one 1,048,576-token window for input, thinking, and output. See [Gemini default](#gemini-default). Gemini 4 Argon is deprecated: see [Model lifecycle](#model-lifecycle) |
| Kimi / Moonshot ([K3.1 Pro quickstart](https://platform.kimi.ai/docs/guide/kimi-k3-1-pro-quickstart.md), [models](https://platform.kimi.ai/docs/models.md), [parameters](https://platform.kimi.ai/docs/api/models-overview.md)) | `kimi-k3.1-pro` | [`kimi-k3.2-flash`](https://platform.kimi.ai/docs/guide/kimi-k3-2-flash-quickstart) (low-cost model for high-volume and sub-agent work), `kimi-k3.1-pro-highspeed` (same model, about 2-3× faster), `kimi-k3` (previous-generation flagship) | The K3 series fixes `temperature`/`top_p`/`n`/penalties and always reasons, so none of those are sent. `KIMI_MAX_COMPLETION_TOKENS` sets the budget (default 32768). The K2 series closed to new users on 2026-10-31 and retires by the end of December 2026 |

If you override `OPENAI_MODEL` with an older model whose output limit is below 32768 tokens, lower
`OPENAI_MAX_COMPLETION_TOKENS` to match. For example, `gpt-4o` documents a 16384-token output limit.

### Model lifecycle

Deprecations and retirements that affect model names you may still have configured, verified on 2026-12-06 against
the [Gemini API changelog](https://aistudio.google.com/docs/changelog),
[Gemini deprecations](https://aistudio.google.com/docs/deprecations),
[Claude model deprecations](https://platform.claude.com/docs/en/about-claude/model-deprecations), and
[Kimi K3.1 Pro pricing](https://www.kimi.ai/resources/kimi-k3-1-pro-pricing):

| Model | Status | Use instead | In this project |
| --- | --- | --- | --- |
| `gemini-4-argon` | Deprecated 2026-12-01. From 2026-12-15 it can no longer be selected in Google AI Studio, and every API request to it is served by `gemini-4-carbon` at Carbon rates, with the same API schema and rate limits | `gemini-4-carbon` (Google's direct replacement) or `gemini-4-neon` (faster responses and lower per-turn token spend) | `GEMINI_MODEL=gemini-4-argon` keeps working. It is priced at the $4 / $20 / $0.20-cached Standard rates that Argon and Carbon have shared since 2026-12-01, so `--max-cost-usd` stays enforceable, and each call's cost records the deprecation as a note |
| `gemini-2.5-pro` | Deprecated. Since 2026-12-01 requests are routed to `gemini-3.8-flash` at 3.8 Flash rates | `gemini-3.8-flash`, the default here | Unpriced, like 3.8 Flash ([Usage Limits](#usage-limits)) |
| `gemini-2.5-flash` | Deprecated. Since 2026-12-01 requests are routed to `gemini-3.5-flash-lite` at Flash-Lite rates; `gemini-2.5-flash-lite` is not deprecated | `gemini-3.5-flash-lite` | Unpriced |
| `claude-sonnet-4-5` (`claude-sonnet-4-5-20250929`) | Retired 2026-11-30: requests fail | `claude-sonnet-5-5` | Update a `CLAUDE_CODE_COMMAND` that passes `--model claude-sonnet-4-5` |
| `claude-opus-4-5` (`claude-opus-4-5-20251101`) | Deprecated; retires from the Claude API on 2027-01-22 | `claude-opus-5-5` | Same |
| Kimi K2.6 and Kimi K2.7 Code | Retire at the end of December 2026; Moonshot no longer lists K2.5 or the legacy K2 | `kimi-k3.1-pro`, the default here | Only the K3 series is documented here |

Google asks Argon users to review `thinking_level`, `max_output_tokens`, and client timeouts before 2026-12-15:
Gemini 4 Carbon can spend more thinking tokens per request, which raises output-token spend and latency. The Gemini
adapter sends neither `thinkingConfig` nor `maxOutputTokens`, so Carbon thinks at its default level (`medium`). The
levers here are a run's usage limits (`--max-output-tokens`, `--max-cost-usd`; see [Usage Limits](#usage-limits)) and
`MULTIBOT_TIMEOUT_SECONDS`, whose default of 30 seconds is far below the 20-minute client timeout Google recommends for
Gemini 4 `generateContent` calls.

### GPT-6.2 and Gemini 4 Neon

OpenAI released GPT-6.2 Astra and GPT-6.2 Sol on 2026-11-17, and Google released Gemini 4 Neon on 2026-11-18.
Limits and Standard prices per 1M tokens come from the
[GPT-6.2 Astra](https://developers.openai.com/api/docs/models/gpt-6.2-astra),
[GPT-6.2 Sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol), and
[Gemini 4 Neon](https://aistudio.google.com/docs/models/gemini-4-neon) model pages:

| Model | Context window | Max output | Input | Cached input | Output | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| `gpt-6.2-sol` (default here) | 1,050,000 (up to 922,000 input) | 128,000 | $2 | $0.10 | $10 | OpenAI's everyday model for coding and agents, at GPT-6.1 Sol's price. Cache writes $2.50. Knowledge cutoff 2026-06-01 |
| `gpt-6.3-astra` | 1,050,000 (up to 922,000 input) | 128,000 | $8 | $0.40 | $40 | Current flagship for the hardest work (verified 2026-12-13; supersedes `gpt-6.2-astra`, supports persistent reasoning on Responses API). Cache writes $10. Knowledge cutoff 2026-05-18 |
| `gpt-6.2-astra` | 1,050,000 (up to 922,000 input) | 128,000 | $8 | $0.40 | $40 | Superseded by `gpt-6.3-astra`; still served and priced. Cache writes $10. Knowledge cutoff 2026-05-18 |
| `gemini-4-neon` | 1,048,576, shared by input, thinking, and output | 65,536 per request; long decode can use the rest of the window | $3 | $0.15 (implicit caching only) | $15 | Paid tier only. The output price covers thinking tokens. Batch and Flex $1.50 / $7.50, Priority $5.40 / $27 |

GPT-6.2 cache writes keep the prefix for 30 minutes. A request with more than 272K input tokens pays twice the
input and cache rates and 1.5× the output rate for the whole request, and Batch costs half of Standard. GPT-6.2
doesn't support Flex processing (`service_tier: "flex"`), which the adapter never sets. Both GPT-6.2 models
reject reasoning effort `none` and require the Responses API for tool calling. This adapter needs neither: it
sends no reasoning effort, and its tools travel as prompt text (see
[Provider Parameter Rules](#provider-parameter-rules)). Gemini 4 Neon thinks at `high` by default; see
[Gemini default](#gemini-default) before choosing it.

### Gemini default

`gemini-3.8-flash` stays the default even though Google recommends `gemini-helium` as the upgrade from 3.8 Flash
([What's new in Gemini Helium](https://aistudio.google.com/docs/whats-new-gemini-helium)). This was decided on
2026-11-12 for Gemini 4 Hydrogen (`gemini-4-hydrogen`), and checked again on 2026-12-24 for Helium, which succeeded
it on 2026-12-18. The three reasons are the same:

- **Tool protocol.** Helium's migration checklist says not to prompt for custom raw-text tool calls with zero
  declared tools, because the response can end with `MALFORMED_FUNCTION_CALL`. That is how this adapter works: the
  model answers with `TOOL:<name>:<payload>`, `HANDOFF:`, or `DONE:` text, and no native function declarations
  are sent. The 3.8 Flash migration guide does not warn against this pattern.
- **Latency.** Helium thinks at `high` by default (3.8 Flash at `medium`), and Google recommends client timeouts
  of at least 20 minutes for Gemini 4 `generateContent` calls. `MULTIBOT_TIMEOUT_SECONDS` defaults to 30.
- **Cost.** Helium costs $1.50/$7.50 per 1M input/output tokens, twice 3.8 Flash's introductory $0.75/$3.75,
  which runs through 2026-12-31. From 2027-01-01, 3.8 Flash also costs $1.50/$7.50
  ([pricing](https://aistudio.google.com/docs/pricing)).

Gemini 4 Neon (`gemini-4-neon`, released 2026-11-18) doesn't change this. Its migration checklist repeats the
warning against raw-text tool calls with zero declared tools, it thinks at `high` by default, Google recommends
client timeouts of at least 15 minutes for hard prompts, and it is paid tier only at $3/$15 per 1M input/output
tokens ([What's new in Gemini 4 Neon](https://aistudio.google.com/docs/whats-new-gemini-4-neon#migration-checklist)).

To use Helium or Neon now, set `GEMINI_MODEL=gemini-helium` (or `gemini-4-neon` with a paid-tier key) and raise
`MULTIBOT_TIMEOUT_SECONDS`. `GEMINI_MODEL=gemini-4-hydrogen` still works at Helium's price, and Google has announced
no shutdown date for it ([deprecations](https://aistudio.google.com/docs/deprecations), read on 2026-12-24).
If a run fails and the `note: message from gemini` line on stderr names `finishReason=MALFORMED_FUNCTION_CALL`, the
model tried to emit a native function call instead of a text directive. (The event log does not record that line.) Switch back to `gemini-3.8-flash`. Revisit this default when the Gemini adapter declares its tools natively.

## Provider Parameter Rules

Current models reject or ignore sampling parameters, so no adapter sends `temperature`, `top_p`, `top_k`, `n`,
penalties, or logprobs. `tests/test_adapters.py` guards this for every provider. The rules were checked against
the official docs on 2026-11-12, the GPT-6.2 and Gemini 4 Neon rules on 2026-11-19, and the Gemini Helium rules on
2026-12-24.

| Provider | Rule (official docs) | What the adapter does |
| --- | --- | --- |
| OpenAI GPT-6.2 and GPT-6 | GPT-6.2 Astra and Sol reject reasoning effort `none` (OpenAI's migration advice: use `low` instead of `none` or `minimal`), never take `temperature`, `top_p`, `logprobs`, or `top_logprobs` on Chat Completions, and require the Responses API for tool calling, although they support Chat Completions ([GPT-6.2 guide](https://developers.openai.com/api/docs/guides/latest-model?model=gpt-6.2-astra)). On GPT-6, when reasoning effort is not `none`, remove `temperature`, `top_p`, and `top_logprobs` (and `logprobs` on Chat Completions). `gpt-6.1-sol` and `gpt-6-astra` support only `low`..`max`. `gpt-6.1-terra` and `gpt-6-luna` accept `temperature` only with `reasoning_effort: none` ([GPT-6 guide](https://developers.openai.com/api/docs/guides/latest-model/gpt-6-astra.md)) | Sends only `model`, `messages`, and `max_completion_tokens` to Chat Completions: no reasoning effort (each model keeps its default), no sampling parameters, and no native `tools`. The tool catalog is part of the prompt, and the model answers with `TOOL:` text |
| Anthropic Claude 5.6 and Fable 5.2 | Since API version 2026-10-21, `temperature`, `top_p`, or `top_k` returns 400 on every model. Opus 5.6 and Sonnet 5.6 always use adaptive [thinking](https://platform.claude.com/docs/en/build-with-claude/thinking.md); use [effort](https://platform.claude.com/docs/en/build-with-claude/effort.md) instead of sampling parameters | The Claude Code CLI adapter runs only the configured command (for example `claude -p --model claude-sonnet-5-6`) and adds no flags of its own |
| Google Gemini 4 and 3.x | Remove `temperature`, `top_p`, and `top_k`. Helium ignores `temperature` and `top_p` within their valid ranges and answers 400 outside them. Thinking is on by default and set with `thinkingConfig.thinkingLevel`: Helium, Hydrogen, and Neon default to `high` and add `xhigh`, while Carbon and 3.8 Flash default to `medium`. Helium also accepts `minimal`; the other Gemini 4 models and 3.8 Flash reject it ([Helium migration](https://aistudio.google.com/docs/whats-new-gemini-helium#migrate-from-gemini-3-8-flash), [Neon migration](https://aistudio.google.com/docs/whats-new-gemini-4-neon#migration-checklist), [thinking levels](https://aistudio.google.com/docs/thinking#thinking-levels), [Gemini 3 guide](https://aistudio.google.com/docs/gemini-3.md)) | Sends only `contents`, with no `generationConfig`, so each model keeps its default thinking level |
| Kimi K3 series (`kimi-k3.1-pro`, `kimi-k3.1-pro-highspeed`, `kimi-k3.2-flash`, `kimi-k3`) | `temperature` is fixed at 1.0 (any other value errors), as are `top_p`, `n`, and penalties. Use top-level `reasoning_effort` (`low`/`high`/`max`; K3.2 Flash also takes `medium` and `xhigh`; default `max`) ([parameters](https://platform.kimi.ai/docs/api/models-overview.md)) | Sends only `model`, `messages`, and `max_completion_tokens` |

## Provider Commands

Fake:

```bash
multi-bot-agentic run --goal "Draft a launch checklist" --provider fake
```

OpenAI GPT:

```bash
export OPENAI_API_KEY=...
export OPENAI_MODEL=gpt-6.2-sol  # or gpt-6.3-astra for the hardest work
multi-bot-agentic run --goal "Draft a launch checklist" --provider openai
```

Claude Code CLI (optional explicit version and JSON accounting):

```bash
export CLAUDE_CODE_COMMAND="claude -p --model claude-sonnet-5-6 --output-format json"
multi-bot-agentic run --goal "Draft a launch checklist" --provider claude_code
```

Keep `-p` to read the prompt on stdin. `--model` selects the main model for this invocation, not a new
provider or a second call. Leave `CLAUDE_CODE_COMMAND` blank for `claude -p` and the local CLI's model.
Plain text carries no [usage or cost](guides/USAGE_LIMITS_GUIDE.md#provider-usage-mapping).

To use `claude-opus-5-6`, first check [Anthropic's retention requirements](https://platform.claude.com/docs/en/models/opus-5-6/overview).
Opus 5.6 requires 30-day data retention unless your organization is eligible for zero data retention
with this model. The Claude API rejects ineligible requests with HTTP 400.

Gemini:

```bash
export GEMINI_API_KEY=...
export GEMINI_MODEL=gemini-3.8-flash  # or gemini-helium / gemini-4-neon, see "Gemini default" above
multi-bot-agentic run --goal "Draft a launch checklist" --provider gemini
```

Kimi / Moonshot:

```bash
export KIMI_API_KEY=...
export KIMI_MODEL=kimi-k3.1-pro  # or kimi-k3.2-flash
multi-bot-agentic run --goal "Draft a launch checklist" --provider kimi
```

Kimi K3.2 Flash (`kimi-k3.2-flash`, on Moonshot's API since December 2026) costs $0.30 / $1.20 per 1M input / output
tokens, against $2 / $10 for K3.1 Pro. Moonshot recommends it for high-volume work and for sub-agents that K3.1 Pro
coordinates, and K3.1 Pro for complex planning. The adapter sends no `reasoning_effort`, so Flash reasons at its `max`
default, where Moonshot says it tends to overthink. Those tokens are billed as output and count toward
`KIMI_MAX_COMPLETION_TOKENS`, so compare recorded cost per run, not price per token, before you switch. Checked on
2026-12-29 against the [quickstart](https://platform.kimi.ai/docs/guide/kimi-k3-2-flash-quickstart) and
[pricing](https://platform.kimi.ai/docs/pricing/chat).

## MCP Servers

Pass a Claude-Desktop-style `mcpServers` JSON file to expose MCP tools to a run:

```bash
multi-bot-agentic mcp-tools --mcp-config examples/mcp/mcp.json
multi-bot-agentic run --goal "Find the release checklist" --provider openai --mcp-config examples/mcp/mcp.json
```

Per-server keys: `command`, `args`, `env`, `cwd`, `allowedTools`, `deniedTools`, `callTimeoutSeconds`
(default 30), `startupTimeoutSeconds` (default 30), `maxResultBytes` (default 16384), `redactResults`
(default false), and `disabled`. `${VAR}` and `${VAR:-default}` placeholders are expanded from the
environment. Servers inherit only `HOME`, `LOGNAME`, `PATH`, `SHELL`, `TERM`, and `USER`. Pass anything else
through `env`. Full reference: [MCP Tool Bridge Guide](guides/MCP_TOOLS_GUIDE.md#configuration).

- `MULTIBOT_FAKE_TOOL`: tool the fake provider requests on its first turn (default `checklist`). Set it to an
  MCP tool such as `mcp__notes__search_notes` for offline MCP demos.
- `MULTIBOT_FAKE_MODEL`: model id the fake provider's deterministic usage is priced as (default `fake`, $0). Set it
  to a priced id such as `gpt-6.2-sol` to rehearse cost limits offline (see [Usage Limits](#usage-limits)).
  `MULTIBOT_FAKE_BACKUP_MODEL` does the same for `fake_backup`.
- `MULTIBOT_FAKE_FAILURES`, `MULTIBOT_FAKE_BACKUP_FAILURES`: scripted outcome of each call to `fake` or `fake_backup`,
  such as `503,ok,timeout` (default: every call succeeds). See
  [Rehearse a failure offline](guides/FALLBACK_PROVIDERS_GUIDE.md#rehearse-a-failure-offline).

## HTML Run Viewer

`multi-bot-agentic view` writes one run of `--event-log` as an HTML page. It has no environment variables:

| Flag | Default | Meaning |
| --- | --- | --- |
| `--run-id` | most recently active run | Run to show |
| `--output` | required | HTML file to write. An existing file is replaced, but never a folder or a SQLite database |
| `--include-content` | off | Add the goal, answers, model outputs, tool arguments and results, handoff summaries, approval reasons, and the messages of failed calls, all redacted |

See the [HTML Run Viewer Guide](guides/HTML_RUN_VIEWER_GUIDE.md).

## Trace Export

`multi-bot-agentic trace` reads one run from `--event-log` and exports it. It has no environment variables of
its own. Every setting is a flag:

| Flag | Default | Meaning |
| --- | --- | --- |
| `--run-id` | most recently active run | Run to export |
| `--format` | `otlp-json` | `otlp-json` (OpenTelemetry `ExportTraceServiceRequest`) or `mermaid` (`sequenceDiagram`) |
| `--output` | stdout | Write the output to a file |
| `--include-content` | off | Add the goal, model inputs and outputs, tool arguments and results, and handoff summaries, all redacted |
| `--agent-name` | none | `gen_ai.agent.name` of the root `invoke_agent` span |
| `--otlp-endpoint` | none | Also POST the OTLP/JSON to this `http(s)` URL, for example `http://localhost:4318/v1/traces` (Jaeger, Tempo) or `https://cloud.langfuse.com/api/public/otel/v1/traces` |
| `--otlp-header` | none | Repeatable `KEY=VALUE` request header. `${VAR}` and `${VAR:-default}` are expanded from the environment, so `--otlp-header 'Authorization=Bearer ${OTLP_TOKEN}'` keeps the token out of shell history. Values are never printed |
| `--otlp-timeout` | `10` | OTLP request timeout in seconds |

The standard `OTEL_EXPORTER_OTLP_*` variables are not read: `trace` only pushes when `--otlp-endpoint` is given,
so credentials meant for another collector are never sent by accident. See the
[OpenTelemetry Trace Export Guide](guides/OTEL_TRACE_EXPORT_GUIDE.md) for backends, the span model, and privacy.

## Forks And Bot Registries

`multi-bot-agentic fork` reads the same settings as `run`. `--provider` defaults to `MULTIBOT_PROVIDER`, else
`fake` (never to the source run's provider), and `--max-steps` defaults to `MULTIBOT_MAX_STEPS`. The budget counts
the inherited steps. Bots and their tool scopes come from a `--bots` registry file:

```json
{"bots": {"writer": {"name": "Writer", "description": "Writes release notes", "allowed_tools": ["echo"]}}}
```

`allowed_tools` is required and non-empty, `name` defaults to the bot id, and unknown keys are rejected. Each
bot's tools must be in the safety policy allowlist (the built-in tools, plus the MCP tools of `--mcp-config`).
[`examples/bots/release-crew.json`](../examples/bots/release-crew.json) defines a `planner` and a `writer`.
To continue a bot-scoped checkpoint, use `resume --bots PATH` with a trusted registry defining that bot;
the file path is not saved or loaded from the event log. A finished run's recorded outcome needs no registry.
See the [Run Fork Guide](guides/RUN_FORK_GUIDE.md#cli-reference) for the fork flags.

## Safety Settings

- `MULTIBOT_MAX_STEPS`: maximum Observe -> Decide -> Act iterations.
- `MULTIBOT_TIMEOUT_SECONDS`: timeout of each provider request; every [fallback](#fallback-providers) attempt gets it
  in full.
- `MULTIBOT_MAX_PROMPT_CHARS`: maximum accepted goal size.
- `MULTIBOT_EVENT_LOG`: sqlite file used for durable events.
- `MULTIBOT_CANCEL_FILE`: optional file path; if the file exists, the next decision cancels the run. A run
  paused awaiting approval is cancelled when it is resumed while the file exists.
- `MULTIBOT_REQUIRE_APPROVAL`: tools whose calls pause the run until a human decides (see below).
- `MULTIBOT_PRICES_FILE`: optional JSON price file that adds models to the built-in price table or replaces their
  prices (see [Usage Limits](#usage-limits)).

## Human-In-The-Loop Approvals

`MULTIBOT_REQUIRE_APPROVAL` (or `--require-approval TOOL[,TOOL]` on `run`, `fork`, and `resume`, which replaces it)
lists tool names or `fnmatch` patterns such as `checklist` or `mcp__*`. When the decision engine selects a matching
tool, the run pauses before the call: state `awaiting_approval`, an `interrupt` event and checkpoint, exit code 3.
Every entry must match a registered tool (MCP tools need `--mcp-config`), so a typo is refused instead of silently
disabling the gate. The policy is recorded in the run: `resume` keeps it (the flag can only add tools), and `fork`
inherits it. Decide with `approve [ID] [--args JSON] [--by NAME] [--reason TEXT]` or `reject [ID] --reason TEXT`
(`--run-id RUN` instead of an id decides the interrupt that run is paused at), inspect with `approvals list` /
`approvals show`, and continue with `resume`. Exit codes of `run`, `fork`, and `resume`: 0 succeeded, 2 failed,
cancelled, or refused, 3 paused awaiting approval, 4 final answer invalid (see below), 5 stopped at a usage limit
(see below), 6 stopped by a guardrail tripwire (see below), 75 another process is continuing the run (nothing was
written; retry once it has finished). See the
[Human-in-the-Loop Interrupts Guide](guides/HITL_INTERRUPTS_GUIDE.md).

## Structured Output

Structured output is configured per run with flags (no environment variables):

| Flag | Commands | Default | Meaning |
| --- | --- | --- | --- |
| `--output-schema PATH` | `run`, `fork` | none | JSON Schema the final answer must validate against. `fork` keeps the source run's schema unless given |
| `--output-retries N` | `run`, `fork` | `2` (`fork`: the source's) | Correction rounds after an invalid answer, `0`-`10` |
| `--output-file PATH` | `run`, `resume`, `fork` | none | Write the validated output there (indented JSON, sorted keys, atomic) |

The schema and its SHA-256 are recorded in the run, so `resume` always enforces the same contract. A correction
round uses two steps of `--max-steps` (the model's corrected answer and the check), and runs with a schema let the
provider answer with up to 16,000 characters (2,000 otherwise). Exit codes of `run`, `fork`, and `resume`: 0
succeeded, 2 failed, cancelled, or refused, 3 awaiting approval, 4 `output_invalid`, 5 `usage_limit_exceeded`, 6
`guardrail_tripped`, 75 another process is continuing the run. Supported keywords and limits: [Structured Output Guide](guides/STRUCTURED_OUTPUT_GUIDE.md).

## Usage Limits

Every model call records its provider-reported token usage and its cost as an `llm_usage` event. These flags of
`run`, `resume`, and `fork` bound a run's model usage; each is unlimited by default:

| Flag | Caps |
| --- | --- |
| `--max-requests N` | Model calls; each [fallback](#fallback-providers) attempt counts |
| `--max-input-tokens N` | Input tokens, cached tokens included |
| `--max-output-tokens N` | Output tokens, reasoning tokens included |
| `--max-total-tokens N` | Total tokens |
| `--max-cost-usd USD` | Cost in USD (every call must be priced) |

A limit is checked before each model call and after it; a breach stops the run in `usage_limit_exceeded` with a
checkpoint (exit code 5). The limits are recorded in the run: `resume` and `fork` keep them, a `--max-*` flag replaces
one, and `--reset-usage-limits` drops them. `resume` with a higher limit continues where the run stopped.

Costs come from a built-in price table (USD per 1M tokens, Standard tier, verified 2026-12-24): `gpt-6.2-sol` $2 /
$0.10 cached / $10, `gpt-6.2-astra` $8 / $0.40 / $40 (both 2x input and 1.5x output above 272K input tokens),
`gemini-4-neon` $3 / $0.15 / $15, `gemini-helium` and `gemini-4-hydrogen` $1.50 / $0.075 / $7.50, `gemini-4-carbon` $2 / $10 through
2026-11-30 and $4 / $0.20 / $20 from 2026-12-01 (the deprecated `gemini-4-argon` costs the same from that day, and its
calls record a deprecation note), `kimi-k3.1-pro` $2 / $0.20 / $10, and `kimi-k3.2-flash` $0.30 / $0.006 / $1.20 (verified 2026-12-29). Claude Code reports its own cost with
`--output-format json` (add it to `CLAUDE_CODE_COMMAND`; plain-text output reports no usage). Other models, including
the Gemini default `gemini-3.8-flash`, are unpriced until `MULTIBOT_PRICES_FILE` adds them:

```json
{"models": {"gemini-3.8-flash": {"input": 0.5, "output": 3.0, "cached_input": 0.05, "source": "example: negotiated rate"}}}
```

From 2027-01-12 Google also charges for Gemini 4 cache writes, which the table cannot price: see
[Gemini 4 cache writes](guides/USAGE_LIMITS_GUIDE.md#gemini-4-cache-writes-from-2027-01-12) before relying on
`--max-cost-usd` after that day.

See the [Usage Limits Guide](guides/USAGE_LIMITS_GUIDE.md).

## Long-Term Memory

Memory across runs is off by default. `--memory-db PATH` (or `MULTIBOT_MEMORY_DB`) on `run`, `resume`, and `fork`
opens a SQLite memory store and registers, allowlists, and advertises the `memory_search`, `memory_get`,
`memory_put`, and `memory_delete` tools. The store must be a different file from the event log.

| Flag | Environment variable | Default | Meaning |
| --- | --- | --- | --- |
| `--memory-db PATH` | `MULTIBOT_MEMORY_DB` | off | Memory store file (also the default of the `memory` commands) |
| `--memory-namespace NS` | `MULTIBOT_MEMORY_NAMESPACE` | `default` | Namespace of tool calls that name none; `{bot}` and `{run}` expand to the active bot and the run id |
| `--memory-read NS[,NS]` | `MULTIBOT_MEMORY_READ` | `*` | Namespaces or `fnmatch` patterns bots may read (a pattern covers the namespaces below it) |
| `--memory-write NS[,NS]` | `MULTIBOT_MEMORY_WRITE` | `*` | Namespaces or patterns bots may write and delete |
| `--memory-ttl-seconds N` | `MULTIBOT_MEMORY_TTL_SECONDS` | never | Expiry of bot writes that set no `ttl_seconds` |

Flags replace their variables (a non-blank variable that names no pattern, such as `,`, is an error), and `resume`
and `fork` use the settings they are given (like `--mcp-config`; each memory event records the settings it used).
`{bot}`/`{run}` expand to the id verbatim when it is 1-64 letters, digits, `_`, `.`, `-` that do not look like personal
data, and otherwise to `x--` and 24 letters derived from it (so `--run-id 1733500000` still gets its own namespace). The run
records the store and effective scope in `run_created` (a fork in `run_forked`). Limits: 2,000 characters of text,
2,048 bytes of metadata, 1,000 live items per namespace, 20 search results. Without FTS5 in the Python's SQLite build,
search falls back to `LIKE` matching. See the [Long-Term Memory Guide](guides/LONG_TERM_MEMORY_GUIDE.md).

## Agent Skills

`run --skills DIR` (repeatable) offers the skills in `DIR` to the model and allows the `load_skill` and
`read_skill_file` tools. There is no environment variable and no default directory. `resume` and `fork` keep the skills a
run recorded and need `--skills DIR` only for text it has not loaded yet. See the
[Agent Skills Guide](guides/AGENT_SKILLS_GUIDE.md).

## A2A Server

`a2a serve` answers other agents over the Agent2Agent protocol. `--provider`, `--fallback-provider`, `--event-log`,
`--max-steps`, `--require-approval`, `--guardrails`, and the `--max-*` limits mean the same as for `run` and apply to
every served run. One server can use an event log at a time. `claude_code` is
not accepted as a provider. The other settings:

| Setting | Default | Meaning |
| --- | --- | --- |
| `--host`, `--port` | `127.0.0.1`, `8765` | Address to bind. Port `0` picks a free one |
| `MULTIBOT_A2A_TOKEN` | not set | Bearer token every request must carry; required for a non-loopback `--host` or `--public-url` |
| `--allow-tool TOOL[,TOOL]` | built-in tools except `readonly_file`, `regex`, `regex_replace` | Tools a run may call; `none` allows none |
| `--name`, `--description` | `multi-bot-agentic`, a generic text | What the agent card says |
| `--public-url URL` | the bound address | URL in the card when the server is behind a proxy |
| `--max-concurrent-runs`, `--max-queued-runs` | `2`, `8` | Runs at the same time, and messages that may wait |
| `--max-request-bytes` | `262144` | Largest request body |

See the [A2A Server Guide](guides/A2A_SERVER_GUIDE.md).

## Guardrails

Did a tool disappear after a bot switch? [Run the offline handoff drill](guides/BOT_HANDOFF_GUIDE.md#diagnose-a-skipped-tool-after-handoff)
to distinguish a destination bot's allowlist refusal from a tool-call guardrail block.

Guardrails are configured per run with a JSON file (no environment variable):

| Flag | Commands | Default | Meaning |
| --- | --- | --- | --- |
| `--guardrails FILE` | `run` | none | Check the goal, tool calls, tool results, and the final answer; recorded in the run |
| `--guardrails FILE` | `resume` | the run's recorded guardrails | Must match the recorded guardrails (needed when they include a `custom` check) |
| `--guardrails FILE` | `fork` | the source run's recorded guardrails | Replaces them for the fork (recorded as an override) |

```json
{"guardrails": [
  {"name": "no-secrets", "type": "secrets", "stages": ["input", "tool_call", "tool_result", "output"], "action": "block"},
  {"name": "docs-only", "type": "tool_args", "tools": ["readonly_file"], "path_prefixes": ["docs/"], "action": "reject_call"}
]}
```

Each guardrail has a unique `name`, a `type` (`deny_patterns`, `max_chars`, `pii`, `secrets`, `tool_args`,
`json_schema`, `custom`), its `stages` (`input`, `tool_call`, `tool_result`, `output`), an `action` (`block`, the
default; `reject_call` for `tool_call` only; `warn`), optional `tools` patterns for the tool stages, and its type's
fields; unknown fields are errors, and a `tools` pattern must match a registered tool. A `block` failure stops the run
in `guardrail_tripped` (exit code 6). Relative `schema_file` and `file.py:function` paths resolve against the
guardrails file's directory. Field reference, limits, and examples: [Guardrails Guide](guides/GUARDRAILS_GUIDE.md#configuration-reference)
and [`examples/guardrails/`](../examples/guardrails/).

## Notes

CI uses the fake provider for run-throughs and tests the live adapters with stubs, not vendor accounts.
Live calls require separately configured credentials or CLI authorization and are intentionally operator-triggered.
