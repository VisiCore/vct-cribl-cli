"""Regression tests for the safety and correctness fixes from the code review."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from click.testing import CliRunner

from cribl_cli.api.endpoints.billing import get_product_usage_breakdown
from cribl_cli.api.endpoints.routes import update_route
from cribl_cli.cli import cli
from cribl_cli.commands.finops import _build_summary
from cribl_cli.commands.health import _build_version_summary
from cribl_cli.config.loader import load_rc
from cribl_cli.utils.errors import _extract_http_error_detail
from cribl_cli.utils.group_resolver import resolve_group
from cribl_cli.utils.group_transfer import apply
from cribl_cli.utils.validation import merge_update


def _resp(json_data):
    resp = MagicMock(spec=httpx.Response)
    resp.json.return_value = json_data
    resp.raise_for_status.return_value = None
    return resp


def _client():
    return MagicMock(spec=httpx.Client)


def _invoke(args, **kwargs):
    """Run the CLI without touching the real ~/.criblrc."""
    with patch("cribl_cli.cli.load_config", side_effect=ValueError("no config in tests")):
        return CliRunner().invoke(cli, args, **kwargs)


# ---------------------------------------------------------------------------
# Merge-on-update
# ---------------------------------------------------------------------------


def test_merge_update_keeps_nested_siblings_and_strips_server_fields():
    existing = {
        "id": "p1",
        "status": {"health": "Green"},
        "notifications": [],
        "conf": {"description": "old", "functions": [{"id": "eval"}]},
    }

    merged = merge_update(existing, {"conf": {"description": "new"}})

    assert merged == {"id": "p1", "conf": {"description": "new", "functions": [{"id": "eval"}]}}
    assert "status" in existing  # input is not mutated


@pytest.mark.parametrize("existing,updates", [({}, ["x"]), ("not-a-dict", {})])
def test_merge_update_rejects_non_objects(existing, updates):
    with pytest.raises(ValueError):
        merge_update(existing, updates)


@pytest.mark.parametrize(
    "module,args",
    [
        ("pipelines", ["pipelines", "update", "x1"]),
        ("sources", ["sources", "update", "x1"]),
        ("destinations", ["destinations", "update", "x1"]),
        ("packs", ["packs", "update", "x1"]),
    ],
)
def test_update_commands_deep_merge(module, args):
    """A partial nested update must not drop the keys it did not mention."""
    client = _client()
    client.get.return_value = _resp(
        {"items": [{"id": "x1", "status": {"health": "Green"}, "conf": {"keep": [1, 2], "description": "old"}}]}
    )
    client.patch.return_value = _resp({})

    with patch(f"cribl_cli.commands.{module}.get_client", return_value=client):
        result = _invoke(args + ['{"conf": {"description": "new"}}', "-g", "default"])

    assert result.exit_code == 0, result.output
    body = client.patch.call_args.kwargs["json"]
    assert body["conf"] == {"keep": [1, 2], "description": "new"}
    assert "status" not in body


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


def test_route_patch_keeps_table_groups_and_comments():
    client = _client()
    client.get.return_value = _resp({
        "items": [{
            "id": "default",
            "groups": {"g1": {"name": "Firewalls"}},
            "comments": [{"id": "c1", "comment": "note"}],
            "routes": [{"id": "r1", "filter": "true", "final": True, "pipeline": "main"}],
        }],
        "count": 1,
    })
    client.patch.return_value = _resp({})

    update_route(client, "default", "r1", {"description": "changed"})

    url = client.patch.call_args.args[0]
    body = client.patch.call_args.kwargs["json"]
    assert url == "/api/v1/m/default/routes/default"
    assert body["groups"] == {"g1": {"name": "Firewalls"}}
    assert body["comments"] == [{"id": "c1", "comment": "note"}]
    assert body["routes"][0]["description"] == "changed"
    assert not any(k.startswith("_") for k in body)


@pytest.mark.parametrize("routes_value", [{}, {"items": []}, [], None, "oops"])
def test_import_never_replaces_route_table_with_nothing(routes_value):
    client = _client()
    client.get.return_value = _resp({"items": [{"id": "grp"}]})

    report = apply(client, "grp", {"resources": {"routes": routes_value}}, with_routes=True)

    assert "routes" in report["failed"]
    client.patch.assert_not_called()


# ---------------------------------------------------------------------------
# groups import: failures stop commit/deploy
# ---------------------------------------------------------------------------


@patch("cribl_cli.commands.groups.deploy_group")
@patch("cribl_cli.commands.groups.commit_version")
@patch("cribl_cli.commands.groups.apply")
@patch("cribl_cli.commands.groups.get_client")
def test_import_with_failures_does_not_commit_or_deploy(mock_client, mock_apply, mock_commit, mock_deploy):
    mock_client.return_value = _client()
    mock_apply.return_value = {
        "target": "grp", "created": ["pipelines/a"], "updated": [],
        "failed": {"sources/b": "HTTP Error: 400"}, "skipped": {},
    }

    result = _invoke(["groups", "import", "grp", "--deploy", "--yes"], input="{}")

    assert result.exit_code == 1
    mock_commit.assert_not_called()
    mock_deploy.assert_not_called()


@patch("cribl_cli.commands.groups.deploy_group")
@patch("cribl_cli.commands.groups.commit_version")
@patch("cribl_cli.commands.groups.apply")
@patch("cribl_cli.commands.groups.get_client")
def test_import_clean_still_commits_and_deploys(mock_client, mock_apply, mock_commit, mock_deploy):
    mock_client.return_value = _client()
    mock_apply.return_value = {"target": "grp", "created": [], "updated": [], "failed": {}, "skipped": {}}

    result = _invoke(["groups", "import", "grp", "--deploy", "--yes"], input="{}")

    assert result.exit_code == 0, result.output
    mock_commit.assert_called_once()
    mock_deploy.assert_called_once()


# ---------------------------------------------------------------------------
# Confirmation flags
# ---------------------------------------------------------------------------


@patch("cribl_cli.commands.workers.deploy_group")
@patch("cribl_cli.commands.workers.get_client")
def test_workers_deploy_requires_yes(mock_client, mock_deploy):
    mock_client.return_value = _client()
    mock_deploy.return_value = {}

    refused = _invoke(["workers", "deploy", "grp"])
    assert refused.exit_code == 1 and "--yes" in refused.output
    mock_deploy.assert_not_called()

    assert _invoke(["workers", "deploy", "grp", "--yes"]).exit_code == 0
    mock_deploy.assert_called_once()


def test_confirmation_is_refused_before_a_client_is_asked_for():
    """No config can be loaded here: a command that fetched its client first
    would fail on that, and say nothing about --yes."""
    for args in (
        ["workers", "deploy", "g1"], ["workers", "rm", "c1"], ["version", "deploy", "-g", "g1"],
        ["system", "restart"], ["system", "reload"], ["system", "upgrade", "4.21.0"], ["apps", "uninstall", "x"],
    ):
        result = _invoke(args)
        assert result.exit_code == 1 and "Pass --yes to confirm" in result.output, (args, result.output)


@pytest.mark.parametrize("args,path", [
    (["restart"], "/api/v1/system/settings/restart"),
    (["reload"], "/api/v1/system/settings/reload"),
    (["upgrade", "4.21.0"], "/api/v1/system/settings/upgrade/4.21.0"),
])
def test_system_disruptive_commands_require_yes(args, path):
    client = _client()
    client.post.return_value = _resp({})

    with patch("cribl_cli.commands.system.get_client", return_value=client):
        refused = _invoke(["system", *args])
        assert refused.exit_code == 1 and "--yes" in refused.output
        client.post.assert_not_called()
        assert _invoke(["system", *args, "--yes"]).exit_code == 0
        client.post.assert_called_once()
        assert client.post.call_args.args[0] == path


# ---------------------------------------------------------------------------
# Group resolution for writes
# ---------------------------------------------------------------------------


def test_write_without_group_fails_when_several_groups_exist():
    client = _client()
    client.get.return_value = _resp({"items": [{"id": "default"}, {"id": "defaultHybrid"}]})

    with pytest.raises(ValueError, match="default, defaultHybrid"):
        resolve_group(client, None, write=True)


def test_write_without_group_uses_the_only_group():
    client = _client()
    client.get.return_value = _resp({"items": [{"id": "only"}]})

    assert resolve_group(client, None, write=True) == "only"


def test_delete_without_group_sends_nothing():
    client = _client()
    client.get.return_value = _resp({"items": [{"id": "a"}, {"id": "b"}]})

    with patch("cribl_cli.commands.pipelines.get_client", return_value=client):
        result = _invoke(["pipelines", "delete", "p1"])

    assert result.exit_code == 1
    client.delete.assert_not_called()


# ---------------------------------------------------------------------------
# Singleton update (auth-settings, git-settings)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("cmd,path", [("auth-settings", "system/settings/auth"), ("git-settings", "system/settings/git-settings")])
def test_singleton_update_takes_only_json(cmd, path):
    client = _client()
    client.get.return_value = _resp({"type": "local", "nested": {"a": 1}})
    client.patch.return_value = _resp({})

    with patch("cribl_cli.commands.command_factory.get_client", return_value=client):
        result = _invoke([cmd, "update", '{"nested": {"b": 2}}'])

    assert result.exit_code == 0, result.output
    assert client.patch.call_args.args[0] == f"/api/v1/{path}"
    assert client.patch.call_args.kwargs["json"] == {"type": "local", "nested": {"a": 1, "b": 2}}


def test_non_singleton_update_still_takes_id_then_json():
    client = _client()
    client.get.return_value = _resp({"items": [{"id": "u1", "first": "A"}]})
    client.patch.return_value = _resp({})

    with patch("cribl_cli.commands.command_factory.get_client", return_value=client):
        result = _invoke(["users", "update", "u1", '{"first": "B"}'])

    assert result.exit_code == 0, result.output
    assert client.patch.call_args.args[0] == "/api/v1/system/users/u1"
    assert client.patch.call_args.kwargs["json"] == {"id": "u1", "first": "B"}


# ---------------------------------------------------------------------------
# -p/--profile honoured by commands that read the config themselves
# ---------------------------------------------------------------------------


@patch("cribl_cli.commands.workers.get_client")
@patch("cribl_cli.commands.workers.load_config")
def test_workers_add_uses_the_invocation_config(mock_bare_load, mock_client):
    """The leader host comes from the profile the CLI was started with."""
    mock_bare_load.return_value = MagicMock(base_url="https://active-profile.cribl.cloud")
    chosen = MagicMock(base_url="https://chosen-profile.cribl.cloud")
    client = _client()
    client.get.return_value = _resp({"items": [{"id": "default"}]})
    mock_client.return_value = client

    with patch("cribl_cli.cli.load_config", return_value=chosen), \
         patch("cribl_cli.cli.create_client"), patch("cribl_cli.cli.create_management_client"), \
         patch("cribl_cli.cli.set_client"), patch("cribl_cli.cli.set_management_client"):
        result = CliRunner().invoke(
            cli,
            ["-p", "chosen", "workers", "add", "default", "--token", "t", "--version", "4.10.0", "--dry-run"],
        )

    assert result.exit_code == 0, result.output
    assert "chosen-profile.cribl.cloud" in result.output
    assert "active-profile" not in result.output


# ---------------------------------------------------------------------------
# Smaller correctness fixes
# ---------------------------------------------------------------------------


def test_version_summary_sorts_numerically():
    nodes = [
        {"hostname": "old", "version": "4.9.3", "group": "g"},
        {"hostname": "new", "version": "4.10.0-abc123", "group": "g"},
    ]

    summary = _build_version_summary(nodes)

    assert summary["latest"] == "4.10.0-abc123"
    assert [n["hostname"] for n in summary["nodes_needing_upgrade"]] == ["old"]


def test_billing_unset_aggregation_profile_falls_back_to_default():
    client = _client()
    client.get.return_value = _resp({})

    get_product_usage_breakdown(
        client, "org", "stream", starting_on="a", ending_before="b", aggregation_profile=None
    )

    assert client.get.call_args.kwargs["params"]["aggregationProfile"] == "default"


@patch("cribl_cli.commands.search.time.sleep")
@patch("cribl_cli.commands.search.get_search_results")
@patch("cribl_cli.commands.search.get_search_status")
@patch("cribl_cli.commands.search.run_search")
@patch("cribl_cli.commands.search.get_client")
def test_search_poll_stops_on_canceled(mock_client, mock_run, mock_status, mock_results, _sleep):
    mock_client.return_value = _client()
    mock_run.return_value = {"id": "job1"}
    mock_status.return_value = {"items": [{"status": "canceled"}]}

    result = _invoke(["search", "run", "-q", "x", "--poll"])

    assert result.exit_code == 1
    assert mock_status.call_count == 1
    mock_results.assert_not_called()


@patch("cribl_cli.commands.search.time.sleep")
@patch("cribl_cli.commands.search.get_search_results")
@patch("cribl_cli.commands.search.get_search_status")
@patch("cribl_cli.commands.search.run_search")
@patch("cribl_cli.commands.search.get_client")
def test_search_poll_timeout(mock_client, mock_run, mock_status, mock_results, _sleep):
    mock_client.return_value = _client()
    mock_run.return_value = {"id": "job1"}
    mock_status.return_value = {"status": "running"}

    with patch("cribl_cli.commands.search.time.monotonic", side_effect=[0, 1, 2, 99]):
        result = _invoke(["search", "run", "-q", "x", "--poll", "--timeout", "5"])

    assert result.exit_code == 1
    assert "Timed out" in result.output
    mock_results.assert_not_called()


def test_finops_summary_with_no_usage_data():
    client = _client()
    client.get.return_value = _resp({"items": []})
    assert _build_summary([], 5) == {}

    with patch("cribl_cli.commands.finops.get_client", return_value=client):
        result = _invoke(["finops", "summary"])

    assert result.exit_code == 0, result.output
    assert "No license usage data" in result.output


@pytest.mark.parametrize("text", ["{not json", "[]"])
def test_unreadable_rc_is_an_error_not_an_empty_config(text):
    path = MagicMock(spec=Path)
    path.read_text.return_value = text

    with pytest.raises(ValueError, match="left untouched"):
        load_rc(path=path)


def test_config_set_refuses_to_overwrite_a_corrupt_rc():
    with patch("cribl_cli.commands.config_cmd.load_rc", side_effect=ValueError("bad rc")), \
         patch("cribl_cli.commands.config_cmd.save_rc") as mock_save:
        result = CliRunner().invoke(cli, ["config", "set", "--base-url", "https://x.cribl.cloud"])

    assert result.exit_code == 1
    mock_save.assert_not_called()


def test_error_detail_handles_non_object_json_body():
    request = httpx.Request("GET", "https://cribl.example.com/x")
    response = httpx.Response(400, json=["bad", "request"], request=request)
    err = httpx.HTTPStatusError("boom", request=request, response=response)

    assert _extract_http_error_detail(err) == {"status": 400, "detail": ["bad", "request"]}


# ---------------------------------------------------------------------------
# Metrics window, concurrency, timeout, search jobs
# ---------------------------------------------------------------------------


def test_metrics_coverage_flags_a_short_history():
    from cribl_cli.api.endpoints.edge_nodes import metrics_coverage

    ten_minutes = [{"time": f"2026-01-01T00:{m:02d}:00+00:00"} for m in range(10)]

    short = metrics_coverage(ten_minutes, 6 * 3600)
    assert short["covered_minutes"] == 10.0 and short["partial"] is True
    assert short["requested_minutes"] == 360.0

    full = metrics_coverage(ten_minutes, 600)
    assert full["partial"] is False

    assert metrics_coverage([], 600) == {
        "requested_minutes": 10.0, "covered_minutes": 0, "from": None, "to": None, "partial": True,
    }


def test_map_concurrent_keeps_order_and_isolates_failures():
    from cribl_cli.utils.concurrency import map_concurrent

    def fn(x):
        if x == 2:
            raise RuntimeError("boom")
        return x * 10

    out = map_concurrent(fn, [1, 2, 3])

    assert [(i, r) for i, r, _ in out] == [(1, 10), (2, None), (3, 30)]
    assert out[0][2] is None and isinstance(out[1][2], RuntimeError)
    assert map_concurrent(fn, []) == []


def _cpu_client(points_by_node, fail=()):
    """Client whose /master/workers lists the nodes and /w/<id>/system/metrics returns their points."""
    def fake_get(url, **kwargs):
        if url == "/api/v1/master/workers":
            return _resp({"items": [
                {"id": nid, "group": "g", "status": "healthy",
                 "info": {"hostname": nid, "freemem": 1, "totalmem": 2}}
                for nid in list(points_by_node) + list(fail)
            ]})
        for nid in fail:
            if f"/w/{nid}/" in url:
                raise httpx.ReadTimeout("timed out")
        for nid, minutes in points_by_node.items():
            if f"/w/{nid}/" in url:
                return _resp({"results": {"metrics": [
                    {"_time": [{"val": 1_800_000_000 + 60 * m}], "system.cpu_perc": [{"val": 5.0}]}
                    for m in range(minutes)
                ]}})
        raise AssertionError(url)
    client = _client()
    client.get.side_effect = fake_get
    return client


def test_health_cpu_reports_real_coverage_and_node_errors():
    client = _cpu_client({"short": 10, "full": 60}, fail=("slow",))

    with patch("cribl_cli.commands.health.get_client", return_value=client):
        result = _invoke(["health", "cpu", "--hours", "1", "--json"])

    assert result.exit_code == 0, result.output
    rows = {r["hostname"]: r for r in json.loads(result.output)}
    assert rows["short"]["covered_minutes"] == 10.0 and rows["short"]["partial_window"] is True
    assert rows["full"]["covered_minutes"] == 60.0 and rows["full"]["partial_window"] is False
    assert rows["slow"]["status"] == "error" and "timed out" in rows["slow"]["error"]


def test_health_cpu_text_says_when_the_window_is_partial():
    client = _cpu_client({"short": 10})

    with patch("cribl_cli.commands.health.get_client", return_value=client):
        result = _invoke(["health", "cpu", "--hours", "6", "--text"])

    assert "10m (partial)" in result.output
    assert "less history than the 6h requested" in result.output


def test_timeout_option_reaches_the_http_clients():
    with patch("cribl_cli.cli.load_config", return_value=MagicMock()), \
         patch("cribl_cli.cli.create_client") as mk, patch("cribl_cli.cli.create_management_client") as mk_mgmt, \
         patch("cribl_cli.cli.set_client"), patch("cribl_cli.cli.set_management_client"), \
         patch("cribl_cli.commands.workers.get_client", side_effect=RuntimeError("stop")):
        CliRunner().invoke(cli, ["--timeout", "90", "workers", "list"])
        assert mk.call_args.kwargs["timeout"] == 90
        assert mk_mgmt.call_args.kwargs["timeout"] == 90

        CliRunner().invoke(cli, ["workers", "list"])
        assert mk.call_args.kwargs["timeout"] == 30.0

        CliRunner().invoke(cli, ["workers", "list"], env={"CRIBL_TIMEOUT": "45"})
        assert mk.call_args.kwargs["timeout"] == 45


def _jobs_client(n):
    client = _client()
    client.get.return_value = _resp({"items": [
        {"id": f"j{i}", "status": "failed" if i == 3 else "completed", "timeCreated": i,
         "query": "q", "stages": ["x" * 1000]}
        for i in range(n)
    ], "count": n})
    return client


def test_search_jobs_defaults_to_a_recent_summary():
    with patch("cribl_cli.commands.search.get_client", return_value=_jobs_client(120)):
        result = _invoke(["search", "jobs"])

    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert data["count"] == 50 and data["total"] == 120
    assert data["items"][0]["id"] == "j119"  # newest first
    assert "stages" not in data["items"][0]
    assert "Showing the 50 most recent of 120" in result.stderr


def test_search_jobs_full_status_and_no_limit():
    with patch("cribl_cli.commands.search.get_client", return_value=_jobs_client(120)):
        everything = json.loads(_invoke(["search", "jobs", "--limit", "0", "--full"]).stdout)
        failed = json.loads(_invoke(["search", "jobs", "--status", "failed"]).stdout)

    assert everything["count"] == 120 and "stages" in everything["items"][0]
    assert failed["total"] == 1 and failed["items"][0]["id"] == "j3"


# ---------------------------------------------------------------------------
# Issues found by the Opus 4.6 usability runs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "src_type,expected",
    [("criblmetrics", "cribl:CriblMetrics"), ("cribl", "cribl:CriblMetrics"), ("syslog", "syslog:CriblMetrics")],
)
def test_route_input_filter_uses_the_real_input_id_prefix(src_type, expected):
    client = _client()

    def fake_get(url, **kwargs):
        if url.endswith("/system/inputs/CriblMetrics"):
            return _resp({"items": [{"id": "CriblMetrics", "type": src_type}]})
        return _resp({"items": [{"id": "default", "routes": [{"id": "all", "filter": "true", "final": True}]}]})

    client.get.side_effect = fake_get
    client.patch.return_value = _resp({})

    with patch("cribl_cli.commands.routes.get_client", return_value=client):
        result = _invoke(["routes", "create", "--id", "r", "--input", "CriblMetrics",
                          "--pipeline", "main", "--output", "default", "-g", "default"])

    assert result.exit_code == 0, result.output
    new_route = client.patch.call_args.kwargs["json"]["routes"][0]
    assert new_route["filter"] == f"__inputId=='{expected}'"


def test_health_cpu_makes_one_metrics_call_per_node_and_reports_its_window():
    client = _cpu_client({"n1": 10})
    # No freemem in the listing: the health report would look memory up per node.
    listing = client.get.side_effect("/api/v1/master/workers").json.return_value
    listing["items"][0]["info"].pop("freemem")
    inner = client.get.side_effect
    client.get.side_effect = lambda url, **kw: _resp(listing) if url == "/api/v1/master/workers" else inner(url, **kw)

    with patch("cribl_cli.commands.health.get_client", return_value=client):
        result = _invoke(["health", "cpu", "--hours", "6", "--threshold", "70", "--json"])

    metric_calls = [c for c in client.get.call_args_list if "/system/metrics" in c.args[0]]
    assert len(metric_calls) == 1
    row = json.loads(result.output)[0]
    assert row["threshold_pct"] == 70 and row["requested_hours"] == 6
    assert row["from"] and row["to"]


def test_timeout_error_points_at_the_timeout_option(capsys):
    from cribl_cli.utils.errors import handle_error

    with pytest.raises(SystemExit):
        handle_error(httpx.ReadTimeout("The read operation timed out"))

    payload = json.loads(capsys.readouterr().err)
    assert "--timeout" in payload["hint"] and "CRIBL_TIMEOUT" in payload["hint"]


def test_lake_commands_default_to_the_default_lake():
    client = _client()
    client.get.return_value = _resp({"items": []})

    with patch("cribl_cli.commands.command_factory.get_client", return_value=client):
        result = _invoke(["lake-datasets", "list"])

    assert result.exit_code == 0, result.output
    assert client.get.call_args.args[0] == "/api/v1/products/lake/lakes/default/datasets"


def test_workers_list_type_filter():
    client = _client()
    client.get.return_value = _resp({"items": [
        {"id": "default", "type": "stream"}, {"id": "fleet", "type": "edge"}, {"id": "legacy"},
    ], "count": 3})

    with patch("cribl_cli.commands.workers.get_client", return_value=client):
        edge = json.loads(_invoke(["workers", "list", "--type", "edge"]).output)
        stream = json.loads(_invoke(["workers", "list", "--type", "stream"]).output)
        everything = json.loads(_invoke(["workers", "list"]).output)

    assert [g["id"] for g in edge["items"]] == ["fleet"] and edge["count"] == 1
    assert [g["id"] for g in stream["items"]] == ["default", "legacy"]
    assert everything["count"] == 3


def test_workers_nodes_all_includes_edge_nodes():
    def fake_get(url, **kwargs):
        if url == "/api/v1/master/groups":
            return _resp({"items": [{"id": "wg", "type": "stream"}, {"id": "fleet", "type": "edge"}]})
        return _resp({"items": [
            {"id": "w1", "group": "wg", "info": {"hostname": "worker"}},
            {"id": "e1", "group": "fleet", "info": {"hostname": "edge"}},
        ]})
    client = _client()
    client.get.side_effect = fake_get

    with patch("cribl_cli.commands.workers.get_client", return_value=client):
        only_workers = json.loads(_invoke(["workers", "nodes"]).output)
        all_nodes = json.loads(_invoke(["workers", "nodes", "--all"]).output)

    assert [n["hostname"] for n in only_workers] == ["worker"]
    assert [n["hostname"] for n in all_nodes] == ["worker", "edge"]


def test_pipelines_list_no_packs():
    client = _client()
    client.get.return_value = _resp({"items": [{"id": "main"}, {"id": "pack:HelloPacks"}], "count": 2})

    with patch("cribl_cli.commands.pipelines.get_client", return_value=client):
        data = json.loads(_invoke(["pipelines", "list", "-g", "default", "--no-packs"]).output)

    assert data == {"items": [{"id": "main"}], "count": 1}


# ---------------------------------------------------------------------------
# Alignment with what the UI requests
# ---------------------------------------------------------------------------


def test_api_command_sends_every_repeated_query_parameter():
    """The UI sends filter=... twice; a dict would silently keep only the last."""
    client = _client()
    client.request.return_value = MagicMock(status_code=200, json=lambda: {})

    with patch("cribl_cli.commands.api.get_client", return_value=client):
        result = _invoke(["api", "GET", "/api/v1/x", "-q", "filter=a", "-q", "filter=b", "-q", "limit=1"])

    assert result.exit_code == 0, result.output
    assert client.request.call_args.kwargs["params"] == [("filter", "a"), ("filter", "b"), ("limit", "1")]


@pytest.mark.parametrize("args, said", [
    (["-d", "{bad"], "Invalid body"),
    (["-q", "novalue"], "expected key=value"),
    (["-H", "novalue"], "expected Name: value"),
])
def test_api_command_checks_what_was_typed_before_asking_for_a_client(args, said):
    """A bad body or option is reported as that, even when the client cannot be built."""
    with patch("cribl_cli.commands.api.get_client", side_effect=RuntimeError("No credentials configured")) as get:
        result = _invoke(["api", "POST", "/lib/regex", "-g", "default", *args])

    assert result.exit_code != 0 and not get.called
    assert said in result.output + result.stderr and "No credentials" not in result.output + result.stderr


def test_config_commands_honour_fields():
    from cribl_cli.config.types import ProfileConfig

    rc = MagicMock(active_profile="default", profiles={"default": ProfileConfig(
        base_url="https://x.example.com", auth_type="cloud", client_id="abcdefgh", client_secret="s3cret",
    )})

    with patch("cribl_cli.commands.config_cmd.load_rc", return_value=rc), \
         patch("cribl_cli.commands.config_cmd.save_rc"):
        shown = CliRunner().invoke(cli, ["config", "show", "--fields", "baseUrl,authType"])
        full = CliRunner().invoke(cli, ["config", "show"])
        used = CliRunner().invoke(cli, ["config", "use", "default", "--fields", "activeProfile"])

    assert json.loads(shown.stdout) == {"baseUrl": "https://x.example.com", "authType": "cloud"}
    assert json.loads(full.stdout)["clientSecret"] == "****" and "s3cret" not in full.output
    assert json.loads(used.stdout) == {"activeProfile": "default"}


def test_jobs_list_configs_reads_the_saved_collectors():
    client = _client()
    client.get.return_value = _resp({"items": [], "count": 0})

    with patch("cribl_cli.commands.jobs.get_client", return_value=client):
        _invoke(["jobs", "list-configs", "-g", "default"])

    assert client.get.call_args.args[0] == "/api/v1/m/default/lib/jobs"


def test_collectors_command_manages_saved_collectors():
    """`collectors` must use lib/jobs: /collectors only lists the collector types."""
    client = _client()
    client.get.return_value = _resp({"items": [{"id": "c1", "ttl": "4h", "collector": {"conf": {"a": 1}}}]})
    client.patch.return_value = _resp({})

    with patch("cribl_cli.commands.command_factory.get_client", return_value=client):
        _invoke(["collectors", "list", "-g", "g"])
        assert client.get.call_args.args[0] == "/api/v1/m/g/lib/jobs"
        result = _invoke(["collectors", "update", "c1", '{"collector": {"conf": {"b": 2}}}', "-g", "g"])

    assert result.exit_code == 0, result.output
    assert client.patch.call_args.args[0] == "/api/v1/m/g/lib/jobs/c1"
    assert client.patch.call_args.kwargs["json"]["collector"]["conf"] == {"a": 1, "b": 2}


def test_registry_paths_match_the_documented_api():
    """Paths confirmed against the tenant's OpenAPI spec and a live GET."""
    from cribl_cli.commands.registry import REGISTRY

    by_name = {r.name: r for r in REGISTRY}
    expected = {
        "protobuf-libs": ("group", "lib/protobuf-libraries"),
        "functions": ("group", "functions"),
        "encryption-keys": ("group", "system/keys"),
        "collectors": ("group", "lib/jobs"),
        "credentials": ("global", "system/credentials"),
        "outposts": ("global", "master/outposts"),
        "feature-flags": ("global", "settings/features"),
        "ai-settings": ("global", "ai/settings/features"),
        "auth-settings": ("global", "system/settings/auth"),
        "git-settings": ("global", "system/settings/git-settings"),
    }
    for name, (scope, path) in expected.items():
        assert (by_name[name].endpoint.scope, by_name[name].endpoint.path) == (scope, path), name
    # Read-only in the API: no write subcommands that could only 404.
    for name in ("protobuf-libs", "functions", "credentials", "outposts", "feature-flags", "ai-settings"):
        assert set(by_name[name].operations) == {"list", "get"}, name


def test_encryption_keys_are_left_out_of_a_default_group_export():
    from cribl_cli.utils.group_transfer import plan_resources

    included, skipped = plan_resources(is_fleet=False, include_sensitive=False)

    assert "encryption-keys" in skipped["sensitive"]
    assert "encryption-keys" not in [name for name, _ in included]


def test_jobs_run_starts_a_job_from_the_saved_collector():
    """There is no /jobs/{id}/run: a run is POST /jobs naming the saved config."""
    client = _client()
    client.get.return_value = _resp({"items": [{"id": "c1", "type": "collection"}]})
    client.post.return_value = _resp({"items": [{"id": "1.2.adhoc.c1"}]})

    with patch("cribl_cli.commands.jobs.get_client", return_value=client):
        result = _invoke(["jobs", "run", "c1", "-g", "g", "--mode", "preview"])

    assert result.exit_code == 0, result.output
    assert client.get.call_args.args[0] == "/api/v1/m/g/lib/jobs/c1"
    assert client.post.call_args.args[0] == "/api/v1/m/g/jobs"
    assert client.post.call_args.kwargs["json"] == {"id": "c1", "type": "collection", "run": {"mode": "preview"}}


# ---------------------------------------------------------------------------
# Lookup file transfer
# ---------------------------------------------------------------------------

def _http(status=200, json_data=None, content=b""):
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status
    resp.json.return_value = json_data if json_data is not None else {}
    resp.content = content
    resp.raise_for_status.return_value = None
    return resp


def test_lookup_download_asks_for_the_raw_file():
    from cribl_cli.api.endpoints.lookups import download_lookup

    client = _client()
    client.get.return_value = _http(content=b"a,b\n1,2\n")
    assert download_lookup(client, "default", "hosts.csv") == b"a,b\n1,2\n"
    args, kwargs = client.get.call_args
    assert args[0] == "/api/v1/m/default/system/lookups/hosts.csv/content"
    # Without raw=true the API returns JSON rows, not the file.
    assert kwargs["params"] == {"raw": "true"}


def test_lookup_upload_creates_when_missing():
    from cribl_cli.api.endpoints.lookups import upload_lookup

    client = _client()
    client.get.return_value = _http(status=404)
    client.put.return_value = _http(json_data={"filename": "hosts.abc.tmp", "rows": 1, "size": 8})
    client.post.return_value = _http(json_data={"items": [{"id": "hosts.csv"}]})

    result = upload_lookup(client, "default", "hosts.csv", b"a,b\n1,2\n")

    put_args, put_kwargs = client.put.call_args
    assert put_args[0] == "/api/v1/m/default/system/lookups"
    assert put_kwargs["params"] == {"filename": "hosts.csv"}
    assert put_kwargs["content"] == b"a,b\n1,2\n"
    assert put_kwargs["headers"]["Content-Type"] == "text/csv"
    assert client.post.call_args.kwargs["json"] == {"id": "hosts.csv", "fileInfo": {"filename": "hosts.abc.tmp"}}
    client.patch.assert_not_called()
    assert result["action"] == "created"


def test_lookup_upload_replaces_file_and_keeps_other_fields():
    from cribl_cli.api.endpoints.lookups import upload_lookup

    client = _client()
    client.get.return_value = _http(json_data={"items": [
        {"id": "hosts.csv", "description": "keep me", "size": 5, "status": {"x": 1}},
    ]})
    client.put.return_value = _http(json_data={"filename": "hosts.def.tmp"})
    client.patch.return_value = _http(json_data={"items": [{"id": "hosts.csv"}]})

    result = upload_lookup(client, "default", "hosts.csv", b"x")

    args, kwargs = client.patch.call_args
    assert args[0] == "/api/v1/m/default/system/lookups/hosts.csv"
    assert kwargs["json"]["description"] == "keep me"
    assert kwargs["json"]["fileInfo"] == {"filename": "hosts.def.tmp"}
    assert "status" not in kwargs["json"]
    client.post.assert_not_called()
    assert result["action"] == "updated"


def test_lookups_group_has_file_commands():
    result = _invoke(["lookups", "--help"])
    assert "download" in result.output and "upload" in result.output


# ---------------------------------------------------------------------------
# --fields after the subcommand, --yes under --dry-run, metrics
# ---------------------------------------------------------------------------

def test_dry_run_after_the_subcommand_reaches_the_client():
    client = _client()
    client.get.return_value = _resp({"items": [{"id": "p1", "conf": {}}]})
    client.patch.return_value = _resp({"items": [{"id": "p1"}]})

    with patch("cribl_cli.commands.pipelines.get_client", return_value=client), \
         patch("cribl_cli.cli.load_config", return_value=MagicMock()), \
         patch("cribl_cli.cli.create_management_client"), \
         patch("cribl_cli.cli.create_client") as create:
        result = CliRunner().invoke(
            cli, ["pipelines", "update", "p1", '{"conf": {"x": 1}}', "-g", "default", "--dry-run", "--timeout", "7"]
        )

    assert result.exit_code == 0, result.output
    assert create.call_args.kwargs["dry_run"] is True and create.call_args.kwargs["timeout"] == 7


def test_a_read_without_a_group_says_which_group_it_used():
    client = _client()
    client.get.return_value = _resp({"items": [{"id": "first"}, {"id": "second"}]})

    assert resolve_group(client, "second") == "second"  # explicit: no lookup, no note
    with patch("cribl_cli.utils.group_resolver.click.echo") as echo:
        assert resolve_group(client) == "first"
    note = echo.call_args.args[0]
    assert "using 'first'" in note and "first, second" in note and echo.call_args.kwargs == {"err": True}

    client.get.return_value = _resp({"items": [{"id": "only"}]})
    with patch("cribl_cli.utils.group_resolver.click.echo") as echo:
        assert resolve_group(client) == "only"
    echo.assert_not_called()  # nothing to choose between


def test_fields_after_subcommand_filters_output():
    with patch("cribl_cli.commands.workers.get_client"), \
         patch("cribl_cli.commands.workers.list_worker_groups",
               return_value=[{"id": "g1", "workerCount": 2, "description": "d"}]):
        result = _invoke(["workers", "list", "--fields", "id"])
    assert result.exit_code == 0, result.output
    assert '"id": "g1"' in result.output and "workerCount" not in result.output


def test_dry_run_does_not_need_yes():
    with patch("cribl_cli.commands.workers.get_client"), \
         patch("cribl_cli.commands.workers.deploy_group", return_value={"ok": True}) as deploy:
        result = _invoke(["--dry-run", "workers", "deploy", "g1"])
    assert result.exit_code == 0, result.output
    deploy.assert_called_once()


def test_metrics_query_builds_documented_body():
    from cribl_cli.api.endpoints.metrics import build_metrics_query

    assert build_metrics_query(['sum("x").as("y")'], where="a==1", split_by=["input"],
                               earliest_seconds=3600) == {
        "aggs": {"aggregations": ['sum("x").as("y")'], "cumulative": True, "splitBys": ["input"]},
        "earliest": "3600s",
        "where": "a==1",
    }
    windowed = build_metrics_query(["max(\"x\")"], window_seconds=300)
    assert windowed["aggs"] == {"aggregations": ["max(\"x\")"], "timeWindowSeconds": 300}


def test_metrics_durations():
    from cribl_cli.commands.metrics import parse_window

    assert [parse_window(v) for v in ("15m", "1h", "900s", "1d", "-15m", "60")] == [900, 3600, 900, 86400, 900, 60]
    with pytest.raises(Exception):
        parse_window("soon")


def test_metrics_get_uses_documented_parameter_names():
    from cribl_cli.api.endpoints.metrics import get_metrics

    client = _client()
    client.get.return_value = _http()
    get_metrics(client, name="health.inputs", filter_expr="__input=='a'", earliest="-5m", buckets=1)
    assert client.get.call_args.kwargs["params"] == {
        "metricNameFilter": "health.inputs", "filterExpr": "__input=='a'", "earliest": "-5m", "numBuckets": 1}


def test_node_metrics_is_reachable_under_metrics():
    result = _invoke(["metrics", "node", "--help"])
    assert result.exit_code == 0 and "--summary" in result.output


# ---------------------------------------------------------------------------
# JSON arguments: @FILE / @- everywhere, checked before any request
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("args,module", [
    (["pipelines", "create", "{0}", "-g", "default"], "pipelines"),
    (["sources", "create", "--json-config", "{0}", "-g", "default"], "sources"),
    (["regex", "create", "{0}", "-g", "default"], "command_factory"),
])
def test_json_arguments_can_come_from_a_file(args, module, tmp_path):
    body = tmp_path / "body.json"
    body.write_text('{"id": "x1", "type": "syslog"}')
    client = _client()
    client.post.return_value = _resp({"items": [{"id": "x1"}]})

    with patch(f"cribl_cli.commands.{module}.get_client", return_value=client):
        result = _invoke([a.format(f"@{body}") for a in args])

    assert result.exit_code == 0, result.output
    assert client.post.call_args.kwargs["json"] == {"id": "x1", "type": "syslog"}


@pytest.mark.parametrize("args,module", [
    (["sources", "update", "s1", "{oops", "-g", "default"], "sources"),
    (["pipelines", "update", "p1", "@/no/such/file.json", "-g", "default"], "pipelines"),
    (["regex", "update", "r1", "{oops", "-g", "default"], "command_factory"),
    (["routes", "create", "{oops", "-g", "default"], "routes"),
])
def test_a_bad_json_argument_fails_before_any_request(args, module):
    client = _client()

    with patch(f"cribl_cli.commands.{module}.get_client", return_value=client):
        result = _invoke(args)

    assert result.exit_code == 1
    assert not client.method_calls  # nothing was sent, not even the read before the merge
    assert "Invalid" in result.stderr or "Cannot read" in result.stderr


@pytest.mark.parametrize("args", [["config", "show"], ["config", "use", "x"]])
def test_an_unreadable_rc_is_a_json_error_not_a_traceback(args):
    denied = PermissionError(13, "Permission denied", "/home/u/.criblrc")

    with patch("cribl_cli.commands.config_cmd.load_rc", side_effect=denied):
        result = CliRunner().invoke(cli, args)

    assert result.exit_code == 1 and not isinstance(result.exception, PermissionError)
    assert "Permission denied" in json.loads(result.stderr)["error"]


def test_version_info_help_describes_commit_history():
    result = _invoke(["version", "info", "--help"])
    assert result.exit_code == 0
    assert "commit history" in result.output
    assert "git log" in result.output
