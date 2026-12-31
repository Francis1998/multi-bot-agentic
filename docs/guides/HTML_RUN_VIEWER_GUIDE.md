# HTML Run Viewer Guide

`multi-bot-agentic view` writes one recorded run as an HTML page. The page is a single file: you can open it without a
network connection, attach it to a ticket, or print it. It needs no server, no account, and no JavaScript.

![The page of a run that waits for an approval, then the page of the same run after a person approved the call: summary, tokens and cost per model, the failed and the successful model call of step 1, the approval with who, when, and why, and the timeline in dark mode](../../assets/demo/html-run-viewer.gif)

A *run* is one execution of the agent for one goal. Everything it did is recorded as numbered events in a SQLite file,
the *event log*. The page is a readable copy of those events.

## Try it offline

From the checkout root, with Python 3.10 or later. The `fake` provider answers without network access or keys. The
first call fails on purpose (HTTP 503), so the page also shows a fallback:

```bash
export PYTHONPATH=src
cli() { python -m multi_bot_agentic.cli "$@"; }
log=demo-output/html-view/runs.sqlite
export MULTIBOT_FAKE_MODEL=gpt-6.2-sol MULTIBOT_FAKE_BACKUP_MODEL=gemini-helium MULTIBOT_FAKE_FAILURES=503

# Pauses before the checklist tool and exits with 3.
cli run --event-log $log --run-id launch --provider fake --fallback-provider fake_backup \
  --require-approval checklist --goal "Create a launch checklist for an AI agent platform"
cli view --event-log $log --run-id launch --output demo-output/html-view/waiting.html

cli approve --event-log $log --run-id launch --by dana --reason "The scope matches the release plan"
cli resume --event-log $log --run-id launch --fallback-provider fake_backup
cli view --event-log $log --run-id launch --include-content --output demo-output/html-view/launch.html
```

Open both files in a browser, for example with `open` on macOS or `xdg-open` on Linux.

## Command

```text
multi-bot-agentic view --event-log PATH --output PATH [--run-id ID] [--include-content]
```

| Flag | Default | Meaning |
| --- | --- | --- |
| `--event-log` | required | The SQLite event log. It is opened read-only |
| `--output` | required | The HTML file to write. Missing folders are created |
| `--run-id` | the most recently active run | The run to show |
| `--include-content` | off | Also show content, redacted. See [Privacy](#privacy) |

The file is written under a temporary name and then renamed, so a reader never sees half a page, and an existing page
stays as it was if writing fails. Like `--output-file` and `trace --output`, `view` replaces an existing file without
asking. It refuses to replace a folder, the event log, or any other SQLite database, and any name that ends like the
files SQLite keeps beside a database (`-wal`, `-shm`, `-journal`). If another process creates or changes the output file
while the page is being written, `view` leaves that file alone and reports an error.

`view` writes nothing to the event log and creates no file next to it. A run that another process is still writing can be
viewed: the whole page comes from one moment. A copied or crashed log that has a `-wal` but no `-shm` file is read from
a temporary copy, which needs as much disk space as the log. If a process changes a closed log during the read, `view`
reads it again, up to five times.

The exit code is 0 when the page was written. It is 2, with one `error:` line, for an unknown run, a missing or damaged
log, or an output path that was refused.

## What the page shows

- **Summary.** Why the run stopped, in words: succeeded, failed, cancelled, output invalid, stopped by a guardrail,
  stopped at a usage limit, waiting for a human, or no end recorded (it was still going, or its process stopped). A run
  that waits names the tool, the step, and the time of the request. Then provider, models, steps, duration, tokens, and
  cost.
- **Tokens and cost.** Per model and per bot, the same numbers as `report`. A call that reported no tokens, has no known
  price, or failed without a usage record is named as such instead of being shown as zero.
- **Related runs.** The run this one was forked from and whether the copied events are intact, the forks made from it,
  and the runs of its sub-agents.
- **Timeline.** One entry per step, numbered like `history`. A small bar shows when the step ran. Opening a step shows,
  in order: the decision with its rule and explanation and the actions it did not choose; model calls with tokens,
  cost, and time; failed attempts and the fallback that answered; tool calls; approvals with who decided, when, and
  why; guardrail results; handoffs; memory reads and writes; skill loads; sub-agents; output checks; and the running
  total of tokens and cost.

A step that a usage limit cut off is listed too, although `history` names finished steps only. The last step and every
step with a problem are open. `#N` is an event's number: `replay --run-id ID` prints the event
itself.

The page follows the light or dark setting of the system. It works with the keyboard (Tab, then Enter or Space to open
a step) and on a phone. Printing from a current Chromium-based browser includes the steps that are closed on screen. A
browser that does not support the `::details-content` selector prints open steps only, so open them first.

## Privacy

By default the page can be shared with people who may not see the prompt or the data.

| Shown by default | Only with `--include-content` |
| --- | --- |
| Run ids, provider, model, tool, bot, guardrail, and skill names | The goal and the answer |
| Rules and the explanations the engine wrote | Model outputs, tool arguments, and tool results |
| Tokens, cost, times, and the kind of a failure, such as `HTTP 503` | The messages of failed model and tool calls, which can repeat the prompt |
| Who decided an approval, and when | Why they decided, and changed arguments |
| Which memory operation ran and its number of hits | Memory namespaces and keys, skill file names |
| Which guardrail failed | The guardrail's reason, handoff summaries, sub-agent goals, output validation errors |

For what is left out, the page states the length, for example `Goal: not shown (50 characters)`.

`--include-content` is the same switch as in `trace`, and the same redaction applies: emails, phone numbers, tokens,
and values under keys such as `password` are replaced. If a text holds a JSON document with such a key, the document
is shown with new indentation; otherwise texts are shown as recorded. Redaction finds known patterns only, so treat a
page with content like the event log itself. The page is stricter than `trace` about error messages: `trace` shows the
redacted message of a failed tool call by default, and the page does not.

Two things to check before you share a page: the name of the person who approved a call is shown as it was recorded
(`--by`, by default the operating system user), and so are the names you gave to runs, bots, and tools. On macOS and
Linux only your user can read the new file.

## Security

Models, tools, and websites write into the log, so the page treats all recorded text as untrusted:

- Every value is escaped and appears only as text. None is used in an attribute, a link, an element id, or the style.
- Characters that are invisible or change the direction of text are shown by number, for example `[U+202E]`. The same
  goes for control characters and for halves of characters that cannot be encoded.
- The page has no script, form, image, or link to another page. Its Content-Security-Policy blocks scripts, styles
  other than its own, and every request, so injected markup would still not run or load anything.

## Limits

- **Long runs.** A page shows at most 600 timeline entries: the first 200 and the last 400. It states how many are left
  out and their event numbers. Totals always cover the whole run.
- **Long texts.** Each text is cut after 4,096 characters, and the page states the full length. Error messages are cut
  after 256 characters. Lists of names stop after 30 and tables after 100 rows, with the rest counted.
- **Not live.** The page is a copy of the log at one moment. Run `view` again after the run continued.
- **Inputs of model calls are not repeated.** They consist of the goal and earlier results, which the page shows in the
  steps that produced them. `trace --include-content` exports them per call.
- **Sub-agents have their own pages.** Their tokens and cost are listed but not added to the run's totals. Use `view`
  with the sub-agent's run id for its steps.
- **Copied steps of a fork** have the time at which the fork was created, because that is when their events were
  written.
- **A step's time includes waiting**, for example for an approval.
- **One run per page.** To compare two runs, use [`compare`](COMPARE_RUNS_GUIDE.md).

Measured on a laptop: a run of 20,000 steps (100,000 events) in a 250 MB log took 1.6 seconds of CPU time and gave a
1.6 MB page with content. The whole run is read into memory first, about 540 MB in that case.

## Which export to use

| You want | Use |
| --- | --- |
| To read a run, or to show it to someone | `view` |
| A diagram inside a GitHub comment or a Markdown file | [`trace --format mermaid`](OTEL_TRACE_EXPORT_GUIDE.md) |
| Runs of many agents in a shared, searchable tool | [`trace --otlp-endpoint`](OTEL_TRACE_EXPORT_GUIDE.md) with Jaeger, Tempo, or Langfuse |
| Numbers for a script | `report` |
| The recorded events, unchanged | `replay` |

## From Python

```python
from pathlib import Path

from multi_bot_agentic.cli import build_run_report
from multi_bot_agentic.html_view import load_run, render_html

run = load_run(Path("data/runs.sqlite"), "launch")
assert run is not None and run.events
report = build_run_report(run.events, forks=run.first_events)["runs"][0]
page = render_html(run.events, report, include_content=False)
```

The same events always give the same page, byte for byte.

## About the demo

The GIF shows the two pages written by the commands under [Try it offline](#try-it-offline), photographed in headless
Chromium by [`scripts/render_page_gif.py`](../../scripts/render_page_gif.py). It needs `ffmpeg` and Playwright, which the
project does not depend on:

```bash
uv run --with playwright playwright install chromium
pages=demo-output/html-view
uv run --with playwright python scripts/render_page_gif.py assets/demo/html-run-viewer.gif \
  $pages/waiting.html:4 "$pages/waiting.html@#step-2:4" $pages/launch.html:4 "$pages/launch.html@#usage:4" \
  "$pages/launch.html@#step-1+open:4" "$pages/launch.html@#step-2+open:4" "$pages/launch.html@#timeline+dark:4"
```
