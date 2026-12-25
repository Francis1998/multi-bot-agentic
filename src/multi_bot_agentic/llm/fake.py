"""Deterministic LLM provider for tests and demos."""

from __future__ import annotations

import json

from multi_bot_agentic.memory.tools import MEMORY_TOOL_NAMES, READ_TOOLS, hit_texts
from multi_bot_agentic.models import ModelOutput, ModelRequest, Observation
from multi_bot_agentic.skills.tools import (
    LOAD_SKILL,
    READ_SKILL_FILE,
    SKILL_TOOL_NAMES,
    best_skill,
    first_file,
    first_step,
)
from multi_bot_agentic.structured_output import CORRECTION_SOURCE, OutputSchema, example_instance
from multi_bot_agentic.usage import estimate_usage

# Model id the fake provider reports by default; the price table prices it at $0.
FAKE_MODEL = "fake"


class FakeLLMAdapter:
    """Fake provider that emits predictable outputs consumed by the runner."""

    provider_name = "fake"

    def __init__(self, tool_name: str = "checklist", model: str = FAKE_MODEL) -> None:
        """Initialize the adapter.

        Args:
            tool_name: Tool requested on the first turn (``TOOL:<tool_name>:<goal>``).
                Set ``MULTIBOT_FAKE_TOOL`` to demo another tool, such as an MCP tool.
            model: Model id the deterministic usage is priced as (``MULTIBOT_FAKE_MODEL``). The
                default ``fake`` costs nothing; a priced id such as ``gpt-6.2-sol`` rehearses cost
                limits offline.
        """

        self.tool_name = tool_name
        self.model = model

    def complete(self, request: ModelRequest, timeout_seconds: float) -> ModelOutput:
        """Return deterministic model output.

        Args:
            request: Normalized model request.
            timeout_seconds: Provider timeout budget.

        Returns:
            Model output containing either a tool request or final answer, with deterministic
            usage. After a human or a guardrail rejected the tool call, it re-plans by finishing without
            the tool.
            With an output schema, its first final answer is still plain text (like a model that
            ignores the format), so every fake run shows one correction round: after the validation
            errors it answers with a JSON document built from the schema, the goal, and the latest
            tool result. After a long-term memory tool it answers from that result: what it recalled
            (``memory_search``/``memory_get``) or what it stored or deleted. With ``tool_name="load_skill"``
            it loads the skill whose description shares the most words with the goal, reads the first
            bundled file those instructions name, and answers with the skill, its digest, and its first step.
        """

        latest = request.observations[-1] if request.observations else None
        if latest is not None and latest.source == CORRECTION_SOURCE and request.output_schema is not None:
            tool_results = [item for item in request.observations if item.source.startswith("tool:")]
            lines = tool_results[-1].content.splitlines() if tool_results else []
            document = example_instance(
                OutputSchema.from_value(request.output_schema),
                text=request.goal[:120],
                items=[line.strip().removeprefix("- ").removeprefix("* ") for line in lines],
            )
            text = f"DONE: {json.dumps(document, ensure_ascii=False)}"
            mode = "deterministic-corrected-output"
        elif latest is not None and latest.source.startswith("approval:"):
            tool = latest.source.removeprefix("approval:")
            reason = str(latest.metadata.get("reason") or "no reason given")
            text = f"DONE: re-planned without {tool} after a human rejected it ({reason})"
            mode = "deterministic-replan-after-rejection"
        elif latest is not None and latest.source.startswith("guardrail:"):
            tool = latest.source.removeprefix("guardrail:")
            guardrail = str(latest.metadata.get("guardrail") or "a guardrail")
            text = f"DONE: re-planned without {tool} after guardrail {guardrail} rejected the call"
            mode = "deterministic-replan-after-guardrail"
        elif not [observation for observation in request.observations if observation.source.startswith("tool:")]:
            text = f"TOOL:{self.tool_name}:{self._first_argument(request)}"
            mode = "deterministic-checklist-request" if self.tool_name == "checklist" else "deterministic-tool-request"
        elif latest is not None and latest.source.removeprefix("tool:") in MEMORY_TOOL_NAMES:
            text, mode = f"DONE: {_memory_answer(latest)}", "deterministic-memory-answer"
        elif latest is not None and latest.source.removeprefix("tool:") in SKILL_TOOL_NAMES:
            text, mode = _skill_turn(request.observations), "deterministic-skill-answer"
        else:
            text = f"DONE: synthesized plan from {len(request.observations)} observations"
            mode = "deterministic-final"
        return ModelOutput(
            provider=self.provider_name,
            text=text,
            raw={"timeout_seconds": timeout_seconds, "mode": mode},
            usage=estimate_usage(request, text),
            model=self.model,
        )

    def _first_argument(self, request: ModelRequest) -> str:
        """Return the first tool call's argument: the goal, or the skill that fits it best."""

        catalog = next((spec for spec in request.tools if spec.name == LOAD_SKILL), None)
        if self.tool_name == LOAD_SKILL and catalog is not None:
            return best_skill(catalog, request.goal) or request.goal[:120]
        return request.goal[:120]


def _skill_turn(observations: tuple[Observation, ...]) -> str:
    """Follow the latest skill result: read the first file its instructions name, or finish with what was used."""

    latest = observations[-1]
    skill = latest.metadata.get("skill")
    if not isinstance(skill, dict) or skill.get("status") != "ok":
        return f"DONE: {latest.content.splitlines()[0][:300]}"
    instructions = latest.content
    if latest.source == f"tool:{READ_SKILL_FILE}":
        loads = [item for item in observations if item.source == f"tool:{LOAD_SKILL}" and "skill" in item.metadata]
        instructions = loads[-1].content if loads else ""
        used = f" and {skill.get('path')}"
    else:
        used = ""
        path = first_file(instructions)
        if path is not None:
            return f"TOOL:{READ_SKILL_FILE}:{json.dumps({'skill': skill.get('skill'), 'path': path})}"
    step = first_step(instructions)
    answer = f"DONE: followed skill {skill.get('skill')}{used}"
    return f"{answer}; first step: {step}" if step else answer


def _memory_answer(observation: Observation) -> str:
    """Answer from a memory tool result: the recalled texts, or the first line of a write's result."""

    first_line = observation.content.splitlines()[0][:300] if observation.content else ""
    if observation.source.removeprefix("tool:") not in READ_TOOLS:
        return first_line or "memory updated"
    texts = hit_texts(observation.content)
    if texts:
        return "recalled from memory: " + " | ".join(texts)[:300]
    failed = any(f" {status}: " in first_line for status in ("refused", "invalid", "error"))
    return first_line if failed else "nothing recalled from memory"
