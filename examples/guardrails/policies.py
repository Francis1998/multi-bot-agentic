"""Custom guardrail checks for examples/guardrails/release-policy.json.

A custom check is any function that takes a ``GuardrailContext`` and returns a ``GuardrailResult``.
It must be deterministic, and its reason must never quote the checked content: reasons are recorded
in the event log, shown to the model for ``reject_call``, and exported in traces.
"""

from __future__ import annotations

import json

from multi_bot_agentic.guardrails import GuardrailContext, GuardrailResult


def require_rollback(context: GuardrailContext) -> GuardrailResult:
    """Fail a final answer (text or validated JSON) that never mentions how to roll back."""

    keywords = [str(word).lower() for word in context.options.get("keywords", ["rollback"])]
    text = context.text if context.value is None else json.dumps(context.value)
    if any(word in text.lower() for word in keywords):
        return GuardrailResult.ok()
    return GuardrailResult.fail("the release plan has no rollback step", keywords=keywords)
