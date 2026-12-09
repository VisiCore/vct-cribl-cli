"""Environment overview command — summarises groups, nodes, sources, destinations."""
from __future__ import annotations

import click

from cribl_cli.api.client import get_client
from cribl_cli.api.endpoints.workers import list_all_nodes
from cribl_cli.output.formatter import format_output, json_default_options
from cribl_cli.utils.concurrency import map_concurrent
from cribl_cli.utils.errors import DryRunAbort, handle_error
from cribl_cli.utils.io_health import fetch_metric_health, match_levels


def _describe_error(err: Exception) -> str:
    """Short one-line reason for a failed fetch."""
    return (str(err) or type(err).__name__).splitlines()[0][:160]


def _count_by_type(items: list[dict], type_key: str = "type", disabled_key: str = "disabled") -> dict:
    active: dict[str, int] = {}
    disabled_count = 0
    for item in items:
        if item.get(disabled_key):
            disabled_count += 1
            continue
        t = item.get(type_key, "unknown")
        active[t] = active.get(t, 0) + 1
    return {"active": active, "disabled": disabled_count, "total": len(items)}


def _levels(metric: dict | None, group: str, kind: str, items: list[dict]) -> dict:
    """``{item id: 0|1|2|None}`` from the group's health metric (what the UI shows).

    The status the leader attaches to these items is shared between groups
    that reuse an id, so it is not used.
    """
    rows = (metric or {}).get(group, {}).get(kind, {})
    return match_levels(rows, [i for i in items if isinstance(i, dict)])


def _count_level(levels: dict, items: list[dict], level: int) -> int:
    return sum(1 for i in items if not i.get("disabled") and levels.get(str(i.get("id"))) == level)


def _by_type(items: list[dict], levels: dict) -> list[dict]:
    by_type: dict[str, dict] = {}
    for item in items:
        t = item.get("type", "unknown")
        row = by_type.setdefault(t, {"type": t, "active": 0, "disabled": 0, "red": 0, "yellow": 0, "green": 0})
        if item.get("disabled"):
            row["disabled"] += 1
            continue
        row["active"] += 1
        level = levels.get(str(item.get("id")))
        if level is not None:
            row[("green", "yellow", "red")[level]] += 1
    return sorted(by_type.values(), key=lambda r: -(r["active"] + r["disabled"]))


def _health_by_type(client, group: str, kind: str, items: list[dict]) -> list[dict]:
    """Items counted by type, with how many are red, yellow and green.

    When the health metric cannot be read the counts by type are still worth
    having: the three health columns are then None (unknown), never 0, and a
    warning says why.
    """
    try:
        metric = fetch_metric_health(client, group, kinds=(kind,))
    except DryRunAbort:
        raise
    except Exception as exc:  # noqa: BLE001 -- the counts are still worth showing
        click.echo(
            f"Warning: health could not be read ({str(exc)[:120] or type(exc).__name__}); "
            "red, yellow and green are unknown.", err=True,
        )
        rows = _by_type(items, {})
        for row in rows:
            row.update(red=None, yellow=None, green=None)
        return rows
    return _by_type(items, _levels(metric, group, kind, items))


def _print_by_type(rows: list[dict], use_table: bool) -> None:
    click.echo(format_output(rows, table=use_table))
    red = [r["red"] for r in rows]
    click.echo(
        f"\nTotal: {sum(r['active'] for r in rows)} active, {sum(r['disabled'] for r in rows)} disabled, "
        + ("health unknown" if None in red else f"{sum(red)} red"),
        err=True,
    )


@click.group("overview", help="Environment overview and summaries.")
def overview_group():
    pass


@overview_group.command("summary", help="Summarise all groups, nodes, sources, and destinations.")
@json_default_options
def overview_summary(as_text, as_json):
    """Summarise the whole environment: groups, nodes, sources, destinations.

    Prints JSON; pass --text for the summary a person would read.
    """
    try:
        client = get_client()

        # Worker groups
        wg_resp = client.get("/api/v1/master/groups")
        wg_resp.raise_for_status()
        groups = wg_resp.json().get("items", [])

        # All nodes, across every product type
        nodes = list_all_nodes(client)

        # Health of every group's sources and destinations, in two requests.
        health_error = None
        try:
            metric = fetch_metric_health(client)
        except DryRunAbort:
            raise
        except Exception as exc:  # noqa: BLE001 -- the overview is still useful without health
            metric = None
            health_error = str(exc)[:200] or type(exc).__name__
            click.echo(
                f"Warning: health could not be read ({health_error}); no source or destination "
                "is marked red below, which does not mean none is.", err=True,
            )

        # Every group's sources and destinations (search and outpost groups
        # have none), read together: one after another, a deployment with a
        # dozen groups took half a minute.
        def read(task: tuple[str, str]) -> list[dict]:
            gid, kind = task
            resp = client.get(
                f"/api/v1/m/{gid}/system/inputs" if kind == "inputs" else f"/api/v1/m/{gid}/system/outputs"
            )
            resp.raise_for_status()
            return resp.json().get("items", [])

        listed: dict[tuple[str, str], list[dict]] = {}
        failed: dict[tuple[str, str], Exception] = {}
        for task, items, err in map_concurrent(read, [
            (g.get("id", "?"), kind) for g in groups if g.get("type", "stream") not in ("search", "outpost")
            for kind in ("inputs", "outputs")
        ]):
            if err is None:
                listed[task] = items
            else:
                failed[task] = err

        # Build per-group detail
        group_details = []
        total_sources = 0
        total_dests = 0
        partial_groups: list[str] = []
        for g in groups:
            gid = g.get("id", "?")
            gtype = g.get("type", "stream")
            desc = g.get("description", "")
            is_fleet = g.get("isFleet", False)
            is_search = g.get("isSearch", False)

            # Count nodes in this group
            group_nodes = [n for n in nodes if n["group"] == gid]

            # Sources & destinations (search/outpost groups have none). A failed
            # fetch is reported (stderr + "partial" in the output) rather than
            # silently dropped, so totals never vary between runs unnoticed.
            src_summary = None
            dst_summary = None
            src_items: list[dict] = []
            dst_items: list[dict] = []
            fetch_errors: list[str] = []
            if gtype not in ("search", "outpost"):
                if (gid, "inputs") in failed:
                    src_summary = {"error": "could not fetch"}
                    fetch_errors.append(f"sources: {_describe_error(failed[(gid, 'inputs')])}")
                else:
                    src_items = listed.get((gid, "inputs"), [])
                    src_summary = _count_by_type(src_items)
                    total_sources += src_summary["total"]

                if (gid, "outputs") in failed:
                    dst_summary = {"error": "could not fetch"}
                    fetch_errors.append(f"destinations: {_describe_error(failed[(gid, 'outputs')])}")
                else:
                    dst_items = listed.get((gid, "outputs"), [])
                    dst_summary = _count_by_type(dst_items)
                    total_dests += dst_summary["total"]

            for msg in fetch_errors:
                click.echo(f"Warning: group '{gid}': could not fetch {msg}", err=True)

            # Health of sources/dests
            src_red = 0
            dst_red = 0
            if src_summary and "error" not in src_summary:
                src_red = _count_level(_levels(metric, gid, "source", src_items), src_items, 2)
            if dst_summary and "error" not in dst_summary:
                dst_red = _count_level(_levels(metric, gid, "destination", dst_items), dst_items, 2)

            detail: dict = {
                "group": gid,
                "type": gtype,
                "description": desc,
                "nodes": len(group_nodes),
                "healthy_nodes": sum(1 for n in group_nodes if n["status"] == "healthy"),
            }
            if fetch_errors:
                detail["partial"] = True
                detail["fetch_errors"] = fetch_errors
                partial_groups.append(gid)
            if src_summary and "error" not in src_summary:
                active_count = sum(src_summary["active"].values())
                detail["sources"] = f"{active_count} active, {src_summary['disabled']} disabled"
                top = sorted(src_summary["active"].items(), key=lambda x: -x[1])[:3]
                detail["top_source_types"] = ", ".join(f"{c} {t}" for t, c in top)
                if src_red:
                    detail["sources_red"] = src_red
            if dst_summary and "error" not in dst_summary:
                active_count = sum(dst_summary["active"].values())
                detail["destinations"] = f"{active_count} active, {dst_summary['disabled']} disabled"
                if dst_red:
                    detail["destinations_red"] = dst_red

            group_details.append(detail)

        if partial_groups:
            click.echo(
                f"Warning: totals are partial; sources/destinations could not be fetched for: "
                f"{', '.join(partial_groups)}. Re-run to retry.",
                err=True,
            )

        if not as_text:
            click.echo(format_output({
                "partial": bool(partial_groups),
                "partial_groups": partial_groups,
                "groups": len(groups),
                "total_nodes": len(nodes),
                "healthy_nodes": sum(1 for n in nodes if n["status"] == "healthy"),
                "total_sources": total_sources,
                "total_destinations": total_dests,
                # Present only when health could not be read: no *_red field below is meaningful then.
                **({"health_error": health_error} if health_error else {}),
                "details": group_details,
            }))
            return

        # Text output
        click.echo(f"Cribl Environment Summary")
        click.echo(f"{'=' * 70}")
        if partial_groups:
            click.echo(f"PARTIAL: could not fetch sources/destinations for {', '.join(partial_groups)}")
        click.echo(f"Groups: {len(groups)}  |  Nodes: {len(nodes)} ({sum(1 for n in nodes if n['status'] == 'healthy')} healthy)  |  Sources: {total_sources}  |  Destinations: {total_dests}")
        click.echo()

        for d in group_details:
            node_str = f"{d['healthy_nodes']}/{d['nodes']} healthy" if d["nodes"] else "no nodes"
            header = f"  {d['group']:<30s}  [{d['type']}]  {node_str}"
            if d.get("description"):
                header += f"  — {d['description']}"
            click.echo(header)

            for err in d.get("fetch_errors", []):
                click.echo(f"    (could not fetch {err})")

            if d.get("sources"):
                line = f"    Sources:      {d['sources']}"
                if d.get("sources_red"):
                    line += f"  ({d['sources_red']} RED)"
                click.echo(line)
                if d.get("top_source_types"):
                    click.echo(f"    Top types:    {d['top_source_types']}")

            if d.get("destinations"):
                line = f"    Destinations: {d['destinations']}"
                if d.get("destinations_red"):
                    line += f"  ({d['destinations_red']} RED)"
                click.echo(line)

            click.echo()

    except Exception as e:
        handle_error(e)


@overview_group.command("sources", help="Summarise sources by type for a group.")
@click.option("-g", "--group", default=None, help="Worker group.")
@click.option("--table", "use_table", is_flag=True, help="Output as table.")
def overview_sources(group, use_table):
    """Show source count breakdown by type."""
    try:
        client = get_client()
        from cribl_cli.utils.group_resolver import resolve_group
        g = resolve_group(client, group)

        resp = client.get(f"/api/v1/m/{g}/system/inputs")
        resp.raise_for_status()
        items = resp.json().get("items", [])

        _print_by_type(_health_by_type(client, g, "source", items), use_table)
    except Exception as e:
        handle_error(e)


@overview_group.command("destinations", help="Summarise destinations by type for a group.")
@click.option("-g", "--group", default=None, help="Worker group.")
@click.option("--table", "use_table", is_flag=True, help="Output as table.")
def overview_destinations(group, use_table):
    """Show destination count breakdown by type."""
    try:
        client = get_client()
        from cribl_cli.utils.group_resolver import resolve_group
        g = resolve_group(client, group)

        resp = client.get(f"/api/v1/m/{g}/system/outputs")
        resp.raise_for_status()
        items = resp.json().get("items", [])

        _print_by_type(_health_by_type(client, g, "destination", items), use_table)
    except Exception as e:
        handle_error(e)
