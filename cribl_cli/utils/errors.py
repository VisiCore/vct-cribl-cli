"""Error handling for Cribl CLI."""

from __future__ import annotations

import json
import sys


class CriblApiError(Exception):
    def __init__(self, status: int, message: str, detail: str | None = None) -> None:
        self.status = status
        self.message = message
        self.detail = detail
        super().__init__(message)


class AuthenticationError(Exception):
    pass


class DryRunAbort(Exception):
    pass


def _extract_http_error_detail(err: Exception) -> dict | None:
    """Extract the response body from an httpx.HTTPStatusError."""
    try:
        import httpx
        if isinstance(err, httpx.HTTPStatusError) and err.response is not None:
            try:
                body = err.response.json()
                if not isinstance(body, dict):
                    return {"status": err.response.status_code, "detail": body}
                # Cribl API often nests a JSON string inside "message"
                msg = body.get("message", "")
                if isinstance(msg, str):
                    try:
                        body["message"] = json.loads(msg)
                    except (json.JSONDecodeError, TypeError):
                        pass
                return {"status": err.response.status_code, **body}
            except (json.JSONDecodeError, ValueError):
                text = err.response.text
                if text:
                    return {"status": err.response.status_code, "detail": text}
    except ImportError:
        pass
    return None


# What to try next, by HTTP status. Written for whoever (or whatever) reads the error.
_HTTP_HINTS = {
    401: "The credentials were rejected or have expired. Check the profile in use with `cribl config show`.",
    403: "This API client is not allowed to do that. Check the role of the client id in use.",
    404: "Nothing exists at that path. Check the id and the group (-g; `cribl workers list` lists groups), "
         "or find the right path with `cribl api-spec search <words>`.",
    429: "Rate limited by the API. Wait a little and retry.",
}
_HTTP_5XX_HINT = ("The Cribl API failed on its side; a retry may work. For a path that goes through "
                  "a node (/w/<node>/...) the node may be unreachable.")


def _http_status_line(err: Exception) -> tuple[str, int] | None:
    """("HTTP 404 Not Found: GET <url>", 404) for an HTTP error response, else None."""
    try:
        import httpx
    except ImportError:
        return None
    if not isinstance(err, httpx.HTTPStatusError) or err.response is None:
        return None
    resp = err.response
    try:
        where = f": {err.request.method} {err.request.url}"
    except RuntimeError:  # no request attached to the error
        where = ""
    reason = f" {resp.reason_phrase}" if resp.reason_phrase else ""
    return f"HTTP {resp.status_code}{reason}{where}", resp.status_code


def _is_timeout(err: Exception) -> bool:
    try:
        import httpx
        return isinstance(err, httpx.TimeoutException)
    except ImportError:
        return False


def handle_error(err: Exception) -> None:
    if isinstance(err, DryRunAbort):
        sys.exit(0)

    if isinstance(err, CriblApiError):
        payload = {"error": err.message, "status": err.status}
        if err.detail:
            payload["detail"] = err.detail
    elif isinstance(err, AuthenticationError):
        payload = {"error": str(err), "type": "AuthenticationError"}
    elif _is_timeout(err):
        payload = {
            "error": str(err) or "Request timed out",
            "hint": "The API did not answer in time. Raise the limit with the global "
                    "--timeout option (cribl --timeout 120 ...) or CRIBL_TIMEOUT.",
        }
    elif (http := _http_status_line(err)) is not None:
        line, status = http
        payload = {"error": line, "status": status, **(_extract_http_error_detail(err) or {})}
        # The API's own body often carries "status": "error", which replaces the
        # number above; http_status is always the HTTP status code.
        payload["http_status"] = status
        hint = _HTTP_HINTS.get(status) or (_HTTP_5XX_HINT if status >= 500 else None)
        if hint:
            payload.setdefault("hint", hint)
    else:
        payload = {"error": str(err)}

    sys.stderr.write(json.dumps(payload, indent=2) + "\n")
    sys.exit(1)
