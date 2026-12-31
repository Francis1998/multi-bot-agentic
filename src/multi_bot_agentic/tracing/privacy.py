"""Redaction helpers for exported traces.

Every free-text value a trace exports (error messages by default; prompts, outputs, tool
arguments, and results only with ``--include-content``) passes through the repository's
existing scrubbers first: :class:`ObservationRedactor` replaces emails, phone numbers,
SSN-like numbers, and ``Bearer``/``sk-`` tokens, :func:`redact_secrets` the other credential formats the
``secrets`` guardrail finds, and :class:`ToolArgumentSanitizer` decides which keys are sensitive
(``api_key``, ``x-api-key``, ``authorization``, ``password``, ``token``, ...). Values
of sensitive keys are replaced both in structured objects and in ``key: value``,
``key=value``, and ``"key": "value"`` pairs inside text, such as JSON a model wrote.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any, Final

from multi_bot_agentic.argument_sanitizer import ToolArgumentSanitizer
from multi_bot_agentic.guardrails import redact_secrets
from multi_bot_agentic.observation_redactor import ObservationRedactor
from multi_bot_agentic.skills.format import has_control_characters

# Longest content string (characters) exported per message part, argument, or result value.
MAX_CONTENT_CHARS: Final[int] = 4096
# Longest error message (characters) exported as a span status description.
MAX_ERROR_CHARS: Final[int] = 256
# Only text that can survive the cut is scanned, plus a margin so a secret straddling the cut is still recognized.
_SCAN_MARGIN_CHARS: Final[int] = 256
_TRUNCATION_MARKER: Final[str] = "...[truncated]"
_REDACTED: Final[str] = "[REDACTED]"
_MAX_DEPTH: Final[int] = 32

# ``key: value``, ``key=value``, and ``"key": "value"`` pairs inside free text. A quoted value whose closing quote
# is missing (the text was cut) ends with its line. Quotes can be escaped, as in JSON inside a JSON string; such a value
# ends at a quote with as many backslashes as its first one, so a quote inside it does not end it. The value is only
# read when its key is sensitive: reading each value of ``a:a:a:...`` would take quadratic time.
_KEY: Final[re.Pattern[str]] = re.compile(
    r"""(?P<key>["']?[A-Za-z][A-Za-z0-9_.-]{0,63}(?:\\{0,8}["'])?)\s*[:=]\s*(?!//)(?=[^\s,;&}\])])"""
)
_VALUE: Final[re.Pattern[str]] = re.compile(
    r"""(?:(?P<escaped>\\{1,8}["'])[^\n]*?(?:(?<!\\)(?P=escaped)|(?=\n)|\Z)|"(?:[^"\\\n]|\\.)*"?|'(?:[^'\\\n]|\\.)*'?|\[[A-Z_]+\]|[^\s"',;&}\])]+)"""
)

# Values in a URL's query, the user and password before its host, and HTTP credentials.
_URL_VALUE: Final[re.Pattern[str]] = re.compile(r"""([?&][^\s=&#"'<>]{1,64}=)[^\s&#"'<>]+""")
_URL_USER: Final[re.Pattern[str]] = re.compile(r"""://[^\s/@"'<>]{1,256}@""")
_HTTP_CREDENTIALS: Final[re.Pattern[str]] = re.compile(r"(?i)\b(basic|bearer)\s+[A-Za-z0-9+/=._~-]{6,}")
_AUTHORIZATION: Final[re.Pattern[str]] = re.compile(
    r"(?i)(\bauthorization\b[^\w\s]{0,9}\s{0,9}[^\w\s]{0,9})(?:basic|bearer)\s+[^\s\"',;]+"
)

_REDACTOR = ObservationRedactor()
_SANITIZER = ToolArgumentSanitizer()


def redact_text(text: str, limit: int | None = MAX_CONTENT_CHARS) -> str:
    """Redact secrets and PII from ``text`` and cap its length.

    Args:
        text: Text to scrub.
        limit: Maximum characters kept before the truncation marker; ``None`` keeps (and scans) the
            whole text, for complete views such as ``approvals show``.

    Returns:
        Redacted, possibly truncated text.
    """

    if limit is None:
        return _scrub(text)
    scanned = text[: limit + _SCAN_MARGIN_CHARS]
    redacted = _scrub(scanned)
    if len(redacted) > limit or len(text) > len(scanned):
        return redacted[:limit] + _TRUNCATION_MARKER
    return redacted


def _scrub(text: str) -> str:
    text = _AUTHORIZATION.sub(rf"\1{_REDACTED}", redact_secrets(text))
    return _redact_pairs(_REDACTOR.redact(text).redacted_text)


def redact_message(text: str, limit: int) -> str:
    """Return a provider's error message for the terminal: redacted, on one line, and at most ``limit`` characters.

    Beyond :func:`redact_text`, it masks every value in a URL's query (a provider can echo ``?key=...``), user names
    and passwords in URLs, and HTTP credentials. Control characters are dropped, because a server or a command
    wrote the text.
    """

    readable = "".join(" " if has_control_characters(char) else char for char in text[: 100 * limit])
    line = redact_secrets(" ".join(readable.split()))
    line = _URL_USER.sub(f"://{_REDACTED}@", _URL_VALUE.sub(rf"\1{_REDACTED}", line))
    return redact_text(_HTTP_CREDENTIALS.sub("[TOKEN]", line), limit - len(_TRUNCATION_MARKER))


def redact_value(value: Any, limit: int | None = MAX_CONTENT_CHARS) -> Any:
    """Redact a JSON-like value: sensitive keys are replaced, strings are scrubbed.

    Args:
        value: JSON-like value (object, array, string, number, boolean, or null).
        limit: Maximum characters kept per string; ``None`` keeps every string whole.

    Returns:
        A redacted deep copy.
    """

    return _redact(value, limit, depth=0)


def to_json_object(text: str, key: str) -> dict[str, Any]:
    """Deserialize ``text`` when it is a JSON object, otherwise wrap it as ``{key: text}``.

    The GenAI semantic conventions record tool arguments and results as objects and ask
    instrumentations to deserialize serialized strings on a best-effort basis.

    Args:
        text: Possibly serialized JSON object.
        key: Key used when ``text`` is not a JSON object.

    Returns:
        A JSON object.
    """

    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except (ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, dict):
            return parsed
    return {key: text}


def is_sensitive_key(key: str) -> bool:
    """Return whether :class:`ToolArgumentSanitizer` treats ``key`` as holding a secret.

    Args:
        key: Object key or parameter name.

    Returns:
        True for keys such as ``api_key``, ``x-api-key``, ``Authorization``, or ``password``.
    """

    return _SANITIZER.sanitize({key.replace("-", "_"): ""}).redaction_count > 0


def _redact_pairs(text: str) -> str:
    """Replace the value of every sensitive ``key: value`` pair in ``text``.

    The value of another pair is searched too: ``error: api_key=...`` holds a pair inside a pair.
    """

    parts: list[str] = []
    copied = position = 0
    while (key := _KEY.search(text, position)) is not None:
        position = key.end()
        if not is_sensitive_key(key.group("key").strip("\\\"'")):
            continue
        value = _VALUE.match(text, position)
        if value is not None:
            quote = value.group("escaped") or (text[position] if text[position] in "\"'" else "")
            parts += (text[copied:position], f"{quote}{_REDACTED}{quote}")
            copied = position = value.end()
    return "".join([*parts, text[copied:]])


def _redact(value: Any, limit: int | None, *, depth: int) -> Any:
    """Recursive worker for :func:`redact_value`, bounded so hostile nesting cannot recurse forever."""

    if depth > _MAX_DEPTH:
        return _TRUNCATION_MARKER
    if isinstance(value, Mapping):
        redacted: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            # A sensitive key hides its whole subtree, not just string leaves.
            if is_sensitive_key(name):
                redacted[name] = _REDACTED
            else:
                redacted[name] = _redact(item, limit, depth=depth + 1)
        return redacted
    if isinstance(value, (list, tuple)):
        return [_redact(item, limit, depth=depth + 1) for item in value]
    if isinstance(value, str):
        return redact_text(value, limit)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_text(str(value), limit)
