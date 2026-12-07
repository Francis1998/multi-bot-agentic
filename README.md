# multi-bot-agentic

An auditable Python runner for multi-bot agents. Models propose actions; a deterministic
decision engine checks the bot's tool scope and records each decision in SQLite.

![Rollback rehearsal: the planner pauses before checklist, a local reviewer edits and approves its input, and resume produces a validated plan alongside the original launch history.](assets/demo/gated-rollback.gif)

[Read the animation as text](docs/demo/README.md#rollback-rehearsal) ·
[Drive the approval yourself](docs/use-cases/USE-CASE-gated-rollback.md#drive-the-gate-yourself)

## Run the rollback rehearsal

You already have a launch checklist. Can a planner draft a **different** checklist for rolling
back the billing portal, keep the launch run intact, and prove which change a reviewer approved?

From the checkout, with Bash and Python 3.10+ (`python` on `PATH`), run:

```bash
bash scripts/run_demo.sh
```

No install, API key, `.env`, or network is needed. Start with default `MULTIBOT_*` safety
settings. The script uses a deterministic fake provider and plays the reviewer locally; **nothing is deployed**.
The tool, approval checkpoint, schema validation, and event log are real.

1. **Pause.** The script forks `launch` after step 1. The `planner` bot requests `checklist`;
   the `rollback` run stops in `awaiting_approval` with no tool result.
2. **Approve.** The reviewer changes the input to “the previous billing portal version.”
   Approval records the edit. It doesn't run the tool.
3. **Resume.** A new process restores the planner's scope and executes the approved call once.
   The first answer fails the JSON schema; a correction produces the plan.

Look for this line in the run history:

```text
run rollback: succeeded after 7 steps (provider fake)
```

## Inspect the result

The script prints a fresh `demo-output/release-review-…/` path each time. Start with the plan,
then follow the edit back to the decision that authorized it:

| File | Look for |
| --- | --- |
| `plan.json` | First step: **Define scope for the previous billing portal version**. |
| `report.json` | The edited approval, one successful `checklist` call, and two validation attempts. |
| `trace.mmd` | A Mermaid sequence diagram: the approval comes **before** the tool. |
| `runs.sqlite` | Both `launch` and `rollback`; `replay` reads their recorded decisions without a model. |

The [reviewer walkthrough](docs/use-cases/USE-CASE-gated-rollback.md#inspect-the-evidence)
shows the replay commands and maps the output to the code. The decisions are repeatable;
IDs and timestamps aren't. Treat logs from non-demo runs as private working data.

## More offline demos

- [Remember a preference across runs](docs/guides/LONG_TERM_MEMORY_GUIDE.md#quickstart).
  Store it, recall it, then edit it: a fork can still show what the earlier run actually read.
- [Reject a tool request before it runs](docs/guides/GUARDRAILS_GUIDE.md#quickstart).
  A guardrail refuses an out-of-scope file read; a separate output check stops a plan containing personal data.
- [Search release notes with a local MCP tool](docs/use-cases/USE-CASE-mcp-release-readiness.md).
  Compare a lookup from the bundled stdio server with a request the allowlist refuses.

## Learn more

- [Quickstart](docs/QUICKSTART.md) — install the CLI, run tests, or try a usage limit.
- [Provider setup and model defaults](docs/CONFIGURATION.md#current-model-stack) — optional live adapters.
- [Architecture](docs/ARCHITECTURE.md) and [safety boundaries](docs/SAFETY.md) — how rules, states, and tools fit together.
- [Contributing](CONTRIBUTING.md) · [CI](.github/workflows/ci.yml) · [MIT license](LICENSE)
