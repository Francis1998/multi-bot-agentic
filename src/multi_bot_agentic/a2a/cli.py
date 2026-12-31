"""The ``a2a serve`` command: its flags, and starting the server from the operator's settings."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from multi_bot_agentic.a2a.protocol import CARD_PATH
from multi_bot_agentic.a2a.server import (
    DEFAULT_MAX_REQUEST_BYTES,
    STARTUP_ERRORS,
    A2AServer,
    ServeError,
    ServerConfig,
    serve_until_stopped,
)
from multi_bot_agentic.a2a.service import RunSettings, TaskService
from multi_bot_agentic.safety import SafetyPolicy

TOKEN_VARIABLE = "MULTIBOT_A2A_TOKEN"
# Not callable by default: another agent must not read the operator's files, and a caller's regular expression can
# take exponential time and hold the whole process.
EXCLUDED_TOOLS = frozenset({"readonly_file", "regex", "regex_replace"})
NO_TOOLS = "none"
# Not served: the Claude Code CLI brings its own tools and MCP servers and works in the operator's directory, so a
# caller's text could read files there whatever this runner allows.
EXCLUDED_PROVIDERS = frozenset({"claude_code"})
ALLOW_TOOL_HELP = (
    "tools a run may call, comma-separated, repeatable; replaces the default (every built-in tool except "
    f"{', '.join(sorted(EXCLUDED_TOOLS))}); '{NO_TOOLS}' allows no tool"
)


def add_a2a_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    """Add ``a2a serve`` and return its parser, so the CLI can add the flags it shares with ``run``."""

    group = subparsers.add_parser("a2a", help="serve this agent to other agents over the Agent2Agent (A2A) protocol")
    commands = group.add_subparsers(dest="a2a_command", required=True)
    parser = commands.add_parser(
        "serve",
        help="answer A2A 1.0 JSON-RPC requests; every message starts one durable run",
        description="Serve the agent over A2A 1.0 (JSON-RPC). Callers send text only: the provider, tools, limits, "
        f"and files come from these flags. Set {TOKEN_VARIABLE} to require a bearer token.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="address to bind; a non-loopback one needs a token")
    parser.add_argument("--port", type=_port, default=8765, help="port to bind (0: a free one)")
    parser.add_argument("--provider", default=None, help="fake, openai, gemini, kimi (not claude_code)")
    parser.add_argument("--event-log", type=Path, default=None, help="sqlite event log that stores the tasks")
    parser.add_argument("--max-steps", type=int, default=None, help="maximum loop steps of one run")
    parser.add_argument("--allow-tool", action="append", metavar="TOOL[,TOOL]", help=ALLOW_TOOL_HELP)
    parser.add_argument("--name", default="multi-bot-agentic", help="agent name in the card")
    parser.add_argument(
        "--description",
        default="Runs a goal given as text and returns the answer as text.",
        help="what the agent is for; other agents choose by it",
    )
    parser.add_argument("--public-url", default=None, metavar="URL", help="URL callers use, when behind a proxy")
    parser.add_argument("--max-concurrent-runs", type=_count(1, 64), default=2, metavar="N", help="default 2")
    parser.add_argument(
        "--max-queued-runs",
        type=_count(0, 1000),
        default=8,
        metavar="N",
        help="accepted messages that may wait for a free run (default 8); more get HTTP 503",
    )
    parser.add_argument(
        "--max-request-bytes",
        type=_count(1024, 16 * 1024 * 1024),
        default=DEFAULT_MAX_REQUEST_BYTES,
        metavar="N",
        help=f"largest request body (default {DEFAULT_MAX_REQUEST_BYTES})",
    )
    return parser


def served_tools(values: list[str] | None, policy: SafetyPolicy, registered: set[str]) -> frozenset[str]:
    """Return the tools served runs may call.

    Args:
        values: ``--allow-tool`` values, or ``None`` for the default.
        policy: Its allowlist minus :data:`EXCLUDED_TOOLS` is the default.
        registered: Names of the registered tools.

    Raises:
        ServeError: If a name is not registered, or ``none`` is combined with a name.
    """

    if values is None:
        return policy.allowed_tools - EXCLUDED_TOOLS
    names = {name.strip() for value in values for name in value.split(",")} - {""}
    if names == {NO_TOOLS}:
        # A scope may not be empty; no tool has this name, so nothing can be called.
        return frozenset({NO_TOOLS})
    unknown = sorted(names - registered)
    if unknown or not names:
        raise ServeError(f"--allow-tool: not a built-in tool: {', '.join(unknown) or '(empty)'}")
    return frozenset(names)


def check_providers(names: Iterable[str]) -> None:
    """Refuse a provider that acts outside the tool allowlist of a served run.

    Raises:
        ServeError: If ``names`` (the provider and its fallbacks) holds one.
    """

    refused = sorted(EXCLUDED_PROVIDERS.intersection(names))
    if refused:
        raise ServeError(
            f"a2a serve does not run {', '.join(refused)}: that program has its own tools and can read files here, "
            "outside --allow-tool and --require-approval; use another provider"
        )


def take_token() -> str | None:
    """Return the bearer token, or ``None`` when the variable is not set.

    The variable is removed, so a program this process starts does not inherit the token.

    Raises:
        ServeError: If the variable is set but blank: the operator meant to require a token.
    """

    value = os.environ.pop(TOKEN_VARIABLE, None)
    if value is None:
        return None
    if not value.strip():
        raise ServeError(f"{TOKEN_VARIABLE} is set but empty")
    return value.strip()


def serve(args: argparse.Namespace, event_log: Path, settings: RunSettings) -> int:
    """Run the server until it is stopped.

    Returns:
        ``0`` after a clean stop, ``2`` when it could not start, ``130`` when stopping was cut short.
    """

    service: TaskService | None = None
    try:
        config = ServerConfig(
            host=args.host,
            port=args.port,
            name=args.name,
            description=args.description,
            version=_version(),
            token=take_token(),
            public_url=args.public_url,
            max_request_bytes=args.max_request_bytes,
        )
        service = TaskService(
            event_log,
            settings,
            max_concurrent=args.max_concurrent_runs,
            max_queued=args.max_queued_runs,
            log=_log,
        )
        server = A2AServer(config, service, max_waiting=args.max_concurrent_runs + args.max_queued_runs, log=_log)
        # Only now that the address is bound: a failed start must not run or cancel tasks of an earlier server.
        service.start()
    except STARTUP_ERRORS as error:
        if service is not None:
            service.close(1.0)
        print(f"error: {error}", file=sys.stderr)
        return 2
    if config.exposed:
        print(
            "warning: requests and the token are not encrypted; put a TLS proxy in front of this server",
            file=sys.stderr,
        )

    def ready() -> None:
        print(f"a2a: serving at {server.local_url} (card: {server.local_url.rstrip('/')}{CARD_PATH})", flush=True)

    try:
        left = serve_until_stopped(server, ready=ready)
    except KeyboardInterrupt:
        return 130
    _log(
        "stopped"
        if not left
        else f"stopped with {left} unfinished tasks; the next server on this event log records them as failed"
    )
    return 0


def _log(line: str) -> None:
    now = datetime.now(timezone.utc).strftime("%H:%M:%SZ")
    sys.stderr.write(f"a2a: {now} {line}\n")
    sys.stderr.flush()


def _version() -> str:
    try:
        return version("multi-bot-agentic")
    except PackageNotFoundError:
        return "0"


def _port(value: str) -> int:
    return _count(0, 65535)(value)


def _count(low: int, high: int) -> Callable[[str], int]:
    """Return a parser for an integer from ``low`` to ``high``."""

    def parse(value: str) -> int:
        number = int(value) if value.isascii() and value.isdigit() and len(value) <= 10 else -1
        if not low <= number <= high:
            raise argparse.ArgumentTypeError(f"must be an integer from {low} to {high}, got {value!r}")
        return number

    return parse
