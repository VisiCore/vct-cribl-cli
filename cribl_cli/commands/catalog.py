"""``cribl commands``: every command this CLI has, as data.

The CLI has several hundred commands, most of them generated. ``--help`` on
each one is slow to walk, so this lists them in one call: what a command does,
what it takes, and whether it changes anything.

The ``effect`` of a command comes from the tables below. They are checked by
``tests/unit/test_catalog.py`` against what the code actually sends, so a
command cannot be listed as ``read`` while it reaches a write request.
"""
from __future__ import annotations

from typing import Iterator

import click

from cribl_cli.output.formatter import format_output
from cribl_cli.utils.errors import handle_error

READ = "read"    # changes nothing in the deployment
WRITE = "write"  # creates, changes, deletes or starts something in the deployment (leader or nodes)
LOCAL = "local"  # changes this machine only, and nothing the deployment can see (the profile file)
ANY = "any"      # read or write depending on the arguments (a raw API call)
EFFECTS = (READ, WRITE, LOCAL, ANY)

# What the last word of a command means. A word used both ways (run, set, add,
# check ...) is in neither set: each command that ends in it is listed in
# _EFFECTS, so a new one cannot inherit the wrong meaning.
_READ_VERBS = frozenset({
    "acl", "backend-status", "branches", "containers", "cpu", "credits-stats", "credits-summary",
    "credits-timeseries", "cumulative", "current-branch", "dashboard", "destinations", "diag", "diff",
    "dispensary", "download", "endpoints", "errors", "events", "export", "field-summary", "file-search",
    "fileinspect", "get", "health", "heartbeats", "info", "inputs", "instance", "invoice", "invoices",
    "job-diag", "job-logs", "job-metrics", "jobs", "kube-logs", "list", "list-configs", "log", "logs",
    "metadata", "metrics", "node", "node-ls", "nodes", "outputs", "policies", "processes", "product",
    "product-credits", "product-usage", "product-usage-groups", "products-breakdown", "products-stats",
    "proxies", "query", "report", "results", "search", "settings", "show", "sources", "status", "summary",
    "system-info", "system-info-raw", "tags", "timeline", "upgrade-versions", "usage-timeseries",
    "worker-health",
})
_WRITE_VERBS = frozenset({
    "cancel", "clone", "commit", "create", "delete", "deploy", "diag-send", "import", "install", "pause",
    "push", "redeploy", "reload", "restart", "resume", "share", "sync", "uninstall", "unshare", "update",
    "upgrade", "upload",
})
_EFFECTS = {
    "api": ANY,                 # whichever method is given
    "apps invoke": ANY,         # whatever the app's endpoint does
    "apps check": ANY,          # a URL or git ref is only inspected; a local file is uploaded first
    "commands": READ,
    "config set": LOCAL,
    "config use": LOCAL,
    "health check": READ,
    "jobs run": WRITE,          # runs a collector: data is collected and sent on
    "kms config": READ,
    "logger set": WRITE,        # changes log levels on the running system
    "notebooks add": WRITE,
    "preview run": READ,        # runs sample events through a pipeline; saves nothing
    "search run": READ,         # starts a search job, which is how a query is run
    "workers add": WRITE,       # the container is local, but the worker in it joins the live group
    "workers rm": WRITE,        # ...and leaves it: the group loses a node
}

# Options that choose where a command acts.
_SCOPE_OPTIONS = ("--group", "--fleet", "--lake")


def effect_of(path: str) -> str | None:
    """The effect of the command at *path* ("sources create"), or None if unclassified."""
    if path in _EFFECTS:
        return _EFFECTS[path]
    verb = path.rsplit(" ", 1)[-1]
    if verb in _READ_VERBS:
        return READ
    if verb in _WRITE_VERBS:
        return WRITE
    return None


def iter_commands(group: click.Group, prefix: tuple[str, ...] = ()) -> Iterator[tuple[str, click.Command]]:
    """Every runnable command under *group* as ``("sources create", command)``."""
    for name in sorted(group.commands):
        cmd = group.commands[name]
        if cmd.hidden:
            continue
        path = (*prefix, name)
        if isinstance(cmd, click.Group):
            yield from iter_commands(cmd, path)
        else:
            yield " ".join(path), cmd


def _summary(cmd: click.Command) -> str:
    """The first paragraph of the help, on one line."""
    text = (cmd.help or cmd.short_help or "").strip()
    return " ".join(text.split("\n\n", 1)[0].split())


def describe(path: str, cmd: click.Command, root: click.Group) -> dict:
    """One command as data: what it does, what it takes, what it changes."""
    # The parent context carries the root's settings, as a real invocation
    # does. Click builds a command's help option from its context and keeps it:
    # without `-h` here, every command described would lose `-h` afterwards.
    parent = click.Context(root, info_name="cribl", **root.context_settings)
    ctx = click.Context(cmd, info_name=path, parent=parent)
    options, scope, confirm = [], None, False
    arguments = []
    for param in cmd.params:
        if isinstance(param, click.Argument):
            arguments.append({
                "name": param.human_readable_name,
                "required": param.required,
                **({"repeatable": True} if param.nargs == -1 else {}),
            })
            continue
        if not isinstance(param, click.Option) or param.hidden:
            continue
        record = param.get_help_record(ctx)
        if record:
            options.append({"option": record[0], "help": record[1]})
        if "--yes" in param.opts:
            confirm = True
        if scope is None and any(o in _SCOPE_OPTIONS for o in param.opts):
            scope = "/".join(sorted(param.opts, key=len))
    return {
        "command": path,
        "summary": _summary(cmd),
        "effect": effect_of(path) or "unknown",
        # True: the command changes a live system and refuses to without --yes.
        "confirm": confirm,
        # The option that says which worker group, fleet or lake it acts on; None: none needed.
        "scope_option": scope,
        "usage": " ".join(["cribl", path, *cmd.collect_usage_pieces(ctx)]),
        "arguments": arguments,
        "options": options,
    }


def _index(root: click.Group) -> list[dict]:
    """One row per top-level command, with the names of its subcommands."""
    rows = []
    for name in sorted(root.commands):
        cmd = root.commands[name]
        if cmd.hidden:
            continue
        subs = [p for p, _ in iter_commands(cmd)] if isinstance(cmd, click.Group) else []
        rows.append({"command": name, "summary": _summary(cmd), "subcommands": subs})
    return rows


def _matches(entry: dict, words: tuple[str, ...]) -> int:
    """0 = no match; higher = better (every word in the name beats a match in the summary)."""
    name = entry["command"].lower()
    text = f"{name} {entry['summary'].lower()}"
    if not all(w in text for w in words):
        return 0
    if all(w in name.split() for w in words):
        return 3
    if all(w in name for w in words):
        return 2
    return 1


@click.command("commands")
@click.argument("words", nargs=-1)
@click.option("--effect", type=click.Choice(EFFECTS), default=None,
              help="Only commands with this effect (read, write, local, any).")
@click.option("--all", "show_all", is_flag=True, help="Every command in full, not the index.")
@click.option("-l", "--limit", default=50, type=click.IntRange(min=0), show_default=True,
              help="Max commands when searching (0 = all).")
@click.option("--table", "use_table", is_flag=True, help="Output as table.")
@click.pass_context
def commands_cmd(ctx, words, effect, show_all, limit, use_table):
    """List this CLI's commands as data, or find the ones matching every WORD.

    With no WORD: an index, one row per top-level command with its
    subcommands. With WORDs (or --effect / --all): each matching command with
    its usage, arguments, options and:

    \b
      effect   read   changes nothing in the deployment
               write  creates, changes, deletes or starts something on
                      the leader or its nodes; the global --dry-run
                      shows what would be sent or run instead
               local  changes this machine only (the profile file)
               any    read or write depending on the arguments
                      (`api`, `apps invoke`, `apps check`)
      confirm  true when the command changes a live system and needs --yes
      scope_option  the option that picks the worker group, fleet or lake

    \b
    Examples:
      cribl commands
      cribl commands health
      cribl commands pipelines update
      cribl commands deploy --effect write

    Needs no credentials. Global options (`cribl --help`) apply to every
    command and may be written after it.
    """
    try:
        root = ctx.find_root().command
        if not (words or effect or show_all):
            rows = _index(root)
            leaves = sum(len(r["subcommands"]) or 1 for r in rows)
            click.echo(format_output(rows, table=use_table, columns=["command", "summary"] if use_table else None))
            click.echo(
                f"{leaves} commands under {len(rows)} names. "
                "`cribl commands WORD...` shows the matching ones with their arguments and effect.",
                err=True,
            )
            return

        lowered = tuple(w.lower() for w in words)
        found = []
        for path, cmd in iter_commands(root):
            entry = describe(path, cmd, root)
            if effect and entry["effect"] != effect:
                continue
            rank = _matches(entry, lowered) if lowered else 1
            if rank:
                found.append((-rank, path, entry))
        found.sort(key=lambda f: f[:2])
        entries = [entry for _, _, entry in found]
        cap = 0 if show_all else limit
        shown = entries[:cap] if cap else entries

        click.echo(format_output(
            shown, table=use_table,
            columns=["command", "effect", "confirm", "scope_option", "summary"] if use_table else None,
        ))
        if len(shown) < len(entries):
            click.echo(f"Showing {len(shown)} of {len(entries)} matches; pass --limit 0 for all.", err=True)
        elif not entries:
            click.echo("No command matches. `cribl commands` lists them all by name.", err=True)
    except Exception as e:
        handle_error(e)
