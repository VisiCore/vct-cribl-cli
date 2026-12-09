"""Main CLI setup: builds the Click command tree with all commands."""

from __future__ import annotations

from typing import Any

import click

from cribl_cli.api.client import (
    DEFAULT_TIMEOUT,
    create_client,
    create_management_client,
    set_client,
    set_management_client,
    set_config_error,
)
from cribl_cli.config.loader import load_config


def _value_counts(cmd: click.Command) -> dict[str, int]:
    """``{option string: values it takes}`` for a command's options that take a value."""
    counts: dict[str, int] = {}
    for param in cmd.params:
        if isinstance(param, click.Option) and not param.is_flag and not param.count:
            for opt in (*param.opts, *param.secondary_opts):
                counts[opt] = max(1, param.nargs)
    return counts


def _option_names(cmd: click.Command) -> set[str]:
    return {
        opt for param in cmd.params if isinstance(param, click.Option)
        for opt in (*param.opts, *param.secondary_opts)
    }


def _short_with_value(token: str, values: dict[str, int]) -> str | None:
    """``-p`` for ``-pprod``: a short option that takes a value, written with it attached."""
    if token.startswith("--") or len(token) <= 2:
        return None
    return token[:2] if token[:2] in values else None


def _find_command(root: click.Group, args: list[str]) -> tuple[click.Command, int]:
    """The command the arguments lead to, and the index of its name.

    Options on the way are stepped over, with their values, whichever of the
    root's or the command groups' they are. Stops at a group when no
    subcommand follows (``cribl sources``): then that group is returned.
    """
    root_values = _value_counts(root)
    cmd: click.Command = root
    at = -1
    i = 0
    while i < len(args) and isinstance(cmd, click.Group):
        token = args[i]
        if token == "--":
            break
        if token.startswith("-") and len(token) > 1:
            name, has_value, _ = token.partition("=")
            values = {**root_values, **_value_counts(cmd)}
            attached = has_value or _short_with_value(token, values)
            i += 1 + (0 if attached else values.get(name, 0))
            continue
        if token not in cmd.commands:
            break
        cmd, at = cmd.commands[token], i
        i += 1
    return cmd, at


def hoist_global_options(root: click.Group, args: list[str]) -> list[str]:
    """Move global options written after a subcommand to where Click accepts them.

    ``--dry-run``, ``--fields``, ``-p``, ``--timeout`` and the other global
    options belong to the root command, so Click only takes them before the
    first subcommand, yet they read naturally later on
    (``cribl pipelines update p1 @p1.json -g default --dry-run``, or
    ``cribl sources --dry-run list``).

    An option the command itself defines is never moved: ``search run
    --timeout``, ``config set -p`` and ``workers add --dry-run`` keep their
    own. Written between a group and such a command (``config -p x show``) it
    could mean either, so that is refused with a message saying where to put
    it. The value of another option is never mistaken for one (``api ... -H
    "--verbose"``), and nothing after a bare ``--`` is touched. A global
    option that needs a value and has none is reported here, since moving it
    would make it swallow the command name.
    """
    root_names = _option_names(root) - {"--version"}  # --version only means something at the root
    root_values = _value_counts(root)
    target, target_at = _find_command(root, args)
    if target is root:
        return args  # no subcommand: nothing is out of place
    target_names, target_values = _option_names(target), _value_counts(target)
    help_names = set(root.context_settings.get("help_option_names") or ["--help"])
    # Set where the walk below meets -h/--help as an option. The value of
    # another option is stepped over, so `-H --help` is not a call for help.
    help_wanted = False

    front: list[str] = []    # what precedes the first subcommand: already where Click wants it
    hoisted: list[str] = []
    rest: list[str] = []     # the first subcommand and everything after it, minus what was hoisted
    seen_command = False
    i = 0
    while i < len(args):
        token = args[i]
        if token == "--":
            (rest if seen_command else front).extend(args[i:])
            break
        is_option = token.startswith("-") and len(token) > 1
        name, has_value, _ = token.partition("=")
        help_wanted = help_wanted or (is_option and token in help_names)

        if not seen_command:
            if is_option:
                attached = has_value or _short_with_value(token, root_values)
                width = 1 + (0 if attached else root_values.get(name, 0))
                front.extend(args[i:i + width])
                i += width
            else:
                seen_command = True  # _find_command made sure this is a command
                rest.append(token)
                i += 1
            continue

        if is_option:
            before_target = i < target_at  # between a group and the command it leads to
            # "-pprod" is "-p" with its value attached, for the root's -p or the command's.
            short = _short_with_value(token, {**root_values, **target_values})
            key = short or name
            if key in root_names and key not in target_names:
                width = 1 + (0 if has_value or short else root_values.get(key, 0))
                if i + width > len(args):
                    if not help_wanted:
                        raise click.BadOptionUsage(key, f"Option '{key}' requires an argument.")
                    i += 1  # `... -h --fields`: the help is what was asked for
                    continue
                hoisted.extend(args[i:i + width])
            elif before_target and key in root_names:
                # `config -p x show`: the global -p, or `config show`'s own?
                raise click.UsageError(
                    f"Option '{key}' is ambiguous before '{args[target_at]}': it is a global option, and "
                    f"`{' '.join(_command_path(root, target))}` has one of its own. Write it before the "
                    f"first command for the global option, or after '{args[target_at]}' for the command's."
                )
            else:
                # The command's own option: step over its value(s) untouched.
                width = 1 + (0 if has_value or short else target_values.get(name, 0))
                rest.extend(args[i:i + width])
            i += width
            continue

        rest.append(token)
        i += 1
    return front + hoisted + rest


def _command_path(group: click.Group, target: click.Command, trail: tuple[str, ...] = ()) -> tuple[str, ...]:
    """The names that lead from *group* to *target*: ``("config", "show")``."""
    for name, cmd in group.commands.items():
        if cmd is target:
            return (*trail, name)
        if isinstance(cmd, click.Group):
            found = _command_path(cmd, target, (*trail, name))
            if found:
                return found
    return ()


#: Commands that never call the API, so they must work without credentials.
_NO_CLIENT = frozenset({"config", "commands"})


class CriblCLI(click.Group):
    """Root Click group. Its callback initialises the API clients before
    every command except those in ``_NO_CLIENT``."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        try:
            args = hoist_global_options(self, args)
        except click.UsageError as exc:
            exc.ctx = ctx  # so the message comes with the usage line
            raise
        return super().parse_args(ctx, args)

    @staticmethod
    def init_clients(ctx: click.Context) -> None:
        """Load config and build the API clients for this invocation.

        A config problem is recorded rather than raised, so the error surfaces
        (as clean JSON) only when a command actually asks for a client.
        """
        params = ctx.params
        try:
            cfg = load_config(
                profile=params.get("profile"),
                base_url=params.get("base_url"),
                client_id=params.get("client_id"),
                client_secret=params.get("client_secret"),
            )
            dry_run = params.get("dry_run", False)
            verbose = params.get("verbose", False)
            timeout = params.get("timeout") or DEFAULT_TIMEOUT
            set_client(create_client(cfg, dry_run=dry_run, verbose=verbose, timeout=timeout))
            set_management_client(
                create_management_client(cfg, dry_run=dry_run, verbose=verbose, timeout=timeout)
            )
            ctx.ensure_object(dict)
            ctx.obj["_config"] = cfg
        except Exception as exc:
            set_config_error(str(exc))


@click.group(cls=CriblCLI, context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(package_name="cribl-cli", prog_name="cribl")
@click.option("-p", "--profile", default=None, help="Configuration profile name.")
@click.option("--base-url", default=None, help="Cribl base URL override.")
@click.option("--client-id", default=None, help="OAuth client ID override.")
@click.option("--client-secret", default=None, help="OAuth client secret override.")
@click.option("--verbose", is_flag=True, help="Log HTTP requests to stderr.")
@click.option("--dry-run", is_flag=True,
              help="Preview mode: send reads, then show the first write instead of sending it.")
@click.option(
    "--timeout", type=click.FloatRange(min=1), default=None, envvar="CRIBL_TIMEOUT",
    help=f"Seconds to wait for each API request (default: {DEFAULT_TIMEOUT:g}; env CRIBL_TIMEOUT).",
)
@click.option("--fields", default=None,
              help="Comma-separated fields to keep in the output; a.b reaches into nested objects "
                   "(id,status.health).")
@click.pass_context
def cli(ctx: click.Context, **kwargs: Any) -> None:
    """Cribl CLI — command-line interface for the Cribl Cloud REST API.

    Output is JSON on stdout; notes, warnings and errors go to stderr. The
    options below are global: they may be written before the command or after
    it (cribl sources list -g default --fields id,type).
    """
    ctx.ensure_object(dict)
    ctx.obj.update(kwargs)
    # Click sets invoked_subcommand before running this callback.
    if ctx.invoked_subcommand not in _NO_CLIENT:
        CriblCLI.init_clients(ctx)


def _register_commands() -> None:
    """Register all command groups on the CLI."""
    # Hand-written commands
    from cribl_cli.commands.config_cmd import config_group
    from cribl_cli.commands.workers import workers_group
    from cribl_cli.commands.groups import groups_group
    from cribl_cli.commands.sources import sources_group
    from cribl_cli.commands.destinations import destinations_group
    from cribl_cli.commands.metrics import metrics_group
    from cribl_cli.commands.search import search_group
    from cribl_cli.commands.notebooks import notebooks_group
    from cribl_cli.commands.pipelines import pipelines_group
    from cribl_cli.commands.routes import routes_group
    from cribl_cli.commands.jobs import jobs_group
    from cribl_cli.commands.version import version_group
    from cribl_cli.commands.system import system_group
    from cribl_cli.commands.edge import edge_group
    from cribl_cli.commands.kms import kms_group
    from cribl_cli.commands.preview import preview_group
    from cribl_cli.commands.logger import logger_group
    from cribl_cli.commands.profiler import profiler_group
    from cribl_cli.commands.health import health_group
    from cribl_cli.commands.overview import overview_group
    from cribl_cli.commands.alerts import alerts_group
    from cribl_cli.commands.packs import packs_group
    from cribl_cli.commands.license_usage import license_usage_group
    from cribl_cli.commands.billing import billing_group
    from cribl_cli.commands.ingest import ingest_group
    from cribl_cli.commands.finops import finops_group
    from cribl_cli.commands.apps import apps_group
    from cribl_cli.commands.api import api_cmd, api_spec_group
    from cribl_cli.commands.catalog import commands_cmd

    for group in [
        config_group, workers_group, groups_group, sources_group, destinations_group,
        metrics_group, search_group, notebooks_group, pipelines_group,
        routes_group, jobs_group, version_group, system_group, edge_group,
        kms_group, preview_group, logger_group, profiler_group, health_group,
        overview_group, alerts_group, packs_group, license_usage_group,
        billing_group, ingest_group, finops_group, apps_group, api_cmd, api_spec_group,
        commands_cmd,
    ]:
        cli.add_command(group)

    # Factory-generated CRUD commands
    from cribl_cli.commands.registry import REGISTRY
    from cribl_cli.commands.command_factory import register_crud_command

    for reg in REGISTRY:
        register_crud_command(cli, reg)

    # File transfer for lookups needs more than CRUD; it joins the generated group.
    from cribl_cli.commands.lookups import attach as attach_lookup_files

    attach_lookup_files(cli.commands["lookups"])


_register_commands()
