"""Health commands: unhealthy sources, destinations and collectors; the full report; CPU spikes."""
from __future__ import annotations

import re
import sys
import time as _time
from collections import Counter
from datetime import datetime, timezone

import click
import httpx

from cribl_cli.api.client import get_client
from cribl_cli.api.endpoint_factory import EndpointConfig, create_endpoints
from cribl_cli.api.endpoints.edge_nodes import (
    get_node_metrics,
    list_worker_logs,
    metrics_coverage,
    search_worker_log,
)
from cribl_cli.api.endpoints.system import get_system_info
from cribl_cli.api.endpoints.version import get_version_info, get_version_status
from cribl_cli.api.endpoints.workers import list_all_nodes, list_worker_groups
from cribl_cli.output.formatter import format_output, json_default_options
from cribl_cli.utils.concurrency import GROUP_WORKERS, map_concurrent, retry_once
from cribl_cli.utils.errors import DryRunAbort, handle_error
from cribl_cli.utils.io_health import METRIC_WINDOW_S, NODE_DETAIL_MAX, check_groups
from cribl_cli.utils.units import format_bytes as _format_bytes


@click.group("health", help="Check health of sources, destinations, collectors, and nodes.")
def health_group():
    pass


# Search and outpost groups are not Stream worker groups or Edge fleets: they
# have no sources or destinations of their own.
_NON_FLEET_TYPES = ("search", "outpost")
_WINDOW_MIN = METRIC_WINDOW_S // 60


def _affected(row: dict) -> str:
    if "nodes_total" not in row:
        return ""
    hosts = row.get("nodes_affected", [])
    label = f"{len(hosts)}/{row['nodes_total']}"
    if hosts and len(hosts) < row["nodes_total"]:
        label += ": " + ", ".join(hosts)
    return label


def _names(ids: list[str], limit: int = 8) -> str:
    return ", ".join(ids[:limit]) + (f", +{len(ids) - limit} more" if len(ids) > limit else "")


@health_group.command("check", help="Show unhealthy sources, destinations and collectors.")
@click.option("-g", "--group", default=None,
              help="Check one worker group or fleet (default: every group with connected nodes).")
@click.option("--all-groups", is_flag=True,
              help="Check every group with connected nodes. This is the default; the flag is kept for scripts.")
@click.option("--all", "show_all", is_flag=True, help="List every active item with its health, not just unhealthy ones.")
@click.option("--summary", "as_summary", is_flag=True,
              help="Output per-group counts, node count and warnings along with the unhealthy items.")
@click.option("--by-node/--no-by-node", "by_node", default=None,
              help="--by-node: ask every node about the group's sources and destinations and each pack's, "
                   "even when the health metric shows nothing wrong. That is 2 requests per node, 2 per "
                   "pack to one node of each config version, and 2 per node for each pack that has "
                   "sources or destinations; there is no cap, so name one group with -g. A node or pack "
                   "that does not answer then leaves the group not healthy. Default: nodes are asked only about "
                   f"what the metric flags, in groups of up to {NODE_DETAIL_MAX} nodes. --no-by-node: do "
                   "not ask them.")
@click.option("--no-collectors", is_flag=True,
              help="Leave scheduled collectors out: sources and destinations only.")
@click.option("--fail-on-unhealthy", is_flag=True,
              help="Exit 2 if anything is unhealthy, 3 if a checked group has no health data or "
                   "only part of it (no connected nodes, nothing measured, or a node, a pack or the "
                   "pack list that could not be read when the nodes were to settle it).")
@click.option("--table", "use_table", is_flag=True, help="Output as table.")
def health_check(group, all_groups, show_all, as_summary, by_node, no_collectors, fail_on_unhealthy, use_table):
    """Show what is unhealthy: sources, destinations and scheduled collectors.

    Prints a JSON list, one object per unhealthy item ([] when there are
    none); notes go to stderr. Without -g every group that has connected nodes
    is checked. Each item has:

    \b
      group, kind    kind is source, destination or collector
      id, type       plus pack when the item lives inside a pack
      health         Red or Yellow
      message        why, from the nodes' own status (or the collector's task error)
      nodes_affected / nodes_total / node_health   which nodes report it right now,
                     by hostname (with the node id where hostnames repeat)
      processes_affected   worker processes reporting it, summed over the
                     nodes that answered, e.g. "2/9"
      parts          unhealthy parts: a listener (udp) or a downstream host
      last_error     when the error was last seen (UTC)
      collectors:    failed_tasks, last_run and job_id of the last scheduled run

    What is unhealthy is decided by the last 5 minutes of the group's health
    metric (the one the UI draws its Critical / Warning counts from). When it
    flags anything in a group, each connected node is asked for its own status
    as well: that says where and why, and the worse of the two is reported. A
    group the metric shows as all green costs no node requests, so what turned
    unhealthy in the last moments is only caught with --by-node, which asks
    every node regardless, packs included. An empty nodes_affected means no
    node reports the item unhealthy at this moment: it was unhealthy within
    those 5 minutes.

    When the metric has nothing for a group, its nodes are asked instead, about
    the group's own items and each pack's. A group with no connected nodes,
    with nothing measured, or judged from its nodes when some of them or some
    packs could not be asked, has no (or partial) health data: that is a
    warning, never healthy ("healthy": null in --summary). Disconnected
    nodes cannot be checked; they are named in a warning and counted in
    nodes_disconnected. Use --summary for
    counts per group (an object with -g, a list otherwise) and
    --fail-on-unhealthy for a non-zero exit code.
    """
    try:
        if group and all_groups:
            raise click.UsageError("Pass either -g/--group or --all-groups, not both.")
        client = get_client()
        # Like the UI, only nodes that are currently connected are checked; the
        # ones the leader has lost are named in a warning.
        every_node = list_all_nodes(client)
        all_nodes = [n for n in every_node if not n.get("disconnected")]
        gone: dict[str, list[str]] = {}
        for n in every_node:
            if n.get("disconnected"):
                gone.setdefault(n["group"], []).append(n.get("hostname") or n.get("id") or "?")

        skipped: list[str] = []
        if group:
            targets = [group]
        else:
            with_nodes = {n["group"] for n in all_nodes}
            listed = [
                g["id"] for g in list_worker_groups(client).get("items", [])
                if isinstance(g, dict) and g.get("id") and g.get("type") not in _NON_FLEET_TYPES
            ]
            targets = [g for g in listed if g in with_nodes]
            skipped = [g for g in listed if g not in with_nodes]
            if not all_groups:
                click.echo(
                    f"No -g given; checking all {len(targets)} group(s) with connected nodes"
                    + (f": {_names(targets)}." if targets else "."), err=True,
                )
            if skipped:
                click.echo(
                    f"Skipping {len(skipped)} group(s) with no connected nodes: {_names(skipped)}.", err=True,
                )

        results = check_groups(
            client, [(g, [n for n in all_nodes if n["group"] == g]) for g in targets],
            node_detail=by_node, collectors=not no_collectors, disconnected=gone,
        )
        failed = [res for res in results if res.get("error")]
        if failed and (group or len(failed) == len(results)):
            raise failed[0]["_exception"]

        for res in results:
            for w in res["warnings"]:
                click.echo(f"Warning: {w}", err=True)

        unhealthy = [row for res in results for row in res["unhealthy"]]

        if as_summary:
            payload = [
                {k: v for k, v in res.items() if k != "items" and not k.startswith("_")} for res in results
            ]
            payload += [
                {"group": g, "nodes": 0, "nodes_disconnected": len(gone.get(g, [])), "healthy": None,
                 "skipped": "no connected nodes"}
                for g in skipped
            ]
            if use_table:
                rows = [
                    {
                        "group": r["group"], "nodes": r["nodes"],
                        "healthy": {True: "yes", False: "NO", None: "no data"}[r["healthy"]],
                        **{f"{short}_{c}": r["summary"][k][c]
                           for k, short in (("sources", "src"), ("destinations", "dst"))
                           for c in ("critical", "warning", "healthy", "no_metrics", "disabled")},
                        "collectors_failing": r["summary"]["collectors"]["failing"]
                                              + r["summary"]["pack_collectors"]["failing"],
                    }
                    for r in payload if r.get("summary")
                ]
                click.echo(format_output(rows, table=True))
            else:
                click.echo(format_output(payload[0] if group else payload))
        elif show_all:
            rows = [row for res in results for row in res["items"]]
            click.echo(format_output(rows, table=use_table))
        elif use_table:
            # A status message is rare; show the column only when one exists.
            show_message = any(r.get("message") for r in unhealthy)
            show_group = len(targets) != 1
            table_data = [
                {
                    **({"group": r["group"]} if show_group else {}),
                    "kind": r["kind"],
                    "id": f"{r['pack']}/{r['id']}" if r.get("pack") else r["id"],
                    "type": r["type"],
                    "health": r["health"],
                    "nodes": _affected(r),
                    **({"message": r.get("message", "")} if show_message else {}),
                }
                for r in unhealthy
            ]
            click.echo(format_output(table_data, table=True) if table_data else "(nothing unhealthy)")
        else:
            click.echo(format_output(unhealthy))

        # One-line verdict per group, on stderr so stdout stays parseable.
        for res in results:
            if res["healthy"] is None:
                continue
            s, d = res["summary"]["sources"], res["summary"]["destinations"]
            kinds = [r["kind"] for r in res["unhealthy"]]
            verdict = "all healthy" if not kinds else f"{len(kinds)} unhealthy: " + ", ".join(
                f"{kinds.count(k)} {k}(s)" for k in ("source", "destination", "collector") if k in kinds
            )
            click.echo(
                f"{res['group']}: {verdict} "
                f"({s['total'] - s['disabled']} active sources, "
                f"{d['total'] - d['disabled']} active destinations, {res['nodes']} node(s)"
                + (f", {res['nodes_disconnected']} more disconnected" if res["nodes_disconnected"] else "")
                + ").",
                err=True,
            )
        if not results:
            click.echo("No group has connected nodes, so there is no health data to report.", err=True)

        if fail_on_unhealthy:
            if unhealthy:
                sys.exit(2)
            if not results or any(res["healthy"] is None for res in results):
                sys.exit(3)
    except click.UsageError:
        raise
    except Exception as e:
        handle_error(e)


# ---------------------------------------------------------------------------
# health report — comprehensive environment health snapshot
# ---------------------------------------------------------------------------



def _node_memory(client, wid: str, total_mem: int) -> tuple[int, int, float | None]:
    """Return (total_mem, free_mem, mem_pct) for a node from its recent metrics.

    The worker list does not carry free memory, so it is read from the node's
    own metrics endpoint. No metrics is "unknown" (None), and so is a 404: a
    node that has no metrics endpoint at all (a Search worker) is not a
    failed read. Any other failure raises, so the caller can say what could
    not be read.
    """
    try:
        metrics = get_node_metrics(client, wid, duration_seconds=300)
    except httpx.HTTPStatusError as exc:
        if exc.response is not None and exc.response.status_code == 404:
            return total_mem, 0, None
        raise
    if not metrics:
        return total_mem, 0, None
    latest = metrics[-1]
    total_mem = latest.get("mem_total_bytes") or total_mem
    mem_used = latest.get("mem_used_bytes")
    if mem_used is None or not total_mem or total_mem <= 0:
        return total_mem, 0, None
    return total_mem, total_mem - mem_used, mem_used / total_mem * 100


def _describe(exc: BaseException) -> str:
    return str(exc)[:160] or type(exc).__name__


def _fetch_error(node: str, group: str, channel: str, message: str) -> dict:
    """A row for report["errors"]: something the report could not read."""
    return {"node": node, "group": group, "level": "fetch_error", "channel": channel,
            "time": "", "message": message[:200]}


def _fetch_all_nodes(client, group=None, with_memory: bool = True,
                     fetch_errors: list[dict] | None = None) -> list[dict]:
    """Fetch all nodes (edge + stream workers) with enriched health data.

    ``with_memory=False`` skips the per-node memory lookup for callers that do
    not report memory, so they never wait on a slow node for it. A node whose
    memory could not be read keeps ``mem_pct`` None, and when *fetch_errors*
    is given a ``fetch_error`` row saying so is added to it.
    """
    now = _time.time()

    # One call covers every product: the leader ignores ?product= here.
    resp = client.get("/api/v1/master/workers")
    resp.raise_for_status()
    items = resp.json().get("items", [])

    all_nodes: list[dict] = []
    need_memory: list[dict] = []
    seen_ids: set[str] = set()
    for w in items:
        wid = w.get("id", "")
        if wid in seen_ids:
            continue
        seen_ids.add(wid)
        grp = w.get("group", "")
        if group and grp != group:
            continue
        info = w.get("info", {})
        cribl = info.get("cribl", {})
        hostname = info.get("hostname", wid)
        disconnected = w.get("disconnected", False)
        last_msg = w.get("lastMsgTime", 0) / 1000
        ago = now - last_msg if last_msg > 0 else 0

        if disconnected:
            hb_status = "DISCONNECTED"
        elif ago > 86400:
            hb_status = "MISSED"
        elif ago > 300:
            hb_status = "LATE"
        else:
            hb_status = "OK"

        total_disk = info.get("totalDiskSpace", 0)
        free_disk = info.get("freeDiskSpace", 0)
        disk_pct = ((total_disk - free_disk) / total_disk * 100) if total_disk > 0 else None

        total_mem = info.get("totalmem", 0)
        free_mem = info.get("freemem")
        mem_pct = None
        if free_mem:
            mem_pct = ((total_mem - free_mem) / total_mem * 100) if total_mem > 0 else None

        node = {
            "id": wid,
            "hostname": hostname,
            "group": grp,
            "status": w.get("status", "?"),
            "version": cribl.get("version", "?"),
            "cpus": info.get("cpus", 0),
            "total_mem": total_mem,
            "free_mem": free_mem or 0,
            "mem_pct": round(mem_pct, 1) if mem_pct is not None else None,
            "total_disk": total_disk,
            "free_disk": free_disk,
            "disk_pct": round(disk_pct, 1) if disk_pct is not None else None,
            "heartbeat": hb_status,
            "disconnected": disconnected,
            # The config version this node is running (compared with the group's below).
            "config_version": (cribl.get("config") or {}).get("version"),
            "platform": info.get("platform", ""),
        }
        all_nodes.append(node)
        if with_memory and not free_mem:
            need_memory.append(node)

    # freemem is not in the worker list — read it from each node, in parallel
    # (one slow node used to hold up every node behind it).
    for node, result, err in map_concurrent(
        lambda n: _node_memory(client, n["id"], n["total_mem"]), need_memory
    ):
        if err is not None:
            if isinstance(err, DryRunAbort):
                raise err
            node["mem_pct"] = None
            if fetch_errors is not None:
                fetch_errors.append(_fetch_error(
                    node["hostname"] or node["id"], node["group"], "memory",
                    f"memory could not be read: {_describe(err)}",
                ))
            continue
        total_mem, free_mem, mem_pct = result
        node["total_mem"] = total_mem
        node["free_mem"] = free_mem
        node["mem_pct"] = round(mem_pct, 1) if mem_pct is not None else None
    return all_nodes


def _check_io(client, groups, nodes) -> list[dict]:
    """Source, destination and collector health for every group that runs something.

    Uses the same check as ``health check``. Groups with connected nodes are
    checked. A group whose nodes are all disconnected is included too, with no
    nodes to ask: the check reports it ``healthy`` None (unknown) with a
    warning naming the lost nodes, so a deployment whose nodes have dropped
    off never reads as "nothing unhealthy". A group with no nodes at all runs
    nothing and is left out (it is counted as inactive). A group that could
    not be read is returned too (``error`` set, ``healthy`` None), so the
    report can say it was not checked instead of leaving it out.
    """
    connected = [n for n in (nodes or []) if not n.get("disconnected")]
    gone: dict[str, list[str]] = {}
    for n in nodes or []:
        if n.get("disconnected"):
            gone.setdefault(n.get("group", ""), []).append(n.get("hostname") or n.get("id") or "?")
    targets = []
    for g in groups:
        gid = g.get("id", "")
        if g.get("type", "") in _NON_FLEET_TYPES:
            continue
        group_nodes = [n for n in connected if n.get("group") == gid]
        if group_nodes or gid in gone:
            targets.append((gid, group_nodes))
    if not targets:
        return []
    return check_groups(client, targets, disconnected=gone)


def _scan_node_errors(client, node: dict, limit: int, query: str | None = None) -> list[dict]:
    """Return up to *limit* error-level log entries from one node's cribl.log.

    With no *query* the search term is "error" and only error/warn/crit/fatal
    entries are kept; a custom *query* keeps every match.
    """
    node_id = node["id"]
    hostname = node["hostname"] or node_id
    logs_data = list_worker_logs(client, node_id)
    log_items = logs_data.get("items", []) if isinstance(logs_data, dict) else []

    # Prefer worker/0/cribl.log (has more detail), fall back to cribl.log
    log_id = "cribl.log"
    for log in log_items:
        lid = log.get("id", "") if isinstance(log, dict) else str(log)
        if lid == "worker/0/cribl.log":
            log_id = lid
            break

    # Fetch more than the limit so there is room to filter by level
    data = search_worker_log(client, node_id, log_id, query or "error", limit * 3)
    items = data.get("items", []) if isinstance(data, dict) else []
    found: list[dict] = []
    for result in items:
        events = result.get("events", []) if isinstance(result, dict) else []
        for ev in events:
            if len(found) >= limit:
                return found
            level = ev.get("level", ev.get("severity", ""))
            if not query and level not in ("error", "warn", "crit", "fatal"):
                continue
            msg = ev.get("message", ev.get("_raw", "")) or ""
            found.append({
                "node": hostname,
                "group": node["group"],
                "level": level,
                "channel": ev.get("channel", ""),
                "time": ev.get("time", ev.get("_time", ev.get("timestamp", ""))),
                "message": msg[:200],
            })
    return found


def scan_errors(client, nodes, limit_per_node, query: str | None = None) -> list[dict]:
    """Scan internal logs for errors across nodes, concurrently.

    A node that cannot be read contributes one ``fetch_error`` row instead of
    failing the whole scan.
    """
    all_errors: list[dict] = []
    for node, result, err in map_concurrent(
        lambda n: _scan_node_errors(client, n, limit_per_node, query), nodes
    ):
        if err is not None:
            all_errors.append({
                "node": node["hostname"] or node["id"],
                "group": node["group"],
                "level": "fetch_error",
                "channel": "",
                "time": "",
                "message": str(err)[:200],
            })
        else:
            all_errors.extend(result)
    return all_errors


def _fetch_error_summary(client, nodes, limit_per_node) -> list[dict]:
    """Scan internal logs for errors across nodes."""
    return scan_errors(client, nodes, limit_per_node)


def _version_key(version: str) -> tuple[int, ...]:
    """Numeric sort key for a Cribl version ("4.10.0-abc123" -> (4, 10, 0)).

    Plain string comparison ranks "4.9.3" above "4.10.0"; unparseable
    versions sort lowest.
    """
    m = re.match(r"\d+(?:\.\d+)*", version or "")
    return tuple(int(p) for p in m.group(0).split(".")) if m else ()


def _build_version_summary(nodes) -> dict:
    """Group nodes by version and flag mismatches."""
    by_version: dict[str, list[str]] = {}
    for n in nodes:
        v = n.get("version", "?")
        by_version.setdefault(v, []).append(n["hostname"])
    versions_sorted = sorted(by_version.keys(), key=lambda v: (_version_key(v), v), reverse=True)
    latest = versions_sorted[0] if versions_sorted else "?"
    needs_upgrade = []
    for n in nodes:
        if n.get("version", "?") != latest:
            needs_upgrade.append({
                "hostname": n["hostname"],
                "version": n["version"],
                "group": n["group"],
            })
    return {
        "versions": {v: by_version[v] for v in versions_sorted},
        "latest": latest,
        "mismatch": len(by_version) > 1,
        "nodes_needing_upgrade": needs_upgrade,
    }


def _build_capacity_alerts(nodes) -> list[dict]:
    """Flag nodes with resource issues."""
    alerts = []
    for n in nodes:
        hostname = n["hostname"]
        grp = n["group"]
        disk_pct = n.get("disk_pct")
        mem_pct = n.get("mem_pct")

        if n.get("heartbeat") in ("DISCONNECTED", "MISSED"):
            alerts.append({
                "hostname": hostname,
                "group": grp,
                "alert": n["heartbeat"].lower(),
                "severity": "CRITICAL",
                "detail": f"node {n['heartbeat'].lower()}",
            })

        if disk_pct is not None:
            if disk_pct >= 90:
                alerts.append({
                    "hostname": hostname, "group": grp, "alert": "disk",
                    "severity": "CRITICAL",
                    "detail": f"disk at {disk_pct:.0f}% ({_format_bytes(n['free_disk'])} free)",
                })
            elif disk_pct >= 80:
                alerts.append({
                    "hostname": hostname, "group": grp, "alert": "disk",
                    "severity": "WARNING",
                    "detail": f"disk at {disk_pct:.0f}% ({_format_bytes(n['free_disk'])} free)",
                })

        if mem_pct is not None:
            if mem_pct >= 90:
                alerts.append({
                    "hostname": hostname, "group": grp, "alert": "memory",
                    "severity": "CRITICAL",
                    "detail": f"memory at {mem_pct:.0f}%",
                })
            elif mem_pct >= 80:
                alerts.append({
                    "hostname": hostname, "group": grp, "alert": "memory",
                    "severity": "WARNING",
                    "detail": f"memory at {mem_pct:.0f}%",
                })
    return alerts


def _format_text_report(report: dict) -> str:
    """Format the health report as human-readable text."""
    lines: list[str] = []
    ts = report["timestamp"]
    summary = report["summary"]

    lines.append(f"Cribl Health Report — {ts}")
    lines.append("=" * 70)
    lines.append("")
    healthy = summary["healthy_nodes"]
    total = summary["total_nodes"]
    alert_count = summary["capacity_alerts"]
    group_note = f"{summary['active_groups']} active, {summary['inactive_groups']} inactive"
    if summary.get("ignored_groups"):
        group_note += f", {summary['ignored_groups']} search/outpost without nodes"
    lines.append(
        f"Summary: {summary['total_groups']} groups ({group_note}) | "
        f"{total} nodes ({healthy} healthy) | "
        f"{alert_count} alert(s)"
    )
    if report.get("degraded"):
        lines.append("DEGRADED: parts of this report are unknown, not healthy:")
        lines.extend(f"  - {r}" for r in report.get("degraded_reasons", []))

    # Node Health
    lines.append("")
    lines.append("--- Node Health " + "-" * 54)
    nodes = report["nodes"]
    if nodes:
        hdr = f"  {'HOSTNAME':<38} {'GROUP':<20} {'STATUS':<10} {'VERSION':<14} {'DISK':>5} {'MEM':>5}"
        lines.append(hdr)
        for n in nodes:
            disk_s = f"{n['disk_pct']:.0f}%" if n.get("disk_pct") is not None else "?"
            mem_s = f"{n['mem_pct']:.0f}%" if n.get("mem_pct") is not None else "?"
            flag = ""
            if n.get("disk_pct") is not None and n["disk_pct"] >= 90:
                flag = " [!!]"
            elif n.get("disk_pct") is not None and n["disk_pct"] >= 80:
                flag = " [!]"
            lines.append(
                f"  {n['hostname']:<38} {n['group']:<20} {n['status']:<10} "
                f"{n['version']:<14} {disk_s:>5} {mem_s:>5}{flag}"
            )
    else:
        lines.append("  No nodes found.")

    # Capacity Alerts
    alerts = report["capacity_alerts"]
    lines.append("")
    lines.append("--- Capacity Alerts " + "-" * 50)
    if alerts:
        for a in alerts:
            lines.append(f"  {a['severity']:<9} {a['hostname']:<38} {a['detail']} ({a['group']})")
    else:
        lines.append("  No alerts.")

    # Version Summary
    vs = report["version_summary"]
    lines.append("")
    lines.append("--- Version Summary " + "-" * 50)
    for ver, hosts in vs["versions"].items():
        label = " (latest)" if ver == vs["latest"] else " [upgrade recommended]"
        if len(hosts) <= 5:
            host_list = ", ".join(hosts)
            lines.append(f"  {ver}: {len(hosts)} node(s) — {host_list}{label}")
        else:
            lines.append(f"  {ver}: {len(hosts)} node(s){label}")

    # Unhealthy IO
    io_items = report["unhealthy_io"]
    lines.append("")
    lines.append("--- Unhealthy Sources, Destinations & Collectors " + "-" * 21)
    if io_items:
        for item in io_items:
            kind_s = {"source": "source   ", "destination": "dest     ", "collector": "collector"}.get(
                item["kind"], item["kind"])
            name = f"{item['pack']}/{item['id']}" if item.get("pack") else item["id"]
            lines.append(
                f"  [{item['group']}] {kind_s} {name} ({item['type']})  {item['health']}"
            )
            if item.get("message"):
                where = _affected(item)
                lines.append(f"      {where + ' — ' if where else ''}{item['message'][:110]}")
    unknown = {g: s for g, s in (report.get("io_summary") or {}).items() if s.get("healthy") is None}
    for g, s in unknown.items():
        if s.get("error"):
            why = f"not checked: {s['error'][:100]}"
        elif any("only partly checked" in w for w in s.get("warnings") or []):
            why = "only partly checked"
        else:
            why = "no health data"
        lines.append(f"  [{g}] {why}")
    if not io_items and not unknown:
        lines.append("  All sources and destinations are healthy.")
    elif not io_items:
        lines.append("  Nothing unhealthy in the groups that could be checked.")

    # Config status
    lines.append("")
    lines.append("--- Config Status " + "-" * 52)
    config = report.get("config_status") or []
    for c in config:
        notes = []
        if c["total_uncommitted"]:
            kinds = ", ".join(
                f"{c[key]} {label}" for key, label in _STATUS_LABELS if c[key]
            )
            notes.append(f"{c['total_uncommitted']} uncommitted file(s): {kinds}")
        if c["not_deployed"]:
            n = c["commits_not_deployed"]
            if c["deployed_version"] is None:
                notes.append(f"never deployed (latest commit {c['latest_commit']})")
            else:
                notes.append(
                    f"{n if n is not None else 'many'} commit(s) not deployed "
                    f"(latest {c['latest_commit']}, deployed {c['deployed_version']})"
                )
        notes.extend(c.get("errors") or [])
        lines.append(f"  [{c['group']}] " + "; ".join(notes) if notes else f"  [{c['group']}]")
        for n in c["nodes_out_of_sync"]:
            lines.append(
                f"      {n['hostname']} runs {n['config_version']}, the group deploys {c['deployed_version']}"
            )
    if not config:
        lines.append("  Everything committed and deployed; every node runs its group's version.")

    # Errors
    if "errors" in report:
        errors = report["errors"]
        lines.append("")
        lines.append("--- Top Errors " + "-" * 55)
        if errors:
            for e in errors:
                lines.append(
                    f"  {e['node']:<38} {e['level']:<6} {e['channel']:<40} "
                    f'"{e["message"][:80]}"'
                )
        else:
            lines.append("  No errors found.")
    if report.get("error_scan_skipped") or "errors" not in report:
        lines.append("")
        lines.append("  (error scanning skipped — use without --skip-errors to include)")

    lines.append("")
    return "\n".join(lines)


def _fetch_leader_info(client, fetch_errors: list[dict] | None = None) -> dict:
    """Fetch leader node system info: version, uptime, resources, notifications.

    On failure returns {} and, when *fetch_errors* is given, adds a
    ``fetch_error`` row saying why.
    """
    try:
        data = get_system_info(client)
        # API returns {items: [info_obj]} — unwrap it
        if isinstance(data, dict) and "items" in data:
            items = data.get("items", [])
            info = items[0] if items else {}
        else:
            info = data if isinstance(data, dict) else {}

        build = info.get("BUILD", info.get("build", {}))
        uptime_secs = info.get("uptime", 0)
        memory = info.get("memory", {})
        disk = info.get("diskUsage", {})

        # Extract notification messages (active alerts from the system)
        messages = info.get("messages", [])
        notifications = []
        for msg in messages:
            if isinstance(msg, dict):
                notifications.append({
                    "severity": msg.get("severity", "info"),
                    "text": (msg.get("text", msg.get("message", "")) or "")[:200],
                    "id": msg.get("id", ""),
                })

        return {
            "hostname": info.get("hostname", ""),
            "version": build.get("VERSION", build.get("version", "?")),
            "branch": build.get("BRANCH", ""),
            "build_timestamp": build.get("TIMESTAMP", ""),
            "uptime_seconds": uptime_secs,
            "uptime_days": round(uptime_secs / 86400, 1) if uptime_secs else 0,
            "total_mem": memory.get("total", 0),
            "free_mem": memory.get("free", 0),
            "mem_pct": round((1 - memory["free"] / memory["total"]) * 100, 1) if memory.get("total") else None,
            "total_disk": disk.get("totalDiskSize", 0),
            "free_disk": disk.get("bytesAvailable", 0),
            "disk_pct": round(disk["bytesUsed"] / disk["totalDiskSize"] * 100, 1) if disk.get("totalDiskSize") else None,
            "load_avg": info.get("loadavg", []),
            "cpus": len(info.get("cpus", [])),
            "worker_processes": info.get("workerProcesses", 0),
            "notifications": notifications,
        }
    except DryRunAbort:
        raise
    except Exception as exc:  # noqa: BLE001 -- reported in fetch_errors; the rest of the report stands
        if fetch_errors is not None:
            fetch_errors.append(_fetch_error("leader", "", "system/info",
                                             f"leader info could not be read: {_describe(exc)}"))
        return {}


def _fetch_license_info(client, fetch_errors: list[dict] | None = None) -> dict:
    """Fetch license quota and expiration.

    On failure returns {} and, when *fetch_errors* is given, adds a
    ``fetch_error`` row saying why.
    """
    try:
        config = EndpointConfig(scope="global", path="system/licenses")
        endpoints = create_endpoints(config)
        data = endpoints.list(client, group="_global_")
        items = data.get("items", []) if isinstance(data, dict) else []
        if not items:
            return {}
        lic = items[0] if isinstance(items[0], dict) else {}
        exp = lic.get("exp", lic.get("expiration", 0))
        exp_date = ""
        if exp:
            try:
                exp_date = datetime.fromtimestamp(exp, tz=timezone.utc).strftime("%Y-%m-%d")
            except (TypeError, ValueError, OverflowError, OSError):
                exp_date = ""  # an expiry the API gave in a form that is not epoch seconds
        return {
            "quota_gb_per_day": lic.get("quota", 0),
            "license_class": lic.get("cls", lic.get("class", "?")),
            "expiration_epoch": exp,
            "expiration_date": exp_date,
        }
    except DryRunAbort:
        raise
    except Exception as exc:  # noqa: BLE001 -- reported in fetch_errors; the rest of the report stands
        if fetch_errors is not None:
            fetch_errors.append(_fetch_error("leader", "", "system/licenses",
                                             f"license could not be read: {_describe(exc)}"))
        return {}


def _io_summary(io_results: list[dict]) -> dict:
    """Source/destination health per checked group.

    ``healthy`` is the check's verdict: True, False, or None when the group
    has no health data, was only partly checked, or could not be read (then
    with ``error`` and no counts). Zero unhealthy items only means "fine" when
    it is True.

    The counts cover everything the check reports: the group's own items,
    those inside packs (``pack_*``) and what only the health metric knows,
    such as project subscriptions (``unlisted_*``). Red and yellow across the
    six, plus the failing collectors, add up to the group's unhealthy items.
    """
    def counts(c: dict) -> dict:
        return {
            "total": c["total"], "active": c["total"] - c["disabled"], "disabled": c["disabled"],
            "green": c["healthy"], "red": c["critical"], "yellow": c["warning"], "no_metrics": c["no_metrics"],
        }

    def other(c: dict) -> dict:
        return {"total": c["total"], "green": c["healthy"], "red": c["critical"], "yellow": c["warning"]}

    summary = {}
    for res in io_results:
        if res.get("error"):
            summary[res["group"]] = {"healthy": None, "error": res["error"]}
            continue
        summary[res["group"]] = {
            "healthy": res["healthy"],
            "sources": counts(res["summary"]["sources"]),
            "destinations": counts(res["summary"]["destinations"]),
            "collectors": dict(res["summary"]["collectors"]),
            "pack_sources": other(res["summary"]["pack_sources"]),
            "pack_destinations": other(res["summary"]["pack_destinations"]),
            "pack_collectors": dict(res["summary"]["pack_collectors"]),
            "unlisted_sources": other(res["summary"]["unlisted_sources"]),
            "unlisted_destinations": other(res["summary"]["unlisted_destinations"]),
            **({"warnings": list(res["warnings"])} if res.get("warnings") else {}),
        }
    return summary


def _version_id(value) -> str:
    """The commit part of a config version ("9754e5f-4506..." -> "9754e5f")."""
    return str(value or "").split("-")[0]


def _short_version(value) -> str | None:
    """A config version cut to a readable length, keeping any second part."""
    commit, dash, extra = str(value or "").partition("-")
    return (commit[:8] + (dash + extra[:8] if extra else "")) or None


def _same_commit(a, b) -> bool:
    """True when two versions name the same commit.

    A commit hash is abbreviated to different lengths in different places
    ("1b42e427", "1b42e427e0e7..."), so commits are compared by prefix. Any
    second part ("9754e5f-4506...") is ignored: use this to find a deployed
    version in the commit log, not to decide whether two configs are equal.
    """
    a, b = _version_id(a), _version_id(b)
    return bool(a) and bool(b) and (a.startswith(b) or b.startswith(a))


def _same_config(a, b) -> bool:
    """True when two config versions are the same config.

    A version taken while there were uncommitted changes carries a second part
    after the commit ("9754e5f-4506..."). A node on the bare commit is not
    running what a group deploys as commit-plus-changes, so the second parts
    have to agree as well: both absent, or both naming the same thing. Like
    the commit, that part is a hash the API gives at different lengths (the
    leader lists all 40 characters), so it too is compared by prefix.
    """
    if not _same_commit(a, b):
        return False
    extra_a, extra_b = str(a).partition("-")[2], str(b).partition("-")[2]
    if not extra_a or not extra_b:
        return not extra_a and not extra_b
    return extra_a.startswith(extra_b) or extra_b.startswith(extra_a)


def _unwrap_status(data) -> dict:
    """The API returns {items: [status]}; older builds return the status itself."""
    if not isinstance(data, dict):
        return {}
    if "items" in data:
        items = data.get("items") or []
        return items[0] if items and isinstance(items[0], dict) else {}
    return data


_STATUS_LABELS = (
    ("modified", "modified"), ("not_added", "new"), ("created", "created"),
    ("deleted", "deleted"), ("conflicted", "conflicted"),
)
_STATUS_KEYS = tuple(key for key, _label in _STATUS_LABELS)


def classify_groups(groups: list[dict], nodes: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    """``(active, inactive, ignored)``: every group in exactly one of the three.

    Active: has nodes (connected or not; one whose nodes are all disconnected
    is active and its health unknown). Ignored: a search or outpost group
    without nodes, which is not a gap in coverage. Inactive: the rest.
    """
    node_groups = {n.get("group") for n in nodes}
    active = [g for g in groups if g.get("id") in node_groups]
    idle = [g for g in groups if g.get("id") not in node_groups]
    ignored = [g for g in idle if g.get("type") in _NON_FLEET_TYPES]
    inactive = [g for g in idle if g.get("type") not in _NON_FLEET_TYPES]
    return active, inactive, ignored


def _degraded_reasons(nodes: list[dict], io_summary: dict, config_status: list[dict],
                      fetch_errors: list[dict]) -> list[str]:
    """Why parts of the report are unknown rather than fine; [] when nothing is."""
    reasons: list[str] = []
    if nodes and all(n.get("disconnected") for n in nodes):
        reasons.append(f"No node is connected (all {len(nodes)} disconnected): source and destination "
                       "health could not be checked anywhere.")
    unknown = sorted(g for g, s in io_summary.items() if s.get("healthy") is None)
    if unknown:
        reasons.append(f"Source/destination health is unknown for {len(unknown)} group(s): {', '.join(unknown)}.")
    config_unknown = sorted(c["group"] for c in config_status if c.get("errors"))
    if config_unknown:
        reasons.append(f"Config status could not be fully read for: {', '.join(config_unknown)}.")
    if fetch_errors:
        what = Counter(e["channel"] for e in fetch_errors)
        parts = [f"{n} node(s) memory" if ch == "memory" else ch for ch, n in sorted(what.items())]
        reasons.append(f"Could not read: {', '.join(parts)} (see errors).")
    return reasons


def _fetch_config_status(client, groups, nodes) -> list[dict]:
    """Where each group's config stands, in the three places it can lag.

    * **uncommitted**: edits on the leader that were never committed
      (conflicted files included);
    * **committed, not deployed**: the group's newest commit is not the version
      it deploys (``configVersion``), which is what the Deploy button's badge
      in the UI means. A group that has commits and was never deployed counts;
    * **nodes out of sync**: a connected node runs a different config from the
      one the group deploys.

    Each of the three is read on its own, so one failing does not hide the
    others; what could not be read is listed in ``errors`` and reported as
    unknown (None), never as "nothing pending". Only groups with something to
    report are returned.

    Uncommitted changes are looked for in every group. Config lives on the
    leader, so a group with no connected nodes (an idle group or fleet, a
    search or outpost group) can still have changes pending.

    Whether the newest commit is deployed is judged only where there are nodes
    to deploy to: a worker group or fleet with nodes, including one whose
    nodes are all disconnected (its config is still waiting for them). An idle
    group is usually commits behind because nobody deploys to it, which is not
    a fault; its ``not_deployed`` is None, with no error, and its commit log is
    not read.
    """
    checked = [g for g in groups if g.get("id")]
    node_groups = {n["group"] for n in nodes}

    def deploys(g: dict) -> bool:
        return g.get("type", "") not in _NON_FLEET_TYPES and g["id"] in node_groups

    def read(g: dict) -> dict:
        gid = g["id"]
        out: dict = {"errors": []}
        try:
            out["status"] = _unwrap_status(retry_once(lambda: get_version_status(client, gid)))
        except DryRunAbort:
            raise
        except Exception as exc:  # noqa: BLE001 -- reported per group below
            out["errors"].append(f"uncommitted changes could not be read: {str(exc)[:120] or type(exc).__name__}")
        if not deploys(g):
            return out
        try:
            log = retry_once(lambda: get_version_info(client, gid))
            commits = log.get("items", []) if isinstance(log, dict) else []
            out["commits"] = [c for c in commits or [] if isinstance(c, dict) and c.get("hash")]
        except DryRunAbort:
            raise
        except Exception as exc:  # noqa: BLE001
            out["errors"].append(f"commit log could not be read: {str(exc)[:120] or type(exc).__name__}")
        return out

    results = []
    for g, answer, err in map_concurrent(read, checked, GROUP_WORKERS):
        if err is not None:
            if isinstance(err, DryRunAbort):
                raise err
            answer = {"errors": [str(err)[:120] or type(err).__name__]}
        gid = g["id"]
        status, commits = answer.get("status"), answer.get("commits")

        counts: dict = {k: None for k in _STATUS_KEYS}
        uncommitted = None  # None: could not be read
        if status is not None:
            counts = {k: len(status.get(k) or []) for k in _STATUS_KEYS}
            uncommitted = sum(counts.values())

        deployed = g.get("configVersion")
        # Commits are listed newest first: how many sit above the deployed one.
        not_deployed: bool | None
        ahead: int | None = None
        if not deploys(g):
            not_deployed = None  # no nodes to deploy to: not judged
        elif commits is None:
            not_deployed = None  # no commit log to compare with
        elif not commits:
            not_deployed, ahead = False, 0  # nothing was ever committed
        elif not deployed:
            not_deployed = True  # commits exist and none was ever deployed
        else:
            ahead = next((i for i, c in enumerate(commits) if _same_commit(c["hash"], deployed)), None)
            not_deployed = ahead != 0  # None: older than every commit listed

        behind_nodes = [
            {"hostname": n["hostname"], "config_version": _short_version(n["config_version"])}
            for n in nodes
            if deploys(g) and n["group"] == gid and not n.get("disconnected") and deployed
            and n.get("config_version") and not _same_config(n["config_version"], deployed)
        ]

        if not (uncommitted or not_deployed or behind_nodes or answer["errors"]):
            continue
        results.append({
            "group": gid,
            **counts,
            "total_uncommitted": uncommitted,
            "deployed_version": _short_version(deployed),
            "latest_commit": commits[0]["hash"][:8] if commits else None,
            # True / False, or None when the commit log could not be read
            # (then with ``errors``) or the group has no nodes to deploy to.
            "not_deployed": not_deployed,
            # How many commits are newer than the deployed one; None when that
            # cannot be counted (never deployed, deployed version older than
            # the commits listed, or no commit log).
            "commits_not_deployed": ahead,
            "nodes_out_of_sync": behind_nodes,
            **({"errors": answer["errors"]} if answer["errors"] else {}),
        })
    return results


@health_group.command("report", help="Comprehensive environment health report.")
@click.option("-g", "--group", default=None, help="Scope to a specific worker group.")
@json_default_options
@click.option("--skip-errors", is_flag=True, help="Skip log scanning (faster).")
@click.option("--error-limit", default=10, type=int, help="Max errors per node (default: 10).")
def health_report(group, as_text, as_json, skip_errors, error_limit):
    """Generate a comprehensive health report for the Cribl environment.

    Prints JSON; pass --text for the report a person would read.
    """
    try:
        client = get_client()

        # 1. Fetch groups
        groups_data = list_worker_groups(client)
        groups = groups_data.get("items", [])
        if group:
            groups = [g for g in groups if g.get("id") == group]

        # Build group metadata lookup (infra tier, type)
        group_meta = {}
        for g in groups:
            gid = g.get("id", "")
            on_prem = g.get("onPrem", False)
            gtype = g.get("type", "stream")
            group_meta[gid] = {
                "id": gid,
                "type": gtype,
                "infra": "on-prem" if on_prem else "cloud",
                "description": g.get("description", ""),
                "isFleet": g.get("isFleet", False),
            }

        # What the report could not read (memory, leader, license): listed in
        # report["errors"] as fetch_error rows and counted towards "degraded".
        fetch_errors: list[dict] = []

        # 2. Fetch all nodes
        nodes = _fetch_all_nodes(client, group, fetch_errors=fetch_errors)
        # Enrich nodes with infra tier from group metadata
        for n in nodes:
            meta = group_meta.get(n.get("group", ""), {})
            n["infra"] = meta.get("infra", "unknown")
        healthy_nodes = sum(1 for n in nodes if n["status"] == "healthy" and n["heartbeat"] == "OK")

        # 3. Unhealthy sources, destinations and collectors
        io_results = _check_io(client, groups, nodes)
        unhealthy_io = [row for res in io_results for row in res["unhealthy"]]
        # Enrich IO entries with infra tier
        for io in unhealthy_io:
            meta = group_meta.get(io.get("group", ""), {})
            io["infra"] = meta.get("infra", "unknown")
        unhealthy_sources = sum(1 for i in unhealthy_io if i["kind"] == "source")
        unhealthy_dests = sum(1 for i in unhealthy_io if i["kind"] == "destination")
        failing_collectors = sum(1 for i in unhealthy_io if i["kind"] == "collector")

        # 4. Version summary
        version_summary = _build_version_summary(nodes)

        # 5. Capacity alerts
        capacity_alerts = _build_capacity_alerts(nodes)

        # 6. Error summary (optional)
        errors = None
        if not skip_errors:
            errors = _fetch_error_summary(client, nodes, error_limit)

        # Active = has connected nodes. Inactive = has none. Search and outpost
        # groups with no nodes are not a gap in Stream/Edge coverage (and exist
        # by default), so they are counted separately; the three always add up
        # to total_groups.
        active_groups, inactive_groups, ignored_groups = classify_groups(groups, nodes)

        # 7. Leader node info
        leader_info = _fetch_leader_info(client, fetch_errors)

        # 8. License info
        license_info = _fetch_license_info(client, fetch_errors)

        # 9. IO health summary for active groups
        io_summary = _io_summary(io_results)

        # 10. Config drift for every group: uncommitted, not deployed, nodes behind
        config_status = _fetch_config_status(client, groups, nodes)

        report = {
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "summary": {
                "total_groups": len(groups),
                "active_groups": len(active_groups),
                "inactive_groups": len(inactive_groups),
                "ignored_groups": len(ignored_groups),
                "total_nodes": len(nodes),
                "healthy_nodes": healthy_nodes,
                "unhealthy_sources": unhealthy_sources,
                "unhealthy_destinations": unhealthy_dests,
                "failing_collectors": failing_collectors,
                # Groups whose sources and destinations could not be judged:
                # no health data, or the group could not be read.
                "groups_health_unknown": sum(1 for s in io_summary.values() if s["healthy"] is None),
                "capacity_alerts": len(capacity_alerts),
                "version_mismatch": version_summary["mismatch"],
                "groups_uncommitted": sum(1 for c in config_status if c["total_uncommitted"]),
                "groups_not_deployed": sum(1 for c in config_status if c["not_deployed"]),
                # Groups where part of the config status could not be read:
                # the two counts above say nothing about those.
                "groups_config_unknown": sum(1 for c in config_status if c.get("errors")),
                "nodes_out_of_sync": sum(len(c["nodes_out_of_sync"]) for c in config_status),
            },
            "leader": leader_info,
            "license": license_info,
            "group_metadata": group_meta,
            "nodes": nodes,
            "capacity_alerts": capacity_alerts,
            "version_summary": version_summary,
            "unhealthy_io": unhealthy_io,
            "io_summary": io_summary,
            "config_status": config_status,
        }
        if errors is not None or fetch_errors:
            report["errors"] = fetch_errors + (errors or [])
        if skip_errors:
            report["error_scan_skipped"] = True
        reasons = _degraded_reasons(nodes, io_summary, config_status, fetch_errors)
        # True when part of the report could not be determined: then a zero
        # anywhere in the summary may only mean "not known".
        report["degraded"] = bool(reasons)
        report["degraded_reasons"] = reasons

        click.echo(_format_text_report(report) if as_text else format_output(report))
    except Exception as e:
        handle_error(e)


# ---------------------------------------------------------------------------
# health cpu — per-node CPU spike detection over a time window
# ---------------------------------------------------------------------------

def _span(mins: float) -> str:
    return f"{mins / 60:.1f}h" if mins >= 120 else f"{mins:g}m"


def _covered(r: dict) -> str:
    """Render how much of the requested window a node's samples cover."""
    span = _span(r.get("covered_minutes") or 0)
    return f"{span} (partial)" if r.get("partial_window") else span


def _covered_range(rows: list[dict]) -> str:
    """The span the analysed nodes really cover ("10m", or "10m-1.0h" if they differ)."""
    mins = [r["covered_minutes"] for r in rows if r.get("covered_minutes")]
    if not mins:
        return "no data"
    lo, hi = min(mins), max(mins)
    return _span(lo) if lo == hi else f"{_span(lo)}-{_span(hi)}"


@health_group.command("cpu", help="Show nodes with CPU spikes over a time window. Nodes keep limited "
                      "history (often ~10 min): check covered_minutes / COVERED for the span actually analysed. "
                      "For one node's CPU, memory, disk and load min/max/avg use `metrics node NODE --summary`.")
@click.option("-g", "--group", default=None, help="Scope to a specific worker group.")
@click.option("--hours", default=24, type=int, help="Lookback window in hours (default: 24). Nodes may keep less history; the report says what it covered.")
@click.option("--threshold", default=80, type=int, help="CPU % threshold to flag (default: 80).")
@json_default_options
@click.option("--table", "use_table", is_flag=True, help="Output as table.")
def health_cpu(group, hours, threshold, as_text, as_json, use_table):
    """Detect nodes with CPU spikes above a threshold.

    Prints a JSON list, one object per node ([] when there are no nodes);
    pass --text for a report or --table for a table.
    """
    try:
        client = get_client()
        nodes = _fetch_all_nodes(client, group, with_memory=False)

        if not nodes:
            if as_text:
                click.echo("No nodes found.")
            else:
                click.echo(format_output([], table=use_table))
                click.echo("No nodes found.", err=True)
            return

        duration = hours * 3600
        results = []

        # One request per node, in parallel: a slow node no longer delays the rest.
        fetched = map_concurrent(
            lambda n: get_node_metrics(client, n["id"], duration_seconds=duration), nodes
        )
        for node, points, err in fetched:
            hostname = node["hostname"] or node["id"]
            base = {
                "hostname": hostname,
                "group": node["group"],
                "threshold_pct": threshold,
                "requested_hours": hours,
                "from": None,
                "to": None,
                "samples": 0,
                "avg_cpu": None,
                "max_cpu": None,
                "spikes": 0,
                "spike_times": [],
                "covered_minutes": 0,
                "partial_window": True,
            }
            if err is not None:
                reason = str(err)[:200] or type(err).__name__
                if isinstance(err, httpx.TimeoutException):
                    reason += " (raise the limit with the global --timeout option)"
                results.append({**base, "status": "error", "error": reason})
                continue
            if not points:
                results.append({**base, "status": "no_data"})
                continue

            cpus = [p["cpu_perc"] for p in points if p.get("cpu_perc") is not None]
            spike_points = [p for p in points if (p.get("cpu_perc") or 0) >= threshold]

            avg_cpu = sum(cpus) / len(cpus) if cpus else None
            max_cpu = max(cpus) if cpus else None
            coverage = metrics_coverage(points, duration)

            results.append({
                **base,
                "status": "spike" if spike_points else "ok",
                "samples": len(cpus),
                "avg_cpu": round(avg_cpu, 1) if avg_cpu is not None else None,
                "max_cpu": round(max_cpu, 1) if max_cpu is not None else None,
                "spikes": len(spike_points),
                "spike_times": [p["time"] for p in spike_points[:10]],
                # How much of the requested window this node really reported.
                "covered_minutes": coverage["covered_minutes"],
                "partial_window": coverage["partial"],
                "from": coverage["from"],
                "to": coverage["to"],
            })

        # Nodes that answered with less history than was asked for. JSON output
        # carries this per node (covered_minutes / partial_window); the text
        # report spells it out below.
        partial = [r for r in results if r["status"] in ("ok", "spike") and r["partial_window"]]

        # Sort: spikes first (descending), then by max_cpu descending
        results.sort(key=lambda r: (r["status"] != "spike", -(r["max_cpu"] or 0)))

        if use_table:
            click.echo(format_output(results, table=True, columns=[
                "hostname", "group", "status", "avg_cpu", "max_cpu", "spikes", "covered_minutes", "partial_window",
            ]))
            return
        if not as_text:
            click.echo(format_output(results))
            return

        spiking = [r for r in results if r["status"] == "spike"]
        ok_nodes = [r for r in results if r["status"] == "ok"]
        problem_nodes = [r for r in results if r["status"] in ("error", "no_data")]

        analysed = [r for r in results if r["status"] in ("ok", "spike")]
        # What the figures really cover. A node that kept less history than
        # asked for must not be reported as if it covered the whole window.
        window = f"last {hours}h"
        if partial:
            window = f"requested last {hours}h, data covers only {_covered_range(analysed)}"

        lines: list[str] = []
        lines.append(f"CPU Report — {window} | threshold: {threshold}%")
        lines.append("=" * 70)
        lines.append(
            f"  {len(spiking)} node(s) spiking | "
            f"{len(ok_nodes)} OK | "
            f"{len(problem_nodes)} no data/error"
        )
        if partial:
            lines.append(
                f"  NOTE: PARTIAL WINDOW — {len(partial)} of {len(results)} node(s) returned less "
                f"history than the {hours}h requested"
            )
            lines.append(
                "  (see COVERED). Nodes keep a limited metrics history (Stream workers ~10 min), so"
            )
            lines.append(
                f"  results describe only the span shown, not the full {hours}h."
            )

        if spiking:
            lines.append("")
            lines.append("--- Nodes Above Threshold " + "-" * 44)
            hdr = f"  {'HOSTNAME':<38} {'GROUP':<18} {'AVG':>5} {'MAX':>5} {'SPIKES':>6}  COVERED"
            lines.append(hdr)
            for r in spiking:
                avg_s = f"{r['avg_cpu']:.0f}%" if r["avg_cpu"] is not None else "?"
                max_s = f"{r['max_cpu']:.0f}%" if r["max_cpu"] is not None else "?"
                lines.append(
                    f"  {r['hostname']:<38} {r['group']:<18} {avg_s:>5} {max_s:>5} {r['spikes']:>6}"
                    f"  {_covered(r)}"
                )
                if r["spike_times"]:
                    times_str = ", ".join(t[11:19] for t in r["spike_times"][:5])
                    if r["spikes"] > 5:
                        times_str += f" (+{r['spikes'] - 5} more)"
                    lines.append(f"    spike times: {times_str}")
        else:
            lines.append("")
            seen = f"in the {_covered_range(analysed)} of data returned" if partial else f"in the last {hours}h"
            lines.append(f"  No nodes exceeded {threshold}% CPU {seen}.")

        if ok_nodes:
            lines.append("")
            lines.append("--- All Nodes " + "-" * 56)
            hdr = f"  {'HOSTNAME':<38} {'GROUP':<18} {'AVG':>5} {'MAX':>5}  COVERED"
            lines.append(hdr)
            for r in ok_nodes:
                avg_s = f"{r['avg_cpu']:.0f}%" if r["avg_cpu"] is not None else "?"
                max_s = f"{r['max_cpu']:.0f}%" if r["max_cpu"] is not None else "?"
                lines.append(
                    f"  {r['hostname']:<38} {r['group']:<18} {avg_s:>5} {max_s:>5}  {_covered(r)}"
                )

        if problem_nodes:
            lines.append("")
            lines.append("--- No Data / Errors " + "-" * 49)
            for r in problem_nodes:
                reason = f": {r['error']}" if r.get("error") else ""
                lines.append(f"  {r['hostname']:<38} {r['group']:<18} ({r['status']}{reason})")

        lines.append("")
        click.echo("\n".join(lines))

    except Exception as e:
        handle_error(e)
