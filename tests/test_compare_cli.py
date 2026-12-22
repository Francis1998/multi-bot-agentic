"""Behavioral tests for comparing recorded decision paths without running either branch."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from multi_bot_agentic import cli
from multi_bot_agentic.event_log import SQLiteEventLog
from multi_bot_agentic.models import EventType, RunState


@pytest.fixture
def log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Path:
    for name in ("MULTIBOT_FAKE_TOOL", "MULTIBOT_MAX_STEPS", "MULTIBOT_CANCEL_FILE", "MULTIBOT_REQUIRE_APPROVAL"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "review #1?.sqlite"
    options = ["--provider", "fake", "--event-log", str(path), "--run-id", "base"]
    assert cli.main(["run", *options, "--goal", "Synthetic private goal"]) == 0
    fork = ["fork", *options, "--at-step", "1", "--new-run-id"]
    assert cli.main([*fork, "same"]) == 0
    assert cli.main([*fork, "short", "--max-steps", "2"]) == 0
    assert cli.main([*fork, "changed", "--goal", "Synthetic private revision"]) == 0
    capsys.readouterr()
    return path


def _compare(path: Path, left: str, right: str, *options: str) -> int:
    return cli.main(["compare", "--event-log", str(path), "--left", left, "--right", right, *options])


def test_real_forks_align_steps_not_event_offsets(
    log: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    before = {p.name: p.read_bytes() for p in log.parent.iterdir()}

    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("comparison must not initialize a writable log, provider, or tools")

    for name in ("SQLiteEventLog", "build_llm_adapter", "build_default_tools"):
        monkeypatch.setattr(cli, name, unexpected)
    assert _compare(log, "base", "same", "--fail-on-change") == 0
    assert "No differences" in capsys.readouterr().out
    assert _compare(log, "same", "changed", "--format", "json", "--fail-on-change") == 1
    output = capsys.readouterr().out
    assert "Synthetic private" not in output
    result = json.loads(output)
    assert result["left"]["parent_run_id"] == result["right"]["parent_run_id"] == "base"
    assert result["first_divergence_step"] == 2
    first = result["differences"][0]
    assert first["left"]["rule_id"] == "model.requested-tool"
    assert first["right"]["rule_id"] == "observe.new-user-goal"
    assert first["fields"] == ["action", "target", "rule_id", "outcome"]
    assert result["differences"][-1]["left"] is None
    assert {p.name: p.read_bytes() for p in log.parent.iterdir()} == before


def test_early_finish_does_not_change_inherited_directive(log: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _compare(log, "base", "short") == 0
    text = capsys.readouterr().out
    assert "First divergence: step 2" in text
    assert "model.requested-tool" in text and "model.done-or-budget" in text
    assert "Synthetic private" not in text
    assert _compare(log, "base", "short", "--format", "json") == 0
    result = json.loads(capsys.readouterr().out)
    assert [row["step"] for row in result["differences"]] == [2, 3, 4]
    assert result["differences"][1]["right"] is None


def test_state_only_change_before_first_decision(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "stopped.sqlite"
    with closing(SQLiteEventLog(path)) as events:
        for run in ("started", "blocked"):
            events.append(run, RunState.CREATED, EventType.RUN_CREATED, {})
        events.append("blocked", RunState.GUARDRAIL_TRIPPED, EventType.RUN_FAILED, {"reason": "private"})
    assert _compare(path, "started", "blocked", "--fail-on-change", "--format", "json") == 1
    result = json.loads(capsys.readouterr().out)
    assert result["right"]["final_state"] == "guardrail_tripped"
    assert result["first_divergence_step"] is None and result["differences"] == []
    assert not result["equal"]


def test_bad_inputs_are_errors_not_new_logs(log: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = log.parent / "missing" / "log.sqlite"
    assert _compare(missing, "base", "short") == 2
    assert not missing.parent.exists()
    assert _compare(log, "base", "unknown") == 2
    assert "unknown" in capsys.readouterr().err
    with closing(sqlite3.connect(log)) as db:
        db.execute("UPDATE events SET payload_json = '[]' WHERE run_id = 'short'")
        db.commit()
        assert _compare(log, "base", "short") == 2
        assert "WAL" in capsys.readouterr().err
    assert _compare(log, "base", "short") == 2
    captured = capsys.readouterr()
    assert not captured.out and "error:" in captured.err


@pytest.mark.parametrize("seq", [1, 2])
def test_damaged_fork_is_not_reported_as_a_match(log: Path, capsys: pytest.CaptureFixture[str], seq: int) -> None:
    with closing(sqlite3.connect(log)) as db:
        db.execute("UPDATE events SET payload_json = '{}' WHERE run_id = 'same' AND seq = ?", (seq,))
        db.commit()
    assert _compare(log, "base", "same") == 2
    captured = capsys.readouterr()
    assert not captured.out and "damaged" in captured.err


@pytest.mark.parametrize(("run_id", "seq"), [("same", 1), ("base", 2)])
def test_missing_event_is_an_input_error(log: Path, capsys: pytest.CaptureFixture[str], run_id: str, seq: int) -> None:
    with closing(sqlite3.connect(log)) as db:
        db.execute("DELETE FROM events WHERE run_id = ? AND seq = ?", (run_id, seq))
        db.commit()
    before = {p.name: p.read_bytes() for p in log.parent.iterdir()}
    assert _compare(log, "base", "same", "--format", "json", "--fail-on-change") == 2
    captured = capsys.readouterr()
    assert not captured.out and f"sequence {seq}" in captured.err and run_id in captured.err
    assert {p.name: p.read_bytes() for p in log.parent.iterdir()} == before


@pytest.mark.parametrize(
    "change",
    [
        {"target": ["Synthetic private target"]},
        {"action": "Synthetic private action"},
        {"action": "call_tool", "target": None},
        {"rationale": {"rule_id": 42}},
    ],
)
def test_malformed_decision_is_not_a_comparison(
    log: Path, capsys: pytest.CaptureFixture[str], change: dict[str, object]
) -> None:
    with closing(sqlite3.connect(log)) as db:
        seq, raw = db.execute(
            "SELECT seq, payload_json FROM events WHERE run_id = 'same' AND event_type = 'decision' ORDER BY seq DESC"
        ).fetchone()
        decision = json.loads(raw)
        assert decision["action"] == "finish"
        decision.update(change)
        db.execute("UPDATE events SET payload_json = ? WHERE run_id = 'same' AND seq = ?", (json.dumps(decision), seq))
        db.commit()
    before = {p.name: p.read_bytes() for p in log.parent.iterdir()}
    assert _compare(log, "base", "same", "--format", "json", "--fail-on-change") == 2
    captured = capsys.readouterr()
    assert not captured.out and "Synthetic private" not in captured.err
    assert "decision" in captured.err and "same" in captured.err and f"sequence {seq}" in captured.err
    assert {p.name: p.read_bytes() for p in log.parent.iterdir()} == before


def test_adjacent_decisions_cannot_hide_a_different_action(log: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with closing(sqlite3.connect(log)) as db:
        decisions = db.execute(
            "SELECT seq, payload_json FROM events WHERE run_id = 'base' AND event_type = 'decision' ORDER BY seq"
        ).fetchall()
        seq = decisions[-1][0]
        # Keep every sequence number, but put a model call immediately before the finish decision.
        db.execute(
            "UPDATE events SET event_type = 'decision', payload_json = ? WHERE run_id = 'base' AND seq = ?",
            (decisions[0][1], seq - 1),
        )
        db.commit()
    assert _compare(log, "base", "same", "--fail-on-change") == 2
    captured = capsys.readouterr()
    assert not captured.out and "decision" in captured.err
    assert "base" in captured.err and f"sequence {seq}" in captured.err
