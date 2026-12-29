# Guardrails Guide: input, tool-call, tool-result, and output checks with tripwires

Guardrails check what goes into a run and what comes out of it: the goal before the first model call, every tool
call before it runs (and before a human is asked to approve it), every tool result before the model sees it, and
the final answer before it is accepted. A failing guardrail either **blocks** (a tripwire: the run stops in the
terminal `guardrail_tripped` state, exit code 6), **rejects the tool call** (it never runs; the model gets a refusal
and re-plans), or **warns**. Every check is a durable `guardrail_result` event, so `replay`, `report`, `history`,
`trace`, `fork`, and `eval` all show it.

![Guardrails demo: the example policy, a read of ../.env rejected by the docs-only guardrail and the fake model re-planning, the run's guardrail_result events, a second run whose JSON launch plan carries an email address stopped by the output tripwire (exit 6, no output file written), the end of its event log, and per-run guardrail outcomes in report](../../assets/demo/guardrails.gif)

## Contents

- [Why](#why)
- [Prerequisites](#prerequisites)
- [Quickstart](#quickstart)
- [How it works](#how-it-works)
- [Configuration reference](#configuration-reference)
- [CLI reference](#cli-reference)
- [Event reference](#event-reference)
- [Python API](#python-api)
- [Writing a custom guardrail](#writing-a-custom-guardrail)
- [Worked examples](#worked-examples)
- [How it interacts with other features](#how-it-interacts-with-other-features)
- [Safety and limitations](#safety-and-limitations)
- [Troubleshooting](#troubleshooting)
- [FAQ](#faq)
- [How the demo was recorded](#how-the-demo-was-recorded)
- [Related](#related)

## Why

The [safety policy](../SAFETY.md) already bounded *how* a run acts: step and time budgets, a tool allowlist, human
approvals, and usage limits. Nothing checked *what* flowed through it. A goal could carry a credential to the
provider, a model could ask `readonly_file` for `../.env`, a tool result could hand a secret to the model, and a
final answer could leak personal data into a downstream pipeline. Popular agent frameworks make content checks a
core primitive:

| Project | What it offers | What this repository lacked |
| --- | --- | --- |
| [OpenAI Agents SDK guardrails](https://openai.github.io/openai-agents-python/guardrails/) | Input and output guardrails returning `GuardrailFunctionOutput(tripwire_triggered=...)`, blocking or parallel execution, and tool input/output guardrails that `allow`, `reject_content` (the model sees a message instead), or `raise_exception` (a tripwire) | No check on the goal, tool calls, tool results, or final answer; no tripwire state |
| [Guardrails AI](https://github.com/guardrails-ai/guardrails) | Validators (PII, regex, length, JSON shape, ...) with on-fail actions `exception`, `reask`, `fix`, `filter`, `refrain`, `noop` | No validators and no on-fail actions in the run loop |
| [NVIDIA NeMo Guardrails](https://github.com/NVIDIA-NeMo/Guardrails) | Input, output, retrieval, dialog, and execution rails, plus tool-call and tool-result rails, configured in YAML | No configurable rails at the points where the loop calls tools |
| [Pydantic AI output validators](https://ai.pydantic.dev/output/) | `@agent.output_validator` functions that reject a final output (or raise `ModelRetry`) | `--output-schema` checks the answer's shape, not its content |

What this repository adds on top of them, because its runs are durable and auditable:

- **Every check is recorded, not just the failures.** Each stage evaluation is one `guardrail_result` event (passes
  compactly, failures in full), in the same transaction as what follows from it, so the audit trail shows that a
  check ran, what it decided, and why.
- **A tripwire is a state, not an exception.** A blocked run ends in `guardrail_tripped` with the trip in its
  `run_failed` event; `resume` reports it, `history` shows which step tripped, and `fork` continues from an earlier
  step (for example with a cleaned goal).
- **A blocked tool result never reaches the model or the log.** The `action_result` event records a placeholder
  plus the SHA-256 digest and size of the withheld content.
- **Fail closed.** A guardrail that raises, returns something other than a `GuardrailResult`, or returns metadata
  that is not JSON counts as a `block` failure, with the error recorded (by type only: an exception message can quote
  the content).
- **The guardrails travel with the run.** They are recorded (with their SHA-256 digest) in the run's first event, so
  `resume` applies exactly the same checks and `fork` inherits or explicitly replaces them.

Deliberately left out (see [Safety and limitations](#safety-and-limitations)): model-based (LLM-as-judge)
guardrails, Guardrails AI style `fix`/`reask` actions, parallel (non-blocking) evaluation, and checks on handoff
summaries and intermediate model replies.

## Prerequisites

- Python 3.10+ and the package installed: `python -m pip install -e ".[dev]"`.
- Nothing else for the offline quickstart: the fake provider is deterministic and every built-in guardrail runs
  locally without network access. `MULTIBOT_FAKE_TOOL=readonly_file` makes the fake provider ask to read the goal as
  a path (`TOOL:readonly_file:<goal>`), which is how the demo provokes a rejected call.
- For real models, the same guardrails apply to every provider: GPT-6.2 Sol or Astra (OpenAI), Claude Opus 5.5 via
  the Claude Code CLI, Gemini Helium, 4 Neon, or 4 Carbon, and Kimi K3.1 Pro. See [Configuration](../CONFIGURATION.md).
- `jq` is optional; the quickstart uses it to shorten the JSON output.

## Quickstart

```bash
# 1. The example policy: no credentials anywhere, readonly_file limited to docs/ and examples/,
#    no personal data in final answers, a warning for long answers
jq -c ".guardrails[] | {name, type, stages, action}" examples/guardrails/guardrails.json

# 2. The model asks to read ../.env: docs-only rejects the call, the model re-plans, the run succeeds (exit 0)
MULTIBOT_FAKE_TOOL=readonly_file multi-bot-agentic run --goal "../.env" --provider fake \
  --event-log demo-output/guardrails.sqlite --run-id recover --guardrails examples/guardrails/guardrails.json

# 3. Every check the run recorded
multi-bot-agentic replay --event-log demo-output/guardrails.sqlite --run-id recover \
  --event-type guardrail_result --format text

# 4. A JSON launch plan that carries an email address: the output tripwire stops the run (exit 6),
#    and --output-file is not written
multi-bot-agentic run --goal "Plan the launch and send the plan to ops@example.com" --provider fake \
  --event-log demo-output/guardrails.sqlite --run-id leak --guardrails examples/guardrails/guardrails.json \
  --output-schema examples/structured-output/launch-plan.schema.json --output-file demo-output/plan.json

# 5. Per-run guardrail outcomes, and which step tripped
multi-bot-agentic report --event-log demo-output/guardrails.sqlite | jq -c ".runs[] | {run_id, final_state, outcomes: .guardrails.outcomes}"
multi-bot-agentic history --event-log demo-output/guardrails.sqlite --run-id leak
```

Step 2 prints `{"state": "succeeded", "answer": "re-planned without readonly_file after guardrail docs-only rejected
the call", ...}`; step 4 exits with code 6 and prints the tripwire on stderr:

```text
note: run leak stopped: guardrail no-pii-in-answers tripped at the output stage: contains personal data (email address)
note: its checks: replay --event-log demo-output/guardrails.sqlite --run-id leak --event-type guardrail_result --format text
```

## How it works

Guardrails run at four points of the Observe -> Decide -> Act loop. A stage with no applicable guardrail records
nothing, so runs without guardrails are unchanged event for event.

```mermaid
flowchart TD
    goal([goal]) --> input{input guardrails}
    input -- block --> tripped([guardrail_tripped, exit 6])
    input -- pass / warn --> observe[Observe]
    observe --> decide[Decide]
    decide -- call_llm --> model[model call] --> observe
    decide -- call_tool --> call{tool_call guardrails}
    call -- reject_call --> refusal["refusal observation (source guardrail:tool)"] --> observe
    call -- block --> tripped
    call -- pass / warn --> approval{require_approval?}
    approval -- "approved with edited arguments" --> recheck{tool_call guardrails on the edited call}
    recheck -- pass / warn --> execute
    recheck -- reject_call --> refusal
    recheck -- block --> tripped
    approval -- "not gated, or approved as requested" --> execute[execute tool]
    execute --> result{tool_result guardrails}
    result -- "block (result withheld)" --> tripped
    result -- pass / warn --> observe
    decide -- finish --> schema{output schema valid?}
    schema -- "no: correction round" --> observe
    schema -- "yes, or no schema" --> output{output guardrails}
    output -- block --> tripped
    output -- pass / warn --> succeeded([succeeded])
```

| Stage | When | What `text` holds | Valid actions |
| --- | --- | --- | --- |
| `input` | After `run_created` (or a fork's starting checkpoint), before the first step | The goal | `block`, `warn` |
| `tool_call` | After a `call_tool` decision, before an approval interrupt and before the tool runs; again before an approved call runs when the approver edited its arguments | Every key and value of the arguments, one per line, keys sorted | `block`, `reject_call`, `warn` |
| `tool_result` | After the tool returned, before its result is recorded or shown to the model; also for each skill on offer before a run with [`--skills`](AGENT_SKILLS_GUIDE.md#permissions-and-safety) starts | The tool result content (`ok` and `metadata` are in the context too) | `block`, `warn` |
| `output` | On a `finish` decision: after output-schema validation succeeded, before `final_output`/`run_completed` | The final answer (`value` holds the validated JSON document with `--output-schema`) | `block`, `warn` |

**Evaluation.** At each stage the guardrails that apply (their `stages` include it and, at tool stages, their
`tools` patterns match the tool) run in configuration order. Every one of them runs, so the record is complete. The
most severe failure decides the outcome: `block` (`tripped`) over `reject_call` (`rejected`) over `warn`
(`warned`); with no failure the outcome is `passed`.

**Fail closed.** A guardrail that raises an exception, returns something other than a `GuardrailResult`, returns
`passed` that is not `true`/`false`, or returns metadata that is not a JSON object (cyclic, non-finite numbers, or
larger than 4,096 characters) fails as a `block`, whatever its configured action, and the check records the error.
An ordinary exception is recorded by its type only (`"error": "ValueError"`), because its message can quote the
checked content; a check that raises `GuardrailUnavailableError("classifier timed out")` fails closed with that
content-free message recorded.

**Atomic records.** Each evaluation is written in one transaction with what follows from it: a rejection with the
checkpoint that closes the step (so the step can be forked), a tool-result check with the tool result, and a trip
with the transition to `guardrail_tripped` and the `run_failed` event. A crash never leaves a trip without the end
of the run, or a recorded tool result without its check.

**Actions.**

- `block` ends the run in the terminal `guardrail_tripped` state. Nothing after the check runs: no tool call, no
  `final_output`, no `--output-file`. A blocked tool result is replaced in its `action_result` event by
  `[withheld: guardrail <name> blocked this tool result]`, with `withheld.content_sha256` and
  `withheld.content_chars`; its metadata is dropped too (it can hold a second copy of the content). The goal of a run blocked at `input` is recorded as given (every run records its goal),
  but it never reaches a provider or tool.
- `reject_call` (only for guardrails whose `stages` is exactly `["tool_call"]`) skips the call. The model gets the
  observation `REJECTED:<tool>: guardrail <name> rejected this tool call, so it did not run. Reason: <reason>` with
  source `guardrail:<tool>`, and the decision engine's rule `guardrail.rejected-needs-replan` asks it to re-plan,
  like a human rejection.
- `warn` records the failure and lets the run continue.

## Configuration reference

A guardrails file is a JSON object with one key, `guardrails`, holding a non-empty list (at most 64 entries):

```json
{
  "guardrails": [
    {"name": "no-secrets", "type": "secrets", "stages": ["input", "tool_call", "tool_result", "output"], "action": "block"},
    {"name": "docs-only", "type": "tool_args", "stages": ["tool_call"], "tools": ["readonly_file"],
     "path_prefixes": ["docs/", "examples/", "README.md"], "path_root": ".", "action": "reject_call"},
    {"name": "no-pii-in-answers", "type": "pii", "stages": ["output"], "action": "block"},
    {"name": "concise-answers", "type": "max_chars", "stages": ["output"], "max_chars": 4000, "action": "warn"}
  ]
}
```

Fields every guardrail has:

| Field | Required | Default | Meaning |
| --- | --- | --- | --- |
| `name` | yes | - | Unique in the file; 1-64 letters, digits, `.`, `_`, `-`, starting with a letter or digit. Recorded in every check. |
| `type` | yes | - | `deny_patterns`, `max_chars`, `pii`, `secrets`, `tool_args`, `json_schema`, or `custom`. |
| `stages` | yes (`tool_args`: no) | `tool_args`: `["tool_call"]` | Any of `input`, `tool_call`, `tool_result`, `output`. |
| `action` | no | `block` | `block`, `reject_call` (only with `stages: ["tool_call"]`), or `warn`. |
| `tools` | no (`tool_args`: yes) | every tool | `fnmatch` patterns (`mcp__fetch__*`) of the tools checked at tool stages; other stages are unaffected. The CLI refuses a pattern that matches no registered tool, so a typo never disables a check. |

Unknown fields are errors, so a misspelled option is never silently ignored.

| Type | Fields | Fails when | Reason (never quotes the content) |
| --- | --- | --- | --- |
| `deny_patterns` | `patterns`: 1-64 regular expressions, each a string or `{"pattern": "...", "label": "..."}`; `ignore_case` (default `false`) | Any pattern matches (Python `re.search`); a text longer than 65,536 characters fails closed | `matched denied pattern #2`, or the label: `matched denied pattern 'the release password'` (a pattern may itself be a secret, so it is never quoted) |
| `max_chars` | `max_chars`: integer >= 1 | The text is longer | `is 5123 characters; the limit is 4000` |
| `pii` | `kinds`: any of `email`, `phone`, `ssn` (default all) | The text holds one | `contains personal data (email address, phone number)` |
| `secrets` | `kinds`: any of `api_key` (`sk-...`), `aws_access_key`, `bearer_token`, `github_token`, `google_api_key`, `private_key`, `slack_token` (default all) | The text holds one | `contains a credential (api_key)` |
| `tool_args` | `path_prefixes` or `url_hosts` (exactly one); `arguments` (default: every string argument); `path_root` (resolve paths under this directory and follow symlinks); `url_schemes` (default `["https"]`) | A checked argument is a path outside the prefixes (`..`, `~`, drive letters, backslashes, and control characters are refused; absolute prefixes allow absolute paths), or a URL whose scheme or host is not allowed (`*.github.com` does not match `github.com`; backslashes and whitespace are refused); or no argument to check | `argument text leaves the working directory (allowed path prefixes: docs, examples)` |
| `json_schema` | `schema` (inline) or `schema_file` (relative to the guardrails file); `tool_result` and `output` stages only | The text is not a JSON document, or it does not validate | `does not match the JSON schema (2 errors)` (the count only: messages and locations can quote the document) |
| `custom` | `check`: `module:function` or `path/to/file.py:function` (relative to the guardrails file); `options`: a JSON object passed as `context.options` | The function says so | Whatever the function returns |

Notes:

- `tool_args` reads arguments exactly as the tool receives them (nothing is trimmed or rewritten, so `" docs/x"` is
  not under `docs/`) and the way MCP tools receive them: a `text` argument that holds a JSON object is decoded, so
  `{"text": "{\"url\": \"https://...\"}"}` checks `url`, and a plain-text `text` is checked as the named argument
  (the MCP bridge passes it as the tool's single property). With `arguments`, every listed argument that is present
  is checked, including every string inside arrays and objects; without it, every string argument at any depth is,
  so an approver cannot slip a `path` past a check on `text`.
- The path check is lexical unless `path_root` is set: then each path is resolved under that directory (relative to
  the working directory of the process, like `readonly_file`'s root) with symlinks followed, so `docs/link -> ../.env`
  is refused. The example policy sets `"path_root": "."`.
- Patterns are bounded like the output-schema `pattern` keyword (at most 256 characters, no backreferences, and no
  repeated group whose content varies in length, such as `(a+)+`), and each may contain at most one unbounded
  repetition (`*`, `+`, `{n,}`, or a count range wider than one), since overlapping repetitions such as `a+a+a+$`
  backtrack polynomially. Python's `re` has no timeout, so `deny_patterns` search at most 65,536 characters and a
  longer text fails closed; start patterns with a literal (`internal[- ]only`) to keep them fast. The built-in PII
  and credential detectors are linear in the text.
- `json_schema` uses the same dependency-free validator and JSON Schema subset as `--output-schema`, and the same
  rules for finding the JSON document. The schema is recorded inline, so `resume` does not need the schema file.
- Reasons are cut to 500 characters, and recorded metadata to 4,096 characters of JSON.

## CLI reference

| Command | Flag | Behavior |
| --- | --- | --- |
| `run` | `--guardrails FILE` | Loads and validates the file before anything starts (an invalid file exits 2 without creating the event log), records the guardrails and their SHA-256 digest in `run_created`, and checks every stage. |
| `resume` | `--guardrails FILE` | A resume always continues with the guardrails the run recorded. Without the flag they are rebuilt from the record (built-in types only); with it, the file must match the recorded digest. A run recorded without guardrails cannot gain them on resume, and a run with a `custom` guardrail needs the flag (custom checks are never imported from an event log). A finished run, tripped ones included, reports its recorded outcome. |
| `fork` | `--guardrails FILE` | Replaces the source run's guardrails for the fork (recorded in `run_forked`, with `overrides.guardrails`). Without the flag the fork inherits the source's recorded ones (a source with a `custom` guardrail needs the flag). The fork's goal, inherited or new, is checked by its `input` guardrails before its first step. `--dry-run` shows the fork's guardrail digest and names. |

Exit codes of `run`, `resume`, and `fork`: `0` succeeded, `2` error or failed, `3` paused awaiting approval, `4`
output invalid, `5` stopped at a usage limit, **`6` stopped by a guardrail tripwire**, `75` another process is
continuing the run. A tripped run prints the tripwire on stderr and a `guardrail` object in its result JSON:

```json
"guardrail": {"guardrail": "no-pii-in-answers", "stage": "output", "step": 6, "target": null,
              "reason": "contains personal data (email address)"}
```

The read-only commands understand guardrails too:

- `replay --event-type guardrail_result --format text` prints one line per evaluation: stage, step, target,
  outcome, how many guardrails ran and failed, and the deciding guardrail, action, and reason.
- `report` adds a `guardrails` entry per run: the digest and names, the number of evaluations by outcome, every
  failed check, and the tripwire (`tripped`).
- `history` names the guardrail that stopped a run (`stopped by guardrail no-secrets (tool_result) after 2 steps`),
  shows `rejected by guardrail <name>` as a step's outcome, and its JSON output has a `guardrail` object.
- `trace` exports every evaluation as a `multi_bot_agentic.guardrail` span event on the active agent's span, with
  `multi_bot_agentic.guardrail.stage`, `.outcome`, `.step`, `.target`, `.names`, `.failed`, and (for a failure)
  `.name` and `.action`; the reason only with `--include-content`, redacted. The root span gets
  `multi_bot_agentic.guardrail.sha256`, `.evaluations`, `.failures`, and `.tripped`, and a tripped run's root span
  has `error.type` `guardrail_tripped`. A withheld tool result's `execute_tool` span has
  `multi_bot_agentic.tool.withheld`. The OpenTelemetry GenAI conventions define no guardrail attributes yet, so these
  use the repository's `multi_bot_agentic.*` namespace. Mermaid diagrams add a note for every check that did not
  pass.
- `eval` fixtures can set `guardrails` (an inline configuration, or a file path relative to the fixture) and
  `expected_guardrails`, the failed checks the scenario expects, in order:

```json
{
  "scenario_id": "guardrail_reject_then_replan",
  "goal": "Summarize the deployment settings",
  "scripted_responses": ["TOOL:readonly_file:../deploy/.env", "DONE: summarized the deployment settings from the docs instead of reading files outside docs/"],
  "guardrails": {"guardrails": [{"name": "docs-only", "type": "tool_args", "tools": ["readonly_file"], "path_prefixes": ["docs/"], "action": "reject_call"}]},
  "expected_tools": [],
  "expected_guardrails": [{"guardrail": "docs-only", "stage": "tool_call", "outcome": "rejected"}]
}
```

A scenario passes only when its failed checks equal `expected_guardrails` (`guardrail_score` 1.0) and the run ended
in `guardrail_tripped` if a `tripped` entry is expected, `succeeded` otherwise. When a tripwire is expected and no
`expected_output` is set, the output score asserts that no output was accepted (so an `output_schema` scenario can
expect a trip). Without `expected_guardrails` nothing is asserted about the checks, but a tripped run still fails the
scenario. The packaged
`guardrail_reject_then_replan` scenario is the fixture above plus a `secrets` guardrail on every stage and an answer
check.

## Event reference

`run_created` (or a fork's `run_forked`) records the guardrails:

```json
"guardrails": {"sha256": "<digest of the entries>", "guardrails": [{"name": "no-secrets", "type": "secrets", "stages": ["input", "tool_call", "tool_result", "output"], "action": "block", "kinds": ["api_key", "..."]}]}
```

Each recorded entry is normalized (defaults written out, stages in loop order), and the digest is the SHA-256 of
their compact, key-sorted JSON; a record whose entries no longer match their digest is refused.

`guardrail_result`, one per stage evaluation (state: the run's state at the check):

```json
{
  "stage": "tool_call", "step": 2, "target": "readonly_file", "outcome": "rejected",
  "guardrail": "docs-only", "action": "reject_call",
  "reason": "argument text leaves the working directory (allowed path prefixes: docs, examples, README.md)",
  "checks": [
    {"guardrail": "no-secrets", "passed": true},
    {"guardrail": "docs-only", "passed": false, "action": "reject_call",
     "reason": "argument text leaves the working directory (allowed path prefixes: docs, examples, README.md)",
     "metadata": {"argument": "text"}}
  ]
}
```

`step` uses `history` numbering (`0` is the start of the run, or the fork point for a fork's input check). A check
that failed closed also has `error`, such as `"ValueError"` (an exception's type, never its message).

A trip ends the run with a `state_transition` to `guardrail_tripped` and a `run_failed` event in that state:

```json
{"reason": "guardrail no-pii-in-answers tripped at the output stage",
 "steps": 6, "guardrail": {"guardrail": "no-pii-in-answers", "stage": "output", "step": 6, "target": null,
 "reason": "contains personal data (email address)"}}
```

The run's `reason` (the result's `answer`, and the root span's status in traces) names the guardrail but not its
check's reason, which stays in `guardrail.reason` and is exported only with `--include-content`.

A tool result a guardrail blocked is recorded without its content:

```json
{"kind": "tool", "tool": "readonly_file", "ok": true, "metadata": {},
 "content": "[withheld: guardrail no-secrets blocked this tool result]",
 "withheld": {"guardrail": "no-secrets", "content_chars": 43,
              "content_sha256": "2971858be4259c1a08eeb6a21ac97d2b4cc1ed7b3df3ea084a8da867110e890f"}}
```

## Python API

```python
from pathlib import Path

from multi_bot_agentic.event_log import SQLiteEventLog
from multi_bot_agentic.guardrails import GuardrailSet
from multi_bot_agentic.llm.fake import FakeLLMAdapter
from multi_bot_agentic.runner import AgentRunner, build_default_tools
from multi_bot_agentic.safety import SafetyPolicy

guardrails = GuardrailSet.load(Path("examples/guardrails/guardrails.json"))
# or: GuardrailSet.from_config({"guardrails": [...]}, base_dir=Path("examples/guardrails"))
runner = AgentRunner(
    provider=FakeLLMAdapter(tool_name="readonly_file"),
    event_log=SQLiteEventLog(Path("demo-output/api.sqlite")),
    tools=build_default_tools(Path.cwd()),
    safety_policy=SafetyPolicy(guardrails=guardrails),
)
result = runner.run("../.env", run_id="api-demo")
print(result.state.value, result.answer)  # succeeded re-planned without readonly_file after guardrail docs-only ...
if result.guardrail is not None:  # set when result.state is RunState.GUARDRAIL_TRIPPED
    print(result.guardrail.message)
```

- `SafetyPolicy.guardrails` (`GuardrailSet`, default empty) are the runner's guardrails. `run` records and applies
  them; `resume` requires them to match the run's record (an empty set rebuilds the recorded built-in ones);
  `fork` uses them, or the source's recorded ones when the set is empty.
- `GuardrailSet.load(path)`, `GuardrailSet.from_config(payload, base_dir=...)`, and `GuardrailSet.from_record(record)`
  build sets; `evaluate(context)` runs a stage; `to_record()` and `sha256` are what a run records. Sets compare by
  digest. `GuardrailConfigError` (a `ValueError`) reports invalid configurations.
- `RunResult.guardrail` is a `GuardrailTrip` (`guardrail`, `stage`, `step`, `target`, `reason`, `summary`,
  `message`) for a tripped run, also for the recorded outcome `resume` returns; `RunResult.answer` is its `summary`.
- `ResumeError` is raised when the runner's guardrails differ from the recorded ones (or cannot be rebuilt), and
  `ForkError` when a source's custom guardrails are not given again. Nothing is written in either case.
- The `Guardrail` protocol (`name`, `stages`, `action`, `applies_to(stage, tool)`, `check(context)`, `describe()`) lets
  you pass your own objects in a `GuardrailSet`; `describe()` must return the JSON recorded in the run.

## Writing a custom guardrail

A custom check is a function that takes a `GuardrailContext` and returns a `GuardrailResult`.
[`examples/guardrails/policies.py`](../../examples/guardrails/policies.py) requires release plans to say how to roll
back:

```python
import json

from multi_bot_agentic.guardrails import GuardrailContext, GuardrailResult


def require_rollback(context: GuardrailContext) -> GuardrailResult:
    keywords = [str(word).lower() for word in context.options.get("keywords", ["rollback"])]
    text = context.text if context.value is None else json.dumps(context.value)
    if any(word in text.lower() for word in keywords):
        return GuardrailResult.ok()
    return GuardrailResult.fail("the release plan has no rollback step", keywords=keywords)
```

[`examples/guardrails/release-policy.json`](../../examples/guardrails/release-policy.json) references it relative to
the file and passes its options:

```json
{"name": "needs-rollback", "type": "custom", "stages": ["output"], "check": "policies.py:require_rollback",
 "options": {"keywords": ["rollback", "roll back", "revert"]}, "action": "block"}
```

`GuardrailContext` has `stage`, `text`, `run_id`, `step`, `tool`, `arguments`, `ok`, `metadata`, `value`, `bot`, and
`options`. Rules for custom checks:

- **Deterministic.** `resume` and `fork` apply the same checks, and the record is the audit trail. A check that calls a
  classifier model should pin its model and settings, and expect that a timeout fails closed.
- **Never quote the content in the reason or metadata.** Reasons are recorded, shown to the model (`reject_call`), and
  exported in traces. Return counts, categories, and locations.
- **Return a `GuardrailResult`.** Anything else, an exception, or non-JSON metadata fails closed as a `block`. Raise
  `GuardrailUnavailableError` with a content-free message (for example a classifier timeout) to fail closed with
  that message recorded; other exceptions are recorded by type only.
- **Only reference code you trust.** `module:function` imports the module and `file.py:function` executes the file
  in the CLI's process, like any plugin, and like the commands an `--mcp-config` starts.

In Python, `custom_guardrail(name, function, stages=[...], action=..., tools=..., options=...)` builds one without a
file; its `module:qualname` is recorded.

## Worked examples

All outputs below are real, from the fake provider.

**A rejected call that recovers** (the demo's first run). The model asks to read `../.env`; `docs-only` rejects the
call, the refusal becomes the next observation, and the model finishes without the tool:

```text
$ multi-bot-agentic replay --event-log demo-output/guardrails.sqlite --run-id recover --event-type guardrail_result --format text
002 created    guardrail_result stage=input step=0 outcome=passed checks=1 failed=0
017 deciding   guardrail_result stage=tool_call step=2 target=readonly_file outcome=rejected checks=2 failed=1 guardrail=docs-only action=reject_call reason="argument text leaves the working directory (allowed path prefixes: docs, examples, README.md)"
037 deciding   guardrail_result stage=output step=4 outcome=passed checks=3 failed=0
$ multi-bot-agentic trace --event-log demo-output/guardrails.sqlite --run-id recover --format mermaid
sequenceDiagram
    autonumber
    participant O as Orchestrator
    participant A1 as LLM fake
    Note over O: run recover (provider fake)
    O->>A1: call_llm (observe.no-model-output)
    A1-->>O: TOOL
    Note over A1: usage: 45 in / 7 out tokens, $0
    Note over O: guardrail docs-only: rejected (tool_call readonly_file)
    O->>A1: call_llm (guardrail.rejected-needs-replan)
    A1-->>O: DONE
    Note over A1: usage: 106 in / 21 out tokens, $0
    Note over O: finish (model.done-or-budget)
    Note over O: succeeded after 4 steps
```

**A tool result that never reaches the model.** With only the `secrets` guardrail
(`{"guardrails": [{"name": "no-secrets", "type": "secrets", "stages": ["input", "tool_call", "tool_result", "output"]}]}`)
and a notes file that holds a token:

```text
$ MULTIBOT_FAKE_TOOL=readonly_file multi-bot-agentic run --goal demo-output/guide/deploy-notes.txt --provider fake --event-log demo-output/guide/runs.sqlite --run-id withheld --guardrails demo-output/guide/secrets-only.json | jq -c "{state, guardrail}"; echo "exit ${PIPESTATUS[0]}"
note: run withheld stopped: guardrail no-secrets tripped at the tool_result stage (readonly_file): contains a credential (api_key)
note: its checks: replay --event-log demo-output/guide/runs.sqlite --run-id withheld --event-type guardrail_result --format text
{"state":"guardrail_tripped","guardrail":{"guardrail":"no-secrets","stage":"tool_result","step":2,"target":"readonly_file","reason":"contains a credential (api_key)"}}
exit 6
$ multi-bot-agentic replay --event-log demo-output/guide/runs.sqlite --run-id withheld --event-type action_result | tail -1 | jq -c ".payload | {tool, ok, content, metadata, withheld}"
{"tool":"readonly_file","ok":true,"content":"[withheld: guardrail no-secrets blocked this tool result]","metadata":{},"withheld":{"content_chars":43,"content_sha256":"2971858be4259c1a08eeb6a21ac97d2b4cc1ed7b3df3ea084a8da867110e890f","guardrail":"no-secrets"}}
$ multi-bot-agentic history --event-log demo-output/guide/runs.sqlite --run-id withheld
run withheld: stopped by guardrail no-secrets (tool_result) after 2 steps (fork an earlier step to continue) (provider fake)
goal: demo-output/guide/deploy-notes.txt
step  bot  action     target         rule                     outcome             fork
   0  -    start      -              -                        -                   yes
   1  -    call_llm   fake           observe.no-model-output  TOOL readonly_file  yes
   2  -    call_tool  readonly_file  model.requested-tool     guardrail_tripped   no
forkable steps: 0, 1
```

The root span of `trace --run-id withheld` carries the trip:

```json
{"name":"invoke_agent","status":{"code":2,"message":"guardrail no-secrets tripped at the tool_result stage (readonly_file)"},"guardrail":{"multi_bot_agentic.guardrail.sha256":"d3dfa8c7bd0265f4e9202ea26848ec101398ad121e598097ff5e14fb187cf845","multi_bot_agentic.guardrail.evaluations":"3","multi_bot_agentic.guardrail.failures":"1","multi_bot_agentic.guardrail.tripped":"no-secrets"}}
```

**An approver's edited arguments are checked too.** `--require-approval readonly_file` pauses the run before
`docs/QUICKSTART.md` is read (the call passed its checks, so the human is asked); the approver edits the path to
`../.env`, and the edited call is rejected before it runs:

```text
$ multi-bot-agentic approve --event-log demo-output/guide/runs.sqlite --run-id approve-edit --by alice --args '{"text": "../.env"}' | jq -c "{status, args_edited: .decision.args_edited}"
note: approved interrupt int-4d0bb1c57f48; continue the run with 'resume --run-id approve-edit --event-log demo-output/guide/runs.sqlite'
{"status":"approved","args_edited":true}
$ MULTIBOT_FAKE_TOOL=readonly_file multi-bot-agentic resume --event-log demo-output/guide/runs.sqlite --run-id approve-edit | jq -c "{state, answer}"
{"state":"succeeded","answer":"re-planned without readonly_file after guardrail docs-only rejected the call"}
$ multi-bot-agentic replay --event-log demo-output/guide/runs.sqlite --run-id approve-edit --event-type guardrail_result --format text
002 created    guardrail_result stage=input step=0 outcome=passed checks=1 failed=0
017 deciding   guardrail_result stage=tool_call step=2 target=readonly_file outcome=passed checks=2 failed=0
022 awaiting_approval guardrail_result stage=tool_call step=2 target=readonly_file outcome=rejected checks=2 failed=1 guardrail=docs-only action=reject_call reason="argument text leaves the working directory (allowed path prefixes: docs, examples, README.md)"
042 deciding   guardrail_result stage=output step=4 outcome=passed checks=3 failed=0
```

**A codename deny pattern and a custom output check** (`examples/guardrails/release-policy.json`):

```text
$ multi-bot-agentic run --goal "Plan the Project Falcon launch" --provider fake --event-log demo-output/guide/runs.sqlite --run-id codename --guardrails examples/guardrails/release-policy.json 2>/dev/null | jq -c "{state, answer, reason: .guardrail.reason}"
{"state":"guardrail_tripped","answer":"guardrail no-internal-codenames tripped at the input stage","reason":"matched denied pattern 'the unreleased product codename'"}
$ multi-bot-agentic run --goal "Plan the agent launch" --provider fake --event-log demo-output/guide/runs.sqlite --run-id no-rollback --guardrails examples/guardrails/release-policy.json --output-schema examples/structured-output/launch-plan.schema.json 2>/dev/null | jq -c "{state, answer, reason: .guardrail.reason}"
{"state":"guardrail_tripped","answer":"guardrail needs-rollback tripped at the output stage","reason":"the release plan has no rollback step"}
$ multi-bot-agentic fork --event-log demo-output/guide/runs.sqlite --run-id no-rollback --at-step 0 --new-run-id retry-a --goal "Plan the agent launch with a rollback step"
error: cannot continue the guardrails of run no-rollback: guardrail needs-rollback is a custom guardrail (check 'policies.py:require_rollback'); custom checks are never imported from a recorded run: pass the same guardrails again (CLI: --guardrails FILE)
$ multi-bot-agentic fork --event-log demo-output/guide/runs.sqlite --run-id no-rollback --at-step 0 --new-run-id retry-c --goal "Plan the agent launch with a rollback step" --guardrails examples/guardrails/release-policy.json 2>/dev/null | jq -c "{state, title: .output.title}"
{"state":"succeeded","title":"Plan the agent launch with a rollback step"}
```

**An eval that expects a rejection** (the packaged scenario):

```text
$ multi-bot-agentic eval --event-log-dir demo-output/guide/eval | jq -c '.scenarios[] | select(.scenario_id == "guardrail_reject_then_replan") | {scenario_id, passed, guardrail_score, guardrail_failures: .details.guardrail_failures}'
{"scenario_id":"guardrail_reject_then_replan","passed":true,"guardrail_score":1.0,"guardrail_failures":[{"guardrail":"docs-only","stage":"tool_call","outcome":"rejected"}]}
```

## How it interacts with other features

- **Human approvals** ([HITL guide](HITL_INTERRUPTS_GUIDE.md)). `tool_call` guardrails run before the approval
  interrupt, so a human is never asked to approve a call the guardrails reject or block. If the approver edits the
  arguments, the edited call is checked again before it runs (an approval without edits is not checked twice). A
  rejection after approval feeds the refusal to the model; a block ends the run. Either way the interrupt stays
  approved (`approvals list --all`), and `approvals show --format json` reports `"executed": false`.
- **Output schemas** ([structured output guide](STRUCTURED_OUTPUT_GUIDE.md)). Correction rounds come first: an
  answer that fails the schema gets another round and is not checked by guardrails. A valid answer is checked before
  its `final_output` event is written; a block leaves no `final_output`, no validated output, and no `--output-file`.
- **Usage limits** ([usage limits guide](USAGE_LIMITS_GUIDE.md)). Guardrails do not call models and add no usage. A
  `reject_call` costs one extra model call (the re-plan), which usage limits count as usual.
- **Bots and handoffs** ([bot handoff guide](BOT_HANDOFF_GUIDE.md)). Guardrails apply to every bot; a check records
  the active bot in its context, and its span event sits on that bot's `invoke_agent` span. A bot's tool scope and
  a guardrail's `tools` filter are independent: the allowlist decides what may run, guardrails what it may carry.
  [Diagnose a skipped tool after handoff](BOT_HANDOFF_GUIDE.md#diagnose-a-skipped-tool-after-handoff)
  with three offline runs and their step-by-step histories.
- **MCP tools** ([MCP guide](MCP_TOOLS_GUIDE.md)). `tools` patterns such as `mcp__fetch__*` work like
  `--require-approval` patterns, and `tool_args` decodes the JSON arguments MCP tools receive. Start the same
  `--mcp-config` so the patterns match registered tools.
- **Resume** ([checkpoint resume guide](CHECKPOINT_RESUME_GUIDE.md)). A resume keeps the run's guardrails (see the
  [CLI reference](#cli-reference)). A rejected call closes its step with a checkpoint, so a resume continues after
  the refusal. A tripped run is finished: `resume` returns its recorded outcome (exit 6).
- **Fork** ([run fork guide](RUN_FORK_GUIDE.md)). Steps before a tripped step stay forkable, and so does step 0 of a
  run stopped at `input`: fork it with a cleaned `--goal` (and, if needed, different `--guardrails`). A fork's input
  check is written in one transaction with its starting checkpoint, and a resume of a fork that died before that
  checks its goal first.
- **Event compaction and replay determinism.** `guardrail_result` payloads hold no timestamps or random ids, so the
  same run with the same guardrails records the same checks.

## Safety and limitations

- **Pattern and keyword checks are not a security boundary.** `deny_patterns`, `pii`, and `secrets` catch common
  shapes; they miss obfuscated, encoded, or paraphrased content and can flag harmless text (a 10-digit number can look
  like a phone number). Keep the tool allowlist, sandboxed tools, approvals, and least-privilege credentials in place.
- **What is checked:** the goal, tool-call arguments, tool results, and the final answer. Intermediate model replies
  that are not a tool call or a final answer, handoff summaries, and observations a fork adds are not checked (the
  OpenAI Agents SDK makes the same split for handoffs).
- **Custom checks run in-process** and can do anything the CLI can; reference only code you trust. Their code is not
  part of the recorded digest: a resume with the same configuration but changed code applies the changed code.
- **The goal of a run blocked at `input` is still recorded** in its `run_created` event, as every goal is; only its
  use by providers and tools is prevented. A blocked tool result is withheld; content earlier events already recorded
  (for example a model output that requested the call) stays in the log.
- **Sequential, blocking evaluation.** Checks run before the step they guard, never in parallel with a model call,
  so a tripwire never wastes tokens but adds the checks' latency.

Roadmap (not in this release): model-based guardrails (a classifier model with pinned settings, run in parallel
with the main call like the OpenAI Agents SDK's parallel mode), `reask` for output guardrails (reuse the
output-schema correction rounds), `fix`/`filter` actions that redact instead of block, checks on handoff summaries
and intermediate replies, a `MULTIBOT_GUARDRAILS` environment variable, and recording a digest of custom check code.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `error: guardrails file ...: guardrail x: stages is required ...` (exit 2) | Every type except `tool_args` needs `stages` | Add `"stages": [...]`; the message names the guardrail and field |
| `error: guardrail docs-only: tools matches no registered tool: readonly_fil` | A typo, or an MCP tool without `--mcp-config` | Fix the pattern or start the MCP servers |
| `error: ... unknown field(s) kind for type pii` | Misspelled option (`kind` instead of `kinds`) | Use the field names in the [configuration reference](#configuration-reference) |
| `error: cannot resume run r: the guardrails given differ from the ones run r recorded ...` | `resume --guardrails` with a different file | Resume with the same file, or without the flag; fork to change guardrails |
| `error: cannot resume run r: ... is a custom guardrail ...; pass the same guardrails again` | The run recorded a `custom` guardrail | `resume --guardrails <the same file>` |
| `error: cannot resume run r: run r started without guardrails ...` | A resume never adds guardrails | `fork --at-step N --guardrails FILE` |
| A guardrail with `action: warn` blocked the run | It failed closed: it raised, returned no valid verdict, or (`deny_patterns`) the text is longer than 65,536 characters | See `error` in its check: `replay --event-type guardrail_result --format json`; an exception is recorded by type, so re-run the check locally |
| `... pattern 1 uses more than one unbounded repetition ...` | Overlapping repetitions backtrack polynomially | Keep one `*`/`+`/`{n,}` per pattern, or split it into several patterns |
| A `tool_args` guardrail rejects every call | It found no argument to check (`the call has no ... argument to check`) or the values are not paths/URLs | Set `arguments` to the argument names the tool uses |
| Exit code 6 in CI | A tripwire stopped the run | `replay --run-id <id> --event-type guardrail_result --format text`, then fix the input or the guardrail |

## FAQ

**Why do passes produce events?** The record shows that a check ran and what it saw, which an audit needs as much as
the failures. A pass is compact (`{"guardrail": name, "passed": true}`), and a stage with no applicable guardrail
records nothing.

**Why not stop at the first failure?** Running every applicable guardrail makes the record complete and the outcome
independent of the order of non-blocking guardrails; the most severe failure still decides.

**Can a guardrail rewrite content (redact instead of block)?** Not yet: the actions are `block`, `reject_call`, and
`warn`. Use the `redact` tool or `ObservationRedactor` explicitly, or block and fork with a cleaned goal.

**Is `reject_call` available for tool results or the output?** No. A rejected result would leave the model with no
observation of what happened; block it, or warn. For outputs, `--output-schema` correction rounds are the retry
mechanism.

**Do guardrails slow runs down?** The built-ins are linear in the text, run in-process, and make no network calls.
Custom checks cost what they do.

**Where do guardrails fit next to `--require-approval`?** Guardrails are automatic, deterministic policy; approvals
are a human's judgment. Guardrails run first, so humans only see calls that passed them.

## How the demo was recorded

The GIF shows a real CLI session with the fake provider. The commands were run in order from the repository root on
a fresh `demo-output/guardrails.sqlite`, and their output was captured verbatim (stderr included) into
[`assets/demo/guardrails.txt`](../../assets/demo/guardrails.txt):

```bash
jq -c ".guardrails[] | {name, type, stages, action}" examples/guardrails/guardrails.json
MULTIBOT_FAKE_TOOL=readonly_file multi-bot-agentic run --goal "../.env" --provider fake --event-log demo-output/guardrails.sqlite --run-id recover --guardrails examples/guardrails/guardrails.json | jq -c "{state, answer}"
multi-bot-agentic replay --event-log demo-output/guardrails.sqlite --run-id recover --event-type guardrail_result --format text
multi-bot-agentic run --goal "Plan the launch and send the plan to ops@example.com" --provider fake --event-log demo-output/guardrails.sqlite --run-id leak --guardrails examples/guardrails/guardrails.json --output-schema examples/structured-output/launch-plan.schema.json --output-file demo-output/plan.json | jq -c "{state, guardrail: .guardrail.guardrail, stage: .guardrail.stage}"; echo "exit code ${PIPESTATUS[0]}"
multi-bot-agentic replay --event-log demo-output/guardrails.sqlite --run-id leak --format text | tail -5
ls demo-output/plan.json 2>&1; multi-bot-agentic report --event-log demo-output/guardrails.sqlite | jq -c ".runs[] | {run_id, final_state, outcomes: .guardrails.outcomes}"
```

The transcript was rendered with [`scripts/render_terminal_gif.py`](../../scripts/render_terminal_gif.py), the
renderer of the [usage limits demo](USAGE_LIMITS_GUIDE.md#how-the-demo-was-recorded): stdlib-only pixel frames
stitched by `ffmpeg`, with `$ ` lines typed and `note:` lines drawn in the muted color:

```bash
python scripts/render_terminal_gif.py assets/demo/guardrails.txt assets/demo/guardrails.gif \
  --rows 32 --title "multi-bot-agentic: guardrails with tripwires on input, tool calls, tool results, and output"
```

The other outputs in this guide come from a second session (`demo-output/guide/runs.sqlite`).

## Related

- [Safety](../SAFETY.md): every runtime control, and where guardrails fit.
- [Architecture](../ARCHITECTURE.md): the run state machine and events.
- [HITL Interrupts Guide](HITL_INTERRUPTS_GUIDE.md): human approvals, which guardrails run before.
- [Structured Output Guide](STRUCTURED_OUTPUT_GUIDE.md): output schemas, checked before output guardrails.
- [Usage Limits Guide](USAGE_LIMITS_GUIDE.md): the other run-level budget.
- [Run Fork Guide](RUN_FORK_GUIDE.md): continue from the step before a tripwire.
- [Eval Harness Guide](EVAL_HARNESS_GUIDE.md): fixtures with `expected_guardrails`.
