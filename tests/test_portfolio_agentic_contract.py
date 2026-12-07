"""Portfolio: event log durability contract."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from multi_bot_agentic.event_log import SQLiteEventLog
from multi_bot_agentic.models import EventType, RunState


def test_event_log_append_list_roundtrip(tmp_path: Path) -> None:
    """Events append with monotonic seq and list by run_id."""
    log = SQLiteEventLog(tmp_path / "events.sqlite3")
    log.append("run-1", RunState.OBSERVING, EventType.OBSERVATION, {"step": 1})
    log.append("run-1", RunState.DECIDING, EventType.DECISION, {"step": 2})
    events = log.list_events("run-1")
    assert len(events) == 2
    assert events[0].seq == 1
    assert events[1].payload["step"] == 2
    log.close()


@pytest.mark.skipif(shutil.which("bash") is None, reason="the demo is a Bash script")
def test_release_review_demo_leaves_a_replayable_packet(tmp_path: Path) -> None:
    script = Path(__file__).resolve().parents[1] / "scripts/run_demo.sh"
    packet = tmp_path / "review packet"
    env = {
        "PATH": os.pathsep.join((str(Path(sys.executable).parent), os.defpath)),
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
    }
    args = ["bash", str(script), str(packet)]
    demo = subprocess.run(args, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    assert demo.returncode == 0, demo.stderr

    plan = json.loads((packet / "plan.json").read_text(encoding="utf-8"))
    (run,) = json.loads((packet / "report.json").read_text(encoding="utf-8"))["runs"]
    assert run["output"]["value"] == plan
    assert "previous billing portal version" in plan["steps"][0]
    assert run["lineage"]["parent"]["inherited_events_verified"]
    (gate,) = run["interrupts"]
    assert (gate["bot"], gate["decision"]["args_edited"], gate["executed"]) == ("planner", True, True)
    assert run["tool_calls"] == [{"tool": "checklist", "ok": True}]
    assert "sequenceDiagram" in (packet / "trace.mmd").read_text(encoding="utf-8")

    log = SQLiteEventLog(packet / "runs.sqlite")
    try:
        before = log.list_events()
        assert {event.run_id for event in before} == {"launch", "rollback"}
        again = subprocess.run(args, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
        assert again.returncode != 0 and log.list_events() == before
    finally:
        log.close()
