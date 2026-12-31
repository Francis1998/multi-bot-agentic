# A2A Server Guide: let other agents call this one

The [Agent2Agent protocol](https://a2a-protocol.org) (A2A, a Linux Foundation project) is an open standard with which an
agent built with one framework calls an agent built with another. `multi-bot-agentic a2a serve` answers such calls over
HTTP. Every message another agent sends starts one ordinary run: it is recorded in the event log, obeys your limits,
guardrails, and approvals, and can be inspected with `report`, `replay`, and `trace`.

**Version.** This server implements A2A **1.0**, checked on 2026-12-31 against the latest release of the specification,
[1.0.1](https://github.com/a2aproject/A2A/releases/tag/v1.0.1), and its `specification/a2a.proto`. Versions 0.2 and 0.3
used other method names (`message/send`) and other spellings (`completed`); they are refused.

![A2A server demo: the server starts, its agent card is read, a message starts a task that pauses for an approval, a human approves it and the task completes, the server is restarted and still returns the task, canceling the finished task and listing tasks are refused, a request with a foreign Host header is refused, and report shows the run](../../assets/demo/a2a-server.gif)

## Contents

- [Quickstart](#quickstart)
- [Walkthrough with curl](#walkthrough-with-curl)
- [What is supported](#what-is-supported)
- [Task states](#task-states)
- [Approvals](#approvals)
- [Restart, shutdown, and cancellation](#restart-shutdown-and-cancellation)
- [Security](#security)
- [Settings](#settings)
- [Call it with the official Python SDK](#call-it-with-the-official-python-sdk)
- [Compared with other projects](#compared-with-other-projects)
- [Limits](#limits)
- [Troubleshooting](#troubleshooting)
- [How the demo was recorded](#how-the-demo-was-recorded)

## Quickstart

```bash
multi-bot-agentic a2a serve --provider fake --event-log data/runs.sqlite
```

```text
a2a: serving at http://127.0.0.1:8765/ (card: http://127.0.0.1:8765/.well-known/agent-card.json)
```

The fake provider needs no key and no network. For real answers, name a provider and set limits, because every message
costs model calls:

```bash
export OPENAI_API_KEY=...
multi-bot-agentic a2a serve --provider openai --event-log data/runs.sqlite \
  --name "Launch planner" --description "Writes launch checklists for software products." \
  --max-cost-usd 0.20 --allow-tool checklist
```

Other agents read `--description` to decide whether to call yours, so say what it is good at. Stop the server with
Ctrl+C.

## Walkthrough with curl

Start the server from the quickstart, then use a second terminal. [`jq`](https://jqlang.org) only shortens the output.

**1. Read the agent card.** It is a public JSON document that says what the agent does and how to reach it.

```bash
curl -s http://127.0.0.1:8765/.well-known/agent-card.json | jq -c '.supportedInterfaces[0], .capabilities'
```

```text
{"url":"http://127.0.0.1:8765/","protocolBinding":"JSONRPC","protocolVersion":"1.0"}
{"streaming":false,"pushNotifications":false,"extendedAgentCard":false}
```

**2. Send a message.** All requests are JSON-RPC 2.0 (a method name, parameters, and an id that comes back in the answer).
The `A2A-Version` header is required: the specification reads a request without it as version 0.3.

```bash
a2a() { curl -s http://127.0.0.1:8765/ -H 'Content-Type: application/json' -H 'A2A-Version: 1.0' -d "$1"; }

a2a '{"jsonrpc":"2.0","id":1,"method":"SendMessage","params":{"message":{
  "messageId":"m1","role":"ROLE_USER","parts":[{"text":"Plan the launch"}]}}}' > task.json
jq . task.json
```

The answer, with shortened ids and fewer line breaks:

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "result": {
    "task": {
      "id": "5ee71a0f-…",
      "contextId": "1cab12e0-…",
      "status": {"state": "TASK_STATE_COMPLETED", "timestamp": "2026-12-31T17:53:45.424Z"},
      "artifacts": [
        {"artifactId": "answer", "name": "answer",
         "parts": [{"text": "synthesized plan from 3 observations", "mediaType": "text/plain"}]}
      ],
      "history": [
        {"messageId": "m1", "contextId": "1cab12e0-…", "taskId": "5ee71a0f-…", "role": "ROLE_USER",
         "parts": [{"text": "Plan the launch", "mediaType": "text/plain"}]}
      ]
    }
  }
}
```

The call waits until the task ends or pauses. For a long run, add `"configuration": {"returnImmediately": true}` next to
`message`: the task comes back at once, and you read it with `GetTask` until its state is final.

**3. Read the task again**, now or after a restart of the server:

```bash
TASK=$(jq -r .result.task.id task.json)
a2a '{"jsonrpc":"2.0","id":2,"method":"GetTask","params":{"id":"'$TASK'"}}' | jq -c .result.status
```

**4. Cancel a task.** This one has ended, so the server answers with the error the specification defines for that:

```bash
a2a '{"jsonrpc":"2.0","id":3,"method":"CancelTask","params":{"id":"'$TASK'"}}' | jq -c '.error | {code, message}'
```

```text
{"code":-32002,"message":"Task cannot be canceled: it has already ended"}
```

**5. Look at the run.** The task id is the run id:

```bash
multi-bot-agentic report --event-log data/runs.sqlite --run-id $TASK
multi-bot-agentic trace --event-log data/runs.sqlite --run-id $TASK --format mermaid
```

## What is supported

| Method | Answer |
| --- | --- |
| `SendMessage` | Starts a task. Waits for its end or pause, or returns at once with `returnImmediately` |
| `GetTask` | The task as the event log has it. `historyLength: 0` leaves the message out |
| `CancelTask` | The canceled task |
| `SendStreamingMessage`, `SubscribeToTask`, `ListTasks`, `GetExtendedAgentCard` | `UnsupportedOperationError` (-32004) |
| The four `…PushNotificationConfig…` methods | `PushNotificationNotSupportedError` (-32003) |
| Anything else | `Method not found` (-32601) |

Other errors: unknown task (-32001), task that cannot be canceled (-32002), content that is not `text/plain` (-32005),
another protocol version (-32009), invalid parameters (-32602), not a JSON-RPC request (-32600), invalid JSON (-32700).
Batches and requests without an id are not JSON-RPC requests this server takes.

A message needs `messageId`, `role: "ROLE_USER"`, and one or more text parts; several parts are joined with line breaks.
A `contextId` you send is kept, so you can group tasks. A task takes one message: a message with a `taskId` is refused
with -32004.

## Task states

| The run | Task state | What the caller reads |
| --- | --- | --- |
| waits for a free worker | `TASK_STATE_SUBMITTED` | |
| is working | `TASK_STATE_WORKING` | |
| succeeded | `TASK_STATE_COMPLETED` | the answer, as an artifact |
| waits for a human's approval (`awaiting_approval`) | `TASK_STATE_AUTH_REQUIRED` | the name of the tool that needs approval |
| was stopped by a guardrail (`guardrail_tripped`) | `TASK_STATE_REJECTED` | "A safety check of this agent refused the task." |
| reached a usage limit (`usage_limit_exceeded`) | `TASK_STATE_FAILED` | "The task stopped at a usage limit …" |
| failed, or ran out of steps | `TASK_STATE_FAILED` | "The agent could not finish this task." |
| was canceled | `TASK_STATE_CANCELED` | "The task was canceled." |
| has no end and no live process (a crash) | `TASK_STATE_FAILED` | "The agent stopped before it finished this task." |

The texts are fixed. The reason the run recorded can hold a provider's error message, the name of a guardrail, or a path,
so it is never sent; you find it with `report`.

Approval is mapped to auth-required, not input-required, because section 7.6 of the specification names "an agent
requiring human approval before a destructive action is taken" as a case for it. More input from the caller would not help.

## Approvals

```bash
multi-bot-agentic a2a serve --provider fake --event-log data/runs.sqlite --require-approval checklist
```

A run that wants to call `checklist` now pauses, and its caller gets `TASK_STATE_AUTH_REQUIRED`. You see and decide it on
your side, in another terminal:

```bash
multi-bot-agentic approvals list --event-log data/runs.sqlite
multi-bot-agentic approve --event-log data/runs.sqlite --run-id TASK_ID --by ops
```

The server notices the decision within half a second and continues the run; you do not need the `resume` command that
`approve` suggests. A `reject` continues it too: the model hears the reason and plans again. The caller sees the result
with `GetTask`. Paused tasks survive a restart of the server.

## Restart, shutdown, and cancellation

- **Ctrl+C** (or SIGTERM) stops new requests, cancels queued and running tasks, waits up to 10 seconds for them, answers
  callers that still wait, and exits with 0. A second Ctrl+C exits at once.
- **Cancellation** takes effect before the next step of a run, or before the next fallback provider. A model call in
  flight is not aborted. When that takes longer than 10 seconds, `CancelTask` returns the task as still working; it ends
  as canceled later.
- **After a crash** a task that was running reads as failed. It is not started again on its own. You can continue it with
  `resume`. A task that reached a usage limit can be continued the same way, with a higher limit:

```bash
echo '{"bots": {"a2a": {"allowed_tools": ["checklist"]}}}' > a2a-bots.json
multi-bot-agentic resume --event-log data/runs.sqlite --run-id TASK_ID --provider openai \
  --bots a2a-bots.json --max-cost-usd 1.00
```

  Served runs are scoped to a bot named `a2a`. The command line refuses to resume one until you say which tools that bot
  may use, so it never gets more tools than you decide. After a `resume`, a task that read as failed can read as working
  and completed.
- Several servers can share one event log. A task can be read through each of them, but only the server that runs it can
  cancel it at that time. A paused task is continued by whichever server sees the decision first, with that server's
  settings, so start them with the same ones.

## Security

- **Who can connect.** The server binds to `127.0.0.1`. Any other `--host` is refused unless `MULTIBOT_A2A_TOKEN` is set
  (at least 16 printable characters, for example from `openssl rand -hex 32`). With a token, on loopback too, every request
  needs `Authorization: Bearer …`; the card says so. The card itself is public.
- **Encryption.** The server speaks plain HTTP. Put a TLS proxy in front of it before you use another address, and give
  its URL with `--public-url https://agent.example.com/`; the card then shows that URL, and its host name is accepted in
  the `Host` header.
- **Web pages.** A page in your browser must not reach the agent: unknown `Host` headers (DNS rebinding), any `Origin`
  header, and content types other than `application/json` are refused.
- **What a caller controls.** Only the text. `metadata` and unknown fields are ignored. Files, URLs, and structured data are
  refused, never fetched. The provider, tools, limits, guardrails, and paths come from your command line.
- **Tools.** By default a run may call the built-in tools except `readonly_file` (it would let a caller read files below
  the working directory) and `regex` and `regex_replace` (a slow pattern would stop the whole process). `--allow-tool`
  replaces that list. MCP servers, long-term memory, and skills are not available to served runs.
- **Who can read a task.** Task ids are random (UUID version 4) and tasks are never listed. Runs you started without A2A do
  not exist for callers. There is one token, so its holders are one caller to this server: whoever has the token and the
  id can read or cancel a task.
- **Bounds.** A request may have 256 KiB and must arrive within 10 seconds. Two runs work at the same time and eight
  messages wait; one more gets HTTP 503 with `Retry-After`. At most 32 more connections are open at once.
- **Logs.** The access log on stderr has the address, the method, the status, and task ids, never text of a message. The
  event log does hold the messages and answers, like for every run.

## Settings

`--provider`, `--fallback-provider`, `--event-log`, `--max-steps`, `--require-approval`, `--guardrails`,
`--max-requests`, `--max-input-tokens`, `--max-output-tokens`, `--max-total-tokens`, and `--max-cost-usd` work as for `run`
and apply to each served run. The environment variables in [Configuration](../CONFIGURATION.md) apply too. The settings of
the server itself are in [Configuration › A2A Server](../CONFIGURATION.md#a2a-server).

## Call it with the official Python SDK

The server was tested with the client of [`a2a-sdk`](https://pypi.org/project/a2a-sdk/) 1.4.1 on 2026-12-31: reading the
card, sending a message, reading a task, canceling a paused task, and the errors above, with a bearer token. The SDK is not
a dependency of this project. In an environment that has it:

```python
import asyncio
import uuid

from a2a.client.client_factory import create_client
from a2a.types.a2a_pb2 import ROLE_USER, Message, Part, SendMessageRequest


async def main() -> None:
    client = await create_client("http://127.0.0.1:8765")
    message = Message(message_id=str(uuid.uuid4()), role=ROLE_USER, parts=[Part(text="Plan the launch")])
    async for event in client.send_message(SendMessageRequest(message=message)):
        print(event.task.artifacts[0].parts[0].text)


asyncio.run(main())
```

## Compared with other projects

Read on 2026-12-31:

| Project | How an agent is served | Versions |
| --- | --- | --- |
| [Google ADK](https://adk.dev/a2a/quickstart-exposing/) | `to_a2a(root_agent)` makes a web app for `uvicorn` | `a2a-sdk` 0.3.x and 1.x |
| [LangSmith Agent Server](https://docs.langchain.com/langsmith/server-a2a) (LangGraph) | `/a2a/{assistant_id}` on the server | 1.0 and the 0.3 method names |
| [Microsoft Agent Framework](https://learn.microsoft.com/en-us/agent-framework/hosting/self-hosting/a2a/server) | `MapA2AHttpJson` in .NET; in Python your app assembles the SDK's server | 1.0 |
| [FastA2A](https://github.com/datalayer/fasta2a) (Pydantic AI) | `agent_to_a2a(agent)` makes a web app; you choose storage and broker | uses `message/stream`, a 0.3 method name |
| multi-bot-agentic | `a2a serve`, no extra packages; tasks are durable runs in SQLite | 1.0 only |

The others offer more of the protocol: streaming in particular.

## Limits

- No streaming, push notifications, task listing, gRPC, or REST binding, and no clients of version 0.3.
- One message per task, and no memory between tasks: tasks with the same `contextId` do not see each other.
- A repeated `messageId` starts another run. A caller that retries after a lost answer pays twice.
- Limits apply to one run. There is no limit on the number of runs over time: put rate limits in the proxy, and set a
  budget at your model provider.
- A waiting `SendMessage` holds its connection for as long as the run takes. Proxies often cut such requests after a
  minute; use `returnImmediately` behind them.
- A caller that disconnects does not cancel its task.
- One shared token. Callers with different rights need separate servers with separate event logs.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `A2A version not supported` (-32009) | No `A2A-Version: 1.0` header, or a 0.3 client | Send the header; update the client |
| HTTP 403, `The Host header does not name this agent` | A proxy or alias uses another name | Add `--public-url` with that name |
| HTTP 401 | The token is missing or wrong | Send `Authorization: Bearer …` |
| HTTP 415 | `curl -d` without a content type | Add `-H 'Content-Type: application/json'` |
| HTTP 503 | All runs and queue places are taken | Try again later, or raise `--max-concurrent-runs` |
| `error: --host … a token is required` | A non-loopback address without a token | Set `MULTIBOT_A2A_TOKEN` |
| A task stays in `TASK_STATE_AUTH_REQUIRED` after `approve` | No server with this event log is running, or it logged `was not continued` | Start it with the settings the run began with |
| `checkpoint active bot is not registered: a2a` | `resume` of a served run | Add `--bots` as shown [above](#restart-shutdown-and-cancellation) |

## How the demo was recorded

The GIF shows a real session with the fake provider. The commands ran in the order shown from the repository root, on a
new `demo-output/a2a/runs.sqlite`, with one second between `approve` and the next request. Their output was captured into
[`assets/demo/a2a-server.txt`](../../assets/demo/a2a-server.txt) and rendered with
[`scripts/render_terminal_gif.py`](../../scripts/render_terminal_gif.py) (needs `ffmpeg`):

```bash
python scripts/render_terminal_gif.py assets/demo/a2a-server.txt assets/demo/a2a-server.gif \
  --columns 110 --rows 36 --title "multi-bot-agentic: a2a serve"
```

## Related

- [HITL Interrupts Guide](HITL_INTERRUPTS_GUIDE.md): approvals in detail.
- [Usage Limits Guide](USAGE_LIMITS_GUIDE.md) and [Guardrails Guide](GUARDRAILS_GUIDE.md): what bounds a served run.
- [MCP Tools Guide](MCP_TOOLS_GUIDE.md): the other direction, tools this agent calls.
- [Safety](../SAFETY.md#a2a-server) and [Architecture](../ARCHITECTURE.md#a2a-server).
