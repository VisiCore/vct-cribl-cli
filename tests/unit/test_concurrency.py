"""map_concurrent: per-item errors, group fan-out width, and one retry of transient failures."""
from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock

import httpx
import pytest

from cribl_cli.utils.concurrency import GROUP_WORKERS, is_transient, map_concurrent, retry_once
from cribl_cli.utils.errors import DryRunAbort

_REQ = httpx.Request("GET", "https://cribl.example.com/api/v1/m/g/system/inputs")


def _status_error(code: int) -> httpx.HTTPStatusError:
    return httpx.HTTPStatusError("boom", request=_REQ, response=httpx.Response(code, request=_REQ))


@pytest.mark.parametrize("exc,expected", [
    (_status_error(500), True), (_status_error(503), True), (_status_error(429), True),
    (_status_error(404), False), (_status_error(401), False),
    (httpx.ReadTimeout("slow", request=_REQ), True),
    (httpx.ConnectError("refused", request=_REQ), True),
    (httpx.RemoteProtocolError("Server disconnected without sending a response.", request=_REQ), True),
    (DryRunAbort(), False), (ValueError("bug"), False),
])
def test_what_counts_as_transient(exc, expected):
    assert is_transient(exc) is expected


def test_group_fan_out_is_four_wide():
    assert GROUP_WORKERS == 4
    active, peak, lock = 0, 0, threading.Lock()

    def work(_i):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.02)
        with lock:
            active -= 1

    map_concurrent(work, range(20), GROUP_WORKERS)
    assert peak <= 4


@pytest.mark.parametrize("first_failure", [
    _status_error(500), _status_error(429), httpx.ReadTimeout("slow", request=_REQ),
    httpx.RemoteProtocolError("Server disconnected", request=_REQ),
])
def test_a_transient_failure_is_retried_once_and_recovers(first_failure):
    calls: dict[str, int] = {}

    def read(item):
        calls[item] = calls.get(item, 0) + 1
        if item == "flaky" and calls[item] == 1:
            raise first_failure
        return f"ok-{item}"

    results = map_concurrent(read, ["a", "flaky", "b"], GROUP_WORKERS, retry_transient=True)
    assert results == [("a", "ok-a", None), ("flaky", "ok-flaky", None), ("b", "ok-b", None)]
    assert calls == {"a": 1, "flaky": 2, "b": 1}


def test_a_failure_that_persists_is_reported_after_one_retry():
    calls = []

    def read(item):
        calls.append(item)
        raise _status_error(503)

    [(item, result, err)] = map_concurrent(read, ["g"], retry_transient=True)
    assert item == "g" and result is None and isinstance(err, httpx.HTTPStatusError)
    assert calls == ["g", "g"]


@pytest.mark.parametrize("exc", [_status_error(404), ValueError("bug"), DryRunAbort()])
def test_a_lasting_failure_is_not_retried(exc):
    fn = MagicMock(side_effect=exc)
    [(_item, _result, err)] = map_concurrent(fn, ["g"], retry_transient=True)
    assert err is exc and fn.call_count == 1


def test_without_retry_nothing_is_tried_twice():
    fn = MagicMock(side_effect=_status_error(500))
    map_concurrent(fn, ["g"])
    assert fn.call_count == 1


def test_retry_once():
    fn = MagicMock(side_effect=[httpx.ReadTimeout("slow", request=_REQ), "ok"])
    assert retry_once(fn) == "ok" and fn.call_count == 2
    fn = MagicMock(side_effect=_status_error(404))
    with pytest.raises(httpx.HTTPStatusError):
        retry_once(fn)
    assert fn.call_count == 1
    fn = MagicMock(side_effect=[_status_error(502), _status_error(502)])
    with pytest.raises(httpx.HTTPStatusError):
        retry_once(fn)
    assert fn.call_count == 2
