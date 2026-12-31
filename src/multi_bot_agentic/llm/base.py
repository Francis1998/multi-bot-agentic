"""Base provider interface for LLM adapters."""

from __future__ import annotations

import json
import re
from typing import Any, Final, Protocol

from multi_bot_agentic.models import ModelOutput, ModelRequest, ToolSpec, Usage

_MODEL_ID: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+\[\]-]{0,127}")
_FINISH_REASON: Final[re.Pattern[str]] = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")


def model_id(value: Any) -> str | None:
    """Return a model id a provider reported, or ``None`` when it is not shaped like one.

    Model ids are recorded and exported as metadata, so free text in their place must not pass as one.
    """

    return value if isinstance(value, str) and _MODEL_ID.fullmatch(value) else None


def finish_reason(value: Any) -> str | None:
    """Return a finish reason a provider reported, or ``None`` when it is not a single word like ``max_tokens``."""

    return value if isinstance(value, str) and _FINISH_REASON.fullmatch(value) else None


class ProviderCallError(RuntimeError):
    """A failed model call whose adapter knows why it failed.

    Fallback providers are chosen by these attributes, never by the message.

    Attributes:
        status: HTTP status the provider answered with, if known. It decides even when the call also timed out.
        timed_out: True when the call exceeded its timeout.
    """

    def __init__(self, message: str, *, status: int | None = None, timed_out: bool = False) -> None:
        """Create the error.

        Args:
            message: What went wrong. It may quote the provider: the operator sees it, no event records it.
            status: HTTP status the provider answered with.
            timed_out: Whether the call exceeded its timeout.
        """

        super().__init__(message)
        self.status = status
        self.timed_out = timed_out


class BilledCallError(ProviderCallError):
    """A model call that failed after its provider reported usage or cost, so it may still be billed.

    The runner records the call's ``llm_usage`` before the run fails with this error's message, or goes
    on to a fallback provider.

    Attributes:
        usage: Usage the provider reported for the failed call, if any.
        model: Model id the call is priced as, if known.
        cost_usd: Cost the provider reported itself, if any.
    """

    def __init__(
        self,
        message: str,
        *,
        usage: Usage | None,
        model: str | None = None,
        cost_usd: float | None = None,
        status: int | None = None,
        timed_out: bool = False,
    ) -> None:
        """Create the error.

        Args:
            message: What went wrong. It may quote the provider: the operator sees it, no event records it.
            usage: Usage the provider reported.
            model: Model id the call is priced as.
            cost_usd: Cost the provider reported itself.
            status: HTTP status the provider answered with.
            timed_out: Whether the call exceeded its timeout.
        """

        super().__init__(message, status=status, timed_out=timed_out)
        self.usage = usage
        self.model = model
        self.cost_usd = cost_usd


class LLMAdapter(Protocol):
    """Protocol implemented by all LLM providers."""

    provider_name: str

    def complete(self, request: ModelRequest, timeout_seconds: float) -> ModelOutput:
        """Return normalized model output.

        Args:
            request: Normalized model request.
            timeout_seconds: Provider timeout budget.

        Returns:
            Normalized model output.
        """


def render_tool_catalog(tools: tuple[ToolSpec, ...]) -> str:
    """Render advertised tools as a prompt section.

    Args:
        tools: Tool catalog from ``ModelRequest.tools``.

    Returns:
        A section starting with a blank line, or an empty string when no tools
        are advertised so existing prompts stay byte-for-byte unchanged.
    """

    if not tools:
        return ""
    lines = [
        "",
        "",
        "Available tools (request one with TOOL:<name>:<JSON object of arguments, or plain text "
        "for a single-argument tool>):",
    ]
    for spec in tools:
        line = f"- {spec.name}: {spec.description}"
        signature = spec.signature()
        if signature:
            line += f" Arguments: {signature}."
        lines.append(line)
    return "\n".join(lines)


def render_output_contract(schema: dict[str, Any] | bool | None) -> str:
    """Render a run's output schema as a prompt section.

    Args:
        schema: ``ModelRequest.output_schema``.

    Returns:
        A section starting with a blank line that asks for a JSON final answer and holds the
        compact schema, or an empty string without a schema so existing prompts stay unchanged.
    """

    if schema is None:
        return ""
    compact = json.dumps(schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return (
        "\n\nFinal answer contract: when finished, reply DONE: followed by only a JSON document "
        "(or exactly one ```json fenced block) that validates against this JSON Schema:\n" + compact
    )
