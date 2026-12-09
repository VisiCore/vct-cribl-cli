"""`cribl commands`: the catalog is complete, and its read/write labels match the code."""
from __future__ import annotations

import ast
import inspect
import json
import textwrap
from functools import lru_cache
from pathlib import Path
from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner

import cribl_cli
from cribl_cli.cli import cli
from cribl_cli.commands.catalog import ANY, EFFECTS, LOCAL, READ, WRITE, describe, effect_of, iter_commands
from cribl_cli.commands.registry import REGISTRY

LEAVES = dict(iter_commands(cli))


# ---------------------------------------------------------------------------
# Every command is documented and classified
# ---------------------------------------------------------------------------

def _groups(group: click.Group, prefix=()):
    for name, cmd in group.commands.items():
        if isinstance(cmd, click.Group):
            yield " ".join((*prefix, name)), cmd
            yield from _groups(cmd, (*prefix, name))


def test_every_command_has_help():
    assert [path for path, cmd in LEAVES.items() if not (cmd.help or "").strip()] == []
    assert [path for path, cmd in _groups(cli) if not (cmd.help or "").strip()] == []


def test_every_option_has_help():
    missing = [
        f"{path} {'/'.join(param.opts)}"
        for path, cmd in LEAVES.items()
        for param in cmd.params
        if isinstance(param, click.Option) and not param.hidden and not (param.help or "").strip()
    ]
    assert missing == []


def test_every_command_is_classified():
    """A new command whose last word is not a known read or write verb must be
    added to the catalog's tables; it never gets an effect by default."""
    assert [path for path in LEAVES if effect_of(path) not in EFFECTS] == []


def test_generated_commands_follow_their_operation():
    for reg in REGISTRY:
        for op in reg.operations:
            expected = READ if op in ("list", "get") else WRITE
            assert effect_of(f"{reg.name} {op}") == expected, f"{reg.name} {op}"


# ---------------------------------------------------------------------------
# The labels match what the code sends
# ---------------------------------------------------------------------------

_PACKAGE = Path(cribl_cli.__file__).resolve().parent
_WRITE_METHODS = {"post", "put", "patch", "delete"}
_RAW = {"request", "stream"}  # the passthrough behind `cribl api`: any method
# The generic endpoint set (api/endpoint_factory.py) is an object, so its
# methods are not found by name; they are recognised by being handed the
# client: `endpoints.create(client, group, body)`.
_ENDPOINT_METHODS = {"create": "POST", "update": "PATCH", "delete": "DELETE"}
# Requests that are not writes although they are not GETs.
_READ_ONLY_POSTS = ("/system/metrics/query",)
# Signing in is not what a command does.
_NOT_FOLLOWED = ("cribl_cli.auth", "cribl_cli.api.client")

# Commands labelled `read` that send something other than a GET, and why that
# is still a read. Anything else labelled `read` must send only GETs.
READS_THAT_POST = {
    "search run": "starts a search job, which is how a query is run; no configuration changes",
    "preview run": "runs sample events through a pipeline; nothing is saved",
    "edge file-search": "searches a file on the node",
}
# Commands labelled `any` because an argument, not a raw method, decides what is sent.
ANY_BY_ARGUMENT = {
    "apps check": "a URL or git ref is only inspected; a local file is uploaded first (PUT /apps)",
}
# Commands labelled `write` that send no write request: they change the
# deployment by starting or stopping a worker in Docker.
WRITES_WITHOUT_A_REQUEST = {
    "workers add": "the worker it starts joins the live group",
    "workers rm": "the worker it stops leaves the group",
}


def _index_module(tree: ast.Module) -> tuple[dict, dict]:
    """``(functions defined at the top of the module, names imported from this package)``.

    Only top-level functions can be called by name from elsewhere in the
    module. A nested function is read as part of the function it is in, so it
    is not listed: two helpers that happen to share a name (``read`` inside
    two different functions) must not be mistaken for one another.
    """
    functions = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    imports: dict[str, tuple[str, str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("cribl_cli"):
            for alias in node.names:
                imports[alias.asname or alias.name] = (node.module, alias.name)
    return functions, imports


@lru_cache(maxsize=1)
def _modules() -> dict:
    """``{module: (functions by name, names imported from this package)}``."""
    modules = {}
    for file in _PACKAGE.rglob("*.py"):
        parts = file.relative_to(_PACKAGE).with_suffix("").parts
        name = ".".join(("cribl_cli", *parts)).removesuffix(".__init__")
        modules[name] = _index_module(ast.parse(file.read_text()))
    return modules


def _is_client(arg: ast.AST) -> bool:
    return isinstance(arg, ast.Name) and "client" in arg.id.lower()


def _sends(module: str, function: str, seen: set, modules: dict | None = None) -> set[tuple[str, str]]:
    """Non-GET requests reachable from a function: ``{(METHOD, url expression)}``.

    Follows calls to functions of this package by name, including functions
    passed as arguments (``map_concurrent(fn, ...)``), and counts the write
    methods of the generic endpoint set. Methods of other objects are not
    followed, so this can miss a write; it does not invent one.
    """
    modules = modules if modules is not None else _modules()
    if (module, function) in seen or module not in modules or module.startswith(_NOT_FOLLOWED):
        return set()
    seen.add((module, function))
    functions, imports = modules[module]
    node = functions.get(function)
    if node is None:
        return _sends(*imports[function], seen, modules) if function in imports else set()

    def follow(name: str) -> set:
        if name in functions:
            return _sends(module, name, seen, modules)
        if name in imports:
            return _sends(*imports[name], seen, modules)
        return set()

    found: set[tuple[str, str]] = set()
    for call in ast.walk(node):
        if not isinstance(call, ast.Call):
            continue
        func = call.func
        if isinstance(func, ast.Attribute):
            # client.post("/x", ...) and client.post(url="/x", ...)
            target = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "url"), None)
            if func.attr in (_WRITE_METHODS | _RAW) and target is not None:
                url = ast.unparse(target)
                if not any(path in url for path in _READ_ONLY_POSTS):
                    found.add((func.attr.upper(), url))
            elif func.attr in _ENDPOINT_METHODS and call.args and _is_client(call.args[0]):
                found.add((_ENDPOINT_METHODS[func.attr], ast.unparse(func)))
        elif isinstance(func, ast.Name):
            found |= follow(func.id)
        for arg in (*call.args, *(k.value for k in call.keywords)):
            if isinstance(arg, ast.Name):
                found |= follow(arg.id)
    return found


def _command_sends(cmd: click.Command) -> set[tuple[str, str]]:
    callback = inspect.unwrap(cmd.callback)
    functions, _imports = _modules()[callback.__module__]
    # A callback the analysis cannot find would pass as "sends nothing".
    assert callback.__name__ in functions, f"{callback.__module__}.{callback.__name__} is not a top-level function"
    return _sends(callback.__module__, callback.__name__, set())


_GENERATED = {f"{reg.name} {op}" for reg in REGISTRY for op in reg.operations}
HAND_WRITTEN = {path: cmd for path, cmd in LEAVES.items() if path not in _GENERATED}


def test_the_analysis_sees_the_writes_it_should():
    """Guard the guard: a few commands whose requests are known."""
    assert {m for m, _ in _command_sends(LEAVES["workers deploy"])} == {"PATCH"}
    assert {m for m, _ in _command_sends(LEAVES["sources delete"])} == {"DELETE"}
    assert {m for m, _ in _command_sends(LEAVES["api"])} == {"REQUEST"}
    assert _command_sends(LEAVES["health check"]) == set()  # only GETs and the metric query
    assert _command_sends(LEAVES["workers list"]) == set()
    # `groups import` creates and updates through the generic endpoint set.
    sends = _command_sends(LEAVES["groups import"])
    assert ("POST", "endpoints.create") in sends and ("PATCH", "endpoints.update") in sends


def test_the_analysis_is_not_fooled_by_how_a_request_is_written():
    modules = {"m": _index_module(ast.parse(textwrap.dedent("""
        def by_keyword(client):
            client.post(url="/x", json={})

        def through_the_endpoint_set(client, endpoints, seen):
            seen.update({"a": 1})                      # a dict: not a request
            endpoints.update(client, "g", "id", {})

        def only_dicts(seen, rows):
            seen.update(rows)
            seen.create = None

        def reads_with_a_helper(client):
            def read(group):
                return client.get(f"/m/{group}/version")
            return read("g")

        def deletes_with_a_helper(client):
            def read(group):
                return client.delete(f"/m/{group}/thing")
            return read("g")
    """)))}

    def sends(function):
        return _sends("m", function, set(), modules)

    assert sends("by_keyword") == {("POST", "'/x'")}
    assert sends("through_the_endpoint_set") == {("PATCH", "endpoints.update")}
    assert sends("only_dicts") == set()
    # Two nested helpers of the same name are each read with their own function.
    assert sends("reads_with_a_helper") == set()
    assert {m for m, _ in sends("deletes_with_a_helper")} == {"DELETE"}


@pytest.mark.parametrize("path", sorted(HAND_WRITTEN))
def test_effect_matches_what_the_command_sends(path):
    effect = effect_of(path)
    sends = _command_sends(HAND_WRITTEN[path])
    methods = {m for m, _ in sends}
    writes = {m.upper() for m in _WRITE_METHODS}

    if effect == READ:
        if path in READS_THAT_POST:
            assert sends, f"{path} no longer sends anything but GETs: drop it from READS_THAT_POST"
        else:
            assert not sends, f"{path} is labelled read but can send {sorted(sends)}"
    elif effect == WRITE:
        if path in WRITES_WITHOUT_A_REQUEST:
            assert not sends, f"{path} now sends {sorted(sends)}: drop it from WRITES_WITHOUT_A_REQUEST"
            source = inspect.getsource(inspect.unwrap(HAND_WRITTEN[path].callback))
            assert "subprocess.run" in source and "dry_run_active()" in source, (
                f"{path} must change something and must honour the global --dry-run")
        else:
            assert methods & writes, f"{path} is labelled write but sends no write"
    elif effect == ANY:
        if path in ANY_BY_ARGUMENT:
            assert methods & writes, f"{path} no longer sends a write: it is a read"
        else:
            assert methods & {m.upper() for m in _RAW}, f"{path} is labelled any but has no raw request"
    elif effect == LOCAL:
        assert not sends, f"{path} is labelled local but can send {sorted(sends)}"
        source = inspect.getsource(inspect.unwrap(HAND_WRITTEN[path].callback))
        assert "subprocess" not in source, f"{path} runs a program: is it still only local?"


def test_the_exception_lists_name_real_commands_with_that_label():
    for table, effect in ((READS_THAT_POST, READ), (ANY_BY_ARGUMENT, ANY), (WRITES_WITHOUT_A_REQUEST, WRITE)):
        assert {path: effect_of(path) for path in table} == {path: effect for path in table}


def test_commands_that_change_live_systems_ask_for_confirmation():
    """`confirm` is read off the command (a --yes option), so the list cannot
    drift from the code; this pins the commands the safety rules name."""
    confirm = {path for path, cmd in LEAVES.items() if describe(path, cmd, cli)["confirm"]}

    assert confirm >= {
        "version deploy", "workers deploy", "groups import",
        "system restart", "system reload", "system upgrade", "apps uninstall", "workers rm",
    }
    assert all(effect_of(path) == WRITE for path in confirm)


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------

def _run(*args):
    result = CliRunner().invoke(cli, ["commands", *args])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout), result.stderr


def test_index_lists_every_top_level_command():
    rows, note = _run()

    assert [r["command"] for r in rows] == sorted(cli.commands)
    by_name = {r["command"]: r for r in rows}
    assert "check" in by_name["health"]["subcommands"] and by_name["api"]["subcommands"] == []
    assert sum(len(r["subcommands"]) or 1 for r in rows) == len(LEAVES)
    assert f"{len(LEAVES)} commands" in note


def test_search_describes_the_matching_commands():
    rows, _ = _run("pipelines", "update")

    assert [r["command"] for r in rows] == ["pipelines update"]
    (row,) = rows
    assert row["effect"] == "write" and row["confirm"] is False and row["scope_option"] == "-g/--group"
    assert row["usage"] == "cribl pipelines update [OPTIONS] PIPELINE_ID JSON_CONFIG"
    assert row["arguments"] == [
        {"name": "PIPELINE_ID", "required": True}, {"name": "JSON_CONFIG", "required": True}]
    assert any(o["option"].startswith("-g, --group") and o["help"] for o in row["options"])


def test_search_filters_by_effect_and_ranks_names_first():
    rows, _ = _run("deploy", "--effect", "write")

    names = [r["command"] for r in rows]
    assert names[:2] == ["version deploy", "workers deploy"]  # the word is the command's own name
    assert all(r["effect"] == "write" for r in rows)
    assert {r["command"]: r["confirm"] for r in rows}["version deploy"] is True

    reads, _ = _run("deploy", "--effect", "read")
    assert "version deploy" not in [r["command"] for r in reads]


def test_search_reports_what_it_left_out_and_when_nothing_matches():
    rows, note = _run("list", "--limit", "5")
    assert len(rows) == 5 and "Showing 5 of" in note

    everything, _ = _run("--all")
    assert len(everything) == len(LEAVES)

    rows, note = _run("nosuchword")
    assert rows == [] and "No command matches" in note


def test_hidden_options_are_left_out():
    (row,) = [r for r in _run("health", "report")[0] if r["command"] == "health report"]

    options = " ".join(o["option"] for o in row["options"])
    assert "--text" in options and "--json" not in options


def test_describing_a_command_does_not_change_it():
    """Click caches a command's help option from the first context it sees: the
    catalog must give it the same one a real invocation would, `-h` included."""
    runner = CliRunner()
    assert runner.invoke(cli, ["commands", "--all"]).exit_code == 0

    for args in (["sources", "list", "-h"], ["health", "check", "-h"], ["roles", "list", "-h"]):
        result = runner.invoke(cli, args)
        assert result.exit_code == 0 and result.output.startswith("Usage:"), (args, result.output)


def test_commands_needs_no_credentials():
    with patch("cribl_cli.cli.CriblCLI.init_clients") as init:
        result = CliRunner().invoke(cli, ["commands", "version"])

    assert result.exit_code == 0 and not init.called


# ---------------------------------------------------------------------------
# Commands that change something refuse, or preview, the same way
# ---------------------------------------------------------------------------

def test_apps_uninstall_needs_yes_and_never_prompts():
    with patch("cribl_cli.cli.CriblCLI.init_clients"), \
         patch("cribl_cli.commands.apps.get_client"), \
         patch("cribl_cli.commands.apps.uninstall_app", return_value={"items": []}) as uninstall:
        runner = CliRunner()
        refused = runner.invoke(cli, ["apps", "uninstall", "myapp"], input="y\n")
        assert refused.exit_code == 1 and not uninstall.called  # not 0, and no prompt to answer
        assert "Pass --yes to confirm" in refused.stderr and "[y/N]" not in refused.output

        preview = runner.invoke(cli, ["apps", "uninstall", "myapp", "--dry-run"])
        assert preview.exit_code == 0 and "[y/N]" not in preview.output  # --dry-run needs no --yes

        confirmed = runner.invoke(cli, ["apps", "uninstall", "myapp", "--yes"])
        assert confirmed.exit_code == 0 and uninstall.call_count == 2


def test_workers_rm_needs_yes():
    """It takes a node out of a live group, like the other commands that ask for --yes."""
    with patch("cribl_cli.cli.CriblCLI.init_clients"), \
         patch("cribl_cli.commands.workers.subprocess.run") as run:
        run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        runner = CliRunner()
        refused = runner.invoke(cli, ["workers", "rm", "cribl-worker-default"])
        assert refused.exit_code == 1 and not run.called and "Pass --yes to confirm" in refused.stderr

        confirmed = runner.invoke(cli, ["workers", "rm", "cribl-worker-default", "--yes"])
        assert confirmed.exit_code == 0 and [c.args[0][:2] for c in run.call_args_list] == [
            ["docker", "stop"], ["docker", "rm"]]


def test_the_docker_commands_run_nothing_under_the_global_dry_run():
    config = type("Config", (), {"base_url": "https://leader.example.com"})()
    client = MagicMock()
    client.get.return_value.json.return_value = {"items": [{"id": "default", "BUILD": {"VERSION": "4.17.0-abc"}}]}
    with patch("cribl_cli.cli.CriblCLI.init_clients"), \
         patch("cribl_cli.commands.workers.config_from_context", return_value=config), \
         patch("cribl_cli.commands.workers.get_client", return_value=client), \
         patch("cribl_cli.commands.workers.subprocess.run") as run:
        runner = CliRunner()
        removed = runner.invoke(cli, ["--dry-run", "workers", "rm", "cribl-worker-default"])
        added = runner.invoke(cli, ["--dry-run", "workers", "add", "default", "--token", "t0ken"])

    assert not run.called
    assert removed.exit_code == 0 and "docker stop cribl-worker-default" in removed.stderr
    assert added.exit_code == 0 and added.stdout.startswith("docker run -d")
