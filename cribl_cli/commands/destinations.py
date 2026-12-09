"""Destination management commands."""
from __future__ import annotations

import click

from cribl_cli.api.client import get_client
from cribl_cli.api.endpoints.destinations import (
    list_destinations, get_destination, create_destination, update_destination, delete_destination,
)
from cribl_cli.output.formatter import format_output
from cribl_cli.utils.errors import handle_error
from cribl_cli.utils.group_resolver import resolve_group
from cribl_cli.utils.io_health import annotate_health
from cribl_cli.utils.unwrap import unwrap_item
from cribl_cli.utils.validation import merge_update, parse_json, parse_port


@click.group("destinations", help="Manage destinations (outputs).")
def destinations_group():
    pass


@destinations_group.command("list")
@click.option("-g", "--group", default=None, help="Worker group or Edge fleet (reads default to the first group; writes require it).")
@click.option("--table", "use_table", is_flag=True, help="Output as table.")
def destinations_list(group, use_table):
    """List a group's destinations with their health.

    Each active item carries status.health (Green, Yellow, Red or No Metrics),
    taken from the group's health metric over the last 5 minutes, which is
    what the UI shows (Unknown when the metric cannot be read). The nodes are
    not asked: `health check` does that, and says where and why.
    """
    try:
        client = get_client()
        g = resolve_group(client, group)
        data = list_destinations(client, g)
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            annotate_health(client, g, "destination", data["items"])
        click.echo(format_output(data, table=use_table))
    except Exception as e:
        handle_error(e)


@destinations_group.command("get")
@click.argument("destination_id")
@click.option("-g", "--group", default=None, help="Worker group or Edge fleet (reads default to the first group; writes require it).")
@click.option("--table", "use_table", is_flag=True, help="Output as table.")
def destinations_get(destination_id, group, use_table):
    """Show one destination's configuration and health.

    Each active item carries status.health (Green, Yellow, Red or No Metrics),
    taken from the group's health metric over the last 5 minutes, which is
    what the UI shows (Unknown when the metric cannot be read). The nodes are
    not asked: `health check` does that, and says where and why.
    """
    try:
        client = get_client()
        g = resolve_group(client, group)
        data = get_destination(client, g, destination_id)
        data = unwrap_item(data)
        # The status the leader returns here is its own (always Green), and the
        # one in its list is shared between groups that reuse an id. The
        # group's health metric is what the UI shows, so report that instead.
        if isinstance(data, dict):
            annotate_health(client, g, "destination", [data])
        click.echo(format_output(data, table=use_table))
    except Exception as e:
        handle_error(e)


@destinations_group.command("create")
@click.option("-t", "--type", "dest_type", required=False, help="Destination type.")
@click.option("--id", "dest_id", default=None, help="Destination ID.")
@click.option("--port", default=None, help="Port number.")
@click.option("--json-config", default=None, help="The whole destination as JSON: inline, @FILE, or @- for stdin.")
@click.option("-g", "--group", default=None, help="Worker group or Edge fleet (reads default to the first group; writes require it).")
def destinations_create(dest_type, dest_id, port, json_config, group):
    """Create a destination from --type and options, or from --json-config.

    The change is staged on the leader: commit and deploy it afterwards
    (`version commit`, `version deploy`). Preview with --dry-run.
    """
    try:
        parsed = parse_json(json_config, "destination config") if json_config else None
        client = get_client()
        g = resolve_group(client, group, write=True)
        if json_config:
            body = parsed
        else:
            if not dest_type:
                raise ValueError("Either --type or --json-config is required")
            body = {"type": dest_type}
            if dest_id:
                body["id"] = dest_id
            if port:
                body["port"] = parse_port(port)
        data = create_destination(client, g, body)
        click.echo(format_output(data))
    except Exception as e:
        handle_error(e)


@destinations_group.command("update")
@click.argument("destination_id")
@click.argument("json_config")
@click.option("-g", "--group", default=None, help="Worker group or Edge fleet (reads default to the first group; writes require it).")
def destinations_update(destination_id, json_config, group):
    """Update a destination by merging JSON_CONFIG into it.

    Only the fields you pass change; everything else is kept, including
    nested keys you did not mention (e.g. '{"conf": {"description": "x"}}'
    leaves the other conf fields alone). Preview with: cribl --dry-run ...
    """
    try:
        updates = parse_json(json_config, "destination config")
        client = get_client()
        g = resolve_group(client, group, write=True)
        existing = get_destination(client, g, destination_id)
        existing = unwrap_item(existing)
        merged = merge_update(existing, updates)
        data = update_destination(client, g, destination_id, merged)
        click.echo(format_output(data))
    except Exception as e:
        handle_error(e)


@destinations_group.command("delete")
@click.argument("destination_id")
@click.option("-g", "--group", default=None, help="Worker group or Edge fleet (reads default to the first group; writes require it).")
def destinations_delete(destination_id, group):
    """Delete a destination. Staged until committed and deployed; preview with --dry-run."""
    try:
        client = get_client()
        g = resolve_group(client, group, write=True)
        data = delete_destination(client, g, destination_id)
        click.echo(format_output(data))
    except Exception as e:
        handle_error(e)
