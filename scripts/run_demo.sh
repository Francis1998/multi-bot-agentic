#!/usr/bin/env bash
set -euo pipefail

if (( $# > 1 )); then
  echo "usage: $0 [new-output-directory]" >&2
  exit 2
fi

root=$(cd -- "$(dirname -- "$0")/.." && pwd)
out=${1:-demo-output/release-review-$(python -c 'from uuid import uuid4; print(uuid4().hex[:8])')}
mkdir -p -- "$(dirname -- "$out")"
if ! mkdir -- "$out"; then
  echo "Choose a new output directory; existing review evidence is never replaced." >&2
  exit 2
fi

export PYTHONPATH="$root/src" MULTIBOT_FAKE_TOOL=checklist MULTIBOT_FAKE_MODEL=fake
cli() { python -m multi_bot_agentic.cli "$@"; }
log="$out/runs.sqlite"
crew="$root/examples/bots/release-crew.json"
review=(--event-log "$log" --run-id rollback)

echo "1. Record the launch rehearsal; keep it unchanged for comparison."
cli run --event-log "$log" --run-id launch --provider fake --max-steps 6 \
  --goal "Launch the billing portal" >/dev/null

echo "2. Branch after the first model call. The planner must request approval before running checklist."
status=0
cli fork --event-log "$log" --run-id launch --at-step 1 --new-run-id rollback \
  --goal "Rehearse a billing portal rollback" --bot planner --bots "$crew" \
  --require-approval checklist --provider fake --max-steps 8 \
  --output-schema "$root/examples/structured-output/launch-plan.schema.json" >/dev/null || status=$?
if [[ $status != 3 ]]; then
  echo "Expected awaiting_approval (exit 3), got exit $status." >&2
  exit 1
fi
cli approvals list "${review[@]}"

echo "3. Simulate a local reviewer editing the checklist subject. Resume with the planner's tool scope."
cli approve "${review[@]}" --by local-reviewer --reason "Checklist draft only" \
  --args '{"text":"the previous billing portal version"}' >/dev/null
cli resume "${review[@]}" --bots "$crew" --provider fake --max-steps 8 --output-file "$out/plan.json" >/dev/null

echo "4. Read the audit trail and export the evidence. No provider runs in this step."
cli history "${review[@]}"
cli report "${review[@]}" >"$out/report.json"
cli trace "${review[@]}" --format mermaid --output "$out/trace.mmd"
cat -- "$out/plan.json"
printf '\nReview packet: %s (runs.sqlite, plan.json, report.json, trace.mmd)\n' "$out"
