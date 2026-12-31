"""Small stdlib JSON HTTP helper for provider adapters."""

from __future__ import annotations

import json
from http.client import HTTPException, InvalidURL
from typing import IO, Any
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class _NoRedirect(HTTPRedirectHandler):
    """Refuse redirects: urllib would send the ``Authorization`` header, with the API key, to the new host."""

    def redirect_request(
        self, req: Request, fp: IO[bytes], code: int, msg: str, headers: Any, newurl: str
    ) -> Request | None:
        """Return ``None`` so urllib raises ``HTTPError`` for the 3xx answer."""

        return None


def post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout_seconds: float,
) -> dict[str, Any]:
    """POST JSON and decode the JSON response.

    Redirects are not followed, so credentials in ``headers`` only ever reach ``url``.

    Args:
        url: Target ``http`` or ``https`` URL.
        payload: JSON-serializable request payload.
        headers: HTTP headers.
        timeout_seconds: Request timeout budget.

    Returns:
        Decoded JSON object.

    Raises:
        ValueError: If ``url`` is not a valid ``http``/``https`` URL or the response is not a JSON object.
        OSError: If the request fails or is answered with a redirect or an error status
            (``urllib.error.HTTPError``), or the connection breaks before a whole HTTP answer arrived.
    """

    if urlsplit(url).scheme not in ("http", "https"):
        raise ValueError("the provider URL must start with http:// or https://")
    request = Request(
        url=url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"content-type": "application/json", **headers},
        method="POST",
    )
    try:
        with build_opener(_NoRedirect()).open(request, timeout=timeout_seconds) as response:
            body = response.read()
    except InvalidURL:
        # Its message repeats the URL, which can hold a key.
        raise ValueError("the provider URL has a character or a port that is not allowed") from None
    except HTTPException as error:
        if isinstance(error, OSError):
            raise
        raise ConnectionError(f"the provider closed the connection early ({type(error).__name__})") from error
    decoded = json.loads(body.decode("utf-8"))
    if not isinstance(decoded, dict):
        raise ValueError("provider returned non-object JSON")
    return decoded
