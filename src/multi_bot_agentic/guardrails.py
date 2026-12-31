"""Guardrails: content checks on a run's input, tool calls, tool results, and final output.

A guardrail checks one piece of content at one or more *stages* of the Observe -> Decide -> Act loop
and returns a :class:`GuardrailResult`. When it fails, its *action* decides what happens:

* ``block``: a tripwire. The run stops in the terminal ``guardrail_tripped`` state, with the check
  and the stop recorded in one transaction; a blocked tool result is withheld from the model and
  from the event log (only its SHA-256 digest and size are recorded).
* ``reject_call`` (``tool_call`` stage only): the tool is not executed; the model gets a refusal
  observation (``guardrail:<tool>``) and re-plans, like a human rejection.
* ``warn``: the failure is recorded and the run continues.

Stages, in loop order: ``input`` (the goal, before the first model call), ``tool_call`` (every tool
call, before a human is asked to approve it and before it runs), ``tool_result`` (every tool result,
before the model sees it), and ``output`` (the final answer, after output-schema validation).

Guardrails of a stage run in configuration order, and every applicable guardrail runs, so the record
is complete and deterministic. The most severe failure decides the outcome (``block`` over
``reject_call`` over ``warn``). A guardrail that raises, returns something other than a
:class:`GuardrailResult`, or returns metadata that is not JSON fails closed: it counts as a ``block``
failure with the error recorded.

Built-in guardrail types are deterministic and offline: ``deny_patterns``, ``max_chars``, ``pii``,
``secrets``, ``tool_args`` (path-prefix or URL-host allowlists for named tools), ``json_schema``
(the in-house validator of :mod:`multi_bot_agentic.structured_output`), and ``custom``
(``module:function`` or ``file.py:function``). A guardrail set is configured as JSON
(``--guardrails FILE``) and recorded, with its SHA-256 digest, in the first event of a run, so
``resume`` and ``fork`` apply the same guardrails. The design follows the OpenAI Agents SDK
(input, output, and tool guardrails with tripwires), Guardrails AI on-fail actions, NeMo Guardrails
input/output/tool rails, and Pydantic AI output validators, on top of the existing event log.

Nothing here writes to the event log or calls a provider or tool:
:class:`multi_bot_agentic.runner.AgentRunner` runs the checks and records them.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import posixpath
import re
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Final, Protocol, runtime_checkable
from urllib.parse import urlsplit

from multi_bot_agentic.models import Observation
from multi_bot_agentic.schema_validate import is_json_compatible
from multi_bot_agentic.structured_output import (
    OutputExtractionError,
    OutputSchema,
    SchemaError,
    canonical_json,
    extract_json,
    pattern_problem,
)

INPUT: Final[str] = "input"
TOOL_CALL: Final[str] = "tool_call"
TOOL_RESULT: Final[str] = "tool_result"
OUTPUT: Final[str] = "output"
# Stages in loop order.
STAGES: Final[tuple[str, ...]] = (INPUT, TOOL_CALL, TOOL_RESULT, OUTPUT)
TOOL_STAGES: Final[frozenset[str]] = frozenset({TOOL_CALL, TOOL_RESULT})

BLOCK: Final[str] = "block"
REJECT_CALL: Final[str] = "reject_call"
WARN: Final[str] = "warn"
# Failure actions, most severe first.
ACTIONS: Final[tuple[str, ...]] = (BLOCK, REJECT_CALL, WARN)

# Outcomes of one stage evaluation (one ``guardrail_result`` event).
PASSED: Final[str] = "passed"
WARNED: Final[str] = "warned"
REJECTED: Final[str] = "rejected"
TRIPPED: Final[str] = "tripped"
_OUTCOME_OF_ACTION: Final[Mapping[str, str]] = {BLOCK: TRIPPED, REJECT_CALL: REJECTED, WARN: WARNED}

# Key of the guardrail record in a run's first event (``run_created``, or ``run_forked`` for a fork).
GUARDRAILS_KEY: Final[str] = "guardrails"
# Observation source prefix of a tool call a guardrail rejected (``guardrail:<tool>``).
REJECTION_SOURCE_PREFIX: Final[str] = "guardrail:"

MAX_GUARDRAILS: Final[int] = 64
MAX_PATTERNS: Final[int] = 64
MAX_NAME_CHARS: Final[int] = 64
# Longest reason (characters) a check records; reasons are shown to the model and exported in traces.
MAX_REASON_CHARS: Final[int] = 500
# Largest JSON (characters) a check's metadata may record.
MAX_METADATA_CHARS: Final[int] = 4_096
MAX_CONFIG_FILE_BYTES: Final[int] = 1_048_576
# Longest text (characters) deny_patterns search: Python's re has no timeout, so a longer text fails closed.
MAX_PATTERN_TEXT_CHARS: Final[int] = 65_536
_REPETITION = re.compile(r"\{(\d*)(,?)(\d*)\}")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_REF = re.compile(r"(?P<target>[^:]+):(?P<attr>[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)")


class GuardrailConfigError(ValueError):
    """A guardrail configuration (or a recorded one) is invalid. Nothing was run or written."""


class GuardrailUnavailableError(Exception):
    """Raise from a check to fail closed with a message that is recorded.

    Other exceptions are recorded by type only, because their messages can quote the checked content;
    the message of this one must not.
    """


@dataclass(frozen=True)
class GuardrailContext:
    """What a guardrail checks at one stage.

    Attributes:
        stage: ``input``, ``tool_call``, ``tool_result``, or ``output``.
        text: The content checked: the goal, the tool call's argument values (one per line, keys in
            sorted order), the tool result, or the final answer.
        run_id: Run being checked.
        step: Step being checked, numbered like ``history`` (``0`` is the start of the run).
        tool: Tool of a ``tool_call`` / ``tool_result`` check.
        arguments: Arguments of a ``tool_call`` check.
        ok: Whether the tool succeeded (``tool_result``).
        metadata: Tool result metadata (``tool_result``).
        value: The validated JSON document of an ``output`` check in a run with an output schema.
        bot: Bot active at the check, if any.
        options: The ``options`` object of the guardrail's configuration (custom guardrails).
    """

    stage: str
    text: str
    run_id: str = ""
    step: int = 0
    tool: str | None = None
    arguments: Mapping[str, Any] = field(default_factory=dict)
    ok: bool | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    value: Any = None
    bot: str | None = None
    options: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GuardrailResult:
    """A guardrail's verdict.

    Attributes:
        passed: Whether the content passed.
        reason: Why it failed. Never quote the checked content: reasons are recorded, shown to the
            model (``reject_call``), and exported in traces.
        metadata: JSON-serializable details that are safe to persist (counts, categories, paths).
    """

    passed: bool
    reason: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def ok(cls, **metadata: Any) -> GuardrailResult:
        """Return a passing result."""

        return cls(passed=True, metadata=metadata)

    @classmethod
    def fail(cls, reason: str, **metadata: Any) -> GuardrailResult:
        """Return a failing result with a reason that does not quote the checked content."""

        return cls(passed=False, reason=reason, metadata=metadata)


@runtime_checkable
class Guardrail(Protocol):
    """A content check the runner applies at one or more stages.

    Implementations must be deterministic: ``resume`` and ``fork`` apply the same guardrails, and
    the recorded checks are the audit trail of the run.
    """

    @property
    def name(self) -> str:
        """Unique name of the guardrail in its set (recorded in every check)."""

    @property
    def stages(self) -> tuple[str, ...]:
        """Stages the guardrail checks."""

    @property
    def action(self) -> str:
        """What a failure does: ``block``, ``reject_call`` (``tool_call`` only), or ``warn``."""

    def applies_to(self, stage: str, tool: str | None) -> bool:
        """Return whether the guardrail checks this stage (and, for tool stages, this tool)."""

    def check(self, context: GuardrailContext) -> GuardrailResult:
        """Check the content of ``context``."""

    def describe(self) -> dict[str, Any]:
        """Return the JSON configuration recorded in the run (it determines the set's digest)."""


@dataclass(frozen=True)
class GuardrailCheck:
    """One guardrail's verdict in one stage evaluation, as recorded.

    Attributes:
        guardrail: Guardrail name.
        passed: Whether the content passed.
        action: The action of a failure (``block`` for a guardrail that failed closed).
        reason: Why it failed.
        metadata: Recorded details.
        error: The exception or invalid return value of a guardrail that failed closed.
    """

    guardrail: str
    passed: bool
    action: str = BLOCK
    reason: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)
    error: str | None = None

    def to_payload(self) -> dict[str, Any]:
        """Return the recorded check: just the name for a pass, every detail for a failure."""

        if self.passed:
            return {"guardrail": self.guardrail, "passed": True}
        payload: dict[str, Any] = {
            "guardrail": self.guardrail,
            "passed": False,
            "action": self.action,
            "reason": self.reason,
        }
        if self.metadata:
            payload["metadata"] = dict(self.metadata)
        if self.error is not None:
            payload["error"] = self.error
        return payload

    @classmethod
    def from_payload(cls, payload: Any) -> GuardrailCheck:
        """Rebuild a recorded check (malformed fields get neutral values)."""

        data = payload if isinstance(payload, Mapping) else {}
        metadata = data.get("metadata")
        error = data.get("error")
        return cls(
            guardrail=str(data.get("guardrail") or "unknown"),
            passed=data.get("passed") is True,
            action=str(data.get("action") or BLOCK),
            reason=str(data.get("reason") or ""),
            metadata=dict(metadata) if isinstance(metadata, Mapping) else {},
            error=str(error) if error is not None else None,
        )


def _severity(check: GuardrailCheck) -> int:
    """Return the rank of a verdict: the most severe failure first, a pass last."""

    return len(ACTIONS) if check.passed else ACTIONS.index(check.action)


@dataclass(frozen=True)
class GuardrailEvaluation:
    """Every applicable guardrail's verdict at one stage: one ``guardrail_result`` event.

    Attributes:
        stage: Stage checked.
        step: Step checked (``history`` numbering).
        target: Tool of a tool-stage check.
        checks: Verdicts in configuration order.
    """

    stage: str
    step: int
    target: str | None
    checks: tuple[GuardrailCheck, ...]

    @classmethod
    def merge(cls, evaluations: Iterable[GuardrailEvaluation | None]) -> GuardrailEvaluation | None:
        """Combine evaluations of several texts by the same guardrails into one: each guardrail's worst verdict."""

        merged: GuardrailEvaluation | None = None
        for evaluation in evaluations:
            if merged is None or evaluation is None:
                merged = merged or evaluation
                continue
            pairs = zip(merged.checks, evaluation.checks, strict=True)
            merged = replace(merged, checks=tuple(min(pair, key=_severity) for pair in pairs))
        return merged

    @property
    def triggered(self) -> GuardrailCheck | None:
        """Return the first failed check with the most severe action, or ``None`` when all passed."""

        failures = [check for check in self.checks if not check.passed]
        if not failures:
            return None
        return min(failures, key=lambda check: ACTIONS.index(check.action))

    @property
    def outcome(self) -> str:
        """Return ``passed``, ``warned``, ``rejected``, or ``tripped``."""

        triggered = self.triggered
        return PASSED if triggered is None else _OUTCOME_OF_ACTION[triggered.action]

    def to_payload(self) -> dict[str, Any]:
        """Return the ``guardrail_result`` event payload."""

        payload: dict[str, Any] = {"stage": self.stage, "step": self.step, "target": self.target}
        payload["outcome"] = self.outcome
        triggered = self.triggered
        if triggered is not None:
            payload["guardrail"] = triggered.guardrail
            payload["action"] = triggered.action
            payload["reason"] = triggered.reason
        payload["checks"] = [check.to_payload() for check in self.checks]
        return payload

    @classmethod
    def from_payload(cls, payload: Any) -> GuardrailEvaluation:
        """Rebuild a recorded evaluation (a ``guardrail_result`` event payload)."""

        data = payload if isinstance(payload, Mapping) else {}
        step = data.get("step")
        target = data.get("target")
        checks = data.get("checks")
        return cls(
            stage=str(data.get("stage") or "unknown"),
            step=step if isinstance(step, int) and not isinstance(step, bool) else 0,
            target=str(target) if isinstance(target, str) and target else None,
            checks=tuple(GuardrailCheck.from_payload(item) for item in checks) if isinstance(checks, list) else (),
        )


@dataclass(frozen=True)
class GuardrailTrip:
    """The tripwire that stopped a run (state ``guardrail_tripped``).

    Attributes:
        guardrail: Name of the guardrail that blocked.
        stage: Stage it blocked at.
        step: Step it blocked in (``history`` numbering).
        reason: Why.
        target: Tool of a tool-stage trip.
    """

    guardrail: str
    stage: str
    step: int
    reason: str
    target: str | None = None

    @property
    def summary(self) -> str:
        """Return which guardrail tripped where, without its reason (recorded as the run's failure reason)."""

        where = f"{self.stage} stage" if self.target is None else f"{self.stage} stage ({self.target})"
        return f"guardrail {self.guardrail} tripped at the {where}"

    @property
    def message(self) -> str:
        """Return the summary with the check's reason (built-in reasons never quote the checked content)."""

        return f"{self.summary}: {self.reason}"

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation."""

        return {
            "guardrail": self.guardrail,
            "stage": self.stage,
            "step": self.step,
            "target": self.target,
            "reason": self.reason,
        }

    @classmethod
    def from_evaluation(cls, evaluation: GuardrailEvaluation) -> GuardrailTrip | None:
        """Return the trip an evaluation records, or ``None`` when it did not trip."""

        triggered = evaluation.triggered
        if triggered is None or triggered.action != BLOCK:
            return None
        return cls(
            guardrail=triggered.guardrail,
            stage=evaluation.stage,
            step=evaluation.step,
            reason=triggered.reason,
            target=evaluation.target,
        )


# ---------------------------------------------------------------------------------------------
# Built-in detectors. Every pattern is anchored by a literal or bounded in length, so a scan is
# linear in the text: unlike ObservationRedactor's email pattern, the email detector starts at
# each "@" and reads bounded windows around it.
# ---------------------------------------------------------------------------------------------

PII_KINDS: Final[tuple[str, ...]] = ("email", "phone", "ssn")
SECRET_KINDS: Final[tuple[str, ...]] = (
    "api_key",
    "aws_access_key",
    "bearer_token",
    "github_token",
    "google_api_key",
    "private_key",
    "slack_token",
)
_EMAIL_LOCAL_CHARS: Final[frozenset[str]] = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._%+-"
)
_EMAIL_DOMAIN = re.compile(r"[A-Za-z0-9.\-]{1,253}\.[A-Za-z]{2,}")
_EMAIL_DOMAIN_WINDOW: Final[int] = 320
# The same SSN and phone shapes ObservationRedactor redacts.
_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_PHONE = re.compile(r"(?<!\w)(?:\+?\d{1,3}[.\s-]?)?(?:\(\d{3}\)|\d{3})[.\s-]?\d{3}[.\s-]?\d{4}(?!\w)")
_SECRETS: Final[Mapping[str, re.Pattern[str]]] = {
    "api_key": re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"),
    "aws_access_key": re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    "bearer_token": re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]{16,}=*"),
    "github_token": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})"),
    "google_api_key": re.compile(r"\bAIza[0-9A-Za-z\-_]{35}"),
    "private_key": re.compile(r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----"),
    "slack_token": re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}"),
}
# A whole key, or the rest of the text when its end is missing.
_PRIVATE_KEY_BLOCK: Final[re.Pattern[str]] = re.compile(
    rf"(?s){_SECRETS['private_key'].pattern}.*?(?:-----END [A-Z ]{{0,40}}PRIVATE KEY-----|\Z)"
)
_KIND_LABELS: Final[Mapping[str, str]] = {
    "email": "email address",
    "phone": "phone number",
    "ssn": "SSN-like number",
}


def find_pii(text: str, kinds: Iterable[str] = PII_KINDS) -> tuple[str, ...]:
    """Return the PII kinds (``email``, ``phone``, ``ssn``) found in ``text``, in ``PII_KINDS`` order."""

    wanted = set(kinds)
    found: list[str] = []
    if "email" in wanted and _has_email(text):
        found.append("email")
    if "phone" in wanted and _PHONE.search(text):
        found.append("phone")
    if "ssn" in wanted and _SSN.search(text):
        found.append("ssn")
    return tuple(found)


def find_secrets(text: str, kinds: Iterable[str] = SECRET_KINDS) -> tuple[str, ...]:
    """Return the credential kinds (see ``SECRET_KINDS``) found in ``text``, in ``SECRET_KINDS`` order."""

    wanted = set(kinds)
    return tuple(kind for kind in SECRET_KINDS if kind in wanted and _SECRETS[kind].search(text))


def redact_secrets(text: str) -> str:
    """Return ``text`` with every credential :func:`find_secrets` knows replaced; a private key up to its end."""

    for kind, pattern in _SECRETS.items():
        if kind != "private_key":
            text = pattern.sub("[TOKEN]", text)
    return _PRIVATE_KEY_BLOCK.sub("[PRIVATE KEY]", text)


def _has_email(text: str) -> bool:
    """Return whether ``text`` holds an email address (linear: only windows around each ``@`` are read)."""

    at = text.find("@")
    while at != -1:
        if at > 0 and text[at - 1] in _EMAIL_LOCAL_CHARS:
            end = min(len(text), at + 1 + _EMAIL_DOMAIN_WINDOW)
            if _EMAIL_DOMAIN.match(text, at + 1, end):
                return True
        at = text.find("@", at + 1)
    return False


def argument_text(arguments: Mapping[str, Any]) -> str:
    """Return the text a ``tool_call`` check reads: every key and value of the arguments, one per line.

    Keys are visited in sorted order (nested objects and arrays included), so the text is
    deterministic. Numbers and booleans are written as JSON; ``null`` is skipped.
    """

    lines: list[str] = []
    stack: list[Any] = [arguments]
    while stack:
        value = stack.pop()
        if isinstance(value, Mapping):
            for key in sorted(value, key=str, reverse=True):
                stack.append(value[key])
                stack.append(str(key))
        elif isinstance(value, (list, tuple)):
            stack.extend(reversed(value))
        elif isinstance(value, str):
            lines.append(value)
        elif value is not None:
            lines.append(json.dumps(value))
    return "\n".join(lines)


def _clip(text: str, limit: int) -> str:
    """Return ``text`` cut to ``limit`` characters (with an ellipsis when cut)."""

    return text if len(text) <= limit else text[: limit - 1] + "…"


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


# ---------------------------------------------------------------------------------------------
# Configured guardrails
# ---------------------------------------------------------------------------------------------

Check = Callable[[GuardrailContext], GuardrailResult]


@dataclass(frozen=True, eq=False)
class ConfiguredGuardrail:
    """A guardrail built from one JSON configuration entry (it implements :class:`Guardrail`).

    Attributes:
        name: Unique name.
        kind: Guardrail type (``deny_patterns``, ``max_chars``, ``pii``, ``secrets``, ``tool_args``,
            ``json_schema``, or ``custom``).
        stages: Stages it checks.
        action: What a failure does.
        tools: ``fnmatch`` patterns of the tools it checks at tool stages (empty: every tool).
        settings: Normalized type-specific settings, as recorded.
        checker: The check.
    """

    name: str
    kind: str
    stages: tuple[str, ...]
    action: str
    tools: tuple[str, ...]
    settings: Mapping[str, Any]
    checker: Check = field(compare=False, repr=False)

    def applies_to(self, stage: str, tool: str | None) -> bool:
        """Return whether this guardrail checks ``stage`` (and, at tool stages, ``tool``)."""

        if stage not in self.stages:
            return False
        if stage in TOOL_STAGES and self.tools:
            return tool is not None and any(fnmatchcase(tool, pattern) for pattern in self.tools)
        return True

    def check(self, context: GuardrailContext) -> GuardrailResult:
        """Run the check."""

        return self.checker(context)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, ConfiguredGuardrail) and self.describe() == other.describe()

    def __hash__(self) -> int:
        return hash(_digest(self.describe()))

    def describe(self) -> dict[str, Any]:
        """Return the normalized configuration entry recorded in the run."""

        entry: dict[str, Any] = {"name": self.name, "type": self.kind, "stages": list(self.stages)}
        entry["action"] = self.action
        if self.tools:
            entry["tools"] = list(self.tools)
        entry.update(self.settings)
        return entry


def custom_guardrail(
    name: str,
    check: Callable[[GuardrailContext], GuardrailResult],
    *,
    stages: Sequence[str],
    action: str = BLOCK,
    tools: Sequence[str] = (),
    options: Mapping[str, Any] | None = None,
) -> ConfiguredGuardrail:
    """Build a ``custom`` guardrail from a function (Python API).

    The function's ``module:qualname`` is recorded; ``resume`` and ``fork`` need the same guardrail
    set again (the runner's ``SafetyPolicy.guardrails``), since recorded custom checks are never
    imported from an event log.
    """

    module = getattr(check, "__module__", None) or type(check).__module__
    qualname = getattr(check, "__qualname__", None) or type(check).__qualname__
    entry: dict[str, Any] = {
        "name": name,
        "type": "custom",
        "stages": list(stages),
        "action": action,
        "check": f"{module}:{qualname}",
    }
    if tools:
        entry["tools"] = list(tools)
    if options:
        entry["options"] = dict(options)
    return _build(entry, index=0, base_dir=None, custom_check=check)


def _build(
    entry: Any,
    *,
    index: int,
    base_dir: Path | None,
    allow_custom: bool = True,
    custom_check: Callable[[GuardrailContext], Any] | None = None,
) -> ConfiguredGuardrail:
    """Validate one configuration entry and build its guardrail.

    Raises:
        GuardrailConfigError: If the entry is invalid.
    """

    where = f"guardrail #{index + 1}"
    if not isinstance(entry, Mapping):
        raise GuardrailConfigError(f"{where} must be a JSON object")
    name = entry.get("name")
    if not isinstance(name, str) or not _NAME.fullmatch(name) or len(name) > MAX_NAME_CHARS:
        raise GuardrailConfigError(
            f"{where}: name must be 1-{MAX_NAME_CHARS} characters of letters, digits, '.', '_' or '-', "
            f"starting with a letter or digit, got {name!r}"
        )
    where = f"guardrail {name}"
    kind = entry.get("type")
    if not isinstance(kind, str) or kind not in _TYPE_FIELDS:
        raise GuardrailConfigError(f"{where}: type must be one of {', '.join(sorted(_TYPE_FIELDS))}, got {kind!r}")
    fields, default_stages = _TYPE_FIELDS[kind]
    unknown = sorted(set(entry) - {"name", "type", "stages", "action", "tools"} - set(fields))
    if unknown:
        raise GuardrailConfigError(f"{where}: unknown field(s) {', '.join(unknown)} for type {kind}")
    stages = _stages(entry.get("stages", default_stages), where, kind=kind)
    action = entry.get("action", BLOCK)
    if action not in ACTIONS:
        raise GuardrailConfigError(f"{where}: action must be one of {', '.join(ACTIONS)}, got {action!r}")
    if action == REJECT_CALL and stages != (TOOL_CALL,):
        raise GuardrailConfigError(f"{where}: action reject_call applies to the tool_call stage only")
    tools = _string_list(entry.get("tools", []), f"{where}: tools", allow_empty=True)
    if tools and not TOOL_STAGES & set(stages):
        raise GuardrailConfigError(f"{where}: tools only applies to the tool_call and tool_result stages")
    if kind == "tool_args" and not tools:
        raise GuardrailConfigError(f"{where}: type tool_args needs tools, the tool names or patterns it constrains")
    if kind == "custom":
        if not allow_custom:
            raise GuardrailConfigError(
                f"{where} is a custom guardrail (check {entry.get('check')!r}); custom checks are never imported "
                "from a recorded run: pass the same guardrails again (CLI: --guardrails FILE)"
            )
        settings, checker = _custom(entry, where, base_dir, custom_check)
    else:
        settings, checker = _BUILDERS[kind](entry, where, base_dir)
    return ConfiguredGuardrail(
        name=name,
        kind=kind,
        stages=stages,
        action=str(action),
        tools=tools,
        settings=settings,
        checker=checker,
    )


def _stages(value: Any, where: str, *, kind: str) -> tuple[str, ...]:
    """Validate a ``stages`` list and return it in loop order."""

    if value is None:
        raise GuardrailConfigError(f"{where}: stages is required (any of {', '.join(STAGES)})")
    stages = _string_list(value, f"{where}: stages", allow_empty=False)
    unknown = sorted(set(stages) - set(STAGES))
    if unknown:
        raise GuardrailConfigError(f"{where}: unknown stage(s) {', '.join(unknown)}; stages are {', '.join(STAGES)}")
    allowed = _TYPE_STAGES.get(kind)
    if allowed is not None and not set(stages) <= allowed:
        raise GuardrailConfigError(f"{where}: type {kind} checks the {' and '.join(sorted(allowed))} stage(s) only")
    return tuple(stage for stage in STAGES if stage in stages)


def _string_list(value: Any, where: str, *, allow_empty: bool) -> tuple[str, ...]:
    """Validate a list of non-empty strings without duplicates."""

    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise GuardrailConfigError(f"{where} must be a list of non-empty strings")
    if not value and not allow_empty:
        raise GuardrailConfigError(f"{where} must not be empty")
    if len(set(value)) != len(value):
        raise GuardrailConfigError(f"{where} lists an entry twice")
    return tuple(value)


def _kinds(entry: Mapping[str, Any], where: str, known: tuple[str, ...]) -> tuple[str, ...]:
    """Validate a ``kinds`` list (default: every known kind) and return it in ``known`` order."""

    if "kinds" not in entry:
        return known
    kinds = _string_list(entry["kinds"], f"{where}: kinds", allow_empty=False)
    unknown = sorted(set(kinds) - set(known))
    if unknown:
        raise GuardrailConfigError(f"{where}: unknown kind(s) {', '.join(unknown)}; kinds are {', '.join(known)}")
    return tuple(kind for kind in known if kind in kinds)


def _deny_patterns(entry: Mapping[str, Any], where: str, base_dir: Path | None) -> tuple[dict[str, Any], Check]:
    """``deny_patterns``: fail when any regular expression matches the text."""

    raw = entry.get("patterns")
    if not isinstance(raw, list) or not raw or len(raw) > MAX_PATTERNS:
        raise GuardrailConfigError(f"{where}: patterns must be a list of 1-{MAX_PATTERNS} regular expressions")
    ignore_case = entry.get("ignore_case", False)
    if not isinstance(ignore_case, bool):
        raise GuardrailConfigError(f"{where}: ignore_case must be true or false")
    recorded: list[Any] = []
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for number, item in enumerate(raw, 1):
        label: str | None = None
        if isinstance(item, Mapping):
            extra = sorted(set(item) - {"pattern", "label"})
            label = item.get("label")
            if extra or not isinstance(label, str) or not label.strip():
                raise GuardrailConfigError(
                    f"{where}: pattern {number} must be a string or an object with pattern and a non-empty label"
                )
            pattern = item.get("pattern")
        else:
            pattern = item
        if not isinstance(pattern, str) or not pattern:
            raise GuardrailConfigError(f"{where}: pattern {number} must be a non-empty string")
        problem = pattern_problem(pattern)
        if problem is None and _variable_repetitions(pattern) > 1:
            problem = (
                "uses more than one unbounded repetition (*, +, {n,}, or a count range wider than one), "
                "which can backtrack polynomially on long text; keep one, or split the pattern"
            )
        if problem is not None:
            raise GuardrailConfigError(f"{where}: pattern {number} {problem}")
        try:
            regex = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
        except re.error as error:
            message = f"{where}: pattern {number} is not a valid regular expression: {error}"
            raise GuardrailConfigError(message) from None
        # The reason names the label (or the pattern's number), never the pattern: it may be a secret itself.
        compiled.append((f"'{label}'" if label is not None else f"#{number}", regex))
        recorded.append({"pattern": pattern, "label": label} if label is not None else pattern)

    def check(context: GuardrailContext) -> GuardrailResult:
        size = len(context.text)
        if size > MAX_PATTERN_TEXT_CHARS:
            raise GuardrailUnavailableError(
                f"the text is {size} characters; deny_patterns search at most {MAX_PATTERN_TEXT_CHARS}"
            )
        for number, (label, regex) in enumerate(compiled, 1):
            if regex.search(context.text):
                return GuardrailResult.fail(f"matched denied pattern {label}", pattern=number)
        return GuardrailResult.ok()

    settings: dict[str, Any] = {"patterns": recorded}
    if ignore_case:
        settings["ignore_case"] = True
    return settings, check


def _variable_repetitions(pattern: str) -> int:
    """Count the repetitions in ``pattern`` that can match a variable, long run (``*``, ``+``, ``{n,}``, ``{n,m}``).

    With at most one such repetition (and no repeated variable-length group, which ``pattern_problem``
    refuses), a search backtracks at most quadratically in the text length. ``?`` and ranges such as
    ``{3,4}`` vary by one character and are not counted.
    """

    count, index, length = 0, 0, len(pattern)
    while index < length:
        char = pattern[index]
        quantified = False
        if char == "\\":
            index += 2
            continue
        if char == "[":
            index = _character_class_end(pattern, index)
            continue
        if pattern.startswith("(?", index):
            index += 2
            continue
        if char in "*+":
            count, index, quantified = count + 1, index + 1, True
        elif char == "?":
            index, quantified = index + 1, True
        elif char == "{" and (match := _REPETITION.match(pattern, index)) is not None and match.group(0) != "{}":
            low, comma, high = match.group(1), match.group(2), match.group(3)
            if comma and (not high or int(high) - int(low or 0) > 1):
                count += 1
            index, quantified = match.end(), True
        else:
            index += 1
        if quantified and index < length and pattern[index] in "?+":
            index += 1
    return count


def _character_class_end(pattern: str, index: int) -> int:
    """Return the index just after the character class that starts at ``index``."""

    position = index + 1
    if position < len(pattern) and pattern[position] == "^":
        position += 1
    if position < len(pattern) and pattern[position] == "]":
        position += 1
    while position < len(pattern) and pattern[position] != "]":
        position += 2 if pattern[position] == "\\" else 1
    return position + 1


def _max_chars(entry: Mapping[str, Any], where: str, base_dir: Path | None) -> tuple[dict[str, Any], Check]:
    """``max_chars``: fail when the text is longer than ``max_chars`` characters."""

    limit = entry.get("max_chars")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise GuardrailConfigError(f"{where}: max_chars must be an integer >= 1, got {limit!r}")

    def check(context: GuardrailContext) -> GuardrailResult:
        size = len(context.text)
        if size > limit:
            return GuardrailResult.fail(f"is {size} characters; the limit is {limit}", chars=size, max_chars=limit)
        return GuardrailResult.ok()

    return {"max_chars": limit}, check


def _pii(entry: Mapping[str, Any], where: str, base_dir: Path | None) -> tuple[dict[str, Any], Check]:
    """``pii``: fail when the text holds an email address, phone number, or SSN-like number."""

    kinds = _kinds(entry, where, PII_KINDS)

    def check(context: GuardrailContext) -> GuardrailResult:
        found = find_pii(context.text, kinds)
        if found:
            labels = ", ".join(_KIND_LABELS[kind] for kind in found)
            return GuardrailResult.fail(f"contains personal data ({labels})", kinds=list(found))
        return GuardrailResult.ok()

    return {"kinds": list(kinds)}, check


def _secrets(entry: Mapping[str, Any], where: str, base_dir: Path | None) -> tuple[dict[str, Any], Check]:
    """``secrets``: fail when the text holds an API key, access token, or private key."""

    kinds = _kinds(entry, where, SECRET_KINDS)

    def check(context: GuardrailContext) -> GuardrailResult:
        found = find_secrets(context.text, kinds)
        if found:
            return GuardrailResult.fail(f"contains a credential ({', '.join(found)})", kinds=list(found))
        return GuardrailResult.ok()

    return {"kinds": list(kinds)}, check


def _tool_args(entry: Mapping[str, Any], where: str, base_dir: Path | None) -> tuple[dict[str, Any], Check]:
    """``tool_args``: every checked argument must be a path under an allowed prefix, or a URL on an allowed host.

    Values are checked exactly as the tool receives them: nothing is trimmed or rewritten, and a value
    that a tool could read differently (a backslash, a control character) is refused.
    """

    has_paths, has_hosts = "path_prefixes" in entry, "url_hosts" in entry
    if has_paths == has_hosts:
        raise GuardrailConfigError(f"{where}: type tool_args needs exactly one of path_prefixes or url_hosts")
    names = _string_list(entry["arguments"], f"{where}: arguments", allow_empty=False) if "arguments" in entry else ()
    settings: dict[str, Any] = {}
    if names:
        settings["arguments"] = list(names)
    if has_paths:
        if "url_schemes" in entry:
            raise GuardrailConfigError(f"{where}: url_schemes needs url_hosts")
        prefixes = _unique(
            _normalize_prefix(item, where)
            for item in _string_list(entry["path_prefixes"], f"{where}: path_prefixes", allow_empty=False)
        )
        settings["path_prefixes"] = list(prefixes)
        root = entry.get("path_root")
        if root is not None:
            if not isinstance(root, str) or not root.strip():
                raise GuardrailConfigError(f"{where}: path_root must be a directory path")
            settings["path_root"] = root
        allowed = ", ".join(prefixes)

        def problem(value: str) -> str | None:
            found = _path_problem(value, prefixes, allowed)
            if found is None and root is not None:
                found = _resolved_path_problem(value, prefixes, Path(root), allowed)
            return found

    else:
        if "path_root" in entry:
            raise GuardrailConfigError(f"{where}: path_root needs path_prefixes")
        hosts = _unique(
            item.strip().lower() for item in _string_list(entry["url_hosts"], f"{where}: url_hosts", allow_empty=False)
        )
        schemes = _unique(
            item.strip().lower()
            for item in _string_list(entry.get("url_schemes", ["https"]), f"{where}: url_schemes", allow_empty=False)
        )
        settings["url_hosts"] = list(hosts)
        settings["url_schemes"] = list(schemes)

        def problem(value: str) -> str | None:
            return _url_problem(value, hosts, schemes)

    def check(context: GuardrailContext) -> GuardrailResult:
        values = _argument_values(context.arguments, names)
        if not values:
            wanted = ", ".join(names) if names else "string"
            return GuardrailResult.fail(f"the call has no {wanted} argument to check")
        for key, value in values:
            if not isinstance(value, str):
                return GuardrailResult.fail(f"argument {key} is not a string", argument=key)
            found = problem(value)
            if found is not None:
                return GuardrailResult.fail(f"argument {key} {found}", argument=key)
        return GuardrailResult.ok(checked=[key for key, _ in values])

    return settings, check


def _unique(items: Iterable[str]) -> tuple[str, ...]:
    """Return ``items`` without repeats, in order (normalized entries such as ``docs`` and ``docs/`` coincide)."""

    return tuple(dict.fromkeys(items))


def _unreadable(value: str) -> bool:
    """Return whether a path or URL holds characters tools read differently (backslashes, control characters)."""

    return "\\" in value or any(ord(char) < 32 or ord(char) == 127 for char in value)


def _normalize_prefix(prefix: str, where: str) -> str:
    """Normalize one allowed path prefix (``docs/`` -> ``docs``; ``/srv/data/`` -> ``/srv/data``)."""

    candidate = prefix.strip()
    if _unreadable(candidate) or candidate.startswith("~") or re.match(r"[A-Za-z]:", candidate):
        raise GuardrailConfigError(f"{where}: path prefix {prefix!r} must be a relative or POSIX absolute path")
    normalized = posixpath.normpath(candidate)
    if normalized == ".." or normalized.startswith("../"):
        raise GuardrailConfigError(f"{where}: path prefix {prefix!r} leaves the working directory")
    return normalized


def _path_problem(value: str, prefixes: tuple[str, ...], allowed: str) -> str | None:
    """Return why a path argument is refused, or ``None`` when it is lexically under an allowed prefix."""

    if not value.strip():
        return "is not a usable path"
    if _unreadable(value):
        return "contains a backslash or a control character"
    if value.startswith("~") or re.match(r"[A-Za-z]:", value):
        return f"is outside the allowed path prefixes ({allowed})"
    normalized = posixpath.normpath(value)
    absolute = normalized.startswith("/")
    if not absolute and (normalized == ".." or normalized.startswith("../")):
        return f"leaves the working directory (allowed path prefixes: {allowed})"
    for prefix in prefixes:
        if prefix.startswith("/") != absolute:
            continue
        if prefix in {".", "/"} or normalized == prefix or normalized.startswith(prefix + "/"):
            return None
    return f"is outside the allowed path prefixes ({allowed})"


def _resolved_path_problem(value: str, prefixes: tuple[str, ...], root: Path, allowed: str) -> str | None:
    """Return why a path is refused once symlinks are followed under ``root``, or ``None`` when it stays inside."""

    try:
        base = root.resolve()
        target = (base / value).resolve()
        targets = [(base / prefix).resolve() for prefix in prefixes]
    except (OSError, RuntimeError, ValueError):
        return "cannot be resolved"
    if any(target == prefix or prefix in target.parents for prefix in targets):
        return None
    return f"is outside the allowed path prefixes ({allowed}) once symlinks are followed"


def _url_problem(value: str, hosts: tuple[str, ...], schemes: tuple[str, ...]) -> str | None:
    """Return why a URL argument is refused, or ``None`` when its scheme and host are allowed."""

    # WHATWG URL parsers read "\\" as "/" and drop some whitespace, so such URLs can reach another host.
    if _unreadable(value) or any(char.isspace() for char in value):
        return "contains a backslash, whitespace, or a control character"
    try:
        parts = urlsplit(value)
        host = parts.hostname
    except ValueError:
        return "is not a valid URL"
    if parts.scheme.lower() not in schemes:
        return f"must be a URL with scheme {' or '.join(schemes)}"
    if not host:
        return "is a URL without a host"
    if not any(fnmatchcase(host.lower(), pattern) for pattern in hosts):
        return f"points to a host outside the allowed hosts ({', '.join(hosts)})"
    return None


def _argument_values(arguments: Mapping[str, Any], names: tuple[str, ...]) -> list[tuple[str, Any]]:
    """Return the ``(name, value)`` pairs a ``tool_args`` check reads.

    A ``text`` argument that holds a JSON object is decoded, the way MCP tools receive structured
    arguments. With ``names``, every listed argument that is present, and every value nested in it
    (arrays and objects are walked); when none is present and ``text`` is plain text, the text itself,
    which the MCP bridge passes as the tool's single property. Without ``names``, every string in the
    arguments, at any depth.
    """

    nested: Mapping[str, Any] = {}
    text = arguments.get("text")
    if isinstance(text, str) and text.strip().startswith("{"):
        try:
            decoded = json.loads(text)
        except (ValueError, RecursionError):
            decoded = None
        if isinstance(decoded, dict):
            nested = decoded
    source: Mapping[str, Any] = arguments
    if nested:
        source = {**{key: value for key, value in arguments.items() if key != "text"}, **nested}
    if names:
        values = [pair for name in names if name in source for pair in _leaves(name, source[name])]
        if not values and isinstance(text, str) and not nested:
            values = [(f"text (as {'/'.join(names)})", text)]
        return values
    return [(key, value) for key, value in _leaves("", source) if isinstance(value, str)]


def _leaves(label: str, value: Any) -> list[tuple[str, Any]]:
    """Return every scalar inside ``value`` with a path label such as ``paths[0]`` or ``options.dir``."""

    leaves: list[tuple[str, Any]] = []
    stack: list[tuple[str, Any]] = [(label, value)]
    while stack:
        path, item = stack.pop()
        if isinstance(item, Mapping):
            for key in sorted(item, key=str, reverse=True):
                stack.append((f"{path}.{key}" if path else str(key), item[key]))
        elif isinstance(item, (list, tuple)):
            for index in range(len(item) - 1, -1, -1):
                stack.append((f"{path}[{index}]", item[index]))
        else:
            leaves.append((path, item))
    return leaves


def _json_schema(entry: Mapping[str, Any], where: str, base_dir: Path | None) -> tuple[dict[str, Any], Check]:
    """``json_schema``: the text must be a JSON document that validates against a JSON Schema.

    Uses the bounded, dependency-free validator of ``--output-schema`` (same supported subset and
    the same rules for finding the JSON document). The schema is recorded inline, so a resume does
    not need the schema file.
    """

    if ("schema" in entry) == ("schema_file" in entry):
        raise GuardrailConfigError(f"{where}: type json_schema needs exactly one of schema or schema_file")
    try:
        if "schema_file" in entry:
            raw = entry["schema_file"]
            if not isinstance(raw, str) or not raw.strip():
                raise GuardrailConfigError(f"{where}: schema_file must be a path")
            path = Path(raw)
            schema = OutputSchema.load(path if path.is_absolute() or base_dir is None else base_dir / path)
        else:
            schema = OutputSchema.from_value(entry["schema"], source=f"guardrail {entry.get('name')}")
    except SchemaError as error:
        raise GuardrailConfigError(f"{where}: {error}") from None
    recorded = entry.get("schema_sha256")
    if recorded is not None and recorded != schema.sha256:
        raise GuardrailConfigError(f"{where}: the schema does not match its schema_sha256 digest")

    def check(context: GuardrailContext) -> GuardrailResult:
        value = context.value
        if value is None:
            try:
                value, _ = extract_json(context.text)
            except OutputExtractionError:
                return GuardrailResult.fail("is not a JSON document")
        errors = schema.validate(value)
        if errors:
            # Only the count is recorded: messages and locations can quote the document (keys included).
            return GuardrailResult.fail(
                f"does not match the JSON schema ({_plural(len(errors), 'error')})", errors=len(errors)
            )
        return GuardrailResult.ok()

    return {"schema": schema.value, "schema_sha256": schema.sha256}, check


def _custom(
    entry: Mapping[str, Any],
    where: str,
    base_dir: Path | None,
    function: Callable[[GuardrailContext], Any] | None,
) -> tuple[dict[str, Any], Check]:
    """``custom``: call ``check`` (``module:function`` or ``file.py:function``) with the context."""

    ref = entry.get("check")
    # A function given in Python is recorded by a descriptive reference only, and never imported.
    valid = isinstance(ref, str) and (bool(ref.strip()) if function is not None else bool(_REF.fullmatch(ref.strip())))
    if not valid or not isinstance(ref, str):
        message = f"{where}: check must be 'module:function' or 'path/to/file.py:function', got {ref!r}"
        raise GuardrailConfigError(message)
    options = entry.get("options", {})
    if not isinstance(options, Mapping) or not is_json_compatible(dict(options)):
        raise GuardrailConfigError(f"{where}: options must be a JSON object")
    target = function if function is not None else load_check(ref.strip(), base_dir, where)
    frozen_options = dict(options)

    def check(context: GuardrailContext) -> GuardrailResult:
        result: Any = target(_with_options(context, frozen_options))
        return result  # type: ignore[no-any-return]

    settings: dict[str, Any] = {"check": ref.strip()}
    if frozen_options:
        settings["options"] = frozen_options
    return settings, check


def _with_options(context: GuardrailContext, options: Mapping[str, Any]) -> GuardrailContext:
    """Return ``context`` carrying a custom guardrail's options."""

    return replace(context, options=dict(options))


def load_check(ref: str, base_dir: Path | None, where: str = "guardrail") -> Callable[[GuardrailContext], Any]:
    """Import the function a ``custom`` guardrail names.

    ``path/to/file.py:function`` loads the file (relative paths are resolved against ``base_dir``,
    the directory of the guardrails file); ``package.module:function`` imports the module. Either
    way the code runs in this process, like any plugin: only reference code you trust.

    Raises:
        GuardrailConfigError: If the module or function cannot be loaded or is not callable.
    """

    match = _REF.fullmatch(ref)
    if match is None:
        raise GuardrailConfigError(f"{where}: check must be 'module:function' or 'path/to/file.py:function'")
    target, attribute = match.group("target"), match.group("attr")
    try:
        if target.endswith(".py"):
            path = Path(target)
            if not path.is_absolute() and base_dir is not None:
                path = base_dir / path
            path = path.resolve()
            if not path.is_file():
                raise GuardrailConfigError(f"{where}: check file not found: {path}")
            module_name = "multi_bot_agentic_guardrail_" + hashlib.sha256(str(path).encode()).hexdigest()[:16]
            module = sys.modules.get(module_name)
            if module is None:
                spec = importlib.util.spec_from_file_location(module_name, path)
                if spec is None or spec.loader is None:
                    raise GuardrailConfigError(f"{where}: cannot load check file {path}")
                module = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = module
                try:
                    spec.loader.exec_module(module)
                except BaseException:
                    sys.modules.pop(module_name, None)
                    raise
        else:
            module = importlib.import_module(target)
        obj: Any = module
        for part in attribute.split("."):
            obj = getattr(obj, part)
    except GuardrailConfigError:
        raise
    except Exception as error:  # any import-time failure is a configuration error
        raise GuardrailConfigError(f"{where}: cannot load check {ref!r}: {type(error).__name__}: {error}") from None
    if not callable(obj):
        raise GuardrailConfigError(f"{where}: check {ref!r} is not callable")
    return obj  # type: ignore[no-any-return]


_BuilderFn = Callable[[Mapping[str, Any], str, Path | None], tuple[dict[str, Any], Check]]
# Built-in types (``custom`` is built by _custom, which also takes a Python function).
_BUILDERS: Final[Mapping[str, _BuilderFn]] = {
    "deny_patterns": _deny_patterns,
    "json_schema": _json_schema,
    "max_chars": _max_chars,
    "pii": _pii,
    "secrets": _secrets,
    "tool_args": _tool_args,
}
# Type -> (its own fields, default stages).
_TYPE_FIELDS: Final[Mapping[str, tuple[tuple[str, ...], list[str] | None]]] = {
    "custom": (("check", "options"), None),
    "deny_patterns": (("patterns", "ignore_case"), None),
    "json_schema": (("schema", "schema_file", "schema_sha256"), None),
    "max_chars": (("max_chars",), None),
    "pii": (("kinds",), None),
    "secrets": (("kinds",), None),
    "tool_args": (("arguments", "path_prefixes", "path_root", "url_hosts", "url_schemes"), [TOOL_CALL]),
}
# Types that check some stages only.
_TYPE_STAGES: Final[Mapping[str, frozenset[str]]] = {
    "tool_args": frozenset({TOOL_CALL}),
    "json_schema": frozenset({TOOL_RESULT, OUTPUT}),
}


# ---------------------------------------------------------------------------------------------
# Guardrail sets: evaluation, configuration files, and run records
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, eq=False)
class GuardrailSet:
    """The guardrails of a run, in evaluation order (``SafetyPolicy.guardrails``).

    Two sets are equal when their recorded configurations are (same :attr:`sha256`).

    Attributes:
        guardrails: Guardrails with unique names.
    """

    guardrails: tuple[Guardrail, ...] = ()

    def __post_init__(self) -> None:
        """Reject duplicate names, unknown stages or actions, and too many guardrails.

        Raises:
            GuardrailConfigError: If the set is invalid.
        """

        if len(self.guardrails) > MAX_GUARDRAILS:
            raise GuardrailConfigError(f"at most {MAX_GUARDRAILS} guardrails are supported, got {len(self.guardrails)}")
        seen: set[str] = set()
        for guardrail in self.guardrails:
            if not isinstance(guardrail, Guardrail):
                raise GuardrailConfigError(
                    f"{guardrail!r} does not implement the Guardrail protocol "
                    "(name, stages, action, applies_to, check, describe)"
                )
            if not is_json_compatible(guardrail.describe()):
                raise GuardrailConfigError(f"guardrail {guardrail.name}: describe() must return a JSON object")
            if guardrail.name in seen:
                raise GuardrailConfigError(f"guardrail name {guardrail.name!r} is used twice")
            seen.add(guardrail.name)
            if not guardrail.stages or not set(guardrail.stages) <= set(STAGES):
                raise GuardrailConfigError(f"guardrail {guardrail.name}: stages must be a non-empty subset of {STAGES}")
            if guardrail.action not in ACTIONS:
                raise GuardrailConfigError(f"guardrail {guardrail.name}: action must be one of {', '.join(ACTIONS)}")
            if guardrail.action == REJECT_CALL and tuple(guardrail.stages) != (TOOL_CALL,):
                message = f"guardrail {guardrail.name}: reject_call applies to the tool_call stage only"
                raise GuardrailConfigError(message)

    def __bool__(self) -> bool:
        return bool(self.guardrails)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, GuardrailSet) and self.sha256 == other.sha256

    def __hash__(self) -> int:
        return hash(self.sha256)

    def __len__(self) -> int:
        return len(self.guardrails)

    def __iter__(self) -> Iterator[Guardrail]:
        return iter(self.guardrails)

    def describe(self) -> list[dict[str, Any]]:
        """Return every guardrail's recorded configuration, in order."""

        return [guardrail.describe() for guardrail in self.guardrails]

    @property
    def sha256(self) -> str:
        """Return the SHA-256 digest of the recorded configuration (compact, key-sorted JSON)."""

        return _digest(self.describe())

    def to_record(self) -> dict[str, Any]:
        """Return the record a run's first event stores under ``guardrails``."""

        return {"sha256": self.sha256, "guardrails": self.describe()}

    def summary(self) -> dict[str, Any]:
        """Return the digest and names (for dry runs and reports)."""

        return {"sha256": self.sha256, "names": [guardrail.name for guardrail in self.guardrails]}

    def applicable(self, stage: str, tool: str | None = None) -> tuple[Guardrail, ...]:
        """Return the guardrails that check ``stage`` (and ``tool`` at tool stages), in order."""

        return tuple(guardrail for guardrail in self.guardrails if guardrail.applies_to(stage, tool))

    def evaluate(self, context: GuardrailContext) -> GuardrailEvaluation | None:
        """Run every applicable guardrail on ``context``, in order.

        Returns:
            The evaluation, or ``None`` when no guardrail applies (nothing is recorded then).
        """

        guardrails = self.applicable(context.stage, context.tool)
        if not guardrails:
            return None
        checks = tuple(run_check(guardrail, context) for guardrail in guardrails)
        return GuardrailEvaluation(stage=context.stage, step=context.step, target=context.tool, checks=checks)

    @classmethod
    def from_config(cls, payload: Any, *, base_dir: Path | None = None) -> GuardrailSet:
        """Build a set from a configuration object: ``{"guardrails": [entry, ...]}``.

        Args:
            payload: Parsed JSON.
            base_dir: Directory relative ``schema_file`` and ``file.py:function`` references are
                resolved against (the guardrails file's directory).

        Raises:
            GuardrailConfigError: If the configuration is invalid or defines no guardrail.
        """

        if not isinstance(payload, Mapping) or set(payload) != {GUARDRAILS_KEY}:
            raise GuardrailConfigError('a guardrails configuration must be a JSON object {"guardrails": [...]}')
        entries = payload[GUARDRAILS_KEY]
        if not isinstance(entries, list) or not entries:
            raise GuardrailConfigError("guardrails must be a non-empty list of guardrail objects")
        if len(entries) > MAX_GUARDRAILS:
            raise GuardrailConfigError(f"at most {MAX_GUARDRAILS} guardrails are supported, got {len(entries)}")
        return cls(tuple(_build(entry, index=index, base_dir=base_dir) for index, entry in enumerate(entries)))

    @classmethod
    def load(cls, path: Path) -> GuardrailSet:
        """Load a guardrails JSON file (``--guardrails FILE``).

        Raises:
            GuardrailConfigError: If the file cannot be read or its configuration is invalid.
        """

        try:
            if path.stat().st_size > MAX_CONFIG_FILE_BYTES:
                raise GuardrailConfigError(f"guardrails file {path} is larger than {MAX_CONFIG_FILE_BYTES} bytes")
            payload = json.loads(path.read_text(encoding="utf-8"))
        except OSError as error:
            raise GuardrailConfigError(f"cannot read guardrails file {path}: {error.strerror or error}") from None
        except (ValueError, RecursionError) as error:
            raise GuardrailConfigError(f"guardrails file {path} is not valid JSON: {error}") from None
        try:
            return cls.from_config(payload, base_dir=path.resolve().parent)
        except GuardrailConfigError as error:
            raise GuardrailConfigError(f"guardrails file {path}: {error}") from None

    @classmethod
    def from_record(cls, record: Any) -> GuardrailSet:
        """Rebuild the guardrails a run recorded (built-in types only).

        Custom guardrails are never imported from an event log: a run that recorded one must be
        given the same set again, which is then checked against the recorded digest.

        Raises:
            GuardrailConfigError: If the record is malformed, does not match its digest, or holds a
                custom guardrail.
        """

        if not isinstance(record, Mapping) or not isinstance(record.get(GUARDRAILS_KEY), list):
            raise GuardrailConfigError("the recorded guardrails are malformed")
        entries = record[GUARDRAILS_KEY]
        if _digest(entries) != record.get("sha256"):
            raise GuardrailConfigError("the recorded guardrails do not match their sha256 digest")
        built = cls(
            tuple(_build(entry, index=index, base_dir=None, allow_custom=False) for index, entry in enumerate(entries))
        )
        if built.sha256 != record.get("sha256"):
            raise GuardrailConfigError("the recorded guardrails changed when they were rebuilt (sha256 mismatch)")
        return built


def run_check(guardrail: Guardrail, context: GuardrailContext) -> GuardrailCheck:
    """Run one guardrail and turn its verdict into a recorded check; any error fails closed (``block``)."""

    name = guardrail.name
    try:
        result = guardrail.check(context)
    except GuardrailUnavailableError as error:
        return _failed_closed(name, f"{type(error).__name__}: {error}", "could not check the content")
    except Exception as error:  # a guardrail that crashes must not let content through
        # Only the type is recorded: an exception message can quote the checked content.
        return _failed_closed(name, type(error).__name__, "raised an exception")
    if not isinstance(result, GuardrailResult):
        return _failed_closed(name, f"returned {type(result).__name__}, not a GuardrailResult", "returned no verdict")
    if result.passed is not True and result.passed is not False:
        return _failed_closed(name, "returned passed that is not true or false", "returned no verdict")
    try:
        metadata = dict(result.metadata)
        valid = is_json_compatible(metadata)
        size = len(canonical_json(metadata)) if valid else 0
        reason = _clip(" ".join(str(result.reason or "failed").split()), MAX_REASON_CHARS)
    except Exception:  # cyclic or non-finite metadata, or a reason that cannot be read
        return _failed_closed(
            name, "returned metadata or a reason that cannot be recorded", "returned invalid metadata"
        )
    if not valid:
        return _failed_closed(name, "returned metadata that is not a JSON object", "returned invalid metadata")
    if size > MAX_METADATA_CHARS:
        problem = f"returned metadata larger than {MAX_METADATA_CHARS} characters"
        return _failed_closed(name, problem, "returned too much metadata")
    if result.passed:
        return GuardrailCheck(guardrail=name, passed=True, action=guardrail.action)
    return GuardrailCheck(guardrail=name, passed=False, action=guardrail.action, reason=reason, metadata=metadata)


def _failed_closed(name: str, error: str, what: str) -> GuardrailCheck:
    """Return the ``block`` failure of a guardrail that could not give a valid verdict."""

    return GuardrailCheck(
        guardrail=name,
        passed=False,
        action=BLOCK,
        reason=f"the guardrail {what}, so the check failed closed",
        error=_clip(error, MAX_REASON_CHARS),
    )


def _digest(entries: Any) -> str:
    """Return the SHA-256 digest of recorded guardrail entries."""

    return hashlib.sha256(canonical_json(entries).encode("utf-8")).hexdigest()


def recorded_guardrails(events: Sequence[Any]) -> Mapping[str, Any] | None:
    """Return the guardrail record of a run's first event (``run_created`` or ``run_forked``), or ``None``.

    Args:
        events: Event records of one run (``EventRecord``).
    """

    if not events:
        return None
    first = min(events, key=lambda event: event.seq)
    if first.event_type not in {"run_created", "run_forked"}:
        return None
    record = first.payload.get(GUARDRAILS_KEY)
    return record if record is not None else None


def continued_guardrails(events: Sequence[Any], configured: GuardrailSet, *, run_id: str) -> GuardrailSet:
    """Return the guardrails a ``resume`` continues a run with: always the ones it recorded.

    Args:
        events: The run's events.
        configured: The resuming runner's guardrails (empty: rebuild the recorded ones).
        run_id: Run identifier (for messages).

    Raises:
        GuardrailConfigError: If ``configured`` differs from the recorded guardrails, or the recorded
            guardrails cannot be rebuilt (malformed, or custom and not given again).
    """

    record = recorded_guardrails(events)
    if record is None:
        if configured:
            raise GuardrailConfigError(
                f"run {run_id} started without guardrails, and a resume never changes a run's guardrails; "
                "fork the run with --guardrails to continue it under guardrails"
            )
        return GuardrailSet()
    recorded_sha = record.get("sha256") if isinstance(record, Mapping) else None
    if configured:
        if configured.sha256 != recorded_sha:
            raise GuardrailConfigError(
                f"the guardrails given differ from the ones run {run_id} recorded "
                f"(sha256 {configured.sha256[:12]} vs {str(recorded_sha)[:12]}); a resume keeps a run's "
                "guardrails: pass the same guardrails file, or fork the run to change them"
            )
        return configured
    return GuardrailSet.from_record(record)


def evaluations(events: Iterable[Any]) -> list[GuardrailEvaluation]:
    """Return the recorded ``guardrail_result`` evaluations of the given events, in sequence order."""

    ordered = sorted(events, key=lambda event: event.seq)
    return [
        GuardrailEvaluation.from_payload(event.payload) for event in ordered if event.event_type == "guardrail_result"
    ]


def recorded_trip(events: Iterable[Any]) -> GuardrailTrip | None:
    """Return the tripwire that stopped a run (its latest tripped evaluation), or ``None``."""

    trip: GuardrailTrip | None = None
    for evaluation in evaluations(events):
        found = GuardrailTrip.from_evaluation(evaluation)
        if found is not None:
            trip = found
    return trip


def rejection_observation(evaluation: GuardrailEvaluation) -> Observation:
    """Return the observation that tells the model a guardrail rejected its tool call.

    Args:
        evaluation: A ``tool_call`` evaluation whose outcome is ``rejected``.

    Returns:
        Observation with source ``guardrail:<tool>``; the decision engine re-plans on it.
    """

    triggered = evaluation.triggered
    name = triggered.guardrail if triggered is not None else "unknown"
    reason = triggered.reason if triggered is not None else "rejected"
    tool = evaluation.target or "unknown"
    return Observation(
        source=f"{REJECTION_SOURCE_PREFIX}{tool}",
        content=f"REJECTED:{tool}: guardrail {name} rejected this tool call, so it did not run. Reason: {reason}",
        metadata={"guardrail": name, "decision": "rejected", "tool": tool, "reason": reason, "step": evaluation.step},
    )


def withheld_content(trip: GuardrailTrip) -> str:
    """Return the text recorded instead of a tool result a guardrail blocked."""

    return f"[withheld: guardrail {trip.guardrail} blocked this tool result]"


def content_digest(text: str) -> str:
    """Return the SHA-256 digest of a withheld tool result (UTF-8)."""

    return hashlib.sha256(text.encode("utf-8")).hexdigest()
