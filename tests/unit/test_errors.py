"""Tests for error classes and handle_error behaviour."""

from __future__ import annotations

import json

import pytest

from cribl_cli.utils.errors import CriblApiError, DryRunAbort, handle_error


def test_cribl_api_error_attributes():
    """CriblApiError stores status, message, and optional detail."""
    err = CriblApiError(status=404, message="Not found", detail="resource xyz missing")

    assert err.status == 404
    assert err.message == "Not found"
    assert err.detail == "resource xyz missing"
    assert str(err) == "Not found"


def test_cribl_api_error_no_detail():
    """CriblApiError works with detail=None (default)."""
    err = CriblApiError(status=500, message="Internal error")

    assert err.detail is None


def test_handle_error_api_error_exits_1(capsys):
    """handle_error with CriblApiError writes JSON to stderr and exits 1."""
    err = CriblApiError(status=403, message="Forbidden", detail="insufficient scope")

    with pytest.raises(SystemExit) as exc_info:
        handle_error(err)

    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    payload = json.loads(captured.err)
    assert payload["error"] == "Forbidden"
    assert payload["status"] == 403
    assert payload["detail"] == "insufficient scope"


def test_handle_error_dry_run_exits_0():
    """handle_error with DryRunAbort exits 0 (success)."""
    err = DryRunAbort()

    with pytest.raises(SystemExit) as exc_info:
        handle_error(err)

    assert exc_info.value.code == 0


def test_handle_error_generic_error(capsys):
    """handle_error with a generic Exception writes error JSON and exits 1."""
    err = RuntimeError("something went wrong")

    with pytest.raises(SystemExit) as exc_info:
        handle_error(err)

    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    payload = json.loads(captured.err)
    assert payload["error"] == "something went wrong"
    assert "status" not in payload


def test_handle_error_http_error_is_one_line_with_a_hint(capsys):
    """An HTTP error names the request and says what to try, without httpx's boilerplate."""
    import httpx

    request = httpx.Request("GET", "https://cribl.example.com/api/v1/m/nope/system/inputs")
    response = httpx.Response(404, json={"status": "error", "message": "Group nope not found"}, request=request)

    with pytest.raises(SystemExit) as exc_info:
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as err:
            handle_error(err)

    assert exc_info.value.code == 1
    payload = json.loads(capsys.readouterr().err)
    assert payload["error"] == "HTTP 404 Not Found: GET https://cribl.example.com/api/v1/m/nope/system/inputs"
    assert payload["message"] == "Group nope not found"  # the API's own explanation is kept
    assert payload["http_status"] == 404 and payload["status"] == "error"  # the body's own "status" wins
    assert "api-spec search" in payload["hint"] and "-g" in payload["hint"]
    assert "mozilla" not in json.dumps(payload)


def test_handle_error_http_error_without_a_body(capsys):
    import httpx

    request = httpx.Request("POST", "https://cribl.example.com/api/v1/x")
    err = httpx.HTTPStatusError("boom", request=request, response=httpx.Response(502, request=request))

    with pytest.raises(SystemExit):
        handle_error(err)

    payload = json.loads(capsys.readouterr().err)
    assert payload["status"] == payload["http_status"] == 502
    assert payload["error"].startswith("HTTP 502 Bad Gateway: POST ")
    assert "retry" in payload["hint"]
