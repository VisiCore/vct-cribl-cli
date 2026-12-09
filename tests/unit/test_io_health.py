"""Health of sources, destinations and collectors: `health check` and what shares its logic.

The fake leader below keeps three things apart, as the real one does:

* the status the leader puts on an item in ``/m/<group>/system/inputs|outputs``
  (shared between groups that reuse an id, so the code must ignore it),
* the group's health metric (what the UI shows), and
* each node's own status (which nodes, and why).
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import httpx
import pytest
from click.testing import CliRunner

from cribl_cli.cli import cli
from cribl_cli.utils.io_health import (
    METRIC_WINDOW_S, error_text, job_error_text, level_of, match_levels, status_reason,
)

_LEVEL = {"Green": 0, "Yellow": 1, "Red": 2}
_DIM = {"input": "inputs", "output": "outputs"}


def _resp(json_data, text=None):
    resp = MagicMock(spec=httpx.Response)
    resp.json.return_value = json_data
    resp.text = text if text is not None else json.dumps(json_data)
    resp.raise_for_status.return_value = None
    return resp


def _item(id_, health=None, **extra):
    return {"id": id_, "type": "syslog", **({"status": {"health": health}} if health else {}), **extra}


def _run(job_id, collector, *, failed=0, state="finished", run_type="scheduled", count=1):
    return {
        "id": job_id,
        "args": {"type": "collection", "id": collector, "run": {"type": run_type},
                 "collector": {"type": "rest"}, "schedule": {"cronSchedule": "*/5 * * * *"}},
        "status": {"state": state},
        "stats": {"tasks": {"count": count, "failed": failed, "finished": count - failed},
                  "state": {"finished": 1796703600000}},
    }


def _tenant(nodes_by_group, inputs=(), outputs=(), per_node=None, fail_nodes=(), *, metric=None,
            metric_error=None, packs=(), jobs=(), job_errors=None, saved=(), pack_saved=None,
            group_types=None, disconnected=(), hostnames=None, fail_packs=(), slow_packs=(),
            lost_packs=(), packs_error=None, versions=None):
    """A fake leader.

    ``inputs`` / ``outputs`` are what the leader lists for every group. Unless
    ``metric`` is given, each active item's ``status.health`` there is also what
    the group's health metric reports. Pass ``metric={group: {"inputs":
    {"<type>:<id>": level}}}`` to make the two disagree. ``per_node`` is each
    node's own answer: ``{node: {"inputs": [...], "p/<pack>/inputs": [...]}}``.
    ``hostnames`` maps a node id to its hostname where the two differ.
    ``fail_packs`` are packs a node does not have (HTTP 404 ``Unknown Pack``,
    as a real node answers); ``slow_packs`` are packs a node does not answer
    for in time; ``lost_packs`` get a plain 404, as the leader answers for a
    node that has gone. Each holds pack ids, or ``(node, pack)`` for one
    node's copy. ``packs_error`` is raised when the group's packs are listed.
    ``versions`` maps a node id to the config version it runs.
    """
    per_node = per_node or {}
    group_types = group_types or {}
    calls: list[str] = []

    def rows_for(group, key):
        if metric is not None:
            return metric.get(group, {}).get(key, {})
        listed = inputs if key == "inputs" else outputs
        return {
            f"{i['type']}:{i['id']}": _LEVEL[i["status"]["health"]]
            for i in listed if not i.get("disabled") and (i.get("status") or {}).get("health") in _LEVEL
        }

    def fake_post(url, json=None, **kwargs):
        assert url == "/api/v1/system/metrics/query", url
        calls.append(f"POST {url}")
        if metric_error is not None:
            raise metric_error
        dim = json["aggs"]["splitBys"][0]
        assert json["earliest"] == f"{METRIC_WINDOW_S}s" and json["aggs"]["cumulative"] is True
        assert f"health.{_DIM[dim]}" in json["aggs"]["aggregations"][0]
        only = json["where"].split("==")[1].strip('"') if json.get("where") else None
        results = [
            {"__worker_group": g, dim: key, "health": level}
            for g, ns in nodes_by_group.items()
            if (only is None or g == only) and [n for n in ns if n not in disconnected]
            for key, level in rows_for(g, _DIM[dim]).items()
        ]
        return _resp({"results": results})

    def fake_get(url, **kwargs):
        calls.append(f"GET {url}")
        if url == "/api/v1/master/groups":
            return _resp({"items": [{"id": g, "type": group_types.get(g, "stream")} for g in nodes_by_group]})
        if url == "/api/v1/master/workers":
            return _resp({"items": [
                {"id": n, "group": g, "status": "healthy",
                 "info": {"hostname": (hostnames or {}).get(n, n),
                          **({"cribl": {"config": {"version": versions[n]}}} if n in (versions or {}) else {})},
                 **({"disconnected": True} if n in disconnected else {})}
                for g, ns in nodes_by_group.items() for n in ns
            ]})
        if "/api/v1/w/" in url:
            node, _, rest = url.split("/api/v1/w/")[1].partition("/")
            # One request per node and kind: the status, with its parts.
            assert "/system/status/" in url and kwargs.get("params") == {"metrics": "true"}, (url, kwargs)
            if node in fail_nodes:
                raise httpx.ReadTimeout("timed out")
            kind = "inputs" if url.endswith("inputs") else "outputs"
            pack = rest.split("/")[1] if rest.startswith("p/") else None
            if pack in fail_packs or (node, pack) in fail_packs:
                body = json.dumps({"status": "error", "message": f'Unknown Pack "{pack}"'})
                raise httpx.HTTPStatusError("404", request=MagicMock(), response=MagicMock(status_code=404, text=body))
            if pack in lost_packs or (node, pack) in lost_packs:
                raise httpx.HTTPStatusError(
                    "404", request=MagicMock(), response=MagicMock(status_code=404, text="Not Found"))
            if pack in slow_packs or (node, pack) in slow_packs:
                raise httpx.ReadTimeout("timed out")
            found = per_node.get(node, {}).get(f"p/{pack}/{kind}" if pack else kind, [])
            if pack and not found:
                # What a real node answers for a pack with nothing of this kind in it.
                found = [{"status": {"health": "Unknown", "healthCounts": {"Unknown": 0}}}]
            return _resp({"items": found})
        if url.endswith("/system/inputs"):
            return _resp({"items": list(inputs)})
        if url.endswith("/system/outputs"):
            return _resp({"items": list(outputs)})
        if url.endswith("/packs"):
            if packs_error is not None:
                raise packs_error
            return _resp({"items": [{"id": p} for p in packs]})
        if "/p/" in url and url.endswith("/lib/jobs"):
            pack = url.split("/p/")[1].split("/")[0]
            return _resp({"items": list((pack_saved or {}).get(pack, []))})
        if url.endswith("/lib/jobs"):
            return _resp({"items": list(saved)})
        if url.endswith("/errors"):
            job_id = url.split("/jobs/")[1].rsplit("/", 1)[0]
            lines = (job_errors or {}).get(job_id, [])
            return _resp(None, text="\n".join(json.dumps(line) for line in lines))
        if url.endswith("/jobs"):
            return _resp({"items": list(jobs)})
        raise AssertionError(url)

    client = MagicMock(spec=httpx.Client)
    client.get.side_effect = fake_get
    client.post.side_effect = fake_post
    client.calls = calls
    return client


def _invoke(args):
    """Run the CLI without touching the real ~/.criblrc."""
    with patch("cribl_cli.cli.load_config", side_effect=ValueError("no config in tests")):
        return CliRunner().invoke(cli, args)


def _hc(args, client):
    with patch("cribl_cli.commands.health.get_client", return_value=client):
        return _invoke(["health", "check", *args])


def _rows(result):
    return {r["id"]: r for r in json.loads(result.stdout)}


# ---------------------------------------------------------------------------
# What is unhealthy, and on which nodes
# ---------------------------------------------------------------------------


def test_lists_unhealthy_items_with_the_nodes_they_are_on():
    client = _tenant(
        {"default": ["n1", "n2", "n3"]},
        inputs=[_item("ok", "Green"), _item("off", "Red", disabled=True)],
        outputs=[_item("warn", "Yellow"), _item("down", "Red")],
        per_node={
            "n1": {"outputs": [_item("warn", "Green"), _item("down", "Red")]},
            "n2": {"outputs": [_item("warn", "Yellow"), _item("down", "Red")]},
            "n3": {"outputs": [_item("warn", "Green"), _item("down", "Red")]},
        },
    )

    result = _hc(["-g", "default"], client)

    rows = _rows(result)
    assert set(rows) == {"warn", "down"}  # the disabled item is not reported
    assert rows["warn"]["nodes_affected"] == ["n2"] and rows["warn"]["nodes_total"] == 3
    assert rows["warn"]["node_health"] == {"n1": "Green", "n2": "Yellow", "n3": "Green"}
    assert rows["down"]["nodes_affected"] == ["n1", "n2", "n3"]
    assert rows["down"]["kind"] == "destination" and rows["down"]["group"] == "default"
    assert [r["id"] for r in json.loads(result.stdout)] == ["down", "warn"]  # worst first
    assert ("default: 2 unhealthy: 2 destination(s) "
            "(1 active sources, 2 active destinations, 3 node(s))") in result.stderr
    # Sources are fine, so no node was asked about them.
    assert not [c for c in client.calls if "/api/v1/w/" in c and c.endswith("inputs")]


def test_healthy_group_prints_an_empty_json_list_and_asks_no_node():
    client = _tenant({"default": ["n1"]}, inputs=[_item("a", "Green")], outputs=[_item("b", "Green")])

    result = _hc(["-g", "default"], client)

    assert result.exit_code == 0
    assert json.loads(result.stdout) == []
    assert "default: all healthy" in result.stderr
    assert not [c for c in client.calls if "/api/v1/w/" in c or c.endswith("/default/jobs")]


def test_the_leaders_own_list_status_is_ignored():
    """The leader keys that status by id across groups: wrong in both directions."""
    client = _tenant(
        {"g": ["n1"]},
        inputs=[_item("shared", "Red"), _item("broken", "Green")],  # what the leader's list claims
        metric={"g": {"inputs": {"syslog:shared": 0, "syslog:broken": 2}}},  # what the group reports
        per_node={"n1": {"inputs": [
            _item("shared", "Green"),
            {"id": "broken", "status": {"health": "Red", "error": {"message": "bind EADDRINUSE"}}},
        ]}},
    )

    rows = _rows(_hc(["-g", "g"], client))

    assert set(rows) == {"broken"}
    assert rows["broken"]["health"] == "Red" and rows["broken"]["message"] == "bind EADDRINUSE"


def test_group_without_nodes_is_not_reported_healthy():
    """Nothing runs the config, so there is no health data; the UI calls that No Metrics."""
    client = _tenant({"empty": []}, inputs=[_item("a", "Green")], outputs=[_item("b", "Green")])

    result = _hc(["-g", "empty", "--summary"], client)

    data = json.loads(result.stdout)
    assert data["healthy"] is None and data["nodes"] == 0
    assert data["summary"]["sources"]["no_metrics"] == 1 and data["summary"]["sources"]["healthy"] == 0
    assert "no connected nodes" in result.stderr
    assert "all healthy" not in result.stderr


def test_summary_counts_match_the_ui_buckets():
    client = _tenant(
        {"default": ["n1"]},
        inputs=[_item("g", "Green"), _item("r", "Red"), _item("y", "Yellow"),
                _item("d", "Green", disabled=True), _item("none")],
        outputs=[],
    )

    data = json.loads(_hc(["-g", "default", "--summary", "--no-by-node"], client).stdout)

    assert data["healthy"] is False and data["window_seconds"] == METRIC_WINDOW_S
    assert data["summary"]["sources"] == {
        "total": 5, "disabled": 1, "healthy": 1, "warning": 1, "critical": 1, "no_metrics": 1,
    }
    assert "nodes_affected" not in data["unhealthy"][0]
    assert not [c for c in client.calls if "/api/v1/w/" in c]  # --no-by-node


def test_exit_codes_for_scripts():
    bad = _tenant({"g": ["n1"]}, inputs=[_item("r", "Red")])
    good = _tenant({"g": ["n1"]}, inputs=[_item("a", "Green")])
    empty = _tenant({"g": []}, inputs=[_item("a", "Green")])

    assert _hc(["-g", "g"], bad).exit_code == 0
    assert _hc(["-g", "g", "--fail-on-unhealthy"], bad).exit_code == 2
    assert _hc(["-g", "g", "--fail-on-unhealthy"], good).exit_code == 0
    assert _hc(["-g", "g", "--fail-on-unhealthy"], empty).exit_code == 3


def test_without_a_group_every_group_with_nodes_is_checked():
    client = _tenant(
        {"a": ["n1"], "b": [], "c": ["n2"], "srch": []}, inputs=[_item("r", "Red")],
        group_types={"srch": "search"},
    )

    result = _hc(["--no-by-node"], client)

    assert [(r["group"], r["id"]) for r in json.loads(result.stdout)] == [("a", "r"), ("c", "r")]
    assert "No -g given; checking all 2 group(s) with connected nodes: a, c." in result.stderr
    # Named, and without the search group, which has no sources or destinations.
    assert "Skipping 1 group(s) with no connected nodes: b." in result.stderr
    # One pair of metric requests covers every group.
    assert len([c for c in client.calls if c.startswith("POST")]) == 2

    summary = json.loads(_hc(["--all-groups", "--summary", "--no-by-node"], client).stdout)
    assert [(g["group"], g["healthy"]) for g in summary] == [("a", False), ("c", False), ("b", None)]
    assert summary[2]["skipped"] == "no connected nodes"


def test_group_and_all_groups_together_is_a_usage_error():
    result = _hc(["-g", "a", "--all-groups"], _tenant({"a": ["n1"]}))

    assert result.exit_code == 2 and "not both" in result.output


def test_survives_an_unreachable_node():
    client = _tenant(
        {"g": ["n1", "slow"]}, inputs=[_item("r", "Red")],
        per_node={"n1": {"inputs": [_item("r", "Red")]}}, fail_nodes=("slow",),
    )

    result = _hc(["-g", "g"], client)

    row = json.loads(result.stdout)[0]
    assert result.exit_code == 0 and row["nodes_affected"] == ["n1"]
    assert "Could not read per-node status from: slow" in result.stderr


def test_large_groups_skip_the_per_node_breakdown_unless_asked():
    nodes = [f"n{i}" for i in range(25)]
    client = _tenant({"big": nodes}, inputs=[_item("r", "Red")])

    result = _hc(["-g", "big"], client)

    assert "nodes_affected" not in json.loads(result.stdout)[0]
    assert "Per-node breakdown skipped: 'big' has 25 nodes" in result.stderr
    assert json.loads(_hc(["-g", "big", "--by-node"], client).stdout)[0]["nodes_total"] == 25


def test_table_hides_an_empty_message_column():
    client = _tenant({"default": ["n1", "n2"]}, inputs=[_item("s1", "Red")],
                     per_node={"n1": {"inputs": [_item("s1", "Red")]}, "n2": {"inputs": [_item("s1", "Green")]}})

    result = _hc(["-g", "default", "--table"], client)

    assert "s1" in result.stdout and "message" not in result.stdout
    assert "1/2: n1" in result.stdout


def test_all_lists_every_active_item_with_its_health():
    client = _tenant({"g": ["n1"]}, inputs=[_item("a", "Green"), _item("off", "Red", disabled=True)],
                     outputs=[_item("b", "Yellow")])

    rows = json.loads(_hc(["-g", "g", "--all", "--no-by-node"], client).stdout)

    assert [(r["kind"], r["id"], r["health"]) for r in rows] == [
        ("source", "a", "Green"), ("destination", "b", "Yellow"),
    ]


# ---------------------------------------------------------------------------
# Why
# ---------------------------------------------------------------------------


def test_explains_why_using_the_nodes_own_status():
    listener_down = {"health": "Red", "metrics": {"items": [
        {"name": "UDP", "address": "0.0.0.0:514", "status": {
            "health": 2, "error": {"message": "Initialization error: bind EACCES 0.0.0.0:514",
                                   "details": {"error": {"message": "bind EACCES 0.0.0.0:514"}}}}},
        {"name": "TCP", "address": "0.0.0.0:514", "status": {"health": 0}},
    ]}}
    dns = {"health": "Red", "healthCounts": {"Red": 2, "Green": 1},
           "error": {"message": "Failed to resolve any hosts.", "details": {
               "throttledLatestSeen": "2026-12-02T18:37:31.865Z",
               "error": {"message": "Failed to resolve any hosts.", "hint": "Check your dns settings."}}}}
    init = {"health": "Red", "error": {"message": "error initializing", "details": {"error": {"message": "No Bucket."}}}}
    client = _tenant(
        {"g": ["n1"]},
        inputs=[_item("syslog", "Red"), _item("ghost", "Red")],
        outputs=[_item("http", "Red"), _item("s3", "Red")],
        per_node={"n1": {
            "inputs": [{"id": "syslog", "status": listener_down}, _item("ghost", "Green")],
            "outputs": [{"id": "http", "status": dns}, {"id": "s3", "status": init}],
        }},
    )

    rows = _rows(_hc(["-g", "g"], client))

    assert rows["syslog"]["message"] == "UDP 0.0.0.0:514: Initialization error: bind EACCES 0.0.0.0:514"
    assert rows["http"]["message"] == "Failed to resolve any hosts. (Check your dns settings.)"
    assert rows["http"]["processes_affected"] == "2/3" and rows["http"]["last_error"] == "2026-12-02T18:37:31Z"
    assert rows["s3"]["message"] == "error initializing: No Bucket."
    # Red in the last few minutes, Green on the only node now: say so instead of guessing.
    assert rows["ghost"]["nodes_affected"] == []
    assert "all 1 node(s) report it healthy right now" in rows["ghost"]["message"]


def test_each_node_is_asked_once_per_kind():
    """The status endpoint with its parts answers everything; /system/inputs on a node is not used."""
    client = _tenant(
        {"g": ["n1", "n2"]}, inputs=[_item("hec", "Red")], outputs=[_item("ok", "Green")],
        per_node={n: {"inputs": [{"id": "hec", "status": {
            "health": "Red", "healthCounts": {"Green": 2, "Red": 1},
            "error": {"message": "request error", "details": {"reason": "socket closed by the other end"}}}}]}
            for n in ("n1", "n2")},
    )

    row = _rows(_hc(["-g", "g"], client))["hec"]

    assert row["message"] == "request error: socket closed by the other end"
    assert row["processes_affected"] == "2/6"
    assert sorted(c for c in client.calls if "/api/v1/w/" in c) == [
        "GET /api/v1/w/n1/system/status/inputs", "GET /api/v1/w/n2/system/status/inputs",
    ]


@pytest.mark.parametrize("error,expected", [
    ({"message": "Sender is blocked", "details": {"reason": {
        "name": "BackpressureError", "message": "Sender is at capacity.", "hint": "Lower the concurrency",
        "reason": "output is experiencing increased load", "stack": "Error\n at x"}}},
     "Sender is blocked: Sender is at capacity: output is experiencing increased load (Lower the concurrency)"),
    ({"message": "encountered retryable error", "details": {
        "message": "encountered retryable error", "name": "RetryableError",
        "reason": {"message": "request timeout, method=POST"}}},
     "encountered retryable error: request timeout, method=POST"),
    ({"message": "error initializing wef:vd, please check your configuration, or ensure that your Worker "
                 "is on the same version as the Leader",
      "details": {"error": {"message": "ENOENT: no such file", "stack": "s"}}},
     "error initializing wef:vd: ENOENT: no such file"),
    ({"message": "File monitor path does not exist.", "details": {"path": "/nope"}},
     "File monitor path does not exist: /nope"),
    ({"message": "ENOENT", "details": "ENOENT: no such file or directory"}, "ENOENT: no such file or directory"),
    ("plain text", "plain text"),
    (None, ""),
])
def test_error_text_follows_the_chain_of_causes_and_never_prints_a_stack(error, expected):
    assert error_text(error) == expected


def test_reason_falls_back_to_endpoint_error_counts():
    status = {"health": "Yellow", "metrics": {"items": [
        {"name": "a:8088", "status": {"health": 0, "metrics": {"errorCount": 1}}},
        {"name": "b:8088", "status": {"health": 0, "metrics": {"errorCount": 0}}},
    ]}}

    assert status_reason(status) == "a:8088: 1 send error(s)"
    assert status_reason({"health": "Green"}) == "" and status_reason(None) == ""


def test_health_values_in_every_form_the_api_uses():
    assert [level_of(v) for v in ("Green", "yellow", "RED", 0, 1, 2, 1.6)] == [0, 1, 2, 0, 1, 2, 2]
    assert [level_of(v) for v in (None, "", "weird", True, {})] == [None] * 5


def test_unhealthy_parts_come_from_the_metric():
    client = _tenant(
        {"g": ["n1"]}, inputs=[_item("in", "Red")], outputs=[_item("lb", "Red", type="splunk_lb")],
        metric={"g": {
            "inputs": {"syslog:in": 2, "syslog:in:udp": 2, "syslog:in:tcp": 0},
            "outputs": {"splunk_lb:lb:10.1.1.1:9997": 2, "splunk_lb:lb:10.1.1.2:9997": 0},  # no row of its own
        }},
    )

    rows = _rows(_hc(["-g", "g", "--no-by-node"], client))

    assert rows["in"]["parts"] == {"udp": "Red"}
    assert rows["lb"]["health"] == "Red" and rows["lb"]["parts"] == {"10.1.1.1:9997": "Red"}


def test_a_router_is_explained_by_the_destinations_it_sends_to():
    router = {"id": "rt", "type": "router", "rules": [{"output": "bad"}, {"output": "good"}]}
    client = _tenant(
        {"g": ["n1"]}, outputs=[router, _item("bad", type="splunk_hec"), _item("good", type="splunk_hec")],
        metric={"g": {"outputs": {"router:rt": 1, "splunk_hec:bad": 2, "splunk_hec:good": 0}}},
        per_node={"n1": {"outputs": [{"id": "rt", "status": {"health": "Yellow"}},
                                     {"id": "bad", "status": {"health": "Red", "error": {"message": "blocked"}}}]}},
    )

    rows = _rows(_hc(["-g", "g"], client))

    assert rows["rt"]["message"] == "Routes to unhealthy destination(s): bad (Red)"


def test_the_default_pointer_destination_counts_as_healthy():
    client = _tenant({"g": ["n1"]}, outputs=[{"id": "default", "type": "default", "status": {}}])

    data = json.loads(_hc(["-g", "g", "--summary"], client).stdout)

    assert data["summary"]["destinations"]["healthy"] == 1 and data["summary"]["destinations"]["no_metrics"] == 0


# ---------------------------------------------------------------------------
# Things the Sources / Destinations lists do not show
# ---------------------------------------------------------------------------


def test_sources_inside_packs_are_reported_with_their_pack():
    client = _tenant(
        {"g": ["n1"]}, inputs=[_item("a", "Green")], packs=["other", "my.pack", "my"],
        metric={"g": {"inputs": {"syslog:a": 0, "eventhub:my.pack.hub": 2, "http:other.fine": 0}}},
        per_node={"n1": {"p/my.pack/inputs": [
            {"id": "hub", "status": {"health": "Red", "error": {"message": "getaddrinfo ENOTFOUND"}}}]}},
    )

    data = json.loads(_hc(["-g", "g", "--summary"], client).stdout)

    (row,) = data["unhealthy"]
    assert (row["pack"], row["id"], row["type"], row["kind"]) == ("my.pack", "hub", "eventhub", "source")
    assert row["message"] == "getaddrinfo ENOTFOUND" and row["nodes_affected"] == ["n1"]
    assert data["summary"]["pack_sources"] == {"total": 2, "healthy": 1, "warning": 0, "critical": 1}
    assert data["summary"]["sources"]["total"] == 1  # the group's own list is counted separately


def test_failing_scheduled_collectors_are_reported_with_the_task_error():
    jobs = [
        _run("100.1.scheduled.broken", "broken", failed=1),
        _run("200.2.scheduled.broken", "broken", failed=1, count=2),          # the latest run
        _run("300.3.adhoc.broken", "broken", run_type="adhoc"),                # ad hoc runs are ignored
        _run("400.4.scheduled.recovered", "recovered"),                        # newest run succeeded
        _run("500.5.scheduled.pk.inpack", "pk.inpack", failed=1),
    ]
    errors = {"200.2.scheduled.broken": [{"taskId": "t", "error": {
        "name": "AuthenticationError", "message": "Login failed",
        "reason": {"message": "http error", "details": {
            "statusCode": 400, "host": "api.example.com", "path": "/token", "response": '{"error":"invalid_grant"}'}}}}]}
    client = _tenant(
        {"g": ["n1"]}, inputs=[_item("a", "Green")], packs=["pk"], jobs=jobs, job_errors=errors,
        saved=[{"id": "broken", "type": "collection"}, {"id": "recovered", "type": "collection"},
               {"id": "script1", "type": "executor"}],
        metric={"g": {"inputs": {"syslog:a": 0, "collection:broken": 2, "collection:recovered": 2,
                                 "collection:pk.inpack": 2, "collection:quiet": 0}}},
    )

    result = _hc(["-g", "g", "--summary"], client)
    data = json.loads(result.stdout)

    rows = {r["id"]: r for r in data["unhealthy"]}
    assert set(rows) == {"broken", "inpack"}
    assert rows["broken"] == {
        "group": "g", "kind": "collector", "id": "broken", "type": "rest", "health": "Red",
        "message": 'AuthenticationError: Login failed; HTTP 400 from api.example.com/token: {"error":"invalid_grant"}',
        "failed_tasks": 1, "last_run": "2026-12-08T04:20:00Z", "schedule": "*/5 * * * *",
        "job_id": "200.2.scheduled.broken",
    }
    assert rows["inpack"]["pack"] == "pk" and rows["inpack"]["message"] == "1 of 1 task(s) failed in the last scheduled run"
    assert data["summary"]["collectors"] == {"total": 2, "failing": 1}
    assert data["summary"]["pack_collectors"] == {"failing": 1}
    assert "g: 2 unhealthy: 2 collector(s)" in result.stderr
    # A failing collector alone is enough to fail a script...
    assert _hc(["-g", "g", "--fail-on-unhealthy"], client).exit_code == 2
    # ...unless collectors are left out.
    quiet = _hc(["-g", "g", "--fail-on-unhealthy", "--no-collectors"], client)
    assert quiet.exit_code == 0 and json.loads(quiet.stdout) == []


def test_a_collector_with_no_run_left_is_reported_only_while_still_scheduled():
    """The metric keeps its last value, so check the collector still exists and is enabled."""
    client = _tenant(
        {"g": ["n1"]}, inputs=[_item("a", "Green")], packs=["pk"],
        saved=[{"id": "daily", "type": "collection", "schedule": {"enabled": True, "cronSchedule": "0 2 * * *"}},
               {"id": "paused", "type": "collection", "schedule": {"enabled": False}}],
        pack_saved={"pk": [{"id": "nightly", "type": "collection", "schedule": {"enabled": True, "cronSchedule": "0 3 * * *"}}]},
        metric={"g": {"inputs": {"syslog:a": 0, "collection:daily": 2, "collection:paused": 2,
                                 "collection:deleted": 2, "collection:pk.nightly": 2, "collection:pk.removed": 2}}},
    )

    rows = {(r.get("pack"), r["id"]): r for r in json.loads(_hc(["-g", "g"], client).stdout)}

    assert set(rows) == {(None, "daily"), ("pk", "nightly")}
    assert rows[(None, "daily")]["schedule"] == "0 2 * * *" and "job_id" not in rows[(None, "daily")]
    assert "no longer in the job list" in rows[(None, "daily")]["message"]


# ---------------------------------------------------------------------------
# When the metric cannot answer
# ---------------------------------------------------------------------------


def test_falls_back_to_node_status_when_the_metric_cannot_be_read():
    client = _tenant(
        {"g": ["n1", "n2"]}, inputs=[_item("a"), _item("b")], metric_error=httpx.ReadTimeout("timed out"),
        jobs=[_run("9.1.scheduled.c1", "c1", failed=1)],
        per_node={"n1": {"inputs": [_item("a", "Green"), _item("b", "Red")]},
                  "n2": {"inputs": [_item("a", "Green"), _item("b", "Green")]}},
    )

    result = _hc(["-g", "g", "--summary", "--no-by-node"], client)  # nodes are asked regardless

    data = json.loads(result.stdout)
    assert [(r["kind"], r["id"]) for r in data["unhealthy"]] == [("source", "b"), ("collector", "c1")]
    assert data["unhealthy"][0]["nodes_affected"] == ["n1"]
    assert data["summary"]["sources"]["healthy"] == 1 and data["summary"]["sources"]["critical"] == 1
    assert "The health metric could not be read" in result.stderr


def test_a_group_the_metric_has_nothing_for_is_asked_node_by_node():
    """No rows at all is "not measured", never "all healthy"."""
    answering = _tenant({"g": ["n1"]}, inputs=[_item("a")], metric={},
                        per_node={"n1": {"inputs": [_item("a", "Green")]}})
    silent = _tenant({"g": ["n1"]}, inputs=[_item("a")], metric={})

    ok = _hc(["-g", "g", "--summary", "--fail-on-unhealthy"], answering)
    unknown = _hc(["-g", "g", "--summary", "--fail-on-unhealthy"], silent)

    assert ok.exit_code == 0 and json.loads(ok.stdout)["healthy"] is True
    assert "The health metric has no data for 'g'" in ok.stderr
    assert unknown.exit_code == 3 and json.loads(unknown.stdout)["healthy"] is None
    assert "No health data for any source or destination in 'g'" in unknown.stderr
    assert "all healthy" not in unknown.stderr


def test_nothing_measured_is_never_healthy():
    """Connected nodes, nothing active in the group's own lists, no metric: unknown, not fine."""
    client = _tenant({"g": ["n1"]}, outputs=[{"id": "default", "type": "default"}], metric={})

    result = _hc(["-g", "g", "--summary", "--fail-on-unhealthy"], client)
    data = json.loads(result.stdout)

    assert data["healthy"] is None and result.exit_code == 3
    assert any("/api/v1/w/n1/system/status/inputs" in c for c in client.calls)  # the node was asked
    assert "'g' has no active source or destination with health data; this is not a healthy result." in result.stderr


def test_a_group_that_runs_only_pack_items_is_measured_through_its_nodes():
    """The group lists nothing of its own, so only the nodes know about the pack's sources."""
    client = _tenant(
        {"g": ["n1"]}, outputs=[{"id": "default", "type": "default"}], metric={}, packs=["mypack"],
        per_node={"n1": {"p/mypack/inputs": [_item("feed", "Green")]}},
    )

    data = json.loads(_hc(["-g", "g", "--summary"], client).stdout)

    assert data["healthy"] is True
    assert data["summary"]["pack_sources"] == {"total": 1, "healthy": 1, "warning": 0, "critical": 0}


def test_without_the_metric_pack_items_are_checked_on_the_nodes_too():
    client = _tenant(
        {"g": ["n1"]}, inputs=[_item("ok")], packs=["mypack"], metric_error=httpx.ReadTimeout("timed out"),
        per_node={"n1": {"inputs": [_item("ok", "Green")], "p/mypack/inputs": [_item("broken", "Red")]}},
    )

    result = _hc(["-g", "g", "--no-collectors"], client)

    (row,) = json.loads(result.stdout)
    assert (row["id"], row["pack"], row["health"], row["nodes_affected"]) == ("broken", "mypack", "Red", ["n1"])


def test_without_the_metric_a_group_with_many_packs_says_what_it_left_out(monkeypatch):
    monkeypatch.setattr("cribl_cli.utils.io_health.NODE_REQUEST_MAX", 6)
    client = _tenant(
        {"g": ["n1", "n2"]}, inputs=[_item("ok")], packs=["p1", "p2"], metric_error=httpx.ReadTimeout("timed out"),
        per_node={n: {"inputs": [_item("ok", "Green")], "p/p1/inputs": [_item("broken", "Red")]} for n in ("n1", "n2")},
    )

    capped = _hc(["-g", "g", "--summary", "--no-collectors"], client)
    asked = _hc(["-g", "g", "--summary", "--no-collectors", "--by-node"], client)

    assert json.loads(capped.stdout)["unhealthy"] == []
    assert ("inside the 2 pack(s) of 'g' were not checked: without the health metric that takes at least 12 requests"
            in capped.stderr)
    # What was left out was not measured by anything: that is not "healthy".
    assert json.loads(capped.stdout)["healthy"] is None
    assert "'g' was only partly checked (see the warnings above); this is not a healthy result." in capped.stderr
    assert _hc(["-g", "g", "--no-collectors", "--fail-on-unhealthy"], client).exit_code == 3
    assert [r["id"] for r in json.loads(asked.stdout)["unhealthy"]] == ["broken"]  # --by-node checks them anyway


def test_a_pack_a_node_does_not_have_is_not_an_unreachable_node():
    client = _tenant(
        {"g": ["n1"]}, inputs=[_item("ok")], packs=["mypack"], metric_error=httpx.ReadTimeout("timed out"),
        per_node={"n1": {"inputs": [_item("ok", "Green")]}}, fail_packs=("mypack",),
    )

    result = _hc(["-g", "g", "--summary", "--no-collectors"], client)

    # A 404 is the node saying it has no such pack: nothing of it runs there,
    # so the rest of the check still stands.
    assert json.loads(result.stdout)["healthy"] is True
    assert "Pack(s) the leader lists that are not on every node: mypack (n1)." in result.stderr
    assert "Could not read" not in result.stderr

    # Any other 404 (the leader's, for a node that has gone) is a pack that was not read.
    lost = _tenant(
        {"g": ["n1"]}, inputs=[_item("ok")], packs=["mypack"], metric_error=httpx.ReadTimeout("timed out"),
        per_node={"n1": {"inputs": [_item("ok", "Green")]}}, lost_packs=("mypack",),
    )
    result = _hc(["-g", "g", "--summary", "--no-collectors"], lost)
    assert json.loads(result.stdout)["healthy"] is None
    assert "Could not read the status of pack(s): mypack (n1)." in result.stderr and "not on every node" not in result.stderr


def test_without_the_metric_a_node_or_pack_that_does_not_answer_leaves_the_verdict_open():
    """Judged from its nodes alone, a group is only as checked as its nodes were."""
    answers = {n: {"inputs": [_item("ok", "Green")], "p/pk/inputs": [_item("feed", "Green")]} for n in ("n1", "n2")}
    down = httpx.ReadTimeout("timed out")
    whole = _tenant({"g": ["n1", "n2"]}, inputs=[_item("ok")], packs=["pk"], metric_error=down, per_node=answers)
    no_node = _tenant({"g": ["n1", "n2"]}, inputs=[_item("ok")], packs=["pk"], metric_error=down, per_node=answers,
                      fail_nodes=("n2",))
    no_pack = _tenant({"g": ["n1", "n2"]}, inputs=[_item("ok")], packs=["pk"], metric_error=down, per_node=answers,
                      slow_packs=(("n2", "pk"),))
    args = ["-g", "g", "--summary", "--no-collectors"]

    assert json.loads(_hc(args, whole).stdout)["healthy"] is True
    for client, said in ((no_node, "Could not read per-node status from: n2"),
                         (no_pack, "Could not read the status of pack(s): pk (n2).")):
        result = _hc(args, client)
        assert json.loads(result.stdout)["healthy"] is None, said
        assert said in result.stderr and "'g' was only partly checked" in result.stderr


def test_a_node_that_did_not_answer_is_not_counted_among_those_reporting_healthy():
    """ "All nodes report it healthy" is only said when every node answered."""
    def tenant(**kwargs):
        return _tenant({"g": ["n1", "n2"]}, packs=["pk"], inputs=[_item("ok", "Green")],
                       metric={"g": {"inputs": {"syslog:ok": 0, "syslog:pk.src": 2}}},
                       per_node={"n1": {"p/pk/inputs": [_item("src", "Green")]}}, **kwargs)

    (unread,) = json.loads(_hc(["-g", "g"], tenant(slow_packs=(("n2", "pk"),))).stdout)
    (absent,) = json.loads(_hc(["-g", "g"], tenant(fail_packs=(("n2", "pk"),))).stdout)
    both = {"n1": {"p/pk/inputs": [_item("src", "Green")]}, "n2": {"p/pk/inputs": [_item("src", "Green")]}}
    (recovered,) = json.loads(_hc(["-g", "g"], _tenant(
        {"g": ["n1", "n2"]}, packs=["pk"], inputs=[_item("ok", "Green")],
        metric={"g": {"inputs": {"syslog:ok": 0, "syslog:pk.src": 2}}}, per_node=both)).stdout)

    assert unread["nodes_total"] == 2 and unread["nodes_affected"] == []
    assert unread["message"] == ("Unhealthy within the last 5 minutes. 1 node(s) report it healthy right now; "
                                 "could not read: n2.")
    assert "but the 1 node(s) that run it report it healthy right now" in absent["message"]  # n2 has no such pack
    assert "but all 2 node(s) report it healthy right now" in recovered["message"]


def test_a_pack_item_whose_id_contains_a_colon_is_one_item():
    """The nodes name the pack's items; the metric row is matched to that name, not cut at ":"."""
    client = _tenant(
        {"g": ["n1"]}, packs=["pk"], inputs=[_item("ok", "Green")],
        metric={"g": {"inputs": {"syslog:ok": 0, "syslog:pk.a:b": 2, "syslog:pk.a:b:udp": 1, "syslog:pk.c:tcp": 1}}},
        per_node={"n1": {"p/pk/inputs": [
            {"id": "a:b", "type": "syslog", "status": {"health": "Red", "error": {"message": "boom"}}},
            _item("c", "Yellow"),
        ]}},
    )

    data = json.loads(_hc(["-g", "g", "--summary"], client).stdout)

    rows = {r["id"]: r for r in data["unhealthy"]}
    assert sorted(rows) == ["a:b", "c"]  # not also an item "a" with a part "b"
    assert rows["a:b"]["message"] == "boom" and rows["a:b"]["parts"] == {"udp": "Yellow"}
    assert rows["c"]["parts"] == {"tcp": "Yellow"}
    assert data["summary"]["pack_sources"] == {"total": 2, "healthy": 0, "warning": 1, "critical": 1}


def test_what_only_the_metric_knows_is_counted_in_the_summary():
    """A project subscription is in no list and no pack: its row and the counts still agree."""
    client = _tenant({"g": ["n1"]}, inputs=[_item("ok", "Green")], metric={"g": {"inputs": {
        "syslog:ok": 0, "subscription:net:team": 2, "subscription:quiet:team": 0,
    }}})

    data = json.loads(_hc(["-g", "g", "--summary"], client).stdout)

    assert [(r["id"], r["health"]) for r in data["unhealthy"]] == [("net", "Red")]
    assert data["summary"]["unlisted_sources"] == {"total": 2, "healthy": 1, "warning": 0, "critical": 1}
    assert data["summary"]["sources"]["total"] == 1 and data["summary"]["sources"]["critical"] == 0
    critical = sum(data["summary"][k]["critical"] for k in ("sources", "pack_sources", "unlisted_sources"))
    assert critical == len(data["unhealthy"])

    # It is health data like any other: a group with nothing else is measured, and fine.
    only = _tenant({"g": ["n1"]}, metric={"g": {"inputs": {"subscription:quiet:team": 0}}})
    data = json.loads(_hc(["-g", "g", "--summary"], only).stdout)
    assert data["healthy"] is True and data["warnings"] == []
    assert data["summary"]["unlisted_sources"] == {"total": 1, "healthy": 1, "warning": 0, "critical": 0}


def test_a_red_pack_item_is_not_hidden_behind_a_green_one_whose_id_it_extends():
    """Until a node names a pack's items, "a:b" looks like part "b" of "a"."""
    client = _tenant(
        {"g": ["n1"]}, packs=["pk"], inputs=[_item("ok", "Green")],
        metric={"g": {"inputs": {"syslog:ok": 0, "syslog:pk.a": 0, "syslog:pk.a:b": 2}}},
        per_node={"n1": {"p/pk/inputs": [_item("a", "Green"), _item("a:b", "Red")]}},
    )

    asked = json.loads(_hc(["-g", "g", "--summary"], client).stdout)
    unasked = json.loads(_hc(["-g", "g", "--summary", "--no-by-node"], client).stdout)

    assert [(r["id"], r["health"], r["nodes_affected"]) for r in asked["unhealthy"]] == [("a:b", "Red", ["n1"])]
    assert asked["summary"]["pack_sources"] == {"total": 2, "healthy": 1, "warning": 0, "critical": 1}
    # Without the nodes the two cannot be told apart, but the Red one is still reported.
    assert unasked["healthy"] is False
    assert [(r["id"], r["health"], r["parts"]) for r in unasked["unhealthy"]] == [("a", "Red", {"b": "Red"})]


def test_a_pack_list_that_cannot_be_read_is_said_and_never_passes_for_no_packs():
    def tenant(**kwargs):
        return _tenant({"g": ["n1"]}, packs=["pk"], packs_error=httpx.ReadTimeout("timed out"),
                       per_node={"n1": {"inputs": [_item("s1", "Green")], "p/pk/inputs": [_item("x", "Red")]}}, **kwargs)

    said = "The packs of 'g' could not be listed (timed out)"
    args = ["-g", "g", "--summary", "--no-collectors"]

    # Where the nodes are the verdict (no metric, or --by-node) the packs went unchecked.
    for client, extra in ((tenant(inputs=[_item("s1")], metric_error=httpx.ReadTimeout("timed out")), []),
                          (tenant(inputs=[_item("s1", "Green")]), ["--by-node"])):
        result = _hc([*args, *extra, "--fail-on-unhealthy"], client)
        assert json.loads(result.stdout)["healthy"] is None and result.exit_code == 3, extra
        assert said in result.stderr and "'g' was only partly checked" in result.stderr

    # With the metric, what it flags is still reported, under its metric name.
    result = _hc(args, tenant(inputs=[_item("s1", "Green")], metric={"g": {"inputs": {"syslog:s1": 0, "syslog:pk.x": 2}}}))
    data = json.loads(result.stdout)
    assert [(r["id"], r["health"]) for r in data["unhealthy"]] == [("pk.x", "Red")] and said in result.stderr


def test_by_node_with_a_node_that_does_not_answer():
    """Asked to check every node, a node that stays silent leaves the check
    incomplete; and it is not then asked about every pack, one timeout each."""
    packs = [f"pk{i}" for i in range(16)]
    client = _tenant({"g": ["n1", "hung"]}, packs=packs, inputs=[_item("s1", "Green")], fail_nodes=("hung",),
                     per_node={"n1": {"inputs": [_item("s1", "Green")]}})

    default = _hc(["-g", "g", "--summary", "--fail-on-unhealthy"], client)
    asked = _hc(["-g", "g", "--summary", "--by-node", "--fail-on-unhealthy"], client)

    assert json.loads(default.stdout)["healthy"] is True and default.exit_code == 0  # the metric's verdict
    assert json.loads(asked.stdout)["healthy"] is None and asked.exit_code == 3
    assert "Could not read per-node status from: hung" in asked.stderr and "pack(s)" not in asked.stderr
    to_hung = [c for c in client.calls if "/w/hung/" in c]
    assert 1 <= len(to_hung) <= 8, len(to_hung)  # not 2 x (1 + 16): only what was already under way
    assert len([c for c in client.calls if "/w/n1/" in c]) == 2 * (1 + 16)


def test_nodes_on_one_config_version_are_not_all_asked_about_empty_packs():
    """Most packs hold no source or destination. One node per config version
    says which do; only those are then asked about on the others."""
    packs = [f"pk{i}" for i in range(16)]
    answers = {n: {"inputs": [_item("s1", "Green")], "p/pk3/inputs": [_item("feed", "Green")]}
               for n in ("n1", "n2", "n3", "old")}
    answers["n3"]["p/pk3/inputs"] = [_item("feed", "Red")]  # unhealthy on a node that is not asked first
    client = _tenant({"g": ["n1", "n2", "n3", "old"]}, packs=packs, inputs=[_item("s1", "Green")], per_node=answers,
                     versions={"n1": "abc1234", "n2": "abc1234", "n3": "abc1234", "old": "0000000"})

    data = json.loads(_hc(["-g", "g", "--summary", "--by-node"], client).stdout)

    (row,) = data["unhealthy"]
    assert (row["pack"], row["id"], row["health"], row["nodes_affected"]) == ("pk3", "feed", "Red", ["n3"])
    assert row["nodes_total"] == 4 and sorted(row["node_health"]) == ["n1", "n2", "n3", "old"]
    asked = {n: len([c for c in client.calls if f"/w/{n}/" in c]) for n in ("n1", "n2", "n3", "old")}
    everything = 2 * (1 + 16)  # sources and destinations: its own, and each pack's
    # n2 and n3: their own, and the one pack and kind n1 found something in.
    assert asked == {"n1": everything, "n2": 2 + 1, "n3": 2 + 1, "old": everything}


def test_a_node_asked_first_that_cannot_say_does_not_speak_for_the_others():
    answers = {n: {"inputs": [_item("s1", "Green")], "p/pk/inputs": [_item("feed", "Red")]} for n in ("n1", "n2")}
    client = _tenant({"g": ["n1", "n2"]}, packs=["pk"], inputs=[_item("s1", "Green")], per_node=answers,
                     versions={"n1": "abc1234", "n2": "abc1234"}, slow_packs=(("n1", "pk"),))

    result = _hc(["-g", "g", "--summary", "--by-node"], client)

    # n1 timed out on the pack, so n2 was asked anyway, and found it.
    (row,) = json.loads(result.stdout)["unhealthy"]
    assert (row["pack"], row["id"], row["nodes_affected"]) == ("pk", "feed", ["n2"])
    assert "Could not read the status of pack(s): pk (n1)." in result.stderr


def test_by_node_asks_about_packs_too():
    """--by-node means every node is asked whatever the metric says: that includes what is in packs."""
    client = _tenant(
        {"g": ["n1"]}, packs=["pk"], inputs=[_item("ok", "Green")],
        metric={"g": {"inputs": {"syslog:ok": 0, "syslog:pk.src": 0}}},
        per_node={"n1": {"inputs": [_item("ok", "Green")], "p/pk/inputs": [_item("src", "Red")]}},
    )

    assert json.loads(_hc(["-g", "g"], client).stdout) == []
    (row,) = json.loads(_hc(["-g", "g", "--by-node"], client).stdout)
    assert (row["pack"], row["id"], row["health"], row["nodes_affected"]) == ("pk", "src", "Red", ["n1"])


def test_by_node_asks_the_nodes_even_when_the_metric_is_all_green():
    """A node that turned Red since the metric last heard from it is only caught by asking it."""
    client = _tenant(
        {"g": ["n1", "n2"]}, inputs=[_item("src", "Green")],
        per_node={"n1": {"inputs": [_item("src", "Red")]}, "n2": {"inputs": [_item("src", "Green")]}},
    )

    default = _hc(["-g", "g"], client)
    asked = _hc(["-g", "g", "--by-node"], client)

    assert json.loads(default.stdout) == []  # the metric alone: nothing flagged, no node asked
    (row,) = json.loads(asked.stdout)
    assert (row["id"], row["health"], row["nodes_affected"]) == ("src", "Red", ["n1"])


def test_nodes_that_share_a_hostname_are_told_apart():
    client = _tenant(
        {"g": ["id-1", "id-2"]}, inputs=[_item("src", "Red")],
        hostnames={"id-1": "localhost.localdomain", "id-2": "localhost.localdomain"},
        per_node={
            "id-1": {"inputs": [{"id": "src", "type": "syslog",
                                 "status": {"health": "Red", "error": {"message": "broken on id-1"}}}]},
            "id-2": {"inputs": [_item("src", "Green")]},
        },
    )

    (row,) = json.loads(_hc(["-g", "g"], client).stdout)

    assert row["nodes_total"] == 2 and row["nodes_affected"] == ["localhost.localdomain (id-1)"]
    assert row["node_health"] == {"localhost.localdomain (id-1)": "Red", "localhost.localdomain (id-2)": "Green"}
    assert row["message"] == "broken on id-1"


def test_a_collector_never_lends_its_health_to_a_source_of_the_same_id():
    assert match_levels({"syslog:foo": 0, "collection:foo": 2}, [{"id": "foo", "type": "syslog"}]) == {"foo": 0}


def test_ids_that_contain_a_colon_are_matched_whole():
    items = [{"id": "a:b", "type": "syslog"}, {"id": "a", "type": "syslog"}]

    assert match_levels({"syslog:a:b": 2, "syslog:a": 0}, items) == {"a:b": 2, "a": 0}
    assert match_levels({"syslog:a:UDP 0.0.0.0:514": 1}, items) == {"a:b": None, "a": 1}  # a part of "a"

    client = _tenant({"g": ["n1"]}, inputs=[_item("a:b", "Red")], per_node={"n1": {"inputs": [_item("a:b", "Red")]}})
    (row,) = json.loads(_hc(["-g", "g"], client).stdout)
    assert row["id"] == "a:b" and row["nodes_affected"] == ["n1"]


def test_the_newest_run_is_found_by_number_not_by_text():
    """"...100.10.x" is later than "...100.9.x", though it sorts first as text."""
    client = _tenant(
        {"g": ["n1"]}, metric={"g": {"inputs": {"collection:c1": 2}}},
        jobs=[_run("100.9.scheduled.c1", "c1", failed=1), _run("100.10.scheduled.c1", "c1", failed=0)],
        saved=[{"id": "c1", "type": "collection", "schedule": {"enabled": True}}],
    )

    assert json.loads(_hc(["-g", "g"], client).stdout) == []  # the newest run succeeded


def test_last_error_is_taken_from_a_failing_part_when_the_item_has_none():
    status = {"health": "Red", "metrics": {"items": [{
        "name": "splunk.example.com:9997",
        "status": {"health": "Red", "error": {"message": "connection refused",
                                              "details": {"throttledLatestSeen": "2026-12-05T11:41:55.093Z"}}},
    }]}}
    client = _tenant({"g": ["n1"]}, outputs=[{"id": "out", "type": "splunk_lb", "status": {"health": "Red"}}],
                     per_node={"n1": {"outputs": [{"id": "out", "type": "splunk_lb", "status": status}]}})

    (row,) = json.loads(_hc(["-g", "g"], client).stdout)

    assert row["last_error"] == "2026-12-05T11:41:55Z" and "connection refused" in row["message"]


def test_a_group_that_cannot_be_read_is_an_error_not_an_empty_result():
    client = _tenant({"g": ["n1"], "h": ["n2"]}, inputs=[_item("r", "Red")])
    inner = client.get.side_effect

    def fake_get(url, **kwargs):
        if url.startswith("/api/v1/m/g/system/"):
            raise httpx.HTTPStatusError("404", request=MagicMock(), response=MagicMock(status_code=404, text=""))
        return inner(url, **kwargs)
    client.get.side_effect = fake_get

    one = _hc(["-g", "g"], client)
    every = _hc(["--no-by-node"], client)

    assert one.exit_code == 1  # the group asked for could not be read
    assert every.exit_code == 0 and [r["group"] for r in json.loads(every.stdout)] == ["h"]
    assert "Group 'g' could not be read" in every.stderr


def test_disconnected_nodes_do_not_count():
    client = _tenant({"g": ["gone"]}, inputs=[_item("a", "Green")], disconnected=("gone",),
                     saved=[{"id": "c1", "type": "collection"}, {"id": "c2", "type": "collection"}])

    result = _hc(["-g", "g", "--summary"], client)
    data = json.loads(result.stdout)

    assert data["nodes"] == 0 and data["healthy"] is None  # its only node is disconnected
    assert data["nodes_disconnected"] == 1
    assert "no connected nodes (1 disconnected: gone)" in result.stderr
    assert data["summary"]["collectors"] == {"total": 2, "failing": 0}


def test_a_partly_disconnected_group_says_which_nodes_were_left_out():
    """Two of three nodes answering is not the same as a three-node group being fine."""
    client = _tenant({"g": ["n1", "n2", "lost"]}, inputs=[_item("a", "Green")], disconnected=("lost",))

    result = _hc(["-g", "g", "--summary"], client)
    data = json.loads(result.stdout)

    assert (data["nodes"], data["nodes_disconnected"], data["healthy"]) == (2, 1, True)
    assert data["warnings"] == ["1 of 3 node(s) in 'g' are disconnected (lost) and are not part of this check."]
    assert "g: all healthy (1 active sources, 0 active destinations, 2 node(s), 1 more disconnected)." in result.stderr


def test_collector_error_text():
    assert job_error_text({"name": "FatalTaskError", "message": "fatal", "reason": {
        "message": "Failed to parse discover result", "reason": {"message": "Failed to parse discover result"}}},
    ) == "FatalTaskError: fatal; Failed to parse discover result"
    assert job_error_text(None) == ""


# ---------------------------------------------------------------------------
# The same health everywhere else it is shown
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("cmd,key,typ", [("sources", "inputs", "syslog"), ("destinations", "outputs", "splunk_hec")])
def test_list_and_get_show_the_groups_health_not_the_leaders_status(cmd, key, typ):
    listed = [
        {"id": "x1", "type": typ, "status": {"health": "Red", "metrics": {"stale": 1}}},   # another group's status
        {"id": "x2", "type": typ, "status": {"health": "Green"}},
        {"id": "off", "type": typ, "disabled": True, "status": {"health": "Red"}},
        {"id": "new", "type": typ},
    ]
    client = _tenant({"g": ["n1"]}, **{key: listed},
                     metric={"g": {key: {f"{typ}:x1": 0, f"{typ}:x2": 1, f"{typ}:x2:part": 2}}})
    inner = client.get.side_effect

    def fake_get(url, **kwargs):
        if url.endswith(f"/system/{key}/x2"):  # single item: the leader's own view, always Green
            return _resp({"items": [{"id": "x2", "type": typ, "status": {"health": "Green"}}]})
        return inner(url, **kwargs)
    client.get.side_effect = fake_get

    with patch(f"cribl_cli.commands.{cmd}.get_client", return_value=client):
        items = {i["id"]: i for i in json.loads(_invoke([cmd, "list", "-g", "g"]).output)["items"]}
        one = json.loads(_invoke([cmd, "get", "x2", "-g", "g"]).output)

    assert items["x1"]["status"] == {"health": "Green"}
    assert items["x2"]["status"] == {"health": "Yellow"}  # its own row, not its worst part
    assert "status" not in items["off"]                   # disabled: runs nowhere
    assert items["new"]["status"] == {"health": "No Metrics"}
    assert one["status"] == {"health": "Yellow"}


def test_list_still_works_when_the_metric_cannot_be_read():
    client = _tenant({"g": ["n1"]}, inputs=[_item("a", "Green")], metric_error=httpx.ReadTimeout("timed out"))

    with patch("cribl_cli.commands.sources.get_client", return_value=client):
        result = _invoke(["sources", "list", "-g", "g"])

    assert result.exit_code == 0
    assert json.loads(result.output)["items"][0]["status"]["health"] == "Unknown"


def test_overview_counts_red_from_the_metric():
    client = _tenant(
        {"g": ["n1"], "h": ["n2"]},
        inputs=[_item("shared", "Red"), _item("b", "Green")],  # the leader's list says Red in both groups
        metric={"g": {"inputs": {"syslog:shared": 2, "syslog:b": 0}},
                "h": {"inputs": {"syslog:shared": 0, "syslog:b": 0}}},
    )

    with patch("cribl_cli.commands.overview.get_client", return_value=client):
        summary = json.loads(_invoke(["overview", "summary", "--json"]).output)
        by_type = json.loads(_invoke(["overview", "sources", "-g", "h"]).stdout)

    details = {d["group"]: d for d in summary["details"]}
    assert details["g"]["sources_red"] == 1 and "sources_red" not in details["h"]
    assert by_type == [{"type": "syslog", "active": 2, "disabled": 0, "red": 0, "yellow": 0, "green": 2}]


def test_overview_by_type_still_counts_when_the_metric_cannot_be_read():
    """The counts by type do not depend on health; unknown health is null, never 0."""
    client = _tenant({"g": ["n1"]}, inputs=[_item("a"), _item("b")], outputs=[_item("o")],
                     metric_error=httpx.ReadTimeout("timed out"))

    with patch("cribl_cli.commands.overview.get_client", return_value=client):
        sources = _invoke(["overview", "sources", "-g", "g"])
        destinations = _invoke(["overview", "destinations", "-g", "g"])
        summary = _invoke(["overview", "summary"])

    assert sources.exit_code == 0 and destinations.exit_code == 0
    assert json.loads(sources.stdout) == [
        {"type": "syslog", "active": 2, "disabled": 0, "red": None, "yellow": None, "green": None}]
    assert "health could not be read (timed out)" in sources.stderr
    assert "Total: 2 active, 0 disabled, health unknown" in sources.stderr
    assert json.loads(destinations.stdout)[0]["red"] is None
    assert json.loads(summary.stdout)["health_error"] == "timed out"
    assert "health could not be read (timed out)" in summary.stderr


def test_health_report_names_the_groups_it_could_not_judge():
    """A group that cannot be read, has no health data or was half checked is not left out as if it were fine."""
    client = _tenant({"g": ["n1"], "h": ["n2"], "quiet": ["n3"], "half": ["n4", "n5"]}, inputs=[_item("a", "Green")],
                     metric={"h": {"inputs": {"syslog:a": 0}}},  # nothing measured for "quiet" and "half"
                     per_node={"n4": {"inputs": [_item("a", "Green")]}}, fail_nodes=("n5",))
    inner = client.get.side_effect

    def fake_get(url, **kwargs):
        if url.startswith("/api/v1/m/g/system/"):
            raise httpx.HTTPStatusError("404", request=MagicMock(), response=MagicMock(status_code=404, text=""))
        return inner(url, **kwargs)
    client.get.side_effect = fake_get

    with patch("cribl_cli.commands.health.get_client", return_value=client):
        data = json.loads(_invoke(["health", "report", "--skip-errors"]).stdout)
        text = _invoke(["health", "report", "--skip-errors", "--text"]).stdout

    io = data["io_summary"]
    assert io["g"]["healthy"] is None and "404" in io["g"]["error"]
    assert io["h"]["healthy"] is True and io["h"]["sources"]["green"] == 1
    assert io["quiet"]["healthy"] is None and "error" not in io["quiet"]
    assert io["half"]["healthy"] is None and io["half"]["sources"]["green"] == 1  # one node of two answered
    assert data["summary"]["groups_health_unknown"] == 3
    assert "[g] not checked: " in text and "[quiet] no health data" in text and "[half] only partly checked" in text
    assert "All sources and destinations are healthy." not in text
    assert "Nothing unhealthy in the groups that could be checked." in text


def test_the_reports_counts_per_group_add_up_to_its_unhealthy_items():
    """Packs and what only the metric knows are counted too; else `healthy: false` comes with all zeros."""
    client = _tenant(
        {"g": ["n1"]}, packs=["pk"], inputs=[_item("ok", "Green")],
        metric={"g": {"inputs": {"syslog:ok": 0, "syslog:pk.x": 2, "subscription:net:team": 1}}},
        per_node={"n1": {"inputs": [_item("ok", "Green")], "p/pk/inputs": [_item("x", "Red")]}},
    )

    with patch("cribl_cli.commands.health.get_client", return_value=client):
        data = json.loads(_invoke(["health", "report", "--skip-errors"]).stdout)

    io = data["io_summary"]["g"]
    assert io["healthy"] is False and (io["sources"]["red"], io["sources"]["yellow"]) == (0, 0)
    assert io["pack_sources"] == {"total": 1, "green": 0, "red": 1, "yellow": 0}
    assert io["unlisted_sources"] == {"total": 1, "green": 0, "red": 0, "yellow": 1}
    counted = sum(io[f"{where}{kind}"][colour] for where in ("", "pack_", "unlisted_")
                  for kind in ("sources", "destinations") for colour in ("red", "yellow"))
    counted += io["collectors"]["failing"] + io["pack_collectors"]["failing"]
    assert counted == data["summary"]["unhealthy_sources"] == len(data["unhealthy_io"]) == 2

