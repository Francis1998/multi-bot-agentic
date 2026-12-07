"""Long-term memory tools for bots: ``memory_search``, ``memory_get``, ``memory_put``, ``memory_delete``.

The tools are ordinary :class:`~multi_bot_agentic.tools.base.ToolAdapter` objects, so ``allowed_tools``,
bot scopes, and ``require_approval`` apply to them like to every tool. On top of that a
:class:`MemoryScope` confines them to namespaces (with ``{bot}`` and ``{run}`` placeholders), so one bot
cannot read or overwrite another bot's memories, and out-of-scope calls are refused and recorded.

Inside a run, :class:`~multi_bot_agentic.runner.AgentRunner` calls :meth:`MemoryToolkit.call` with the
run, step, bot, and requesting event, so every write records its provenance and every call is recorded
as a ``memory_read`` or ``memory_write`` event. A fork reuses the reads its source run recorded
(:class:`RecordedReads`) instead of querying the live store, so it sees the memories the source saw.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from typing import Any, Final

from multi_bot_agentic.event_log import EventRecord
from multi_bot_agentic.mcp.bridge import McpArgumentError, coerce_arguments
from multi_bot_agentic.memory.store import (
    MemoryStore,
    MemoryStoreError,
    Provenance,
    namespace_matches,
    validate_namespace,
)
from multi_bot_agentic.models import EventType, ToolInvocation, ToolResult, ToolSpec
from multi_bot_agentic.safety import SafetyPolicy

MEMORY_SEARCH: Final[str] = "memory_search"
MEMORY_GET: Final[str] = "memory_get"
MEMORY_PUT: Final[str] = "memory_put"
MEMORY_DELETE: Final[str] = "memory_delete"
MEMORY_TOOL_NAMES: Final[tuple[str, ...]] = (MEMORY_SEARCH, MEMORY_GET, MEMORY_PUT, MEMORY_DELETE)
READ_TOOLS: Final[frozenset[str]] = frozenset({MEMORY_SEARCH, MEMORY_GET})
DEFAULT_NAMESPACE: Final[str] = "default"
DEFAULT_SEARCH_LIMIT: Final[int] = 5
# A hit is rendered as "- [<namespace>#<key> v<version> ...] <text>" (see hit_texts).
HIT_PREFIX: Final[str] = "- ["
# Placeholder ids that are not safe namespace segments are encoded as this prefix and 24 letters (see _segment).
ENCODED_ID_PREFIX: Final[str] = "x--"
_HEX_TO_LETTERS: Final[dict[int, int]] = str.maketrans("0123456789abcdef", "abcdefghijklmnop")
_PLACEHOLDER: Final[re.Pattern[str]] = re.compile(r"\{([^{}]*)\}")
_PLACEHOLDERS: Final[frozenset[str]] = frozenset({"bot", "run"})
_PATTERN_CHARS: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_.*?!\[\]/-]{1,200}")

_NAMESPACE_ARGUMENT: Final[dict[str, Any]] = {
    "type": "string",
    "description": "namespace path such as users/alice (default: the run's memory namespace)",
}
INPUT_SCHEMAS: Final[dict[str, dict[str, Any]]] = {
    MEMORY_SEARCH: {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "keywords to look for"},
            "namespace": _NAMESPACE_ARGUMENT,
            "limit": {"type": "integer", "description": f"most memories to return (default {DEFAULT_SEARCH_LIMIT})"},
        },
        "required": ["query"],
    },
    MEMORY_GET: {
        "type": "object",
        "properties": {"key": {"type": "string"}, "namespace": _NAMESPACE_ARGUMENT},
        "required": ["key"],
    },
    MEMORY_PUT: {
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "the fact to remember"},
            "key": {"type": "string", "description": "key to store it under (default: derived from the text)"},
            "namespace": _NAMESPACE_ARGUMENT,
            "metadata": {"type": "object"},
            "ttl_seconds": {"type": "integer", "description": "forget it after this many seconds"},
        },
        "required": ["text"],
    },
    MEMORY_DELETE: {
        "type": "object",
        "properties": {"key": {"type": "string"}, "namespace": _NAMESPACE_ARGUMENT},
        "required": ["key"],
    },
}
DESCRIPTIONS: Final[dict[str, str]] = {
    MEMORY_SEARCH: "Search long-term memory (kept across runs) by keywords and return the best matches.",
    MEMORY_GET: "Read one long-term memory by key.",
    MEMORY_PUT: "Remember a fact across runs (personal data is redacted; an existing key gets a new version).",
    MEMORY_DELETE: "Forget one long-term memory by key (its history is kept for audit).",
}


class MemoryScopeError(ValueError):
    """Raised when a memory scope (namespace, read/write patterns, or TTL) is misconfigured."""


@dataclass(frozen=True)
class MemoryCallContext:
    """Where a memory tool call happens (empty outside a run).

    Attributes:
        run_id: Run making the call.
        step: Step of the run (1 is its first Observe -> Decide -> Act iteration).
        bot: Active bot, if any.
        event_seq: Sequence number of the call's ``action_requested`` event.
    """

    run_id: str | None = None
    step: int | None = None
    bot: str | None = None
    event_seq: int | None = None


@dataclass(frozen=True)
class MemoryScope:
    """Which namespaces memory tools may use, and their defaults.

    Patterns are namespace paths or ``fnmatch`` globs; a pattern also covers the namespaces below it
    (``agents/{bot}`` covers ``agents/writer/notes``) and ``*`` covers everything. ``{bot}`` expands to the
    active bot id (``default`` without bots) and ``{run}`` to the run id: verbatim when the id is a safe namespace
    segment (1-64 letters, digits, ``_``, ``.``, ``-``, nothing that looks like personal data), else as
    ``x--`` and 24 letters derived from its SHA-256, so two ids never share a namespace.

    Attributes:
        namespace: Namespace a call without ``namespace`` uses (may contain placeholders).
        read: Patterns ``memory_search`` and ``memory_get`` may read.
        write: Patterns ``memory_put`` and ``memory_delete`` may change.
        ttl_seconds: Time-to-live of bot writes that set none (``None``: they never expire).
    """

    namespace: str = DEFAULT_NAMESPACE
    read: tuple[str, ...] = ("*",)
    write: tuple[str, ...] = ("*",)
    ttl_seconds: int | None = None

    def __post_init__(self) -> None:
        """Validate the namespace template, the patterns, and the TTL."""

        template = _check_placeholders(self.namespace, "memory namespace")
        if any(char in template for char in "*?[]!"):
            raise MemoryScopeError(f"memory namespace {self.namespace!r} cannot contain glob characters")
        try:
            validate_namespace(template)
        except MemoryStoreError as error:
            raise MemoryScopeError(str(error)) from error
        for label, patterns in (("read", self.read), ("write", self.write)):
            if isinstance(patterns, str) or not isinstance(patterns, tuple):
                raise MemoryScopeError(f"memory {label} scope must be a tuple of namespace patterns")
            for pattern in patterns:
                checked = _check_placeholders(pattern, f"memory {label} pattern")
                if not _PATTERN_CHARS.fullmatch(checked):
                    raise MemoryScopeError(
                        f"memory {label} pattern {pattern!r} may only use letters, digits, '_', '.', '-', '/', "
                        "glob characters, and the {bot}/{run} placeholders"
                    )
        ttl = self.ttl_seconds
        if ttl is not None and (isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < 1):
            raise MemoryScopeError(f"memory ttl_seconds must be a positive integer, got {ttl!r}")

    def default_namespace(self, context: MemoryCallContext) -> str:
        """Return the namespace a call without ``namespace`` uses."""

        return _expand(self.namespace, context)

    def readable(self, namespace: str, context: MemoryCallContext) -> bool:
        """Return whether reads of ``namespace`` (and its descendants) are in scope."""

        return _in_scope(namespace, self.read, context)

    def writable(self, namespace: str, context: MemoryCallContext) -> bool:
        """Return whether writes to ``namespace`` are in scope."""

        return _in_scope(namespace, self.write, context)

    def to_dict(self) -> dict[str, Any]:
        """Return the scope as recorded in a run's ``run_created`` event."""

        return {
            "namespace": self.namespace,
            "read": list(self.read),
            "write": list(self.write),
            "ttl_seconds": self.ttl_seconds,
        }


@dataclass(frozen=True)
class MemoryOutcome:
    """Result of one memory tool call.

    Attributes:
        result: What the model sees (``content``) with a compact ``metadata["memory"]`` summary.
        event_type: ``memory_read`` or ``memory_write``.
        event: Payload of that event: the request, its status, and the recorded hits or written item.
    """

    result: ToolResult
    event_type: EventType
    event: dict[str, Any] = field(default_factory=dict)


class RecordedReads:
    """Memory reads a fork reuses instead of querying the live store.

    Holds the source run's ``memory_read`` events after the fork point that succeeded or failed in the store
    (``error``), queued per request (tool and arguments) in recorded order; refused and invalid reads are not
    reused, because the fork's own scope and validation decide those. A read the fork repeats gets the next
    recorded result for the same request; other reads, and reads of a namespace the fork itself changed, query
    the live store. A read a guardrail withheld in the source is queued too but holds no result, so the fork
    reads it live and its event names the withheld source read (``withheld_in_source``).

    Args:
        source_run_id: Run the reads were recorded in.
        events: That run's events; only successful ``memory_read`` events are used.
    """

    def __init__(self, source_run_id: str, events: Iterable[EventRecord]) -> None:
        self.source_run_id = source_run_id
        self._queues: dict[str, deque[EventRecord]] = {}
        self._changed: list[str] = []
        for event in events:
            payload = event.payload
            key = payload.get("request_key")
            if event.event_type != EventType.MEMORY_READ.value or not isinstance(key, str):
                continue
            kept = isinstance(payload.get("hits"), list) or isinstance(payload.get("withheld"), dict)
            if (payload.get("status") == "ok" and kept) or payload.get("status") == "error":
                self._queues.setdefault(key, deque()).append(event)

    def __len__(self) -> int:
        """Return how many recorded reads are left."""

        return sum(len(queue) for queue in self._queues.values())

    def take(self, request_key: str, namespace: str) -> EventRecord | None:
        """Return the next recorded read of ``request_key``, or ``None`` to query the live store."""

        if any(_overlaps(namespace, changed) for changed in self._changed):
            return None
        queue = self._queues.get(request_key)
        return queue.popleft() if queue else None

    def note_change(self, namespace: str) -> None:
        """Remember that the fork changed ``namespace``, so its later reads there see the live store."""

        self._changed.append(namespace)


class MemoryToolkit:
    """Binds a :class:`MemoryStore` and a :class:`MemoryScope` to the four memory tools.

    Args:
        store: The long-term memory store.
        scope: Namespace scope and defaults (default: every namespace, ``default`` namespace).
    """

    tool_names: Final[frozenset[str]] = frozenset(MEMORY_TOOL_NAMES)

    def __init__(self, store: MemoryStore, scope: MemoryScope | None = None) -> None:
        self.store = store
        self.scope = scope or MemoryScope()

    def adapters(self) -> dict[str, MemoryTool]:
        """Return the four tools, keyed by name, to register with the runner."""

        return {name: MemoryTool(self, name) for name in MEMORY_TOOL_NAMES}

    def specs(self) -> tuple[ToolSpec, ...]:
        """Return the tool catalog advertised to the model."""

        return tuple(
            ToolSpec(name=name, description=DESCRIPTIONS[name], input_schema=INPUT_SCHEMAS[name])
            for name in MEMORY_TOOL_NAMES
        )

    def allow(self, policy: SafetyPolicy) -> SafetyPolicy:
        """Return ``policy`` with the memory tools added to its allowlist."""

        return replace(policy, allowed_tools=policy.allowed_tools | self.tool_names)

    def describe(self) -> dict[str, Any]:
        """Return the store and scope a run records in its ``run_created`` event."""

        return {"store": str(self.store.path), "search": self.store.search_mode, **self.scope.to_dict()}

    def call(
        self,
        tool: str,
        arguments: Mapping[str, Any],
        context: MemoryCallContext,
        *,
        recorded: RecordedReads | None = None,
    ) -> MemoryOutcome:
        """Run one memory tool call; refusals and errors become a failed result, never an exception.

        Args:
            tool: One of :data:`MEMORY_TOOL_NAMES`.
            arguments: Tool arguments (``{"text": <TOOL: payload>}`` from the decision engine, or a mapping).
            context: Run, step, bot, and requesting event of the call.
            recorded: Recorded reads to reuse (a fork); ``None`` queries the live store.

        Returns:
            The tool result and the ``memory_read``/``memory_write`` event that records the call.
        """

        if tool not in self.tool_names:
            raise ValueError(f"not a memory tool: {tool}")
        event_type = EventType.MEMORY_READ if tool in READ_TOOLS else EventType.MEMORY_WRITE
        # Each event records the store and scope it ran with, so a resume with other settings stays auditable.
        base: dict[str, Any] = {
            "tool": tool,
            "op": tool.removeprefix("memory_"),
            "bot": context.bot,
            "config": self.describe(),
        }
        if context.step is not None:
            base["step"] = context.step
        reading = event_type is EventType.MEMORY_READ
        try:
            args = parse_arguments(tool, arguments)
            namespace = validate_namespace(args.get("namespace") or self.scope.default_namespace(context))
            # Expanding {bot}/{run} refuses ids that are not safe namespace segments (see _segment).
            allowed = (self.scope.readable if reading else self.scope.writable)(namespace, context)
            patterns = self.scope.read if reading else self.scope.write
            shown = ", ".join(_expand(pattern, context) for pattern in patterns) or "none"
        except MemoryStoreError as error:
            return _failed(tool, event_type, base, "invalid", str(error))
        base["namespace"] = namespace
        if not allowed:
            kind = "read" if reading else "write"
            return _failed(
                tool, event_type, base, "refused", f"namespace {namespace} is outside the {kind} scope ({shown})"
            )
        try:
            if event_type is EventType.MEMORY_READ:
                return self._read(tool, args, namespace, base, recorded)
            return self._write(tool, args, namespace, base, context, recorded)
        except MemoryStoreError as error:
            return _failed(tool, event_type, base, "invalid", str(error))
        except sqlite3.Error as error:
            return _failed(tool, event_type, base, "error", f"memory store error: {error}")

    def _read(
        self,
        tool: str,
        args: Mapping[str, Any],
        namespace: str,
        base: dict[str, Any],
        recorded: RecordedReads | None,
    ) -> MemoryOutcome:
        """Answer a search or get from a recorded read (forks) or the live store."""

        request: dict[str, Any] = {"namespace": namespace}
        if tool == MEMORY_SEARCH:
            request |= {"query": args["query"], "limit": args.get("limit", DEFAULT_SEARCH_LIMIT)}
        else:
            request["key"] = args["key"]
        key = request_key(tool, request)
        event = base | {"request": request, "request_key": key}
        if tool == MEMORY_SEARCH:
            # A recorded read is only reused for a request this store would accept (its result limit).
            self.store.check_search(namespace, request["query"], request["limit"])
        pinned = recorded.take(key, namespace) if recorded is not None else None
        if recorded is not None and pinned is not None and isinstance(pinned.payload.get("withheld"), dict):
            # A guardrail withheld the source's result, so there is nothing to reuse: read live (the fork's own
            # guardrails check the result) and say which recorded read this replaces.
            guardrail = pinned.payload["withheld"].get("guardrail")
            event["withheld_in_source"] = {"run_id": recorded.source_run_id, "seq": pinned.seq, "guardrail": guardrail}
            pinned = None
        if recorded is not None and pinned is not None:
            event |= {"source": "recorded", "recorded_from": {"run_id": recorded.source_run_id, "seq": pinned.seq}}
            if pinned.payload.get("status") == "error":
                # The source's decisions followed this failure, so the fork gets the same one.
                message = str(pinned.payload.get("error") or "memory store error")
                return _failed(tool, EventType.MEMORY_READ, event, "error", message)
            hits = [dict(hit) for hit in pinned.payload["hits"] if isinstance(hit, dict)]
            event |= {"status": "ok", "search": pinned.payload.get("search")}
        else:
            event["source"] = "live"
            try:
                if tool == MEMORY_SEARCH:
                    found = self.store.search(namespace, request["query"], limit=request["limit"])
                    hits = [hit.to_dict() for hit in found]
                else:
                    item = self.store.get(namespace, request["key"])
                    hits = [item.to_dict()] if item is not None else []
            except sqlite3.Error as error:
                return _failed(tool, EventType.MEMORY_READ, event, "error", f"memory store error: {error}")
            event |= {"status": "ok", "search": self.store.search_mode}
        event["hits"] = hits
        summary = {
            "op": base["op"],
            "namespace": namespace,
            "status": "ok",
            "source": event["source"],
            "hits": len(hits),
        }
        content = render_read(tool, request, hits)
        return MemoryOutcome(ToolResult(tool, True, content, {"memory": summary}), EventType.MEMORY_READ, event)

    def _write(
        self,
        tool: str,
        args: Mapping[str, Any],
        namespace: str,
        base: dict[str, Any],
        context: MemoryCallContext,
        recorded: RecordedReads | None,
    ) -> MemoryOutcome:
        """Store or delete one memory with the call's provenance."""

        provenance = Provenance(
            source="run" if context.run_id is not None else "api",
            run_id=context.run_id,
            step=context.step,
            bot=context.bot,
            event_seq=context.event_seq,
        )
        if tool == MEMORY_PUT:
            ttl = args.get("ttl_seconds", self.scope.ttl_seconds)
            result = self.store.put(
                namespace,
                args.get("key"),
                args["text"],
                metadata=args.get("metadata"),
                ttl_seconds=ttl,
                provenance=provenance,
            )
            item = result.item
            # Every successful put counts, unchanged ones too: the live store may hold what the fork just wrote
            # while the source recorded something else, and the fork must read its own write.
            changed = True
            event = base | {
                "status": result.status,
                "key": item.key,
                "version": item.version,
                "text": item.text,
                "metadata": item.metadata,
                "expires_at": item.expires_at,
                "redactions": result.redactions.to_dict(),
            }
            content = f"Stored memory {namespace}#{item.key} (version {item.version}, {result.status})."
            if result.redactions.count:
                content += f" Redacted {result.redactions.count} value(s): {', '.join(result.redactions.categories)}."
            if item.expires_at is not None:
                content += f" Expires at {item.expires_at}."
            summary: dict[str, Any] = {"key": item.key, "version": item.version, "status": result.status}
        else:
            deleted = self.store.delete(namespace, args["key"], provenance=provenance)
            # Missing or not, the key is gone for the fork's later reads.
            changed = True
            status = "deleted" if deleted.deleted else "missing"
            event = base | {"status": status, "key": deleted.key, "version": deleted.version}
            if deleted.deleted:
                content = f"Deleted memory {namespace}#{deleted.key} (version {deleted.version})."
            else:
                content = f"No memory {namespace}#{deleted.key} to delete."
            summary = {"key": deleted.key, "version": deleted.version, "status": status}
        if changed and recorded is not None:
            recorded.note_change(namespace)
        summary = {"op": base["op"], "namespace": namespace, **summary}
        return MemoryOutcome(ToolResult(tool, True, content, {"memory": summary}), EventType.MEMORY_WRITE, event)


class MemoryTool:
    """One memory tool as a ``ToolAdapter``; the runner calls it through :meth:`MemoryToolkit.call`.

    Args:
        toolkit: The toolkit the tool belongs to.
        name: Tool name (one of :data:`MEMORY_TOOL_NAMES`).
    """

    def __init__(self, toolkit: MemoryToolkit, name: str) -> None:
        if name not in MEMORY_TOOL_NAMES:
            raise ValueError(f"not a memory tool: {name}")
        self.toolkit = toolkit
        self.name = name
        self.description = DESCRIPTIONS[name]

    def execute(self, invocation: ToolInvocation) -> ToolResult:
        """Run the tool outside a run (no provenance beyond ``source=api``, no event recorded)."""

        return self.toolkit.call(self.name, invocation.arguments, MemoryCallContext()).result


def parse_arguments(tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Map a tool call's arguments onto the tool's schema and check their types.

    A ``TOOL:`` payload that is a JSON object gives the arguments; plain text fills the required argument
    (``query``, ``key``, or ``text``).

    Raises:
        MemoryStoreError: If arguments are malformed, unknown, missing, or of the wrong type.
    """

    schema = INPUT_SCHEMAS[tool]
    if set(arguments) == {"text"} and not isinstance(arguments["text"], str):
        # A TOOL: payload is always text, so this is a direct call's structured argument: keep its type.
        args = dict(arguments)
    else:
        try:
            args = coerce_arguments(arguments, schema)
        except McpArgumentError as error:
            raise MemoryStoreError(str(error)) from error
    properties: Mapping[str, Any] = schema["properties"]
    unknown = sorted(set(args) - set(properties))
    if unknown:
        raise MemoryStoreError(f"unknown argument(s): {', '.join(unknown)}; expected {', '.join(properties)}")
    for name, value in args.items():
        declared = properties[name]["type"]
        if declared == "string":
            valid = isinstance(value, str) and (name == "namespace" or bool(value.strip()))
        elif declared == "integer":
            valid = isinstance(value, int) and not isinstance(value, bool)
        else:
            valid = isinstance(value, dict)
        if not valid:
            expected = {"string": "a non-empty string", "integer": "an integer"}.get(declared, "a JSON object")
            raise MemoryStoreError(f"argument {name} must be {expected}")
    return args


def request_key(tool: str, request: Mapping[str, Any]) -> str:
    """Return the digest that identifies a read request (tool and canonical arguments)."""

    canonical = json.dumps({"tool": tool, **request}, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def render_read(tool: str, request: Mapping[str, Any], hits: Sequence[Mapping[str, Any]]) -> str:
    """Render recorded hits as the text the model sees (identical for live and recorded reads)."""

    namespace = request.get("namespace")
    if tool == MEMORY_GET:
        header = f"memory_get {namespace}#{request.get('key')}:"
        if not hits:
            return f"{header} no such memory."
    else:
        query = json.dumps(str(request.get("query", "")), ensure_ascii=False)
        count = len(hits)
        if not count:
            return f"memory_search: no memories in {namespace} match {query}."
        header = f"memory_search: {count} memor{'y' if count == 1 else 'ies'} in {namespace} for {query}:"
    lines = [header]
    for hit in hits:
        label = f"{hit.get('namespace')}#{hit.get('key')} v{hit.get('version')}"
        if "score" in hit:
            label += f" score={hit.get('score')}"
        text = " ".join(str(hit.get("text", "")).split())
        lines.append(f"{HIT_PREFIX}{label}] {text}")
    return "\n".join(lines)


def guarded_text(outcome: MemoryOutcome) -> str:
    """Return what tool-result guardrails check for a memory call: its result text plus everything else its
    memory event persists from stored data (hit metadata and provenance, or the written text and metadata)."""

    extra: list[str] = []
    hits = outcome.event.get("hits")
    for hit in hits if isinstance(hits, list) else []:
        if isinstance(hit, dict):
            details = {name: hit[name] for name in ("metadata", "provenance") if hit.get(name)}
            if details:
                label = f"{hit.get('namespace')}#{hit.get('key')}"
                extra.append(f"{label}: {json.dumps(details, sort_keys=True, ensure_ascii=False)}")
    for name in ("text", "metadata"):
        value = outcome.event.get(name)
        if value:
            extra.append(value if isinstance(value, str) else json.dumps(value, sort_keys=True, ensure_ascii=False))
    return "\n".join([outcome.result.content, *extra])


def hit_texts(content: str) -> list[str]:
    """Return the memory texts in a ``memory_search``/``memory_get`` result rendered by :func:`render_read`."""

    texts = []
    for line in content.splitlines():
        if line.startswith(HIT_PREFIX) and "] " in line:
            texts.append(line.split("] ", 1)[1])
    return texts


def _failed(tool: str, event_type: EventType, base: dict[str, Any], status: str, message: str) -> MemoryOutcome:
    """Return a refused, invalid, or failed call (``ok=False``) and the event recording it."""

    summary = {"op": base["op"], "status": status}
    if "namespace" in base:
        summary["namespace"] = base["namespace"]
    content = f"{tool} {status}: {message}"
    event = base | {"status": status, "error": message}
    return MemoryOutcome(ToolResult(tool, False, content, {"memory": summary}), event_type, event)


def _check_placeholders(template: Any, label: str) -> str:
    """Return ``template`` with known placeholders replaced by ``x``; refuse unknown ones."""

    if not isinstance(template, str) or not template:
        raise MemoryScopeError(f"{label} must be a non-empty string")
    unknown = sorted(set(_PLACEHOLDER.findall(template)) - _PLACEHOLDERS)
    if unknown:
        raise MemoryScopeError(f"{label} {template!r} uses unknown placeholder(s): {', '.join(unknown)}")
    if any(len(_PLACEHOLDER.findall(segment)) > 1 for segment in template.split("/")):
        # {bot}-{run} would map writer-a/x and writer/a-x to the same namespace.
        raise MemoryScopeError(
            f"{label} {template!r} combines placeholders in one segment; use one placeholder per segment "
            "(for example agents/{bot}/{run}) so distinct ids never share a namespace"
        )
    return _PLACEHOLDER.sub("x", template)


def _expand(template: str, context: MemoryCallContext) -> str:
    """Replace ``{bot}`` and ``{run}`` with the call's bot and run (``default`` when absent).

    Raises:
        MemoryStoreError: If a placeholder's id is not a safe namespace segment.
    """

    names = set(_PLACEHOLDER.findall(template))
    values = {
        "bot": _segment(context.bot, "bot") if "bot" in names else "",
        "run": _segment(context.run_id, "run") if "run" in names else "",
    }
    return _PLACEHOLDER.sub(lambda match: values.get(match.group(1), match.group(0)), template)


def _segment(value: str | None, name: str) -> str:
    """Return a bot or run id as one namespace segment; distinct ids always get distinct segments.

    A safe id (1-64 letters, digits, ``_``, ``.``, ``-`` that does not look like personal data, and does not
    start with the reserved ``x--``) is used verbatim. Any other id becomes ``x--`` and 24 letters ``a``-``p``
    spelling 96 bits of its SHA-256: stable, valid, never flagged as personal data, and never equal to a
    verbatim id.
    """

    if value is None:
        return DEFAULT_NAMESPACE
    if not value.startswith(ENCODED_ID_PREFIX) and "/" not in value:
        try:
            return validate_namespace(value)
        except MemoryStoreError:
            pass
    digest = hashlib.sha256(f"{name}:{value}".encode()).hexdigest()[:24]
    return ENCODED_ID_PREFIX + digest.translate(_HEX_TO_LETTERS)


def _in_scope(namespace: str, patterns: Sequence[str], context: MemoryCallContext) -> bool:
    """Return whether ``namespace`` matches a pattern or lies below a namespace that does."""

    for pattern in patterns:
        expanded = _expand(pattern, context)
        if expanded == "*" or fnmatchcase(namespace, expanded) or fnmatchcase(namespace, expanded + "/*"):
            return True
    return False


def _overlaps(first: str, second: str) -> bool:
    """Return whether one namespace is the other or one of its descendants."""

    return namespace_matches(first, second) or namespace_matches(second, first)


def memory_summary(events: Sequence[EventRecord], *, inherited_through_seq: int = 0) -> dict[str, Any] | None:
    """Summarize a run's memory use for ``report``, or return ``None`` when it used no memory.

    Args:
        events: Events of one run.
        inherited_through_seq: Events up to this sequence number were inherited by a fork; their calls
            belong to the parent run.

    Returns:
        The store and scope the run (or fork) recorded, and counts of its own reads (``recorded_reads``
        were reused from the source of a fork), hits, writes, deletes, refusals, and failures, with the
        namespaces it touched.
    """

    # A run's own first event holds its memory configuration: run_created, or run_forked for a fork (whose
    # inherited run_created copy holds its source's).
    first = min(events, key=lambda event: event.seq, default=None)
    config: Any = None
    if first is not None and first.event_type in {EventType.RUN_CREATED.value, EventType.RUN_FORKED.value}:
        recorded = first.payload.get("memory")
        config = recorded if isinstance(recorded, dict) else None
    own = [
        event
        for event in events
        if event.seq > inherited_through_seq
        and event.event_type in {EventType.MEMORY_READ.value, EventType.MEMORY_WRITE.value}
    ]
    if not own and config is None:
        return None
    reads = [event.payload for event in own if event.event_type == EventType.MEMORY_READ.value]
    writes = [event.payload for event in own if event.event_type == EventType.MEMORY_WRITE.value]
    statuses = [str(payload.get("status")) for payload in (*reads, *writes)]
    # Calls made with another store or scope than the run recorded (a resume with other --memory-* settings).
    used: list[Any] = []
    for payload in (*reads, *writes):
        called_with = payload.get("config")
        if isinstance(called_with, dict) and called_with != config and called_with not in used:
            used.append(called_with)
    summary: dict[str, Any] = {
        "config": config,
        "reads": len(reads),
        "recorded_reads": sum(1 for payload in reads if payload.get("source") == "recorded"),
        "hits": sum(len(payload["hits"]) for payload in reads if isinstance(payload.get("hits"), list)),
        "writes": sum(1 for payload in writes if payload.get("status") in {"created", "updated", "unchanged"}),
        "deletes": sum(1 for payload in writes if payload.get("status") == "deleted"),
        "refused": statuses.count("refused"),
        "failed": statuses.count("invalid") + statuses.count("error"),
        "namespaces": sorted({str(payload["namespace"]) for payload in (*reads, *writes) if payload.get("namespace")}),
    }
    if used:
        summary["configs_used"] = used
    return summary
