"""Tests for the health report command."""
from __future__ import annotations

import json
import time
from unittest.mock import MagicMock, patch

import httpx
from click.testing import CliRunner

from cribl_cli.cli import cli


def _now_ms():
    return int(time.time() * 1000)


def _mock_response(json_data, status_code=200):
    resp = MagicMock(spec=httpx.Response)
    resp.json.return_value = json_data
    resp.status_code = status_code
    resp.raise_for_status.return_value = None
    return resp


# Shared fixtures
_GROUPS = {
    "items": [
        {"id": "default", "type": "stream"},
        {"id": "default_search", "type": "search"},
    ]
}

_WORKERS_EDGE = {
    "items": [
        {
            "id": "node-1",
            "group": "default",
            "status": "healthy",
            "disconnected": False,
            "lastMsgTime": _now_ms(),
            "info": {
                "hostname": "node1.example.com",
                "cpus": 4,
                "totalmem": 8000000000,
                "freemem": 5000000000,
                "totalDiskSpace": 50000000000,
                "freeDiskSpace": 30000000000,
                "platform": "linux",
                "cribl": {"version": "4.17.0", "distMode": "managed-edge"},
            },
        },
    ]
}

_WORKERS_ALL = {"items": _WORKERS_EDGE["items"]}

_HEALTHY_INPUTS = {"items": [{"id": "src1", "type": "syslog", "status": {"health": "Green"}}]}
_HEALTHY_OUTPUTS = {"items": [{"id": "dst1", "type": "splunk_hec", "status": {"health": "Green"}}]}
_UNHEALTHY_INPUTS = {
    "items": [
        {"id": "bad_src", "type": "http", "status": {"health": "Red", "message": "port conflict", "metrics": {}}},
        {"id": "ok_src", "type": "syslog", "status": {"health": "Green"}},
    ]
}

_WORKER_LOGS = {"items": [{"id": "cribl.log"}, {"id": "worker/0/cribl.log"}]}
_LOG_SEARCH = {"items": [{"events": [
    {"level": "error", "channel": "input:test", "time": "2026-03-23T10:00:00Z", "message": "connection error"},
]}]}
_LOG_SEARCH_EMPTY = {"items": []}


def _build_mock_client(inputs=None, outputs=None, logs=None, log_search=None,
                       workers_edge=None, workers_all=None, groups=None):
    """Build a mock client that returns different data based on URL."""
    client = MagicMock()
    inputs = inputs or _HEALTHY_INPUTS
    outputs = outputs or _HEALTHY_OUTPUTS
    logs = logs or _WORKER_LOGS
    log_search = log_search or _LOG_SEARCH_EMPTY
    workers_edge = workers_edge or _WORKERS_EDGE
    workers_all = workers_all or _WORKERS_ALL
    groups = groups or _GROUPS

    def fake_get(url, **kwargs):
        params = kwargs.get("params", {})
        if url == "/api/v1/master/groups":
            return _mock_response(groups)
        if url == "/api/v1/master/workers":
            if params.get("product") == "edge":
                return _mock_response(workers_edge)
            return _mock_response(workers_all)
        if "system/inputs" in url:
            return _mock_response(inputs)
        if "system/outputs" in url:
            return _mock_response(outputs)
        if "system/logs/" in url:
            return _mock_response(log_search)
        if "system/logs" in url:
            return _mock_response(logs)
        return _mock_response({})

    client.get = MagicMock(side_effect=fake_get)
    return client


@patch("cribl_cli.commands.health.get_client")
def test_report_all_healthy(mock_get_client):
    """All healthy — no alerts, clean output."""
    mock_get_client.return_value = _build_mock_client()
    runner = CliRunner()
    result = runner.invoke(cli, ["health", "report", "--skip-errors"], catch_exceptions=False)
    assert result.exit_code == 0
    assert "0 alert(s)" in result.output
    assert "All sources and destinations are healthy" in result.output


@patch("cribl_cli.commands.health.get_client")
def test_report_json_output(mock_get_client):
    """--json produces valid JSON with expected keys."""
    mock_get_client.return_value = _build_mock_client()
    runner = CliRunner()
    result = runner.invoke(cli, ["health", "report", "--json", "--skip-errors"], catch_exceptions=False)
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert "timestamp" in data
    assert "summary" in data
    assert "nodes" in data
    assert "capacity_alerts" in data
    assert "version_summary" in data
    assert "unhealthy_io" in data
    assert data["summary"]["total_nodes"] == 1
    assert data["summary"]["healthy_nodes"] == 1


@patch("cribl_cli.commands.health.get_client")
def test_report_capacity_alerts_disk(mock_get_client):
    """Nodes with disk >=80% produce alerts."""
    workers = {
        "items": [{
            "id": "node-full",
            "group": "default",
            "status": "healthy",
            "disconnected": False,
            "lastMsgTime": _now_ms(),
            "info": {
                "hostname": "full-disk-node",
                "cpus": 2,
                "totalmem": 8000000000,
                "freemem": 6000000000,
                "totalDiskSpace": 20000000000,
                "freeDiskSpace": 2000000000,  # 90% used
                "platform": "linux",
                "cribl": {"version": "4.17.0"},
            },
        }],
    }
    mock_get_client.return_value = _build_mock_client(
        workers_edge=workers, workers_all=workers
    )
    runner = CliRunner()
    result = runner.invoke(cli, ["health", "report", "--json", "--skip-errors"], catch_exceptions=False)
    data = json.loads(result.output)
    assert data["summary"]["capacity_alerts"] >= 1
    disk_alerts = [a for a in data["capacity_alerts"] if a["alert"] == "disk"]
    assert len(disk_alerts) == 1
    assert disk_alerts[0]["severity"] == "CRITICAL"


@patch("cribl_cli.commands.health.get_client")
def test_report_version_mismatch(mock_get_client):
    """Nodes on different versions are flagged."""
    workers = {
        "items": [
            {
                "id": "node-new", "group": "default", "status": "healthy",
                "disconnected": False, "lastMsgTime": 1774288000000,
                "info": {
                    "hostname": "new-node", "cpus": 4,
                    "totalmem": 8000000000, "freemem": 5000000000,
                    "totalDiskSpace": 50000000000, "freeDiskSpace": 30000000000,
                    "platform": "linux", "cribl": {"version": "4.17.0"},
                },
            },
            {
                "id": "node-old", "group": "default", "status": "healthy",
                "disconnected": False, "lastMsgTime": 1774288000000,
                "info": {
                    "hostname": "old-node", "cpus": 4,
                    "totalmem": 8000000000, "freemem": 5000000000,
                    "totalDiskSpace": 50000000000, "freeDiskSpace": 30000000000,
                    "platform": "linux", "cribl": {"version": "4.16.1"},
                },
            },
        ]
    }
    mock_get_client.return_value = _build_mock_client(
        workers_edge=workers, workers_all=workers
    )
    runner = CliRunner()
    result = runner.invoke(cli, ["health", "report", "--json", "--skip-errors"], catch_exceptions=False)
    data = json.loads(result.output)
    assert data["summary"]["version_mismatch"] is True
    assert data["version_summary"]["latest"] == "4.17.0"
    assert len(data["version_summary"]["nodes_needing_upgrade"]) == 1
    assert data["version_summary"]["nodes_needing_upgrade"][0]["hostname"] == "old-node"


@patch("cribl_cli.commands.health.get_client")
def test_report_unhealthy_sources(mock_get_client):
    """Red sources appear in the report."""
    mock_get_client.return_value = _build_mock_client(inputs=_UNHEALTHY_INPUTS)
    runner = CliRunner()
    result = runner.invoke(cli, ["health", "report", "--json", "--skip-errors"], catch_exceptions=False)
    data = json.loads(result.output)
    assert data["summary"]["unhealthy_sources"] == 1
    assert data["unhealthy_io"][0]["id"] == "bad_src"
    assert data["unhealthy_io"][0]["health"] == "Red"


@patch("cribl_cli.commands.health.get_client")
def test_report_skip_errors(mock_get_client):
    """--skip-errors omits errors from output and skips log API calls."""
    client = _build_mock_client()
    mock_get_client.return_value = client
    runner = CliRunner()
    result = runner.invoke(cli, ["health", "report", "--json", "--skip-errors"], catch_exceptions=False)
    data = json.loads(result.output)
    assert "errors" not in data

    # Verify no log scanning calls were made
    for call in client.get.call_args_list:
        url = call[0][0] if call[0] else ""
        assert "system/logs" not in url


@patch("cribl_cli.commands.health.get_client")
def test_report_with_errors(mock_get_client):
    """Without --skip-errors, errors are included."""
    mock_get_client.return_value = _build_mock_client(log_search=_LOG_SEARCH)
    runner = CliRunner()
    result = runner.invoke(cli, ["health", "report", "--json"], catch_exceptions=False)
    data = json.loads(result.output)
    assert "errors" in data
    assert len(data["errors"]) >= 1
    assert data["errors"][0]["message"] == "connection error"


@patch("cribl_cli.commands.health.get_client")
def test_report_group_filter(mock_get_client):
    """--group scopes to a specific group."""
    mock_get_client.return_value = _build_mock_client()
    runner = CliRunner()
    result = runner.invoke(
        cli, ["health", "report", "--json", "--skip-errors", "-g", "default"],
        catch_exceptions=False,
    )
    data = json.loads(result.output)
    assert data["summary"]["total_groups"] == 1
    for node in data["nodes"]:
        assert node["group"] == "default"


@patch("cribl_cli.commands.health.get_client")
def test_report_text_output(mock_get_client):
    """Default text output contains expected sections."""
    mock_get_client.return_value = _build_mock_client()
    runner = CliRunner()
    result = runner.invoke(cli, ["health", "report", "--skip-errors"], catch_exceptions=False)
    assert result.exit_code == 0
    assert "Cribl Health Report" in result.output
    assert "Node Health" in result.output
    assert "Capacity Alerts" in result.output
    assert "Version Summary" in result.output
    assert "Unhealthy Sources & Destinations" in result.output


@patch("cribl_cli.commands.health.get_client")
def test_report_disconnected_node(mock_get_client):
    """Disconnected node appears in capacity alerts."""
    workers = {
        "items": [{
            "id": "node-dead", "group": "default", "status": "unhealthy",
            "disconnected": True, "lastMsgTime": 1774200000000,
            "info": {
                "hostname": "dead-node", "cpus": 2,
                "totalmem": 4000000000, "freemem": 3000000000,
                "totalDiskSpace": 20000000000, "freeDiskSpace": 15000000000,
                "platform": "linux", "cribl": {"version": "4.17.0"},
            },
        }],
    }
    mock_get_client.return_value = _build_mock_client(
        workers_edge=workers, workers_all=workers
    )
    runner = CliRunner()
    result = runner.invoke(cli, ["health", "report", "--json", "--skip-errors"], catch_exceptions=False)
    data = json.loads(result.output)
    assert data["summary"]["healthy_nodes"] == 0
    disconnect_alerts = [a for a in data["capacity_alerts"] if a["alert"] == "disconnected"]
    assert len(disconnect_alerts) == 1
    assert disconnect_alerts[0]["severity"] == "CRITICAL"


# ---------------------------------------------------------------------------
# health cpu tests
# ---------------------------------------------------------------------------

_METRICS_SPIKE = {
    "results": {
        "metrics": [
            {
                "_time": [{"val": 1774288000}],
                "system.cpu_perc": [{"val": 92.5}],
                "system.free_mem": [{"val": 2000000000}],
                "system.total_mem": [{"val": 8000000000}],
                "system.disk_used": [{"val": 20000000000}],
                "system.total_disk": [{"val": 50000000000}],
                "system.load_avg": [{"val": 3.2}],
            },
            {
                "_time": [{"val": 1774288300}],
                "system.cpu_perc": [{"val": 45.0}],
                "system.free_mem": [{"val": 4000000000}],
                "system.total_mem": [{"val": 8000000000}],
                "system.disk_used": [{"val": 20000000000}],
                "system.total_disk": [{"val": 50000000000}],
                "system.load_avg": [{"val": 1.5}],
            },
        ]
    }
}

_METRICS_NORMAL = {
    "results": {
        "metrics": [
            {
                "_time": [{"val": 1774288000}],
                "system.cpu_perc": [{"val": 25.0}],
                "system.free_mem": [{"val": 6000000000}],
                "system.total_mem": [{"val": 8000000000}],
                "system.disk_used": [{"val": 10000000000}],
                "system.total_disk": [{"val": 50000000000}],
                "system.load_avg": [{"val": 0.5}],
            },
        ]
    }
}


def _build_cpu_mock_client(metrics_data=None):
    """Build a mock client for health cpu tests."""
    client = MagicMock()
    metrics_data = metrics_data or _METRICS_NORMAL

    def fake_get(url, **kwargs):
        params = kwargs.get("params", {})
        if url == "/api/v1/master/workers":
            if params.get("product") == "edge":
                return _mock_response(_WORKERS_EDGE)
            return _mock_response(_WORKERS_ALL)
        if "system/metrics" in url:
            return _mock_response(metrics_data)
        return _mock_response({})

    client.get = MagicMock(side_effect=fake_get)
    return client


@patch("cribl_cli.commands.health.get_client")
def test_cpu_no_spikes(mock_get_client):
    """Normal CPU — no spikes flagged."""
    mock_get_client.return_value = _build_cpu_mock_client(_METRICS_NORMAL)
    runner = CliRunner()
    result = runner.invoke(cli, ["health", "cpu"], catch_exceptions=False)
    assert result.exit_code == 0
    assert "No nodes exceeded" in result.output


@patch("cribl_cli.commands.health.get_client")
def test_cpu_with_spike(mock_get_client):
    """Node spiking above threshold is flagged."""
    mock_get_client.return_value = _build_cpu_mock_client(_METRICS_SPIKE)
    runner = CliRunner()
    result = runner.invoke(cli, ["health", "cpu", "--threshold", "80"], catch_exceptions=False)
    assert result.exit_code == 0
    assert "1 node(s) spiking" in result.output
    assert "node1.example.com" in result.output


@patch("cribl_cli.commands.health.get_client")
def test_cpu_json_output(mock_get_client):
    """--json produces valid JSON with expected fields."""
    mock_get_client.return_value = _build_cpu_mock_client(_METRICS_SPIKE)
    runner = CliRunner()
    result = runner.invoke(cli, ["health", "cpu", "--json"], catch_exceptions=False)
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert len(data) == 1
    assert data[0]["hostname"] == "node1.example.com"
    assert data[0]["status"] == "spike"
    assert data[0]["max_cpu"] == 92.5
    assert data[0]["spikes"] == 1


@patch("cribl_cli.commands.health.get_client")
def test_cpu_custom_threshold(mock_get_client):
    """Low threshold flags even moderate CPU."""
    mock_get_client.return_value = _build_cpu_mock_client(_METRICS_NORMAL)
    runner = CliRunner()
    result = runner.invoke(cli, ["health", "cpu", "--threshold", "20"], catch_exceptions=False)
    assert result.exit_code == 0
    assert "1 node(s) spiking" in result.output


# ---------------------------------------------------------------------------
# Group counts / config status / IO summary regressions
# ---------------------------------------------------------------------------

_MIXED_GROUPS = {"items": [
    {"id": "default", "type": "stream"},
    {"id": "idle_stream", "type": "stream"},
    {"id": "default_fleet", "type": "edge", "isFleet": True},
    {"id": "default_search", "type": "search"},
    {"id": "default_outpost", "type": "outpost"},
]}


@patch("cribl_cli.commands.health.get_client")
def test_report_group_counts_add_up(mock_get_client):
    """active + inactive + ignored == total; default_fleet is a real (inactive) fleet."""
    mock_get_client.return_value = _build_mock_client(groups=_MIXED_GROUPS)
    result = CliRunner().invoke(cli, ["health", "report", "--json", "--skip-errors"], catch_exceptions=False)
    s = json.loads(result.output)["summary"]
    assert s["total_groups"] == 5
    assert s["active_groups"] == 1
    assert s["inactive_groups"] == 2  # idle_stream + default_fleet
    assert s["ignored_groups"] == 2  # idle search + outpost
    assert s["active_groups"] + s["inactive_groups"] + s["ignored_groups"] == s["total_groups"]


@patch("cribl_cli.commands.health.get_client")
def test_report_text_shows_group_breakdown(mock_get_client):
    mock_get_client.return_value = _build_mock_client(groups=_MIXED_GROUPS)
    result = CliRunner().invoke(cli, ["health", "report", "--skip-errors"], catch_exceptions=False)
    assert "5 groups (1 active, 2 inactive, 2 search/outpost without nodes)" in result.output


def _with_version_status(client, by_group: dict, failing: tuple[str, ...] = ()):
    """Wrap a mock client so /m/<group>/version/status answers per group."""
    inner = client.get.side_effect

    def fake_get(url, **kwargs):
        if url.endswith("/version/status"):
            gid = url.split("/m/")[1].split("/")[0]
            if gid in failing:
                raise httpx.ConnectTimeout("timed out")
            return _mock_response({"items": [by_group.get(gid, {})]})
        return inner(url, **kwargs)

    client.get = MagicMock(side_effect=fake_get)
    return client


@patch("cribl_cli.commands.health.get_client")
def test_report_config_status_covers_groups_without_nodes(mock_get_client):
    """Uncommitted config is reported for idle groups, fleets, search and outpost too."""
    pending = {"modified": ["a.yml"], "not_added": ["b.yml", "c.yml"], "deleted": []}
    client = _with_version_status(
        _build_mock_client(groups=_MIXED_GROUPS),
        {gid["id"]: pending for gid in _MIXED_GROUPS["items"]},
    )
    mock_get_client.return_value = client
    result = CliRunner().invoke(cli, ["health", "report", "--json", "--skip-errors"], catch_exceptions=False)
    status = json.loads(result.output)["config_status"]
    assert [c["group"] for c in status] == [g["id"] for g in _MIXED_GROUPS["items"]]
    assert all(c["total_uncommitted"] == 3 for c in status)


@patch("cribl_cli.commands.health.get_client")
def test_report_config_status_lists_failures_and_text_section(mock_get_client):
    pending = {"modified": ["a.yml"]}
    client = _with_version_status(
        _build_mock_client(groups=_MIXED_GROUPS), {"default": pending}, failing=("idle_stream",)
    )
    mock_get_client.return_value = client
    result = CliRunner().invoke(cli, ["health", "report", "--skip-errors"], catch_exceptions=False)
    assert "--- Uncommitted Config" in result.output
    assert "[default] 1 file(s): 1 modified" in result.output
    assert "[idle_stream] could not read version status: timed out" in result.output


@patch("cribl_cli.commands.health.get_client")
def test_report_io_summary_counts_default_destination_as_healthy(mock_get_client):
    """The 'Default' destination has no status of its own; io_summary treats it as Green like check does."""
    outputs = {"items": [
        {"id": "default", "type": "default", "status": {}},
        {"id": "dst1", "type": "splunk_hec", "status": {"health": "Green"}},
        {"id": "bad", "type": "splunk", "status": {"health": "Red"}},
    ]}
    mock_get_client.return_value = _build_mock_client(outputs=outputs)
    result = CliRunner().invoke(cli, ["health", "report", "--json", "--skip-errors"], catch_exceptions=False)
    dests = json.loads(result.output)["io_summary"]["default"]["destinations"]
    assert dests["active"] == 3
    assert dests["green"] == 2
    assert dests["red"] == 1


@patch("cribl_cli.commands.health.get_client")
def test_cpu_json_with_no_nodes_emits_empty_list(mock_get_client):
    """--json must stay parseable when there are no nodes."""
    empty = {"items": []}
    mock_get_client.return_value = _build_mock_client(workers_edge=empty, workers_all=empty)
    result = CliRunner().invoke(cli, ["health", "cpu", "--json"], catch_exceptions=False)
    assert result.exit_code == 0
    assert json.loads(result.output) == []


@patch("cribl_cli.commands.health.get_client")
def test_cpu_text_with_no_nodes_says_so(mock_get_client):
    empty = {"items": []}
    mock_get_client.return_value = _build_mock_client(workers_edge=empty, workers_all=empty)
    result = CliRunner().invoke(cli, ["health", "cpu"], catch_exceptions=False)
    assert "No nodes found." in result.output


def _metric_point(epoch, cpu):
    return {
        "_time": [{"val": epoch}],
        "system.cpu_perc": [{"val": cpu}],
        "system.free_mem": [{"val": 6000000000}],
        "system.total_mem": [{"val": 8000000000}],
        "system.disk_used": [{"val": 10000000000}],
        "system.total_disk": [{"val": 50000000000}],
        "system.load_avg": [{"val": 0.5}],
    }


@patch("cribl_cli.commands.health.get_client")
def test_cpu_partial_window_is_stated_in_header_and_top_notice(mock_get_client):
    """A 24h request answered with minutes of data must not be headlined as 24h."""
    points = {"results": {"metrics": [_metric_point(1774288000 + i * 60, 10.0) for i in range(10)]}}
    mock_get_client.return_value = _build_cpu_mock_client(points)
    result = CliRunner().invoke(cli, ["health", "cpu"], catch_exceptions=False)
    lines = result.output.splitlines()
    assert lines[0] == "CPU Report — requested last 24h, data covers only 10m | threshold: 80%"
    assert any("PARTIAL WINDOW" in line for line in lines[:6])  # notice sits at the top
    assert "No nodes exceeded 80% CPU in the 10m of data returned." in result.output
    assert "in the last 24h" not in result.output


@patch("cribl_cli.commands.health.get_client")
def test_cpu_full_window_keeps_plain_header(mock_get_client):
    points = {"results": {"metrics": [_metric_point(1774288000 + i * 3600, 10.0) for i in range(25)]}}
    mock_get_client.return_value = _build_cpu_mock_client(points)
    result = CliRunner().invoke(cli, ["health", "cpu"], catch_exceptions=False)
    assert result.output.splitlines()[0] == "CPU Report — last 24h | threshold: 80%"
    assert "PARTIAL WINDOW" not in result.output
    assert "No nodes exceeded 80% CPU in the last 24h." in result.output
