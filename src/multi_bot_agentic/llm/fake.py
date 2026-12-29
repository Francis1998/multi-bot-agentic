"""Deterministic LLM provider for tests and demos."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from email.message import Message
from http import HTTPStatus
from io import BytesIO
from urllib.error import HTTPError

from multi_bot_agentic.llm.base import BilledCallError
from multi_bot_agentic.memory.tools import MEMORY_TOOL_NAMES, READ_TOOLS, hit_texts
from multi_bot_agentic.models import ModelOutput, ModelRequest, Observation
from multi_bot_agentic.skills.tools import (
    LOAD_SKILL,
    READ_SKILL_FILE,
    best_skill,
    first_file,
    first_step,
    skill_call,
)
from multi_bot_agentic.structured_output import CORRECTION_SOURCE, OutputSchema, example_instance
from multi_bot_agentic.usage import estimate_usage

# Model id the fake provider reports by default; the price table prices it at $0.
FAKE_MODEL = "fake"
# A second offline provider, so a run can rehearse a fallback without network access or API keys.
FAKE_BACKUP_PROVIDER = "fake_backup"

_SCRIPTED = re.compile(r"ok|connection|(?:timeout|[45][0-9]{2})(?:\+billed)?")


def parse_fake_failures(text: str) -> tuple[str, ...]:
    """Parse a failure script such as ``503,timeout,ok,429+billed``: one entry per model call, in order.

    ``ok`` answers the call; ``timeout``, ``connection``, or an HTTP status from 400 to 599 fails it, and
    ``+billed`` after a timeout or a status makes the failed call report usage first. Calls after the last
    entry succeed.

    Args:
        text: Comma-separated script; blank means no failures.

    Returns:
        The entries.

    Raises:
        ValueError: If an entry is not one of the above.
    """

    if not text.strip():
        return ()
    entries = tuple(entry.strip() for entry in text.split(","))
    for entry in entries:
        if _SCRIPTED.fullmatch(entry) is None:
            raise ValueError(
                f"invalid scripted failure {entry[:40]!r}; use ok, timeout, connection, or an HTTP status "
                "from 400 to 599; +billed may follow a timeout or a status"
            )
    return entries


class FakeLLMAdapter:
    """Fake provider that emits predictable outputs consumed by the runner."""

    provider_name = "fake"

    def __init__(
        self,
        tool_name: str = "checklist",
        model: str = FAKE_MODEL,
        *,
        provider_name: str = "fake",
        failures: Sequence[str] = (),
    ) -> None:
        """Initialize the adapter.

        Args:
            tool_name: Tool requested on the first turn (``TOOL:<tool_name>:<goal>``).
                Set ``MULTIBOT_FAKE_TOOL`` to demo another tool, such as an MCP tool.
            model: Model id the deterministic usage is priced as (``MULTIBOT_FAKE_MODEL``). The
                default ``fake`` costs nothing; a priced id such as ``gpt-6.2-sol`` rehearses cost
                limits offline.
            provider_name: Name the adapter answers as (``fake`` or ``fake_backup``).
            failures: Scripted outcome of each call, in order (see :func:`parse_fake_failures`;
                ``MULTIBOT_FAKE_FAILURES``). The adapter counts its calls, so a new process starts over.
        """

        self.tool_name = tool_name
        self.model = model
        self.provider_name = provider_name
        self._failures = list(parse_fake_failures(",".join(failures)))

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

        Raises:
            OSError: For a scripted failure, with the exception type a real adapter raises.
            BilledCallError: For a scripted failure that reports usage.
        """

        self._raise_scripted_failure(request)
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
        elif latest is not None and skill_call(latest.metadata) is not None:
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

    def _raise_scripted_failure(self, request: ModelRequest) -> None:
        """Raise the failure scripted for this call, if any."""

        kind, _, billed = (self._failures.pop(0) if self._failures else "ok").partition("+")
        if kind == "ok":
            return
        status = int(kind) if kind.isdigit() else None
        if billed:
            raise BilledCallError(
                f"{self.provider_name} provider: scripted {kind} after reporting usage",
                usage=estimate_usage(request, ""),
                model=self.model,
                status=status,
                timed_out=kind == "timeout",
            )
        if status is not None:
            known = {item.value: item.phrase for item in HTTPStatus}
            raise HTTPError(f"fake://{self.provider_name}", status, known.get(status, "Scripted"), Message(), BytesIO())
        if kind == "timeout":
            raise TimeoutError(f"{self.provider_name} provider: scripted call timed out")
        raise ConnectionRefusedError(f"{self.provider_name} provider: scripted connection failure")

    def _first_argument(self, request: ModelRequest) -> str:
        """Return the first tool call's argument: the goal, or the skill that fits it best."""

        catalog = next((spec for spec in request.tools if spec.name == LOAD_SKILL), None)
        if self.tool_name == LOAD_SKILL and catalog is not None:
            return best_skill(catalog, request.goal) or request.goal[:120]
        return request.goal[:120]


def _skill_turn(observations: tuple[Observation, ...]) -> str:
    """Follow the latest skill result: read the first file its instructions name, or finish with what was used."""

    latest = observations[-1]
    skill = skill_call(latest.metadata) or {}
    if skill.get("status") != "ok":
        return f"DONE: {latest.content.partition(chr(10))[0][:300]}"
    instructions = latest.content
    if skill["op"] == "read_file":
        loads = [item for item in observations if (skill_call(item.metadata) or {}).get("op") == "load"]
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
