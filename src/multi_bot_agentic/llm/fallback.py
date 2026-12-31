"""Classify failed model calls: which ones another provider may answer, and what is recorded about them.

A run with fallback providers (``AgentRunner(fallback_providers=...)``, CLI ``--fallback-provider``) sends
a model call that failed with a *retryable* failure to its next provider. Only failures of the provider or
the network are retryable: a connection error, a timeout, or HTTP 408, 429, or 5xx (529 included). Every
other failure (a rejected request, bad credentials, an unusable answer, a certificate that does not
verify) stops the run as it does without fallback providers, because another provider would only hide it.

Failures are classified by exception type and HTTP status, never by message text. Messages are not
recorded either, with or without fallback providers: they can hold a provider's reply, a command's output, or
the prompt. ``AgentRunner.provider_error`` keeps the last one in memory for the operator.
"""

from __future__ import annotations

import errno
import socket
import ssl
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from http.client import HTTPException, InvalidURL
from json import JSONDecodeError
from typing import Any, Final
from urllib.error import HTTPError, URLError

from multi_bot_agentic.event_log import EventRecord
from multi_bot_agentic.llm.base import BilledCallError, ProviderCallError
from multi_bot_agentic.models import EventType, RunState

FALLBACK_KEY: Final[str] = "fallback_providers"
# Key of a ``run_failed`` payload that describes the failed model call (see FailedAttempt.to_dict).
PROVIDER_ERROR_KEY: Final[str] = "provider_error"
# Key of a delegation result's metadata: the same for the sub-agent's failed model call, or ``None``. Logs of
# versions that recorded the provider's own message do not have the key.
CHILD_PROVIDER_ERROR_KEY: Final[str] = "child_provider_error"

# What an adapter may raise for a failed call.
CALL_ERRORS: Final[tuple[type[Exception], ...]] = (OSError, RuntimeError, ValueError, HTTPException)
# The exception classes an event may name. Another class is recorded as the closest one it derives from, so that no
# name made up at run time reaches the log.
_NAMED_EXCEPTIONS: Final[frozenset[type[BaseException]]] = frozenset(
    {
        *CALL_ERRORS,
        BilledCallError,
        BrokenPipeError,
        ConnectionAbortedError,
        ConnectionError,
        ConnectionRefusedError,
        ConnectionResetError,
        FileNotFoundError,
        HTTPError,
        InvalidURL,
        JSONDecodeError,
        PermissionError,
        ProviderCallError,
        RecursionError,
        TimeoutError,
        URLError,
        UnicodeError,
        socket.gaierror,
        ssl.SSLCertVerificationError,
        ssl.SSLError,
    }
)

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
        if error.status is not None:
            return _http_failure(error.status)
        return CallFailure(TIMEOUT, retryable=True) if error.timed_out else CallFailure(OTHER)
    if isinstance(error, HTTPError):
        return _http_failure(error.code)
    if isinstance(error, URLError):
        # urllib wraps every error of opening the connection, local ones included; a string reason is a bad URL.
        reason = error.reason
        if isinstance(reason, HTTPError):
            return _http_failure(reason.code)
        return (_transport_failure(reason) if isinstance(reason, OSError) else None) or CallFailure(OTHER)
    return _transport_failure(error) or CallFailure(OTHER)


def _http_failure(status: Any) -> CallFailure:
    if not isinstance(status, int):
        return CallFailure(OTHER)
    status = int(status)  # An adapter may use http.HTTPStatus.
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
    """A model call attempt that failed: the provider and how it failed.

    Attributes:
        provider: Provider that was asked.
        failure: How it failed.
        exception: Class name of the exception its adapter raised.
        message: The exception's own text. It can repeat the prompt, so it is for the operator's eyes only:
            it is in no event, no export, and not in this object's ``repr``.
    """

    provider: str
    failure: CallFailure
    exception: str = ""
    message: str = field(default="", repr=False, compare=False)

    @classmethod
    def from_error(cls, provider: str, failure: CallFailure, error: BaseException) -> FailedAttempt:
        """Describe the exception an adapter raised. One that cannot be printed has an empty message."""

        name = next((item.__name__ for item in type(error).__mro__ if item in _NAMED_EXCEPTIONS), "Exception")
        try:
            message = str(error)
        except Exception:
            message = ""
        return cls(provider, failure, name, message)

    def __str__(self) -> str:
        return f"{self.provider} ({self.failure.label})"

    def to_dict(self) -> dict[str, Any]:
        """Return what a ``run_failed`` event records about the failed call: everything but its message."""

        return {
            "provider": self.provider,
            "error_class": self.failure.error_class,
            "status": self.failure.status,
            "exception": self.exception,
        }


def failure_reason(attempts: Sequence[FailedAttempt], *, has_fallbacks: bool = True) -> str:
    """Return the failure reason of a run whose model call no provider answered, without provider text.

    Args:
        attempts: The call's failed attempts, in order. The last one either was not retryable or was the
            last provider's.
        has_fallbacks: Whether the run has fallback providers.
    """

    last = attempts[-1]
    if has_fallbacks and last.failure.retryable:
        return f"{ALL_FAILED}: {', '.join(str(attempt) for attempt in attempts)}"
    # Trace exports read the status of a failed run from "HTTP Error NNN", as urllib words it.
    status = last.failure.status
    label = last.failure.label if status is None else f"HTTP Error {status}"
    ending = "; not sent to another provider" if has_fallbacks else f" ({last.exception})"
    return f"provider {last.provider} failed: {label}{ending}"


def without_provider_text(record: Mapping[str, Any]) -> dict[str, Any]:
    """Return an event payload or an observation without the provider text an earlier version put in it.

    Those versions gave the manager of a failed sub-agent the message of the sub-agent's provider. The message is
    dropped before a run is continued or forked, because the next model would see it and new events would repeat it.
    The observations of a checkpoint payload are handled too.
    """

    cleaned = dict(record)
    metadata = record.get("metadata")
    if (
        isinstance(metadata, dict)
        and "child_run_id" in metadata
        and metadata.get("child_state") == RunState.FAILED.value
        and CHILD_PROVIDER_ERROR_KEY not in metadata
        and "content" in record
    ):
        cleaned["content"] = f"specialist {metadata.get('specialist_id')} ended in failed (reason withheld)"
    observations = record.get("observations")
    if isinstance(observations, list):
        cleaned["observations"] = [
            without_provider_text(item) if isinstance(item, dict) else item for item in observations
        ]
    return cleaned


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
    attributed = False
    target: Any = None
    for event in events:
        if event.seq <= inherited_through_seq:
            continue
        payload = event.payload
        if event.event_type == EventType.LLM_ATTEMPT_FAILED.value:
            keys = ("step", "attempt", "provider", "model", "error_class", "status", "usage_reported", "next_provider")
            failed.append({"seq": event.seq, **{key: payload.get(key) for key in keys}})
        elif event.event_type == EventType.ACTION_RESULT.value and payload.get("kind") == "llm":
            # A resume without fallback providers records no provider here: the call's target answered.
            attributed = attributed or "provider" in payload
            provider = payload.get("provider", target)
            if isinstance(provider, str):
                answers[provider] = answers.get(provider, 0) + 1
        elif event.event_type == EventType.ACTION_REQUESTED.value and payload.get("action") == "call_llm":
            target = payload.get("target")
    if not (providers or failed or attributed):
        return None
    return {
        "providers": list(providers),
        "failed_attempts": failed,
        "attempts_without_usage": sum(1 for item in failed if item["usage_reported"] is not True),
        "answered_by": dict(sorted(answers.items())),
    }
