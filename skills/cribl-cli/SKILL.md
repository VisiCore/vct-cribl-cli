---
name: cribl-cli
description: Operate a Cribl Cloud or self-hosted Cribl environment with the `cribl` command-line tool - find what is unhealthy (sources, destinations, collectors, nodes), read and change configuration safely, commit and deploy, query metrics and Search. Use whenever a task involves a Cribl worker group, Edge fleet, pipeline, route, source, destination, pack or lookup and the `cribl` command is installed.
---

# Operating Cribl with the `cribl` CLI

`cribl` wraps the Cribl REST API. Output is JSON on stdout; notes, warnings and
errors go to stderr. Do not add `--table` when you are the one reading the
output.

## Ground rules

1. **Find the command, do not guess it.** `cribl commands <word>...` returns
   the matching commands with their usage, options and `effect`:
   `read` (changes nothing), `write` (creates, changes, deletes or starts
   something on the leader or its nodes), `local` (this machine only), `any`
   (read or write depending on the arguments: `api`, `apps invoke`, `apps check`).
   `confirm: true` means it needs `--yes`. `cribl commands` alone is the index.
2. **Always pass `-g <group>`.** A read without it uses the first group and
   says so on stderr; a write refuses to guess. `cribl workers list` lists the
   groups (an Edge fleet is a group with `isFleet: true`).
3. **Preview every write with `--dry-run`** (anywhere on the command line). It
   sends the reads, then prints the write it would have sent and exits 0.
4. **Never deploy without the person's explicit yes.** `version deploy`,
   `workers deploy` and `system restart|reload|upgrade` push changes to live
   systems and require `--yes`; so do `workers rm` (it takes a node out of its
   group) and `apps uninstall` (it deletes the app's stored data). Without
   `--yes` they exit 1. A change made with `sources|pipelines|routes
   ... create|update|delete` is only *staged* on the leader until it is
   committed and deployed.
5. **No dedicated command? Use `cribl api`, never a hand-rolled HTTP script.**
   `cribl api-spec search <words>` finds the endpoint and prints the call:
   `cribl api GET /lib/jobs -g default`.
6. **JSON arguments** take inline JSON, `@file.json`, or `@-` for stdin. Prefer
   a file for anything longer than a line.
7. **Trim output with `--fields`**: `--fields id,type,status.health` (a dotted
   name reaches into nested objects and lists).

Errors are JSON on stderr with exit code 1. An HTTP error has `http_status` and
a `hint` (401: credentials, 403: permissions, 404: wrong id or missing `-g`).

## Get oriented

```bash
cribl workers list --fields id,type,isFleet,configVersion
cribl health report --skip-errors --fields summary
```

`summary` gives node counts, unhealthy sources and destinations, failing
collectors, version mismatches, and config that is uncommitted, not deployed,
or not yet running on a node.

## Playbook: what is unhealthy?

```bash
cribl health check                      # every group with connected nodes
cribl health check -g <group>           # one group
cribl health check -g <group> --summary # the same items, plus counts, node count and warnings
cribl health check -g <group> --by-node # ask every node, even if the metric shows nothing wrong
```

The result is a list of unhealthy items, `[]` when there are none. For each:

| Field | Meaning |
|---|---|
| `kind` | `source`, `destination` or `collector` |
| `health` | `Red` (critical) or `Yellow` (warning) |
| `message` | Why: the error from the node, or the failed task of a collector's last run |
| `nodes_affected` / `nodes_total` | Which of the group's connected nodes report it, by hostname (plus the node id where hostnames repeat) |
| `node_health` | Health per node |
| `processes_affected` | Worker processes that report it, as `x/y`, summed over the nodes that answered |
| `pack` | Set when the item lives inside a pack |
| `last_run`, `failed_tasks`, `job_id` | Collectors only |

Read it carefully:

- `Red` on every node is usually configuration or the far end (bad credentials,
  unreachable host). `Red` on one node of several points at that node.
- A router destination that is unhealthy says which of its destinations is.
- "Unhealthy within the last 5 minutes, but all N node(s) report it healthy
  right now" means intermittent or just recovered. Check again before acting.
  "the N node(s) that run it" is the same for a pack that is not on every
  node. "N node(s) report it healthy right now; could not read: <node>" is
  not that: the node that did not answer may be the unhealthy one.
- With `--summary`, `"healthy": null` means **no data, or not all of it** (no
  connected nodes, nothing measured, or a check that rested on the nodes and
  could not reach one of them, one of their packs, or the pack list). It never
  means healthy; the warnings say which. Disconnected nodes are counted in
  `nodes_disconnected` and are not part of the verdict.
- The health metric decides what is unhealthy; nodes are asked only about what
  it flags. `[]` therefore means "nothing flagged in the last 5 minutes". Add
  `--by-node` when you need every node's own answer right now. It asks every
  node about the group's own items, and about every pack on one node per
  config version (two requests per pack, with no cap), so use it on one
  group (`-g`), not on all of them; a node or pack that does not answer then
  makes the group `"healthy": null`.
- The CLI looks at a 5-minute window; the UI's tiles use 2 minutes, and Edge
  nodes report a couple of minutes late, so the UI can show an Edge item
  healthy that the CLI (correctly) reports as Yellow.
- For scripts: `--fail-on-unhealthy` exits 2 (unhealthy) or 3 (no health data,
  or only part of it).

Then dig into one item:

```bash
cribl sources get <id> -g <group>            # config plus status.health
cribl destinations get <id> -g <group>
cribl edge errors -f <fleet>                 # recent errors in the nodes' own logs
cribl health report -g <group>               # adds node, version and error-log detail
cribl jobs get <job_id> -g <group>           # a collector's failing run
```

## Playbook: change configuration safely

```bash
# 1. Read what is there, and keep a copy
cribl pipelines get <id> -g <group> > before.json

# 2. Write the change to a file, then preview the request
cribl pipelines update <id> @change.json -g <group> --dry-run

# 3. Apply it (staged on the leader; workers are not touched yet)
cribl pipelines update <id> @change.json -g <group>

# 4. Review exactly what is staged
cribl version status -g <group>
cribl version diff -g <group>

# 5. Commit
cribl version commit -m "<what and why>" -g <group>

# 6. Deploy: only after the person has said yes
cribl version deploy -g <group> --yes

# 7. Verify it landed and nothing broke
cribl health report -g <group> --skip-errors --fields config_status
cribl health check -g <group>
```

- `update` **merges** your JSON into the existing object: send only the fields
  that change. Nested objects are merged, not replaced.
- After step 7, `config_status` should be `[]` for the group. An entry with
  `"not_deployed": true` means the deploy did not happen; `nodes_out_of_sync`
  lists nodes still running the old version (give them a minute, then look
  again). `null` in a field, with `errors`, means that part could not be read:
  it is unknown, not clean. A group with no nodes has `"not_deployed": null`
  without `errors`: there is nothing to deploy to.
- **Routes:** `cribl routes create` inserts the new route before the catch-all.
  Never rebuild or replace the route table yourself.
- **Test a pipeline before deploying it:** `cribl preview run @preview.json -g
  <group>` runs sample events through a pipeline and saves nothing.
- **Moving a whole group:** `cribl groups export <group>` and `cribl groups
  import <group>`. Import stages config and never deploys on its own; secrets
  are left out of an export unless `--include-sensitive`.
- **Lookup files:** `cribl lookups upload FILE -g <group>` (staged; commit and
  deploy afterwards). `lookups create|update` only touch metadata.

## Playbook: a node is slow or overloaded

```bash
cribl workers nodes -g <group>                 # Stream workers (--all adds Edge nodes)
cribl edge nodes -f <fleet>                    # Edge nodes
cribl health cpu -g <group> --threshold 80     # nodes with CPU spikes
cribl metrics node <node> --summary -d 1h      # one node: CPU, memory, disk, load
```

Stream workers keep only about ten minutes of metrics history. Every answer
says what it actually covered (`covered_minutes`, `partial_window`); do not
report a 24-hour conclusion from a 10-minute sample.

## Playbook: is data flowing, and how much?

```bash
# Events in per source over the last hour
cribl metrics query -a 'sum("total.in_events").as("events_in")' \
  -w '__worker_group=="<group>"' -s input -e 1h

# Daily ingest totals
cribl ingest dashboard --hours 24

# Look at the data itself
cribl search run -q 'dataset="<dataset>" | limit 10' --earliest -15m --latest now --poll
```

Use `metrics query` for throughput numbers. Avoid `metrics get`: it dumps the
whole raw store (hundreds of MB).

## When something is missing

```bash
cribl api-spec search <words>            # find an endpoint; --missing for ones without a command
cribl api GET <path> -g <group>          # call it; -d @body.json for a body, -q k=v for query params
cribl api PATCH <path> -g <group> -d @body.json --dry-run
```
