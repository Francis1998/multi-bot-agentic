"""Render four views of a real fake-provider rollback packet for the README (stdlib only)."""

from __future__ import annotations

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, NamedTuple

from render_guide_demos import BACKGROUND, BLUE, CYAN, GREEN, MUTED, TEXT, Canvas, crop, draw_window, encode_gif, plain

WIDTH, HEIGHT = 800, 270
ROOT = Path(__file__).resolve().parents[1]


class Event(NamedTuple):
    seq: int
    kind: str
    state: str
    data: dict[str, Any]


def render(packet: Path) -> bytes:
    (report,) = json.loads((packet / "report.json").read_text(encoding="utf-8"))["runs"]
    plan = json.loads((packet / "plan.json").read_text(encoding="utf-8"))
    parent = report["lineage"]["parent"]
    providers = {model["provider"] for model in report["usage"]["by_model"]}
    if report["run_id"] != "rollback" or providers != {"fake"} or plan != report["output"]["value"]:
        raise ValueError("expected the completed fake-provider packet from scripts/run_demo.sh")

    with closing(sqlite3.connect((packet / "runs.sqlite").resolve().as_uri() + "?mode=ro", uri=True)) as db:
        events = [
            Event(seq, kind, state, json.loads(payload))
            for seq, kind, state, payload in db.execute(
                "SELECT seq, event_type, state, payload_json FROM events WHERE run_id = ? ORDER BY seq",
                (report["run_id"],),
            )
        ]
    pause, approve, invalid, valid, done = (
        event
        for event in events
        if event.kind in {"interrupt", "approval_decision", "output_validation_failed", "final_output", "run_completed"}
    )
    (tool,) = [event for event in events if event.kind == "action_result" and event.data["kind"] == "tool"]
    if not (
        pause.seq < approve.seq < tool.seq
        and pause.data["interrupt_id"] == approve.data["interrupt_id"] == tool.data.get("interrupt_id")
        and approve.data["decision"] == "approved"
        and approve.data["args_edited"]
        and tool.data["ok"]
        and parent["inherited_events_verified"]
    ):
        raise ValueError("the packet does not show one approved tool call and intact launch history")

    screens = [
        (
            "Pause",
            f"#{pause.seq:03}  {pause.state}",
            f"Step {pause.data['step']}: {pause.data['bot']} requests {pause.data['tool']}",
            "Requested input",
            pause.data["arguments"]["text"],
            "Tool calls before approval: 0",
        ),
        (
            "Approve",
            f"#{approve.seq:03}  {approve.data['decision']} by {approve.data['decided_by']}",
            f"Reason: {approve.data['reason']}",
            "Edited input",
            approve.data["arguments"]["text"],
            "Approval is recorded. The tool has not run yet.",
        ),
        (
            "Resume",
            f"#{tool.seq:03}  {tool.data['tool']} returned ok",
            f"#{invalid.seq:03}  {invalid.kind} (attempt {invalid.data['attempt']})",
            "After correction",
            f"#{valid.seq:03}  {valid.kind} (attempt {valid.data['attempt']})",
            f"#{done.seq:03}  {done.state} after {done.data['steps']} steps",
        ),
        (
            "Inspect",
            "plan.json / steps[0]",
            plan["steps"][0],
            "runs.sqlite / rollback",
            f"{report['event_count']} events; {parent['inherited_events']} inherited from {parent['parent_run_id']}",
            "report.json + trace.mmd preserve the approval trail.",
        ),
    ]
    frames = []
    for number, (stage, headline, detail, label, value, note) in enumerate(screens, 1):
        canvas = Canvas(WIDTH, HEIGHT, BACKGROUND)
        draw_window(canvas, "Rollback rehearsal / fake provider")
        for y, line, ink in (
            (65, f"0{number} / 04   {stage.upper()}", CYAN),
            (98, headline, TEXT),
            (122, detail, TEXT),
            (159, label, MUTED),
            (185, value, GREEN),
            (226, note, MUTED),
        ):
            canvas.text(32, y, plain(line, ink))
        canvas.fill_rect(12, HEIGHT - 13, (WIDTH - 24) * number // len(screens), 3, BLUE)
        frames.append(crop(canvas, 0, 0, WIDTH, HEIGHT, 450))
    return encode_gif(WIDTH, HEIGHT, frames, "From scripts/run_demo.sh: rollback events, report.json and plan.json.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("packet", type=Path, help="fresh output directory from scripts/run_demo.sh")
    args = parser.parse_args()
    (ROOT / "assets/demo/gated-rollback.gif").write_bytes(render(args.packet))
