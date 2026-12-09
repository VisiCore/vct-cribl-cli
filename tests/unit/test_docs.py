"""The docs name commands and options that exist, and their generated parts are current."""
from __future__ import annotations

import importlib.util
import re
import shlex
from pathlib import Path

import click
import pytest

from cribl_cli.cli import cli

ROOT = Path(__file__).resolve().parents[2]
DOCS = ["README.md", "CLAUDE.md", "skills/cribl-cli/SKILL.md", *sorted(
    str(p.relative_to(ROOT)) for p in (ROOT / "docs").glob("*.md"))]

# Lines that look like a command but are a pattern for the reader to fill in.
PLACEHOLDERS = ("cribl my-resource ",)


def _load_update_docs():
    spec = importlib.util.spec_from_file_location("update_docs", ROOT / "scripts" / "update_docs.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# Generated parts
# ---------------------------------------------------------------------------

def test_generated_command_lists_are_current():
    """Command lists, counts and the factory tables come from the code.

    After adding or removing a command: python scripts/update_docs.py
    """
    stale = [name for name, (current, wanted) in _load_update_docs().render().items() if current != wanted]

    assert stale == [], f"out of date: {stale}; run `python scripts/update_docs.py`"


def test_every_generated_command_is_in_the_reference():
    from cribl_cli.commands.registry import REGISTRY

    reference = (ROOT / "docs" / "commands.md").read_text()

    assert [reg.name for reg in REGISTRY if f"| `{reg.name}` |" not in reference] == []


# ---------------------------------------------------------------------------
# Examples: `cribl ...` in code blocks and inline code
# ---------------------------------------------------------------------------

_GLOBAL = {
    opt for param in cli.params if isinstance(param, click.Option)
    for opt in (*param.opts, *param.secondary_opts)
} | {"--help", "-h"}
# An option as it is written in an example: --long, --long=value, or -x.
_OPTION = re.compile(r"--[a-z][a-z0-9-]*(=.*)?|-[A-Za-z]")
_GLOBAL_WITH_VALUE = {
    opt for param in cli.params if isinstance(param, click.Option) and not param.is_flag
    for opt in param.opts
}
_SHELL = r"\s[|;>#]|&&|\$\("  # where the cribl command ends on a line


def _examples(text: str):
    """``(line number, command line)`` for every `cribl ...` in a code block or code span."""
    lines = text.splitlines()
    in_block, n = False, 0
    while n < len(lines):
        line = lines[n]
        n += 1
        if line.strip().startswith("```"):
            in_block = not in_block
            continue
        if not in_block:
            for span in re.findall(r"`(cribl [^`]+)`", line):
                yield n, span
            continue
        command = line.strip().removeprefix("$ ")
        if not command.startswith("cribl "):
            continue
        start = n
        while command.endswith("\\") and n < len(lines):  # a continued line
            command = command[:-1] + " " + lines[n].strip()
            n += 1
        yield start, command


def _problem(line: str) -> str | None:
    """What is wrong with a documented command line, if anything."""
    if line.startswith(PLACEHOLDERS):
        return None
    command = re.split(_SHELL, line)[0]
    optional = " ".join(re.findall(r"\[([^\]]*)\]", command))  # [--table] [-g <group>]
    required = re.sub(r"\[[^\]]*\]", " ", command)
    try:
        tokens = shlex.split(required)[1:]
    except ValueError:  # an unbalanced quote in a usage synopsis
        tokens = required.split()[1:]

    cmd: click.Command = cli
    path: list[str] = []
    i = 0
    while i < len(tokens) and isinstance(cmd, click.Group):
        token = tokens[i]
        if token.startswith("-"):
            # Before the command itself only the global options are accepted.
            name = token.split("=")[0]
            if _OPTION.fullmatch(token) and name not in _GLOBAL:
                return f"cribl {' '.join(path)} has no option {name}".replace("  ", " ")
            i += 2 if token in _GLOBAL_WITH_VALUE else 1
            continue
        if token.startswith("<") or "|" in token or token in ("...", "…"):
            return None  # cribl <command> ..., cribl system restart|reload
        if token not in cmd.commands:
            return f"no such command: cribl {' '.join([*path, token])}"
        cmd = cmd.commands[token]
        path.append(token)
        i += 1
    if isinstance(cmd, click.Group):
        return None  # a group on its own: `cribl health`

    own = {
        opt for param in cmd.params if isinstance(param, click.Option)
        for opt in (*param.opts, *param.secondary_opts)
    }
    allowed = own | (_GLOBAL - {"--version"})  # --version means something only at the root
    written = [*tokens[i:], *optional.split()]
    # Short options count too: `-g` on a command that has no group is as wrong
    # as a long option that does not exist. A quoted value keeps its spaces
    # through shlex, so `-H "X-Id: -a"` is one token and is not read as -a.
    unknown = sorted({
        t.split("=")[0] for t in written
        if _OPTION.fullmatch(t) and t.split("=")[0] not in allowed
    })
    # --a/--no-a is how a synopsis writes a flag pair
    unknown = [o for o in unknown if not all(part in allowed for part in o.split("/"))]
    return f"cribl {' '.join(path)} has no option {', '.join(unknown)}" if unknown else None


@pytest.mark.parametrize("doc", DOCS)
def test_documented_commands_and_options_exist(doc):
    problems = [
        f"{doc}:{n}: {problem}\n    {line}"
        for n, line in _examples((ROOT / doc).read_text())
        if (problem := _problem(line))
    ]

    assert problems == [], "\n" + "\n".join(problems)


def test_the_example_check_catches_what_it_should():
    assert _problem("cribl finops consumption") == "no such command: cribl finops consumption"
    assert _problem("cribl health report --nope") == "cribl health report has no option --nope"
    assert _problem("cribl packs upgrade <id> -g <group> [--source <url>]") == "cribl packs upgrade has no option --source"
    # Fine: global options either side, placeholders, pipes, flag pairs, optional parts.
    for line in (
        "cribl --dry-run sources update my_src '{\"description\":\"x\"}' -g default",
        "cribl sources list -g default --fields id,type --timeout 60",
        "cribl <command> <subcommand> [options]",
        "cribl system restart|reload|upgrade",
        "cribl health check [-g <group>] [--by-node/--no-by-node] [--table]",
        "cribl api GET /lib/jobs -g default | jq --arg x y .",
        "cribl dashboards create \"$(cat dashboards/x.json)\"",
        "cribl packs install <source> -g <group> [--version <ver>]",
        "cribl health",
    ):
        assert _problem(line) is None, line
    assert _problem("cribl sources list --version") == "cribl sources list has no option --version"
    # Short options are checked like long ones.
    assert _problem("cribl credentials list -g default --table") == "cribl credentials list has no option -g"
    assert _problem("cribl metrics query -g default -m total") == "cribl metrics query has no option -g, -m"
    assert _problem("cribl edge fileinspect <node> <path> [-f <fleet>]") == "cribl edge fileinspect has no option -f"
    assert _problem("cribl -x sources list") == "cribl has no option -x"
    for line in (
        "cribl -p prod sources list -g default",
        "cribl sources -p prod list -g default",
        "cribl api GET /lib/jobs -g default -q limit=5 -H 'X-Id: -a' -o out.json",
        "cribl edge nodes -f pi",
        "cribl search run -q 'dataset=\"cribl_internal_logs\" | limit 5' -e -1h",
        "cribl -h",
    ):
        assert _problem(line) is None, line
