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

    def fake_post(url, json=None, **kwargs):
        """The group's health metric: what each fixture item's status says, for groups with nodes."""
        assert url == "/api/v1/system/metrics/query", url
        dim = json["aggs"]["splitBys"][0]
        listed = (inputs if dim == "input" else outputs)["items"]
        live = {n["group"] for n in workers_all["items"] if not n.get("disconnected")}
        return _mock_response({"results": [
            {"__worker_group": g, dim: f"{i['type']}:{i['id']}",
             "health": {"Green": 0, "Yellow": 1, "Red": 2}[i["status"]["health"]]}
            for g in sorted(live) for i in listed
        ]})

    client.get = MagicMock(side_effect=fake_get)
    client.post = MagicMock(side_effect=fake_post)
    return client


@patch("cribl_cli.commands.health.get_client")
def test_report_all_healthy(mock_get_client):
    """All healthy — no alerts, clean output."""
    mock_get_client.return_value = _build_mock_client()
    runner = CliRunner()
    result = runner.invoke(cli, ["health", "report", "--skip-errors", "--text"], catch_exceptions=False)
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
    assert data["io_summary"]["default"]["sources"] == {
        "total": 2, "active": 2, "disabled": 0, "green": 1, "red": 1, "yellow": 0, "no_metrics": 0,
    }


@patch("cribl_cli.commands.health.get_client")
def test_report_includes_failing_collectors(mock_get_client):
    """The report uses the same check as `health check`, collectors included."""
    client = _build_mock_client()
    inner_get, inner_post = client.get.side_effect, client.post.side_effect

    def fake_post(url, json=None, **kwargs):
        resp = inner_post(url, json=json, **kwargs)
        if json["aggs"]["splitBys"][0] == "input":
            rows = resp.json.return_value["results"]
            rows.append({"__worker_group": "default", "input": "collection:nightly", "health": 2})
        return resp

    def fake_get(url, **kwargs):
        if url == "/api/v1/m/default/jobs":
            return _mock_response({"items": [{
                "id": "1.1.scheduled.nightly", "status": {"state": "finished"},
                "args": {"type": "collection", "id": "nightly", "run": {"type": "scheduled"},
                         "collector": {"type": "rest"}},
                "stats": {"tasks": {"count": 1, "failed": 1}},
            }]})
        if url.endswith("/errors"):
            resp = _mock_response(None)
            resp.text = json.dumps({"error": {"name": "HttpError", "message": "401 from the API"}})
            return resp
        return inner_get(url, **kwargs)

    client.get.side_effect, client.post.side_effect = fake_get, fake_post
    mock_get_client.return_value = client
    runner = CliRunner()

    data = json.loads(runner.invoke(cli, ["health", "report", "--json", "--skip-errors"]).output)
    text = runner.invoke(cli, ["health", "report", "--skip-errors", "--text"]).output

    assert data["summary"]["failing_collectors"] == 1
    assert data["unhealthy_io"][0]["kind"] == "collector"
    assert data["unhealthy_io"][0]["message"] == "HttpError: 401 from the API"
    assert "collector nightly (rest)  Red" in text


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
    result = runner.invoke(cli, ["health", "report", "--skip-errors", "--text"], catch_exceptions=False)
    assert result.exit_code == 0
    assert "Cribl Health Report" in result.output
    assert "Node Health" in result.output
    assert "Capacity Alerts" in result.output
    assert "Version Summary" in result.output
    assert "Unhealthy Sources, Destinations & Collectors" in result.output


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

    def fake_post(url, json=None, **kwargs):
        """The group's health metric: what each fixture item's status says, for groups with nodes."""
        assert url == "/api/v1/system/metrics/query", url
        dim = json["aggs"]["splitBys"][0]
        listed = (inputs if dim == "input" else outputs)["items"]
        live = {n["group"] for n in workers_all["items"] if not n.get("disconnected")}
        return _mock_response({"results": [
            {"__worker_group": g, dim: f"{i['type']}:{i['id']}",
             "health": {"Green": 0, "Yellow": 1, "Red": 2}[i["status"]["health"]]}
            for g in sorted(live) for i in listed
        ]})

    client.get = MagicMock(side_effect=fake_get)
    client.post = MagicMock(side_effect=fake_post)
    return client


@patch("cribl_cli.commands.health.get_client")
def test_cpu_no_spikes(mock_get_client):
    """Normal CPU — no spikes flagged."""
    mock_get_client.return_value = _build_cpu_mock_client(_METRICS_NORMAL)
    runner = CliRunner()
    result = runner.invoke(cli, ["health", "cpu", "--text"], catch_exceptions=False)
    assert result.exit_code == 0
    assert "No nodes exceeded" in result.output


@patch("cribl_cli.commands.health.get_client")
def test_cpu_with_spike(mock_get_client):
    """Node spiking above threshold is flagged."""
    mock_get_client.return_value = _build_cpu_mock_client(_METRICS_SPIKE)
    runner = CliRunner()
    result = runner.invoke(cli, ["health", "cpu", "--threshold", "80", "--text"], catch_exceptions=False)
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
    result = runner.invoke(cli, ["health", "cpu", "--threshold", "20", "--text"], catch_exceptions=False)
    assert result.exit_code == 0
    assert "1 node(s) spiking" in result.output


# ---------------------------------------------------------------------------
# Config status: uncommitted, committed but not deployed, nodes behind
# ---------------------------------------------------------------------------


def _config_client(*, deployed, commits, node_version, modified=(), status=None,
                   status_error=None, log_error=None, disconnected=False):
    workers = {"items": [{
        **_WORKERS_EDGE["items"][0],
        "disconnected": disconnected,
        "info": {**_WORKERS_EDGE["items"][0]["info"],
                 "cribl": {"version": "4.17.0", "config": {"version": node_version}}},
    }]}
    groups = {"items": [{"id": "default", "type": "stream", "configVersion": deployed}]}
    client = _build_mock_client(workers_edge=workers, workers_all=workers, groups=groups)
    inner = client.get.side_effect

    def fake_get(url, **kwargs):
        if url == "/api/v1/m/default/version/status":
            if status_error is not None:
                raise status_error
            return _mock_response({"items": [status if status is not None else {"modified": list(modified)}]})
        if url == "/api/v1/m/default/version":
            if log_error is not None:
                raise log_error
            return _mock_response({"items": [{"hash": h} for h in commits]})
        return inner(url, **kwargs)

    client.get.side_effect = fake_get
    return client


@patch("cribl_cli.commands.health.get_client")
def test_report_is_quiet_when_config_is_committed_deployed_and_running(mock_get_client):
    mock_get_client.return_value = _config_client(
        deployed="1b42e427", commits=["1b42e427e0e7aa", "0000000aaaa"], node_version="1b42e427",
    )
    runner = CliRunner()

    data = json.loads(runner.invoke(cli, ["health", "report", "--skip-errors"]).output)
    text = runner.invoke(cli, ["health", "report", "--skip-errors", "--text"]).output

    assert data["config_status"] == []
    assert (data["summary"]["groups_not_deployed"], data["summary"]["nodes_out_of_sync"]) == (0, 0)
    assert "Everything committed and deployed" in text


@patch("cribl_cli.commands.health.get_client")
def test_report_flags_commits_that_were_never_deployed(mock_get_client):
    """The group's newest commit is ahead of the version it deploys: the UI's Deploy badge."""
    mock_get_client.return_value = _config_client(
        deployed="1b42e427", commits=["41f7dbf160e3", "9999999abcde", "1b42e427e0e7"], node_version="1b42e427",
        modified=["groups/default/local/cribl/inputs.yml"],
    )
    runner = CliRunner()

    data = json.loads(runner.invoke(cli, ["health", "report", "--skip-errors"]).output)
    text = runner.invoke(cli, ["health", "report", "--skip-errors", "--text"]).output

    (status,) = data["config_status"]
    assert status["commits_not_deployed"] == 2 and status["total_uncommitted"] == 1
    assert (status["latest_commit"], status["deployed_version"]) == ("41f7dbf1", "1b42e427")
    assert status["nodes_out_of_sync"] == []
    assert data["summary"]["groups_not_deployed"] == 1 and data["summary"]["groups_uncommitted"] == 1
    assert "[default] 1 uncommitted change(s); 2 commit(s) not deployed (latest 41f7dbf1, deployed 1b42e427)" in text


@patch("cribl_cli.commands.health.get_client")
def test_report_flags_a_node_running_an_older_config(mock_get_client):
    mock_get_client.return_value = _config_client(
        deployed="48787ff-45062c643e42", commits=["48787ff41ce8"], node_version="a522319c",
    )
    runner = CliRunner()

    data = json.loads(runner.invoke(cli, ["health", "report", "--skip-errors"]).output)
    text = runner.invoke(cli, ["health", "report", "--skip-errors", "--text"]).output

    (status,) = data["config_status"]
    assert status["commits_not_deployed"] == 0  # "48787ff-..." names the same commit as 48787ff41ce8
    assert status["nodes_out_of_sync"] == [{"hostname": "node1.example.com", "config_version": "a522319c"}]
    assert data["summary"]["nodes_out_of_sync"] == 1
    assert "node1.example.com runs a522319c, the group deploys 48787ff" in text


def test_config_versions_are_compared_by_commit_whatever_their_length():
    from cribl_cli.commands.health import _same_commit, _same_config

    # Finding a deployed version in the commit log: the commit alone, at any length.
    assert _same_commit("1b42e427", "1b42e427e0e7aa") and _same_commit("20afe24", "20afe24d")
    assert _same_commit("9754e5f-4506", "9754e5f3")
    assert not _same_commit("1b42e427", "41f7dbf1")
    assert not _same_commit(None, "41f7dbf1") and not _same_commit("", "")

    # Is a node running what the group deploys: the uncommitted part has to agree too.
    assert _same_config("1b42e427", "1b42e427") and _same_config("20afe24", "20afe24d")
    assert _same_config("9754e5f-4506", "9754e5f-4506")
    # ...at whatever length each side gives it: the leader lists all 40 characters.
    assert _same_config("cbc4c0e-45062c64", "cbc4c0e3-45062c643e42da5bcab5a54eb97c19f7a0aa88f6")
    assert not _same_config("9754e5f", "9754e5f-4506")           # the node lacks the deployed changes
    assert not _same_config("9754e5f-4506", "9754e5f")
    assert not _same_config("9754e5f-4506", "9754e5f-37ed")
    assert not _same_config("1b42e427", "41f7dbf1")


@patch("cribl_cli.commands.health.get_client")
def test_a_node_on_the_bare_commit_is_behind_a_group_that_deployed_uncommitted_changes(mock_get_client):
    mock_get_client.return_value = _config_client(
        deployed="48787ff-45062c643e42", commits=["48787ff41ce8"], node_version="48787ff4",
    )

    data = json.loads(CliRunner().invoke(cli, ["health", "report", "--skip-errors"]).output)

    (status,) = data["config_status"]
    assert status["not_deployed"] is False and status["deployed_version"] == "48787ff-45062c64"
    assert status["nodes_out_of_sync"] == [{"hostname": "node1.example.com", "config_version": "48787ff4"}]


@patch("cribl_cli.commands.health.get_client")
def test_a_group_with_commits_that_was_never_deployed_is_reported(mock_get_client):
    mock_get_client.return_value = _config_client(deployed=None, commits=["41f7dbf160e3"], node_version=None)
    runner = CliRunner()

    data = json.loads(runner.invoke(cli, ["health", "report", "--skip-errors"]).output)
    text = runner.invoke(cli, ["health", "report", "--skip-errors", "--text"]).output

    (status,) = data["config_status"]
    assert status["not_deployed"] is True and status["commits_not_deployed"] is None
    assert status["deployed_version"] is None and data["summary"]["groups_not_deployed"] == 1
    assert "[default] never deployed (latest commit 41f7dbf1)" in text


@patch("cribl_cli.commands.health.get_client")
def test_one_failed_read_does_not_hide_the_rest_of_the_config_status(mock_get_client):
    """Each part is read on its own; what could not be read is unknown, not "nothing pending"."""
    runner = CliRunner()

    # The uncommitted-changes read fails: the node that is behind is still reported.
    mock_get_client.return_value = _config_client(
        deployed="aaaa1111", commits=["aaaa1111"], node_version="bbbb2222", status_error=RuntimeError("boom"),
    )
    (status,) = json.loads(runner.invoke(cli, ["health", "report", "--skip-errors"]).output)["config_status"]
    assert status["nodes_out_of_sync"] == [{"hostname": "node1.example.com", "config_version": "bbbb2222"}]
    assert status["total_uncommitted"] is None and status["errors"] == ["uncommitted changes could not be read: boom"]

    # The commit log fails: "not deployed" is unknown, and the group is not counted as either.
    mock_get_client.return_value = _config_client(
        deployed="aaaa1111", commits=[], node_version="aaaa1111", log_error=RuntimeError("no git"),
    )
    data = json.loads(runner.invoke(cli, ["health", "report", "--skip-errors"]).output)
    (status,) = data["config_status"]
    assert status["not_deployed"] is None and status["commits_not_deployed"] is None
    assert status["errors"] == ["commit log could not be read: no git"]
    assert data["summary"]["groups_not_deployed"] == 0
    assert data["summary"]["groups_config_unknown"] == 1  # ...so the 0 above is not "all deployed"
    text = runner.invoke(cli, ["health", "report", "--skip-errors", "--text"]).output
    assert "[default] commit log could not be read: no git" in text


@patch("cribl_cli.commands.health.get_client")
def test_config_waiting_for_disconnected_nodes_is_still_reported(mock_get_client):
    """Uncommitted and undeployed config belongs to the group, whether or not its
    nodes are connected right now; a node that cannot be asked is not called out of sync."""
    mock_get_client.return_value = _config_client(
        deployed="aaaa1111", commits=["bbbb2222", "aaaa1111"], node_version="0000ffff",
        modified=["inputs.yml"], disconnected=True,
    )

    data = json.loads(CliRunner().invoke(cli, ["health", "report", "--skip-errors"]).output)

    (status,) = data["config_status"]
    assert status["total_uncommitted"] == 1 and status["commits_not_deployed"] == 1
    assert status["nodes_out_of_sync"] == []


@patch("cribl_cli.commands.health.get_client")
def test_a_conflicted_file_counts_as_an_uncommitted_change(mock_get_client):
    mock_get_client.return_value = _config_client(
        deployed="aaaa1111", commits=["aaaa1111"], node_version="aaaa1111", status={"conflicted": ["inputs.yml"]},
    )

    data = json.loads(CliRunner().invoke(cli, ["health", "report", "--skip-errors"]).output)

    (status,) = data["config_status"]
    assert status["conflicted"] == 1 and status["total_uncommitted"] == 1
    assert data["summary"]["groups_uncommitted"] == 1


# ---------------------------------------------------------------------------
# JSON is the default; --text is the report for people
# ---------------------------------------------------------------------------


@patch("cribl_cli.commands.health.get_client")
def test_report_and_cpu_print_json_by_default(mock_get_client):
    mock_get_client.return_value = _build_mock_client()
    runner = CliRunner()

    report = runner.invoke(cli, ["health", "report", "--skip-errors"])
    same = runner.invoke(cli, ["health", "report", "--skip-errors", "--json"])  # the old flag still works
    cpu = runner.invoke(cli, ["health", "cpu"])

    assert json.loads(report.output)["summary"]["total_nodes"] == 1
    assert json.loads(same.output).keys() == json.loads(report.output).keys()
    assert isinstance(json.loads(cpu.stdout), list)


@patch("cribl_cli.commands.health.get_client")
def test_report_honours_fields(mock_get_client):
    """The report goes through the shared formatter, so --fields narrows it (dotted paths too)."""
    mock_get_client.return_value = _build_mock_client(inputs=_UNHEALTHY_INPUTS)

    result = CliRunner().invoke(
        cli, ["health", "report", "--skip-errors", "--fields", "summary.unhealthy_sources,unhealthy_io.id"]
    )

    assert json.loads(result.output) == {"summary": {"unhealthy_sources": 1}, "unhealthy_io": [{"id": "bad_src"}]}


@patch("cribl_cli.commands.health.get_client")
def test_cpu_with_no_nodes_is_an_empty_list(mock_get_client):
    empty = {"items": []}
    mock_get_client.return_value = _build_mock_client(workers_edge=empty, workers_all=empty)

    result = CliRunner().invoke(cli, ["health", "cpu"])
    table = CliRunner().invoke(cli, ["health", "cpu", "--table"])
    text = CliRunner().invoke(cli, ["health", "cpu", "--text"])

    assert json.loads(result.stdout) == [] and "No nodes found." in result.stderr
    assert table.stdout == "(no results)\n" and "No nodes found." in table.stderr  # a table, not JSON
    assert text.stdout == "No nodes found.\n"
