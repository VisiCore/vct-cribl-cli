"""Config management commands."""
from __future__ import annotations

import json

import click

from cribl_cli.config import loader
from cribl_cli.config.loader import load_rc, save_rc
from cribl_cli.config.types import CriblRc, ProfileConfig
from cribl_cli.output.formatter import format_output
from cribl_cli.utils.confirm import dry_run_active


def _fail(exc: Exception):
    click.echo(json.dumps({"error": str(exc)}, indent=2), err=True)
    raise SystemExit(1)


def _load_rc():
    """load_rc() with a clean JSON error instead of a traceback.

    Covers a file that is not valid JSON (ValueError) and one that cannot be
    read at all, such as wrong permissions (OSError).
    """
    try:
        return load_rc()
    except (ValueError, OSError) as exc:
        _fail(exc)


def _save_rc(rc: CriblRc, changed: str) -> bool:
    """Save *rc*, or under the global --dry-run show what would be saved.

    Returns False when nothing was written (dry run). The profile named
    *changed* is shown with its secrets masked, as ``config show`` does.
    """
    if dry_run_active():
        info = {
            "dry_run": True,
            "would_write": str(loader.RC_PATH),
            "activeProfile": rc.active_profile,
            "profile": _masked(changed, rc.profiles[changed]),
        }
        click.echo(json.dumps(info, indent=2), err=True)
        return False
    try:
        save_rc(rc)
    except OSError as exc:
        _fail(exc)
    return True


def _masked(name: str, p: ProfileConfig) -> dict:
    """A profile as it may be shown: the secret parts masked."""
    display = {
        "profile": name,
        "baseUrl": p.base_url,
        "authType": p.auth_type,
    }
    if p.client_id:
        display["clientId"] = p.client_id[:4] + "****"
    if p.client_secret:
        display["clientSecret"] = "****"
    if p.username:
        display["username"] = p.username
    if p.password:
        display["password"] = "****"
    return display


@click.group("config", help="Manage CLI configuration profiles.")
def config_group():
    pass


@config_group.command(
    "set",
    help="Save a profile to ~/.criblrc (the first one saved becomes active). "
         "Under the global --dry-run the profile is shown (secrets masked) and nothing is written.",
)
@click.option("-p", "--profile", default="default", help="Profile name.")
@click.option("--base-url", required=True, help="Cribl base URL.")
@click.option("--auth-type", type=click.Choice(["cloud", "local"]), default="cloud",
              help="cloud: OAuth client id and secret (default). local: username and password.")
@click.option("--client-id", default=None, help="OAuth client ID (cloud).")
@click.option("--client-secret", default=None, help="OAuth client secret (cloud).")
@click.option("--username", default=None, help="Username (local).")
@click.option("--password", default=None, help="Password (local).")
def config_set(profile, base_url, auth_type, client_id, client_secret, username, password):
    rc = _load_rc()
    is_new = profile not in rc.profiles
    rc.profiles[profile] = ProfileConfig(
        base_url=base_url.rstrip("/"),
        auth_type=auth_type,
        client_id=client_id,
        client_secret=client_secret,
        username=username,
        password=password,
    )
    if is_new or len(rc.profiles) == 1:
        rc.active_profile = profile
    if _save_rc(rc, profile):
        click.echo(format_output({"status": "ok", "profile": profile}))


@config_group.command("show", help="Show profile configuration.")
@click.option("-p", "--profile", default=None, help="Profile name.")
def config_show(profile):
    rc = _load_rc()
    name = profile or rc.active_profile
    p = rc.profiles.get(name)
    if not p:
        click.echo(json.dumps({"error": f"Profile '{name}' not found"}, indent=2), err=True)
        raise SystemExit(1)
    click.echo(format_output(_masked(name, p)))


@config_group.command(
    "use", help="Switch active profile. Under the global --dry-run nothing is written."
)
@click.argument("profile")
def config_use(profile):
    rc = _load_rc()
    if profile not in rc.profiles:
        click.echo(json.dumps({"error": f"Profile '{profile}' not found"}, indent=2), err=True)
        raise SystemExit(1)
    rc.active_profile = profile
    if _save_rc(rc, profile):
        click.echo(format_output({"status": "ok", "activeProfile": profile}))
