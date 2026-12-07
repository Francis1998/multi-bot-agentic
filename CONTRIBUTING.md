# Contributing

[Install the development tools](docs/QUICKSTART.md#install), then run `bash scripts/check.sh`.
[CI](.github/workflows/ci.yml) runs the same checks on Python 3.10, 3.11, and 3.12.

- **Tools:** register the adapter in `build_default_tools()`, add it to `SafetyPolicy.allowed_tools`,
  and document it in the [tool catalog](docs/TOOLS.md) and a guide under [`docs/guides/`](docs/guides/).
- **Advisors, guards, and limiters:** add a `### ClassName` heading to the
  [advisor catalog](docs/ADVISOR_CATALOG.md), with a demo GIF, short description, and guide link.
- **Guide demos:** include a self-contained Python example that prints its result. Embed its
  repository-local GIF, then [render the example](docs/QUICKSTART.md#regenerate-tool-guide-demo-gifs).
  The [media checks](tests/test_demo_gifs_real.py) reject missing, damaged, or placeholder GIFs.

Keep the front page focused on a runnable demo; put new options and reference material in the guides.
