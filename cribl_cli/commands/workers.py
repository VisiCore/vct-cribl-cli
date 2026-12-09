"""Worker group commands."""
from __future__ import annotations

import subprocess
from urllib.parse import urlparse

import click

from cribl_cli.api.client import get_client
from cribl_cli.api.endpoints.workers import (
    deploy_group, get_worker_group, list_all_nodes, list_worker_groups, list_worker_nodes,
)
from cribl_cli.config.loader import config_from_context, load_config
from cribl_cli.output.formatter import format_output
from cribl_cli.utils.confirm import dry_run_active, require_yes
from cribl_cli.utils.errors import handle_error


@click.group("workers", help="Manage worker groups.")
def workers_group():
    pass


def _format_bytes(n: int | float) -> str:
    if n == 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    i = int(n > 0 and min(len(units) - 1, int(__import__("math").log(abs(n), 1024))))
    return f"{n / (1024 ** i):.2f} {units[i]}"


@workers_group.command("list")
@click.option(
    "--type", "group_type", default=None,
    type=click.Choice(["stream", "edge", "search", "outpost"]),
    help="Only groups of this product type (edge = fleets).",
)
@click.option("--table", "use_table", is_flag=True, help="Output as table.")
def workers_list(group_type, use_table):
    """List every group: Stream worker groups, Edge fleets, and the search
    and outpost groups. Narrow with --type."""
    try:
        client = get_client()
        data = list_worker_groups(client)
        if group_type and isinstance(data, dict):
            items = [g for g in data.get("items", []) if g.get("type", "stream") == group_type]
            data = {**data, "items": items, "count": len(items)}
        click.echo(format_output(data, table=use_table))
    except Exception as e:
        handle_error(e)


@workers_group.command("nodes")
@click.option("-g", "--group", default=None, help="Worker group to filter by.")
@click.option("--all", "all_products", is_flag=True, help="Include Edge nodes too (every connected node).")
@click.option("--table", "use_table", is_flag=True, help="Output as table.")
def workers_nodes(group, all_products, use_table):
    """List Stream worker nodes (optionally filtered by group).

    Edge nodes are listed by `edge nodes`; pass --all here to see every
    connected node, Stream and Edge, in one list.
    """
    try:
        client = get_client()
        nodes = list_all_nodes(client, group) if all_products else list_worker_nodes(client, group)
        summary = [
            {
                "id": n["id"],
                "hostname": n["hostname"],
                "status": n["status"],
                "group": n["group"],
                "cpus": n["cpus"],
                "memory": _format_bytes(n["totalmem"]),
                "platform": n["platform"],
                "version": n["version"],
            }
            for n in nodes
        ]
        click.echo(format_output(summary, table=use_table))
    except Exception as e:
        handle_error(e)


@workers_group.command("get")
@click.argument("group_id")
@click.option("--table", "use_table", is_flag=True, help="Output as table.")
def workers_get(group_id, use_table):
    """Show one worker group or Edge fleet: its settings, node count and deployed config version."""
    try:
        client = get_client()
        data = get_worker_group(client, group_id)
        click.echo(format_output(data, table=use_table))
    except Exception as e:
        handle_error(e)


@workers_group.command("deploy", help="Deploy committed config to a worker group.")
@click.argument("group")
@click.option("--yes", is_flag=True, help="Confirm deployment. Required to proceed.")
def workers_deploy(group, yes):
    require_yes(
        yes,
        f"This will deploy configuration to live workers in '{group}'.\n"
        f"Pass --yes to confirm deployment, or preview with: cribl --dry-run workers deploy {group}",
    )
    try:
        client = get_client()
        data = deploy_group(client, group)
        click.echo(format_output(data))
    except Exception as e:
        handle_error(e)


@workers_group.command("add", help="Add a worker to a group via Docker.")
@click.argument("group")
@click.option("--token", required=True, help="Leader auth token (from Settings > Distributed Settings).")
@click.option("--version", "cribl_version", default=None, help="Cribl version tag (default: match leader).")
@click.option("--port", default=9000, type=int, help="Host port to map to container port 9000.")
@click.option("--name", "container_name", default=None, help="Container name (default: cribl-worker-<group>).")
@click.option("--dry-run", "show_only", is_flag=True, help="Print the docker command without running it.")
@click.option("--image", default="cribl/cribl", help="Docker image (default: cribl/cribl).")
def workers_add(group, token, cribl_version, port, container_name, show_only, image):
    """Spin up a new Cribl worker in Docker and connect it to a worker group.

    The container runs on this machine, and the worker it starts joins the
    live group: it is given the group's config and can start taking data.
    With --dry-run (here or as the global option) the docker command is
    printed and nothing is started.

    Requires the leader auth token from Settings > Distributed Settings in the Cribl UI.

    Examples:

      cribl workers add defaultHybrid --token <TOKEN>

      cribl workers add default --token <TOKEN> --version 4.16.1 --port 9420
    """
    try:
        # The global --dry-run means the same as this command's own.
        show_only = show_only or dry_run_active()
        # Resolve leader host from the config this invocation is using, so
        # -p/--profile and --base-url apply here too.
        cfg = config_from_context() or load_config()
        parsed = urlparse(cfg.base_url)
        leader_host = parsed.hostname

        # Resolve version from leader if not specified
        if not cribl_version:
            client = get_client()
            resp = client.get("/api/v1/system/info")
            resp.raise_for_status()
            info = resp.json()
            items = info.get("items", [info])
            build = items[0].get("BUILD", {}) if items else {}
            full_version = build.get("VERSION", "")
            # VERSION is like "4.17.0-7e952fa7", we want just "4.17.0"
            cribl_version = full_version.split("-")[0] if full_version else "latest"
            click.echo(f"Detected leader version: {full_version} -> using image tag {cribl_version}", err=True)

        # Validate group exists
        client = get_client()
        wg_resp = client.get("/api/v1/master/groups")
        wg_resp.raise_for_status()
        group_ids = [g.get("id") for g in wg_resp.json().get("items", [])]
        if group not in group_ids:
            click.echo(f"Error: group '{group}' not found. Available: {', '.join(group_ids)}", err=True)
            raise SystemExit(1)

        # Build the docker command
        name = container_name or f"cribl-worker-{group}"
        master_url = f"tls://{token}@{leader_host}:4200?group={group}"
        full_image = f"{image}:{cribl_version}"

        cmd = [
            "docker", "run", "-d",
            "--name", name,
            "--restart", "unless-stopped",
            "-e", f"CRIBL_DIST_MASTER_URL={master_url}",
            "-e", "CRIBL_DIST_MODE=worker",
            "-p", f"{port}:9000",
            full_image,
        ]

        if show_only:
            # Print a copy-pasteable command
            parts = [
                "docker run -d",
                f'  --name "{name}"',
                "  --restart unless-stopped",
                f'  -e "CRIBL_DIST_MASTER_URL={master_url}"',
                '  -e "CRIBL_DIST_MODE=worker"',
                f"  -p {port}:9000",
                f"  {full_image}",
            ]
            click.echo(" \\\n".join(parts))
            return

        click.echo(f"Starting worker container '{name}' for group '{group}'...", err=True)
        click.echo(f"  Image:  {full_image}", err=True)
        click.echo(f"  Leader: {leader_host}:4200", err=True)
        click.echo(f"  Port:   {port} -> 9000", err=True)

        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            click.echo(f"Error: {result.stderr.strip()}", err=True)
            raise SystemExit(1)

        container_id = result.stdout.strip()[:12]
        click.echo(f"  Container: {container_id}", err=True)
        click.echo("", err=True)

        # Wait for it to connect
        import time
        click.echo("Waiting for worker to connect...", err=True)
        for attempt in range(6):
            time.sleep(5)
            resp = client.get("/api/v1/master/workers")
            resp.raise_for_status()
            workers = resp.json().get("items", [])
            for w in workers:
                info = w.get("info", {})
                hostname = info.get("hostname", "")
                if container_id in hostname or container_id in w.get("id", ""):
                    status = w.get("status", "?")
                    click.echo(format_output({
                        "status": "ok",
                        "container": container_id,
                        "hostname": hostname,
                        "group": group,
                        "worker_status": status,
                    }))
                    return
                # Also match by checking new workers in the group
            # Check if any new worker appeared in this group
            group_workers = [w for w in workers if w.get("group") == group]
            for w in group_workers:
                last_msg = w.get("lastMsgTime", 0) / 1000
                if time.time() - last_msg < 30:
                    info = w.get("info", {})
                    hostname = info.get("hostname", w.get("id", "?"))
                    # Check if this looks like our container
                    if w.get("firstMsgTime", 0) / 1000 > time.time() - 60:
                        click.echo(format_output({
                            "status": "ok",
                            "container": container_id,
                            "hostname": hostname,
                            "group": group,
                            "worker_status": w.get("status", "?"),
                        }))
                        return

        # Timed out waiting - check docker logs for errors
        log_result = subprocess.run(
            ["docker", "logs", "--tail", "20", name],
            capture_output=True, text=True,
        )
        logs = log_result.stdout + log_result.stderr
        if "Unauthorized" in logs:
            click.echo("Error: Worker connected but was rejected (Unauthorized). Check your auth token.", err=True)
            raise SystemExit(1)
        elif "ENOTFOUND" in logs:
            click.echo(f"Error: Could not resolve {leader_host}. Check your base URL.", err=True)
            raise SystemExit(1)
        else:
            click.echo(f"Warning: Worker started but hasn't appeared in the leader yet. Check: docker logs {name}", err=True)
            click.echo(format_output({"status": "pending", "container": container_id, "group": group}))

    except SystemExit:
        raise
    except Exception as e:
        handle_error(e)


@workers_group.command("rm", help="Stop and remove a Docker worker container.")
@click.argument("container_name")
@click.option("--yes", is_flag=True, help="Confirm. Required to proceed.")
def workers_rm(container_name, yes):
    """Stop and remove a Cribl worker Docker container.

    The container is on this machine; the worker in it leaves its group, which
    then has one node fewer. Requires --yes. Under --dry-run the docker
    commands are printed and nothing is stopped.
    """
    require_yes(
        yes,
        f"This will stop and remove container '{container_name}'; the worker in it leaves its group.\n"
        f"Pass --yes to confirm, or preview with: cribl --dry-run workers rm {container_name}",
    )
    try:
        if dry_run_active():
            click.echo(f"dry-run: docker stop {container_name} && docker rm {container_name} (not run)", err=True)
            return
        click.echo(f"Stopping container '{container_name}'...", err=True)

        # Stop the container — tolerate "not running" / "No such container"
        stop_result = subprocess.run(
            ["docker", "stop", container_name], capture_output=True, text=True,
        )
        if stop_result.returncode != 0:
            stderr = stop_result.stderr.strip().lower()
            if "no such container" not in stderr and "not running" not in stderr:
                click.echo(f"Warning: docker stop failed: {stop_result.stderr.strip()}", err=True)

        # Remove the container
        rm_result = subprocess.run(
            ["docker", "rm", container_name], capture_output=True, text=True,
        )
        if rm_result.returncode != 0:
            stderr = rm_result.stderr.strip().lower()
            if "no such container" in stderr:
                click.echo(f"Container '{container_name}' does not exist.", err=True)
                raise SystemExit(1)
            else:
                click.echo(f"Error: docker rm failed: {rm_result.stderr.strip()}", err=True)
                raise SystemExit(1)

        click.echo(format_output({"status": "removed", "container": container_name}))
    except FileNotFoundError:
        click.echo("Error: Docker is not installed or not in PATH.", err=True)
        raise SystemExit(1)
    except SystemExit:
        raise
    except Exception as e:
        handle_error(e)
