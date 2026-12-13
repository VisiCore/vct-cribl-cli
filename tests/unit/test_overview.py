"""overview summary: a failed per-group fetch is reported, not silently dropped."""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import httpx
from click.testing import CliRunner

from cribl_cli.cli import cli


def _resp(json_data):
    resp = MagicMock(spec=httpx.Response)
    resp.json.return_value = json_data
    resp.status_code = 200
    resp.raise_for_status.return_value = None
    return resp


_GROUPS = {"items": [
    {"id": "alpha", "type": "stream"},
    {"id": "beta", "type": "stream"},
]}
_INPUTS = {"items": [{"id": "s1", "type": "syslog", "status": {"health": "Red"}}]}
_OUTPUTS = {"items": [{"id": "d1", "type": "splunk", "status": {"health": "Green"}}]}


def _client(fail_for: str | None = None):
    client = MagicMock(spec=httpx.Client)

    def _get(url, **kwargs):
        if url == "/api/v1/master/groups":
            return _resp(_GROUPS)
        if url == "/api/v1/master/workers":
            return _resp({"items": []})
        if fail_for and f"/m/{fail_for}/system/inputs" in url:
            raise httpx.ConnectTimeout("timed out")
        if url.endswith("/system/inputs"):
            return _resp(_INPUTS)
        if url.endswith("/system/outputs"):
            return _resp(_OUTPUTS)
        raise AssertionError(url)

    client.get.side_effect = _get
    return client


def _run(client, *args):
    with patch("cribl_cli.commands.overview.get_client", return_value=client):
        return CliRunner().invoke(cli, ["overview", "summary", *args], catch_exceptions=False)


def test_summary_json_complete_run_is_not_partial():
    result = _run(_client(), "--json")
    data = json.loads(result.stdout)
    assert data["partial"] is False
    assert data["partial_groups"] == []
    assert data["total_sources"] == 2
    assert "Warning" not in result.stderr


def test_summary_json_marks_partial_and_warns_on_stderr():
    result = _run(_client(fail_for="beta"), "--json")
    assert result.exit_code == 0
    data = json.loads(result.stdout)  # stdout stays parseable
    assert data["partial"] is True
    assert data["partial_groups"] == ["beta"]
    assert data["total_sources"] == 1  # beta's sources are not counted
    beta = next(d for d in data["details"] if d["group"] == "beta")
    assert beta["partial"] is True
    assert beta["fetch_errors"] == ["sources: timed out"]
    assert "Warning: group 'beta': could not fetch sources: timed out" in result.stderr
    assert "totals are partial" in result.stderr


def test_summary_text_flags_partial_totals():
    result = _run(_client(fail_for="alpha"), "--text")  # JSON is the default
    assert "PARTIAL: could not fetch sources/destinations for alpha" in result.stdout
    assert "(could not fetch sources: timed out)" in result.stdout


def test_summary_retries_a_transient_failure_once_before_calling_it_partial():
    """A 500 or a timeout on one group's list is tried again; only a second
    failure marks the group partial."""
    client = _client()
    plain = client.get.side_effect
    failed_once: set[str] = set()
    req = httpx.Request("GET", "https://cribl.example.com/x")

    def flaky(url, **kwargs):
        if url.endswith("/system/inputs") and url not in failed_once:
            failed_once.add(url)
            if "alpha" in url:
                raise httpx.HTTPStatusError("500", request=req, response=httpx.Response(500, request=req))
            raise httpx.ReadTimeout("The read operation timed out")
        return plain(url, **kwargs)

    client.get.side_effect = flaky
    data = json.loads(_run(client, "--json").stdout)
    assert data["partial"] is False
    assert data["total_sources"] == 2
    assert len(failed_once) == 2
