"""Tests for the HTTP helper the provider adapters share (local servers only)."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.error import HTTPError

import pytest

from multi_bot_agentic.llm.http import post_json


@contextmanager
def _server(status: int, headers: dict[str, str], received: list[dict[str, str]]) -> Iterator[str]:
    """Serve one fixed answer to every request, record the request headers, and yield the server's URL."""

    class Handler(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            received.append({name.lower(): value for name, value in self.headers.items()})
            self.rfile.read(int(self.headers.get("content-length") or 0))
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(b'{"ok": true}')

        do_GET = _answer  # noqa: N815
        do_POST = _answer  # noqa: N815

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            del format, args

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1/chat/completions"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_a_redirect_never_carries_the_api_key_to_another_server() -> None:
    """A provider endpoint that redirects fails the call; the ``Authorization`` header goes nowhere else."""

    leaked: list[dict[str, str]] = []
    with (
        _server(200, {}, leaked) as elsewhere,
        _server(302, {"location": elsewhere}, []) as endpoint,
        pytest.raises(HTTPError, match="302"),
    ):
        post_json(endpoint, {"model": "m"}, {"authorization": "Bearer secret"}, 5)

    assert leaked == []


def test_a_base_url_must_be_http(tmp_path: Path) -> None:
    """``OPENAI_BASE_URL=file:///...`` must not turn a local file into a model answer."""

    answer = tmp_path / "answer.json"
    answer.write_text('{"choices": [{"message": {"content": "DONE: from a file"}}]}')
    for url in (answer.as_uri(), "data:application/json,{}"):
        with pytest.raises(ValueError, match="http"):
            post_json(url, {}, {}, 5)
