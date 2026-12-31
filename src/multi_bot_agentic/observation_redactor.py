"""Observation text redactor for multi-bot event logs.

Scrubs emails, phones, SSN-like numbers, and API-style tokens from observation
text before it is persisted or replayed. Distinct from AutoGen/CrewAI event
logs that often store raw transcripts verbatim — this is a thin, stdlib-only
guard suitable for GPT-6.2 Astra / Claude Opus 5.5 / Gemini 4 Carbon / Kimi K3.1 Pro loops.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

# What counts as an email address. ``redact_emails`` finds the same addresses without searching with this
# pattern, whose local part restarts at every character of a long word.
EMAIL_PATTERN: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
# A whole run of local-part characters that an at sign follows, and the at sign with the domain.
_LOCAL_RUN: Final[re.Pattern[str]] = re.compile(r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]+(?=@)")
_AT_DOMAIN: Final[re.Pattern[str]] = re.compile(r"@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")

# Ordered so more specific patterns run before permissive ones: emails before
# phones, SSNs before phones, Bearer/sk tokens before generic digit runs.
_PATTERNS: Final[tuple[tuple[str, str, re.Pattern[str]], ...]] = (
    (
        "email",
        "[EMAIL]",
        EMAIL_PATTERN,
    ),
    (
        "token",
        "[TOKEN]",
        re.compile(
            r"(?:"
            r"Bearer\s+[A-Za-z0-9\-._~+/]+=*"
            r"|sk-[A-Za-z0-9]{16,}"
            r")"
        ),
    ),
    (
        "ssn",
        "[SSN]",
        re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    ),
    (
        "phone",
        "[PHONE]",
        re.compile(r"(?<!\w)(?:\+?\d{1,3}[.\s-]?)?(?:\(\d{3}\)|\d{3})[.\s-]?\d{3}[.\s-]?\d{4}(?!\w)"),
    ),
)


def redact_emails(text: str, placeholder: str = "[EMAIL]") -> tuple[str, int]:
    """Return ``EMAIL_PATTERN.subn(placeholder, text)`` for a literal placeholder, in linear time."""

    pieces: list[str] = []
    count = end = 0
    for run in _LOCAL_RUN.finditer(text):
        # The start of the run may belong to the address before it: ``a@b.com-c@d.org``.
        start = max(run.start(), end)
        domain = _AT_DOMAIN.match(text, run.end()) if start < run.end() else None
        if domain is not None:
            pieces += (text[end:start], placeholder)
            end = domain.end()
            count += 1
    return "".join([*pieces, text[end:]]), count


@dataclass(frozen=True)
class RedactionResult:
    """Outcome of redacting an observation string.

    Attributes:
        redacted_text: Text with sensitive spans replaced by placeholders.
        redaction_count: Total number of replacements performed.
        categories: Categories that had at least one match, in pattern order.
    """

    redacted_text: str
    redaction_count: int
    categories: tuple[str, ...]


class ObservationRedactor:
    """Redact emails, phones, SSN-like values, and API tokens from text.

    Caller-driven v1: wrap observation content before writing to the event log.
    """

    def redact(self, text: str) -> RedactionResult:
        """Redact sensitive patterns from ``text``.

        Args:
            text: Observation or log text to scrub.

        Returns:
            RedactionResult with redacted text, total count, and hit categories.

        Raises:
            TypeError: When ``text`` is not a string.
        """

        if not isinstance(text, str):
            raise TypeError("text must be a str")

        redacted = text
        total = 0
        hit: list[str] = []
        for category, placeholder, pattern in _PATTERNS:
            if pattern is EMAIL_PATTERN:
                redacted, count = redact_emails(redacted, placeholder)
            else:
                redacted, count = pattern.subn(placeholder, redacted)
            if count:
                total += count
                hit.append(category)
        return RedactionResult(
            redacted_text=redacted,
            redaction_count=total,
            categories=tuple(hit),
        )
