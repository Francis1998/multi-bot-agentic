#!/usr/bin/env bash
set -euo pipefail

ruff check .
ruff format --check .
mypy src tests
pytest
rm -f /tmp/multi-bot-agentic-check.sqlite
PYTHONPATH=src python -m multi_bot_agentic.cli run \
  --goal "Create a launch checklist for an AI agent platform" \
  --provider fake \
  --max-steps 5 \
  --run-id check-smoke \
  --event-log /tmp/multi-bot-agentic-check.sqlite
PYTHONPATH=src python -m multi_bot_agentic.cli replay \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --event-type decision \
  --format text
PYTHONPATH=src python -m multi_bot_agentic.cli report \
  --event-log /tmp/multi-bot-agentic-check.sqlite
PYTHONPATH=src python -m multi_bot_agentic.cli trace \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --format otlp-json
PYTHONPATH=src python -m multi_bot_agentic.cli trace \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --format mermaid
PYTHONPATH=src python -m multi_bot_agentic.cli history \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --run-id check-smoke
# HTML page of the run: one file, no script, and no goal text unless --include-content is given.
PYTHONPATH=src python -m multi_bot_agentic.cli view \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --run-id check-smoke \
  --output /tmp/multi-bot-agentic-check.sqlite.html
grep -q "Content-Security-Policy" /tmp/multi-bot-agentic-check.sqlite.html
if grep -q -e "<script" -e "Create a launch checklist" /tmp/multi-bot-agentic-check.sqlite.html; then
  echo "error: the HTML view holds a script or the goal" >&2
  exit 1
fi
PYTHONPATH=src python -m multi_bot_agentic.cli fork \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --run-id check-smoke \
  --at-step 1 \
  --new-run-id check-smoke-fork \
  --goal "Create a rollback checklist for an AI agent platform" \
  --provider fake \
  --max-steps 6
PYTHONPATH=src python -m multi_bot_agentic.cli report \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --run-id check-smoke-fork
PYTHONPATH=src python -m multi_bot_agentic.cli trace \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --run-id check-smoke-fork \
  --format mermaid
# Human-in-the-loop interrupt: the run pauses before the gated tool (exit 3), a human approves, resume finishes it.
status=0
PYTHONPATH=src python -m multi_bot_agentic.cli run \
  --goal "Create a launch checklist for an AI agent platform" \
  --provider fake \
  --run-id check-hitl \
  --require-approval checklist \
  --event-log /tmp/multi-bot-agentic-check.sqlite || status=$?
test "$status" -eq 3
PYTHONPATH=src python -m multi_bot_agentic.cli approvals list \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --run-id check-hitl
PYTHONPATH=src python -m multi_bot_agentic.cli approve \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --run-id check-hitl \
  --by check-script \
  --reason "smoke test"
PYTHONPATH=src python -m multi_bot_agentic.cli resume \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --run-id check-hitl
PYTHONPATH=src python -m multi_bot_agentic.cli replay \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --run-id check-hitl \
  --event-type approval_decision \
  --format text
# Structured output: the fake provider's first answer is plain text, so one correction round runs
# before the JSON validates and is written to the output file; with no correction rounds the run exits 4.
rm -f /tmp/multi-bot-agentic-check.sqlite.output.json
PYTHONPATH=src python -m multi_bot_agentic.cli run \
  --goal "Plan the agent launch" \
  --provider fake \
  --run-id check-output \
  --output-schema examples/structured-output/launch-plan.schema.json \
  --output-file /tmp/multi-bot-agentic-check.sqlite.output.json \
  --event-log /tmp/multi-bot-agentic-check.sqlite
python -m json.tool /tmp/multi-bot-agentic-check.sqlite.output.json
PYTHONPATH=src python -m multi_bot_agentic.cli replay \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --run-id check-output \
  --event-type output_validation_failed \
  --format text
status=0
PYTHONPATH=src python -m multi_bot_agentic.cli run \
  --goal "Plan the agent launch" \
  --provider fake \
  --run-id check-output-invalid \
  --output-schema examples/structured-output/launch-plan.schema.json \
  --output-retries 0 \
  --event-log /tmp/multi-bot-agentic-check.sqlite || status=$?
test "$status" -eq 4
# Usage limits: the run stops at its token limit (exit 5), resume with a higher limit finishes it.
status=0
PYTHONPATH=src python -m multi_bot_agentic.cli run \
  --goal "Create a launch checklist for an AI agent platform" \
  --provider fake \
  --run-id check-usage \
  --max-total-tokens 100 \
  --event-log /tmp/multi-bot-agentic-check.sqlite || status=$?
test "$status" -eq 5
PYTHONPATH=src python -m multi_bot_agentic.cli resume \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --run-id check-usage \
  --max-total-tokens 100000
PYTHONPATH=src python -m multi_bot_agentic.cli replay \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --run-id check-usage \
  --event-type llm_usage \
  --format text
PYTHONPATH=src python -m multi_bot_agentic.cli report \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --run-id check-usage
# Fallback providers: HTTP 503 moves each failed call to the second offline provider (exit 0); HTTP 401 stops
# the run without trying it (exit 2).
MULTIBOT_FAKE_FAILURES=503,429 PYTHONPATH=src python -m multi_bot_agentic.cli run \
  --goal "Create a launch checklist for an AI agent platform" \
  --provider fake \
  --fallback-provider fake_backup \
  --run-id check-fallback \
  --event-log /tmp/multi-bot-agentic-check.sqlite
fallbacks=$(PYTHONPATH=src python -m multi_bot_agentic.cli replay \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --run-id check-fallback \
  --event-type llm_attempt_failed \
  --format text)
grep "status=503 usage_reported=false next=fake_backup" <<< "$fallbacks"
grep "status=429 usage_reported=false next=fake_backup" <<< "$fallbacks"
status=0
MULTIBOT_FAKE_FAILURES=401 PYTHONPATH=src python -m multi_bot_agentic.cli run \
  --goal "Create a launch checklist for an AI agent platform" \
  --provider fake \
  --fallback-provider fake_backup \
  --run-id check-fallback-refused \
  --event-log /tmp/multi-bot-agentic-check.sqlite || status=$?
test "$status" -eq 2
# Long-term memory: run 1 stores a fact, run 2 recalls it, the read is recorded, and a fork reuses it.
rm -f /tmp/multi-bot-agentic-check.sqlite.memory /tmp/multi-bot-agentic-check.sqlite.memory-wal \
  /tmp/multi-bot-agentic-check.sqlite.memory-shm
MULTIBOT_FAKE_TOOL=memory_put PYTHONPATH=src python -m multi_bot_agentic.cli run \
  --goal "Remember: the user prefers concise answers as Markdown tables" \
  --provider fake \
  --run-id check-memory-1 \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --memory-db /tmp/multi-bot-agentic-check.sqlite.memory
recalled=$(MULTIBOT_FAKE_TOOL=memory_search PYTHONPATH=src python -m multi_bot_agentic.cli run \
  --goal "How does the user like answers formatted?" \
  --provider fake \
  --run-id check-memory-2 \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --memory-db /tmp/multi-bot-agentic-check.sqlite.memory)
grep "recalled from memory" <<< "$recalled"
PYTHONPATH=src python -m multi_bot_agentic.cli memory search "markdown tables" \
  --memory-db /tmp/multi-bot-agentic-check.sqlite.memory
# Prints the search mode on stderr: fts5 where this Python's SQLite has FTS5, else like.
PYTHONPATH=src python -m multi_bot_agentic.cli memory list \
  --memory-db /tmp/multi-bot-agentic-check.sqlite.memory
PYTHONPATH=src python -m multi_bot_agentic.cli replay \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --run-id check-memory-2 \
  --event-type memory_read \
  --format text
forked=$(MULTIBOT_FAKE_TOOL=memory_search PYTHONPATH=src python -m multi_bot_agentic.cli fork \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --run-id check-memory-2 \
  --at-step 0 \
  --new-run-id check-memory-2-fork \
  --provider fake \
  --memory-db /tmp/multi-bot-agentic-check.sqlite.memory)
grep "recalled from memory" <<< "$forked"
PYTHONPATH=src python -m multi_bot_agentic.cli report \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --run-id check-memory-2-fork

# Guardrails: a guardrail rejects a tool call outside docs/ and the model re-plans (exit 0); an output
# tripwire stops a run whose final answer carries an email address (exit 6).
MULTIBOT_FAKE_TOOL=readonly_file PYTHONPATH=src python -m multi_bot_agentic.cli run \
  --goal "../.env" \
  --provider fake \
  --run-id check-guardrails \
  --guardrails examples/guardrails/guardrails.json \
  --event-log /tmp/multi-bot-agentic-check.sqlite
status=0
PYTHONPATH=src python -m multi_bot_agentic.cli run \
  --goal "Plan the launch and send the plan to ops@example.com" \
  --provider fake \
  --run-id check-guardrails-tripped \
  --guardrails examples/guardrails/guardrails.json \
  --output-schema examples/structured-output/launch-plan.schema.json \
  --event-log /tmp/multi-bot-agentic-check.sqlite || status=$?
test "$status" -eq 6
PYTHONPATH=src python -m multi_bot_agentic.cli replay \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --run-id check-guardrails-tripped \
  --event-type guardrail_result \
  --format text

# Agent Skills: validate the example, load it in a run, and fork the run without the directory (recorded text).
PYTHONPATH=src python -m multi_bot_agentic.cli skills validate examples/skills
MULTIBOT_FAKE_TOOL=load_skill PYTHONPATH=src python -m multi_bot_agentic.cli run \
  --goal "Write the release notes for 2.4" \
  --provider fake \
  --run-id check-skills \
  --skills examples/skills \
  --event-log /tmp/multi-bot-agentic-check.sqlite
MULTIBOT_FAKE_TOOL=load_skill PYTHONPATH=src python -m multi_bot_agentic.cli fork \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --run-id check-skills \
  --at-step 0 \
  --new-run-id check-skills-fork \
  --provider fake
skill_loads=$(PYTHONPATH=src python -m multi_bot_agentic.cli replay \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --run-id check-skills-fork \
  --event-type skill_load \
  --format text)
grep "source=recorded from=check-skills#" <<< "$skill_loads"

# A2A server: another agent's message (curl) starts one durable run; Ctrl+C stops the server cleanly (exit 0).
a2a_ready=/tmp/multi-bot-agentic-check.sqlite.a2a
: > "$a2a_ready"
env -u MULTIBOT_A2A_TOKEN PYTHONPATH=src python -m multi_bot_agentic.cli a2a serve \
  --port 0 \
  --provider fake \
  --event-log /tmp/multi-bot-agentic-check.sqlite > "$a2a_ready" &
a2a_pid=$!
trap 'kill "$a2a_pid" 2>/dev/null || true' EXIT
until grep -q "serving at" "$a2a_ready"; do
  kill -0 "$a2a_pid"
  sleep 0.1
done
a2a_url=$(sed -E 's/.*serving at ([^ ]+) .*/\1/' "$a2a_ready")
curl -sf --max-time 20 "${a2a_url}.well-known/agent-card.json" | grep '"protocolVersion": "1.0"'
a2a_task=$(curl -sf --max-time 20 "$a2a_url" -H 'Content-Type: application/json' -H 'A2A-Version: 1.0' -d '{
  "jsonrpc": "2.0", "id": 1, "method": "SendMessage",
  "params": {"message": {"messageId": "check", "role": "ROLE_USER", "parts": [{"text": "Plan the launch"}]}}}')
grep "TASK_STATE_COMPLETED" <<< "$a2a_task"
kill -INT "$a2a_pid"
wait "$a2a_pid"
trap - EXIT
PYTHONPATH=src python -m multi_bot_agentic.cli report \
  --event-log /tmp/multi-bot-agentic-check.sqlite \
  --run-id "$(python -c 'import json, sys; print(json.loads(sys.argv[1])["result"]["task"]["id"])' "$a2a_task")"
