# Command Reference

All commands output JSON on stdout by default; notes, warnings and errors go to
stderr. Use `--table` where supported for tabular output. Commands that also
have a report for people (`health report`, `health cpu`, `overview summary`,
`ingest dashboard`, `finops summary`) print it with `--text`.

Conventions that hold for every command:

- **Global options** (`-p/--profile`, `--base-url`, `--client-id`, `--client-secret`,
  `--verbose`, `--dry-run`, `--timeout`, `--fields`) may be written before the
  command or after it: `cribl pipelines update p1 @p1.json -g default --dry-run`.
  A subcommand's own option of the same name wins (`search run --timeout`,
  `config set -p`, `workers add --dry-run`). Written between a group and such a
  subcommand (`cribl config -p prod show`) it could mean either, so it is
  refused with a message saying where to put it.
- **`--fields a,b.c`** keeps only those fields. A dotted name reaches into nested
  objects and into each object of a nested list, keeping the nesting:
  `cribl sources list -g default --fields id,status.health`. A name that is in
  none of the output is reported on stderr, with the names that are.
- **JSON arguments** take inline JSON, `@FILE` to read a file, or `@-` to read
  stdin: `cribl pipelines create @pipeline.json -g default`. The JSON is checked
  before any request is sent.
- **`-g/--group`**: a read without it uses the first group and says which on
  stderr; a write refuses to guess when there is more than one group.
- **`--dry-run`** sends reads, then prints the first write instead of sending it.
- **Errors** are JSON on stderr with exit code 1; an HTTP error carries
  `http_status` and a `hint`.

## Table of Contents

- [commands](#commands) — This CLI's commands as data
- [config](#config) — Profile management
- [workers](#workers) — Worker groups and deployment
- [sources](#sources) — Source/input management
- [destinations](#destinations) — Destination/output management
- [pipelines](#pipelines) — Pipeline management
- [routes](#routes) — Route table management
- [search](#search) — Search jobs
- [notebooks](#notebooks) — Notebook management
- [edge](#edge) — Edge node and fleet operations
- [jobs](#jobs) — Job and collector management
- [version](#version) — Version control and deployment
- [system](#system) — System info and management
- [metrics](#metrics) — System metrics
- [kms](#kms) — Key Management Service
- [preview](#preview) — Pipeline preview
- [logger](#logger) — Logger configuration
- [profiler](#profiler) — Profiler management
- [health](#health) — Health checks, reports, and CPU monitoring
- [overview](#overview) — Environment summaries
- [ingest](#ingest) — Daily ingest dashboard and metrics
- [billing](#billing) — Billing, consumption, and invoices
- [finops](#finops) — FinOps consumption tracking
- [license-usage](#license-usage) — Daily license usage metrics
- [alerts](#alerts) — Scheduled saved search alerts
- [packs](#packs) — Pack management
- [Factory-generated commands](#factory-generated-commands) — CRUD for the other resource types

---

## commands

Every command this CLI has, as data. Needs no credentials.

```bash
cribl commands                              # index: each top-level command and its subcommands
cribl commands <word>...                    # commands whose name or summary has every word
cribl commands [<word>...] --effect write   # only commands with that effect
cribl commands --all                        # every command in full
```

| Option | |
|---|---|
| `--effect read\|write\|local\|any` | Only commands with this effect |
| `--all` | Every command in full instead of the index |
| `-l, --limit` | Max commands when searching (default 50; 0 = all) |
| `--table` | Table output |

Each command found is described with its `usage`, `arguments`, `options` and:

| Field | Meaning |
|---|---|
| `effect` | `read` changes nothing in the deployment. `write` creates, changes, deletes or starts something on the leader or its nodes (`--dry-run` shows what would be sent or run instead); that includes `workers add` and `workers rm`, which start and stop a worker in Docker. `local` changes this machine only (the profile file). `any` is a read or a write depending on the arguments (`api`, `apps invoke`, and `apps check`, which uploads a local package before inspecting it) |
| `confirm` | `true` when the command changes a live system and refuses to without `--yes` |
| `scope_option` | The option that picks the worker group, fleet or lake (`null`: none) |

The `effect` labels are checked by the test suite against the requests each
command can send, so a command cannot be listed as `read` while it reaches a
write.

---

## config

Manage CLI configuration profiles. Does not require authentication.

```bash
cribl config set -p <name> --base-url <url> [options]   # Save a profile
cribl config show [-p <name>]                            # Show profile (redacts secrets)
cribl config use <name>                                  # Switch active profile
```

| Subcommand | Options |
|---|---|
| `set` | `-p, --profile` (default: "default"), `--base-url` (required), `--auth-type` (cloud\|local), `--client-id`, `--client-secret`, `--username`, `--password` |
| `show` | `-p, --profile` |
| `use` | `PROFILE` (argument) |

---

## workers

Manage worker groups, deploy configs, and spin up Docker workers.

```bash
cribl workers list [--type stream|edge|search|outpost] [--table]
cribl workers get <group_id> [--table]
cribl workers deploy <group> --yes
cribl workers add <group> --token <token> [options]
cribl workers rm <container_name> --yes
```

Commands that require `--yes` (`workers deploy`, `workers rm`, `version deploy`,
`system restart|reload|upgrade`, `apps uninstall`, `groups import --deploy`) do
not need it under `--dry-run`, where nothing is sent or run. None of them
prompts: without `--yes` they exit 1.

| Subcommand | Options |
|---|---|
| `list` | `--type` (stream, edge, search, outpost), `--table` — lists every group, including fleets |
| `nodes` | `-g, --group`, `--all` (include Edge nodes), `--table` |
| `get` | `GROUP_ID`, `--table` |
| `deploy` | `GROUP`, `--yes` (required) — deploys committed config to live workers |
| `add` | `GROUP`, `--token` (required), `--version`, `--port` (default: 9000), `--name`, `--dry-run`, `--image` (default: "cribl/cribl") |
| `rm` | `CONTAINER_NAME`, `--yes` (required) — stops and removes Docker container; the worker in it leaves its group |

---

## sources

Manage sources (inputs) for a worker group.

```bash
cribl sources list -g <group> [--table]
cribl sources get <source_id> -g <group>
cribl sources create --type file --id my_src --path /var/log -g <group>
cribl sources update <source_id> '<json>' -g <group>
cribl sources delete <source_id> -g <group>
```

| Subcommand | Options |
|---|---|
| `list` | `-g, --group`, `--table` |
| `get` | `SOURCE_ID`, `-g, --group`, `--table` |
| `create` | `-t, --type`, `--id`, `--port`, `--path` (file sources), `--filenames` (comma-separated globs, default: "\*"), `--description`, `--send-to-routes/--no-send-to-routes`, `--json-config`, `-g, --group` |
| `update` | `SOURCE_ID`, `JSON_CONFIG` (merge patch), `-g, --group` |
| `delete` | `SOURCE_ID`, `-g, --group` |

For file sources, `--path` is required and `--filenames` defaults to `"*"`.

In `list` and `get`, each active source's `status` is `{"health": "Green" | "Yellow" | "Red" | "No Metrics"}`
from the group's health metric (see [health](#health)); use `health check` for which nodes and why.

---

## destinations

Manage destinations (outputs) for a worker group.

```bash
cribl destinations list -g <group> [--table]
cribl destinations get <dest_id> -g <group>
cribl destinations create --type splunk --id my_dest -g <group>
cribl destinations update <dest_id> '<json>' -g <group>
cribl destinations delete <dest_id> -g <group>
```

| Subcommand | Options |
|---|---|
| `list` | `-g, --group`, `--table` |
| `get` | `DESTINATION_ID`, `-g, --group`, `--table` |
| `create` | `-t, --type`, `--id`, `--port`, `--json-config`, `-g, --group` |
| `update` | `DESTINATION_ID`, `JSON_CONFIG`, `-g, --group` |
| `delete` | `DESTINATION_ID`, `-g, --group` |

---

## pipelines

Manage pipelines for a worker group.

```bash
cribl pipelines list -g <group> [--no-packs] [--table]
cribl pipelines get <pipeline_id> -g <group>
cribl pipelines create '<json>' -g <group>
cribl pipelines update <pipeline_id> '<json>' -g <group>
cribl pipelines delete <pipeline_id> -g <group>
cribl pipelines clone <pipeline_id> --source-group <src> --dest-group <dst>
```

| Subcommand | Options |
|---|---|
| `list` | `-g, --group`, `-P, --pack`, `--table` |
| `get` | `PIPELINE_ID`, `-g, --group`, `-P, --pack`, `--table` |
| `create` | `JSON_CONFIG`, `-g, --group`, `-P, --pack` |
| `update` | `PIPELINE_ID`, `JSON_CONFIG`, `-g, --group`, `-P, --pack` |
| `delete` | `PIPELINE_ID`, `-g, --group`, `-P, --pack` |
| `clone` | `PIPELINE_ID`, `--source-group` (required), `--dest-group` (required), `--source-pack`, `--dest-pack` |

Pass `-P, --pack <pack_id>` to operate on a pipeline that lives **inside an
installed pack** rather than at the worker-group level. This nests the request
under `/api/v1/m/{group}/p/{pack}/pipelines`.

---

## routes

Manage the route table. Routes are inserted before the catch-all rule automatically.

```bash
cribl routes list -g <group> [--table]
cribl routes get <route_id> -g <group>
cribl routes create --id my_route --input my_source --pipeline my_pipe --output my_dest -g <group>
cribl routes update <route_id> '<json>' -g <group>
cribl routes delete <route_id> -g <group>
```

| Subcommand | Options |
|---|---|
| `list` | `-g, --group`, `--table` |
| `get` | `ROUTE_ID`, `-g, --group`, `--table` |
| `create` | `JSON_CONFIG` (optional), `--id`, `--input` (auto-builds `__inputId` filter), `--pipeline`, `--output`, `--filter` (overrides --input), `--description`, `-g, --group` |
| `update` | `ROUTE_ID`, `JSON_CONFIG`, `-g, --group` |
| `delete` | `ROUTE_ID`, `-g, --group` |

The `--input` flag automatically resolves the source type from the API and builds a `__inputId=='<type>:<id>'` filter expression.

---

## search

Submit and manage search jobs. All search commands default to the `default_search` group.

```bash
cribl search run -q "dataset=='default_catch_all'" --earliest "-1h" --latest "now" --poll
cribl search jobs [-l <n>] [--status <state>] [--full] [--table]
cribl search results <job_id> [--table]
cribl search timeline <job_id>
cribl search field-summary <job_id>
cribl search job-logs <job_id>
cribl search job-metrics <job_id>
cribl search job-diag <job_id>
```

| Subcommand | Options |
|---|---|
| `run` | `-q, --query` (required), `--earliest`, `--latest`, `-g, --group`, `--poll` (wait for completion), `--timeout <seconds>` (with `--poll`; default 0 = no limit) |
| `jobs` | `-g, --group`, `-l, --limit` (default: 50, newest first; 0 = all), `--status` (e.g. running, failed), `--full` (complete job objects instead of a summary), `--table`. Output is `{items, count, total}` where `total` is the number matched before `--limit` |
| `results` | `JOB_ID`, `-g, --group`, `--table` |
| `saved` | `-g, --group`, `--table` |
| `timeline` | `JOB_ID`, `-g, --group` |
| `field-summary` | `JOB_ID`, `-g, --group` |
| `job-logs` | `JOB_ID`, `-g, --group` |
| `job-metrics` | `JOB_ID`, `-g, --group` |
| `job-diag` | `JOB_ID`, `-g, --group` |

With `--poll`, the `run` command waits for the job to complete (polling every 2 seconds), then outputs results. A job that ends `failed` or `canceled`, or that outlives `--timeout`, exits `1`. The results endpoint returns NDJSON which is parsed into `{meta, items}`.

---

## notebooks

Manage Cribl Search notebooks. Defaults to `default_search` group.

```bash
cribl notebooks list [--table]
cribl notebooks get <notebook_id>
cribl notebooks create --name "My Notebook" --markdown "## Hello"
cribl notebooks add <notebook_id> '<query_json>'
cribl notebooks delete <notebook_id>
```

| Subcommand | Options |
|---|---|
| `list` | `-g, --group`, `--table` |
| `get` | `NOTEBOOK_ID`, `-g, --group`, `--table` |
| `create` | `--name` (required), `--description`, `--markdown` (initial content), `-g, --group` |
| `add` | `NOTEBOOK_ID`, `QUERY_JSON`, `-g, --group` |
| `delete` | `NOTEBOOK_ID`, `-g, --group` |

Notebooks are created with proper `info` blocks (timestamps, identity from JWT token) and `sections` with `type: "markdown.default"`.

---

## edge

Edge node and fleet operations — system info, file inspection, log scanning, metrics.

### Node listing

```bash
cribl edge nodes [-f <fleet>] [--table]
```

### Node-scoped commands

`NODE` is a hostname or node id. Commands marked `[<node>]` accept a single
node, or fan out across every managed-edge node (narrowed with `-f <fleet>`)
when no node is given. Hybrid workers are skipped.

```bash
cribl edge system-info <node>
cribl edge system-info-raw <node>
cribl edge inputs <node> [--table]
cribl edge outputs <node> [--table]
cribl edge metadata [<node>] [-f <fleet>] [--raw] [--table]
cribl edge processes [<node>] [-f <fleet>] [--raw] [--table]
cribl edge containers [<node>] [-f <fleet>] [--table]
cribl edge logs [<node>] [-f <fleet>] [--raw] [--table]
cribl edge events <node> <source-id> [-l <limit>] [--table]
cribl edge kube-logs <node> <container-id> [--table]
cribl edge fileinspect <node> <path>
cribl edge node-ls <node> <path> [--stats] [--table]
cribl edge file-search <node> <path> -q <query> [-l <limit>]
cribl edge metrics <node> [-d <duration>] [--summary] [--table]   # also: cribl metrics node
```

### Log scanning

```bash
cribl edge errors [-f <fleet>] [--all] [-l <limit>] [-q <query>]   # Edge nodes; --all adds Stream workers
cribl edge heartbeats [-f <fleet>] [--threshold <seconds>] [--table]
```

| Subcommand | Key options |
|---|---|
| `errors` | `-f, --fleet`, `-l, --limit` (default: 20), `-q, --query` (default: "error") — scans cribl.log across all nodes for errors |
| `heartbeats` | `-f, --fleet`, `--threshold` (default: 300s) — checks node health: heartbeat, disk, memory, CPU |
| `fileinspect` | `NODE`, `PATH` — stat, hashes (MD5/SHA256), head, hexdump. Edge nodes only. |
| `metrics` | `NODE`, `-d, --duration` (5m\|10m\|15m\|30m\|1h\|4h\|12h\|1d), `--summary` — CPU, memory, disk over time. Nodes keep a limited history (Stream workers about 10 minutes): if less than the requested window comes back, a note goes to stderr and `--summary` reports `covered_minutes` / `partial_window` |
| `system-info` | `NODE` — formatted summary: CPU, memory, disk, network, OS |
| `metadata` | Cribl build, mode, fleet, config version, OS per node; `--raw` adds the node's env vars |
| `logs` | log files auto-discovered on the node and the processes writing them; read one with `file-search` |
| `events` | `NODE`, `SOURCE_ID` (from `edge inputs`) — recent events captured by that source |
| `kube-logs` | `NODE`, `CONTAINER_ID` (from `edge containers`) — Kubernetes logs for one container |

---

## jobs

Manage jobs and collectors.

```bash
cribl jobs list -g <group> [--table]
cribl jobs get <job_id> -g <group>
cribl jobs run <collector_id> -g <group> [--mode run|preview|discovery]
cribl jobs cancel <job_id> -g <group>
cribl jobs pause <job_id> -g <group>
cribl jobs resume <job_id> -g <group>
cribl jobs list-configs -g <group> [--table]
```

---

## version

Version control and deployment. The `deploy` subcommand pushes config to live workers.

```bash
cribl version info -g <group>          # commit history (git log), newest first
cribl version status -g <group>
cribl version diff -g <group>
cribl version commit -m "message" -g <group>
cribl version push -g <group>
cribl version sync -g <group>
cribl version branches -g <group> [--table]
cribl version current-branch -g <group>
cribl version deploy -g <group> -m "message" --yes
```

The `deploy` command requires `--yes` to confirm. It commits pending changes and deploys to live workers.

---

## system

System information and management.

```bash
cribl system info [--table]
cribl system settings [--table]
cribl system health [--table]
cribl system instance [--table]
cribl system worker-health -g <group> [--table]
cribl system logs [--limit <n>] [--table]
cribl system log <log_type> [--table]
cribl system diag
cribl system diag-send
cribl system restart --yes
cribl system reload --yes
cribl system upgrade-versions
cribl system upgrade <version> --yes
```

---

## metrics

```bash
cribl metrics query -a <aggregation> [-a ...] [-w <where>] [-s <dimension> ...] [-e <earliest>] [--window <len>] [--table]
cribl metrics node <node> [-d <duration>] [--summary] [--table]
cribl metrics get [--name <regex>] [--filter <expr>] [-e <earliest>] [--latest <t>] [--buckets <n>] [-o <file>]
```

- `metrics query` aggregates on the leader and answers in about a second. `-a` is
  an aggregation such as `sum("total.in_events").as("events_in")` (`sum`, `max`,
  `min`, `avg`); `-w` filters on dimensions (`__worker_group=="default"`,
  `has_no_dimensions`); `-s` groups by a dimension (`input`, `output`,
  `__worker_group`); `-e` is how far back (`15m`, `1h`, `1d`); `--window 5m`
  returns one row per time window instead of one total. Output is
  `{"items": [...], "count": N}`.
- `metrics node` is the same command as `edge metrics`: CPU, memory, disk and
  load history for any connected node, Stream worker or Edge.
- `metrics get` dumps the raw metrics store. It returns every series and can be
  hundreds of megabytes; save it with `-o` and raise `--timeout`. Prefer
  `metrics query`.

```bash
cribl metrics query -a 'sum("total.in_events").as("events_in")' -w '__worker_group=="default"' -s input -e 1h
cribl metrics query -a 'sum("total.out_bytes").as("bytes_out")' -w has_no_dimensions -e 1h --window 5m
cribl metrics node my-worker-1 --summary
```

---

## kms

Key Management Service configuration.

```bash
cribl kms config -g <group> [--table]
cribl kms update '<json>' -g <group>
cribl kms health -g <group> [--table]
```

---

## preview

Pipeline preview — test a pipeline against sample data.

```bash
cribl preview run '<json_config>' -g <group> [-P, --pack <pack_id>]
```

Add `-P, --pack <pack_id>` to preview a pipeline inside an installed pack.

---

## logger

Logger configuration for a worker group.

```bash
cribl logger get -g <group> [--table]
cribl logger set '<json>' -g <group>
```

---

## profiler

```bash
cribl profiler get -g <group> [--table]
cribl profiler-captures list|get|create|update|delete -g <group>
```

---

## health

Health checks, comprehensive reports, and CPU spike detection.

```bash
cribl health check [-g <group>] [--summary] [--all] [--by-node/--no-by-node] [--no-collectors] [--fail-on-unhealthy] [--table]
cribl health report [-g <group>] [--text] [--skip-errors] [--error-limit <n>]
cribl health cpu [-g <group>] [--hours <n>] [--threshold <pct>] [--text] [--table]
```

| Subcommand | Options |
|---|---|
| `check` | `-g, --group` (default: every group with connected nodes; `--all-groups` is the same and kept for scripts), `--summary` (per group: node count, `healthy`, counts of critical / warning / healthy / no_metrics / disabled for the group's own sources and destinations, the same for items inside packs (`pack_*`) and for what only the metric knows, such as project subscriptions (`unlisted_*`), failing collectors, warnings), `--all` (every active item), `--by-node/--no-by-node` (default: nodes are asked only about what the health metric flags, in groups of up to 20 nodes; `--by-node` asks every node whatever the metric says, about the group's own items and each pack's; `--no-by-node` does not ask them), `--no-collectors` (sources and destinations only), `--fail-on-unhealthy` (exit 2 if unhealthy, 3 if a group has no health data or only part of it: no connected nodes, nothing measured, or judged from its nodes with some of them or some packs unread), `--table`. Output is a JSON list of unhealthy items (`[]` when none); see below |
| `report` | `-g, --group`, `--text` (the report for people; JSON is the default), `--skip-errors`, `--error-limit` (default: 10) — comprehensive report: nodes, capacity alerts, versions, unhealthy IO (the same check as `health check`), config status, errors. See below |
| `cpu` | `-g, --group`, `--hours` (default: 24), `--threshold` (default: 80), `--text`, `--table` — per-node CPU spike detection; a JSON list, `[]` when there are no nodes. Each node reports `covered_minutes` and `partial_window`, because a node may return less history than `--hours` asks for; a node that cannot be read has status `error` with the reason in `error` |

### What `health check` reports

Each row is one unhealthy source, destination or scheduled collector:

| Field | Meaning |
|---|---|
| `group`, `kind`, `id`, `type` | `kind` is `source`, `destination` or `collector` |
| `pack` | Present when the item lives inside a pack |
| `health` | `Red` or `Yellow` |
| `message` | Why: the error from the nodes' own status, or the task error of the collector's last scheduled run |
| `nodes_affected`, `nodes_total`, `node_health` | Which connected nodes report it unhealthy right now, by hostname (with the node id added where two nodes share a hostname) |
| `processes_affected` | Worker processes reporting it, summed over the nodes that answered, e.g. `2/9` |
| `parts` | Unhealthy parts of the item: a listener (`udp`) or one downstream host |
| `last_error` | When the error was last seen (UTC) |
| `failed_tasks`, `last_run`, `schedule`, `job_id` | Collectors only |

Where the answer comes from:

- **Is it unhealthy?** The group's `health.inputs` / `health.outputs` metric over
  the last 5 minutes, which is what the UI draws its status icons and its
  Critical / Warning counts from (the UI looks back 2 minutes; nodes that report
  late, such as Edge nodes, can fall outside that).
- **Where, and why?** Each connected node's own status, read only for groups
  where the metric flags something; the worse of the metric and the node is
  reported. An empty `nodes_affected` means no node reports the item unhealthy
  at this moment: it was unhealthy within those 5 minutes.
- **`[]` means nothing was flagged in the last 5 minutes**, not that every node
  was asked. What turned unhealthy since the metric last heard of it is caught
  with `--by-node`, which asks every node whatever the metric says: about the
  group's own sources and destinations and about each pack's. That is two
  requests per node, plus two per pack to one node of each config version;
  the other nodes on that version hold the same packs, so they are asked only
  about the packs in which that node found a source or destination (3 nodes
  and 34 packs: about 80 requests, not 210). There is no cap, so use it on
  one group. Having asked for every node's answer, a node or a pack that does
  not give one leaves the group not healthy (`"healthy": null`), whatever the
  metric says.
- A node that times out or cannot be reached is not asked again in the same
  run, so one hung node costs one timeout, not one per pack.
- Disconnected nodes cannot be asked, so they are left out of the check, named
  in a warning and counted in `nodes_disconnected` (`--summary`).
- If the metric has nothing for a group, or cannot be read, its nodes are asked
  instead, about the group's own items and about each pack's. When that would
  take more than 400 requests for a group, the packs are left out and a warning
  says so; `--by-node` checks them anyway. Judged from its nodes (no metric,
  or `--by-node`), a group is only as checked as they were: if packs were left
  out, the pack list could not be read, or a node or a pack did not answer, it
  is not reported healthy. A node that answers 404 `Unknown Pack` does not
  have that pack, which is noted and is not a gap; any other 404 is a pack
  that was not read.
- A group with no connected nodes, with nothing measured (for instance nothing
  active) or only partly checked is never reported healthy: `--summary` shows
  `"healthy": null` and `--fail-on-unhealthy` exits 3.
- A pack item's id is taken from the nodes, so a metric row for an id that
  contains `:` is matched to that item once nodes have been asked; without
  them it is shown as the part of the id before the first `:`, with the rest
  under `parts`, and is unhealthy if either is.

The same health is what `sources list|get`, `destinations list|get`, `overview`
and `health report` show. The `status` the API itself attaches to a source or
destination is not used: the leader shares it between groups that reuse an id.

### `health report`: config status

`config_status` lists each group whose configuration is behind in one of three
ways (a group with nothing to report is left out). Uncommitted changes are
looked for in every group, idle groups and search and outpost groups included:
config lives on the leader. Whether the newest commit is deployed, and whether
nodes run it, is judged only for a worker group or fleet that has nodes.

| Field | Meaning |
|---|---|
| `total_uncommitted` (the sum of `modified`, `created`, `deleted`, `not_added`, `conflicted`) | Edits on the leader that were never committed |
| `not_deployed` | `true` when the group's newest commit is not the version it deploys (`latest_commit` vs `deployed_version`): what the Deploy button's badge shows in the UI. A group that has commits and was never deployed (`deployed_version` `null`) counts. `null`, with no `errors`, for a group without nodes: there is nothing to deploy to, so it is not judged |
| `commits_not_deployed` | How many commits are newer than the deployed one. `null` when that cannot be counted: never deployed, or the deployed version is older than every commit listed |
| `nodes_out_of_sync` | Connected nodes running a different config from the one the group deploys (`hostname`, `config_version`). A version taken with uncommitted changes has a second part (`48787ff-45062c64`); a node on the bare commit is not in sync with it. Both parts are hashes the API gives at different lengths, so each is compared by prefix |
| `errors` | Present when a part could not be read. That part is then `null` (unknown), never `0`; the others are still reported |

`summary` carries the totals: `groups_uncommitted`, `groups_not_deployed`,
`nodes_out_of_sync`, and `groups_config_unknown` for groups with `errors`, which
the first two say nothing about. Its group counts add up: `active_groups` (with
connected nodes), `inactive_groups` (worker groups and fleets without) and
`ignored_groups` (search and outpost groups without) make `total_groups`.

`io_summary` has one entry per checked group with `healthy` (`true`, `false`,
or `null` when the group has no health data, was only partly checked, or could
not be read, then with `error`) and its counts: the group's own `sources`,
`destinations` and `collectors`, the same inside packs (`pack_*`), and what
only the health metric knows, such as project subscriptions (`unlisted_*`).
Red and yellow across them, plus the failing collectors, add up to the group's
items in `unhealthy_io`. `summary.groups_health_unknown` counts the `null`s.
Zero unhealthy items only means "fine" for a group whose `healthy` is `true`.
A group whose nodes are all disconnected is checked too and reported `null`;
a group with no nodes at all is inactive and not checked.

`degraded` is `true` when part of the report could not be determined, with
`degraded_reasons` saying which: no node connected, groups whose health is
unknown, config status that could not be read, or leader info, license or a
node's memory that could not be read. Those failures are also listed in
`errors` as `fetch_error` rows (`channel` `system/info`, `system/licenses` or
`memory`), first, even with `--skip-errors` (then `error_scan_skipped` is
`true`). When `degraded` is `true`, a zero in `summary` may mean "not known".

---

## overview

High-level environment summaries.

```bash
cribl overview summary [--text]
cribl overview sources -g <group> [--table]
cribl overview destinations -g <group> [--table]
```

`overview summary` outputs all groups, nodes, sources, and destinations as JSON. Use `--text` for the summary a person would read. If a group's sources or destinations can't be fetched, a warning goes to stderr and the output is marked partial (`partial` / `partial_groups` in JSON); its counts are left out of the totals.

---

## ingest

Daily ingest dashboard and raw metric queries.

```bash
cribl ingest dashboard [--hours <n>] [--text] [--table]
cribl ingest query '<json_body>' [--table]
```

| Subcommand | Options |
|---|---|
| `dashboard` | `--hours` (default: 24), `--text`, `--table` — daily ingest totals (events/bytes in/out) by source (Stream, Edge, Search) |
| `query` | `JSON_BODY`, `--table` — run a raw metric query against `/api/v1/system/metrics/query` |

---

## billing

Billing, consumption, and invoice management (cloud only). All consumption subcommands require `--start` and `--end` dates (ISO 8601).

```bash
cribl billing products-stats --start <date> --end <date> [--table]
cribl billing credits-summary --start <date> --end <date> [--table]
cribl billing cumulative --start <date> --end <date> [--table]
cribl billing products-breakdown --start <date> --end <date> [--table]
cribl billing product <slug> --start <date> --end <date> [--table]
cribl billing invoices [--table]
cribl billing invoice <invoice_id> [--table]
```

| Subcommand | Options |
|---|---|
| `products-stats` | `--start`, `--end`, `--window` (default: monthly), `--table` |
| `credits-summary` | `--start`, `--end`, `--window`, `--table` |
| `cumulative` | `--start`, `--end`, `--window`, `--table` |
| `products-breakdown` | `--start`, `--end`, `--window`, `--table` |
| `product` | `PRODUCT_SLUG` (stream\|search\|edge\|lakehouse\|lake\|infrastructure\|other), `--start`, `--end`, `--window`, `--table` |
| `invoices` | `--table` |
| `invoice` | `INVOICE_ID`, `--table` |

---

## finops

FinOps credit consumption tracking and license utilization.

```bash
cribl finops summary [--text] [--table]
```

| Subcommand | Options |
|---|---|
| `summary` | `--text`, `--table` — annual consumption summary (JSON by default; `{}` when the environment returns no license usage data) with on-track/over/under status, monthly breakdown, estimated credits |

---

## license-usage

Daily license usage metrics (up to 90 days).

```bash
cribl license-usage get [--start <date>] [--end <date>] [--table]
```

| Subcommand | Options |
|---|---|
| `get` | `--start` (ISO 8601), `--end` (ISO 8601), `--table` |

---

## alerts

Alerts (scheduled saved searches). Hand-written command that filters notifications to show only scheduled alert items.

```bash
cribl alerts list [-g <group>] [--table]
```

---

## packs

Pack management — browse the Dispensary, export, install, upgrade, delete.

```bash
cribl packs list -g <group> [--table]
cribl packs dispensary [--search <term>] [--table]
cribl packs export <pack_id> -g <group> -o <output_path>
cribl packs install <source> -g <group> [--version <ver>]
cribl packs upgrade <pack_id> <source> -g <group> [-m merge|merge_safe|default_only]
cribl packs delete <pack_id> -g <group>
```

`packs install <source>` resolves `<source>` in three layers: a local `.crbl`
file is uploaded, anything with a `://` scheme is treated as a URL, and a bare
pack ID is looked up in the [Cribl Packs Dispensary](https://packs.cribl.io/)
and installed (latest version, or pin with `--version`). The Leader needs
outbound internet access for URL/Dispensary installs.

```bash
# All equivalent ways to install the same pack:
cribl packs install cribl-cisco-ftd-cleanup -g defaultHybrid          # by Dispensary ID
cribl packs install cribl-cisco-ftd-cleanup -g defaultHybrid --version 1.1.16
cribl packs install https://packs.cribl.io/dl/.../foo.crbl -g defaultHybrid
cribl packs install ./foo.crbl -g defaultHybrid                       # local file
```

---

## Factory-generated commands

Resource types with generated CRUD subcommands. Each supports a subset of:
`list`, `get`, `create`, `update`, `delete`. The tables below are generated from
`commands/registry.py` (`python scripts/update_docs.py`); `cribl commands <resource>`
shows the same from the CLI itself.

Group-scoped commands also accept `-P, --pack <pack_id>` to target the resource
**inside an installed pack** (nesting the request under `/api/v1/m/{group}/p/{pack}/{path}`).

<!-- generated:factory-commands (scripts/update_docs.py) -->

### Group-scoped (use `-g, --group`)

API path is relative to `/api/v1/m/{group}/`.

| Command | Operations | API path |
|---|---|---|
| `parsers` | all | `lib/parsers` |
| `schemas` | all | `lib/schemas` |
| `regex` | all | `lib/regex` |
| `grok` | all | `lib/grok` |
| `event-breakers` | all | `lib/breakers` |
| `global-vars` | all | `lib/vars` |
| `db-connections` | all | `lib/database-connections` |
| `secrets` | all | `system/secrets` |
| `encryption-keys` | all | `system/keys` (field-encryption keys are per group) |
| `collectors` | all | `lib/jobs` (the saved collectors the UI lists) |
| `conditions` | list, get | `conditions` |
| `parquet-schemas` | all | `lib/parquet-schemas` |
| `protobuf-libs` | list, get | `lib/protobuf-libraries` |
| `sds-rules` | all | `lib/sds-rules` |
| `sds-rulesets` | list, get, delete | `lib/sds-rulesets` |
| `appscope` | all | `lib/appscope-configs` |
| `subscriptions` | all | `system/subscriptions` |
| `projects` | all | `system/projects` |
| `private-keys` | all | `system/private-keys` |
| `secret-folders` | list, get, update, delete | `system/secret-folders` |
| `profiler-captures` | all | `system/profiler` (not part of `groups export`) |
| `collector-types` | list, get | `collectors` (the catalog of collector types, not the saved collectors; not part of `groups export`) |
| `mdt-devices` | list, get | `lib/mdt-devices` (not part of `groups export`) |
| `iometrics` | list, get, update, delete | `system/iometrics` (not part of `groups export`) |
| `certificates` | all | `system/certificates` |
| `samples` | all | `system/samples` |
| `scripts` | list, get, create, delete | `system/scripts` |
| `lookups` | all | `system/lookups` |
| `executors` | list, get | `executors` |
| `hmac-functions` | all | `lib/hmac-functions` |
| `functions` | list, get | `functions` |
| `notifications` | all | `notifications` |

### Global-scoped (no group needed)

API path is relative to `/api/v1/`.

| Command | Operations | API path |
|---|---|---|
| `credentials` | list, get | `system/credentials` (workspace-wide) |
| `users` | all | `system/users` |
| `roles` | all | `system/roles` |
| `teams` | all | `system/teams` |
| `policies` | all | `system/policies` |
| `banners` | all | `system/banners` |
| `notification-targets` | all | `notification-targets` |
| `provisioning-tokens` | all | `system/provisioning-tokens` |
| `secret-stores` | all | `system/secret-stores` |
| `dsd-connections` | all | `system/dsd/connections` |
| `lakehouse-config-profiles` | all | `products/lakehouse_engine_metrics/config-profiles` |
| `lakehouse-dataset-access` | all | `products/lakehouse_engine_metrics/dataset-access` |
| `lakehouse-monitors` | all | `products/lakehouse_engine_metrics/monitors` |
| `lakehouse-shared-configs` | all | `products/lakehouse_engine_metrics/shared-configs` |
| `mcp-servers` | list, get, create, delete | `ai/settings/mcp/servers` |
| `processes` | list, get | `system/processes` |
| `messages` | list, get, create, delete | `system/messages` |
| `licenses` | list, get | `system/licenses` |
| `outposts` | list, get | `master/outposts` |
| `feature-flags` | list, get | `settings/features` |
| `ai-settings` | list, get | `ai/settings/features` |
| `auth-settings` | get, update | `system/settings/auth` (a single object: `get` takes no id) |
| `git-settings` | get, update | `system/settings/git-settings` (a single object: `get` takes no id) |

### Search-scoped (default group: `default_search`)

API path is relative to `/api/v1/m/{group}/search/`.

| Command | Operations | API path |
|---|---|---|
| `macros` | all | `macros` |
| `dataset-providers` | all | `dataset-providers` |
| `dashboard-categories` | all | `dashboard-categories` |
| `trust-policies` | list, get | `trust-policies` |
| `datatypes` | all | `datatypes` |
| `datasets` | all | `datasets` |
| `dashboards` | all | `dashboards` |
| `saved-searches` | all | `saved` |
| `usage-groups` | all | `usage-groups` |
| `notebook-templates` | all | `notebook-templates` |
| `dataset-provider-types` | list, get | `dataset-provider-types` |
| `dataset-rulesets` | all | `local_search/dataset-rulesets` |
| `datatype-rulesets` | all | `local_search/datatype-rulesets` |
| `local-search-engines` | all | `local_search/engines` |
| `local-search-sources` | all | `local_search/sources` |
| `federated-search-engines` | list, get, update | `federated_search/engines` |

### Alerting (in the search group, outside `/search/`; default group: `default_search`)

API path is relative to `/api/v1/m/{group}/`.

| Command | Operations | API path |
|---|---|---|
| `alert-monitors` | all | `alert/monitors` |
| `alert-silences` | all | `alert/silences` |
| `alert-history` | list, get | `alert/history` |

### Lake-scoped (use `--lake`; defaults to `default`, the single lake in a Cribl Cloud workspace)

API path is relative to `/api/v1/products/lake/lakes/{lake}/`.

| Command | Operations | API path |
|---|---|---|
| `lake-datasets` | all | `datasets` |
| `storage-locations` | all | `storage-locations` |

<!-- /generated:factory-commands -->

### Lookup files

`lookups` has two extra subcommands for the file itself (the CRUD commands only
handle the lookup's metadata):

```bash
cribl lookups download <id> [-g <group>] [-o <file>]     # the file as stored; stdout without -o
cribl lookups upload <file> [--id <id>] -g <group>       # create, or replace the file if it exists
```

`upload` stages the file and attaches it to the lookup; commit and deploy
afterwards. Use `-g default_search` for Cribl Search lookups.

### Factory command options

```bash
cribl <resource> list [-g <group>] [--table]
cribl <resource> get <id> [-g <group>] [--table]
cribl <resource> create '<json>' [-g <group>]
cribl <resource> update <id> '<json>' [-g <group>]
cribl <resource> delete <id> [-g <group>]
```

Update operations perform a merge patch: they fetch the existing resource, strip server-computed fields, merge your JSON, and submit the result.
