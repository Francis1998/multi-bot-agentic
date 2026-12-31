"""Claude Code CLI adapter."""

from __future__ import annotations

import json
import shlex
import subprocess
from itertools import pairwise
from typing import Any

from multi_bot_agentic.llm.base import (
    BilledCallError,
    ProviderCallError,
    model_id,
    render_output_contract,
    render_tool_catalog,
)
from multi_bot_agentic.models import ModelOutput, ModelRequest, Usage
from multi_bot_agentic.usage import parse_anthropic_usage

# Print mode (-p) is Claude Code's non-interactive mode: it reads the prompt from stdin,
# prints the reply, and exits. Plain ``claude`` would start an interactive session.
DEFAULT_CLAUDE_CODE_COMMAND = "claude -p"


class ClaudeCodeCLIAdapter:
    """Adapter that consumes output from a local Claude Code CLI command.

    The prompt is written to the command's stdin, so the command must run Claude Code
    non-interactively (print mode, ``-p``), e.g. ``claude -p --model claude-opus-5-6``. Add
    ``--output-format json`` to record the call's token usage and Claude Code's own cost estimate
    (``total_cost_usd``); plain-text output carries no usage.
    """

    provider_name = "claude_code"

    def __init__(self, command: str) -> None:
        """Initialize the adapter.

        Args:
            command: Shell-like command string, parsed with shlex and executed without a shell.
        """

        self.command = command

    def complete(self, request: ModelRequest, timeout_seconds: float) -> ModelOutput:
        """Run Claude Code and normalize its reply (and, for JSON output, usage and cost).

        Args:
            request: Normalized model request.
            timeout_seconds: Provider timeout budget.

        Returns:
            Normalized model output.

        Raises:
            BilledCallError: If Claude Code failed (nonzero exit, an error or unusable result, or a timeout) but
                reported usage or cost.
            ProviderCallError: If Claude Code timed out or failed without reporting usage. Both errors carry
                the HTTP status of the API error when the JSON result names one (``api_error_status``).
        """

        command = shlex.split(self.command)
        if not command:
            raise ValueError("Claude Code command cannot be empty")
        try:
            completed = subprocess.run(
                command,
                input=_render_prompt(request),
                capture_output=True,
                check=False,
                text=True,
                timeout=timeout_seconds,
            )
        except subprocess.TimeoutExpired as error:
            message = f"Claude Code timed out after {timeout_seconds}s: {command[0]}"
            # The process may have printed its whole result before it hung: keep what that call cost.
            result = _json_result(_captured_text(error.stdout))
            usage, model, cost = _accounting(result) if result is not None else (None, None, None)
            status = _api_error_status(result)
            if usage is not None or cost is not None:
                raise BilledCallError(
                    message, usage=usage, model=model, cost_usd=cost, status=status, timed_out=True
                ) from error
            raise ProviderCallError(message, status=status, timed_out=True) from error
        result = _json_result(completed.stdout)
        usage, model, cost = _accounting(result) if result is not None else (None, None, None)
        failure: str | None = None
        if completed.returncode != 0:
            details = completed.stderr.strip() or _result_text(result) or completed.stdout.strip()
            failure = f"Claude Code exited with {completed.returncode}: {details}"
        elif result is not None:
            failure = _result_problem(result)
        elif _asks_for_json(command):
            failure = f"Claude Code did not print one complete JSON result: {completed.stdout.strip()}"
        if failure is not None:
            status = _api_error_status(result)
            # Error results still carry the usage and cost of what ran, so the call may be billed.
            if usage is not None or cost is not None:
                raise BilledCallError(failure, usage=usage, model=model, cost_usd=cost, status=status)
            raise ProviderCallError(failure, status=status)
        raw: dict[str, Any] = {"command": command[0], "returncode": completed.returncode}
        if result is None:
            return ModelOutput(
                provider=self.provider_name,
                text=completed.stdout.strip()[: request.max_output_chars],
                raw=raw,
            )
        raw["output_format"] = "json"
        if model is not None:
            raw["model"] = model
        return ModelOutput(
            provider=self.provider_name,
            text=result["result"].strip()[: request.max_output_chars],
            raw=raw,
            usage=usage,
            model=model,
            cost_usd=cost,
        )


def _asks_for_json(command: list[str]) -> bool:
    """Return whether the command passes ``--output-format json``."""

    return "--output-format=json" in command or ("--output-format", "json") in pairwise(command)


def _result_text(result: dict[str, Any] | None) -> str:
    """Return what a failed JSON result says about its failure (its ``result`` text or its ``errors``)."""

    if result is None:
        return ""
    text, errors = result.get("result"), result.get("errors")
    if isinstance(text, str) and text.strip():
        return text.strip()
    return "; ".join(item for item in errors if isinstance(item, str)) if isinstance(errors, list) else ""


def _result_problem(result: dict[str, Any]) -> str | None:
    """Return why a JSON result holds no answer, or ``None`` when it does.

    A result whose structure is wrong is a failure: its text may be an error message, which must not become the answer.
    """

    subtype, is_error = result.get("subtype") or "error", result.get("is_error", False)
    if is_error is True or str(subtype).startswith("error_"):
        return ": ".join(filter(None, [f"Claude Code reported an error result: {subtype}", _result_text(result)]))
    if is_error is not False:
        return f"Claude Code printed a result whose is_error is not true or false: {_result_text(result)}"
    if not isinstance(result.get("result"), str):
        return "Claude Code printed a result without text"
    return None


def _captured_text(output: str | bytes | None) -> str:
    """Return the output captured before a timeout; ``subprocess`` reports it as bytes even in text mode."""

    if isinstance(output, bytes):
        return output.decode("utf-8", errors="replace")
    return output or ""


def _json_result(stdout: str) -> dict[str, Any] | None:
    """Return the result object Claude Code prints with ``--output-format json``, else ``None``."""

    text = stdout.strip()
    if not text.startswith("{"):
        return None
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    if not isinstance(payload, dict) or payload.get("type") != "result":
        return None
    return payload


def _api_error_status(result: dict[str, Any] | None) -> int | None:
    """Return the HTTP status of the API error that ended the session, when the JSON result names one."""

    status = result.get("api_error_status") if result is not None else None
    return status if type(status) is int and 400 <= status <= 599 else None


def _accounting(result: dict[str, Any]) -> tuple[Usage | None, str | None, float | None]:
    """Return the usage, the model (when exactly one ran), and the cost a JSON result reports."""

    models = result.get("modelUsage")
    model_names = sorted(name for name in models if isinstance(name, str)) if isinstance(models, dict) else []
    cost = result.get("total_cost_usd")
    return (
        _model_usage(models) or parse_anthropic_usage(result.get("usage")),
        model_id(model_names[0]) if len(model_names) == 1 else None,
        float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None,
    )


def _model_usage(models: Any) -> Usage | None:
    """Sum the per-model ``modelUsage`` counts, which (unlike ``usage``) include subagents.

    Each entry reports ``inputTokens`` without cache reads and writes, so ``cacheReadInputTokens``
    and ``cacheCreationInputTokens`` are added to the input; cache reads are the cached tokens.
    ``thinkingTokens`` is already part of output. Report its sum only if every model supplies it.
    """

    if not isinstance(models, dict) or not models:
        return None
    input_tokens = output_tokens = cached = 0
    reasoning: int | None = 0
    for entry in models.values():
        if not isinstance(entry, dict):
            return None
        usage = parse_anthropic_usage(
            {
                "input_tokens": entry.get("inputTokens"),
                "output_tokens": entry.get("outputTokens"),
                "cache_read_input_tokens": entry.get("cacheReadInputTokens"),
                "cache_creation_input_tokens": entry.get("cacheCreationInputTokens"),
            }
        )
        if usage is None or usage.input_tokens is None or usage.output_tokens is None:
            return None
        input_tokens += usage.input_tokens
        output_tokens += usage.output_tokens
        cached += usage.cached_input_tokens or 0
        thinking = entry.get("thinkingTokens")
        if type(thinking) is not int or not 0 <= thinking <= usage.output_tokens:
            reasoning = None
        elif reasoning is not None:
            reasoning += thinking
    return Usage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_input_tokens=cached,
        reasoning_tokens=reasoning,
        total_tokens=input_tokens + output_tokens,
    )


def _render_prompt(request: ModelRequest) -> str:
    """Render stdin prompt for Claude Code.

    Args:
        request: Normalized model request.

    Returns:
        Prompt string.
    """

    observations = "\n".join(f"- {observation.source}: {observation.content}" for observation in request.observations)
    return (
        "Return concise text. Use TOOL:echo:<text> when a safe echo tool is useful. "
        "Use DONE:<answer> when finished.\n\n"
        f"Goal: {request.goal}\n\nObservations:\n{observations}{render_tool_catalog(request.tools)}"
        f"{render_output_contract(request.output_schema)}\n"
    )
