"""Run an offline Sub-Agent Delegation demo and render ``assets/demo/subagent-delegation.gif``."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from multi_bot_agentic.delegation import (  # noqa: E402
    SpecialistSpec,
    SubagentDelegationTool,
    delegation_tree,
    render_delegation_ascii,
    render_delegation_mermaid,
)
from multi_bot_agentic.event_log import SQLiteEventLog  # noqa: E402
from multi_bot_agentic.models import ModelOutput, ModelRequest, Usage  # noqa: E402
from multi_bot_agentic.runner import AgentRunner  # noqa: E402
from multi_bot_agentic.safety import SafetyPolicy  # noqa: E402
from multi_bot_agentic.tools.checklist import ChecklistTool  # noqa: E402
from multi_bot_agentic.tools.echo import EchoTool  # noqa: E402


class _DemoLLM:
    provider_name = "demo"

    def __init__(self, replies: list[str], model: str) -> None:
        self._replies = replies
        self._model = model
        self._idx = 0

    def complete(self, request: ModelRequest, timeout_seconds: float) -> ModelOutput:
        del request, timeout_seconds
        text = self._replies[min(self._idx, len(self._replies) - 1)]
        self._idx += 1
        return ModelOutput(
            provider=self.provider_name,
            text=text,
            raw={"model": self._model},
            usage=Usage(input_tokens=180, output_tokens=45, total_tokens=225),
            model=self._model,
        )


def run_demo() -> list[str]:
    """Execute a live manager -> planner -> writer delegation run and return transcript lines."""
    with tempfile.TemporaryDirectory(prefix="multibot-delegate-") as tmp:
        db = Path(tmp) / "runs.sqlite"
        log = SQLiteEventLog(db)
        writer = _DemoLLM(["TOOL:echo:Release v2.4 signed off", "DONE: Notes drafted."], "gpt-6.2-sol")
        planner = _DemoLLM(
            [
                "TOOL:checklist:Release v2.4 cutover",
                "TOOL:delegate:writer::Draft release notes",
                "DONE: Cutover checklist and notes ready.",
            ],
            "gpt-6.3-astra",
        )
        manager = _DemoLLM(
            [
                "TOOL:delegate:planner::Prepare v2.4 launch checklist and release notes",
                "DONE: Launch package verified across specialists.",
            ],
            "gpt-6.3-astra",
        )
        specialists = {
            "planner": SpecialistSpec(
                specialist_id="planner",
                name="Release Planner",
                allowed_tools=frozenset({"checklist", "delegate"}),
                max_steps=6,
                provider=planner,
            ),
            "writer": SpecialistSpec(
                specialist_id="writer",
                name="Technical Writer",
                allowed_tools=frozenset({"echo"}),
                max_steps=4,
                provider=writer,
            ),
        }
        base_tools = {"echo": EchoTool(), "checklist": ChecklistTool()}
        policy = SafetyPolicy(allowed_tools=frozenset({"delegate", "echo", "checklist"}), max_steps=6)
        delegate = SubagentDelegationTool(
            specialists=specialists,
            default_provider=manager,
            event_log=log,
            tool_registry=base_tools,
            safety_policy=policy,
            max_depth=2,
            parent_run_id="launch-v24",
        )
        runner = AgentRunner(
            provider=manager,
            event_log=log,
            tools={**base_tools, "delegate": delegate},
            safety_policy=policy,
        )
        result = runner.run(goal="Prepare v2.4 launch package", run_id="launch-v24")
        tree = delegation_tree(log, "launch-v24")
        ascii_tree = render_delegation_ascii(tree)
        mermaid = render_delegation_mermaid(tree)

        lines = [
            "$ python scripts/demo_subagent_delegation.py",
            f"run_id={result.run_id} state={result.state.value} steps={result.steps}",
            f"answer: {result.answer}",
            "$ # Delegation lineage reconstructed offline from SQLite event log:",
            *ascii_tree.splitlines(),
            "$ # Mermaid flowchart export:",
            *mermaid.strip().splitlines(),
        ]
        return lines


def main() -> int:
    transcript_lines = run_demo()
    for line in transcript_lines:
        print(line)
    txt_path = ROOT / "assets" / "demo" / "subagent-delegation.txt"
    gif_path = ROOT / "assets" / "demo" / "subagent-delegation.gif"
    txt_path.parent.mkdir(parents=True, exist_ok=True)
    txt_path.write_text("\n".join(transcript_lines) + "\n", encoding="utf-8")
    subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "render_terminal_gif.py"),
            str(txt_path),
            str(gif_path),
            "--title",
            "multi-bot-agentic: Deterministic Sub-Agent Delegation (Agents-as-Tools)",
        ],
        check=True,
    )
    print(f"Saved {gif_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
