"""Render real HTML pages in headless Chromium as an animated GIF.

Each scene is ``FILE[@SELECTOR][+dark][+open][:SECONDS]``: open the page, scroll to an element, optionally in dark
mode and with every step opened, and hold it. Needs ``ffmpeg`` and Playwright, which is not a dependency of the
project:

    uv run --with playwright python scripts/render_page_gif.py out.gif waiting.html:3 'done.html@#timeline+dark:4'

Playwright finds a browser installed with ``playwright install chromium``; ``--browser PATH`` uses another one.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import tempfile
from pathlib import Path

from playwright.sync_api import sync_playwright  # type: ignore[import-not-found, unused-ignore]

SCENE = re.compile(r"(?P<file>[^@+:]+)(?:@(?P<selector>[^+:]+))?(?P<flags>(?:\+\w+)*)(?::(?P<seconds>[0-9.]+))?")


def main() -> None:
    """Take one screenshot per scene and join them."""

    parser = argparse.ArgumentParser(description="Render HTML pages as an animated GIF")
    parser.add_argument("output", type=Path)
    parser.add_argument("scenes", nargs="+")
    parser.add_argument("--width", type=int, default=900)
    parser.add_argument("--height", type=int, default=640)
    parser.add_argument("--browser", default=None, help="Chromium executable")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as folder, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.browser)
        frames: list[str] = []
        for number, text in enumerate(args.scenes):
            scene = SCENE.fullmatch(text)
            if scene is None:
                parser.error(f"invalid scene: {text}")
            flags = scene["flags"].split("+")
            page = browser.new_page(
                viewport={"width": args.width, "height": args.height},
                color_scheme="dark" if "dark" in flags else "light",
            )
            page.goto(Path(scene["file"]).resolve().as_uri())
            if "open" in flags:
                page.evaluate("document.querySelectorAll('details').forEach(step => step.open = true)")
            if scene["selector"]:
                page.evaluate("s => document.querySelector(s).scrollIntoView()", scene["selector"])
            frame = Path(folder) / f"{number:03d}.png"
            page.screenshot(path=frame)
            page.close()
            frames.append(f"file '{frame}'\nduration {scene['seconds'] or '3'}\n")
        browser.close()
        playlist = Path(folder) / "frames.txt"
        # ffmpeg ignores the last duration unless the last frame is listed again.
        playlist.write_text("".join(frames) + frames[-1].splitlines()[0] + "\n", encoding="utf-8")
        colors = "split[a][b];[a]palettegen=max_colors=64[p];[b][p]paletteuse=dither=none"
        command = ["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(playlist)]
        subprocess.run([*command, "-vf", colors, "-loop", "0", str(args.output)], check=True)


if __name__ == "__main__":
    main()
