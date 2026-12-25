"""Tests for provider adapter output parsing."""

from __future__ import annotations

import re
import subprocess
from typing import TYPE_CHECKING

import pytest

from multi_bot_agentic.config import build_llm_adapter
from multi_bot_agentic.llm.claude_code_cli import ClaudeCodeCLIAdapter
from multi_bot_agentic.llm.fake import FakeLLMAdapter
from multi_bot_agentic.llm.gemini import GeminiAdapter, _extract_gemini_text
from multi_bot_agentic.llm.kimi import KimiAdapter
from multi_bot_agentic.llm.openai import OpenAIAdapter, _extract_openai_text
from multi_bot_agentic.models import ModelRequest, Observation, ToolSpec

if TYPE_CHECKING:
    from _pytest.monkeypatch import MonkeyPatch


def test_fake_adapter_emits_tool_then_done() -> None:
    """The fake adapter emits deterministic text consumed by the runner."""

    adapter = FakeLLMAdapter()
    first = adapter.complete(
        ModelRequest(goal="demo", observations=(Observation(source="user", content="demo"),)),
        timeout_seconds=1.0,
    )
    second = adapter.complete(
        ModelRequest(
            goal="demo",
            observations=(
                Observation(source="user", content="demo"),
                Observation(source="tool:checklist", content="- demo"),
            ),
        ),
        timeout_seconds=1.0,
    )

    assert first.text.startswith("TOOL:checklist:")
    assert second.text.startswith("DONE:")


def test_openai_parser_consumes_assistant_message() -> None:
    """OpenAI-compatible responses are normalized to assistant text."""

    text = _extract_openai_text({"choices": [{"message": {"content": "DONE: ok"}}]})

    assert text == "DONE: ok"


def test_openai_parser_consumes_structured_content_parts() -> None:
    """Assistant content delivered as a parts list must be joined, not rejected.

    The base Chat Completions contract returns ``message.content`` as a string,
    but several OpenAI-compatible gateways (LiteLLM, vLLM, OpenRouter) return it
    as a list of ``{"type": "text", "text": ...}`` parts. The adapter previously
    only accepted a string and raised ``ValueError`` for the list shape, which
    the runner records as a failed run. Structured text parts must be joined into
    the assistant text.
    """

    text = _extract_openai_text(
        {
            "choices": [
                {
                    "message": {
                        "content": [
                            {"type": "text", "text": "DONE:"},
                            {"type": "text", "text": " ok"},
                        ]
                    }
                }
            ]
        }
    )

    assert text == "DONE: ok"


def test_gemini_parser_consumes_candidate_parts() -> None:
    """Gemini candidate parts are normalized to text."""

    text = _extract_gemini_text({"candidates": [{"content": {"parts": [{"text": "DONE:"}, {"text": " ok"}]}}]})

    assert text == "DONE:\n ok"


def test_gemini_parser_excludes_thought_summary_parts() -> None:
    """Gemini thinking parts (``thought: true``) must never leak into action text.

    Gemini 4 reasoning models can interleave ``{"thought": true, "text": ...}``
    parts with the answer. Including them leaks internal reasoning into
    ``ModelOutput.text``, where stray ``TOOL:`` or ``DONE:`` strings can hijack
    the deterministic decision engine or corrupt JSON Schema outputs.
    """

    text = _extract_gemini_text(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"thought": True, "text": "Maybe call TOOL:echo:wrong first"},
                            {"text": "DONE: verified answer"},
                        ]
                    }
                }
            ]
        }
    )

    assert text == "DONE: verified answer"

    with pytest.raises(ValueError, match="non-thought text"):
        _extract_gemini_text(
            {
                "candidates": [
                    {
                        "content": {"parts": [{"thought": True, "text": "still thinking"}]},
                        "finishReason": "MAX_TOKENS",
                    }
                ]
            }
        )


@pytest.mark.parametrize(
    ("candidate", "message"),
    [
        ({"finishReason": "MALFORMED_FUNCTION_CALL"}, "content (finishReason=MALFORMED_FUNCTION_CALL)"),
        ({"content": {}, "finishReason": "MALFORMED_FUNCTION_CALL"}, "parts (finishReason=MALFORMED_FUNCTION_CALL)"),
        ({"content": {"role": "model"}}, "parts"),
    ],
)
def test_gemini_parser_names_finish_reason_when_candidate_has_no_text(
    candidate: dict[str, object], message: str
) -> None:
    """A Gemini candidate without text parts fails with the ``finishReason`` that explains why.

    Gemini 4 Hydrogen's migration guide warns that prompting for raw-text tool calls with no declared
    tools, which is how this adapter asks for ``TOOL:<name>:<payload>``, can end a response with
    ``MALFORMED_FUNCTION_CALL`` and no content parts. The runner stores the adapter error as the run's
    failure reason, so the error must name the finish reason instead of only the missing field.
    """

    with pytest.raises(ValueError, match=rf"did not include {re.escape(message)}$"):
        _extract_gemini_text({"candidates": [candidate]})


def test_openai_adapter_default_uses_latest_gpt_stack(monkeypatch: MonkeyPatch) -> None:
    """The OpenAI default is GPT-6.2 Sol, which superseded GPT-6.1 Sol on 2026-11-17 at the same price."""

    monkeypatch.setenv("OPENAI_API_KEY", "dummy-key")
    monkeypatch.delenv("OPENAI_MODEL", raising=False)

    adapter = build_llm_adapter("openai")

    assert isinstance(adapter, OpenAIAdapter)
    assert adapter.model == "gpt-6.2-sol"


def test_required_provider_secret_rejects_blank_value(monkeypatch: MonkeyPatch) -> None:
    """Provider construction should fail fast for blank secret values."""

    monkeypatch.setenv("OPENAI_API_KEY", "   ")

    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        build_llm_adapter("openai")


def test_gemini_adapter_default_uses_latest_flash_stack(monkeypatch: MonkeyPatch) -> None:
    """The Gemini default stays on 3.8 Flash until the adapter declares tools natively.

    Google recommends ``gemini-helium`` as the upgrade, but its migration guide warns that raw-text
    tool calls with no declared tools (this adapter's protocol) can fail with ``MALFORMED_FUNCTION_CALL``.
    See ``docs/CONFIGURATION.md#gemini-default`` before changing this default.
    """

    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key")
    monkeypatch.delenv("GEMINI_MODEL", raising=False)

    adapter = build_llm_adapter("gemini")

    assert isinstance(adapter, GeminiAdapter)
    assert adapter.model == "gemini-3.8-flash"


def test_claude_code_adapter_maps_timeout_to_runtime_error(monkeypatch: MonkeyPatch) -> None:
    """A Claude Code CLI timeout must surface as a RuntimeError the runner handles.

    ``subprocess.run`` raises ``subprocess.TimeoutExpired`` when the CLI exceeds
    its timeout budget. That exception is a ``SubprocessError``, not an
    ``OSError``/``RuntimeError``/``ValueError``, so it previously escaped the
    ``AgentRunner`` loop's ``except`` clause and crashed the process instead of
    being recorded as a failed run. The adapter must translate it into a
    ``RuntimeError`` (its documented provider-failure contract).
    """

    def fake_run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd="claude", timeout=1.0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    adapter = ClaudeCodeCLIAdapter(command="claude")
    request = ModelRequest(
        goal="demo",
        observations=(Observation(source="user", content="demo"),),
    )

    with pytest.raises(RuntimeError, match="timed out"):
        adapter.complete(request, timeout_seconds=1.0)


@pytest.mark.parametrize("configured", [None, "", "   "])
def test_claude_code_default_command_runs_print_mode(monkeypatch: MonkeyPatch, configured: str | None) -> None:
    """The default Claude Code command must be non-interactive print mode.

    The adapter writes the prompt to stdin and reads the reply from stdout. Plain
    ``claude`` starts an interactive session, so it can never answer a piped prompt;
    ``claude -p`` reads stdin, prints the response, and exits. A blank
    ``CLAUDE_CODE_COMMAND`` (e.g. copied from ``.env.example``) uses the default.
    """

    if configured is None:
        monkeypatch.delenv("CLAUDE_CODE_COMMAND", raising=False)
    else:
        monkeypatch.setenv("CLAUDE_CODE_COMMAND", configured)
    seen: list[list[str]] = []
    prompts: list[object] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.append(command)
        prompts.append(kwargs.get("input"))
        return subprocess.CompletedProcess(command, 0, stdout="DONE: ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    adapter = build_llm_adapter("claude_code")
    request = ModelRequest(goal="demo", observations=(Observation(source="user", content="demo"),))

    assert adapter.complete(request, timeout_seconds=1.0).text == "DONE: ok"
    assert seen == [["claude", "-p"]]
    assert isinstance(prompts[0], str) and "Goal: demo" in prompts[0]


def test_kimi_adapter_default_uses_latest_k3_stack(monkeypatch: MonkeyPatch) -> None:
    """Kimi adapter defaults should stay on the current K3.1 lineup (the K2 series retires by end of December 2026)."""

    monkeypatch.setenv("KIMI_API_KEY", "dummy-key")
    monkeypatch.delenv("KIMI_MODEL", raising=False)

    adapter = build_llm_adapter("kimi")

    assert isinstance(adapter, KimiAdapter)
    assert adapter.model == "kimi-k3.1-pro"


# Sampling parameters that reasoning models reject: GPT-6 (reasoning effort above "none") and GPT-6.2 (every
# effort) do not accept temperature/top_p/logprobs, and the Kimi K3 series (K3.1 Pro, K3) fixes
# temperature/top_p/n/penalties ("omit them from requests").
_FIXED_OR_UNSUPPORTED = {
    "temperature",
    "top_p",
    "top_k",
    "n",
    "presence_penalty",
    "frequency_penalty",
    "logprobs",
    "top_logprobs",
}


def _captured_payload(monkeypatch: MonkeyPatch, adapter: OpenAIAdapter) -> dict[str, object]:
    captured: dict[str, object] = {}

    def fake_post_json(
        url: str, payload: dict[str, object], headers: dict[str, str], timeout_seconds: float
    ) -> dict[str, object]:
        del url, headers, timeout_seconds
        captured.update(payload)
        return {"choices": [{"message": {"content": "DONE: ok"}, "finish_reason": "stop"}]}

    monkeypatch.setattr("multi_bot_agentic.llm.openai.post_json", fake_post_json)
    request = ModelRequest(goal="demo", observations=(Observation(source="user", content="demo"),))
    assert adapter.complete(request, timeout_seconds=1.0).text == "DONE: ok"
    return captured


@pytest.mark.parametrize(
    ("adapter_cls", "model"),
    [
        (OpenAIAdapter, "gpt-6.2-sol"),
        (OpenAIAdapter, "gpt-6.3-astra"),
        (OpenAIAdapter, "gpt-6.2-astra"),
        (OpenAIAdapter, "gpt-6.1-sol"),
        (KimiAdapter, "kimi-k3.1-pro"),
    ],
)
def test_reasoning_model_payload_uses_max_completion_tokens(
    monkeypatch: MonkeyPatch, adapter_cls: type[OpenAIAdapter], model: str
) -> None:
    """Current GPT-6.2, GPT-6, and Kimi K3.1 models are reasoning models with fixed or unsupported sampling knobs.

    ``max_tokens`` is deprecated in favor of ``max_completion_tokens`` (which counts reasoning
    tokens), so a 500-token ``max_tokens`` cap could be spent entirely on reasoning before any
    visible answer. The payload must use a reasoning-sized ``max_completion_tokens`` and never
    send temperature-style sampling parameters.
    """

    payload = _captured_payload(monkeypatch, adapter_cls(api_key="k", model=model, base_url="https://example.test"))

    assert payload["model"] == model
    assert "max_tokens" not in payload
    max_completion_tokens = payload["max_completion_tokens"]
    assert isinstance(max_completion_tokens, int)
    assert max_completion_tokens >= 25_000
    assert _FIXED_OR_UNSUPPORTED.isdisjoint(payload)


@pytest.mark.parametrize("model", ["gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.2-astra"])
def test_gpt_6_2_chat_payload_sends_tools_as_prompt_text_and_no_effort(monkeypatch: MonkeyPatch, model: str) -> None:
    """A configured GPT-6.2 model gets a Chat Completions request it accepts.

    OpenAI's GPT-6.2 guide (2026-11-17): the API rejects reasoning effort ``none`` (use ``low`` instead of
    ``none`` or ``minimal``), Chat Completions requests must omit ``temperature``, ``top_p``, ``logprobs``, and
    ``top_logprobs``, Flex processing is unsupported, and tool calling requires the Responses API. So the
    request to ``/v1/chat/completions`` carries only the model, the messages, and the completion budget:
    no ``reasoning_effort``, ``service_tier``, or native ``tools``. The tool catalog is prompt text, and the
    model answers with a ``TOOL:`` directive.
    """

    monkeypatch.setenv("OPENAI_API_KEY", "dummy-key")
    monkeypatch.setenv("OPENAI_MODEL", model)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    captured: dict[str, object] = {}

    def fake_post_json(
        url: str, payload: dict[str, object], headers: dict[str, str], timeout_seconds: float
    ) -> dict[str, object]:
        del headers, timeout_seconds
        captured.update(payload, url=url)
        return {"choices": [{"message": {"content": "TOOL:echo:hi"}, "finish_reason": "stop"}]}

    monkeypatch.setattr("multi_bot_agentic.llm.openai.post_json", fake_post_json)
    request = ModelRequest(
        goal="demo",
        observations=(Observation(source="user", content="demo"),),
        tools=(ToolSpec(name="echo", description="Echo text back."),),
    )

    assert build_llm_adapter("openai").complete(request, timeout_seconds=1.0).text == "TOOL:echo:hi"
    assert captured.pop("url") == "https://api.openai.com/v1/chat/completions"
    assert set(captured) == {"model", "messages", "max_completion_tokens"}
    assert captured["model"] == model
    messages = captured["messages"]
    assert isinstance(messages, list)
    assert [message["role"] for message in messages] == ["system", "user"]
    assert "- echo: Echo text back." in messages[-1]["content"]


@pytest.mark.parametrize(
    ("provider", "prefix", "model"),
    [("openai", "OPENAI", "gpt-4o"), ("kimi", "KIMI", "kimi-k3.1-pro-highspeed")],
)
def test_completion_budget_is_configurable_per_provider(
    monkeypatch: MonkeyPatch, provider: str, prefix: str, model: str
) -> None:
    """``*_MAX_COMPLETION_TOKENS`` lowers the budget for overrides with smaller output limits."""

    monkeypatch.setenv(f"{prefix}_API_KEY", "dummy-key")
    monkeypatch.setenv(f"{prefix}_MODEL", model)
    monkeypatch.setenv(f"{prefix}_MAX_COMPLETION_TOKENS", "16384")

    adapter = build_llm_adapter(provider)

    assert isinstance(adapter, OpenAIAdapter)
    assert _captured_payload(monkeypatch, adapter)["max_completion_tokens"] == 16384


@pytest.mark.parametrize("value", ["0", "-5", "lots", "1.5"])
def test_completion_budget_rejects_invalid_values(monkeypatch: MonkeyPatch, value: str) -> None:
    """Invalid budgets fail fast with the variable name instead of reaching the provider."""

    monkeypatch.setenv("OPENAI_API_KEY", "dummy-key")
    monkeypatch.setenv("OPENAI_MAX_COMPLETION_TOKENS", value)

    with pytest.raises(ValueError, match="OPENAI_MAX_COMPLETION_TOKENS must be a positive integer"):
        build_llm_adapter("openai")


@pytest.mark.parametrize(
    "model",
    [
        "gemini-3.8-flash",
        "gemini-helium",
        "gemini-4-hydrogen",
        "gemini-4-neon",
        "gemini-4-carbon",
        "gemini-4-argon",
    ],
)
def test_gemini_payload_sends_no_sampling_parameters(monkeypatch: MonkeyPatch, model: str) -> None:
    """Gemini 4 and 3.x ignore temperature/topP/topK, so the adapter sends no ``generationConfig`` at all.

    Without a ``thinkingConfig`` each model keeps its own default thinking level (``high`` on Helium, Hydrogen, and
    Neon, ``medium`` on Carbon, Argon, and 3.8 Flash), and the ``minimal`` level that Helium accepts but the
    ``gemini-4-*`` models reject is never sent.
    No low ``maxOutputTokens`` cap cuts thinking short either (Neon defaults to 65,536 output tokens per
    request). The model ID goes into the URL path unchanged.
    """

    captured: dict[str, object] = {}

    def fake_post_json(
        url: str, payload: dict[str, object], headers: dict[str, str], timeout_seconds: float
    ) -> dict[str, object]:
        del headers, timeout_seconds
        captured.update(payload, url=url)
        return {"candidates": [{"content": {"parts": [{"text": "DONE: ok"}]}}]}

    monkeypatch.setattr("multi_bot_agentic.llm.gemini.post_json", fake_post_json)
    adapter = GeminiAdapter(api_key="k", model=model)
    request = ModelRequest(goal="demo", observations=(Observation(source="user", content="demo"),))

    assert adapter.complete(request, timeout_seconds=1.0).text == "DONE: ok"
    assert f"/v1beta/models/{model}:generateContent?" in str(captured.pop("url"))
    assert set(captured) == {"contents"}


@pytest.mark.parametrize("model", ["claude-opus-5-5", "claude-fable-5-2"])
def test_claude_code_adapter_adds_no_sampling_flags(monkeypatch: MonkeyPatch, model: str) -> None:
    """Claude 5.5 and Fable 5.2 reject temperature/top_p/top_k, so the CLI adapter only runs the configured command."""

    seen: list[list[str]] = []

    def fake_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="DONE: ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    adapter = ClaudeCodeCLIAdapter(command=f"claude -p --model {model}")
    request = ModelRequest(goal="demo", observations=(Observation(source="user", content="demo"),))

    assert adapter.complete(request, timeout_seconds=1.0).text == "DONE: ok"
    assert seen == [["claude", "-p", "--model", model]]
