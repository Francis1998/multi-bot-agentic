# Fallback Providers Guide: finish a run when its provider is down

A run uses one provider. When that provider answers HTTP 503, rate-limits you, or times out, the run fails, even if
you have a second provider configured. `--fallback-provider NAME` names providers that take over: a model call that
fails for such a reason is sent to the next provider, and the run goes on. Every failed attempt is recorded in the
event log, counted against the run's limits, and visible in `replay`, `report`, `history`, `trace`, and `compare`.

![Fallback demo: a run whose provider answers HTTP 503 and 529 is finished by the fallback provider, its failed attempts and usage events, cost per provider in report, a run that stops on HTTP 401 without trying the fallback, a run that reaches --max-requests between two providers, and the Mermaid trace with one lane per provider](../../assets/demo/fallback-providers.gif)

## Contents

- [Quickstart](#quickstart)
- [Which failures move to the next provider](#which-failures-move-to-the-next-provider)
- [Order, timeouts, and cancellation](#order-timeouts-and-cancellation)
- [What the event log records](#what-the-event-log-records)
- [Requests, usage, and cost](#requests-usage-and-cost)
- [Resume and fork](#resume-and-fork)
- [Reports, history, traces, and comparisons](#reports-history-traces-and-comparisons)
- [Rehearse a failure offline](#rehearse-a-failure-offline)
- [Python API](#python-api)
- [Compared with other projects](#compared-with-other-projects)
- [Limits](#limits)
- [Troubleshooting](#troubleshooting)
- [How the demo was recorded](#how-the-demo-was-recorded)

## Quickstart

With two real providers, set both keys and name the second one:

```bash
export OPENAI_API_KEY=... GEMINI_API_KEY=...
multi-bot-agentic run --goal "Create a launch checklist" --event-log data/runs.sqlite \
  --provider openai --fallback-provider gemini
```

Repeat the flag for more providers. They are tried in the order given:

```bash
multi-bot-agentic run --goal "Create a launch checklist" --event-log data/runs.sqlite \
  --provider openai --fallback-provider gemini --fallback-provider kimi
```

Without keys or network access, let the fake provider fail once and a second offline provider, `fake_backup`,
answer:

```bash
MULTIBOT_FAKE_FAILURES=503 multi-bot-agentic run --goal "Create a launch checklist" --run-id demo \
  --provider fake --fallback-provider fake_backup --event-log demo-output/fallback.sqlite
```

The run succeeds (exit 0). Two lines on stderr say that a fallback was needed:

```text
note: 1 model call attempt failed: fake (HTTP 503)
note: details: replay --event-log demo-output/fallback.sqlite --run-id demo --event-type llm_attempt_failed --format text
```

The whole chain is checked before the run starts. A provider that is unknown, listed twice, the same as
`--provider`, or not configured (a missing API key, or no Claude Code executable) is refused with exit code 2, and
nothing is written:

```text
error: --fallback-provider gemini: missing required environment variable: GEMINI_API_KEY
```

The check does not call the providers, so a wrong key is only found when that provider is needed.

## Which failures move to the next provider

An *attempt* is one request to one provider. A model call has at most one attempt per provider. A failed attempt is
classified by the type of the error and its HTTP status, never by the text of the message:

| Failure | `error_class` | `status` | What happens |
| --- | --- | --- | --- |
| Connection refused or reset, DNS failure, network unreachable, answer cut off midway | `connection_error` | - | Next provider |
| No answer within `MULTIBOT_TIMEOUT_SECONDS` | `timeout` | - | Next provider |
| HTTP 408, HTTP 429 (rate limit or exhausted quota) | `http_error` | the status | Next provider |
| HTTP 500 to 599, including 529 (overloaded) | `http_error` | the status | Next provider |
| HTTP 400, 404, 422 and every other 4xx | `http_error` | the status | The run fails |
| HTTP 401 and 403 (bad key, no access) | `http_error` | the status | The run fails |
| Redirect (3xx), which the adapters refuse to follow | `http_error` | the status | The run fails |
| TLS certificate that does not verify | `tls_verification` | - | The run fails |
| HTTP 200 with an unusable answer (no text, not JSON) | `other` | - | The run fails |
| Local errors (permission denied, too many open files) and all others, such as a proxy that refuses the connection | `other` | - | The run fails |

A failure in the lower half says that the request, the credentials, or the configuration is wrong. Another provider
might answer anyway, and you would not learn about it, so the run fails:

```json
{"state":"failed","answer":"provider fake failed: HTTP Error 401; not sent to another provider"}
```

This reason holds the provider, the kind of failure, and the status only. The provider's own message is not recorded,
because it can repeat the prompt, and `trace` exports the reason by default. The CLI shows the message of the failure
that ended the run once, on stderr, with known credential formats masked and cut to 1,000 characters:

```text
note: message from fake (shown here only, not recorded): HTTP Error 401: Unauthorized
```

The same holds for a run without fallback providers. Its reason also names the exception class, for example
`provider openai failed: HTTP Error 503 (HTTPError)`. In both cases the `run_failed` event has the details as fields:

```json
{"provider_error":{"error_class":"http_error","exception":"HTTPError","provider":"fake","status":401},"reason":"provider fake failed: HTTP Error 401; not sent to another provider","steps":6}
```

In Python, the message is in `runner.provider_error.message` after the run. Before you log it, remember that it can hold
the prompt.

These never cause a fallback either, because they are decisions of the runner and not failures of a provider:

- a guardrail that blocks (`guardrail_tripped`) or rejects a tool call,
- a usage limit (`usage_limit_exceeded`),
- a cancellation,
- a final answer that does not match `--output-schema`: the correction round is a new model call.

Claude Code is a local command, so its failures are read from its JSON result: with
`--output-format json` in `CLAUDE_CODE_COMMAND`, the HTTP status of the API error (`api_error_status`) is used as in
the table. An output that is not one complete JSON result, or a result whose fields have the wrong type, is an
unusable answer and fails the run. Do not add `--verbose`: Claude Code then prints a list. Without JSON output, only a
timeout of the command moves to the next provider. If the command printed its
complete JSON result and then hung until the timeout, that result still counts: its cost is recorded, and an HTTP
status in it decides instead of the timeout.

When every provider failed, the run fails and the reason names each one:

```json
{"state":"failed","answer":"every provider failed: fake (HTTP 429), fake_backup (timeout)"}
```

## Order, timeouts, and cancellation

- **Every model call starts at `--provider` again.** A fallback answers one call, not the rest of the run. The order
  depends only on the flags, so the same failures always give the same run. The price is that a provider that stays
  down is asked once per model call.
- **There are no retries.** A provider gets one attempt per model call, and a `Retry-After` header is not read.
- **Each attempt gets the full timeout.** With `MULTIBOT_TIMEOUT_SECONDS=30` (the default) and two fallback
  providers, a step can wait up to 3 x 30 = 90 seconds: `(1 + number of fallback providers) x timeout`. The chain can
  hold each provider once, so the number of attempts is bounded too. For HTTP providers the timeout covers connecting
  and each wait for data, as it does without fallback providers.
- **The cancellation file and the usage limits are checked before every attempt.** If either applies, the next
  provider is not called.

The request is the same for every provider: goal, observations, tool catalog, and output schema. The model may
differ, so answers may differ in style and quality.

## What the event log records

The names of the fallback providers are part of the `run_created` event (`"fallback_providers": ["fake_backup"]`).
Each failed attempt is an `llm_attempt_failed` event between the call's `action_requested` and `action_result`:

```bash
multi-bot-agentic replay --event-log demo-output/fallback.sqlite --run-id demo --event-type llm_attempt_failed --format text
```

```text
008 acting     llm_attempt_failed step=1 attempt=1 provider=fake model=fake error=http_error status=503 usage_reported=false next=fake_backup
```

Its payload:

| Field | Meaning |
| --- | --- |
| `step` | Step of the run, counted from 1 as in `history` |
| `attempt` | 1 for `--provider`, 2 for the first fallback provider, and so on |
| `bot` | Active bot, if any |
| `provider`, `model` | Who was asked. `model` is `null` when the adapter does not know it (Claude Code) |
| `error_class`, `status` | See the [table above](#which-failures-move-to-the-next-provider) |
| `retryable` | Whether this failure may move to another provider |
| `usage_reported` | `true` when the provider reported tokens or a cost for the failed attempt; an `llm_usage` event with them comes right before this one |
| `next_provider` | Provider tried next, unless a limit or a cancellation stops the run first. `null` when the run fails here |
| `totals` | Running usage totals after the attempt |

The event never holds the prompt, the provider's error message, or a key. When the run fails with this attempt, the
event and the end of the run are written in one transaction, so a crash cannot leave a run that `resume` would send to
the same provider again. The `action_result` of the answer names
the provider and the attempt, and the `llm_usage` event of the answer names provider and model:

```json
{"attempt":2,"kind":"llm","metadata":{"mode":"deterministic-checklist-request","timeout_seconds":30.0},"output":"TOOL:checklist:Create a launch checklist","provider":"fake_backup"}
```

The `decision` event still names `--provider` as the target: that is what the runner decided, and `action_result` is
what happened.

A run without `--fallback-provider` has no `llm_attempt_failed` events: its `run_failed` event says how the model call
failed. Logs from earlier versions replay, resume, and fork unchanged. If a model call failed such a run, the log holds
the provider's own message, and `trace` replaces it with the kind of failure unless you pass `--include-content`.

## Requests, usage, and cost

| Attempt | Counts as a request | Tokens and cost |
| --- | --- | --- |
| Answered | Yes | What the provider reported, at the price of the provider that answered |
| Failed, usage reported | Yes | What the failed provider reported, at the price of that provider, once |
| Failed, no usage reported | Yes | None. The attempt is listed in `report` under `attempts_without_usage` |

`--max-requests` therefore counts attempts, not model calls. All limits are checked before each attempt. A run that
reaches a limit between two providers stops in `usage_limit_exceeded` (exit code 5) and can be resumed. The
interrupted call has no answer, so `resume` repeats it, starting at `--provider`:

```bash
MULTIBOT_FAKE_FAILURES=timeout multi-bot-agentic run --goal "Create a launch checklist" --run-id capped \
  --provider fake --fallback-provider fake_backup --max-requests 1 --event-log demo-output/fallback.sqlite
multi-bot-agentic resume --run-id capped --provider fake --fallback-provider fake_backup --max-requests 10 \
  --event-log demo-output/fallback.sqlite
```

```text
{"state":"usage_limit_exceeded","requests":1}
{"state":"succeeded","requests":3}
```

**A timed-out attempt may cost money that no limit sees.** A provider can bill a request whose answer never arrived,
and it reports no usage for it. Token and cost limits only count what providers report. Without fallback providers
this did not matter, because the run ended there. To bound it, set `--max-requests` next to `--max-cost-usd`, and
check `attempts_without_usage` in `report`.

A cost limit needs a price for every provider of the chain. If the provider that answers has no price in the
[price table](USAGE_LIMITS_GUIDE.md#price-table), the run stops after that answer, as it would with that provider as
`--provider`.

## Resume and fork

`resume` and `fork` do not take `--provider` from the recorded run, and the same holds for `--fallback-provider`:
pass both again. `resume` prints a reminder when the run was started with fallback providers and the command names
none:

```text
note: run demo started with --fallback-provider fake_backup; this resume has no fallback
```

Both rebuild the usage totals from the log, failed attempts included. If the process died during a fallback attempt,
the failed attempts before it stay counted, and `resume` repeats the call from `--provider`.

A fork records its own chain in its `run_forked` event. If it differs from the source run's chain, it is listed under
`overrides` like a changed provider. Failed attempts from before the fork point count toward the fork's limits, and
`report` attributes them to the source run. `fork --dry-run` prints the chain without calling a provider.

## Reports, history, traces, and comparisons

`report` adds a `fallback` section to runs with fallback providers:

```json
{
  "providers": ["fake_backup"],
  "failed_attempts": [
    {"seq": 8, "step": 1, "attempt": 1, "provider": "fake", "model": "fake", "error_class": "http_error",
     "status": 503, "usage_reported": false, "next_provider": "fake_backup"}
  ],
  "attempts_without_usage": 1,
  "answered_by": {"fake": 1, "fake_backup": 1}
}
```

`providers` is the chain the run was started (or forked) with. A chain given to a later `resume` is not recorded, but
its attempts and answers are. `answered_by` also counts the answers of a `resume` without fallback providers.

`usage.by_model` has one row per provider and model. A provider that only failed has requests, and `null` tokens and
cost unless it reported some.

`history` shows who answered instead of the target:

```text
step  bot  action     target               rule                         outcome         fork
   1  -    call_llm   fake -> fake_backup  observe.no-model-output      TOOL checklist  yes
   3  -    call_llm   fake                 tool.result-needs-synthesis  DONE            yes
```

`compare` reports a call that a fallback answered in one run and not in the other as an `answered_by` difference. A
chain that was configured but not needed is not a difference:

```text
First divergence: step 1
step  field        left  right
1     answered_by  -     fake_backup
```

`trace` exports one span per attempt, with the provider that was asked, `multi_bot_agentic.llm.attempt`, and for
failed attempts `error.type` (the HTTP status, `timeout`, or `connection_error`). If every provider failed, the root
span has `error.type=all_providers_failed`. Mermaid diagrams name the provider on each request and, in runs without
bots, draw each fallback provider as its own participant.

## Rehearse a failure offline

`fake` and `fake_backup` are two copies of the offline provider. Each reads a script of outcomes, one entry per call
it receives, in order:

| Variable | Provider | Meaning |
| --- | --- | --- |
| `MULTIBOT_FAKE_FAILURES` | `fake` | Script, for example `503,ok,timeout` |
| `MULTIBOT_FAKE_BACKUP_FAILURES` | `fake_backup` | Script |
| `MULTIBOT_FAKE_MODEL` | `fake` | Model id its usage is priced as (default `fake`, $0) |
| `MULTIBOT_FAKE_BACKUP_MODEL` | `fake_backup` | The same for `fake_backup` |

Both ask for the tool named in `MULTIBOT_FAKE_TOOL` (default `checklist`).

An entry is `ok`, `timeout`, `connection`, or an HTTP status from 400 to 599. `+billed` after a timeout or a status
(`529+billed`) makes the failed attempt report usage. Calls after the last entry succeed. An invalid entry is refused before the run
starts. A new process, for example a `resume`, starts the script again. `timeout` fails at once and does not wait.

The scripted failures raise the same exception types as the real adapters, so they take the same path through the
runner.

## Python API

```python
from pathlib import Path

from multi_bot_agentic.event_log import SQLiteEventLog
from multi_bot_agentic.llm import FakeLLMAdapter
from multi_bot_agentic.runner import AgentRunner
from multi_bot_agentic.safety import SafetyPolicy
from multi_bot_agentic.tools import EchoTool

runner = AgentRunner(
    provider=FakeLLMAdapter(tool_name="echo", failures=["503"]),
    fallback_providers=[FakeLLMAdapter(tool_name="echo", provider_name="fake_backup")],
    event_log=SQLiteEventLog(Path("demo-output/fallback-api.sqlite")),
    tools={"echo": EchoTool()},
    safety_policy=SafetyPolicy(),
)
result = runner.run("Create a launch checklist")
print(result.state.value, result.usage.requests, [str(attempt) for attempt in runner.failed_attempts])
# succeeded 3 ['fake (HTTP 503)']
```

Two providers with the same `provider_name` are refused, because the event log could not tell them apart.

An adapter of your own takes part when it raises `TimeoutError`, `ConnectionError`, `urllib.error.HTTPError`, or
`multi_bot_agentic.llm.base.ProviderCallError(message, status=503)` (or `timed_out=True`; a status wins). Raise `BilledCallError`,
which takes the same two arguments, when the provider reported usage for the failed call. Any other `OSError`,
`RuntimeError`, or `ValueError` fails the run, and every other exception propagates to the caller, as without fallback
providers.

## Compared with other projects

Read on 2026-12-29:

| | [Pydantic AI `FallbackModel`](https://ai.pydantic.dev/models/overview/#fallback-model) | [LangChain `ModelFallbackMiddleware`](https://docs.langchain.com/oss/python/langchain/middleware/built-in#model-fallback) | This repository |
| --- | --- | --- | --- |
| Falls back by default on | Every `ModelAPIError`: 4xx and 5xx answers, connection failures, timeouts | Every exception | Connection failures, timeouts, 408, 429, 5xx |
| Rejected request or bad key | Next model | Next model | The run fails |
| Can be changed | `fallback_on`: exception types and handlers, also on the content of a response | `fallback_on`: exception types or a predicate | No |
| Failed attempts | `failed_attempts` on the answer | Not described on that page | An event per attempt in the durable log |
| Request limit | A fallback attempt does not count toward `request_limit` | Not described on that page | Every attempt counts toward `--max-requests` |

Both projects are more flexible. The fixed rule here keeps a run's behaviour readable from its flags and its log.

## Limits

- One entry per provider. Two models of the same provider cannot be chained, because each provider has one model
  setting (`OPENAI_MODEL`, `GEMINI_MODEL`, ...).
- The prompt, including tool results and recalled memories, goes to every provider that is tried. Name only providers
  that may see this data.
- No retries, no waiting for `Retry-After`, and no memory of a provider that is down: it is asked again at the next
  model call.
- HTTP 429 is not always temporary. Some providers also use it for an exhausted quota. The run goes on with the next
  provider, and the log shows the 429.
- An attempt is counted when it ends. If the process is killed while a provider is working, that one attempt is not in
  the totals, so a resumed run can make one request more than `--max-requests`. This is the same without fallback
  providers.
- Provider-reported usage is the only usage counted; see [Requests, usage, and cost](#requests-usage-and-cost) for
  timed-out attempts.
- Specialists started by [sub-agent delegation](SUBAGENT_DELEGATION_GUIDE.md) use their own provider and get no
  fallback providers. `eval` uses none either.
- A failed specialist's provider message is not shown anywhere, because only the CLI's own run prints it. To see it,
  run the specialist's goal with its provider directly.
- There is no environment variable for the chain. Pass the flags to each command.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `error: --fallback-provider X is already the run's provider` | The chain names `--provider` again | Remove it, or choose another `--provider` |
| `error: --fallback-provider openai,gemini: unsupported provider` | A list in one flag | Repeat the flag for each provider |
| `error: --provider openai: missing required environment variable` | The first provider of the chain is not configured | Set its key; the whole chain is checked |
| The run fails with HTTP 401 and no fallback is tried | Bad credentials are not hidden | Fix the key |
| `provider X failed: other`, and the log does not say more | The provider's message is not recorded | Read the `note: message from X` line on stderr |
| The run fails on HTTP 400 or 404 | The request or model name is wrong for that provider | Fix the model setting |
| Exit code 5 after one failed attempt | `--max-requests` counts attempts | Resume with a higher `--max-requests` |
| A step takes much longer than the timeout | Each attempt has its own timeout | Lower `MULTIBOT_TIMEOUT_SECONDS` |

## How the demo was recorded

The GIF shows a real CLI session with the two offline providers. The commands were run in order from the repository
root on a fresh `demo-output/fallback.sqlite`, and their output was captured into
[`assets/demo/fallback-providers.txt`](../../assets/demo/fallback-providers.txt), which holds every command. It was
rendered with [`scripts/render_terminal_gif.py`](../../scripts/render_terminal_gif.py) (needs `ffmpeg`):

```bash
python scripts/render_terminal_gif.py assets/demo/fallback-providers.txt assets/demo/fallback-providers.gif \
  --rows 32 --title "multi-bot-agentic: fallback providers"
```

## Related

- [Usage Limits Guide](USAGE_LIMITS_GUIDE.md): token, cost, and request limits, and the price table.
- [Checkpoint Resume Guide](CHECKPOINT_RESUME_GUIDE.md) and [Run Fork Guide](RUN_FORK_GUIDE.md).
- [OpenTelemetry Trace Export Guide](OTEL_TRACE_EXPORT_GUIDE.md): the span model.
- [Configuration](../CONFIGURATION.md#fallback-providers): the flag and the environment variables.
