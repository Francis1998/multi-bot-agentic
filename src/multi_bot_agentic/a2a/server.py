"""HTTP side of the A2A server: the agent card, the JSON-RPC endpoint, and who may talk to it.

Built on :mod:`http.server` with one request per connection. Every request passes the same checks in this order: the
``Host`` header (against DNS rebinding), no ``Origin`` header (no web page may call the agent), the path, the bearer
token, the content type, and the size; only then is the body read, under one deadline for the whole request.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import io
import ipaddress
import json
import signal
import socket
import socketserver
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from multi_bot_agentic.a2a import protocol
from multi_bot_agentic.a2a.service import BusyError, LogInUseError, TaskService

DEFAULT_MAX_REQUEST_BYTES = 256 * 1024
# One deadline for the request line, headers, and body together, so a slow sender cannot hold a connection longer.
READ_SECONDS = 10.0
WRITE_SECONDS = 10.0
# Connections beyond the ones that wait for a run.
SPARE_CONNECTIONS = 32
# How long Ctrl+C waits for running tasks to stop.
SHUTDOWN_SECONDS = 10.0
RETRY_AFTER_SECONDS = 5
MIN_TOKEN_CHARS = 16
# Unread request bytes discarded before a refusal, so the caller can read the answer instead of a reset connection.
_DISCARD_BYTES = 1024 * 1024


class ServeError(ValueError):
    """The server cannot start with these settings."""


@dataclass(frozen=True)
class ServerConfig:
    """How the server is reached.

    Attributes:
        host: Address to bind: an IP address or ``localhost``.
        port: Port to bind; ``0`` picks a free one.
        name: Agent name in the card.
        description: Agent description in the card.
        version: Agent version in the card.
        token: Bearer token every JSON-RPC request must carry, or ``None``.
        public_url: URL callers use when it differs from the bound address (behind a proxy).
        max_request_bytes: Largest accepted request body.
        read_seconds: Deadline for receiving one request.
        spare_connections: Open connections allowed on top of those that wait for a run.
    """

    host: str = "127.0.0.1"
    port: int = 8765
    name: str = "multi-bot-agentic"
    description: str = "Runs a goal given as text and returns the answer as text."
    version: str = "0"
    token: str | None = None
    public_url: str | None = None
    max_request_bytes: int = DEFAULT_MAX_REQUEST_BYTES
    read_seconds: float = READ_SECONDS
    spare_connections: int = SPARE_CONNECTIONS

    def __post_init__(self) -> None:
        """Refuse settings that would expose the agent without a token or publish an unusable card.

        Raises:
            ServeError: With the reason.
        """

        address = self.address
        if not self.name.strip() or not self.description.strip():
            raise ServeError("--name and --description must not be empty")
        if self.token is not None and (
            len(self.token) < MIN_TOKEN_CHARS or not all("!" <= character <= "~" for character in self.token)
        ):
            raise ServeError(f"the token must be at least {MIN_TOKEN_CHARS} printable ASCII characters without spaces")
        if not address.is_loopback and self.token is None:
            raise ServeError(
                f"--host {self.host} can be reached from other machines, so a token is required: "
                "set MULTIBOT_A2A_TOKEN, or use --host 127.0.0.1"
            )
        if self.public_url is None:
            if address.is_unspecified:
                raise ServeError(f"--host {self.host} is not an address callers can use: add --public-url URL")
            return
        try:
            url = urlsplit(self.public_url)
            valid = url.scheme in {"http", "https"} and bool(url.hostname) and (url.port is None or url.port > 0)
        except ValueError:
            valid = False
        if not valid or url.username is not None or url.query or url.fragment or not self.public_url.isascii():
            raise ServeError("--public-url must be an absolute http or https URL without credentials, query, or #")
        if self.token is None and not _is_loopback_name(url.hostname or ""):
            raise ServeError(
                f"--public-url {self.public_url} invites callers from other machines, so a token is required: "
                "set MULTIBOT_A2A_TOKEN"
            )

    @property
    def address(self) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
        """Return the IP address to bind (``localhost`` is 127.0.0.1; other names are refused)."""

        try:
            return ipaddress.ip_address("127.0.0.1" if self.host.lower() == "localhost" else self.host)
        except ValueError:
            raise ServeError(f"--host must be an IP address or localhost, got {self.host!r}") from None

    @property
    def exposed(self) -> bool:
        """Return whether other machines can reach the server."""

        return not self.address.is_loopback


class A2AServer(ThreadingHTTPServer):
    """One agent behind one JSON-RPC endpoint."""

    daemon_threads = True

    def __init__(
        self, config: ServerConfig, service: TaskService, *, max_waiting: int, log: Callable[[str], None]
    ) -> None:
        """Bind the address.

        Args:
            config: How the server is reached.
            service: Runs the tasks.
            max_waiting: Most connections that can wait for a run at the same time.
            log: Receives the access log.

        Raises:
            ServeError: If the address cannot be bound.
        """

        self.config = config
        self.service = service
        self.log = log
        self.token_digest = None if config.token is None else _digest(config.token)
        self._connections = max_waiting + config.spare_connections
        self._slots = threading.Semaphore(self._connections)
        if config.address.version == 6:
            self.address_family = socket.AF_INET6
        try:
            super().__init__((str(config.address), config.port), _Handler)
        except OSError as error:
            raise ServeError(f"cannot listen on {config.host} port {config.port}: {error.strerror}") from error
        port = int(self.server_address[1])
        bound = f"[{config.address}]" if config.address.version == 6 else str(config.address)
        self.url = config.public_url or f"http://{bound}:{port}/"
        self.local_url = f"http://{bound}:{port}/"
        self.allowed_hosts = _allowed_hosts(bound, port, config.public_url)
        self.card = json.dumps(
            protocol.agent_card(
                name=config.name,
                description=config.description,
                version=config.version,
                url=self.url,
                token_required=config.token is not None,
            )
        ).encode("ascii")
        self.card_etag = f'"{hashlib.sha256(self.card).hexdigest()[:32]}"'

    def server_bind(self) -> None:
        """Bind without the reverse DNS lookup :class:`http.server.HTTPServer` makes."""

        socketserver.TCPServer.server_bind(self)
        self.server_name = str(self.server_address[0])
        self.server_port = int(self.server_address[1])

    def process_request(self, request: Any, client_address: Any) -> None:
        """Handle the connection in a thread, or refuse it when too many are open."""

        if not self._slots.acquire(blocking=False):
            with contextlib.suppress(OSError):
                request.settimeout(1)
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\nRetry-After: 5\r\nContent-Length: 0\r\n"
                    b"Connection: close\r\n\r\n"
                )
            self.log("connection refused: too many are open")
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        """Handle the connection and give its slot back."""

        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Log only the type of an unexpected error: a traceback could repeat what the caller sent."""

        error = sys.exc_info()[0]
        if error is not None and not issubclass(error, (ConnectionError, TimeoutError)):
            self.log(f"connection failed: {error.__name__}")

    def stop(self, timeout: float = SHUTDOWN_SECONDS) -> int:
        """Stop accepting, cancel the tasks, and let waiting callers read their answer.

        Returns:
            Tasks that did not stop within ``timeout`` seconds.
        """

        self.shutdown()
        self.server_close()
        left = self.service.close(timeout)
        deadline = time.monotonic() + 2.0
        for _ in range(self._connections):
            if not self._slots.acquire(timeout=max(0.0, deadline - time.monotonic())):
                break
        return left

    def dispatch(self, request: protocol.RpcRequest) -> dict[str, Any]:
        """Execute one JSON-RPC request.

        Raises:
            A2AError: The error to answer with.
        """

        if request.method == protocol.SEND_MESSAGE:
            params = protocol.parse_send(request.params, max_chars=self.service.max_chars)
            return {"task": self.service.send(params)}
        if request.method == protocol.GET_TASK:
            task_id = protocol.parse_task_id(request.params)
            return self.service.get(task_id, protocol.history_length(request.params))
        if request.method == protocol.CANCEL_TASK:
            return self.service.cancel(protocol.parse_task_id(request.params))
        if request.method in protocol.PUSH_METHODS:
            raise protocol.push_not_supported()
        if request.method in protocol.UNSUPPORTED_METHODS:
            raise protocol.unsupported_operation(protocol.UNSUPPORTED_METHODS[request.method])
        raise protocol.method_not_found()


class _DeadlineReader(io.RawIOBase):
    """Reads a socket until a fixed point in time, however slowly the bytes arrive."""

    def __init__(self, connection: socket.socket, seconds: float) -> None:
        self._connection = connection
        self._deadline = time.monotonic() + seconds

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("the request took too long")
        self._connection.settimeout(remaining)
        return self._connection.recv_into(buffer)


class _RefusedError(Exception):
    """A request refused before its JSON-RPC content was read."""

    def __init__(self, status: HTTPStatus, message: str, headers: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.headers = headers or {}


class _Handler(BaseHTTPRequestHandler):
    """Handles one connection with one request."""

    protocol_version = "HTTP/1.1"
    server_version = "multi-bot-agentic"
    sys_version = ""
    server: A2AServer

    def setup(self) -> None:
        super().setup()
        self.rfile.close()
        self.rfile = io.BufferedReader(_DeadlineReader(self.connection, self.server.config.read_seconds))
        self._started = time.monotonic()
        self._label = "request"

    def do_GET(self) -> None:
        """Serve the agent card, which is public."""

        try:
            self._check_caller()
            if urlsplit(self.path).path != protocol.CARD_PATH:
                raise self._wrong_path()
            self._label = "agent-card"
            headers = {"Cache-Control": "public, max-age=300", "ETag": self.server.card_etag}
            if self.headers.get("If-None-Match") == self.server.card_etag:
                self._send(HTTPStatus.NOT_MODIFIED, b"", headers)
            else:
                self._send(HTTPStatus.OK, self.server.card, headers)
        except _RefusedError as error:
            self._refuse(error)

    def do_POST(self) -> None:
        """Answer one JSON-RPC request."""

        try:
            self._check_caller()
            if urlsplit(self.path).path != protocol.RPC_PATH:
                raise self._wrong_path()
            self._check_token()
            body = self._read_body()
        except _RefusedError as error:
            self._refuse(error)
            return
        status, note, headers = HTTPStatus.OK, "", {}
        request: protocol.RpcRequest | None = None
        try:
            request = protocol.parse_rpc(body)
            self._label = request.method if request.method in protocol.KNOWN_METHODS else "unknown-method"
            protocol.check_version(self._requested_version())
            answer = protocol.rpc_result(request.request_id, self.server.dispatch(request))
        except protocol.A2AError as error:
            if request is not None:
                error.request_id = request.request_id
            if isinstance(error, BusyError):
                status, headers = HTTPStatus.SERVICE_UNAVAILABLE, {"Retry-After": str(RETRY_AFTER_SECONDS)}
            answer, note = protocol.rpc_error(error), f" error={error.code}"
        except Exception as error:
            failure = protocol.internal_error()
            failure.request_id = None if request is None else request.request_id
            answer, note = protocol.rpc_error(failure), f" error={failure.code} ({type(error).__name__})"
        self._send(status, json.dumps(answer).encode("ascii"), {"Cache-Control": "no-store", **headers}, note)

    def _check_caller(self) -> None:
        """Refuse a request for another host name (DNS rebinding) or from a web page."""

        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1 or hosts[0].strip().lower() not in self.server.allowed_hosts:
            raise _RefusedError(HTTPStatus.FORBIDDEN, "The Host header does not name this agent")
        if self.headers.get("Origin") is not None:
            raise _RefusedError(HTTPStatus.FORBIDDEN, "Requests from web pages are not accepted")

    def _wrong_path(self) -> _RefusedError:
        path = urlsplit(self.path).path
        allowed = {protocol.CARD_PATH: "GET", protocol.RPC_PATH: "POST"}.get(path)
        if allowed is None:
            return _RefusedError(HTTPStatus.NOT_FOUND, "Not found")
        return _RefusedError(HTTPStatus.METHOD_NOT_ALLOWED, f"Use {allowed}", {"Allow": allowed})

    def _check_token(self) -> None:
        expected = self.server.token_digest
        if expected is None:
            return
        values = self.headers.get_all("Authorization") or []
        scheme, _, token = (values[0] if len(values) == 1 else "").partition(" ")
        # Digests have one length, so the comparison time says nothing about the token.
        matches = hmac.compare_digest(_digest(token.strip()), expected)
        if not matches or scheme.lower() != "bearer":
            raise _RefusedError(
                HTTPStatus.UNAUTHORIZED, "A valid bearer token is required", {"WWW-Authenticate": "Bearer"}
            )

    def _read_body(self) -> bytes:
        """Read the body of a JSON request within the size limit and the deadline."""

        if self.headers.get_content_type() != "application/json" or self.headers.get("Content-Type") is None:
            # Also keeps web pages out: a browser asks before it sends this type to another site.
            raise _RefusedError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Content-Type must be application/json")
        length = self._content_length()
        if length is None:
            raise _RefusedError(HTTPStatus.LENGTH_REQUIRED, "One Content-Length header is required")
        limit = self.server.config.max_request_bytes
        if length > limit:
            raise _RefusedError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"The request is larger than {limit} bytes")
        try:
            body = self.rfile.read(length)
        except TimeoutError:
            raise _RefusedError(HTTPStatus.REQUEST_TIMEOUT, "The request took too long") from None
        if len(body) != length:
            raise _RefusedError(HTTPStatus.BAD_REQUEST, "The request body is incomplete")
        return body

    def _content_length(self) -> int | None:
        values = self.headers.get_all("Content-Length") or []
        if len(values) != 1 or self.headers.get("Transfer-Encoding") is not None:
            return None
        value = values[0].strip()
        if not (value.isascii() and value.isdigit()):
            return None
        return int(value[:18])

    def _requested_version(self) -> str | None:
        """Return the ``A2A-Version`` header, or the request parameter of the same name."""

        values = self.headers.get_all(protocol.VERSION_HEADER)
        if values:
            return ",".join(values)
        return ",".join(parse_qs(urlsplit(self.path).query).get(protocol.VERSION_HEADER, [])) or None

    def _refuse(self, error: _RefusedError) -> None:
        """Answer a refused request; a bounded part of its unread body is discarded first."""

        if error.status not in (HTTPStatus.REQUEST_TIMEOUT, HTTPStatus.BAD_REQUEST):
            left = min(self._content_length() or 0, _DISCARD_BYTES)
            with contextlib.suppress(OSError):
                while left > 0 and (chunk := self.rfile.read1(min(left, 65536))):
                    left -= len(chunk)
        self._send(error.status, _error_body(error.message), {"Cache-Control": "no-store", **error.headers})

    def _send(self, status: HTTPStatus, body: bytes, headers: dict[str, str], note: str = "") -> None:
        elapsed = round((time.monotonic() - self._started) * 1000)
        self.server.log(f"{self.client_address[0]} {self._label} {status.value}{note} {elapsed}ms")
        self.connection.settimeout(WRITE_SECONDS)
        with contextlib.suppress(OSError):
            self.send_response(status)
            self.send_header("Connection", "close")
            self.send_header("X-Content-Type-Options", "nosniff")
            for name, value in headers.items():
                self.send_header(name, value)
            if status is not HTTPStatus.NOT_MODIFIED:
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        self.close_connection = True

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """Answer a request :mod:`http.server` refused (malformed, too long, unknown verb) without repeating it."""

        status = HTTPStatus(code)
        self._send(status, _error_body(status.phrase), {"Cache-Control": "no-store"})

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - name set by the base class
        """Drop the default log lines: they repeat the request line, which the caller controls."""


def _is_loopback_name(host: str) -> bool:
    """Return whether a URL's host can only mean this machine; other names count as public."""

    try:
        return host.lower() == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8", "surrogateescape")).digest()


def _error_body(message: str) -> bytes:
    error = protocol.A2AError(-32600, message)
    return json.dumps(protocol.rpc_error(error)).encode("ascii")


def _allowed_hosts(bound: str, port: int, public_url: str | None) -> frozenset[str]:
    """Return the ``Host`` values that name this server."""

    names = {f"{host}:{port}" for host in (bound, "127.0.0.1", "localhost", "[::1]")}
    if port == 80:
        names |= {name.rpartition(":")[0] for name in names}
    if public_url is not None:
        url = urlsplit(public_url)
        netloc = url.netloc.lower()
        names.add(netloc)
        default = 443 if url.scheme == "https" else 80
        if url.port is None:
            names.add(f"{netloc}:{default}")
        elif url.port == default:
            names.add(netloc.rpartition(":")[0])
    return frozenset(names)


def serve_until_stopped(server: A2AServer, *, ready: Callable[[], None]) -> int:
    """Serve until Ctrl+C or SIGTERM, then stop cleanly. A second Ctrl+C stops at once.

    Args:
        server: The bound server.
        ready: Called once requests are accepted.

    Returns:
        Tasks that were still running at the end.
    """

    stop = threading.Event()

    def request_stop(signum: int, frame: Any) -> None:
        if stop.is_set():
            raise KeyboardInterrupt
        stop.set()

    previous = {number: signal.signal(number, request_stop) for number in (signal.SIGINT, signal.SIGTERM)}
    try:
        threading.Thread(target=server.serve_forever, args=(0.1,), name="a2a-accept", daemon=True).start()
        ready()
        while not stop.wait(1.0):
            pass
        return server.stop()
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


STARTUP_ERRORS = (ServeError, LogInUseError, OSError, sqlite3.Error)
