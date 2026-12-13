"""Gemini generateContent adapter."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from multi_bot_agentic.llm.base import BilledCallError, render_output_contract, render_tool_catalog
from multi_bot_agentic.llm.http import post_json
from multi_bot_agentic.models import ModelOutput, ModelRequest
from multi_bot_agentic.usage import parse_gemini_usage


class GeminiAdapter:
    """Adapter for Google's Gemini generateContent API."""

    provider_name = "gemini"

    def __init__(self, api_key: str, model: str) -> None:
        """Initialize the adapter.

        Args:
            api_key: Gemini API key.
            model: Gemini model name.
        """

        self.api_key = api_key
        self.model = model

    def complete(self, request: ModelRequest, timeout_seconds: float) -> ModelOutput:
        """Call Gemini and normalize text output and token usage (``usageMetadata``).

        Args:
            request: Normalized model request.
            timeout_seconds: Provider timeout budget.

        Returns:
            Normalized model output.

        Raises:
            BilledCallError: If the response has no usable text but reported usage.
        """

        prompt = _render_prompt(request)
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{quote(self.model, safe='')}:generateContent?key={quote(self.api_key, safe='')}"
        )
        decoded = post_json(
            url,
            {"contents": [{"role": "user", "parts": [{"text": prompt}]}]},
            {},
            timeout_seconds,
        )
        usage = parse_gemini_usage(decoded.get("usageMetadata"))
        try:
            text = _extract_gemini_text(decoded)
        except ValueError as error:
            if usage is None:
                raise
            raise BilledCallError(str(error), usage=usage, model=self.model) from error
        return ModelOutput(
            provider=self.provider_name,
            text=text[: request.max_output_chars],
            raw={"model": self.model},
            usage=usage,
            model=self.model,
        )


def _render_prompt(request: ModelRequest) -> str:
    """Render a Gemini prompt.

    Args:
        request: Normalized model request.

    Returns:
        Prompt string.
    """

    observations = "\n".join(f"- {observation.source}: {observation.content}" for observation in request.observations)
    return (
        "You are an agent worker. Return concise text. Use TOOL:echo:<text> for safe tool use "
        "or DONE:<answer> when finished.\n\n"
        f"Goal: {request.goal}\n\nObservations:\n{observations}"
        f"{render_tool_catalog(request.tools)}{render_output_contract(request.output_schema)}"
    )


def _extract_gemini_text(decoded: dict[str, Any]) -> str:
    """Extract text from a Gemini response.

    Args:
        decoded: Provider JSON response.

    Returns:
        Generated text.

    Raises:
        ValueError: If the response shape is not recognized.
    """

    candidates = decoded.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise ValueError("Gemini response did not include candidates")
    first_candidate = candidates[0]
    if not isinstance(first_candidate, dict):
        raise ValueError("Gemini candidate was not an object")
    content = first_candidate.get("content")
    if not isinstance(content, dict):
        raise ValueError(f"Gemini candidate did not include content{_finish_reason_suffix(first_candidate)}")
    parts = content.get("parts")
    if not isinstance(parts, list):
        raise ValueError(f"Gemini content did not include parts{_finish_reason_suffix(first_candidate)}")
    text_parts = [part.get("text") for part in parts if isinstance(part, dict) and part.get("thought") is not True]
    visible = [part for part in text_parts if isinstance(part, str)]
    if not visible and any(isinstance(part, dict) and part.get("thought") is True for part in parts):
        raise ValueError(
            f"Gemini candidate included only thought parts and no non-thought text"
            f"{_finish_reason_suffix(first_candidate)}"
        )
    return "\n".join(visible)


def _finish_reason_suffix(candidate: dict[str, Any]) -> str:
    """Describe why Gemini stopped a candidate that has no text parts.

    For example, Gemini 4 Hydrogen can stop with ``MALFORMED_FUNCTION_CALL`` when it tries to
    call a tool that was described in the prompt but not declared.

    Args:
        candidate: First candidate of a Gemini response.

    Returns:
        A space and ``(finishReason=<reason>)``, or an empty string when the reason is absent.
    """

    reason = candidate.get("finishReason")
    return f" (finishReason={reason})" if isinstance(reason, str) and reason else ""
