"""``memory`` CLI commands and the ``--memory-*`` flags of ``run``, ``resume``, and ``fork``.

``memory list | search | show | put | delete | export | import | prune`` let a human inspect and edit the
long-term memory store that bots use through the ``memory_*`` tools. Human writes are redacted like bot
writes and recorded with ``source: cli`` (or ``import``) and the ``--by`` name in the item's history.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sqlite3
import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TextIO

from multi_bot_agentic.memory.store import (
    HistoryEntry,
    MemoryStore,
    MemoryStoreError,
    Provenance,
)
from multi_bot_agentic.memory.tools import (
    DEFAULT_NAMESPACE,
    DEFAULT_SEARCH_LIMIT,
    MemoryScope,
    MemoryToolkit,
)

MEMORY_DB_ENV = "MULTIBOT_MEMORY_DB"
MEMORY_DB_HELP = (
    "long-term memory SQLite file shared across runs (default: MULTIBOT_MEMORY_DB); enables the memory_search, "
    "memory_get, memory_put, and memory_delete tools"
)
# The ``--memory-*`` flags of run, resume, and fork: flag -> (environment variable, help).
MEMORY_FLAGS: dict[str, tuple[str, str]] = {
    "--memory-namespace": (
        "MULTIBOT_MEMORY_NAMESPACE",
        f"namespace memory tools use when a call names none (default {DEFAULT_NAMESPACE}; {{bot}} and {{run}} "
        "expand to the active bot and the run id)",
    ),
    "--memory-read": (
        "MULTIBOT_MEMORY_READ",
        "namespaces (or fnmatch patterns, with {bot}/{run}) bots may read, comma-separated, repeatable (default: all)",
    ),
    "--memory-write": (
        "MULTIBOT_MEMORY_WRITE",
        "namespaces (or patterns) bots may write and delete, comma-separated, repeatable (default: all)",
    ),
    "--memory-ttl-seconds": (
        "MULTIBOT_MEMORY_TTL_SECONDS",
        "forget bot writes after N seconds unless the call sets ttl_seconds (default: never)",
    ),
}
TEXT_PREVIEW_CHARS = 72


def add_memory_flags(parser: argparse.ArgumentParser) -> None:
    """Add ``--memory-db`` and the ``--memory-*`` scope flags to a ``run``/``resume``/``fork`` parser."""

    parser.add_argument("--memory-db", type=Path, default=None, metavar="PATH", help=MEMORY_DB_HELP)
    for flag, (_, text) in MEMORY_FLAGS.items():
        if flag == "--memory-ttl-seconds":
            parser.add_argument(flag, type=_positive_int, default=None, metavar="N", help=text)
        elif flag == "--memory-namespace":
            parser.add_argument(flag, default=None, metavar="NS", help=text)
        else:
            parser.add_argument(flag, action="append", default=None, metavar="NS[,NS]", help=text)


def open_memory(args: argparse.Namespace, event_log: Path, *, dry_run: bool = False) -> MemoryToolkit | None:
    """Open the long-term memory of a ``run``/``resume``/``fork``, or return ``None`` when it is off.

    ``--memory-db`` (else ``MULTIBOT_MEMORY_DB``) turns memory on; each ``--memory-*`` flag replaces its
    environment variable. With ``dry_run`` (``fork --dry-run``) the settings are checked and the tools are
    registered, but the store is a throwaway in-memory one, so the store file is never created or opened.

    Raises:
        ValueError: If a scope flag is given without a store, the store is the event log, a pattern or
            namespace is invalid, or the store cannot be opened.
    """

    database = args.memory_db or _env_path(MEMORY_DB_ENV)
    if database is None:
        given = [flag for flag in MEMORY_FLAGS if getattr(args, _dest(flag)) is not None]
        if given:
            raise ValueError(f"{given[0]} needs --memory-db PATH (or {MEMORY_DB_ENV})")
        return None
    check_memory_not_event_log(args, event_log)
    scope = scope_from_settings(
        namespace=args.memory_namespace,
        read=args.memory_read,
        write=args.memory_write,
        ttl_seconds=args.memory_ttl_seconds,
    )
    return MemoryToolkit(open_store(Path(":memory:") if dry_run else database), scope)


def check_memory_not_event_log(args: argparse.Namespace, event_log: Path) -> None:
    """Refuse a memory store (``--memory-db``, ``MULTIBOT_MEMORY_DB``) that is the event log or one of its SQLite files.

    Only paths are compared and nothing is opened, so ``run``, ``resume`` and ``fork`` call this before their
    first event-log access: opening the event log would write its tables into an aliased store, or delete a
    store at its ``-wal`` path.

    Raises:
        ValueError: If the two databases share a file.
    """

    database = getattr(args, "memory_db", None) or _env_path(MEMORY_DB_ENV)
    if database is None:
        return
    if any(_same_file(mine, theirs) for mine in _sqlite_files(database) for theirs in _sqlite_files(event_log)):
        raise ValueError(
            f"--memory-db {database} is the event log or one of its SQLite files; keep long-term memory in its own file"
        )


def check_output_not_memory(path: Path | None, args: argparse.Namespace, flag: str = "--output-file") -> None:
    """Refuse an output file that names the memory store (``--memory-db``, ``MULTIBOT_MEMORY_DB``) or its SQLite files.

    Raises:
        ValueError: If writing ``path`` would overwrite the memory store.
    """

    database = getattr(args, "memory_db", None) or _env_path(MEMORY_DB_ENV)
    if path is None or database is None:
        return
    if any(_same_file(path, candidate) for candidate in _sqlite_files(database)):
        raise ValueError(f"{flag} {path} is the memory store or one of its SQLite files; choose another path")


def scope_from_settings(
    *,
    namespace: str | None = None,
    read: Sequence[str] | None = None,
    write: Sequence[str] | None = None,
    ttl_seconds: int | None = None,
) -> MemoryScope:
    """Build a memory scope from flag values, falling back to the ``MULTIBOT_MEMORY_*`` variables.

    Raises:
        ValueError: If a value is invalid.
    """

    namespace = namespace or os.getenv("MULTIBOT_MEMORY_NAMESPACE", "").strip() or DEFAULT_NAMESPACE
    read_patterns = _patterns(read, "MULTIBOT_MEMORY_READ", "--memory-read")
    write_patterns = _patterns(write, "MULTIBOT_MEMORY_WRITE", "--memory-write")
    if ttl_seconds is None:
        raw = os.getenv("MULTIBOT_MEMORY_TTL_SECONDS", "").strip()
        if raw:
            if not raw.isdigit() or int(raw) < 1:
                raise ValueError(f"MULTIBOT_MEMORY_TTL_SECONDS must be a positive integer, got {raw!r}")
            ttl_seconds = int(raw)
    return MemoryScope(namespace=namespace, read=read_patterns, write=write_patterns, ttl_seconds=ttl_seconds)


def open_store(path: Path) -> MemoryStore:
    """Open (or create) a memory store, turning SQLite, schema, and filesystem errors into ``ValueError``."""

    try:
        return MemoryStore(path)
    except sqlite3.Error as error:
        raise ValueError(f"cannot open memory store {path}: {error}") from error
    except OSError as error:
        # For example, a parent "directory" that is a regular file.
        raise ValueError(f"cannot open memory store {path}: {error.strerror or error}") from error


def memory_event_detail(payload: Mapping[str, Any], event_type: str) -> str:
    """Summarize a ``memory_read``/``memory_write`` event for ``replay --format text``."""

    detail = f" op={payload.get('op')} ns={payload.get('namespace')} status={payload.get('status')}"
    if event_type == "memory_read":
        hits = payload.get("hits")
        if isinstance(hits, list):
            detail += f" hits={len(hits)} source={payload.get('source')}"
        origin = payload.get("recorded_from")
        if isinstance(origin, dict):
            detail += f" from={origin.get('run_id')}#{origin.get('seq')}"
    else:
        if payload.get("key") is not None:
            detail += f" key={payload.get('key')}"
        if payload.get("version") is not None:
            detail += f" version={payload.get('version')}"
        redactions = payload.get("redactions")
        if isinstance(redactions, dict) and redactions.get("count"):
            detail += f" redacted={redactions.get('count')}"
    return detail


def _dest(flag: str) -> str:
    """Return the argparse destination of a flag."""

    return flag.removeprefix("--").replace("-", "_")


def _env_path(name: str) -> Path | None:
    """Return a path from an environment variable, or ``None`` when it is unset or blank."""

    value = os.getenv(name, "").strip()
    return Path(value) if value else None


def _sqlite_files(path: Path) -> set[Path]:
    """Return a SQLite database path with the files SQLite keeps beside it (also beside a symlink's target)."""

    return {Path(f"{base}{suffix}") for base in (path, path.resolve()) for suffix in ("", "-wal", "-shm", "-journal")}


def _same_file(first: Path, second: Path) -> bool:
    """Return whether two paths name the same file (existing or not)."""

    if first.exists() and second.exists():
        return os.path.samefile(first, second)
    return first.resolve() == second.resolve()


def _patterns(values: Sequence[str] | None, env: str, flag: str) -> tuple[str, ...]:
    """Split comma-separated scope patterns from flags (or the environment); ``*`` when none are set.

    A flag or a non-blank variable that names no pattern (``,``) is an error, never "everything".
    """

    raw = os.getenv(env, "")
    source = values if values is not None else [raw]
    patterns = tuple(dict.fromkeys(item.strip() for value in source for item in value.split(",") if item.strip()))
    if values is not None and not patterns:
        raise ValueError(f"{flag} needs at least one namespace or pattern")
    if values is None and raw.strip() and not patterns:
        raise ValueError(f"{env} has no namespace or pattern; unset it or name at least one")
    return patterns or ("*",)


def _positive_int(value: str) -> int:
    """Parse a positive integer flag value."""

    if not value.strip().isdigit() or int(value) < 1:
        raise argparse.ArgumentTypeError(f"must be a positive integer, got {value!r}")
    return int(value)


def add_memory_parser(subparsers: Any) -> None:
    """Add the ``memory`` command and its subcommands."""

    parser = subparsers.add_parser(
        "memory", help="inspect and edit long-term memory: list, search, show, put, delete, export, import, prune"
    )
    commands = parser.add_subparsers(dest="memory_command", required=True)

    def command(name: str, help_text: str) -> argparse.ArgumentParser:
        sub: argparse.ArgumentParser = commands.add_parser(name, help=help_text)
        sub.add_argument("--memory-db", type=Path, default=None, metavar="PATH", help=MEMORY_DB_HELP)
        return sub

    def output_format(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--format", choices=("text", "json"), default="text", help="output format")

    listing = command("list", "list the live memories (all namespaces unless --namespace)")
    listing.add_argument("--namespace", default="", help="only this namespace and the ones below it")
    listing.add_argument("--limit", type=_positive_int, default=None, metavar="N", help="list at most N items")
    listing.add_argument("--include-expired", action="store_true", help="also list expired items not pruned yet")
    output_format(listing)

    search = command("search", "keyword search (FTS5/BM25 ranking, deterministic tie-breaks)")
    search.add_argument("query", help="words to look for")
    search.add_argument("--namespace", default="", help="search this namespace and the ones below it (default: all)")
    search.add_argument("--limit", type=_positive_int, default=DEFAULT_SEARCH_LIMIT, metavar="N", help="most hits")
    output_format(search)

    show = command("show", "show one memory with its provenance and version history")
    show.add_argument("key", help="memory key")
    show.add_argument(
        "--namespace", default=None, help=f"namespace (default: MULTIBOT_MEMORY_NAMESPACE or {DEFAULT_NAMESPACE})"
    )
    output_format(show)

    put = command("put", "remember a fact (redacted; an existing key gets a new version)")
    put.add_argument("--text", required=True, help="text to remember")
    put.add_argument("--key", default=None, help="key (default: derived from the text)")
    put.add_argument(
        "--namespace", default=None, help=f"namespace (default: MULTIBOT_MEMORY_NAMESPACE or {DEFAULT_NAMESPACE})"
    )
    put.add_argument("--metadata", default=None, metavar="JSON", help="JSON object stored with the text")
    put.add_argument("--ttl-seconds", type=_positive_int, default=None, metavar="N", help="forget it after N seconds")
    put.add_argument("--by", default=None, help="who writes (recorded; default: the OS user)")

    delete = command("delete", "forget one memory (recorded in its history unless --purge)")
    delete.add_argument("key", help="memory key")
    delete.add_argument(
        "--namespace", default=None, help=f"namespace (default: MULTIBOT_MEMORY_NAMESPACE or {DEFAULT_NAMESPACE})"
    )
    delete.add_argument("--purge", action="store_true", help="also erase every recorded version of the key")
    delete.add_argument("--by", default=None, help="who deletes (recorded; default: the OS user)")

    export = command("export", "write the live memories as JSON Lines (stdout by default)")
    export.add_argument("--namespace", default="", help="only this namespace and the ones below it")
    export.add_argument("--output", type=Path, default=None, metavar="PATH", help="write to this file")

    importing = command("import", "write memories from JSON Lines (an export); all or nothing")
    importing.add_argument("path", help="JSON Lines file, or - for stdin")
    importing.add_argument("--by", default=None, help="who imports (recorded; default: the OS user)")

    prune = command("prune", "erase expired memories and their history (retention)")
    prune.add_argument("--dry-run", action="store_true", help="only list what would be erased")


def memory_command(args: argparse.Namespace) -> int:
    """Run a ``memory`` subcommand.

    Returns:
        0 on success; 2 for invalid input, a missing store or key, or an unreadable store.
    """

    database: Path | None = args.memory_db or _env_path(MEMORY_DB_ENV)
    if database is None:
        print(f"error: memory needs --memory-db PATH (or {MEMORY_DB_ENV})", file=sys.stderr)
        return 2
    creates = args.memory_command in {"put", "import"}
    if not creates and not database.is_file():
        print(f"error: memory store not found: {database}", file=sys.stderr)
        return 2
    try:
        with _store(database) as store:
            return _HANDLERS[args.memory_command](store, args)
    except (MemoryStoreError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    except sqlite3.Error as error:
        print(f"error: cannot use memory store {database}: {error}", file=sys.stderr)
        return 2


@contextmanager
def _store(path: Path) -> Iterator[MemoryStore]:
    """Open a store for one command."""

    store = open_store(path)
    try:
        yield store
    finally:
        store.close()


def _list(store: MemoryStore, args: argparse.Namespace) -> int:
    items = store.list_items(args.namespace, limit=args.limit, include_expired=args.include_expired)
    if args.format == "json":
        _print_json({"search": store.search_mode, "items": [item.to_dict() for item in items]})
        return 0
    for item in items:
        expires = f" expires={item.expires_at[:19]}" if item.expires_at else ""
        print(f"{item.namespace}#{item.key} v{item.version} {item.updated_at[:19]}{expires}  {_clip(item.text)}")
    print(f"{len(items)} memor{'y' if len(items) == 1 else 'ies'} (search: {store.search_mode})", file=sys.stderr)
    return 0


def _search(store: MemoryStore, args: argparse.Namespace) -> int:
    hits = store.search(args.namespace, args.query, limit=args.limit)
    if args.format == "json":
        payload = {"query": args.query, "namespace": args.namespace, "search": store.search_mode}
        _print_json(payload | {"hits": [hit.to_dict() for hit in hits]})
        return 0
    for hit in hits:
        item = hit.item
        print(f"{hit.rank}. {item.namespace}#{item.key} v{item.version} score={hit.score}  {_clip(item.text)}")
        print(f"   written by {_provenance_text(item.provenance)} at {item.updated_at[:19]}")
    if not hits:
        print(f"no memories match {args.query!r}", file=sys.stderr)
    return 0


def _show(store: MemoryStore, args: argparse.Namespace) -> int:
    namespace = _namespace(args.namespace)
    item = store.get(namespace, args.key, include_expired=True)
    history = store.history(namespace, args.key)
    if item is None and not history:
        raise ValueError(f"no memory {namespace}#{args.key}")
    if args.format == "json":
        _print_json({"item": item.to_dict() if item else None, "history": [entry.to_dict() for entry in history]})
        return 0
    if item is not None:
        print(f"{item.namespace}#{item.key} v{item.version}")
        print(f"  text: {item.text}")
        if item.metadata:
            print(f"  metadata: {json.dumps(item.metadata, sort_keys=True, ensure_ascii=False)}")
        print(f"  created: {item.created_at}  updated: {item.updated_at}  expires: {item.expires_at or 'never'}")
        print(f"  written by: {_provenance_text(item.provenance)}")
    else:
        print(f"{namespace}#{args.key} (deleted)")
    print("  history:")
    for entry in history:
        print(f"    {_history_text(entry)}")
    return 0


def _put(store: MemoryStore, args: argparse.Namespace) -> int:
    metadata: Any = None
    if args.metadata is not None:
        try:
            metadata = json.loads(args.metadata)
        except json.JSONDecodeError as error:
            raise ValueError(f"--metadata is not valid JSON: {error.msg}") from error
    result = store.put(
        _namespace(args.namespace),
        args.key,
        args.text,
        metadata=metadata,
        ttl_seconds=args.ttl_seconds,
        provenance=Provenance("cli", by=_writer(args.by)),
    )
    _print_json({"status": result.status, "item": result.item.to_dict(), "redactions": result.redactions.to_dict()})
    return 0


def _delete(store: MemoryStore, args: argparse.Namespace) -> int:
    namespace = _namespace(args.namespace)
    result = store.delete(namespace, args.key, provenance=Provenance("cli", by=_writer(args.by)), purge=args.purge)
    _print_json(
        {
            "namespace": namespace,
            "key": args.key,
            "deleted": result.deleted,
            "version": result.version,
            "purged_history": result.purged,
            "wal_cleared": result.wal_cleared,
        }
    )
    _note_wal(result.wal_cleared)
    if not result.deleted and not result.purged:
        print(f"error: no memory {namespace}#{args.key} to delete", file=sys.stderr)
        return 2
    return 0


def _export(store: MemoryStore, args: argparse.Namespace) -> int:
    if args.output is not None and any(_same_file(args.output, candidate) for candidate in _sqlite_files(store.path)):
        raise ValueError(f"--output {args.output} is the memory store or one of its SQLite files; choose another path")
    records = store.export_items(args.namespace)
    lines = "".join(json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n" for record in records)
    if args.output is None:
        sys.stdout.write(lines)
    else:
        try:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(lines, encoding="utf-8")
        except OSError as error:
            raise ValueError(f"cannot write {args.output}: {error.strerror or error}") from error
    print(f"exported {len(records)} memor{'y' if len(records) == 1 else 'ies'}", file=sys.stderr)
    return 0


def _import(store: MemoryStore, args: argparse.Namespace) -> int:
    if args.path == "-":
        records = _read_jsonl(sys.stdin, "stdin")
    else:
        try:
            with Path(args.path).open(encoding="utf-8") as handle:
                records = _read_jsonl(handle, args.path)
        except OSError as error:
            raise ValueError(f"cannot read {args.path}: {error.strerror or error}") from error
    summary = store.import_items(records, provenance=Provenance("import", by=_writer(args.by)))
    _print_json(summary.to_dict())
    return 0


def _prune(store: MemoryStore, args: argparse.Namespace) -> int:
    result = store.prune(dry_run=args.dry_run)
    pruned = [f"{item.namespace}#{item.key}" for item in result.items]
    _print_json(
        {
            "dry_run": args.dry_run,
            "pruned": pruned,
            "history_entries": result.history_entries,
            "wal_cleared": result.wal_cleared,
        }
    )
    _note_wal(result.wal_cleared)
    return 0


_HANDLERS = {
    "list": _list,
    "search": _search,
    "show": _show,
    "put": _put,
    "delete": _delete,
    "export": _export,
    "import": _import,
    "prune": _prune,
}


def _note_wal(cleared: bool | None) -> None:
    """Warn when another connection kept erased text alive in the store's write-ahead log."""

    if cleared is False:
        print(
            "note: another process is reading the memory store, so erased text may remain in its -wal file "
            "until that process closes it; run 'memory prune' again afterwards",
            file=sys.stderr,
        )


def _read_jsonl(handle: TextIO, name: str) -> list[Any]:
    """Parse JSON Lines (blank lines are skipped)."""

    records: list[Any] = []
    for number, line in enumerate(handle, 1):
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError as error:
            raise ValueError(f"{name} line {number} is not valid JSON: {error.msg}") from error
    return records


def _namespace(value: str | None) -> str:
    """Return a command's namespace (flag, ``MULTIBOT_MEMORY_NAMESPACE``, or ``default``)."""

    namespace = value or os.getenv("MULTIBOT_MEMORY_NAMESPACE", "").strip() or DEFAULT_NAMESPACE
    if "{" in namespace:
        raise ValueError(f"namespace {namespace!r}: {{bot}} and {{run}} only expand inside runs")
    return namespace


def _writer(value: str | None) -> str:
    """Return who a human write is recorded as (``--by``, else the OS user)."""

    if value and value.strip():
        return value.strip()
    try:
        return getpass.getuser()
    except (KeyError, OSError):
        return "unknown"


def _provenance_text(provenance: Provenance) -> str:
    """Describe who wrote an item version."""

    if provenance.source == "run":
        text = f"run {provenance.run_id}"
        if provenance.step is not None:
            text += f" step {provenance.step}"
        if provenance.bot is not None:
            text += f" bot {provenance.bot}"
        if provenance.event_seq is not None:
            text += f" (event {provenance.event_seq})"
        return text
    return f"{provenance.by} via {provenance.source}" if provenance.by else provenance.source


def _history_text(entry: HistoryEntry) -> str:
    """Describe one history entry."""

    what = f"{entry.op} v{entry.version} {entry.changed_at[:19]} by {_provenance_text(entry.provenance)}"
    return what + (f": {_clip(entry.text)}" if entry.text is not None else "")


def _clip(text: str, limit: int = TEXT_PREVIEW_CHARS) -> str:
    """Collapse whitespace and shorten ``text`` for one-line output."""

    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _print_json(payload: Any) -> None:
    """Print indented JSON."""

    print(json.dumps(payload, indent=2, ensure_ascii=False))
