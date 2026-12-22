# Find overdue human approvals

Which paused tool calls have waited 15 minutes for a decision? Point the check at a **closed**
event log or a consistent SQLite backup. It prints the oldest wait first and exits **1** if
anything needs attention.

```bash
multi-bot-agentic approvals overdue --event-log data/runs.sqlite --min-age-seconds 900
```

![Two pending checklist calls, then just the older one in JSON, then a clear one-hour check. The exit codes are 1, 1 and 0.](../../assets/demo/approvals-overdue.gif)

Like [LangGraph interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts),
[human-in-the-loop interrupts](HITL_INTERRUPTS_GUIDE.md) can wait indefinitely for external
input. This command detects long waits in **this project's SQLite log**, not LangGraph storage.
It does not install a timer, expire calls, send alerts or change any run.

## Try it offline

From the repository root, activate a Python 3.10–3.12 virtual environment and run
`python -m pip install -e .`. No API key, external server or extra package is needed.
The following Bash example creates a new, isolated log with two real interrupts. Only the
setup commands write to it. Exit **3** is the expected pause from `run`.

```bash
log="demo-output/overdue-$(python -c 'import uuid; print(uuid.uuid4().hex)').sqlite"
pause() {
  status=0
  multi-bot-agentic run --provider fake --goal "Create a launch checklist" \
    --require-approval checklist --run-id "$1" --event-log "$log" || status=$?
  test "$status" -eq 3
}
pause release && sleep 3 && pause audit && sleep 2

# At least one second: both calls. Capture the status even under set -e.
status=0
multi-bot-agentic approvals overdue --event-log "$log" --min-age-seconds 1 || status=$?
echo "exit: $status"
```

Example output (IDs and elapsed time vary):

```text
interrupt_id      run_id   tool       age_seconds
int-1f7535174621  release  checklist  5
int-fc53d0b19392  audit    checklist  2
exit: 1
```

To inspect one call privately, use `multi-bot-agentic approvals show <interrupt-id> --event-log "$log"`
with its actual ID. That **separate** command displays redacted arguments. Review the call and
follow the [decision and resume workflow](HITL_INTERRUPTS_GUIDE.md#quickstart) if authorized.
Re-run the check against a fresh snapshot: a decided call drops out **before** `resume`.

## Options and results

| Option | Meaning |
| --- | --- |
| `--event-log PATH` | Required existing SQLite log. Checks all runs in it. Missing files and parent directories are never created. |
| `--min-age-seconds N` | Required positive whole seconds, inclusive. Use `900` for 15 minutes or `3600` for one hour. No implicit threshold. |
| `--format text\|json` | Default `text` prints a table or `No overdue approvals.`. JSON prints an array, empty when clear. |

The check uses the recorded `interrupt` time, not the last checkpoint, run start or file
modification time. It samples the system clock once, normalizes offsets to UTC (`Z` and
offset-less timestamps are UTC), and compares before rounding. At 60 seconds, 59.999999
seconds does not qualify; exactly 60 does. Future requests do not qualify. Ties on the exact
instant sort by `run_id`, then `interrupt_id`, rather than by rounded age.

`--format json` emits only the interrupt ID, run ID, tool name and elapsed whole seconds.
For example, a four-second threshold at the time of the recording produced:

```json
[
  {
    "interrupt_id": "int-1f7535174621",
    "run_id": "release",
    "tool": "checklist",
    "age_seconds": 5
  }
]
```

## Use in CI

| Exit | Meaning | Action |
| ---: | --- | --- |
| 0 | No pending call meets the threshold. | Continue. |
| 1 | One or more calls meet the threshold. | Route the listed IDs to a reviewer. |
| 2 | Invalid options or an unreadable, unsafe or malformed input. | Check stderr; do not interpret this as an empty queue. |

Capture the status directly rather than piping through a JSON formatter that may hide it:

```bash
status=0
multi-bot-agentic approvals overdue --event-log "$log" \
  --min-age-seconds 900 --format json > overdue.json || status=$?
case "$status" in
  0) echo "No overdue approvals" ;;
  1) cat overdue.json; echo "Human review required" >&2 ;;
  *) echo "Approval check failed; see stderr" >&2 ;;
esac
exit "$status"
```

## Scope, safety and troubleshooting

- Unlike `approvals list`, this check filters by age, sets a CI exit code and omits even
  argument previews. It reconstructs the current pause from each run's events. Approved,
  rejected, expired and superseded requests are not pending. Neither the file-backed
  approval gate nor the synthetic `HitlApprovalStarvationBandAdvisor` supplies queue entries.
- The check never opens a writer, loads a provider, starts MCP servers, calls tools, records a
  decision or resumes a run. Treat IDs and tool names as potentially sensitive metadata.
- **WAL or journal present:** immutable reads would miss uncheckpointed changes. Close writers
  or use SQLite's backup API to obtain a consistent snapshot. Do **not** delete sidecars or
  copy just the main database while a writer is active. If the log changed, retry on a fresh
  snapshot. Results are point-in-time, not a lock or a claim on a request.
- **Invalid log or timestamp:** check the path, permissions and backup. A sequence gap,
  non-object event payload or invalid pending timestamp fails the check rather than printing
  a partial queue. This is not a full integrity audit. Check host clock synchronization for
  unexpected ages. The command scans event histories, one run at a time.

## Reproduce the animation

The [terminal transcript](../../assets/demo/approvals-overdue.txt) uses the two fake-provider
pauses above in an isolated directory with `log=queue.sqlite`. It records three checks at
1, 4 and 3600 seconds, with `echo $?` after each. Run them together to minimize clock drift.
Render the transcript from the repository root with `ffmpeg` on `PATH`:

```bash
python scripts/render_terminal_gif.py assets/demo/approvals-overdue.txt \
  assets/demo/approvals-overdue.gif --columns 98 --rows 21 \
  --title 'Approval inbox | oldest first | read-only'
```
