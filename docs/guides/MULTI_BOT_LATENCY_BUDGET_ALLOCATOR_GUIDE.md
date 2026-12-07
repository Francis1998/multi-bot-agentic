        # MultiBotLatencyBudgetAllocator Guide

        ![MultiBotLatencyBudgetAllocator](../../assets/demo/multi-bot-latency-budget-allocator.gif)

        Closes AutoGen / CrewAI / LangGraph multi-bot latency budget allocators gaps.

        Optional later polish via **GPT-6.2 Astra / Claude Opus 5.5 / Gemini 4 Carbon / Kimi K3.1 Pro**.

        Distinct from `TurnBudgetGuard` and `CriticTimeoutBandGuard`.

        ## Usage

        ```python
        from multi_bot_agentic.multi_bot_latency_budget import (
    MultiBotLatencyBudgetAllocator,
)

status = MultiBotLatencyBudgetAllocator().check(
    "session-1", bot_id="planner", allocated_ms=1000.0, used_ms=900.0
)
assert status.requires_human_review is True
print(status.band, status.utilization)
        ```

        ## Safety

        Always `requires_human_review=True`. No HTTP. Humans decide.
