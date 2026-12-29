"""Classify failed model calls: which ones another provider may answer, and which ones must stop the run.

A run with fallback providers (``AgentRunner(fallback_providers=...)``, CLI ``--fallback-provider``) sends
a model call that failed with a *retryable* failure to its next provider. Only failures of the provider or
the network are retryable: a connection error, a timeout, or HTTP 408, 429, or 5xx (529 included). Every
other failure (a rejected request, bad credentials, an unusable answer, a certificate that does not
verify) stops the run as it does without fallback providers, because another provider would only hide it.

Failures are classified by exception type and HTTP status, never by message text. Messages are not
recorded either: they can hold a provider's reply or a command's output.
"""

from __future__ import annotations

import errno
import socket
import ssl
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Final
from urllib.error import HTTPError, URLError

from multi_bot_agentic.event_log import EventRecord
from multi_bot_agentic.llm.base import ProviderCallError
from multi_bot_agentic.models import EventType

FALLBACK_KEY: Final[str] = "fallback_providers"

HTTP_ERROR: Final[str] = "http_error"
TIMEOUT: Final[str] = "timeout"
CONNECTION_ERROR: Final[str] = "connection_error"
TLS_VERIFICATION: Final[str] = "tls_verification"
OTHER: Final[str] = "other"

# Start of the failure reason of a run whose providers all failed; trace exports key on it.
ALL_FAILED: Final[str] = "every provider failed"

_RETRYABLE_STATUSES: Final[frozenset[int]] = frozenset({408, 429})
_NETWORK_ERRNOS: Final[frozenset[int]] = frozenset(
    {errno.ENETDOWN, errno.ENETUNREACH, errno.ENETRESET, errno.EHOSTDOWN, errno.EHOSTUNREACH}
)


@dataclass(frozen=True)
class CallFailure:
    """What a failed model call is recorded as.

    Attributes:
        error_class: ``http_error``, ``timeout``, ``connection_error``, ``tls_verification``, or ``other``.
        status: HTTP status of an ``http_error``.
        retryable: Whether the next provider may answer the call.
    """

    error_class: str
    status: int | None = None
    retryable: bool = False

    @property
    def label(self) -> str:
        """Return a short description without any provider text (``HTTP 503``, ``timeout``)."""

        return failure_label(self.error_class, self.status)


def failure_label(error_class: Any, status: Any) -> str:
    """Describe a recorded failure: ``HTTP 503`` for an HTTP status, else the error class in words."""

    if error_class == HTTP_ERROR:
        return f"HTTP {status}"
    return str(error_class).replace("_", " ")


def classify_error(error: BaseException) -> CallFailure:
    """Classify the exception a provider adapter raised, by its type and HTTP status.

    Args:
        error: Exception raised by ``LLMAdapter.complete``.

    Returns:
        The failure; an exception this function does not know is ``other`` and not retryable.
    """

    if isinstance(error, ProviderCallError):
        if error.timed_out:
            return CallFailure(TIMEOUT, retryable=True)
        return CallFailure(OTHER) if error.status is None else _http_failure(error.status)
    if isinstance(error, HTTPError):
        return _http_failure(error.code)
    if isinstance(error, URLError):
        # urllib wraps every error of opening the connection; a string reason is a bad URL.
        if not isinstance(error.reason, OSError):
            return CallFailure(OTHER)
        return _transport_failure(error.reason) or CallFailure(CONNECTION_ERROR, retryable=True)
    return _transport_failure(error) or CallFailure(OTHER)


def _http_failure(status: int) -> CallFailure:
    return CallFailure(HTTP_ERROR, status, retryable=status in _RETRYABLE_STATUSES or 500 <= status <= 599)


def _transport_failure(error: BaseException) -> CallFailure | None:
    """Classify an error of the connection itself, or return ``None`` when it is not one."""

    if isinstance(error, ssl.SSLCertVerificationError):
        return CallFailure(TLS_VERIFICATION)
    if isinstance(error, TimeoutError):
        return CallFailure(TIMEOUT, retryable=True)
    if isinstance(error, (ConnectionError, ssl.SSLError, socket.gaierror)) or (
        isinstance(error, OSError) and error.errno in _NETWORK_ERRNOS
    ):
        return CallFailure(CONNECTION_ERROR, retryable=True)
    return None


@dataclass(frozen=True)
class FailedAttempt:
    """A model call attempt that failed: the provider and how it failed."""

    provider: str
    failure: CallFailure

    def __str__(self) -> str:
        return f"{self.provider} ({self.failure.label})"


class AllProvidersFailedError(RuntimeError):
    """Raised when the primary and every fallback provider failed one model call."""

    def __init__(self, attempts: Sequence[FailedAttempt]) -> None:
        super().__init__(f"{ALL_FAILED}: {', '.join(str(attempt) for attempt in attempts)}")
        self.attempts = tuple(attempts)


def recorded_fallback_providers(events: Iterable[EventRecord]) -> tuple[str, ...]:
    """Return the fallback providers a run was started (or forked) with, in order.

    Runs recorded before fallback providers existed, and runs without any, return ``()``.
    """

    for event in events:
        if event.event_type in {EventType.RUN_CREATED.value, EventType.RUN_FORKED.value}:
            names = event.payload.get(FALLBACK_KEY)
            return tuple(str(name) for name in names) if isinstance(names, list) else ()
    return ()


def fallback_summary(events: Sequence[EventRecord], *, inherited_through_seq: int = 0) -> dict[str, Any] | None:
    """Summarize a run's fallback providers for ``report``.

    Args:
        events: The run's events.
        inherited_through_seq: Last sequence number a fork copied from its source run; those attempts
            belong to the source and are left out.

    Returns:
        The configured ``providers``, the ``failed_attempts``, how many of them reported no usage (their
        provider may still bill them), and the number of answers per provider (``answered_by``). ``None``
        for a run without fallback providers.
    """

    providers = recorded_fallback_providers(events)
    failed: list[dict[str, Any]] = []
    answers: dict[str, int] = {}
    for event in events:
        if event.seq <= inherited_through_seq:
            continue
        payload = event.payload
        if event.event_type == EventType.LLM_ATTEMPT_FAILED.value:
            keys = ("step", "attempt", "provider", "model", "error_class", "status", "usage_reported", "next_provider")
            failed.append({"seq": event.seq, **{key: payload.get(key) for key in keys}})
        elif event.event_type == EventType.ACTION_RESULT.value and payload.get("kind") == "llm":
            provider = payload.get("provider")
            if isinstance(provider, str):
                answers[provider] = answers.get(provider, 0) + 1
    if not (providers or failed or answers):
        return None
    return {
        "providers": list(providers),
        "failed_attempts": failed,
        "attempts_without_usage": sum(1 for item in failed if item["usage_reported"] is not True),
        "answered_by": dict(sorted(answers.items())),
    }
