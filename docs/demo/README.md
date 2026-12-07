# Demo assets — multi-bot-agentic

## Rollback rehearsal

The [README animation](../../assets/demo/gated-rollback.gif) shows four views of one offline billing
portal **checklist** rehearsal, not a recording of a deployment. In reading order:

1. **Pause:** event 35 records `awaiting_approval`. At step 3 the planner requests `checklist` with
   `Rehearse a billing portal rollback`; it hasn't run the tool.
2. **Approve:** event 37 records `local-reviewer` approving with reason `Checklist draft only` and
   edited input `the previous billing portal version`. This reviewer is played by the demo script.
3. **Resume:** the tool succeeds at event 40. Attempt 1 fails schema validation at event 67;
   attempt 2 yields `final_output` at event 98. Event 100 closes the seven-step run as `succeeded`.
4. **Inspect:** the first JSON plan step reads `Define scope for the previous billing portal version`.
   The fork contains 100 events, including 10 verified events inherited from the preserved `launch` run.

### Reproduce the visual

```bash
bash scripts/run_demo.sh demo-output/gif-source
python scripts/render_rollback_gif.py demo-output/gif-source
```

Use a new packet path. The [renderer](../../scripts/render_rollback_gif.py) reads the actual SQLite
events, CLI report, and validated plan. Headings and spacing are editorial; event numbers, the edit,
validation attempts, and plan text come from that packet. The renderer uses the repository's own
pixel-font, palette, and standard-library GIF encoder. No remote images, provider calls, or external
rendering service are involved. To operate the gate instead of replaying it, see the
[step-by-step walkthrough](../use-cases/USE-CASE-gated-rollback.md).

## Existing animations

The [Observe → Decide → Act overview](../demo.gif) is a separate illustration generated with
`python scripts/render_demo_gif.py` and `ffmpeg`. [Other feature recordings](../../assets/demo/)
cover MCP tools, run forks, structured output, and usage limits.
