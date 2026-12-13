"""HTTP client with auth interceptor, retry logic, and dry-run support."""

from __future__ import annotations

import json
import math
import random
import sys
import time
from typing import Any, Callable

import httpx

from cribl_cli.auth.oauth import get_access_token
from cribl_cli.config.types import CriblConfig
from cribl_cli.utils.errors import DryRunAbort

_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "PUT", "DELETE", "OPTIONS"})
_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# POSTs that only read: sent under --dry-run like any GET.
_READ_ONLY_POST_PATHS = ("/api/v1/system/metrics/query",)
_RETRY_STATUS_CODES = frozenset({502, 503, 504})
_RATE_LIMITED = 429
# The longest a rate-limited request waits before it is tried again. A server
# that asks for more gets its 429 reported instead: better said than a hang.
_RETRY_AFTER_MAX = 10  # seconds
_MAX_RETRIES = 3
DEFAULT_TIMEOUT = 30.0  # seconds per request; override with --timeout / CRIBL_TIMEOUT
_BACKOFF_BASE = 1  # seconds

_client: httpx.Client | None = None
_mgmt_client: httpx.Client | None = None
_config_error: str | None = None


def _is_read(request: httpx.Request) -> bool:
    return request.method in _READ_METHODS or (
        request.method == "POST" and request.url.path in _READ_ONLY_POST_PATHS
    )


def _retry_after(response: httpx.Response) -> float:
    """Seconds a 429 asks to wait (Retry-After in seconds); 0 when absent or unusable."""
    try:
        asked = float(response.headers.get("retry-after", ""))
    except (TypeError, ValueError):
        return 0.0  # no header, or an HTTP date: fall back to the backoff
    if math.isnan(asked) or asked < 0:
        return 0.0
    return asked


def _retry_delay(response: httpx.Response, attempt: int, rand: Callable[[], float] | None = None) -> float:
    """Seconds to wait before trying again.

    Exponential backoff with jitter: between half and one and a half times
    ``_BACKOFF_BASE * 2**attempt``, so requests that failed together (a
    thread pool rate-limited at once) do not all come back at the same moment
    and get limited again. A 429's Retry-After is a floor, spread by up to a
    quarter on top for the same reason. Never more than ``_RETRY_AFTER_MAX``:
    a server that asks for longer gets its answer reported instead of a hang.
    """
    rand = rand or random.random
    delay: float = _BACKOFF_BASE * (2 ** attempt) * (0.5 + rand())
    if response.status_code == _RATE_LIMITED:
        asked = _retry_after(response)
        if asked:
            delay = max(delay, asked * (1 + 0.25 * rand()))
    return min(delay, _RETRY_AFTER_MAX)


class RetryTransport(httpx.BaseTransport):
    """Transport that retries with exponential backoff.

    Idempotent requests are retried on 502/503/504. A 429 (rate limited) is
    retried for idempotent requests and for reads sent as POST (the metric
    query): commands that read many groups or nodes at once would otherwise
    report part of a deployment as unreadable.
    """

    def __init__(self, transport: httpx.BaseTransport) -> None:
        self._transport = transport

    @staticmethod
    def _retryable(request: httpx.Request, response: httpx.Response) -> bool:
        idempotent = request.method in _IDEMPOTENT_METHODS
        if response.status_code == _RATE_LIMITED:
            return idempotent or _is_read(request)
        return idempotent and response.status_code in _RETRY_STATUS_CODES

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        response = self._transport.handle_request(request)
        for attempt in range(_MAX_RETRIES):
            if not self._retryable(request, response):
                return response
            delay = _retry_delay(response, attempt)
            response.close()  # give the connection back before waiting
            time.sleep(delay)
            response = self._transport.handle_request(request)

        return response


class AuthTransport(httpx.BaseTransport):
    """Transport wrapper that injects Bearer token into every request."""

    def __init__(self, transport: httpx.BaseTransport, config: CriblConfig) -> None:
        self._transport = transport
        self._config = config

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        token = get_access_token(self._config)
        request.headers["Authorization"] = f"Bearer {token}"
        return self._transport.handle_request(request)


class DryRunTransport(httpx.BaseTransport):
    """Transport that stops at the first request that would change something.

    Read requests (GET/HEAD/OPTIONS) are sent as normal: commands need them to
    resolve the group or fetch the object they are about to merge into, and
    without them a dry run could only ever show that first lookup. The first
    write (POST/PUT/PATCH/DELETE) is logged in full to stderr and aborted, so
    nothing is ever changed.
    """

    def __init__(self, transport: httpx.BaseTransport) -> None:
        self._transport = transport

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if _is_read(request):
            sys.stderr.write(f"dry-run: {request.method} {request.url} (read, sent)\n")
            return self._transport.handle_request(request)

        body: Any = None
        if request.content:
            try:
                body = json.loads(request.content)
            except (json.JSONDecodeError, UnicodeDecodeError):
                body = request.content.decode("utf-8", errors="replace")

        info = {
            "dry_run": True,
            "method": request.method,
            "url": str(request.url),
            "headers": dict(request.headers),
            "body": body,
        }
        sys.stderr.write(json.dumps(info, indent=2) + "\n")
        raise DryRunAbort()


def create_client(
    config: CriblConfig,
    *,
    dry_run: bool = False,
    verbose: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
) -> httpx.Client:
    transport: httpx.BaseTransport = httpx.HTTPTransport(retries=3)
    transport = RetryTransport(transport)
    transport = AuthTransport(transport, config)
    if dry_run:
        transport = DryRunTransport(transport)

    client = httpx.Client(
        base_url=config.base_url,
        transport=transport,
        timeout=timeout,
        event_hooks={
            "request": [_log_request] if verbose else [],
        },
    )
    return client


def create_management_client(
    config: CriblConfig,
    *,
    dry_run: bool = False,
    verbose: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
) -> httpx.Client:
    """Create a client for the Cribl Cloud management plane (api.cribl.cloud)."""
    transport: httpx.BaseTransport = httpx.HTTPTransport(retries=3)
    transport = RetryTransport(transport)
    transport = AuthTransport(transport, config)
    if dry_run:
        transport = DryRunTransport(transport)

    client = httpx.Client(
        base_url="https://api.cribl.cloud",
        transport=transport,
        timeout=timeout,
        event_hooks={
            "request": [_log_request] if verbose else [],
        },
    )
    return client


def _log_request(request: httpx.Request) -> None:
    sys.stderr.write(f">> {request.method} {request.url}\n")


def get_client() -> httpx.Client:
    if _client is None:
        if _config_error:
            raise RuntimeError(_config_error)
        raise RuntimeError("API client not initialized")
    return _client


def set_client(client: httpx.Client) -> None:
    global _client
    _client = client


def get_management_client() -> httpx.Client:
    if _mgmt_client is None:
        if _config_error:
            raise RuntimeError(_config_error)
        raise RuntimeError("Management API client not initialized")
    return _mgmt_client


def set_management_client(client: httpx.Client) -> None:
    global _mgmt_client
    _mgmt_client = client


def set_config_error(msg: str) -> None:
    global _config_error
    _config_error = msg
