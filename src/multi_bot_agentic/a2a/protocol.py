"""A2A 1.0 wire format: the agent card, the JSON-RPC envelope, request checks, and errors.

Method names, field casing, enum spellings, and error codes follow the released specification 1.0.1 and its
normative ``specification/a2a.proto`` (https://a2a-protocol.org/latest/specification/). JSON uses camelCase field
names and the enum names of the proto file (``TASK_STATE_COMPLETED``, ``ROLE_USER``). Nothing here does I/O.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NoReturn

PROTOCOL_VERSION = "1.0"
CARD_PATH = "/.well-known/agent-card.json"
RPC_PATH = "/"
VERSION_HEADER = "A2A-Version"
TEXT_PLAIN = "text/plain"
BEARER_SCHEME = "bearer"

SEND_MESSAGE = "SendMessage"
GET_TASK = "GetTask"
CANCEL_TASK = "CancelTask"
# Specified methods this server does not offer, with the reason it gives. The card declares streaming and the
# extended card as unsupported; listing is refused because a caller must never see another caller's tasks.
UNSUPPORTED_METHODS: dict[str, str] = {
    "SendStreamingMessage": "this agent does not stream; use SendMessage and GetTask",
    "SubscribeToTask": "this agent does not stream; use GetTask",
    "ListTasks": "tasks are read by id with GetTask",
    "GetExtendedAgentCard": "this agent has no extended agent card",
}
PUSH_METHODS = frozenset(
    {
        "CreateTaskPushNotificationConfig",
        "GetTaskPushNotificationConfig",
        "ListTaskPushNotificationConfigs",
        "DeleteTaskPushNotificationConfig",
    }
)
KNOWN_METHODS = frozenset({SEND_MESSAGE, GET_TASK, CANCEL_TASK, *UNSUPPORTED_METHODS, *PUSH_METHODS})

SUBMITTED = "TASK_STATE_SUBMITTED"
WORKING = "TASK_STATE_WORKING"
COMPLETED = "TASK_STATE_COMPLETED"
FAILED = "TASK_STATE_FAILED"
CANCELED = "TASK_STATE_CANCELED"
REJECTED = "TASK_STATE_REJECTED"
AUTH_REQUIRED = "TASK_STATE_AUTH_REQUIRED"
TERMINAL_STATES = frozenset({COMPLETED, FAILED, CANCELED, REJECTED})
ACTIVE_STATES = frozenset({SUBMITTED, WORKING})

# Identifiers a caller sends are stored and echoed, so they are limited to short printable ASCII.
_IDENTIFIER = re.compile(r"[!-~]{1,128}")
_VERSION = re.compile(r"1\.0(?:\.[0-9]{1,4})?")
_SURROGATE = re.compile(r"[\ud800-\udfff]")
_MAX_INT32 = 2**31 - 1
_CONTENT_FIELDS = ("text", "raw", "url", "data")


class A2AError(Exception):
    """A JSON-RPC error answer.

    Attributes:
        code: JSON-RPC error code.
        message: Text for the caller; never holds message text or internal errors.
        data: Error details (``google.rpc`` objects with an ``@type`` key).
        request_id: Id of the request, when it could be read before the error.
    """

    def __init__(self, code: int, message: str, data: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data or []
        self.request_id: str | int | None = None


def _a2a_error(code: int, reason: str, message: str, **metadata: str) -> A2AError:
    info: dict[str, Any] = {
        "@type": "type.googleapis.com/google.rpc.ErrorInfo",
        "reason": reason,
        "domain": "a2a-protocol.org",
    }
    if metadata:
        info["metadata"] = metadata
    return A2AError(code, message, [info])


def parse_error() -> A2AError:
    """Return the error for a body that is not valid JSON."""

    return A2AError(-32700, "Invalid JSON payload")


def invalid_request(detail: str) -> A2AError:
    """Return the error for JSON that is not one JSON-RPC 2.0 request."""

    return A2AError(-32600, f"Request payload validation error: {detail}")


def method_not_found() -> A2AError:
    """Return the error for a method the specification does not define."""

    return A2AError(-32601, "Method not found")


def invalid_params(field: str, description: str) -> A2AError:
    """Return the error for a parameter that is missing or invalid."""

    violation = {"field": field, "description": description}
    details = {"@type": "type.googleapis.com/google.rpc.BadRequest", "fieldViolations": [violation]}
    return A2AError(-32602, f"Invalid parameters: {field}: {description}", [details])


def internal_error() -> A2AError:
    """Return the error for a failure on this side."""

    return A2AError(-32603, "Internal error")


def task_interrupted(task_id: str) -> A2AError:
    """Return the error for a caller that waits for a task when the server stops before the task has ended."""

    return _a2a_error(
        -32603, "TASK_INTERRUPTED", "The agent stopped before the task ended; read it later", taskId=task_id
    )


def task_not_found() -> A2AError:
    """Return the error for an unknown task id. It does not say whether a run with that id exists outside A2A."""

    return _a2a_error(-32001, "TASK_NOT_FOUND", "Task not found")


def task_not_cancelable(detail: str) -> A2AError:
    """Return the error for a task that cannot be canceled."""

    return _a2a_error(-32002, "TASK_NOT_CANCELABLE", f"Task cannot be canceled: {detail}")


def push_not_supported() -> A2AError:
    """Return the error for every push notification request."""

    return _a2a_error(-32003, "PUSH_NOTIFICATION_NOT_SUPPORTED", "Push notifications are not supported")


def unsupported_operation(detail: str) -> A2AError:
    """Return the error for a specified operation this server does not offer."""

    return _a2a_error(-32004, "UNSUPPORTED_OPERATION", f"This operation is not supported: {detail}")


def content_type_not_supported(detail: str) -> A2AError:
    """Return the error for content that is not plain text."""

    return _a2a_error(-32005, "CONTENT_TYPE_NOT_SUPPORTED", f"Incompatible content types: {detail}")


def version_not_supported() -> A2AError:
    """Return the error for a request in another protocol version."""

    return _a2a_error(
        -32009,
        "VERSION_NOT_SUPPORTED",
        f"A2A version not supported: send the header {VERSION_HEADER}: {PROTOCOL_VERSION} "
        "(a request without it counts as version 0.3)",
        supportedVersions=PROTOCOL_VERSION,
    )


@dataclass(frozen=True)
class RpcRequest:
    """One JSON-RPC 2.0 request."""

    request_id: str | int
    method: str
    params: dict[str, Any]


@dataclass(frozen=True)
class SendParams:
    """The checked parts of a ``SendMessage`` request this server uses.

    Everything else the caller sent (metadata, extensions, referenced tasks) is ignored: none of it can choose the
    provider, tools, limits, or files of the run.
    """

    text: str
    message_id: str
    context_id: str | None
    task_id: str | None
    return_immediately: bool
    history_length: int | None


def check_version(value: str | None) -> None:
    """Refuse a request that does not ask for A2A 1.0 (the patch number does not matter).

    Raises:
        A2AError: ``VersionNotSupportedError``; an empty value means 0.3.
    """

    if value is None or _VERSION.fullmatch(value.strip()) is None:
        raise version_not_supported()


def parse_rpc(body: bytes) -> RpcRequest:
    """Parse one JSON-RPC request; batches and notifications are refused.

    Raises:
        A2AError: ``-32700`` for invalid JSON (also ``NaN``, and an object that repeats a key), ``-32600`` for JSON
            that is not a request.
    """

    try:
        document = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_keys, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        raise parse_error() from None
    if not isinstance(document, dict):
        raise invalid_request("send one JSON-RPC request object (batches are not supported)")
    request_id = document.get("id")
    if isinstance(request_id, bool) or not isinstance(request_id, (str, int)):
        raise invalid_request("id must be a string or an integer")
    method, params = document.get("method"), document.get("params")
    error: A2AError | None = None
    if document.get("jsonrpc") != "2.0":
        error = invalid_request('jsonrpc must be "2.0"')
    elif not isinstance(method, str):
        error = invalid_request("method must be a string")
    elif params is not None and not isinstance(params, dict):
        error = invalid_request("params must be an object")
    if error is not None:
        error.request_id = request_id
        raise error
    return RpcRequest(request_id=request_id, method=str(method), params=params or {})


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def _no_constant(name: str) -> NoReturn:
    raise ValueError(f"not JSON: {name}")


def check_optional(
    source: Mapping[str, Any], field: str = "", *, objects: Sequence[str], lists: Sequence[str] = ()
) -> None:
    """Refuse a known optional field of the wrong type, although this server does not use its value.

    Args:
        source: The object that holds the fields.
        field: Its path, for the error.
        objects: Names of the fields that must be objects.
        lists: Names of the fields that must be lists of strings.

    Raises:
        A2AError: ``InvalidParamsError``.
    """

    prefix = f"{field}." if field else ""
    for name in objects:
        if source.get(name) is not None and not isinstance(source[name], dict):
            raise invalid_params(f"{prefix}{name}", "must be an object")
    for name in lists:
        value = source.get(name)
        if value is not None and not (isinstance(value, list) and all(isinstance(item, str) for item in value)):
            raise invalid_params(f"{prefix}{name}", "must be a list of strings")


def parse_send(params: Mapping[str, Any], *, max_chars: int) -> SendParams:
    """Check the parameters of ``SendMessage``.

    Args:
        params: The request's ``params``.
        max_chars: Longest accepted text.

    Raises:
        A2AError: ``InvalidParamsError``, ``ContentTypeNotSupportedError`` for content that is not plain text (or a
            caller that accepts no plain text), or ``PushNotificationNotSupportedError``.
    """

    _check_tenant(params)
    check_optional(params, objects=("metadata",))
    message = params.get("message")
    if not isinstance(message, dict):
        raise invalid_params("message", "a message object is required")
    check_optional(message, "message", objects=("metadata",), lists=("extensions", "referenceTaskIds"))
    message_id = _identifier(message, "messageId")
    if message_id is None:
        raise invalid_params("message.messageId", "is required")
    if message.get("role") != "ROLE_USER":
        raise invalid_params("message.role", 'must be "ROLE_USER"')
    text = _text(message.get("parts"))
    if not text.strip():
        raise invalid_params("message.parts", "the text is empty")
    if len(text) > max_chars:
        raise invalid_params("message.parts", f"the text is longer than {max_chars} characters")
    if _SURROGATE.search(text):
        raise invalid_params("message.parts", "the text is not valid Unicode")
    configuration = params.get("configuration")
    if configuration is None:
        configuration = {}
    if not isinstance(configuration, dict):
        raise invalid_params("configuration", "must be an object")
    if configuration.get("taskPushNotificationConfig") is not None:
        raise push_not_supported()
    _check_output_modes(configuration.get("acceptedOutputModes"))
    return_immediately = configuration.get("returnImmediately")
    if return_immediately is not None and not isinstance(return_immediately, bool):
        raise invalid_params("configuration.returnImmediately", "must be true or false")
    return SendParams(
        text=text,
        message_id=message_id,
        context_id=_identifier(message, "contextId"),
        task_id=_identifier(message, "taskId"),
        return_immediately=bool(return_immediately),
        history_length=history_length(configuration, "configuration.historyLength"),
    )


def parse_task_id(params: Mapping[str, Any]) -> str:
    """Return the ``id`` of a ``GetTask`` or ``CancelTask`` request.

    Raises:
        A2AError: ``InvalidParamsError`` when it is missing, ``TaskNotFoundError`` when no task can have it.
    """

    _check_tenant(params)
    check_optional(params, objects=("metadata",))
    task_id = params.get("id")
    if not isinstance(task_id, str) or not task_id:
        raise invalid_params("id", "a task id is required")
    if _IDENTIFIER.fullmatch(task_id) is None:
        raise task_not_found()
    return task_id


def history_length(params: Mapping[str, Any], field: str = "historyLength") -> int | None:
    """Return the ``historyLength`` parameter, or ``None`` when it is not set.

    Raises:
        A2AError: ``InvalidParamsError`` when it is not an integer from 0 to 2^31-1.
    """

    value = params.get("historyLength")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _MAX_INT32:
        raise invalid_params(field, "must be an integer from 0 to 2147483647")
    return value


def _check_tenant(params: Mapping[str, Any]) -> None:
    if params.get("tenant") not in (None, ""):
        raise invalid_params("tenant", "the agent card declares no tenant, so omit this field")


def _identifier(message: Mapping[str, Any], key: str) -> str | None:
    value = message.get(key)
    if value is None or value == "":
        return None
    if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
        raise invalid_params(f"message.{key}", "must be 1 to 128 printable ASCII characters without spaces")
    return value


def _text(parts: Any) -> str:
    """Return the text of a message: its text parts, one after the other on new lines."""

    if not isinstance(parts, list) or not parts:
        raise invalid_params("message.parts", "at least one part is required")
    texts: list[str] = []
    for index, part in enumerate(parts):
        field = f"message.parts[{index}]"
        if not isinstance(part, dict):
            raise invalid_params(field, "must be an object")
        check_optional(part, field, objects=("metadata",))
        if part.get("filename") is not None and not isinstance(part["filename"], str):
            raise invalid_params(f"{field}.filename", "must be a string")
        # In proto JSON a null field is unset, except ``data``, whose value may be null.
        content = [name for name in _CONTENT_FIELDS if name in part and (name == "data" or part[name] is not None)]
        if len(content) != 1:
            raise invalid_params(field, "must hold exactly one of text, raw, url, or data")
        if content != ["text"]:
            raise content_type_not_supported(f"{field} holds {content[0]}; this agent accepts text parts only")
        media_type = part.get("mediaType")
        if media_type not in (None, ""):
            if not isinstance(media_type, str):
                raise invalid_params(f"{field}.mediaType", "must be a string")
            if media_type.partition(";")[0].strip().lower() != TEXT_PLAIN:
                raise content_type_not_supported(f"{field} is not {TEXT_PLAIN}")
        if not isinstance(part["text"], str):
            raise invalid_params(f"{field}.text", "must be a string")
        texts.append(part["text"])
    return "\n".join(texts)


def _check_output_modes(modes: Any) -> None:
    if modes is None:
        return
    if not isinstance(modes, list) or not all(isinstance(mode, str) for mode in modes):
        raise invalid_params("configuration.acceptedOutputModes", "must be a list of media types")
    accepted = {mode.partition(";")[0].strip().lower() for mode in modes}
    if accepted and not accepted & {TEXT_PLAIN, "text/*", "*/*"}:
        raise content_type_not_supported(f"this agent answers in {TEXT_PLAIN} only")


def rpc_result(request_id: str | int, result: dict[str, Any]) -> dict[str, Any]:
    """Return a JSON-RPC success answer."""

    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def rpc_error(error: A2AError) -> dict[str, Any]:
    """Return a JSON-RPC error answer."""

    body: dict[str, Any] = {"code": error.code, "message": error.message}
    if error.data:
        body["data"] = error.data
    return {"jsonrpc": "2.0", "id": error.request_id, "error": body}


def agent_card(*, name: str, description: str, version: str, url: str, token_required: bool) -> dict[str, Any]:
    """Return the public agent card. It names no provider, tool, limit, or path.

    Args:
        name: Agent name.
        description: What the agent is for; other agents choose by it.
        version: Agent version.
        url: Absolute URL of the JSON-RPC endpoint.
        token_required: Whether requests need the bearer token.
    """

    card: dict[str, Any] = {
        "name": name,
        "description": description,
        "supportedInterfaces": [{"url": url, "protocolBinding": "JSONRPC", "protocolVersion": PROTOCOL_VERSION}],
        "version": version,
        "capabilities": {"streaming": False, "pushNotifications": False, "extendedAgentCard": False},
        "defaultInputModes": [TEXT_PLAIN],
        "defaultOutputModes": [TEXT_PLAIN],
        "skills": [
            {
                "id": "run-goal",
                "name": "Run a goal",
                "description": description,
                "tags": ["agent", "text"],
                "examples": ["Create a launch checklist for an AI agent platform"],
            }
        ],
    }
    if token_required:
        card["securitySchemes"] = {BEARER_SCHEME: {"httpAuthSecurityScheme": {"scheme": "Bearer"}}}
        card["securityRequirements"] = [{"schemes": {BEARER_SCHEME: {"list": []}}}]
    return card
