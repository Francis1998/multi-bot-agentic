# Geohash Tool Guide

![Geohash demo](../../assets/demo/geohash.gif)

Deterministic lat/lon ↔ geohash encode/decode for GPT-6.2 Astra / Claude Opus 5.5 / Gemini 4 Carbon / Kimi K3.1 Pro workers.

## Why

Models invent ad-hoc location codes. This tool encodes coordinates to a geohash or decodes a geohash back to a lat/lon center point with no network. Inspired by location helpers in popular agent/tool runtimes (CrewAI/LangChain community utilities).

## Usage

```python
from multi_bot_agentic.tools.geohash import GeohashTool
from multi_bot_agentic.models import ToolInvocation

tool = GeohashTool()
encoded = tool.execute(
    ToolInvocation(tool_name="geohash", arguments={"lat": 37.7749, "lon": -122.4194, "precision": 7})
)
assert encoded.content == "9q8yyk8"
print(encoded.content)
```

## Bounds

- Precision 1..12 (default 7)
- Modes: `encode` (default), `decode`
- Encode args: `lat`/`lon` (aliases `latitude`/`longitude`) plus optional `precision`
- Decode args: `geohash` / `text` / `hash`
- No network

## Safety

Allowlisted; pure local bit-interleave encoding over the geohash base32 alphabet.
