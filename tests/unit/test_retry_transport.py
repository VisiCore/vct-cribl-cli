"""Tests for RetryTransport — retries idempotent requests on 502/503/504, and reads on 429."""

from __future__ import annotations

from unittest.mock import MagicMock, call, patch

import httpx
import pytest

from cribl_cli.api.client import RetryTransport


def _mock_response(status_code):
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    return resp


def _make_request(method="GET", url="https://example.com/api"):
    return httpx.Request(method, url)


def test_retry_on_503_then_success():
    """Retries on 503, then returns 200."""
    inner = MagicMock()
    inner.handle_request.side_effect = [
        _mock_response(503),
        _mock_response(200),
    ]
    transport = RetryTransport(inner)
    request = _make_request("GET")

    with patch("cribl_cli.api.client.time.sleep"):
        response = transport.handle_request(request)

    assert response.status_code == 200
    assert inner.handle_request.call_count == 2


def test_no_retry_on_400():
    """400 is returned immediately without retrying."""
    inner = MagicMock()
    inner.handle_request.return_value = _mock_response(400)
    transport = RetryTransport(inner)
    request = _make_request("GET")

    response = transport.handle_request(request)

    assert response.status_code == 400
    assert inner.handle_request.call_count == 1


def test_no_retry_on_post():
    """POST with 503 is not retried (not idempotent)."""
    inner = MagicMock()
    inner.handle_request.return_value = _mock_response(503)
    transport = RetryTransport(inner)
    request = _make_request("POST")

    response = transport.handle_request(request)

    assert response.status_code == 503
    assert inner.handle_request.call_count == 1


def test_max_retries_exhausted():
    """All retry attempts fail — last response returned."""
    inner = MagicMock()
    inner.handle_request.return_value = _mock_response(502)
    transport = RetryTransport(inner)
    request = _make_request("GET")

    with patch("cribl_cli.api.client.time.sleep"):
        response = transport.handle_request(request)

    assert response.status_code == 502
    # 1 initial + 3 retries = 4 total calls
    assert inner.handle_request.call_count == 4


@patch("cribl_cli.api.client.random.random", return_value=0.5)  # jitter factor 1.0
@patch("cribl_cli.api.client.time.sleep")
def test_backoff_timing(mock_sleep, _rand):
    """Verify exponential backoff: sleep(1), sleep(2), sleep(4) at the middle of the jitter."""
    inner = MagicMock()
    inner.handle_request.return_value = _mock_response(504)
    transport = RetryTransport(inner)
    request = _make_request("DELETE")

    transport.handle_request(request)

    assert mock_sleep.call_args_list == [call(1), call(2), call(4)]


def test_retry_on_502_put():
    """PUT is idempotent — 502 is retried."""
    inner = MagicMock()
    inner.handle_request.side_effect = [
        _mock_response(502),
        _mock_response(200),
    ]
    transport = RetryTransport(inner)
    request = _make_request("PUT")

    with patch("cribl_cli.api.client.time.sleep"):
        response = transport.handle_request(request)

    assert response.status_code == 200


def test_no_retry_on_success():
    """200 response is returned immediately."""
    inner = MagicMock()
    inner.handle_request.return_value = _mock_response(200)
    transport = RetryTransport(inner)
    request = _make_request("GET")

    response = transport.handle_request(request)

    assert response.status_code == 200
    assert inner.handle_request.call_count == 1


def _rate_limited(retry_after=None):
    resp = _mock_response(429)
    resp.headers = httpx.Headers({} if retry_after is None else {"Retry-After": retry_after})
    return resp


@patch("cribl_cli.api.client.random.random", return_value=0.5)
@patch("cribl_cli.api.client.time.sleep")
def test_a_rate_limited_read_is_tried_again(mock_sleep, _rand):
    """Reading many groups at once can meet a 429: the read waits and succeeds."""
    inner = MagicMock()
    limited = _rate_limited()
    inner.handle_request.side_effect = [limited, _mock_response(200)]

    response = RetryTransport(inner).handle_request(_make_request("GET"))

    assert response.status_code == 200 and inner.handle_request.call_count == 2
    assert mock_sleep.call_args_list == [call(1)]
    limited.close.assert_called_once()  # the refused response's connection is released


@patch("cribl_cli.api.client.random.random", return_value=0.0)  # no spread on Retry-After
@patch("cribl_cli.api.client.time.sleep")
def test_a_rate_limited_read_waits_as_long_as_it_is_asked_to_within_reason(mock_sleep, _rand):
    inner = MagicMock()
    inner.handle_request.side_effect = [
        _rate_limited("3"), _rate_limited("600"), _rate_limited("Wed, 21 Oct 2026 07:28:00 GMT"), _mock_response(200),
    ]

    response = RetryTransport(inner).handle_request(_make_request("GET"))

    assert response.status_code == 200
    # What was asked for; capped at 10 seconds; a date falls back to the
    # backoff (4 s at attempt 2, halved by the lowest jitter).
    assert mock_sleep.call_args_list == [call(3.0), call(10), call(2.0)]


@patch("cribl_cli.api.client.time.sleep")
def test_a_rate_limit_that_does_not_lift_is_reported(mock_sleep):
    inner = MagicMock()
    inner.handle_request.return_value = _rate_limited()

    response = RetryTransport(inner).handle_request(_make_request("GET"))

    assert response.status_code == 429 and inner.handle_request.call_count == 4


@patch("cribl_cli.api.client.time.sleep")
def test_the_metric_query_is_a_read_and_is_tried_again_when_rate_limited(mock_sleep):
    inner = MagicMock()
    inner.handle_request.side_effect = [_rate_limited(), _mock_response(200)]
    request = _make_request("POST", "https://example.com/api/v1/system/metrics/query")

    assert RetryTransport(inner).handle_request(request).status_code == 200


def test_a_rate_limited_write_is_not_repeated():
    """A POST that creates something is sent once, whatever the answer."""
    inner = MagicMock()
    inner.handle_request.return_value = _rate_limited()
    request = _make_request("POST", "https://example.com/api/v1/m/default/system/inputs")

    assert RetryTransport(inner).handle_request(request).status_code == 429
    assert inner.handle_request.call_count == 1


# ---------------------------------------------------------------------------
# Jitter, and what is never retried
# ---------------------------------------------------------------------------

def test_backoff_is_jittered_within_half_to_one_and_a_half():
    from cribl_cli.api.client import _retry_delay
    resp = _mock_response(503)
    resp.headers = httpx.Headers({})
    for attempt in range(3):
        base = 2 ** attempt
        assert _retry_delay(resp, attempt, rand=lambda: 0.0) == base * 0.5
        assert _retry_delay(resp, attempt, rand=lambda: 0.999999) == pytest.approx(base * 1.5, rel=1e-5)


def test_concurrent_failures_do_not_retry_in_lockstep():
    """Requests that failed together come back spread out, not at one moment."""
    from cribl_cli.api.client import _retry_delay
    resp = _rate_limited("2")
    delays = {round(_retry_delay(resp, 0), 6) for _ in range(50)}
    assert len(delays) > 10
    assert all(2 <= d <= 2.5 for d in delays)  # Retry-After is a floor, spread by up to a quarter


@pytest.mark.parametrize("status", [429, 502, 503, 504])
@pytest.mark.parametrize("method,path", [
    ("POST", "/api/v1/m/default/system/inputs"),
    ("PATCH", "/api/v1/m/default/system/inputs/x"),
])
def test_a_write_that_is_not_idempotent_is_never_retried(method, path, status):
    inner = MagicMock()
    inner.handle_request.return_value = _rate_limited("1") if status == 429 else _mock_response(status)
    request = httpx.Request(method, f"https://cribl.example.com{path}")
    with patch("cribl_cli.api.client.time.sleep") as sleep:
        response = RetryTransport(inner).handle_request(request)
    assert response.status_code == status
    assert inner.handle_request.call_count == 1
    sleep.assert_not_called()
