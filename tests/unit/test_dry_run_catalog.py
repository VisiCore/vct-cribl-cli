"""--dry-run never sends a write, for every command the catalog labels `write`.

Each write command is run under the global --dry-run against a mocked
transport that answers every read with a generic list. The transport records
every request that reaches it: anything other than a read reaching it means a
write got past the dry run. Commands that change the deployment without a
request (`workers add|rm` start and stop Docker containers) must not run a
process either.
"""
from __future__ import annotations

import json
import subprocess

import click
import httpx
import pytest
from click.testing import CliRunner

from cribl_cli.api.client import _is_read
from cribl_cli.cli import cli
from cribl_cli.commands.catalog import WRITE, effect_of, iter_commands

WRITE_COMMANDS = sorted(path for path, _cmd in iter_commands(cli) if effect_of(path) == WRITE)
_COMMANDS = dict(iter_commands(cli))

# A body every command accepts as JSON: an object with an id, so commands that
# read an id out of it (or merge into a fetched object) get as far as the write.
_BODY = '{"id": "x"}'
_ITEM = {
    "id": "x", "type": "stream", "group": "default", "name": "x", "status": "healthy",
    "disabled": False, "conf": {}, "info": {"hostname": "x", "cribl": {"version": "4.20.0"}},
}


def _answer(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/system/metrics/query"):
        return httpx.Response(200, json={"results": []})
    return httpx.Response(200, json={"items": [_ITEM], "count": 1})


def _value_for(param: click.Parameter, tmp_path) -> str:
    """A placeholder value for an argument or a required option."""
    if isinstance(param.type, click.Choice):
        return str(param.type.choices[0])
    if isinstance(param.type, (click.types.IntParamType, click.types.FloatParamType)):
        return "1"
    if isinstance(param.type, click.Path) or param.name in ("file", "path", "source_file"):
        f = tmp_path / "input.json"
        f.write_text(_BODY)
        return str(f)
    name = (param.name or "").lower()
    if "json" in name or "body" in name or "config" in name or "data" in name:
        return _BODY
    return "x"


def _args_for(path: str, tmp_path) -> list[str]:
    cmd = _COMMANDS[path]
    args: list[str] = []
    for param in cmd.params:
        if isinstance(param, click.Argument):
            count = 1 if param.nargs == -1 else max(1, param.nargs)
            args.extend(_value_for(param, tmp_path) for _ in range(count))
        elif isinstance(param, click.Option):
            opts = set(param.opts)
            if "--yes" in opts:
                args.append("--yes")  # get past the confirmation: the dry run is what must stop it
            elif opts & {"-g", "--group", "-f", "--fleet"} and not param.is_flag:
                args.extend([param.opts[0], "default"])
            elif param.required and not param.is_flag:
                args.extend([param.opts[0], _value_for(param, tmp_path)])
    return args


@pytest.fixture
def dry_run_env(monkeypatch, tmp_path):
    """Credentials from the environment, a recording transport, no sleeping, no processes."""
    for var in ("CRIBL_PROFILE", "CRIBL_USERNAME", "CRIBL_PASSWORD", "CRIBL_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CRIBL_BASE_URL", "https://cribl.example.com")
    monkeypatch.setenv("CRIBL_CLIENT_ID", "id")
    monkeypatch.setenv("CRIBL_CLIENT_SECRET", "secret")
    monkeypatch.setattr("cribl_cli.config.loader.RC_PATH", tmp_path / ".criblrc")
    monkeypatch.setattr("cribl_cli.api.client.get_access_token", lambda config: "token")
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.chdir(tmp_path)

    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return _answer(request)

    monkeypatch.setattr(
        "cribl_cli.api.client.httpx.HTTPTransport", lambda *a, **kw: httpx.MockTransport(handler)
    )
    processes: list = []

    def no_process(*args, **kwargs):
        processes.append(args[0] if args else kwargs.get("args"))
        raise AssertionError(f"a process was started under --dry-run: {args!r}")

    monkeypatch.setattr(subprocess, "run", no_process)
    monkeypatch.setattr(subprocess, "Popen", no_process)
    monkeypatch.setattr(subprocess, "check_output", no_process)
    return sent, processes, tmp_path


def test_there_are_write_commands_to_check():
    assert len(WRITE_COMMANDS) > 100


@pytest.mark.parametrize("path", WRITE_COMMANDS)
def test_dry_run_sends_no_write(path, dry_run_env):
    sent, processes, tmp_path = dry_run_env
    args = ["--dry-run", *path.split(), *_args_for(path, tmp_path)]
    result = CliRunner().invoke(cli, args)

    writes = [f"{r.method} {r.url}" for r in sent if not _is_read(r)]
    assert writes == [], f"`cribl {' '.join(args)}` sent a write under --dry-run"
    assert processes == [], f"`cribl {' '.join(args)}` started a process under --dry-run"
    assert not isinstance(result.exception, AssertionError), result.exception


def test_most_write_commands_reach_their_write(dry_run_env):
    """Guard against the test above passing because every command fails early
    (a bad placeholder argument): most must reach the write the dry run stops."""
    sent, _processes, tmp_path = dry_run_env
    reached = []
    for path in WRITE_COMMANDS:
        args = ["--dry-run", *path.split(), *_args_for(path, tmp_path)]
        result = CliRunner().invoke(cli, args)
        stopped = '"dry_run": true' in (result.stderr or "") or "dry-run:" in (result.stderr or "")
        if stopped and not any(not _is_read(r) for r in sent):
            reached.append(path)
    share = len(reached) / len(WRITE_COMMANDS)
    assert share >= 0.8, f"only {len(reached)} of {len(WRITE_COMMANDS)} write commands reached their write"


@pytest.mark.parametrize("args", [
    ["config", "set", "-p", "t", "--base-url", "https://x", "--client-id", "abcdef", "--client-secret", "s3"],
    ["config", "use", "default"],
])
@pytest.mark.parametrize("where", ["front", "end"])
def test_dry_run_config_writes_nothing(args, where, monkeypatch, tmp_path):
    """`config set|use` under --dry-run show the change, secrets masked, and leave the file alone."""
    rc = tmp_path / ".criblrc"
    monkeypatch.setattr("cribl_cli.config.loader.RC_PATH", rc)
    rc.write_text(json.dumps({"profiles": {"default": {"baseUrl": "https://a", "authType": "cloud"}},
                              "activeProfile": "default"}))
    before = rc.read_text()
    argv = ["--dry-run", *args] if where == "front" else [*args, "--dry-run"]
    result = CliRunner().invoke(cli, argv)
    assert result.exit_code == 0, result.output
    assert rc.read_text() == before
    assert result.stdout == ""
    info = json.loads(result.stderr)
    assert info["dry_run"] is True and info["would_write"] == str(rc)
    assert "s3" not in result.stderr and "abcdef" not in result.stderr
