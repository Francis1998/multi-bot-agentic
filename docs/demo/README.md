# Demo assets — multi-bot-agentic

## Live review packet

From the repository root:

```bash
bash scripts/run_demo.sh
```

The last line gives the fresh output directory: a SQLite log, a validated rollback checklist, a
report, and a Mermaid trace. Nothing is deployed. [Read the walkthrough](../use-cases/USE-CASE-gated-rollback.md)
to inspect the gate or run each CLI command separately.

## Existing animations

The [Observe → Decide → Act overview](../demo.gif) is an illustration, not a recording of the
rollback run. See [Quickstart](../QUICKSTART.md#regenerate-the-readme-gif) for its renderer and
[the feature demos](../../assets/demo/) for other examples.
