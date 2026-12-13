"""Health of sources, destinations and collectors, per worker group or fleet.

Where each fact comes from (checked against the requests the UI makes):

* **Is it unhealthy?** The group's health metric: ``health.inputs`` /
  ``health.outputs`` on the leader, filtered by ``__worker_group``. 0 is green,
  1 yellow, 2 red. This is what the UI draws its status icons and its
  Critical / Warning counts from. The UI asks for the last 2 minutes; this
  module asks for ``METRIC_WINDOW_S``, because the metric has one value per
  minute, a minute a node has not reported yet reads as 0, and Edge nodes
  report two to three minutes late: in a 2-minute window an Edge item can show
  green while its node says otherwise. The metric also covers things the
  Sources / Destinations lists do not show: sources and destinations inside
  packs, and scheduled collectors.
* **On which nodes, and why?** Each node's own status:
  ``/w/<node>/system/status/inputs|outputs?metrics=true``. One request gives
  the health per worker process, the error with when it was last seen, and the
  parts of an item (a syslog listener, one host of a load-balanced
  destination). ``/w/<node>/system/inputs|outputs`` is not used: on a node with
  several worker processes it leaves out the failing process's error.
* **Why did a collector fail?** The task errors of its last scheduled run.

What is deliberately NOT used: the ``status.health`` the leader returns in
``/m/<group>/system/inputs|outputs``. The leader keys that value by item id
alone, so a source called ``in_syslog`` in one group reports the health of the
``in_syslog`` in another. It is wrong in both directions (healthy items shown
Red, broken items shown Green) whenever two groups share an id.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import httpx

from cribl_cli.api.endpoints.metrics import build_metrics_query, query_metrics
from cribl_cli.utils.concurrency import GROUP_WORKERS, map_concurrent
from cribl_cli.utils.errors import DryRunAbort

# How far back the health metric is read. The leader stores it per minute and
# Edge nodes can report a few minutes late, so two minutes (what the UI uses)
# sometimes shows a broken Edge source as healthy.
METRIC_WINDOW_S = 300
# Above this many nodes the per-node breakdown is skipped unless asked for: it
# costs up to two requests per node (sources, destinations).
NODE_DETAIL_MAX = 20
# When the metric is unavailable the nodes are the only source of health, and
# every pack is one more pair of requests per node. Above this many requests
# for a group, packs are left out (and said so) unless --by-node was passed.
NODE_REQUEST_MAX = 400
# Failing collectors whose task errors are looked up (one request each).
COLLECTOR_DETAIL_MAX = 40

KINDS = ("source", "destination")
LEVEL_NAMES = ("Green", "Yellow", "Red")
NO_METRICS = "No Metrics"

_DIMENSION = {"source": "input", "destination": "output"}
_METRIC = {"source": "health.inputs", "destination": "health.outputs"}
_PLURAL = {"source": "sources", "destination": "destinations"}
_KIND_ORDER = {"source": 0, "destination": 1, "collector": 2}

_INIT_BOILERPLATE = (
    ", please check your configuration, or ensure that your Worker is on the same version as the Leader"
)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def level_of(value: Any) -> int | None:
    """0 / 1 / 2 for a health value in any of the forms the API uses.

    Statuses use "Green" / "Yellow" / "Red", metrics and the parts of an item
    use 0 / 1 / 2. Anything else (missing, "", None) is None: no data.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return max(0, min(2, int(round(value))))
    if isinstance(value, str):
        return {"green": 0, "yellow": 1, "red": 2, "error": 2}.get(value.strip().lower())
    return None


def health_name(level: int | None) -> str:
    return NO_METRICS if level is None else LEVEL_NAMES[level]


def _worst(*levels: int | None) -> int | None:
    known = [lvl for lvl in levels if lvl is not None]
    return max(known) if known else None


def _config_path(kind: str) -> str:
    if kind == "source":
        return "/system/inputs"
    return "/system/outputs"


def _status_path(kind: str) -> str:
    if kind == "source":
        return "/system/status/inputs"
    return "/system/status/outputs"


def _items(resp) -> list[dict]:
    resp.raise_for_status()
    data = resp.json()
    items = data.get("items", []) if isinstance(data, dict) else []
    return [i for i in items if isinstance(i, dict)]


def _host(node: dict) -> str:
    return node.get("hostname") or node.get("id") or "?"


def _node_id(node: dict) -> str:
    return str(node.get("id") or _host(node))


def _first_of_each_config(nodes: list[dict]) -> dict[str, str]:
    """``{node id: id of the first node on the same config version}``.

    Nodes that run one config version hold the same packs, with the same
    sources and destinations in them, so the first can say for the others
    whether a pack has any at all. A node whose version is not known speaks
    only for itself.
    """
    first: dict[str, str] = {}
    by_version: dict[str, str] = {}
    for node in nodes:
        node_id, version = _node_id(node), node.get("config_version")
        first[node_id] = by_version.setdefault(str(version), node_id) if version else node_id
    return first


def _node_labels(nodes: list[dict]) -> dict[str, str]:
    """``{node id: name to show}``: the hostname, plus the id where hostnames repeat.

    Hostnames are not unique (several nodes called ``localhost.localdomain``),
    so nodes are told apart by id and only shown by hostname.
    """
    names = Counter(_host(n) for n in nodes)
    labels: dict[str, str] = {}
    for width in (8, None):
        labels = {}
        for n in nodes:
            node_id = str(n.get("id") or _host(n))
            host = _host(n)
            labels[node_id] = host if names[host] == 1 else f"{host} ({node_id[:width]})"
        if len(set(labels.values())) == len(labels):
            break
    return labels


def _pack_missing(err: Exception) -> bool:
    """True when a node answers that it has no such pack: 404 ``Unknown Pack "<id>"``.

    The status alone is not enough: the leader answers a plain 404 for a node
    that has gone, and that is a node which was not read, not a missing pack.
    """
    response = getattr(err, "response", None)
    if getattr(response, "status_code", None) != 404:
        return False
    try:
        body = str(response.text)
    except Exception:  # noqa: BLE001 -- a body that cannot be read says nothing
        return False
    return "unknown pack" in body.lower()


class _NodeNotAsked(Exception):
    """A request left unsent because its node had just failed to answer another."""


def _pack_note(lead: str, by_pack: dict[str, set[str]], limit: int = 5) -> str:
    """One warning for several packs: ``<lead>: pk (n1, n2); other (n1), +3 more.``"""
    shown = [f"{pack} ({', '.join(sorted(hosts))})" for pack, hosts in sorted(by_pack.items())[:limit]]
    more = len(by_pack) - len(shown)
    return f"{lead}: " + "; ".join(shown) + (f", +{more} more" if more > 0 else "") + "."


def _split_part(rest: str, known: Any) -> tuple[str, str]:
    """``(item id, part)`` from the tail of a metric key, ``<id>[:<part>]``.

    The id is taken to be the longest configured id the tail starts with, so an
    id that itself contains ``:`` is not cut short; an unknown id ends at the
    first ``:``.
    """
    if rest in known:
        return rest, ""
    cut = len(rest)
    while (cut := rest.rfind(":", 0, cut)) != -1:
        if rest[:cut] in known:
            return rest[:cut], rest[cut + 1:]
    head, _, part = rest.partition(":")
    return head, part


def _job_order(job: dict) -> tuple:
    """Sort key that puts a later job run after an earlier one.

    Job ids start ``<epoch seconds>.<sequence>.``; compared as text, sequence
    10 would sort before sequence 9.
    """
    job_id = str(job.get("id", ""))
    numbers = []
    for piece in job_id.split(".")[:2]:
        if not piece.isdigit():
            break
        numbers.append(int(piece))
    return (tuple(numbers), job_id)


def _iso(ms: Any) -> str | None:
    try:
        return datetime.fromtimestamp(float(ms) / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


# ---------------------------------------------------------------------------
# Reading the API
# ---------------------------------------------------------------------------

def fetch_metric_health(
    client, group: str | None = None, *, kinds: tuple[str, ...] = KINDS, window_s: int = METRIC_WINDOW_S
) -> dict[str, dict[str, dict[str, int]]]:
    """Worst health value per item over the last *window_s* seconds.

    Returns ``{group: {kind: {"<type>:<id>[:<part>]": 0|1|2}}}``. With *group*
    the leader filters to that group; without it every group comes back in the
    same two requests. Pack items are keyed ``<type>:<pack>.<id>`` and
    scheduled collectors ``collection:<id>``.
    """
    out: dict[str, dict[str, dict[str, int]]] = {}
    for kind in kinds:
        dim = _DIMENSION[kind]
        payload = build_metrics_query(
            [f'max("{_METRIC[kind]}").as("health")'],
            where=f"__worker_group=={json.dumps(group)}" if group else None,
            split_by=[dim, "__worker_group"],
            earliest_seconds=window_s,
        )
        data = query_metrics(client, payload)
        rows = data.get("results", []) if isinstance(data, dict) else []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            grp, key, level = row.get("__worker_group"), row.get(dim), level_of(row.get("health"))
            if not grp or not key or level is None:
                continue  # rows without a group or an item are roll-ups
            bucket = out.setdefault(str(grp), {}).setdefault(kind, {})
            bucket[str(key)] = max(level, bucket.get(str(key), 0))
    return out


def list_config(client, group: str, kind: str) -> list[dict]:
    """The group's configured sources or destinations (id, type, disabled)."""
    return _items(client.get(f"/api/v1/m/{group}{_config_path(kind)}"))


# Asks the status endpoints to include each item's parts and counters.
_WITH_PARTS = {"metrics": "true"}


def node_status(client, node_id: str, kind: str) -> list[dict]:
    """One node's status per item: health, health per worker process, error, parts."""
    return _items(client.get(
        f"/api/v1/w/{quote(node_id, safe='')}{_status_path(kind)}", params=_WITH_PARTS
    ))


def node_pack_status(client, node_id: str, pack: str, kind: str) -> list[dict]:
    """One node's status for the sources or destinations inside a pack."""
    return _items(client.get(
        f"/api/v1/w/{quote(node_id, safe='')}/p/{quote(pack, safe='')}{_status_path(kind)}",
        params=_WITH_PARTS,
    ))


def list_pack_ids(client, group: str) -> list[str]:
    return [str(p["id"]) for p in _items(client.get(f"/api/v1/m/{group}/packs")) if p.get("id")]


def _saved(jobs: list[dict]) -> dict[str, dict]:
    out = {}
    for job in jobs:
        if job.get("type") != "collection" or not job.get("id"):
            continue
        schedule = job.get("schedule") if isinstance(job.get("schedule"), dict) else {}
        out[str(job["id"])] = {"enabled": bool(schedule.get("enabled")), "cron": schedule.get("cronSchedule")}
    return out


def list_saved_collectors(client, group: str) -> dict[str, dict]:
    """The group's saved collectors: ``{id: {enabled, cron}}`` for its schedule."""
    return _saved(_items(client.get(f"/api/v1/m/{group}/lib/jobs")))


def list_pack_collectors(client, group: str, pack: str) -> dict[str, dict]:
    """The saved collectors inside one pack, in the same form."""
    return _saved(_items(client.get(f"/api/v1/m/{group}/p/{quote(pack, safe='')}/lib/jobs")))


def list_job_runs(client, group: str) -> list[dict]:
    return _items(client.get(f"/api/v1/m/{group}/jobs"))


def job_task_errors(client, group: str, job_id: str) -> list[dict]:
    """Task errors of one job run. The endpoint answers with one JSON object per line."""
    resp = client.get(f"/api/v1/m/{group}/jobs/{quote(job_id, safe='')}/errors")
    resp.raise_for_status()
    errors = []
    for line in (resp.text or "").splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            errors.append(obj)
    return errors


# ---------------------------------------------------------------------------
# Turning a status into a reason
# ---------------------------------------------------------------------------

def _join(pieces: list[str]) -> str:
    """Join message fragments, dropping blanks and ones another already says."""
    kept: list[str] = []
    for piece in (p.strip() for p in pieces if p and p.strip()):
        if any(piece in other for other in kept):
            continue
        kept = [k for k in kept if k not in piece] + [piece]
    return ": ".join([k.rstrip(".") for k in kept[:-1]] + kept[-1:])


def _error_chain(error: Any) -> tuple[list[str], str]:
    """Every message in an error and its nested causes, outermost first, plus the first hint.

    Cribl nests the cause under ``details``, ``error`` or ``reason`` (each a
    string or another object), in no fixed arrangement.
    """
    pieces: list[str] = []
    hints: list[str] = []

    def walk(node: Any, depth: int) -> None:
        if isinstance(node, str):
            pieces.append(node[:200])
        if not isinstance(node, dict) or depth > 4:
            return
        if node.get("message"):
            # Drop Cribl's generic advice; the cause that follows is the useful part.
            pieces.append(str(node["message"]).replace(_INIT_BOILERPLATE, "")[:200])
        if node.get("hint"):
            hints.append(str(node["hint"]))
        if isinstance(node.get("path"), str):
            pieces.append(node["path"])
        for key in ("details", "error", "reason"):
            walk(node.get(key), depth + 1)

    walk(error, 0)
    return pieces, (hints[0] if hints else "")


def error_text(error: Any) -> str:
    """Flatten a status ``error`` object into one line: message, causes, hint."""
    pieces, hint = _error_chain(error)
    text = _join(pieces)
    return f"{text} ({hint})" if hint and text else text


def _root_cause(error: Any) -> str:
    """The innermost cause an error names."""
    pieces, _hint = _error_chain(error)
    return pieces[-1].strip() if pieces else ""


def _error_time(error: Any) -> str | None:
    details = error.get("details") if isinstance(error, dict) else None
    seen = details.get("throttledLatestSeen") if isinstance(details, dict) else None
    # "2026-12-05T11:41:55.093Z" -> "2026-12-05T11:41:55Z", like the other timestamps here.
    return re.sub(r"\.\d+Z$", "Z", str(seen)) if seen else None


def _last_error_time(status: Any) -> str | None:
    """When a status last saw its error: on the item itself or on one of its parts."""
    if not isinstance(status, dict):
        return None
    times = [_error_time(status.get("error"))]
    metrics = status.get("metrics")
    parts = metrics.get("items") if isinstance(metrics, dict) else None
    for part in parts if isinstance(parts, list) else []:
        sub = part.get("status") if isinstance(part, dict) else None
        if isinstance(sub, dict):
            times.append(_error_time(sub.get("error")))
    times = [t for t in times if t]
    return max(times) if times else None


def status_reason(status: Any) -> str:
    """Why an input/output is unhealthy, from a node's own status.

    The reason is either on the item itself (``status.error``) or on one of its
    parts under ``status.metrics.items`` -- a listener such as "UDP 0.0.0.0:514"
    or a downstream host such as "splunk.example.com:9997".
    """
    if not isinstance(status, dict):
        return ""
    reasons: list[str] = []
    own = error_text(status.get("error"))
    if own:
        reasons.append(own)
    metrics = status.get("metrics")
    parts = metrics.get("items") if isinstance(metrics, dict) else None
    parts = parts if isinstance(parts, list) else []
    for part in parts:
        sub = part.get("status") if isinstance(part, dict) else None
        if not isinstance(sub, dict) or not (level_of(sub.get("health")) or 0):
            continue
        name = " ".join(str(part[k]) for k in ("name", "address") if part.get(k)) or "part"
        text = error_text(sub.get("error")) or health_name(level_of(sub.get("health")))
        cause = _root_cause(sub.get("error"))
        if own and (name in own or (cause and cause in own)):
            continue  # the item's own error already names this part or its cause
        reasons.append(f"{name}: {text}")
    if not reasons:
        # No error recorded (typical for Yellow): fall back to parts that have
        # counted send errors, e.g. one endpoint of a load-balanced destination.
        for part in parts:
            sub = part.get("status") if isinstance(part, dict) else None
            sub_metrics = sub.get("metrics") if isinstance(sub, dict) else None
            count = sub_metrics.get("errorCount") if isinstance(sub_metrics, dict) else None
            if count:
                reasons.append(f"{part.get('name', 'part')}: {count} send error(s)")
    return "; ".join(reasons)[:300]


def job_error_text(error: Any) -> str:
    """One line from a collector task error, following its chain of causes."""
    pieces: list[str] = []
    node, first = error, True
    while isinstance(node, dict):
        details = node.get("details")
        code = (details.get("statusCode") if isinstance(details, dict) else None) or node.get("statusCode")
        if isinstance(details, dict) and code and (details.get("host") or details.get("response")):
            where = f"{details.get('host') or ''}{details.get('path') or ''}"
            body = str(details.get("response") or "").strip()[:120]
            pieces.append(f"HTTP {code}" + (f" from {where}" if where else "") + (f": {body}" if body else ""))
        elif node.get("message"):
            name = str(node.get("name") or "")
            msg = str(node["message"])[:160]
            pieces.append(f"{name}: {msg}" if first and name and name != "Error" else msg)
        first = False
        node = node.get("reason")
    kept: list[str] = []
    for piece in pieces:
        if piece and piece not in kept:
            kept.append(piece)
    return "; ".join(kept)[:300]


# ---------------------------------------------------------------------------
# Matching metric rows to configured items
# ---------------------------------------------------------------------------

def _new_entry(kind: str, item_id: str, item_type: str, *, pack: str | None = None,
               disabled: bool = False, listed: bool = True) -> dict:
    return {
        "kind": kind, "id": item_id, "type": item_type, "pack": pack, "disabled": disabled,
        "listed": listed, "metric": None, "parts": {},
    }


def _record(entry: dict, part: str, level: int) -> None:
    if part:
        entry["parts"][part] = max(level, entry["parts"].get(part, 0))
    else:
        entry["metric"] = max(level, entry["metric"] or 0)


def _metric_level(entry: dict) -> int | None:
    """The item's own row; without one, the worst of its parts.

    That holds for an item the leader lists, whose id is known. The id of an
    item inside a pack is cut out of the metric row at the first ``:`` until a
    node names the pack's items, so its "part" may be an item of its own
    (``a`` and ``a:b``): there the worse of the row and the parts counts, or a
    Red ``a:b`` would hide behind a Green ``a``.
    """
    own, parts = entry["metric"], entry["parts"]
    if own is not None and (entry["listed"] or not parts):
        return own
    return _worst(own, *parts.values())


def match_levels(rows: dict[str, int], items: list[dict]) -> dict[str, int | None]:
    """``{item id: 0|1|2|None}`` for a group's configured items of one kind.

    Rows are matched on the id alone: the metric's type prefix does not always
    equal the configured type (``cribl:CriblMetrics`` is type ``criblmetrics``).
    ``collection:`` rows are scheduled collectors, which have ids of their own
    and may reuse a source's: they are never a source's health.
    """
    entries = {str(i.get("id")): _new_entry("", str(i.get("id")), str(i.get("type") or "")) for i in items}
    for key, level in rows.items():
        typ, _, rest = key.partition(":")
        if typ == "collection":
            continue
        head, part = _split_part(rest, entries)
        if head in entries:
            _record(entries[head], part, level)
    return {item_id: _metric_level(entry) for item_id, entry in entries.items()}


def annotate_health(client, group: str, kind: str, items: list[dict]) -> None:
    """Replace each item's ``status`` with ``{"health": ...}`` from the group's metric.

    For ``sources list|get`` and ``destinations list|get``: the status the
    leader puts on these items is not the group's (see the module docstring),
    so it is dropped rather than passed on. Disabled items run nowhere and get
    no status; a failed lookup is reported as ``Unknown`` and never raises.
    """
    items = [i for i in items if isinstance(i, dict)]
    error = None
    levels: dict[str, int | None] = {}
    try:
        rows = fetch_metric_health(client, group, kinds=(kind,)).get(group, {}).get(kind, {})
        levels = match_levels(rows, items)
    except DryRunAbort:
        raise
    except Exception as exc:  # noqa: BLE001 -- the config is still worth showing
        error = str(exc)[:200] or type(exc).__name__
    for item in items:
        item.pop("status", None)
        if item.get("disabled"):
            continue
        if error is not None:
            item["status"] = {"health": "Unknown", "error": error}
            continue
        level = levels.get(str(item.get("id")))
        if level is None and item.get("type") == "default":
            continue  # the Default destination is a pointer with no health of its own
        item["status"] = {"health": health_name(level)}


# ---------------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------------

def check_groups(
    client,
    targets: list[tuple[str, list[dict]]],
    *,
    node_detail: bool | None = None,
    collectors: bool = True,
    disconnected: dict[str, list[str]] | None = None,
) -> list[dict]:
    """Check the sources, destinations and collectors of each target group.

    *targets* is ``[(group id, its connected nodes)]``. Returns one dict per
    group: ``{group, nodes, nodes_disconnected, healthy, window_seconds,
    summary, unhealthy, items, warnings}``. A group with no connected nodes
    runs nothing, so it has no health data: its items are ``No Metrics`` and
    ``healthy`` is None, never True. A group that cannot be read at all carries
    ``error`` instead.

    *disconnected* is ``{group id: [hostnames]}`` of nodes the leader has lost.
    They cannot be asked anything, so they are left out of the check, counted
    in ``nodes_disconnected`` and named in a warning.

    ``healthy`` is True only when something was measured and nothing is wrong;
    False when anything is unhealthy; None when there is no health data.

    Which nodes are asked (``node_detail``):

    * None (default): the metric decides what is unhealthy, and the nodes of a
      group are asked only to explain what it flagged, for groups of up to
      ``NODE_DETAIL_MAX`` nodes. A group the metric shows as all green costs no
      node requests.
    * True (``--by-node``): every node is asked about the group's own sources
      and destinations and about each pack's, whatever the metric says, so
      what turned unhealthy since the metric last heard of it is still caught.
    * False: nodes are never asked while the metric is available.

    When the metric has nothing for a group, its nodes are the only source of
    health: they are asked regardless (up to ``NODE_DETAIL_MAX`` nodes unless
    True), about the group's own items and about each pack's. Whatever could
    not be asked then was not measured at all, so such a group is never
    reported healthy: its verdict is None unless something is unhealthy.
    """
    groups = [g for g, _ in targets]
    nodes_of = {g: list(nodes) for g, nodes in targets}
    warnings: dict[str, list[str]] = {g: [] for g in groups}
    errors: dict[str, Exception] = {}
    live = [g for g in groups if nodes_of[g]]

    # 1. The health metric: one pair of requests for every group.
    metric: dict[str, dict[str, dict[str, int]]] = {}
    metric_ok = {g: True for g in groups}
    if live:
        try:
            metric = fetch_metric_health(client, live[0] if len(live) == 1 else None)
        except DryRunAbort:
            raise
        except Exception as exc:  # noqa: BLE001 -- fall back to asking the nodes
            note = (f"The health metric could not be read ({str(exc)[:120] or type(exc).__name__}); "
                    "health below comes from each node's own status only.")
            for g in live:
                metric_ok[g] = False
                warnings[g].append(note)

    # 2. What is configured (the leader's lists; their status values are ignored).
    configured: dict[tuple[str, str], list[dict]] = {}
    saved: dict[tuple[str, str | None], dict[str, dict] | None] = {}  # (group, pack) -> saved collectors
    tasks: list[tuple] = [("config", g, kind) for g in groups for kind in KINDS]
    tasks += [("collectors", g) for g in groups]

    def read(task: tuple):
        if task[0] == "config":
            return list_config(client, task[1], task[2])
        return list_saved_collectors(client, task[1])

    for task, result, err in map_concurrent(read, tasks, GROUP_WORKERS, retry_transient=True):
        if task[0] == "config":
            if err is not None:
                errors.setdefault(task[1], err)
            configured[(task[1], task[2])] = result or []
        else:
            # None = could not be read (fleets have no collectors at all).
            saved[(task[1], None)] = result if err is None else None

    # A group with connected nodes and no metric rows at all has not been
    # measured (nodes only just connected, or a leader without this metric):
    # that is "unknown", so ask its nodes instead of calling it healthy. What
    # the group lists does not settle it: a group can run only pack sources.
    for g in live:
        if metric_ok[g] and g not in errors and not metric.get(g):
            metric_ok[g] = False
            warnings[g].append(
                f"The health metric has no data for '{g}' in the last {METRIC_WINDOW_S // 60} minutes; "
                "health below comes from each node's own status only."
            )

    # 3. Match metric rows to configured items; note what is left over.
    entries: dict[str, dict[tuple, dict]] = {g: {} for g in groups}
    leftovers: dict[str, list[tuple[str, str, str, int]]] = {g: [] for g in groups}
    collector_rows: dict[str, dict[str, int]] = {g: {} for g in groups}
    for g in groups:
        for kind in KINDS:
            for item in configured.get((g, kind), []):
                key = (kind, None, str(item.get("id", "?")))
                entry = entries[g][key] = _new_entry(
                    kind, key[2], str(item.get("type") or "?"), disabled=bool(item.get("disabled")),
                )
                if entry["type"] == "router" and isinstance(item.get("rules"), list):
                    entry["routes_to"] = [str(r["output"]) for r in item["rules"]
                                          if isinstance(r, dict) and r.get("output")]
            own_ids = {item_id for k, _pack, item_id in entries[g] if k == kind}
            for row_key, level in metric.get(g, {}).get(kind, {}).items():
                typ, _, rest = row_key.partition(":")
                if not rest:
                    continue
                if kind == "source" and typ == "collection":
                    collector_rows[g][rest] = max(level, collector_rows[g].get(rest, 0))
                    continue
                head, part = _split_part(rest, own_ids)
                entry = entries[g].get((kind, None, head))
                if entry is not None:
                    _record(entry, part, level)
                else:
                    leftovers[g].append((kind, typ, rest, level))

    # Left-over rows are items inside packs (<pack>.<id>) or things with no
    # entry in the lists (project subscriptions). Pack ids tell them apart.
    packs: dict[str, list[str]] = {}
    need_packs = [g for g in live if g not in errors and (
        leftovers[g] or not metric_ok[g] or node_detail is True
        or any("." in cid for cid, lvl in collector_rows[g].items() if lvl)
    )]
    packs_unlisted: set[str] = set()  # groups whose pack list could not be read
    for g, result, err in map_concurrent(
        lambda g: list_pack_ids(client, g), need_packs, GROUP_WORKERS, retry_transient=True
    ):
        if err is not None:
            if isinstance(err, DryRunAbort):
                raise err
            packs_unlisted.add(g)
            warnings[g].append(
                f"The packs of '{g}' could not be listed ({str(err)[:120] or type(err).__name__}): what is "
                "inside packs was not checked on the nodes, and anything the health metric reports for "
                "it is shown under its metric name (<pack>.<id>)."
            )
        packs[g] = sorted(result or [], key=len, reverse=True) if err is None else []

    # The ids of a pack's items are not in any list read so far, so a row
    # "<id>:<part>" is cut at its first ":" for now; the rows are kept to be
    # matched again once the nodes have named the items (step 4).
    pack_rows: dict[str, dict[tuple, list[tuple]]] = {g: {} for g in groups}
    for g in groups:
        for kind, typ, rest, level in leftovers[g]:
            pack, tail = _split_pack(rest, packs.get(g, []))
            if pack is not None:
                pack_rows[g].setdefault((kind, pack), []).append((typ, tail, level))
            head, _, part = tail.partition(":")
            entry = entries[g].setdefault(
                (kind, pack, head), _new_entry(kind, head, typ, pack=pack, listed=False)
            )
            _record(entry, part, level)

    # 4. Ask the nodes: which ones, and why.
    def flagged(g: str) -> list[dict]:
        return [e for e in entries[g].values() if not e["disabled"] and (_metric_level(e) or 0) >= 1]

    labels = {g: _node_labels(nodes_of[g]) for g in groups}
    node_tasks: list[tuple] = []
    # (group, node, kind, pack, id of the node asked first): asked only if that
    # node has something in the pack, or could not say (see below).
    later: list[tuple] = []
    detailed: dict[str, set] = {g: set() for g in groups}
    # Groups whose verdict rests on asking the nodes (no metric, or --by-node)
    # and where something could not be asked.
    partial: dict[str, bool] = {g: False for g in groups}
    by_nodes = {g: not metric_ok[g] or node_detail is True for g in groups}
    for g in live:
        if g in errors:
            continue
        nodes = nodes_of[g]
        bad = flagged(g)
        forced = node_detail is True
        too_many = not forced and len(nodes) > NODE_DETAIL_MAX
        own = {(kind, None) for kind in KINDS}
        in_packs = {(kind, pack) for pack in packs.get(g, []) for kind in KINDS}
        flagged_scopes = {(e["kind"], e["pack"]) for e in bad if e["listed"] or e["pack"]}
        if g in packs_unlisted and by_nodes[g]:
            partial[g] = True  # the packs were to be checked on the nodes, and are not known
        if metric_ok[g]:
            # The metric says what is unhealthy; nodes explain it. With
            # --by-node they are asked about everything regardless, packs
            # included, which also catches what the metric has not heard yet.
            if node_detail is False or (not bad and not forced):
                continue
            if too_many:
                warnings[g].append(
                    f"Per-node breakdown skipped: '{g}' has {len(nodes)} nodes "
                    f"(limit {NODE_DETAIL_MAX}). Pass --by-node to fetch it anyway."
                )
                continue
            scopes = flagged_scopes | (own | in_packs if forced else set())
        else:
            # Without the metric the nodes are the only source of health, so
            # they are asked even under --no-by-node -- but never a large
            # group unasked-for -- and about every pack as well.
            if too_many:
                warnings[g].append(
                    f"'{g}' has {len(nodes)} nodes (limit {NODE_DETAIL_MAX}), so they were not asked one by one. "
                    "Pass --by-node to check every node."
                )
                continue
            cost = len(own) * len(nodes) + len(in_packs) * len(set(_first_of_each_config(nodes).values()))
            if in_packs and not forced and cost > NODE_REQUEST_MAX:
                warnings[g].append(
                    f"Sources and destinations inside the {len(packs[g])} pack(s) of '{g}' were not checked: "
                    f"without the health metric that takes at least {cost} requests. "
                    "Pass --by-node to check them anyway."
                )
                in_packs = set()
                partial[g] = True
            scopes = own | in_packs | flagged_scopes
        # The group's own items first, then the packs: a node is asked about
        # its own before any one pack can use up its patience (see `ask`).
        first = _first_of_each_config(nodes)
        for kind, pack in sorted(scopes, key=lambda s: (s[1] is not None, s[0], s[1] or "")):
            detailed[g].add((kind, pack))
            # A pack that nothing flagged is asked about to find out whether it
            # has any source or destination at all, and most have none: one
            # node per config version can say that for the rest.
            looking = pack is not None and (kind, pack) not in flagged_scopes
            for node in nodes:
                asked_first = first[_node_id(node)]
                if looking and asked_first != _node_id(node):
                    later.append((g, node, kind, pack, asked_first))
                else:
                    node_tasks.append((g, node, kind, pack))

    # A node that times out or cannot be reached is not asked again: with one
    # pair of requests per pack, a single hung node would otherwise cost a
    # timeout for every pack. What was already under way finishes; the rest
    # of that node's requests are answered here, at once.
    #
    # A timeout on one pack's status says only that packs are slow on that
    # node: its other packs are not asked, but its own status still is, so a
    # node that answers for itself is never reported unreachable because of a
    # pack. (Deciding that from whichever request happened to time out first
    # made the same deployment read differently from run to run.)
    silent: set[str] = set()        # the node's own status did not answer: ask it nothing more
    silent_packs: set[str] = set()  # a pack's status did not answer: ask it about no more packs

    def ask(task: tuple):
        _g, node, kind, pack = task
        node_id = str(node.get("id"))
        if node_id in silent or (pack is not None and node_id in silent_packs):
            raise _NodeNotAsked(node_id)
        try:
            if pack is not None:
                return node_pack_status(client, node["id"], pack, kind)
            return node_status(client, node["id"], kind)
        except httpx.TransportError:  # timeouts and failed connections, not an HTTP answer
            (silent if pack is None else silent_packs).add(node_id)
            raise

    unreachable: dict[str, set[str]] = {g: set() for g in groups}
    # group -> pack -> nodes. "absent": the node says it has no such pack (404),
    # so nothing of it runs there. "unread": the node did not answer for it.
    pack_absent: dict[str, dict[str, set[str]]] = {g: {} for g in groups}
    pack_unread: dict[str, dict[str, set[str]]] = {g: {} for g in groups}
    views: dict[tuple, dict[str, dict]] = {}  # (group, kind, pack, node id) -> {item id: {...}}

    def note_pack_items(g: str, kind: str, pack: str) -> set[str]:
        """Make sure every item the nodes report for a pack has an entry; return their ids.

        An item inside a pack is in no list the leader gave us: when the
        metric did not mention it either, the node is how we know of it.
        """
        known: set[str] = set()
        for (vg, vkind, vpack, _node), view in views.items():
            if (vg, vkind, vpack) != (g, kind, pack):
                continue
            known.update(view)
            for item_id, slot in view.items():
                if slot["level"] is not None:
                    entries[g].setdefault(
                        (kind, pack, item_id), _new_entry(kind, item_id, slot["type"], pack=pack, listed=False),
                    )
        return known

    def record(task: tuple, result, err) -> None:
        g, node, kind, pack = task
        node_id = _node_id(node)
        if err is not None:
            if isinstance(err, DryRunAbort):
                raise err
            label = labels[g].get(node_id, _host(node))
            if pack is None:
                unreachable[g].add(label)
            else:
                (pack_absent if _pack_missing(err) else pack_unread)[g].setdefault(pack, set()).add(label)
            return
        view = views.setdefault((g, kind, pack, node_id), {})
        for item in result:
            if not item.get("id"):
                # A node answers for a pack with no source (or destination)
                # with one nameless `{"status": {"health": "Unknown"}}`: that
                # is "nothing here", not an item.
                continue
            status = item.get("status") if isinstance(item.get("status"), dict) else {}
            view[str(item["id"])] = {
                "type": str(item.get("type") or "?"),
                "level": level_of(status.get("health")),
                "counts": status.get("healthCounts"),
                "error": status.get("error"),
                "parts": status.get("metrics"),
            }

    for task, result, err in map_concurrent(ask, node_tasks):
        record(task, result, err)
    # Where the node asked first has no source (or destination) in a pack, the
    # nodes on its config version have none either and are not asked. Where it
    # has some, or did not say, they are asked like any other.
    rest = [(g, node, kind, pack) for g, node, kind, pack, asked_first in later
            if views.get((g, kind, pack, asked_first)) != {}]
    for task, result, err in map_concurrent(ask, rest):
        record(task, result, err)

    for g in groups:
        for kind, pack in sorted(detailed[g], key=lambda s: (s[0], s[1] or "")):
            if pack is None:
                continue
            known = note_pack_items(g, kind, pack)
            rows = pack_rows[g].get((kind, pack), [])
            # Now that the nodes have named the pack's items, match its metric
            # rows against those ids, longest first, as for the group's own:
            # "a:b" may be an item, not part "b" of an item "a".
            if not known or all(_split_part(tail, known) == tail.partition(":")[::2] for _t, tail, _l in rows):
                continue
            for _typ, tail, _level in rows:
                entries[g].pop((kind, pack, tail.partition(":")[0]), None)
            note_pack_items(g, kind, pack)
            for typ, tail, level in rows:
                head, part = _split_part(tail, known)
                entry = entries[g].setdefault(
                    (kind, pack, head), _new_entry(kind, head, typ, pack=pack, listed=False)
                )
                _record(entry, part, level)

    for g in groups:
        unread = {pack: hosts - unreachable[g] for pack, hosts in pack_unread[g].items()}
        unread = {pack: hosts for pack, hosts in unread.items() if hosts}  # the rest are named just below
        if unreachable[g]:
            warnings[g].append(
                "Could not read per-node status from: " + ", ".join(sorted(unreachable[g]))
                + " (try a higher --timeout)."
            )
        if unread:
            warnings[g].append(_pack_note("Could not read the status of pack(s)", unread))
        if pack_absent[g]:
            warnings[g].append(_pack_note("Pack(s) the leader lists that are not on every node", pack_absent[g]))
        # Where the nodes were to settle it (no metric, or --by-node), a group
        # is only as checked as its nodes were: a node or a pack that did not
        # answer was not measured at all. Otherwise the metric is the verdict
        # and the nodes only explain what it flagged.
        if by_nodes[g] and (unreachable[g] or unread):
            partial[g] = True

    # 5. Collectors: the metric says a scheduled run failed; the job says why.
    collector_results: dict[str, list[dict]] = {g: [] for g in groups}
    if collectors:
        wanted = [g for g in live if g not in errors and (
            any(lvl for lvl in collector_rows[g].values()) or not metric_ok[g]
        )]
        runs: dict[str, list[dict] | None] = {}
        for g, result, err in map_concurrent(
            lambda g: list_job_runs(client, g), wanted, GROUP_WORKERS, retry_transient=True
        ):
            runs[g] = result if err is None else None
        for g in wanted:
            collector_results[g] = _collector_rows(g, collector_rows[g], runs[g], packs.get(g, []), metric_ok[g])
        # A collector with no run left in the job list is known only from the
        # metric, which keeps its last value: make sure it is still scheduled.
        unverified = sorted({(g, row["pack"]) for g in wanted for row in collector_results[g]
                             if not row.get("job_id") and row.get("pack")})
        for (g, pack), result, err in map_concurrent(
            lambda t: list_pack_collectors(client, t[0], t[1]), unverified
        ):
            saved[(g, pack)] = result if err is None else None
        for g in wanted:
            collector_results[g] = [row for row in collector_results[g] if _still_scheduled(row, saved)]
        lookups = [(g, row) for g in wanted for row in collector_results[g] if row.get("job_id")]
        lookups = lookups[:COLLECTOR_DETAIL_MAX]
        for (_g, row), result, err in map_concurrent(
            lambda t: job_task_errors(client, t[0], t[1]["job_id"]), lookups
        ):
            if err is None and result:
                row["message"] = job_error_text(result[0].get("error")) or row["message"]

    # 6. Put it together.
    results = []
    for g in groups:
        if g in errors:
            results.append({
                "group": g, "nodes": len(nodes_of[g]),
                "nodes_disconnected": len((disconnected or {}).get(g, [])),
                "healthy": None, "window_seconds": METRIC_WINDOW_S,
                "summary": {}, "unhealthy": [], "items": [],
                "warnings": [f"Group '{g}' could not be read: {str(errors[g])[:200]}"],
                "error": str(errors[g])[:300], "_exception": errors[g],
            })
            continue
        results.append(_assemble(
            g, nodes_of[g], labels[g], entries[g], views, detailed[g], unreachable[g],
            collector_results[g], len(saved.get((g, None)) or {}), warnings[g],
            sorted((disconnected or {}).get(g, [])), pack_unread[g], partial[g],
        ))
    return results


def _split_pack(rest: str, pack_ids: list[str]) -> tuple[str | None, str]:
    """``("<pack>", "<id>[:part]")`` when *rest* starts with an installed pack's id."""
    for pack in pack_ids:  # longest first
        if rest.startswith(pack + "."):
            return pack, rest[len(pack) + 1:]
    return None, rest


def _still_scheduled(row: dict, saved: dict) -> bool:
    """False when a collector reported without a run is gone or no longer scheduled."""
    if row.get("job_id"):
        return True
    known = saved.get((row["group"], row.get("pack")))
    if known is None:
        return True  # its config could not be read: report it rather than hide it
    config = known.get(row["id"])
    if config is None or not config["enabled"]:
        return False
    if config.get("cron"):
        row["schedule"] = config["cron"]
    return True


def _collector_rows(group: str, flagged: dict[str, int], runs: list[dict] | None,
                    pack_ids: list[str], metric_ok: bool) -> list[dict]:
    """One row per collector whose last scheduled run had failed tasks."""
    latest: dict[str, dict] = {}
    for job in runs or []:
        args = job.get("args") if isinstance(job.get("args"), dict) else {}
        if args.get("type") != "collection" or not args.get("id"):
            continue
        run = args.get("run") if isinstance(args.get("run"), dict) else {}
        state = (job.get("status") or {}).get("state") if isinstance(job.get("status"), dict) else None
        if run.get("type") != "scheduled" or state not in ("finished", "failed"):
            continue  # ad hoc runs and runs still in flight say nothing about the schedule
        newest = latest.get(str(args["id"]))
        if newest is None or _job_order(job) > _job_order(newest):
            latest[str(args["id"])] = job

    rows = []
    ids = sorted(set(flagged) | (set(latest) if not metric_ok else set()))
    for cid in ids:
        level = flagged.get(cid, 0)
        job = latest.get(cid)
        if metric_ok and not level:
            continue
        if job is not None:
            stats = job.get("stats") if isinstance(job.get("stats"), dict) else {}
            tasks = stats.get("tasks") if isinstance(stats.get("tasks"), dict) else {}
            failed = int(tasks.get("failed") or 0) + int(tasks.get("orphaned") or 0)
            state = (job.get("status") or {}).get("state")
            if not failed and state != "failed":
                continue  # the newest run succeeded: the metric is a few minutes behind
            args = job["args"]
            collector = args.get("collector") if isinstance(args.get("collector"), dict) else {}
            times = stats.get("state") if isinstance(stats.get("state"), dict) else {}
            schedule = args.get("schedule") if isinstance(args.get("schedule"), dict) else {}
            pack, short = _split_pack(cid, pack_ids)
            row = {
                "group": group, "kind": "collector", "id": short, "type": str(collector.get("type") or "collection"),
                **({"pack": pack} if pack else {}),
                "health": "Red",
                "message": f"{failed} of {tasks.get('count', failed)} task(s) failed in the last scheduled run"
                           if failed else "The last scheduled run failed",
                "failed_tasks": failed,
                "last_run": _iso(times.get("finished") or times.get("failed") or times.get("running")),
                **({"schedule": schedule["cronSchedule"]} if schedule.get("cronSchedule") else {}),
                "job_id": str(job.get("id")),
            }
        else:
            pack, short = _split_pack(cid, pack_ids)
            row = {
                "group": group, "kind": "collector", "id": short, "type": "collection",
                **({"pack": pack} if pack else {}),
                "health": health_name(level),
                "message": "Its last scheduled run failed. That run is no longer in the job list, "
                           "so the task error is not available; run it again to see it."
                           if runs is not None else
                           "Its last scheduled run failed (the job list could not be read for details).",
            }
        rows.append(row)
    return rows


def _assemble(group: str, nodes: list[dict], labels: dict[str, str], entries: dict[tuple, dict],
              views: dict, detailed: set, unreachable: set[str], collector_rows: list[dict],
              saved_collectors: int, warnings: list[str], gone: list[str],
              pack_unread: dict[str, set[str]] | None = None, partial: bool = False) -> dict:
    has_nodes = bool(nodes)
    warnings = list(warnings)
    lost = ", ".join(gone[:5]) + (f", +{len(gone) - 5} more" if len(gone) > 5 else "")
    if not has_nodes:
        warnings.append(
            f"Group '{group}' has no connected nodes"
            + (f" ({len(gone)} disconnected: {lost})" if gone else "")
            + ", so nothing is running this config. "
            "Its sources and destinations have no health data (the UI shows them as "
            "\"No Metrics\"); this is not a healthy result."
        )
    elif gone:
        warnings.append(
            f"{len(gone)} of {len(nodes) + len(gone)} node(s) in '{group}' are disconnected "
            f"({lost}) and are not part of this check."
        )

    def blank() -> dict:
        return {"total": 0, "disabled": 0, "healthy": 0, "warning": 0, "critical": 0, "no_metrics": 0}

    summary: dict[str, dict[str, int]] = {
        "sources": blank(), "destinations": blank(),
        # "total" is the group's own saved collectors (the UI lists them as No
        # Metrics); collectors inside packs are only known when they fail.
        "collectors": {"total": saved_collectors,
                       "failing": sum(1 for r in collector_rows if not r.get("pack"))},
        "pack_sources": {"total": 0, "healthy": 0, "warning": 0, "critical": 0},
        "pack_destinations": {"total": 0, "healthy": 0, "warning": 0, "critical": 0},
        "pack_collectors": {"failing": sum(1 for r in collector_rows if r.get("pack"))},
        # What the metric reports that is in none of the group's lists and in
        # no pack (project subscriptions): known only from the metric.
        "unlisted_sources": {"total": 0, "healthy": 0, "warning": 0, "critical": 0},
        "unlisted_destinations": {"total": 0, "healthy": 0, "warning": 0, "critical": 0},
    }
    levels: dict[tuple, int | None] = {}
    unhealthy: list[dict] = []
    items: list[dict] = []
    measured = unmeasured = 0  # active items with / without any health data

    for (kind, pack, item_id), entry in entries.items():
        counts = summary[
            _PLURAL[kind] if entry["listed"] else f"{'pack' if entry['pack'] else 'unlisted'}_{_PLURAL[kind]}"
        ]
        if entry["listed"]:
            counts["total"] += 1
            if entry["disabled"]:
                counts["disabled"] += 1
                continue

        had_detail = (kind, pack) in detailed
        per_node: dict[str, dict] = {}
        if had_detail:
            for node_id, label in labels.items():
                slot = views.get((group, kind, pack, node_id), {}).get(item_id)
                if slot is not None and slot.get("level") is not None:
                    per_node[label] = slot

        level = _worst(_metric_level(entry), *(slot["level"] for slot in per_node.values()))
        if not has_nodes:
            level = None
        elif level is None and entry["type"] == "default" and entry["listed"]:
            # The "Default" destination is only a pointer to another one and
            # has no status of its own; the UI counts it as healthy.
            level = 0

        if entry["listed"]:
            counts[("healthy", "warning", "critical")[level] if level is not None else "no_metrics"] += 1
            if entry["type"] != "default":
                measured += level is not None
                unmeasured += level is None
        else:
            # Not in the group's lists: an item inside a pack, or one the
            # metric alone knows (a project subscription). Counted, so the
            # summary adds up to the rows below.
            if level is None:
                continue  # known only from a node that reports no health for it
            counts["total"] += 1
            counts[("healthy", "warning", "critical")[level]] += 1
            measured += 1
            if not entry["pack"] and not level:
                continue  # a healthy subscription is counted, not listed

        levels[(kind, pack, item_id)] = level
        row = {
            "group": group, "kind": kind, "id": item_id, "type": entry["type"],
            **({"pack": pack} if pack else {}),
            "health": health_name(level),
        }
        items.append(row)
        if not level:
            continue

        bad = {**row, "message": ""}
        bad_parts = {name: health_name(lvl) for name, lvl in sorted(entry["parts"].items()) if lvl}
        if bad_parts:
            bad["parts"] = bad_parts
        if had_detail:
            affected = sorted(h for h, slot in per_node.items() if slot["level"])
            bad["nodes_total"] = len(nodes)
            bad["nodes_affected"] = affected
            bad["node_health"] = {h: health_name(slot["level"]) for h, slot in sorted(per_node.items())}
            procs = [slot["counts"] for slot in per_node.values() if isinstance(slot.get("counts"), dict)]
            if procs:
                total = sum(int(v or 0) for c in procs for v in c.values())
                down = sum(int(v or 0) for c in procs for name, v in c.items() if level_of(name))
                bad["processes_affected"] = f"{down}/{total}"
            reasons = [
                status_reason({"error": per_node[h].get("error"), "metrics": per_node[h].get("parts")})
                for h in affected
            ]
            reasons = [r for r in reasons if r]
            if reasons:
                # Most common reason first; note when nodes disagree.
                top, _n = Counter(reasons).most_common(1)[0]
                others = len(set(reasons)) - 1
                bad["message"] = top + (f" (+{others} other reason(s))" if others else "")
            seen = [t for t in (
                _last_error_time({"error": per_node[h].get("error"), "metrics": per_node[h].get("parts")})
                for h in affected
            ) if t]
            if seen:
                bad["last_error"] = max(seen)
            if not affected and per_node:
                # Only say "all" when every node answered: one that did not
                # may be the one that is unhealthy.
                unread = sorted(unreachable | (pack_unread or {}).get(pack, set()))
                minutes = METRIC_WINDOW_S // 60
                if unread:
                    bad["message"] = (
                        f"Unhealthy within the last {minutes} minutes. {len(per_node)} node(s) report it healthy "
                        f"right now; could not read: {', '.join(unread)}."
                    )
                else:
                    which = "all" if len(per_node) == len(nodes) else "the"
                    bad["message"] = (
                        f"Unhealthy within the last {minutes} minutes, but {which} {len(per_node)} node(s) "
                        + ("" if which == "all" else "that run it ")
                        + "report it healthy right now (intermittent, or just recovered)."
                    )
        unhealthy.append(bad)

    # A router has no error of its own: it is as healthy as what it sends to.
    for bad in unhealthy:
        targets = entries.get((bad["kind"], bad.get("pack"), bad["id"]), {}).get("routes_to")
        if targets and not bad["message"]:
            down = [f"{t} ({health_name(levels[key])})" for t in targets
                    if levels.get(key := ("destination", bad.get("pack"), t))]
            if down:
                bad["message"] = "Routes to unhealthy destination(s): " + ", ".join(down)

    unhealthy.extend(collector_rows)
    unhealthy.sort(key=lambda r: (_KIND_ORDER.get(r["kind"], 9), -(level_of(r["health"]) or 0),
                                  r.get("pack") or "", r["id"]))
    items.sort(key=lambda r: (_KIND_ORDER.get(r["kind"], 9), r.get("pack") or "", r["id"]))
    # Healthy means measured and fine. Nothing measured is "unknown" (None),
    # whether that is because nothing answered or because nothing is active;
    # so is a group of which only a part could be measured.
    no_data = not has_nodes or measured == 0 or partial
    if has_nodes and no_data and not unhealthy:
        if measured and partial:
            reason = f"'{group}' was only partly checked (see the warnings above)"
        elif unmeasured:
            reason = f"No health data for any source or destination in '{group}' (no metric and no node status)"
        else:
            reason = f"'{group}' has no active source or destination with health data"
        warnings.append(reason + "; this is not a healthy result.")
    return {
        "group": group,
        "nodes": len(nodes),
        "nodes_disconnected": len(gone),
        "healthy": False if unhealthy else (None if no_data else True),
        "window_seconds": METRIC_WINDOW_S,
        "summary": summary,
        "unhealthy": unhealthy,
        "items": items,
        "warnings": warnings,
    }
