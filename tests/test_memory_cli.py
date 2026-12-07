"""CLI tests for long-term memory: the --memory-* run flags, the memory commands, replay, and report."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from multi_bot_agentic.cli import main
from multi_bot_agentic.memory import MemoryStore

FACT = "Remember: the user prefers concise answers as Markdown tables"


def _run(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    tool: str,
    goal: str,
    run_id: str,
    *extra: str,
) -> tuple[int, dict[str, object], str]:
    monkeypatch.setenv("MULTIBOT_FAKE_TOOL", tool)
    code = main(
        [
            "run",
            "--goal",
            goal,
            "--provider",
            "fake",
            "--event-log",
            str(tmp_path / "runs.sqlite"),
            "--run-id",
            run_id,
            "--memory-db",
            str(tmp_path / "memory.sqlite"),
            *extra,
        ]
    )
    captured = capsys.readouterr()
    return code, json.loads(captured.out) if captured.out.strip() else {}, captured.err


def _memory(capsys: pytest.CaptureFixture[str], tmp_path: Path, *args: str) -> tuple[int, str, str]:
    code = main(["memory", args[0], "--memory-db", str(tmp_path / "memory.sqlite"), *args[1:]])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


@pytest.fixture(autouse=True)
def _clean_memory_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "MULTIBOT_MEMORY_DB",
        "MULTIBOT_MEMORY_NAMESPACE",
        "MULTIBOT_MEMORY_READ",
        "MULTIBOT_MEMORY_WRITE",
        "MULTIBOT_MEMORY_TTL_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)


def test_two_runs_share_memory_and_replay_shows_the_recorded_read(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, first, _ = _run(capsys, monkeypatch, tmp_path, "memory_put", FACT, "run-1")
    assert (code, first["state"]) == (0, "succeeded")
    code, second, _ = _run(capsys, monkeypatch, tmp_path, "memory_search", "How should answers look?", "run-2")
    assert second["answer"] == f"recalled from memory: {FACT}"

    assert main(["replay", "--event-log", str(tmp_path / "runs.sqlite"), "--run-id", "run-2", "--format", "text"]) == 0
    replay = capsys.readouterr().out
    assert "memory_read op=search ns=default status=ok hits=1 source=live" in replay
    assert main(["replay", "--event-log", str(tmp_path / "runs.sqlite"), "--run-id", "run-1", "--format", "text"]) == 0
    assert "memory_write op=put ns=default status=created key=m-" in capsys.readouterr().out

    assert main(["report", "--event-log", str(tmp_path / "runs.sqlite")]) == 0
    reports = {run["run_id"]: run for run in json.loads(capsys.readouterr().out)["runs"]}
    assert reports["run-1"]["memory"]["writes"] == 1
    assert (reports["run-2"]["memory"]["reads"], reports["run-2"]["memory"]["hits"]) == (1, 1)
    assert reports["run-2"]["memory"]["config"]["namespace"] == "default"


def test_fork_cli_reuses_the_recorded_read(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _run(capsys, monkeypatch, tmp_path, "memory_put", FACT, "run-1")
    _, original, _ = _run(capsys, monkeypatch, tmp_path, "memory_search", "How should answers look?", "run-2")
    key = MemoryStore(tmp_path / "memory.sqlite").list_items()[0].key
    assert _memory(capsys, tmp_path, "delete", key, "--purge")[0] == 0

    code = main(
        [
            "fork",
            "--event-log",
            str(tmp_path / "runs.sqlite"),
            "--run-id",
            "run-2",
            "--at-step",
            "0",
            "--new-run-id",
            "run-2-fork",
            "--provider",
            "fake",
            "--memory-db",
            str(tmp_path / "memory.sqlite"),
        ]
    )
    forked = json.loads(capsys.readouterr().out)
    assert (code, forked["answer"]) == (0, original["answer"])
    assert main(["report", "--event-log", str(tmp_path / "runs.sqlite"), "--run-id", "run-2-fork"]) == 0
    assert json.loads(capsys.readouterr().out)["runs"][0]["memory"]["recorded_reads"] == 1


def test_scope_flags_and_refused_writes(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, result, _ = _run(
        capsys,
        monkeypatch,
        tmp_path,
        "memory_put",
        FACT,
        "scoped",
        "--memory-namespace",
        "runs/{run}",
        "--memory-write",
        "runs/{run}",
        "--memory-ttl-seconds",
        "3600",
    )
    assert code == 0
    assert str(result["answer"]).startswith("Stored memory runs/scoped#m-")
    item = MemoryStore(tmp_path / "memory.sqlite").list_items()[0]
    assert item.expires_at is not None

    monkeypatch.setenv("MULTIBOT_MEMORY_WRITE", "archive")
    code, refused, _ = _run(capsys, monkeypatch, tmp_path, "memory_put", FACT, "refused")
    assert refused["answer"] == "memory_put refused: namespace default is outside the write scope (archive)"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--memory-namespace", "x"], "--memory-namespace needs --memory-db PATH (or MULTIBOT_MEMORY_DB)"),
        (["--memory-db", "RUNS"], "is the event log or one of its SQLite files; keep long-term memory in its own file"),
        (["--memory-db", "RUNS-WAL"], "is the event log or one of its SQLite files"),
        (["--memory-db", "MEMORY", "--memory-read", "bad pattern"], "may only use letters"),
        (["--memory-db", "MEMORY", "--memory-namespace", "a/{user}"], "unknown placeholder(s): user"),
    ],
)
def test_invalid_memory_flags_are_refused_before_running(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, args: list[str], message: str
) -> None:
    runs = tmp_path / "runs.sqlite"
    resolved = [
        {"RUNS": str(runs), "RUNS-WAL": f"{runs}-wal", "MEMORY": str(tmp_path / "m.sqlite")}.get(item, item)
        for item in args
    ]
    code = main(["run", "--goal", "g", "--provider", "fake", "--event-log", str(runs), "--run-id", "x", *resolved])
    assert code == 2
    assert message in capsys.readouterr().err
    assert not (tmp_path / "m.sqlite").exists()


def test_memory_commands_round_trip(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code, out, _ = _memory(
        capsys,
        tmp_path,
        "put",
        "--namespace",
        "users/alice",
        "--key",
        "format",
        "--text",
        "Prefers tables; reach her at alice@example.com",
        "--metadata",
        '{"source": "onboarding"}',
        "--by",
        "ops",
    )
    put = json.loads(out)
    assert (code, put["status"], put["item"]["text"]) == (0, "created", "Prefers tables; reach her at [EMAIL]")
    assert put["redactions"] == {"count": 1, "categories": ["email"]}
    assert put["item"]["provenance"] == {"source": "cli", "by": "ops"}
    _memory(capsys, tmp_path, "put", "--namespace", "users/alice", "--key", "format", "--text", "Prefers lists")

    code, out, err = _memory(capsys, tmp_path, "list")
    assert code == 0
    assert out.startswith("users/alice#format v2 ")
    assert "1 memory (search: " in err
    code, out, _ = _memory(capsys, tmp_path, "list", "--format", "json")
    assert [item["key"] for item in json.loads(out)["items"]] == ["format"]

    code, out, _ = _memory(capsys, tmp_path, "search", "lists", "--namespace", "users")
    assert out.splitlines()[0].startswith("1. users/alice#format v2 score=")
    assert " via cli at " in out
    code, out, _ = _memory(capsys, tmp_path, "search", "lists", "--format", "json")
    assert json.loads(out)["hits"][0]["rank"] == 1

    code, out, _ = _memory(capsys, tmp_path, "show", "format", "--namespace", "users/alice")
    assert "history:" in out
    assert "put v1" in out and "put v2" in out
    code, out, _ = _memory(capsys, tmp_path, "show", "format", "--namespace", "users/alice", "--format", "json")
    assert [entry["version"] for entry in json.loads(out)["history"]] == [1, 2]

    export_path = tmp_path / "export.jsonl"
    assert _memory(capsys, tmp_path, "export", "--output", str(export_path))[0] == 0
    assert json.loads(export_path.read_text(encoding="utf-8").splitlines()[0])["key"] == "format"

    code, out, _ = _memory(capsys, tmp_path, "delete", "format", "--namespace", "users/alice")
    assert (code, json.loads(out)["deleted"]) == (0, True)
    code, _, err = _memory(capsys, tmp_path, "delete", "format", "--namespace", "users/alice")
    assert (code, err.strip()) == (2, "error: no memory users/alice#format to delete")
    code, out, _ = _memory(capsys, tmp_path, "show", "format", "--namespace", "users/alice")
    assert "(deleted)" in out and "delete v3" in out

    code, out, _ = _memory(capsys, tmp_path, "import", str(export_path), "--by", "restore")
    assert json.loads(out)["created"] == 1
    code, out, _ = _memory(capsys, tmp_path, "prune", "--dry-run")
    assert json.loads(out) == {"dry_run": True, "pruned": [], "history_entries": 0, "wal_cleared": None}


def test_memory_commands_report_errors(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code, _, err = _memory(capsys, tmp_path, "list")
    assert (code, err.strip()) == (2, f"error: memory store not found: {tmp_path / 'memory.sqlite'}")
    assert not (tmp_path / "memory.sqlite").exists()
    assert main(["memory", "list"]) == 2
    assert "memory needs --memory-db PATH" in capsys.readouterr().err

    code, _, err = _memory(capsys, tmp_path, "put", "--text", "x", "--metadata", "{bad")
    assert code == 2 and "--metadata is not valid JSON" in err
    code, _, err = _memory(capsys, tmp_path, "put", "--text", "x", "--key", "555-123-4567")
    assert code == 2 and "personal data" in err
    code, _, err = _memory(capsys, tmp_path, "put", "--text", "x", "--namespace", "runs/{run}")
    assert code == 2 and "only expand inside runs" in err
    code, _, err = _memory(capsys, tmp_path, "search", "?!")
    assert code == 2 and "no words" in err
    code, _, err = _memory(capsys, tmp_path, "show", "missing")
    assert (code, err.strip()) == (2, "error: no memory default#missing")
    bad = tmp_path / "bad.jsonl"
    bad.write_text('{"namespace": "a", "key": "k", "text": "ok"}\nnot json\n', encoding="utf-8")
    code, _, err = _memory(capsys, tmp_path, "import", str(bad))
    assert code == 2 and "line 2 is not valid JSON" in err
    not_db = tmp_path / "not-a-db.sqlite"
    not_db.write_text("plain text", encoding="utf-8")
    assert main(["memory", "list", "--memory-db", str(not_db)]) == 2
    assert "cannot open memory store" in capsys.readouterr().err


def test_fork_dry_run_never_creates_the_memory_store(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _run(capsys, monkeypatch, tmp_path, "memory_put", FACT, "run-1")
    unused = tmp_path / "unused-memory.sqlite"
    code = main(
        [
            "fork",
            "--event-log",
            str(tmp_path / "runs.sqlite"),
            "--run-id",
            "run-1",
            "--at-step",
            "0",
            "--new-run-id",
            "would-be",
            "--provider",
            "fake",
            "--memory-db",
            str(unused),
            "--memory-write",
            "agents/{bot}",
            "--dry-run",
        ]
    )
    assert code == 0
    assert json.loads(capsys.readouterr().out)["dry_run"] is True
    assert not unused.exists()


def test_export_refuses_to_overwrite_the_store(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    _memory(capsys, tmp_path, "put", "--key", "k", "--text", "keep me")
    store_path = tmp_path / "memory.sqlite"
    for target in (store_path, Path(f"{store_path}-wal")):
        code, _, err = _memory(capsys, tmp_path, "export", "--output", str(target))
        assert code == 2
        assert "is the memory store or one of its SQLite files" in err
    code, out, _ = _memory(capsys, tmp_path, "list")
    assert code == 0 and "keep me" in out


# Review round 1 (PR #365): files run, resume, and fork must never overwrite, and fail-closed scopes.

SCHEMA = str(Path(__file__).resolve().parents[1] / "examples" / "structured-output" / "launch-plan.schema.json")


def test_output_file_may_not_be_the_memory_store(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    memory = tmp_path / "memory.sqlite"
    _memory(capsys, tmp_path, "put", "--key", "k", "--text", "keep me")
    code, _, err = _run(
        capsys,
        monkeypatch,
        tmp_path,
        "checklist",
        "Plan the launch",
        "out",
        "--output-schema",
        SCHEMA,
        "--output-file",
        str(memory),
    )
    assert code == 2
    assert "is the memory store or one of its SQLite files" in err
    monkeypatch.setenv("MULTIBOT_FAKE_TOOL", "checklist")
    runs = str(tmp_path / "runs.sqlite")
    assert (
        main(
            [
                "run",
                "--goal",
                "Plan the launch",
                "--provider",
                "fake",
                "--event-log",
                runs,
                "--run-id",
                "done",
                "--output-schema",
                SCHEMA,
            ]
        )
        == 0
    )
    capsys.readouterr()
    monkeypatch.setenv("MULTIBOT_MEMORY_DB", str(memory))
    assert main(["resume", "--run-id", "done", "--event-log", runs, "--output-file", f"{memory}-wal"]) == 2
    assert "is the memory store or one of its SQLite files" in capsys.readouterr().err
    assert main(["resume", "--run-id", "done", "--event-log", runs, "--output-file", str(memory)]) == 2
    capsys.readouterr()
    assert _memory(capsys, tmp_path, "show", "k")[0] == 0


def test_a_blank_scope_variable_fails_closed(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MULTIBOT_MEMORY_WRITE", " , ")
    code, _, err = _run(capsys, monkeypatch, tmp_path, "memory_put", FACT, "blank")
    assert code == 2
    assert "MULTIBOT_MEMORY_WRITE has no namespace or pattern" in err


def test_memory_commands_refuse_an_event_log(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _run(capsys, monkeypatch, tmp_path, "memory_put", FACT, "run-1")
    runs = tmp_path / "runs.sqlite"
    before = runs.read_bytes()
    assert main(["memory", "list", "--memory-db", str(runs)]) == 2
    assert "is not a memory store" in capsys.readouterr().err
    assert runs.read_bytes() == before


def test_export_refuses_the_wal_of_a_symlinked_store(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    real = tmp_path / "real.sqlite"
    assert main(["memory", "put", "--memory-db", str(real), "--key", "k", "--text", "keep me"]) == 0
    alias = tmp_path / "alias.sqlite"
    alias.symlink_to(real)
    capsys.readouterr()
    code = main(["memory", "export", "--memory-db", str(alias), "--output", f"{real}-wal"])
    assert code == 2
    assert "is the memory store or one of its SQLite files" in capsys.readouterr().err


# Post-merge review (PR #365): filesystem errors, and memory store aliases checked before the event log opens.


def test_a_memory_store_that_cannot_be_created_is_an_error(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")
    database = str(blocker / "memory.sqlite")
    assert main(["memory", "put", "--memory-db", database, "--key", "k", "--text", "t"]) == 2
    assert f"cannot open memory store {database}" in capsys.readouterr().err
    runs = str(tmp_path / "runs.sqlite")
    run = ["run", "--goal", "g", "--provider", "fake", "--event-log", runs, "--run-id", "x", "--memory-db", database]
    assert main(run) == 2
    assert f"cannot open memory store {database}" in capsys.readouterr().err


def test_export_to_a_directory_is_an_error(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    _memory(capsys, tmp_path, "put", "--key", "k", "--text", "keep me")
    code, _, err = _memory(capsys, tmp_path, "export", "--output", str(tmp_path))
    assert code == 2
    assert f"cannot write {tmp_path}" in err


ALIASED_COMMANDS = {
    "run": ["run", "--goal", "g", "--run-id", "run-2"],
    "resume": ["resume", "--run-id", "run-1"],
    "fork": ["fork", "--run-id", "run-1", "--at-step", "0", "--new-run-id", "fork-1"],
    "fork-dry-run": ["fork", "--run-id", "run-1", "--at-step", "0", "--new-run-id", "fork-1", "--dry-run"],
}


@pytest.mark.parametrize("command", sorted(ALIASED_COMMANDS))
@pytest.mark.parametrize("alias", ["same-file", "wal-path"])
def test_a_memory_store_alias_is_refused_before_the_event_log_is_opened(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, command: str, alias: str
) -> None:
    runs = tmp_path / "runs.sqlite"
    assert main(["run", "--goal", "g", "--provider", "fake", "--event-log", str(runs), "--run-id", "run-1"]) == 0
    memory = tmp_path / "memory.sqlite" if alias == "same-file" else Path(f"{runs}-wal")
    assert main(["memory", "put", "--memory-db", str(memory), "--key", "k", "--text", "keep me"]) == 0
    before = memory.read_bytes()
    capsys.readouterr()
    event_log = memory if alias == "same-file" else runs
    code = main(
        [*ALIASED_COMMANDS[command], "--provider", "fake", "--event-log", str(event_log), "--memory-db", str(memory)]
    )
    assert code == 2
    assert "is the event log or one of its SQLite files" in capsys.readouterr().err
    assert memory.is_file() and memory.read_bytes() == before
