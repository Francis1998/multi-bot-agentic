"""Deterministic decision engine for Observe -> Decide -> Act runs."""

from __future__ import annotations

from dataclasses import dataclass

from multi_bot_agentic.bots import BotSpec
from multi_bot_agentic.models import Decision, Observation, RationaleTrace
from multi_bot_agentic.safety import SafetyPolicy


@dataclass(frozen=True)
class DeterministicDecisionEngine:
    """Rule-based decision engine with rationale traces."""

    provider_name: str
    bots: dict[str, BotSpec] | None = None

    def decide(
        self,
        observations: tuple[Observation, ...],
        step: int,
        policy: SafetyPolicy,
    ) -> Decision:
        """Select the next action from observations and policy.

        Args:
            observations: Current observations.
            step: Zero-based loop step.
            policy: Safety policy.

        Returns:
            Deterministic decision with rationale trace.
        """

        if policy.is_cancelled():
            return Decision(
                action="cancel",
                target=None,
                payload={"reason": "cancellation file exists"},
                rationale=RationaleTrace(
                    rule_id="safety.cancel-file",
                    observations_used=(),
                    rejected_actions=("call_llm", "call_tool", "finish"),
                    explanation="Cancellation file exists before the next action.",
                ),
            )

        latest_observation = observations[-1]
        if step >= policy.max_steps - 1:
            return Decision(
                action="finish",
                target=None,
                payload={"answer": latest_observation.content.removeprefix("DONE:").strip()},
                rationale=RationaleTrace(
                    rule_id="model.done-or-budget",
                    observations_used=(latest_observation.observation_id,),
                    rejected_actions=("call_llm", "call_tool"),
                    explanation="The step budget is exhausted, so the run finishes with the latest observation.",
                ),
            )

        if latest_observation.source.startswith("tool:"):
            return Decision(
                action="call_llm",
                target=self.provider_name,
                payload={"reason": "tool result needs model synthesis"},
                rationale=RationaleTrace(
                    rule_id="tool.result-needs-synthesis",
                    observations_used=(latest_observation.observation_id,),
                    rejected_actions=("call_tool", "finish"),
                    explanation="The latest observation is a tool result, so the provider must consume it.",
                ),
            )
        if latest_observation.source.startswith("handoff:"):
            return Decision(
                action="call_llm",
                target=self.provider_name,
                payload={"reason": "handoff summary needs model continuation"},
                rationale=RationaleTrace(
                    rule_id="handoff.needs-continuation",
                    observations_used=(latest_observation.observation_id,),
                    rejected_actions=("call_tool", "finish", "handoff"),
                    explanation="A bot handoff occurred, so the provider must continue under the new bot scope.",
                ),
            )
        if latest_observation.source.startswith("approval:"):
            return Decision(
                action="call_llm",
                target=self.provider_name,
                payload={"reason": "a human rejected the requested tool call"},
                rationale=RationaleTrace(
                    rule_id="approval.rejected-needs-replan",
                    observations_used=(latest_observation.observation_id,),
                    rejected_actions=("call_tool", "finish", "handoff"),
                    explanation=(
                        "A human rejected the requested tool call, so the provider must re-plan "
                        "with the rejection reason instead of running it."
                    ),
                ),
            )

        if latest_observation.source.startswith("guardrail:"):
            return Decision(
                action="call_llm",
                target=self.provider_name,
                payload={"reason": "a guardrail rejected the requested tool call"},
                rationale=RationaleTrace(
                    rule_id="guardrail.rejected-needs-replan",
                    observations_used=(latest_observation.observation_id,),
                    rejected_actions=("call_tool", "finish", "handoff"),
                    explanation=(
                        "A guardrail rejected the requested tool call, so the provider must re-plan "
                        "with the guardrail's reason instead of running it."
                    ),
                ),
            )

        if latest_observation.source.startswith("output:"):
            return Decision(
                action="call_llm",
                target=self.provider_name,
                payload={"reason": "the final answer failed output-schema validation"},
                rationale=RationaleTrace(
                    rule_id="output.invalid-needs-correction",
                    observations_used=(latest_observation.observation_id,),
                    rejected_actions=("call_tool", "finish", "handoff"),
                    explanation=(
                        "The final answer did not validate against the run's output schema, so the "
                        "provider must correct it from the validation errors."
                    ),
                ),
            )

        latest_model_output = _latest_observation_by_prefix(observations, "llm:")
        if latest_model_output is None:
            return Decision(
                action="call_llm",
                target=self.provider_name,
                payload={"reason": "no model output observed yet"},
                rationale=RationaleTrace(
                    rule_id="observe.no-model-output",
                    observations_used=tuple(observation.observation_id for observation in observations),
                    rejected_actions=("call_tool", "finish"),
                    explanation="The run has a user goal but no provider output, so it must ask a model.",
                ),
            )

        if latest_observation.source == "user":
            return Decision(
                action="call_llm",
                target=self.provider_name,
                payload={"reason": "new user goal after the latest model output"},
                rationale=RationaleTrace(
                    rule_id="observe.new-user-goal",
                    observations_used=(latest_observation.observation_id,),
                    rejected_actions=("call_tool", "handoff", "finish"),
                    explanation=(
                        "The user set a new goal after the latest provider output, "
                        "so the provider must answer it before any earlier directive runs."
                    ),
                ),
            )

        if latest_model_output.content.startswith("TOOL:"):
            parsed_tool_request = _parse_tool_request(latest_model_output.content)
            if parsed_tool_request is None:
                return Decision(
                    action="call_llm",
                    target=self.provider_name,
                    payload={"reason": "malformed tool request"},
                    rationale=RationaleTrace(
                        rule_id="model.malformed-tool-request",
                        observations_used=(latest_model_output.observation_id,),
                        rejected_actions=("finish", "call_tool"),
                        explanation="The latest provider output requested a tool without a valid payload.",
                    ),
                )
            tool_name, text = parsed_tool_request
            if tool_name not in policy.allowed_tools:
                return Decision(
                    action="call_llm",
                    target=self.provider_name,
                    payload={"reason": f"requested tool is not allowlisted: {tool_name}"},
                    rationale=RationaleTrace(
                        rule_id="model.disallowed-tool-request",
                        observations_used=(latest_model_output.observation_id,),
                        rejected_actions=("finish", "call_tool"),
                        explanation=(
                            "The provider requested a tool outside the safety allowlist, "
                            "so the run asks for a corrected action instead of failing."
                        ),
                    ),
                )
            return Decision(
                action="call_tool",
                target=tool_name,
                payload={"text": text},
                rationale=RationaleTrace(
                    rule_id="model.requested-tool",
                    observations_used=(latest_model_output.observation_id,),
                    rejected_actions=("finish", "call_llm"),
                    explanation="The latest model output requested an allowlisted tool action.",
                ),
            )

        if latest_model_output.content.startswith("HANDOFF:"):
            parsed_handoff = _parse_handoff_request(latest_model_output.content)
            if parsed_handoff is None:
                return Decision(
                    action="call_llm",
                    target=self.provider_name,
                    payload={"reason": "malformed handoff request"},
                    rationale=RationaleTrace(
                        rule_id="model.malformed-handoff-request",
                        observations_used=(latest_model_output.observation_id,),
                        rejected_actions=("finish", "call_tool", "handoff"),
                        explanation="The provider requested a handoff without a valid bot id and summary.",
                    ),
                )
            bot_id, summary = parsed_handoff
            registered = self.bots or {}
            if bot_id not in registered:
                return Decision(
                    action="fail",
                    target=None,
                    payload={"reason": f"unknown bot for handoff: {bot_id}"},
                    rationale=RationaleTrace(
                        rule_id="model.unknown-handoff-bot",
                        observations_used=(latest_model_output.observation_id,),
                        rejected_actions=("finish", "call_tool", "handoff", "call_llm"),
                        explanation="The provider requested a handoff to an unregistered bot.",
                    ),
                )
            return Decision(
                action="handoff",
                target=bot_id,
                payload={"summary": summary},
                rationale=RationaleTrace(
                    rule_id="model.requested-handoff",
                    observations_used=(latest_model_output.observation_id,),
                    rejected_actions=("finish", "call_tool", "call_llm"),
                    explanation="The latest model output requested a handoff to a registered bot.",
                ),
            )

        if latest_model_output.content.startswith("DONE:"):
            return Decision(
                action="finish",
                target=None,
                payload={"answer": latest_model_output.content.removeprefix("DONE:").strip()},
                rationale=RationaleTrace(
                    rule_id="model.done-or-budget",
                    observations_used=(latest_model_output.observation_id,),
                    rejected_actions=("call_llm", "call_tool"),
                    explanation="The model indicated completion or the step budget is exhausted.",
                ),
            )

        return Decision(
            action="call_llm",
            target=self.provider_name,
            payload={"reason": "need another provider turn"},
            rationale=RationaleTrace(
                rule_id="model.needs-followup",
                observations_used=(latest_model_output.observation_id,),
                rejected_actions=("finish", "call_tool"),
                explanation="The latest provider output is neither a tool request nor a final answer.",
            ),
        )


def _latest_observation_by_prefix(
    observations: tuple[Observation, ...],
    source_prefix: str,
) -> Observation | None:
    """Return the latest observation whose source has a prefix.

    Args:
        observations: Observations to scan.
        source_prefix: Source prefix.

    Returns:
        Latest matching observation or None.
    """

    for observation in reversed(observations):
        if observation.source.startswith(source_prefix):
            return observation
    return None


def _parse_tool_request(content: str) -> tuple[str, str] | None:
    """Parse a `TOOL:name:payload` model output.

    Args:
        content: Model output text.

    Returns:
        Tool name and payload text, or None when the directive is malformed.
    """

    parts = content.split(":", maxsplit=2)
    if len(parts) != 3:
        return None

    _, tool_name, text = parts
    tool_name = tool_name.strip()
    if not tool_name or not text.strip():
        return None
    return tool_name, text


def _parse_handoff_request(content: str) -> tuple[str, str] | None:
    """Parse a `HANDOFF:bot_id:summary` model output.

    Args:
        content: Model output text.

    Returns:
        Bot id and summary text, or None when the directive is malformed.
    """

    parts = content.split(":", maxsplit=2)
    if len(parts) != 3:
        return None
    _, bot_id, summary = parts
    bot_id = bot_id.strip()
    if not bot_id or not summary.strip():
        return None
    return bot_id, summary
