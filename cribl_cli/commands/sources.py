"""Source management commands."""
from __future__ import annotations

import click

from cribl_cli.api.client import get_client
from cribl_cli.api.endpoints.sources import (
    list_sources, get_source, create_source, update_source, delete_source,
)
from cribl_cli.output.formatter import format_output
from cribl_cli.utils.errors import handle_error
from cribl_cli.utils.group_resolver import resolve_group
from cribl_cli.utils.io_health import annotate_health
from cribl_cli.utils.unwrap import unwrap_item
from cribl_cli.utils.validation import merge_update, parse_json, parse_port


@click.group("sources", help="Manage sources (inputs).")
def sources_group():
    pass


@sources_group.command("list")
@click.option("-g", "--group", default=None, help="Worker group or Edge fleet (reads default to the first group; writes require it).")
@click.option("--table", "use_table", is_flag=True, help="Output as table.")
def sources_list(group, use_table):
    """List a group's sources with their health.

    Each active item carries status.health (Green, Yellow, Red or No Metrics),
    taken from the group's health metric over the last 5 minutes, which is
    what the UI shows (Unknown when the metric cannot be read). The nodes are
    not asked: `health check` does that, and says where and why.
    """
    try:
        client = get_client()
        g = resolve_group(client, group)
        data = list_sources(client, g)
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            annotate_health(client, g, "source", data["items"])
        click.echo(format_output(data, table=use_table))
    except Exception as e:
        handle_error(e)


@sources_group.command("get")
@click.argument("source_id")
@click.option("-g", "--group", default=None, help="Worker group or Edge fleet (reads default to the first group; writes require it).")
@click.option("--table", "use_table", is_flag=True, help="Output as table.")
def sources_get(source_id, group, use_table):
    """Show one source's configuration and health.

    Each active item carries status.health (Green, Yellow, Red or No Metrics),
    taken from the group's health metric over the last 5 minutes, which is
    what the UI shows (Unknown when the metric cannot be read). The nodes are
    not asked: `health check` does that, and says where and why.
    """
    try:
        client = get_client()
        g = resolve_group(client, group)
        data = get_source(client, g, source_id)
        data = unwrap_item(data)
        # The status the leader returns here is its own (always Green), and the
        # one in its list is shared between groups that reuse an id. The
        # group's health metric is what the UI shows, so report that instead.
        if isinstance(data, dict):
            annotate_health(client, g, "source", [data])
        click.echo(format_output(data, table=use_table))
    except Exception as e:
        handle_error(e)


@sources_group.command("create")
@click.option("-t", "--type", "source_type", required=False, help="Source type.")
@click.option("--id", "source_id", default=None, help="Source ID.")
@click.option("--port", default=None, help="Port number.")
@click.option("--path", default=None, help="Directory path (for file sources).")
@click.option("--filenames", default=None, help='Filename glob patterns, comma-separated (default: "*").')
@click.option("--description", default=None, help="Source description.")
@click.option("--send-to-routes/--no-send-to-routes", default=True, help="Send events to routes (default: true).")
@click.option("--json-config", default=None, help="The whole source as JSON: inline, @FILE, or @- for stdin.")
@click.option("-g", "--group", default=None, help="Worker group or Edge fleet (reads default to the first group; writes require it).")
def sources_create(source_type, source_id, port, path, filenames, description, send_to_routes, json_config, group):
    """Create a source from --type and options, or from --json-config.

    The change is staged on the leader: commit and deploy it afterwards
    (`version commit`, `version deploy`). Preview with --dry-run.
    """
    try:
        parsed = parse_json(json_config, "source config") if json_config else None
        client = get_client()
        g = resolve_group(client, group, write=True)
        if json_config:
            body = parsed
        else:
            if not source_type:
                raise ValueError("Either --type or --json-config is required")
            body = {"type": source_type}
            if source_id:
                body["id"] = source_id
            if port:
                body["port"] = parse_port(port)
            if description:
                body["description"] = description
            body["sendToRoutes"] = send_to_routes

        # File source validation and defaults
        if body.get("type") == "file":
            if path:
                body["path"] = path
            if filenames:
                body["filenames"] = [f.strip() for f in filenames.split(",")]
            # Default filenames to ["*"] if path is set but no filenames given
            if body.get("path") and "filenames" not in body:
                body["filenames"] = ["*"]
            if not body.get("path") and not body.get("filenames"):
                raise ValueError("File sources require --path (directory to monitor)")

        data = create_source(client, g, body)
        click.echo(format_output(data))
    except Exception as e:
        handle_error(e)


@sources_group.command("update")
@click.argument("source_id")
@click.argument("json_config")
@click.option("-g", "--group", default=None, help="Worker group or Edge fleet (reads default to the first group; writes require it).")
def sources_update(source_id, json_config, group):
    """Update a source by merging JSON_CONFIG into it.

    Only the fields you pass change; everything else is kept, including
    nested keys you did not mention (e.g. '{"conf": {"description": "x"}}'
    leaves the other conf fields alone). Preview with: cribl --dry-run ...
    """
    try:
        updates = parse_json(json_config, "source config")
        client = get_client()
        g = resolve_group(client, group, write=True)
        existing = get_source(client, g, source_id)
        existing = unwrap_item(existing)
        merged = merge_update(existing, updates)
        data = update_source(client, g, source_id, merged)
        click.echo(format_output(data))
    except Exception as e:
        handle_error(e)


@sources_group.command("delete")
@click.argument("source_id")
@click.option("-g", "--group", default=None, help="Worker group or Edge fleet (reads default to the first group; writes require it).")
def sources_delete(source_id, group):
    """Delete a source. Staged until committed and deployed; preview with --dry-run."""
    try:
        client = get_client()
        g = resolve_group(client, group, write=True)
        data = delete_source(client, g, source_id)
        click.echo(format_output(data))
    except Exception as e:
        handle_error(e)
