"""Pipeline management commands."""
from __future__ import annotations

import click

from cribl_cli.api.client import get_client
from cribl_cli.api.endpoints.pipelines import (
    list_pipelines, get_pipeline, create_pipeline, update_pipeline, delete_pipeline,
)
from cribl_cli.output.formatter import format_output
from cribl_cli.utils.errors import handle_error
from cribl_cli.utils.group_resolver import resolve_group
from cribl_cli.utils.unwrap import unwrap_item
from cribl_cli.utils.validation import merge_update, parse_json


_PACK_OPT = click.option(
    "--pack", "-P", default=None,
    help="Pack ID — scope the request to a pack inside the worker group.",
)


@click.group("pipelines", help="Manage pipelines.")
def pipelines_group():
    pass


@pipelines_group.command("list")
@click.option("-g", "--group", default=None, help="Worker group or Edge fleet (reads default to the first group; writes require it).")
@_PACK_OPT
@click.option("--no-packs", is_flag=True, help="Leave out the pack entries (ids starting 'pack:').")
@click.option("--table", "use_table", is_flag=True, help="Output as table.")
def pipelines_list(group, pack, no_packs, use_table):
    """List pipelines. The API also returns one entry per installed pack
    (id 'pack:<name>'); use --no-packs to list standalone pipelines only."""
    try:
        client = get_client()
        g = resolve_group(client, group)
        data = list_pipelines(client, g, pack=pack)
        if no_packs and isinstance(data, dict):
            items = [p for p in data.get("items", []) if not str(p.get("id", "")).startswith("pack:")]
            data = {**data, "items": items, "count": len(items)}
        click.echo(format_output(data, table=use_table))
    except Exception as e:
        handle_error(e)


@pipelines_group.command("get")
@click.argument("pipeline_id")
@click.option("-g", "--group", default=None, help="Worker group or Edge fleet (reads default to the first group; writes require it).")
@_PACK_OPT
@click.option("--table", "use_table", is_flag=True, help="Output as table.")
def pipelines_get(pipeline_id, group, pack, use_table):
    """Show one pipeline with its functions (use --pack for a pipeline inside a pack)."""
    try:
        client = get_client()
        g = resolve_group(client, group)
        data = get_pipeline(client, g, pipeline_id, pack=pack)
        data = unwrap_item(data)
        click.echo(format_output(data, table=use_table))
    except Exception as e:
        handle_error(e)


@pipelines_group.command("create")
@click.argument("json_config")
@click.option("-g", "--group", default=None, help="Worker group or Edge fleet (reads default to the first group; writes require it).")
@_PACK_OPT
def pipelines_create(json_config, group, pack):
    """Create a pipeline from JSON_CONFIG (inline JSON, @FILE, or @- for stdin).

    JSON_CONFIG is the whole pipeline: {"id": ..., "conf": {"functions": [...]}}.
    Staged on the leader until committed and deployed; preview with --dry-run.
    """
    try:
        body = parse_json(json_config, "pipeline config")
        client = get_client()
        g = resolve_group(client, group, write=True)
        data = create_pipeline(client, g, body, pack=pack)
        click.echo(format_output(data))
    except Exception as e:
        handle_error(e)


@pipelines_group.command("update")
@click.argument("pipeline_id")
@click.argument("json_config")
@click.option("-g", "--group", default=None, help="Worker group or Edge fleet (reads default to the first group; writes require it).")
@_PACK_OPT
def pipelines_update(pipeline_id, json_config, group, pack):
    """Update a pipeline by merging JSON_CONFIG into it.

    Only the fields you pass change; everything else is kept, including
    nested keys you did not mention (e.g. '{"conf": {"description": "x"}}'
    leaves the other conf fields alone). Preview with: cribl --dry-run ...
    """
    try:
        updates = parse_json(json_config, "pipeline config")
        client = get_client()
        g = resolve_group(client, group, write=True)
        existing = get_pipeline(client, g, pipeline_id, pack=pack)
        existing = unwrap_item(existing)
        merged = merge_update(existing, updates)
        data = update_pipeline(client, g, pipeline_id, merged, pack=pack)
        click.echo(format_output(data))
    except Exception as e:
        handle_error(e)


@pipelines_group.command("delete")
@click.argument("pipeline_id")
@click.option("-g", "--group", default=None, help="Worker group or Edge fleet (reads default to the first group; writes require it).")
@_PACK_OPT
def pipelines_delete(pipeline_id, group, pack):
    """Delete a pipeline. Staged until committed and deployed; preview with --dry-run."""
    try:
        client = get_client()
        g = resolve_group(client, group, write=True)
        data = delete_pipeline(client, g, pipeline_id, pack=pack)
        click.echo(format_output(data))
    except Exception as e:
        handle_error(e)


@pipelines_group.command("clone", help="Clone a pipeline from one group to another.")
@click.argument("pipeline_id")
@click.option("--source-group", required=True, help="Source worker group.")
@click.option("--dest-group", required=True, help="Destination worker group.")
@click.option("--source-pack", default=None, help="Source pack ID.")
@click.option("--dest-pack", default=None, help="Destination pack ID.")
def pipelines_clone(pipeline_id, source_group, dest_group, source_pack, dest_pack):
    try:
        client = get_client()
        src_g = resolve_group(client, source_group)
        dst_g = resolve_group(client, dest_group)
        data = get_pipeline(client, src_g, pipeline_id, pack=source_pack)
        data = unwrap_item(data)
        result = create_pipeline(client, dst_g, data, pack=dest_pack)
        click.echo(format_output(result))
    except Exception as e:
        handle_error(e)
