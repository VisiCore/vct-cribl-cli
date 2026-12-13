"""Run per-node and per-group API calls concurrently."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Iterable

import httpx

# Enough to cover a typical fleet in one pass without hammering the leader.
DEFAULT_WORKERS = 8
# Per-group list reads all land on the leader, which rate-limits (429) and
# times out when asked for many groups' lists at once: fewer at a time.
GROUP_WORKERS = 4


def is_transient(exc: BaseException) -> bool:
    """True for a failure that may well not happen again: a timeout, a dropped
    connection, a 5xx or a 429. Not for a 4xx, a dry-run stop or a bug."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code if exc.response is not None else 0
        return status >= 500 or status == 429
    return isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError))


def map_concurrent(
    fn: Callable[[Any], Any],
    items: Iterable[Any],
    max_workers: int = DEFAULT_WORKERS,
    *,
    retry_transient: bool = False,
) -> list[tuple[Any, Any, Exception | None]]:
    """Call ``fn(item)`` for every item on a thread pool.

    Returns ``(item, result, error)`` tuples in the same order as *items*.
    A failing call never aborts the others: its exception is returned in the
    tuple (with ``result`` None) so the caller can report it per item.
    The shared ``httpx.Client`` is thread-safe, so *fn* may use it directly.

    With *retry_transient*, an item whose call failed with a transient error
    (:func:`is_transient`) is tried once more after the first pass, so one
    slow or refused answer does not leave it reported as unreadable.
    """
    items = list(items)
    if not items:
        return []

    def _call(item: Any) -> tuple[Any, Any, Exception | None]:
        try:
            return item, fn(item), None
        except Exception as exc:  # noqa: BLE001 — reported per item by the caller
            return item, None, exc

    workers = max(1, min(max_workers, len(items)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(_call, items))
        if retry_transient:
            again = [i for i, (_item, _res, err) in enumerate(results) if err is not None and is_transient(err)]
            if again:
                for i, retried in zip(again, pool.map(_call, [items[i] for i in again]), strict=True):
                    results[i] = retried
    return results


def retry_once(fn: Callable[[], Any]) -> Any:
    """``fn()``, called a second time if the first call fails transiently."""
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 — re-raised unless it is worth one more try
        if not is_transient(exc):
            raise
    return fn()
