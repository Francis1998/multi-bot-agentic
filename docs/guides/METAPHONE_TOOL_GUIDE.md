# metaphone Tool Guide

![metaphone demo](../../assets/demo/metaphone.gif)

Compute deterministic classic Metaphone phonetic codes for fuzzy name matching
before the next GPT-6.2 Astra / Claude Opus 5.5 / Gemini 4 Carbon / Kimi K3.1 Pro turn.

## Why

CrewAI / LangChain-style agents need a stable phonetic fingerprint when
reconciling person names or vendor labels. Models invent codes; `metaphone`
uses classic Metaphone (Lawrence Philips) — not Double Metaphone — with no
network access (inspired by fuzzy name-matching agent toolkits, implemented
with stdlib only).

## Usage

```python
from multi_bot_agentic.models import ToolInvocation
from multi_bot_agentic.tools.metaphone import MetaphoneTool

result = MetaphoneTool().execute(
    ToolInvocation(
        tool_name="metaphone",
        arguments={"text": "Joseph"},
    )
)
print(result.content)
```

## Bounds & Safety

- Required: `text` (max 2000 chars)
- Content is the classic Metaphone code; metadata includes `metaphone` and
  `algorithm: classic`
- Never executes code or makes network requests
