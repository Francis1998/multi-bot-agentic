# Long-Term Memory Guide: namespaced memory across runs, with provenance and deterministic replay

Bots can now remember facts between runs. `--memory-db PATH` opens a SQLite memory store that every run, bot, and
human shares. Bots use four tools, `memory_search`, `memory_get`, `memory_put`, and `memory_delete`, which are
subject to `allowed_tools`, `require_approval`, and a namespace scope like every other tool. Every item records its
provenance (the run, step, bot, and event that wrote it, or the human behind a CLI write) and keeps a version
history. Items can expire. Search is keyword search (SQLite FTS5 with BM25 ranking) with deterministic tie-breaks.
Every memory read is recorded in the event log, so `replay` shows what a run recalled and a `fork` reuses the
recorded reads instead of querying a store that has changed since. The `memory` command lets humans list, search,
show, edit, export, import, and prune the store.

![Long-term memory demo: seed memories are imported, run 1 stores a user preference, run 2 recalls it, memory search shows its provenance, replay shows the recorded read, a human changes the memory, a fork of run 2 reuses the recorded read and gives the same answer, and memory show lists the version history](../../assets/demo/long-term-memory.gif)

## Contents

- [Why](#why)
- [Prerequisites](#prerequisites)
- [Quickstart](#quickstart)
- [How it works](#how-it-works)
- [Tool reference](#tool-reference)
- [CLI reference](#cli-reference)
- [Configuration](#configuration)
- [Event reference](#event-reference)
- [Python API](#python-api)
- [Worked examples](#worked-examples)
- [How it interacts with other features](#how-it-interacts-with-other-features)
- [Safety and limitations](#safety-and-limitations)
- [Troubleshooting](#troubleshooting)
- [FAQ](#faq)
- [How the demo was recorded](#how-the-demo-was-recorded)
- [Related](#related)

## Why

The runtime already had a per-run [shared blackboard](../../src/multi_bot_agentic/blackboard.py) and an event log that
can resume and fork runs, but a bot could not remember anything from one run to the next: no memory store, no
memory tools, and no CLI to manage either. Popular agent frameworks treat long-term memory as a core feature:

| Project | What it offers | What this repository lacked |
| --- | --- | --- |
| [LangGraph stores](https://docs.langchain.com/oss/python/langgraph/stores) | A `BaseStore` with namespaced items (`put`, `get`, `search`, `delete`), `created_at`/`updated_at`, TTLs, and SQLite/Postgres backends, used for cross-thread memory | Nothing survived a run except its own event log |
| [Letta archival memory](https://docs.letta.com/) | `archival_memory_insert` and `archival_memory_search` tools the agent calls itself, plus a REST API for humans to list, create, and delete passages | No memory tools for bots, no API for humans |
| [Mem0](https://github.com/mem0ai/mem0) | `add`, `search`, `get`, `update`, `delete`, and `history` (every change with the old and new text), scoped by user, agent, and run | No versions and no history of what a bot remembered |
| [CrewAI memory](https://docs.crewai.com/concepts/memory) | A unified `Memory` with scopes per agent (`/agent/researcher`), `remember`/`recall`/`forget`, and `crewai reset-memories` | No per-bot scoping, no way to forget |
| [OpenAI Agents SDK sessions](https://openai.github.io/openai-agents-python/sessions/) | `SQLiteSession`: conversation history that the next run with the same session id continues | Every run started from its goal alone |

What this repository adds on top of them, because its runs are durable, auditable, and replayable:

- **Every read is recorded.** A `memory_read` event holds the request and the exact hits, so `replay` shows what a
  run recalled, and a time-travel `fork` reuses those hits instead of querying a store that changed in the meantime.
  The fork sees the memories its source saw.
- **Provenance points at the event log.** An item records the run, step, bot, and `action_requested` event that wrote
  it, so `memory show` leads straight to the decision (and its rationale) behind a memory.
- **Scopes are safety controls, not conventions.** Namespace scopes with `{bot}` and `{run}` placeholders are
  enforced on every call; an out-of-scope read or write is refused and recorded, and the tools still obey the tool
  allowlist, bot scopes, and human-approval gates.
- **Redaction before storage.** Emails, phone numbers, SSN-like numbers, and API tokens are scrubbed from every write
  with the same redactor the event log uses, and keys or namespaces that look like such data are refused.

Deliberately left out (see [Limitations and roadmap](#limitations-and-roadmap)): embeddings and semantic search, LLM
extraction of facts from conversations (Mem0's and CrewAI's `add`/`remember` pipelines), and automatic recall
before every model call.

## Prerequisites

- Python 3.10+ and the package installed: `python -m pip install -e ".[dev]"`. Memory needs no other dependency:
  it uses the standard library's `sqlite3`.
- SQLite with FTS5 for BM25 ranking. Python builds from python.org, Homebrew, and the GitHub Actions images include
  it; without FTS5 the store falls back to whole-word `LIKE` matching (`memory list` prints `search: like`).
- Nothing else for the offline quickstart: the fake provider calls the tool named by `MULTIBOT_FAKE_TOOL` with the
  goal as its argument and answers from the memory result.
- For real models (GPT-6.2 Sol or Astra, Claude Opus 5.5, Gemini 4 Neon, Kimi K3.1 Pro, ...), the memory tools are
  advertised in the tool catalog of every model request, so the model decides when to search or store. See
  [Configuration](../CONFIGURATION.md).

## Quickstart

```bash
# 1. Seed the store with team notes (optional)
multi-bot-agentic memory import examples/memory/team-notes.jsonl --memory-db data/memory.sqlite --by me

# 2. Run 1 stores a preference (the fake provider calls memory_put with the goal)
MULTIBOT_FAKE_TOOL=memory_put multi-bot-agentic run --provider fake --event-log data/runs.sqlite \
  --memory-db data/memory.sqlite --run-id run-1 \
  --goal "Remember: the user prefers concise answers as Markdown tables"

# 3. Run 2 recalls it (memory_search with the goal as the query)
MULTIBOT_FAKE_TOOL=memory_search multi-bot-agentic run --provider fake --event-log data/runs.sqlite \
  --memory-db data/memory.sqlite --run-id run-2 --goal "How does the user like answers formatted?"

# 4. Inspect the store: a search with provenance, then every live memory
multi-bot-agentic memory search "markdown tables" --memory-db data/memory.sqlite
multi-bot-agentic memory list --memory-db data/memory.sqlite

# 5. What run 2 recalled, as recorded in the event log
multi-bot-agentic replay --event-log data/runs.sqlite --run-id run-2 --event-type memory_read --format text

# 6. Change the memory, then fork run 2 from the start: the fork reuses the recorded read
multi-bot-agentic memory put --memory-db data/memory.sqlite --key <key from step 4> --text "The user now prefers long prose"
MULTIBOT_FAKE_TOOL=memory_search multi-bot-agentic fork --event-log data/runs.sqlite --run-id run-2 --at-step 0 \
  --new-run-id run-2-fork --provider fake --memory-db data/memory.sqlite
```

Set `MULTIBOT_MEMORY_DB=data/memory.sqlite` to turn memory on for every `run`, `resume`, `fork`, and `memory`
command without repeating `--memory-db`.

## How it works

```mermaid
flowchart LR
    M[Model] -- "TOOL:memory_search:..." --> D[Decision engine]
    D -- allowlist, approval gate --> R[Runner]
    R -- "scope check (namespace, bot, run)" --> T[Memory toolkit]
    T -- "live read or write" --> S[(Memory store<br/>memory.sqlite)]
    T -. "fork: recorded read" .-> L
    R -- "memory_read / memory_write<br/>+ action_result (one transaction)" --> L[(Event log<br/>runs.sqlite)]
    H[Human] -- "memory list/search/show/put/delete/<br/>export/import/prune" --> S
```

**Items and namespaces.** An item is a text (up to 2,000 characters) with JSON metadata, stored under a key in a
namespace. A namespace is a path of 1 to 8 `/`-separated segments of letters, digits, `_`, `.`, and `-`, such as
`users/alice/preferences` (like LangGraph's tuple namespaces). A key is 1 to 128 letters, digits, `_`, `.`, `:`, and
`-`; a write without a key gets `m-` and 12 hex digits of the text's SHA-256, so storing the same text twice hits the
same key. Searches and lists cover a namespace and everything below it.

**Versions and history.** The first write of a key is version 1; every changed write and every delete adds one. A
write with the same text and metadata as the current version adds nothing (status `unchanged`), so re-running a step
(a resume after a crash, a fork re-executing a write) is harmless. Each version is kept in the key's history (Mem0
style) with its text, metadata, expiry, time, and provenance; `memory show` prints it. A key deleted and written again
continues its version numbers.

**Provenance.** Every version records who wrote it: `source` (`run` for a bot's tool call, `cli` for `memory put` and
`memory delete`, `import`, or `api` for direct Python use), and for a run its `run_id`, `step` (1-based, as `history`
counts), `bot`, and `event_seq`, the sequence number of the call's `action_requested` event in that run; for a human
write, `by` (`--by`, default the OS user).

**Expiry.** `ttl_seconds` on a write (or `--memory-ttl-seconds` for every bot write that sets none) sets `expires_at`,
counted from when the write holds the store's write lock, so a write that waited for another one keeps its full TTL.
Expired items are invisible to search, get, and list at once; `memory prune` erases them together with their history,
and also erases every history entry whose own expiry has passed (so the text of a key that was deleted or rewritten
does not outlive its TTL). An expired item that is written again or deleted before a prune is erased the same way
first, so writing it again starts a new history at version 1 and deleting it finds nothing. An update without a TTL
keeps the key's expiry; writing an unchanged item with a TTL refreshes the expiry of the item and of its current
version. `memory import` sets each record's `expires_at` exactly (`null` clears an expiry) and refuses expiries beyond
the 10-year TTL limit.

**Search.** The query is split into words, common English stopwords are dropped (unless nothing else is left), and an
item matches when its key or text contains any of the words. With FTS5 the items are ranked by BM25 with Porter
stemming (`prefers` matches `preferred`), and the reported `score` is the negated BM25 value (higher is better). Without
FTS5 the fallback ranks by the number of matched words, then their occurrences, matching whole words and simple plurals.
Ties go to the most recently updated item, then the namespace and key, so the same store always returns the same order.
Namespace prefixes match case-sensitively, exactly like the scope checks (`agents/writer` never covers
`agents/Writer`).

**Scopes.** A run's memory scope has a default namespace (`--memory-namespace`, default `default`), read patterns
(`--memory-read`, default `*`), and write patterns (`--memory-write`, default `*`). Patterns are namespaces or `fnmatch`
globs, and a pattern also covers the namespaces below it. `{bot}` expands to the active bot (`default` without bots) and
`{run}` to the run id, verbatim, so `--memory-write 'agents/{bot}'` gives each bot its own writable namespace and
`--memory-namespace 'runs/{run}'` gives each run a scratch namespace. A namespace segment holds at most one
placeholder (`agents/{bot}/{run}`, not `agents/{bot}-{run}`, which would give bot `writer-a` in run `x` and bot
`writer` in run `a-x` the same namespace). An id that is not a safe namespace segment
(1-64 letters, digits, `_`, `.`, `-`, nothing that looks like personal data, and not starting with `x--`), such as
`nightly-20261206-0001` or `1733500000` (both look like phone numbers), expands to `x--` and 24 letters derived from
its SHA-256 instead: stable, valid, and never equal to another id's namespace. Runs without a bot share `{bot}` =
`default` with a bot named `default`. A read of a namespace outside the read scope, or a
write or delete outside the write scope, is refused (`ok: false`, status `refused`) and recorded; nothing is read or
written.

**Recording.** Each memory tool call appends a `memory_read` or `memory_write` event and the call's `action_result` in
one transaction. A read records its request (namespace, query or key, limit), a `request_key` digest of it, and the full
hits (text, metadata, version, timestamps, provenance, score, and rank); a write records the stored (redacted) text,
version, expiry, and what redaction replaced.

**Determinism.** `replay` and `report` read the recorded events and never touch the store. A `fork` reuses the reads
its source run recorded after the fork point: when the fork repeats a read (same tool and arguments, matched in order)
it gets the recorded hits, `source: "recorded"` with `recorded_from` naming the source run and event, and the model
sees exactly the text the source saw. Reads the source never made, and reads of a namespace the fork itself changed
(read-your-writes: any successful write, an `unchanged` one too, or any delete), query the live store
(`source: "live"`).
A read that failed in the source's store (`status: "error"`) is replayed as the same failure, since the source's
decisions followed it; refused and invalid reads are decided again by the fork's own scope and validation, and a
recorded search is reused only when the fork's store accepts the same request (its result limit, say). A read a
guardrail withheld in the source recorded no result: the fork reads the live store, its own guardrails check the
result, and the event names the withheld read in `withheld_in_source` (see
[Limitations and roadmap](#limitations-and-roadmap)). Steps before the fork point are not re-executed at all:
their reads are inherited with the copied events. `resume` continues a run against the live store and records its
reads like any run.

## Tool reference

Models call the tools with `TOOL:<name>:<payload>`. The payload is a JSON object of arguments, or plain text for the
one required argument (`query`, `key`, or `text`). Unknown arguments and wrong types are refused (status `invalid`);
in direct Python calls (`MemoryToolkit.call`), `{"text": ...}` with a string is read as such a payload, and any
other value keeps its type (so `{"text": 5}` is refused). The
tool catalog sent to the model lists the arguments below.

| Tool | Arguments | Result the model sees |
| --- | --- | --- |
| `memory_search` | `query` (required): words to look for; `namespace`: namespace to search with its descendants (default: the run's memory namespace); `limit`: 1 to 20 hits (default 5) | `memory_search: 2 memories in default for "...":` and one `- [<namespace>#<key> v<version> score=<score>] <text>` line per hit, or `memory_search: no memories in <namespace> match "..."` |
| `memory_get` | `key` (required); `namespace` | `memory_get <namespace>#<key>:` and one `- [...]` line, or `... no such memory.` |
| `memory_put` | `text` (required): the fact, up to 2,000 characters after redaction; `key` (default: derived from the text); `namespace`; `metadata`: JSON object up to 2,048 bytes; `ttl_seconds`: 1 second to 10 years (default: `--memory-ttl-seconds` or never) | `Stored memory <namespace>#<key> (version <n>, created|updated|unchanged).`, plus `Redacted <n> value(s): <categories>.` and `Expires at <time>.` when they apply |
| `memory_delete` | `key` (required); `namespace` | `Deleted memory <namespace>#<key> (version <n>).` or `No memory <namespace>#<key> to delete.` (both `ok`) |

A failed call returns `ok: false` with `<tool> <status>: <reason>`, for example
`memory_put refused: namespace default is outside the write scope (archive)`. Statuses: reads are `ok`, writes are
`created`, `updated`, `unchanged`, `deleted`, or `missing`; any call can be `refused` (scope), `invalid` (arguments or a
limit), or `error` (the store could not be read or written). A namespace holds at most 1,000 live items; a write of a
new key beyond that is `invalid` until items are deleted or pruned.

## CLI reference

### Memory flags of `run`, `resume`, and `fork`

| Flag | Environment variable | Default | Meaning |
| --- | --- | --- | --- |
| `--memory-db PATH` | `MULTIBOT_MEMORY_DB` | off | Memory store file; turns on the four tools (registered, allowlisted, and advertised to the model). It may not be the event log |
| `--memory-namespace NS` | `MULTIBOT_MEMORY_NAMESPACE` | `default` | Namespace of calls that name none; may use `{bot}` and `{run}` |
| `--memory-read NS[,NS]` | `MULTIBOT_MEMORY_READ` | `*` | Namespaces or patterns bots may read (repeatable, comma-separated) |
| `--memory-write NS[,NS]` | `MULTIBOT_MEMORY_WRITE` | `*` | Namespaces or patterns bots may write and delete |
| `--memory-ttl-seconds N` | `MULTIBOT_MEMORY_TTL_SECONDS` | never | Expiry of bot writes that set no `ttl_seconds` |

A flag replaces its environment variable. A scope flag without a store, a store that is the event log or one of its
SQLite files (compared by path before the event log is opened, so neither file is touched, also by `resume` of a
finished run and by `fork --dry-run`), a store path that cannot be created, an `--output-file` that is the store or
one of its files, an unknown placeholder, two placeholders in one namespace segment, a malformed pattern, or
a non-blank `MULTIBOT_MEMORY_READ`/`MULTIBOT_MEMORY_WRITE` that names no pattern (such as `,`) is an error (exit 2)
before anything runs. The run records the store and the
effective scope in its `run_created` event (a fork in its `run_forked` event). `resume` and `fork` use the memory
settings they are given, not the recorded ones, like `--mcp-config`: pass the same flags (or set the variables) to
continue with the same memory. Every memory event records the store and scope it ran with (`config`), and `report`
lists settings that differ from the run's recorded ones under `configs_used`.

### `memory` commands

Every command takes `--memory-db PATH` (default `MULTIBOT_MEMORY_DB`). Only `put` and `import` create a missing store;
the others report `error: memory store not found` (exit 2). A SQLite file that holds other tables (an event log, say)
is refused as `not a memory store` and left untouched. `--namespace` defaults to all namespaces for `list`,
`search`, and `export`, and to `MULTIBOT_MEMORY_NAMESPACE` or `default` for `show`, `put`, and `delete`.

| Command | What it does | Output |
| --- | --- | --- |
| `memory list [--namespace NS] [--limit N] [--include-expired] [--format text\|json]` | Lists live items ordered by namespace and key | One line per item; a count and the search mode on stderr |
| `memory search QUERY [--namespace NS] [--limit N] [--format text\|json]` | Keyword search, ranked as described above (`--limit` 1-20, default 5) | Ranked hits with score and provenance |
| `memory show KEY [--namespace NS] [--format text\|json]` | One item (also an expired one) with its provenance and full history; a deleted key shows its history | Item and history |
| `memory put --text TEXT [--key K] [--namespace NS] [--metadata JSON] [--ttl-seconds N] [--by WHO]` | Writes like `memory_put`, recorded as `source: cli` | JSON: `status`, `item`, `redactions` |
| `memory delete KEY [--namespace NS] [--purge] [--by WHO]` | Deletes the key (recorded in its history); `--purge` also erases its history | JSON (with `wal_cleared` for a purge, see [Safety and limitations](#safety-and-limitations)); exit 2 when there was nothing to delete |
| `memory export [--namespace NS] [--output PATH]` | Live items as JSON Lines (with versions, timestamps, and provenance); `--output` may not be the store or its SQLite files | JSONL on stdout or in the file |
| `memory import PATH\|- [--by WHO]` | Writes exported records with `put`'s rules; every record is checked first and the import is one transaction (all or nothing); expired records are skipped | JSON counts: `created`, `updated`, `unchanged`, `skipped_expired`, `redactions` |
| `memory prune [--dry-run]` | Erases expired items with their history, and history entries whose own expiry passed | JSON: the pruned `namespace#key` list, `history_entries`, and `wal_cleared` |

Exit codes: 0 on success, 2 for invalid input, a missing store, key, or nothing to delete, a file that is not a
memory store, or a store or `--output` path that cannot be created or written.

`replay --format text` summarizes memory events, `report` adds a `memory` entry to runs that used memory, and
`trace` marks memory tool calls (see [How it interacts with other features](#how-it-interacts-with-other-features)).

## Configuration

| Variable | Used by | Meaning |
| --- | --- | --- |
| `MULTIBOT_MEMORY_DB` | `run`, `resume`, `fork`, `memory` | Memory store path (memory is off when unset) |
| `MULTIBOT_MEMORY_NAMESPACE` | `run`, `resume`, `fork`, `memory show/put/delete` | Default namespace (`default`) |
| `MULTIBOT_MEMORY_READ` | `run`, `resume`, `fork` | Comma-separated read patterns (`*`) |
| `MULTIBOT_MEMORY_WRITE` | `run`, `resume`, `fork` | Comma-separated write patterns (`*`) |
| `MULTIBOT_MEMORY_TTL_SECONDS` | `run`, `resume`, `fork` | Default expiry of bot writes (never) |
| `MULTIBOT_FAKE_TOOL` | fake provider | Set to `memory_put` or `memory_search` to demo memory offline |

The size limits (2,000 text characters, 2,048 metadata bytes, 1,000 live items per namespace, 20 results, 10-year TTL)
are `MemoryLimits` fields in the Python API.

## Event reference

`memory_read` (state `acting`), written right before the call's `action_result`:

```json
{
  "tool": "memory_search", "op": "search", "bot": null, "step": 2, "namespace": "default",
  "config": {"store": "demo-output/memory.sqlite", "search": "fts5", "namespace": "default", "read": ["*"],
             "write": ["*"], "ttl_seconds": null},
  "request": {"namespace": "default", "query": "How does the user like answers formatted?", "limit": 5},
  "request_key": "929e6b570f8bb057", "status": "ok", "source": "live", "search": "fts5",
  "hits": [{"namespace": "default", "key": "m-29ea8582ab0c", "text": "Remember: the user prefers ...", "metadata": {},
            "version": 1, "created_at": "...", "updated_at": "...", "expires_at": null,
            "provenance": {"source": "run", "run_id": "run-1", "step": 2, "event_seq": 17},
            "score": 1.679, "rank": 1}]
}
```

A reused read in a fork has `"source": "recorded"` and `"recorded_from": {"run_id": "run-2", "seq": 18}`, with the
recorded `hits` and `search` mode. A fork's live read in place of a read a guardrail withheld in its source adds
`"withheld_in_source": {"run_id": "run-2", "seq": 18, "guardrail": "no-secrets"}`. `memory_write`:

```json
{
  "tool": "memory_put", "op": "put", "bot": null, "step": 2, "namespace": "default", "status": "created",
  "key": "m-29ea8582ab0c", "version": 1, "text": "Remember: the user prefers ...", "metadata": {},
  "expires_at": null, "redactions": {"count": 0, "categories": []}
}
```

Every memory event carries the same `config` (store, search mode, and scope of the call). A delete records `status`
(`deleted` or `missing`), `key`, and `version`. A refused, invalid, or failed call records `status` and `error`
instead of hits or an item; a read that failed in the store also records its `request` and `request_key`. The call's `action_result` metadata carries a compact summary, for
example `{"memory": {"op": "search", "namespace": "default", "status": "ok", "source": "live", "hits": 1}}`, which
`trace` reads.

## Python API

```python
from pathlib import Path

from multi_bot_agentic.event_log import SQLiteEventLog
from multi_bot_agentic.llm.fake import FakeLLMAdapter
from multi_bot_agentic.memory import MemoryScope, MemoryStore, MemoryToolkit, Provenance
from multi_bot_agentic.runner import AgentRunner, build_default_tools
from multi_bot_agentic.safety import SafetyPolicy

store = MemoryStore(Path("data/memory.sqlite"))  # use_fts=False forces the LIKE fallback; clock= for tests
store.put("users/alice", "format", "Prefers Markdown tables", provenance=Provenance("api", by="onboarding"))
toolkit = MemoryToolkit(store, MemoryScope(namespace="users/alice", read=("users/alice",), write=("users/alice",)))
runner = AgentRunner(
    provider=FakeLLMAdapter(tool_name="memory_search"),
    event_log=SQLiteEventLog(Path("data/runs.sqlite")),
    tools=build_default_tools(root=Path.cwd()),
    safety_policy=toolkit.allow(SafetyPolicy(max_steps=6)),  # the memory tools obey the allowlist: allow them
    memory=toolkit,  # registers the tools, advertises them, and records the store and scope in the run
)
print(runner.run("How should answers for Alice be formatted?").answer)
# recalled from memory: Prefers Markdown tables

for hit in store.search("users", "markdown tables", limit=3):
    print(hit.rank, hit.score, hit.item.key, hit.item.provenance.to_dict())
print([entry.to_dict() for entry in store.history("users/alice", "format")])
```

`MemoryStore` also has `get`, `list_items`, `delete(purge=...)`, `prune(dry_run=...)`, `export_items`, and
`import_items`; invalid input raises `MemoryStoreError` (a `ValueError`) and writes nothing. `MemoryToolkit.call(tool,
arguments, MemoryCallContext(...), recorded=RecordedReads(...))` runs one tool call outside the runner and returns the
tool result with the event payload that records it.

## Worked examples

All outputs below are real, from the commands in the demo (fake provider, FTS5 store, run from the repository root).

### 1. Run 1 stores a preference, run 2 recalls it

```text
$ MULTIBOT_FAKE_TOOL=memory_put multi-bot-agentic run --goal "Remember: the user prefers concise answers as Markdown tables" --provider fake --event-log demo-output/runs.sqlite --memory-db demo-output/memory.sqlite --run-id run-1 | jq -c "{state, answer}"
{"state":"succeeded","answer":"Stored memory default#m-29ea8582ab0c (version 1, created)."}
$ MULTIBOT_FAKE_TOOL=memory_search multi-bot-agentic run --goal "How does the user like answers formatted?" --provider fake --event-log demo-output/runs.sqlite --memory-db demo-output/memory.sqlite --run-id run-2 | jq -c "{state, answer}"
{"state":"succeeded","answer":"recalled from memory: Remember: the user prefers concise answers as Markdown tables"}
```

### 2. Search with provenance, and the recorded read

```text
$ multi-bot-agentic memory search "markdown tables" --memory-db demo-output/memory.sqlite
1. default#m-29ea8582ab0c v1 score=1.679  Remember: the user prefers concise answers as Markdown tables
   written by run run-1 step 2 (event 17) at 2026-12-07T01:21:17
$ multi-bot-agentic replay --event-log demo-output/runs.sqlite --run-id run-1 --event-type memory_write --format text
018 acting     memory_write op=put ns=default status=created key=m-29ea8582ab0c version=1
$ multi-bot-agentic replay --event-log demo-output/runs.sqlite --run-id run-2 --event-type memory_read --format text
018 acting     memory_read op=search ns=default status=ok hits=1 source=live
```

`event 17` is the `action_requested` event of run 1's `memory_put` call: `replay --run-id run-1` shows the decision
and rationale right before it.

### 3. A fork reuses the recorded read after the memory changed

```text
$ multi-bot-agentic memory put --memory-db demo-output/memory.sqlite --key m-29ea8582ab0c --text "The user now prefers long prose" --by ops | jq -c "{status, version: .item.version}"
{"status":"updated","version":2}
$ MULTIBOT_FAKE_TOOL=memory_search multi-bot-agentic fork --event-log demo-output/runs.sqlite --run-id run-2 --at-step 0 --new-run-id run-2-fork --provider fake --memory-db demo-output/memory.sqlite | jq -c "{state, answer}"
note: forked run run-2 after step 0 into run-2-fork (1 event inherited)
{"state":"succeeded","answer":"recalled from memory: Remember: the user prefers concise answers as Markdown tables"}
$ multi-bot-agentic replay --event-log demo-output/runs.sqlite --run-id run-2-fork --event-type memory_read --format text
020 acting     memory_read op=search ns=default status=ok hits=1 source=recorded from=run-2#18
$ multi-bot-agentic report --event-log demo-output/runs.sqlite --run-id run-2-fork | jq -c ".runs[0].memory"
{"config":{"namespace":"default","read":["*"],"search":"fts5","store":"demo-output/memory.sqlite","ttl_seconds":null,"write":["*"]},"reads":1,"recorded_reads":1,"hits":1,"writes":0,"deletes":0,"refused":0,"failed":0,"namespaces":["default"]}
```

A new `run` with the same goal would recall the updated text instead: only the fork pins its reads.

### 4. History of a memory

```text
$ multi-bot-agentic memory show m-29ea8582ab0c --memory-db demo-output/memory.sqlite
default#m-29ea8582ab0c v2
  text: The user now prefers long prose
  created: 2026-12-07T01:21:17.405018+00:00  updated: 2026-12-07T01:21:17.742490+00:00  expires: never
  written by: ops via cli
  history:
    put v1 2026-12-07T01:21:17 by run run-1 step 2 (event 17): Remember: the user prefers concise answers as Markdown tables
    put v2 2026-12-07T01:21:17 by ops via cli: The user now prefers long prose
```

### 5. A per-run scratch namespace that expires, and a refused write

```text
$ MULTIBOT_FAKE_TOOL=memory_put multi-bot-agentic run --goal "Draft: the release notes need a migration section" --provider fake --event-log demo-output/runs.sqlite --memory-db demo-output/memory.sqlite --run-id nightly-7 --memory-namespace 'runs/{run}' --memory-write 'runs/{run}' --memory-ttl-seconds 86400 | jq -c "{state, answer}"
{"state":"succeeded","answer":"Stored memory runs/nightly-7#m-3499598543f1 (version 1, created). Expires at 2026-12-08T01:21:58.285116+00:00."}
$ MULTIBOT_FAKE_TOOL=memory_put multi-bot-agentic run --goal "Remember: deploy on Fridays" --provider fake --event-log demo-output/runs.sqlite --memory-db demo-output/memory.sqlite --run-id locked --memory-write archive | jq -c "{state, answer}"
{"state":"succeeded","answer":"memory_put refused: namespace default is outside the write scope (archive)"}
$ multi-bot-agentic replay --event-log demo-output/runs.sqlite --run-id locked --event-type memory_write --format text
018 acting     memory_write op=put ns=default status=refused
```

### 6. The fork's trace

```text
$ multi-bot-agentic trace --event-log demo-output/runs.sqlite --run-id run-2-fork --format mermaid
sequenceDiagram
    autonumber
    participant O as Orchestrator
    participant A1 as LLM fake
    participant T1 as memory_search
    Note over O: run run-2-fork (provider fake)
    Note over O: forked from run-2 after step 0
    O->>A1: call_llm (observe.no-model-output)
    A1-->>O: TOOL memory_search
    Note over A1: usage: 142 in / 15 out tokens, $0
    O->>T1: call_tool (model.requested-tool)
    T1-->>O: ok (search: 1 hit, recorded)
    O->>A1: call_llm (tool.result-needs-synthesis)
    A1-->>O: DONE
    Note over A1: usage: 210 in / 23 out tokens, $0
    Note over O: finish (model.done-or-budget)
    Note over O: succeeded after 4 steps
```

## How it interacts with other features

- **Tool allowlist and bots.** `--memory-db` registers and allowlists the four tools for the run, like `--mcp-config`
  does for MCP tools. A bot's `allowed_tools` must name them, so a bot without memory tools cannot read or write
  memory; a handoff switches both the tool scope and the `{bot}` in the memory scope. In the Python API, allow them
  with `MemoryToolkit.allow(policy)`.
- **Human approval.** `--require-approval memory_put` (or `'memory_*'`) pauses before a write (or any memory call);
  `approve --args '{"text": "..."}'` can edit what gets stored, and the provenance points at the resumed call's
  `action_requested` event.
- **Guardrails.** With `--guardrails`, memory tool calls and their results pass the `tool_call` and `tool_result`
  guardrails like every tool ([Guardrails guide](GUARDRAILS_GUIDE.md)). The `tool_result` check covers everything the
  memory event records, not only the text the model sees: each hit's metadata and provenance, and a write's stored
  text and metadata. When a tripwire blocks a memory result, its content (hits, stored text and metadata, or a failed
  call's error) is withheld from both the `action_result` and the `memory_read`/`memory_write` event (which keep only
  the digest and size), so the blocked text never reaches the event log.
- **Usage limits.** Memory calls are tool calls and cost no tokens, but the tool catalog adds the four tool
  descriptions to every model request, and recalled memories become model input on the next call.
- **Resume.** A resumed run reads the live store. A write that ran before a crash but was not recorded is written
  again on resume and comes back `unchanged`.
- **Forks.** See [How it works](#how-it-works): recorded reads are reused, own writes are live, and the fork's scope
  and allowlist are checked on every call (a fork with a narrower scope gets `refused`, not the recorded hits).
  `fork --dry-run` reads the event log only and never opens the store.
- **Replay, report, history.** `replay` lists `memory_read`/`memory_write` events (`--event-type memory_read`), `report`
  adds a `memory` entry with the recorded configuration and counts, and `history` shows memory tool calls like other
  tool calls.
- **Trace export.** Memory tool spans get `multi_bot_agentic.memory.operation`, `.status`, `.source`, `.hits`, and
  `.version`; `.namespace` and `.key` only with `--include-content`. A failed memory call has `error.type`
  `memory_refused`, `memory_invalid`, or `memory_error`, and Mermaid replies read `ok (search: 1 hit, live)`.
- **The blackboard.** [`SharedBlackboard`](../../src/multi_bot_agentic/blackboard.py) stays the in-process, per-run
  scratchpad; long-term memory is the durable, cross-run store.

## Safety and limitations

**What is stored.** The text and metadata a bot (or human) writes, after redaction, with timestamps, expiry, version,
and provenance (run id, step, bot, event sequence number, or the `--by` name). Every version stays in the key's history
until it is purged or expires and is pruned. Searches are not stored in the memory store; they are recorded in the
event log of the run that made them.

**Redaction.** Every write passes through the
[observation redactor](OBSERVATION_REDACTOR_GUIDE.md): emails become `[EMAIL]`, phone numbers `[PHONE]`, SSN-like
numbers `[SSN]`, and `Bearer`/`sk-` tokens `[TOKEN]`, in the text and in metadata string values. Keys and namespaces that
contain such values are refused, because they would be stored verbatim, and so are metadata field names that do
(a key the store already holds can still be written, so a derived `m-` key whose digits look like a phone number stays
updatable). A metadata number that looks like personal data (a phone number stored as a number) is refused rather
than redacted, so other numbers keep their JSON type. The redactor is pattern-based: names,
addresses, and free-text secrets are not detected, so scope what bots may write and review memories with
`memory list`. The event log still holds the model's raw tool request (its `TOOL:` directive and the decision's
arguments), as it does for every tool; `trace` redacts content on export.

**Retention.** Use `--memory-ttl-seconds` (or `ttl_seconds` per call) so bot memories expire, and run `memory prune`
on a schedule: it erases expired items and their history. Expired items are hidden immediately, before they are pruned.

**Deletion.** `memory_delete` and `memory delete` remove the live item and record the delete in the history (the text
of earlier versions stays there for audit); `memory delete --purge` erases the history as well. The store uses
SQLite's `secure_delete`, and purges and prunes compact the FTS5 index, so erased text is not left behind in the
database file's index or free pages (a store opened by a Python without FTS5 empties its index copy, which is rebuilt
later). The store runs in WAL mode, so its `-wal` file can still hold copies of the erased pages: after a purge or
prune commits, the store checkpoints and truncates the WAL and reports `wal_cleared: true`. While another connection
(a running run, say) reads an older snapshot, the WAL cannot be truncated: the result reports `wal_cleared: false`,
the CLI says so on stderr, and the copies stay in the `-wal` file until the last connection closes (SQLite then
checkpoints and removes it) or a later `memory prune` truncates it. Neither touches event
logs: runs that read or wrote a memory keep their recorded copies (that is what makes replay and forks deterministic),
and a fork can reuse a recorded read of a purged memory. To erase a memory completely, purge it and delete the runs
that recorded it (or their event log).

**Scope and trust.** Memories written by one run become model input in later runs, so treat them like any tool
result: a bot that can write a namespace can plant instructions for every bot that reads it. Give bots narrow write
scopes (`agents/{bot}`), keep shared namespaces read-only for bots and curated by humans, and gate writes with
`--require-approval memory_put` where it matters.

**Scopes govern the store, not the run's context.** Within one run, every bot sees the run's observations, so memories
one bot recalled are visible to the bots it hands off to, like any tool result, and a fork inherits its source's
observations. A bot's read scope limits what it can fetch from the store, not what earlier steps of the same run put
in front of it: run bots whose memories must stay private in separate runs.

**Crash consistency.** A memory write commits to the store before its `memory_write` event and `action_result` are
appended to the event log, a separate database. If the process dies in between, `resume` re-runs the step, as it does
for every tool with side effects: re-writing the same text is `unchanged`, but a write or delete re-applied after
another writer changed the key replaces that change. A call approved at an interrupt is never executed twice (`resume`
refuses it; fork the run to retry). Such an orphaned write is visible in the store: its provenance names an
`action_requested` event that has no `action_result`.

### Limitations and roadmap

- Keyword search only: no embeddings or semantic similarity (LangGraph, Letta, Mem0, and CrewAI offer vector search).
  BM25 scores from a store with very few items are tiny because the inverse document frequency is near zero; the
  order is still deterministic.
- No LLM fact extraction or consolidation (Mem0's ADD/UPDATE/DELETE decisions, CrewAI's `remember`): bots write
  explicit facts, and an unchanged write is the only deduplication.
- No automatic recall before every model call (CrewAI injects memories into task prompts; OpenAI Agents SDK sessions
  prepend history): the model decides when to call `memory_search`.
- One SQLite file per store, for one host: concurrent writers are serialized by SQLite's write lock.
- The `LIKE` fallback matches whole words and simple plurals only, and is case-insensitive for ASCII letters only.
- `resume` and `fork` take memory settings from their own flags, not from the recorded configuration (each memory
  event records the settings it used, and `report` shows them).
- A fork does not replay a guardrail trip on a memory read. The source recorded no result to reuse (its content was
  withheld), so the fork reads the live store and its own guardrails decide, like any tool call the fork re-executes;
  `withheld_in_source` marks the read. If the memory was cleaned up after the trip, the fork continues where its
  source stopped.
- Erased text can stay in the store's `-wal` file while other connections hold read snapshots (`wal_cleared: false`)
  until they close or a later `memory prune` runs. Copies in backups, file-system snapshots, or freed disk blocks are
  outside the store's reach.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `error: --memory-namespace needs --memory-db PATH (or MULTIBOT_MEMORY_DB)` | A scope flag without a store: add `--memory-db` or export `MULTIBOT_MEMORY_DB` |
| `error: --memory-db ... is the event log` | Keep memory in its own file (it has its own retention and is shared across event logs) |
| The model never calls a memory tool | Memory is off (no `--memory-db`), or the active bot's `allowed_tools` lacks the tools; real models also need a goal or system prompt that invites them to search memory |
| Decisions show `model.disallowed-tool-request` for `memory_*` | The Python API runner was not given `safety_policy=toolkit.allow(...)` |
| `memory_put refused: namespace X is outside the write scope (...)` | The call's namespace is not covered by `--memory-write`; the message lists the expanded patterns |
| `memory_put invalid: namespace N already holds 1000 items` | Delete or prune items, or use more specific namespaces |
| `memory list` says `search: like` | This Python's SQLite has no FTS5; search uses the `LIKE` fallback. Opening the store later with FTS5 rebuilds the index |
| A fork recalls an old memory | Intended: forks reuse the reads their source recorded. Start a new `run` to read the live store |
| `error: cannot open memory store PATH: Not a directory` (or `File exists`) | A parent of the store path is a file: choose another path |
| `--memory-namespace ... combines placeholders in one segment` | Use one placeholder per segment, such as `agents/{bot}/{run}` |
| `note: another process is reading the memory store, so erased text may remain in its -wal file ...` | A purge or prune could not truncate the WAL; run `memory prune` again once the other run or process has closed the store |
| `error: memory store not found` | `list`, `search`, `show`, `delete`, `export`, and `prune` never create a store: check the path |
| `error: ... is not a memory store (it holds other tables)` | The path is another database (an event log, say); memory needs its own file |
| A `{run}` namespace reads `runs/x--...` | The run id is not a safe namespace segment (for example `1733500000` looks like a phone number), so it is encoded; choose a simpler `--run-id` for readable namespaces |

## FAQ

**Is memory on by default?** No. Without `--memory-db` (or `MULTIBOT_MEMORY_DB`) runs are unchanged: no tools, no
events, no store.

**Can two runs use the same store at once?** Yes. Writes are short `BEGIN IMMEDIATE` transactions in WAL mode, so
concurrent runs and humans are serialized safely; the last write of a key wins and every write is in the history.

**How do I give each bot private memory and a shared, read-only team namespace?**
`--memory-namespace 'agents/{bot}' --memory-read 'agents/{bot},team' --memory-write 'agents/{bot}'`, and curate `team`
with `memory put --namespace team ...`.

**Why does a fork not see a memory I just changed?** Because it reuses the reads its source run recorded, so it sees
what the source saw, which makes forks reproducible. Reads the source never made, reads a guardrail withheld in the
source, and reads after the fork wrote to or deleted from the namespace use the live store.

**Does `replay` re-run anything?** No. `replay`, `report`, `history`, and `trace` read the event log only.

**Which models work?** Any provider: the tools are advertised in the tool catalog, so GPT-6.2 Sol and Astra, Claude
Opus 5.5, Gemini 4 Neon or Hydrogen, and Kimi K3.1 Pro decide when to call them; the fake provider demos them offline.

## How the demo was recorded

The GIF is a real terminal session: `assets/demo/long-term-memory.txt` is the transcript of the commands in
[Worked examples](#worked-examples) (fake provider, run from the repository root with `jq` installed), rendered with:

```bash
python scripts/render_terminal_gif.py assets/demo/long-term-memory.txt assets/demo/long-term-memory.gif \
  --columns 110 --rows 30 --title "multi-bot-agentic: long-term memory across runs"
```

## Related

- [Run fork (time travel)](RUN_FORK_GUIDE.md) and [Checkpoint resume](CHECKPOINT_RESUME_GUIDE.md)
- [Human-in-the-loop interrupts](HITL_INTERRUPTS_GUIDE.md) and [Bot handoff](BOT_HANDOFF_GUIDE.md)
- [OpenTelemetry trace export](OTEL_TRACE_EXPORT_GUIDE.md) and [Observation redactor](OBSERVATION_REDACTOR_GUIDE.md)
- [Configuration](../CONFIGURATION.md), [Safety](../SAFETY.md), [Architecture](../ARCHITECTURE.md)
