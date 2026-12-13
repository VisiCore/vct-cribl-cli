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
            for g in sorted(live) for i in listed if (i.get("status") or {}).get("health")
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
        # health cpu reads node metrics with GETs only. This stub was a copy of
        # the report's and named variables that do not exist here.
        raise AssertionError(f"health cpu sent an unexpected POST {url}")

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
    assert "[default] 1 uncommitted file(s): 1 modified; 2 commit(s) not deployed (latest 41f7dbf1, deployed 1b42e427)" in text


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
    result = CliRunner().invoke(cli, ["health", "report", "--text", "--skip-errors"], catch_exceptions=False)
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
def test_a_group_without_nodes_is_not_judged_on_what_it_deploys(mock_get_client):
    """An idle group is commits behind because nobody deploys to it. That is not
    a fault and costs no request; its uncommitted changes are still reported."""
    groups = {"items": [
        {"id": "default", "type": "stream", "configVersion": "aaaa1111"},
        {"id": "idle_stream", "type": "stream", "configVersion": "aaaa1111"},
        {"id": "idle_clean", "type": "stream", "configVersion": "aaaa1111"},
    ]}
    client = _with_version_status(_build_mock_client(groups=groups), {"idle_stream": {"modified": ["a.yml"]}})
    inner = client.get.side_effect
    logs_read = []

    def fake_get(url, **kwargs):
        if url.endswith("/version"):
            logs_read.append(url)
            return _mock_response({"items": [{"hash": "bbbb2222"}, {"hash": "aaaa1111"}]})
        return inner(url, **kwargs)

    client.get = MagicMock(side_effect=fake_get)
    mock_get_client.return_value = client

    data = json.loads(CliRunner().invoke(cli, ["health", "report", "--skip-errors"], catch_exceptions=False).output)

    by_group = {c["group"]: c for c in data["config_status"]}
    assert set(by_group) == {"default", "idle_stream"}  # idle_clean has nothing to report
    assert by_group["default"]["not_deployed"] is True and by_group["default"]["commits_not_deployed"] == 1
    idle = by_group["idle_stream"]
    assert idle["total_uncommitted"] == 1
    assert idle["not_deployed"] is None and idle["commits_not_deployed"] is None and "errors" not in idle
    assert data["summary"]["groups_not_deployed"] == 1 and data["summary"]["groups_config_unknown"] == 0
    assert logs_read == ["/api/v1/m/default/version"]


@patch("cribl_cli.commands.health.get_client")
def test_report_config_status_lists_failures_and_text_section(mock_get_client):
    pending = {"modified": ["a.yml"]}
    client = _with_version_status(
        _build_mock_client(groups=_MIXED_GROUPS), {"default": pending}, failing=("idle_stream",)
    )
    mock_get_client.return_value = client
    result = CliRunner().invoke(cli, ["health", "report", "--text", "--skip-errors"], catch_exceptions=False)
    assert "--- Config Status" in result.output
    assert "[default] 1 uncommitted file(s): 1 modified" in result.output
    assert "[idle_stream] uncommitted changes could not be read: timed out" in result.output
    # One section says it all: what is uncommitted is not listed a second time.
    assert result.output.count("[default]") == 1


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
    assert json.loads(result.stdout) == []  # the note that there are none goes to stderr


@patch("cribl_cli.commands.health.get_client")
def test_cpu_text_with_no_nodes_says_so(mock_get_client):
    empty = {"items": []}
    mock_get_client.return_value = _build_mock_client(workers_edge=empty, workers_all=empty)
    result = CliRunner().invoke(cli, ["health", "cpu", "--text"], catch_exceptions=False)
    assert "No nodes found." in result.stdout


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
    result = CliRunner().invoke(cli, ["health", "cpu", "--text"], catch_exceptions=False)
    lines = result.output.splitlines()
    assert lines[0] == "CPU Report — requested last 24h, data covers only 10m | threshold: 80%"
    assert any("PARTIAL WINDOW" in line for line in lines[:6])  # notice sits at the top
    assert "No nodes exceeded 80% CPU in the 10m of data returned." in result.output
    assert "in the last 24h" not in result.output


@patch("cribl_cli.commands.health.get_client")
def test_cpu_full_window_keeps_plain_header(mock_get_client):
    points = {"results": {"metrics": [_metric_point(1774288000 + i * 3600, 10.0) for i in range(25)]}}
    mock_get_client.return_value = _build_cpu_mock_client(points)
    result = CliRunner().invoke(cli, ["health", "cpu", "--text"], catch_exceptions=False)
    assert result.output.splitlines()[0] == "CPU Report — last 24h | threshold: 80%"
    assert "PARTIAL WINDOW" not in result.output
    assert "No nodes exceeded 80% CPU in the last 24h." in result.output


# ---------------------------------------------------------------------------
# Unknown is never reported as healthy: degraded, and fetch errors in "errors"
# ---------------------------------------------------------------------------

def _with_failures(client, *fragments):
    """Make every GET whose URL contains one of *fragments* fail with a 500."""
    plain = client.get.side_effect

    def get(url, **kwargs):
        if any(f in url for f in fragments):
            req = httpx.Request("GET", f"https://cribl.example.com{url}")
            raise httpx.HTTPStatusError("500 Internal Server Error", request=req,
                                        response=httpx.Response(500, request=req))
        return plain(url, **kwargs)

    client.get.side_effect = get
    return client


def _report(client, *args):
    with patch("cribl_cli.commands.health.get_client", return_value=client):
        result = CliRunner().invoke(cli, ["health", "report", "--skip-errors", *args], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return result


def test_a_complete_report_is_not_degraded():
    report = json.loads(_report(_build_mock_client()).stdout)
    assert report["degraded"] is False and report["degraded_reasons"] == []
    assert "errors" not in report and report["error_scan_skipped"] is True


def test_no_connected_node_is_unknown_not_healthy():
    """Every node disconnected: the group is checked as unknown and the report says it is degraded."""
    gone = {"items": [{**_WORKERS_EDGE["items"][0], "disconnected": True}]}
    report = json.loads(_report(_build_mock_client(workers_edge=gone, workers_all=gone)).stdout)

    assert report["io_summary"]["default"]["healthy"] is None
    assert report["summary"]["groups_health_unknown"] == 1
    assert report["summary"]["unhealthy_sources"] == 0  # zero, but known to be unknown:
    assert report["degraded"] is True
    assert any("No node is connected" in r for r in report["degraded_reasons"])
    assert any("unknown for 1 group(s): default" in r for r in report["degraded_reasons"])


def test_no_connected_node_text_report_says_degraded():
    gone = {"items": [{**_WORKERS_EDGE["items"][0], "disconnected": True}]}
    out = _report(_build_mock_client(workers_edge=gone, workers_all=gone), "--text").stdout
    assert "DEGRADED: parts of this report are unknown, not healthy:" in out
    assert "All sources and destinations are healthy" not in out


def test_a_group_with_no_nodes_at_all_stays_inactive_and_does_not_degrade():
    groups = {"items": [*_GROUPS["items"], {"id": "idle_fleet", "type": "edge"}]}
    report = json.loads(_report(_build_mock_client(groups=groups)).stdout)
    assert "idle_fleet" not in report["io_summary"]
    assert report["summary"]["inactive_groups"] == 1
    assert report["degraded"] is False


def test_leader_and_license_failures_are_reported_not_hidden():
    client = _with_failures(_build_mock_client(), "/api/v1/system/info", "system/licenses")
    report = json.loads(_report(client).stdout)

    channels = {e["channel"]: e for e in report["errors"]}
    assert set(channels) == {"system/info", "system/licenses"}
    assert all(e["level"] == "fetch_error" for e in report["errors"])
    assert "leader info could not be read" in channels["system/info"]["message"]
    assert "license could not be read" in channels["system/licenses"]["message"]
    assert report["leader"] == {} and report["license"] == {}
    assert report["degraded"] is True
    assert any("Could not read: system/info, system/licenses" in r for r in report["degraded_reasons"])


def test_a_node_whose_memory_cannot_be_read_is_reported():
    no_free = {"items": [{**_WORKERS_EDGE["items"][0],
                          "info": {k: v for k, v in _WORKERS_EDGE["items"][0]["info"].items() if k != "freemem"}}]}
    client = _with_failures(_build_mock_client(workers_edge=no_free, workers_all=no_free), "/system/metrics")
    report = json.loads(_report(client).stdout)

    [row] = [e for e in report["errors"] if e["channel"] == "memory"]
    assert row["node"] == "node1.example.com" and row["group"] == "default"
    assert "memory could not be read" in row["message"]
    assert report["nodes"][0]["mem_pct"] is None
    assert any("1 node(s) memory" in r for r in report["degraded_reasons"])


def test_fetch_errors_come_before_log_errors_when_logs_are_scanned():
    client = _with_failures(_build_mock_client(log_search=_LOG_SEARCH), "/api/v1/system/info")
    with patch("cribl_cli.commands.health.get_client", return_value=client):
        result = CliRunner().invoke(cli, ["health", "report"], catch_exceptions=False)
    report = json.loads(result.stdout)
    assert report["errors"][0]["channel"] == "system/info"
    assert any(e["level"] == "error" for e in report["errors"][1:])
    assert "error_scan_skipped" not in report


def test_get_group_types_warns_when_it_cannot_filter(capsys):
    from cribl_cli.api.endpoints.workers import get_group_types
    client = MagicMock()
    client.get.side_effect = httpx.ConnectError("refused")
    assert get_group_types(client) == {}
    assert "group types could not be read (refused)" in capsys.readouterr().err


def test_a_node_without_a_metrics_endpoint_is_not_a_failed_read():
    """Search workers answer 404 for /system/metrics: memory is unknown, the report is not degraded."""
    no_free = {"items": [{**_WORKERS_EDGE["items"][0],
                          "info": {k: v for k, v in _WORKERS_EDGE["items"][0]["info"].items() if k != "freemem"}}]}
    client = _build_mock_client(workers_edge=no_free, workers_all=no_free)
    plain = client.get.side_effect

    def get(url, **kwargs):
        if "/system/metrics" in url:
            req = httpx.Request("GET", f"https://cribl.example.com{url}")
            raise httpx.HTTPStatusError("404 Not Found", request=req, response=httpx.Response(404, request=req))
        return plain(url, **kwargs)

    client.get.side_effect = get
    report = json.loads(_report(client).stdout)
    assert report["nodes"][0]["mem_pct"] is None
    assert "errors" not in report and report["degraded"] is False
