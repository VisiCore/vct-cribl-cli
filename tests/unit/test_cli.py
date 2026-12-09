"""Tests for CLI command registration, help output and global options."""

from __future__ import annotations

from unittest.mock import patch

import click
import pytest
from click.testing import CliRunner

from cribl_cli.cli import cli, hoist_global_options


def test_cli_has_help():
    """The root CLI responds to --help and contains the description."""
    runner = CliRunner()
    result = runner.invoke(cli, ["--help"])

    assert result.exit_code == 0
    assert "Cribl CLI" in result.output


def test_cli_reports_its_version():
    """--version works without credentials and names the program `cribl`."""
    result = CliRunner().invoke(cli, ["--version"])

    assert result.exit_code == 0
    assert result.output.startswith("cribl, version ")


def test_cli_help_lists_global_options():
    """The root --help shows global options like --dry-run and --profile."""
    runner = CliRunner()
    result = runner.invoke(cli, ["--help"])

    assert "--dry-run" in result.output
    assert "--profile" in result.output
    assert "--base-url" in result.output
    assert "--verbose" in result.output


def test_config_subcommands_exist():
    """The 'config' command group is registered and has help."""
    runner = CliRunner()
    result = runner.invoke(cli, ["config", "--help"])

    assert result.exit_code == 0


def test_workers_subcommands_exist():
    """The 'workers' command group is registered and has help."""
    runner = CliRunner()
    result = runner.invoke(cli, ["workers", "--help"])

    assert result.exit_code == 0


def test_routes_subcommands_exist():
    """The 'routes' command group has list, get, create, update, delete."""
    runner = CliRunner()
    result = runner.invoke(cli, ["routes", "--help"])

    assert result.exit_code == 0
    for sub in ("list", "get", "create", "update", "delete"):
        assert sub in result.output


def test_factory_commands_registered():
    """Factory-generated commands from the registry are present on the CLI."""
    runner = CliRunner()
    result = runner.invoke(cli, ["--help"])

    # Spot-check a few factory-generated command names
    for cmd_name in ("parsers", "users", "roles", "macros", "lake-datasets"):
        assert cmd_name in result.output, f"Expected '{cmd_name}' in CLI help"


def test_factory_command_has_crud_subcommands():
    """A factory-generated command group exposes CRUD subcommands."""
    runner = CliRunner()
    result = runner.invoke(cli, ["parsers", "--help"])

    assert result.exit_code == 0
    for sub in ("list", "get", "create", "update", "delete"):
        assert sub in result.output


# ---------------------------------------------------------------------------
# Global options written after the command (hoist_global_options)
# ---------------------------------------------------------------------------

def _hoist(args):
    return hoist_global_options(cli, list(args))


# What was typed -> what Click is given.
MOVED = [
    # after the command, with a separate or an attached value
    (["sources", "list", "--fields", "id,type", "-g", "x"], ["--fields", "id,type", "sources", "list", "-g", "x"]),
    (["sources", "list", "--fields=id"], ["--fields=id", "sources", "list"]),
    (["sources", "list", "-pprod"], ["-pprod", "sources", "list"]),
    (["pipelines", "update", "p1", "@p.json", "-g", "default", "--dry-run"],
     ["--dry-run", "pipelines", "update", "p1", "@p.json", "-g", "default"]),
    (["sources", "list", "-p", "prod", "--timeout", "90", "--verbose"],
     ["-p", "prod", "--timeout", "90", "--verbose", "sources", "list"]),
    (["edge", "nodes", "-f", "pi", "--fields", "id"], ["--fields", "id", "edge", "nodes", "-f", "pi"]),
    # options already in front stay there, ahead of the ones that are moved
    (["-p", "prod", "health", "check", "-g", "g", "--timeout=5"], ["-p", "prod", "--timeout=5", "health", "check", "-g", "g"]),
    (["-pprod", "sources", "list", "--dry-run"], ["-pprod", "--dry-run", "sources", "list"]),
    # a global option the command lacks moves; the command's own of another name stays
    (["search", "run", "dataset=x", "--timeout", "30", "--verbose"], ["--verbose", "search", "run", "dataset=x", "--timeout", "30"]),
    (["search", "run", "--timeout", "5", "-q", "x", "--verbose"], ["--verbose", "search", "run", "--timeout", "5", "-q", "x"]),
    # between a group and its subcommand, or after a group on its own
    (["sources", "--dry-run", "list", "-g", "x"], ["--dry-run", "sources", "list", "-g", "x"]),
    (["sources", "-p", "prod", "list"], ["-p", "prod", "sources", "list"]),
    (["health", "--timeout=5", "check"], ["--timeout=5", "health", "check"]),
    (["sources", "--dry-run"], ["--dry-run", "sources"]),
    # asked for help: an option left without its value is dropped, not an error
    (["sources", "list", "--help", "--timeout"], ["sources", "list", "--help"]),
]
LEFT_ALONE = [
    ["--fields", "id", "sources", "list"],                      # already in front
    ["--help"],                                                 # no command
    ["nosuch", "--dry-run"],                                    # not a command: Click reports it
    ["api", "GET", "/x", "--", "--fields", "id"],               # after a bare --
    ["sources", "list", "--", "--dry-run"],
    ["api", "GET", "/x", "-H", "--verbose", "-d", "--dry-run"],  # the value of another option
    # the command's own option of the same name
    ["search", "run", "dataset=x", "--timeout", "30"],
    ["config", "set", "-p", "prod", "--base-url", "https://x", "--client-id", "a", "--client-secret", "b"],
    ["config", "show", "-p", "prod"],
    ["config", "show", "-pprod"],
    ["workers", "add", "--dry-run"],
    ["sources", "list", "-gdefault"],                           # an attached value of its own option
]
# Between a group and a command that has the option too: (typed, option, command).
AMBIGUOUS = [
    (["config", "-p", "other", "show"], "-p", "config show"),
    (["config", "-pother", "show"], "-p", "config show"),
    (["config", "--base-url", "https://new", "set", "-p", "foo"], "--base-url", "config set"),
    (["search", "--timeout", "5", "run", "-q", "x"], "--timeout", "search run"),
    (["workers", "--dry-run", "add", "default"], "--dry-run", "workers add"),
]


def test_global_options_are_moved_in_front_of_the_command():
    for typed, given in MOVED:
        assert _hoist(typed) == given, typed


def test_what_is_not_a_misplaced_global_option_is_left_alone():
    for typed in LEFT_ALONE:
        assert _hoist(typed) == typed, typed


def test_an_option_that_could_be_the_global_one_or_the_commands_own_is_refused():
    """`config -p other show`: moving -p to the root silently showed the wrong
    profile. It is neither guessed nor ignored."""
    for typed, option, command in AMBIGUOUS:
        with pytest.raises(click.UsageError) as raised:
            _hoist(typed)
        message = raised.value.format_message()
        assert f"Option '{option}' is ambiguous" in message and f"`{command}` has one of its own" in message, typed

    with patch("cribl_cli.commands.config_cmd.load_rc") as load_rc:
        result = CliRunner().invoke(cli, ["config", "-p", "other", "show"])
    assert result.exit_code == 2 and not load_rc.called
    assert "Option '-p' is ambiguous before 'show'" in result.output


def test_a_global_option_without_its_value_says_so_unless_help_was_asked_for():
    # Moving it would make it swallow the command name; leaving it gives "No such option".
    with pytest.raises(click.BadOptionUsage, match="Option '--timeout' requires an argument"):
        _hoist(["sources", "list", "--timeout"])

    refused = CliRunner().invoke(cli, ["sources", "list", "--fields"])
    assert refused.exit_code == 2
    assert "Option '--fields' requires an argument." in refused.output and "No such option" not in refused.output

    helped = CliRunner().invoke(cli, ["sources", "list", "-h", "--fields"])
    assert helped.exit_code == 0 and "List a group's sources with their health." in helped.output

    # "--help" as the value of another option is not a request for help.
    with pytest.raises(click.BadOptionUsage, match="Option '--fields' requires an argument"):
        _hoist(["api", "GET", "/x", "-H", "--help", "--fields"])

