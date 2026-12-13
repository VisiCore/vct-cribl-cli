# CLAUDE.md

## Quick Reference

- **Install:** `pip install -e ".[dev]"` (editable with dev deps)
- **Run:** `bin/cribl <command>` or `python -m cribl_cli <command>`
- **Test:** `pytest` (unit only) or `pytest -m integration` (needs `CRIBL_INTEGRATION_TEST=true` + live credentials)
- **Python:** 3.10+
- **Deps:** click, httpx, tabulate | Dev: pytest, responses, pytest-mock

## Architecture

Python CLI built with Click. Two kinds of commands:

1. **Hand-written (30):** `cribl_cli/commands/*.py` — complex operations
   (workers, groups export/import, routes, search, edge, health report,
   ingest dashboard, billing, finops, etc.)
2. **Factory-generated (76):** Declared in `commands/registry.py`, built by `commands/command_factory.py` — standard CRUD

Key modules:

- `cli.py` — Click group (`CriblCLI`), registers all commands, skips auth for
  `config` and `commands`; `hoist_global_options()` lets global options follow
  the subcommand
- `commands/catalog.py` — `cribl commands`: every command as data, with its `effect`
- `api/client.py` — httpx client with `AuthTransport` and `DryRunTransport`
- `api/endpoint_factory.py` — generic CRUD for four scope types (group/global/search/lake)
- `config/loader.py` — loads `~/.criblrc` JSON profiles; priority: CLI flags > env vars > profile
- `auth/oauth.py` — OAuth2 cloud auth (audience: `https://api.cribl.cloud`) + local auth
- `output/formatter.py` — JSON (default) or `--table` (tabulate)

## API Scopes

| Scope    | URL pattern                                         |
|----------|-----------------------------------------------------|
| `group`  | `/api/v1/m/{group}/{path}`                          |
| `global` | `/api/v1/{path}`                                    |
| `search` | `/api/v1/m/{group}/search/{path}`                   |
| `lake`   | `/api/v1/products/lake/lakes/{lakeId}/{path}`       |

## CLI Commands

Worker groups are listed and managed via `workers` (there is no `groups list`).
The `groups` command is separate: it exports and imports an entire worker group's
or edge fleet's config. Both are the same API object — a fleet is a group with
`isFleet: true`.

**Hand-written commands:** alerts, api, api-spec, apps, billing, commands,
config, destinations, edge, finops, groups, health, ingest, jobs, kms,
license-usage, logger, metrics, notebooks, overview, packs, pipelines, preview,
profiler, routes, search, sources, system, version, workers

**Key subcommands:**

- `apps list|get|check|install|upgrade|uninstall|backend-status|endpoints|invoke` —
  App Platform. `install`/`upgrade`/`check` accept a local `.tgz`/`.crbl` (staged via
  `PUT /apps` first), an `https://` URL, or `git+<repo>`. `invoke <app> <endpoint>` calls
  `/api/v1/a/{app}/endpoints/{name}`. Apps are global (no `-g`).
- `workers list` — list every group, fleets included (`--type stream|edge|search|outpost` narrows it); `workers nodes` — list Stream worker nodes (supports `-g`; `--all` adds Edge nodes)
- `edge nodes` — list individual edge nodes (supports `-f` fleet filter)
- `groups export <group>` — pull all config for one worker group or edge fleet
  (JSON to stdout, or `--out-dir` for one file per resource type); `groups import
  <group>` — push it back (see Safety Rules)
- `notebooks acl <id>` — list a notebook's explicit member + team sharing grants;
  `notebooks share <id> <principal> [--team] [--permission maintainer|read]` —
  grant access; `notebooks unshare <id> <principal> [--team]` — revoke it.
  Members are internal ids (`auth0|…`, not emails); teams use `--team`. Empty ACLs
  mean no explicit grants — access is then via product roles (Search Admins inherit
  Maintainer on every notebook), which `acl` does not list.

**Factory-generated commands (standard CRUD):** ai-settings, alert-history,
alert-monitors, alert-silences, appscope, auth-settings, banners, certificates,
collector-types, collectors, conditions, credentials, dashboard-categories,
dashboards, dataset-provider-types, dataset-providers, dataset-rulesets,
datasets, datatype-rulesets, datatypes, db-connections, dsd-connections,
encryption-keys, event-breakers, executors, feature-flags,
federated-search-engines, functions, git-settings, global-vars, grok,
hmac-functions, iometrics, lake-datasets, lakehouse-config-profiles,
lakehouse-dataset-access, lakehouse-monitors, lakehouse-shared-configs,
licenses, local-search-engines, local-search-sources, lookups, macros,
mcp-servers, mdt-devices, messages, notebook-templates, notification-targets,
notifications, outposts, parquet-schemas, parsers, policies, private-keys,
processes, profiler-captures, projects, protobuf-libs, provisioning-tokens,
regex, roles, samples, saved-searches, schemas, scripts, sds-rules,
sds-rulesets, secret-folders, secret-stores, secrets, storage-locations,
subscriptions, teams, trust-policies, usage-groups, users

## Safety Rules

- **Never replace the route table wholesale from `routes`.** `routes create`
  fetches existing routes, inserts before the catch-all, then updates. The one
  deliberate exception is `groups import --with-routes` — a high-risk, explicit
  opt-in that replaces the whole table via `replace_route_table()`.
- **Always confirm before deploying.** `version deploy` and `workers deploy` push
  config to live workers and require `--yes`; so do `system restart|reload|upgrade`,
  `workers rm` (it takes a node out of its group) and `apps uninstall` (it deletes
  the app's KV store data). None of them prompts: without `--yes` they exit 1.
- **Writes need an explicit group.** `resolve_group(..., write=True)` refuses to
  guess when more than one group exists; reads still default to the first group.
- **`groups import` is staged, never deployed.** It upserts config but never
  auto-commits or deploys; routes are skipped unless `--with-routes`, and
  `--deploy` requires `--yes`. If any item fails, nothing is committed or
  deployed and the exit code is 1. An empty/malformed `routes` payload is
  refused rather than replacing the table with nothing. Review with
  `version status`/`diff` first.
- **`groups export` excludes secrets by default.** Secrets, certificates, and
  encryption keys are omitted unless `--include-sensitive` (credentials are
  workspace-wide, not part of a group); what was skipped or
  failed is always reported in the `_meta` block.
- Cloud OAuth audience is always `https://api.cribl.cloud`, not the org-specific URL.

## Conventions

- New CRUD resources go in `commands/registry.py` — only write a hand-written command file if the resource needs custom logic.
- Merge-on-update pattern: fetch existing object, strip server-only fields
  (`status`, `notifications`), deep-merge user updates (nested dicts are merged
  recursively, not replaced). Use `merge_update()` from `utils/validation.py` —
  never `{**existing, **updates}`.
- Route PATCHes send the fetched table back with only `routes` replaced, so
  table-level `groups` and `comments` survive.
- `--dry-run` sends reads (GET, and the read-only `POST /system/metrics/query`),
  then logs the first write to stderr and raises `DryRunAbort` (caught by error
  handler, exits 0).
- Commands that need the config read it with `config_from_context()` (honours
  `-p/--profile`), not a bare `load_config()`.
- Per-node fan-out (node metrics, log scans) goes through `map_concurrent()` in
  `utils/concurrency.py`; one failing or slow node must not block or abort the rest.
- Node metrics history is short (Stream workers keep ~10 minutes). Anything that
  reports over a time window must say what it actually covered — use
  `metrics_coverage()` (`covered_minutes`, `partial_window`).
- Byte sizes go through `utils/units.format_bytes` (binary: divides by 1024, labelled
  KiB/MiB/GiB/TiB). Don't write a private formatter or label 1024-based values KB/MB/GB.
- `--timeout` / `CRIBL_TIMEOUT` sets the per-request timeout (default 30s).
- Config tests mock the filesystem to avoid touching real `~/.criblrc`.
- `health check` lists unhealthy sources, destinations and scheduled collectors
  (`kind`) as a JSON list (`[]` when none; notes go to stderr) for one group
  (`-g`) or, by default, every group with connected nodes. What is unhealthy
  is decided by (a) the group's `health.inputs` / `health.outputs` metric over
  the last 5 minutes (`POST /system/metrics/query` filtered on `__worker_group`;
  the UI draws its icons and Critical/Warning counts from the same query with a
  2-minute window). When it flags anything in a group, (b) each connected
  node's own status right now is read as well
  (`/w/<node>/system/status/inputs|outputs?metrics=true`: one request with the
  per-process health, the error and the item's parts; not
  `/w/<node>/system/inputs|outputs`, which drops a failing process's error) and
  the worse of the two is reported; it also supplies `nodes_affected`,
  `processes_affected` (summed over the nodes that answered) and the `message`.
  A group the metric shows all green costs no node requests: `--by-node` asks
  every node regardless, about the group's own items and every pack's
  (`/w/<node>/p/<pack>/...`). When the metric has nothing for a group, its
  nodes are the only source and are asked the same (packs capped by
  `NODE_REQUEST_MAX` unless `--by-node`). Wherever the nodes are to settle it
  (no metric, or `--by-node`: `by_nodes`), what could not be asked (packs left
  out, a pack list that could not be read, a node or a pack that did not
  answer) makes the group `partial`, which is never healthy. Only a 404 whose
  body says `Unknown Pack` means the node does not have the pack
  (`_pack_missing`): noted, not a gap; any other 404 is unread. A node that
  times out or cannot be reached is not asked again in that run (`silent`), so
  a hung node costs one timeout, not one per pack; own items are asked before
  packs. A pack nothing flagged is asked about on the first node of each
  config version only (`_first_of_each_config`); the rest of that version are
  asked just where that node has an item or could not say (a node answers an
  empty pack with one nameless `Unknown` status, which is not an item). Pack
  item ids come from the nodes, so pack rows are re-matched after
  the nodes answer (`pack_rows`; ids may contain `:`); until then an unlisted
  item is as unhealthy as the worse of its row and its parts
  (`_metric_level`), so a Red `a:b` cannot hide behind a Green `a`. Nodes are
  keyed by id and shown by hostname, with the id added
  where hostnames repeat. Disconnected nodes are left out of the check and
  counted in `nodes_disconnected`. Items inside packs carry `pack`; a
  collector row carries the task error of its last scheduled run. A group
  with no connected nodes, nothing measured, or only partly checked is never
  reported healthy (`"healthy": null`). `--summary` adds per-group counts
  (own, `pack_*`, and `unlisted_*` for what only the metric knows, such as
  project subscriptions; they add up to the unhealthy rows);
  `--fail-on-unhealthy` exits 2 (unhealthy) or 3 (no or partial health data).
- All source/destination/collector health goes through `utils/io_health.py`
  (`check_groups`, `annotate_health`, `fetch_metric_health`): `health check`,
  `health report`, `overview` and `sources|destinations list|get` share it.
  **Never read `status.health` from `/m/{g}/system/inputs|outputs`.** The leader
  keys that status by item id across all groups, so groups that reuse an id
  (`in_syslog`, `http`, `test`) report each other's health, wrong in both
  directions; the single-item endpoint returns only the leader's own Green.
- **Never write a one-off HTTP script against the Cribl API.** If no dedicated
  command exists, find the endpoint with `cribl api-spec search <words>` (add
  `--missing` for ones without a command) and call it with `cribl api`:
  `cribl api GET /lib/jobs -g default`, `-d @body.json` or `-d @-` for a JSON
  body, `--upload FILE` for a binary body (lookup CSVs, `.crbl` packs), `-o FILE`
  to save a binary response, `-q k=v` (repeatable) for query parameters, and the
  global `--dry-run` to preview a write. Paths are written as in the API
  reference, relative to the API root; `-g` puts them under `/m/<group>/`.
- Lookup files: `lookups download <id> -g <group> [-o FILE]` returns the file as
  stored, and `lookups upload FILE -g <group> [--id ID]` creates the lookup or
  replaces its file (staged; commit and deploy afterwards). The generated
  `lookups create/update` only touch metadata.
- Metrics: use `metrics query` (server-side aggregation, about a second) for
  throughput and health numbers, and `metrics node NODE --summary` (same command
  as `edge metrics`) for one node's CPU, memory, disk and load. `metrics get`
  dumps the whole raw store (hundreds of MB) and ignores its filters on the
  leader — avoid it.
- Global options (`--fields`, `--dry-run`, `--verbose`, `--timeout`, `-p`, …) are
  accepted after the subcommand too (`cribl sources list -g default --fields
  id,type --dry-run`). A subcommand's own option of the same name wins:
  `search run --timeout`, `config set -p`, `workers add --dry-run`; between a
  group and that subcommand (`config -p x show`) it is ambiguous and refused.
  `hoist_global_options()` resolves the target command first (`_find_command`).
- `--fields` takes dotted paths into nested objects and lists
  (`--fields id,status.health`); the nesting is kept in the output.
- Every JSON argument goes through `parse_json()` (`utils/validation.py`), which
  accepts inline JSON, `@FILE` or `@-` (stdin). Parse it before the first
  request, so bad JSON fails without touching the API.
- A read without `-g` uses the first group and says so on stderr
  (`No -g given; using '<group>' …`). Pass `-g` rather than rely on it.
- **To find a command, run `cribl commands <word>...`** rather than reading the
  docs: it returns each match's usage, options, `effect` (`read`, `write`,
  `local`, `any`) and `confirm` (needs `--yes`). `cribl commands` alone is the
  index. A new command needs help text on itself and every option, and an
  effect: by its last word if that is in `_READ_VERBS`/`_WRITE_VERBS` in
  `commands/catalog.py`, otherwise an entry in `_EFFECTS`. `write` means it
  changes the deployment, with or without a request (`workers add|rm` start
  and stop a worker in Docker) and must honour the global `--dry-run`; `local`
  is for what the deployment cannot see (the profile file).
  `tests/unit/test_catalog.py` checks each label against the requests the
  command can reach.
- Commands with a report for people (`health report`, `health cpu`, `overview
  summary`, `ingest dashboard`, `finops summary`) print JSON by default and the
  report with `--text`; declare both with `json_default_options` from
  `output/formatter.py` and print JSON with `format_output()`.
- Command lists and counts in `README.md`, this file and `docs/commands.md` are
  generated: after adding or removing a command run `python
  scripts/update_docs.py`. `tests/unit/test_docs.py` fails while they are stale,
  and when a documented `cribl ...` example names a command or option that does
  not exist.
- `--yes` is not needed under `--dry-run`; use `require_yes()` from
  `utils/confirm.py` for any new command that changes live systems.
- In `api-spec` output, `dedicated_command: false` means only that no
  purpose-built command wraps the endpoint; it is still callable with the `call`
  shown.
- `cribl_cli/data/api_paths.json` is the API reference in compact form (refresh
  with `scripts/update_api_paths.py` after a Cribl upgrade). `tests/unit/
  test_api_coverage.py` fails if a command calls a path that is not in it, so
  check new endpoints with `api-spec search` before adding them.
- Registry scopes: `group`, `global`, `search` (`/m/<g>/search/...`), `lake`, and
  `searchgroup` (alerting: in the search group but outside `/search/`). Set
  `transfer=False` on a group resource that is a catalog or runtime state so
  `groups export` skips it.
- When a number must match the UI, use the endpoint the UI calls (check its
  network requests). Known ones: `POST /system/metrics/query` on
  `health.inputs|outputs` for source/destination health, `/m/{g}/lib/jobs` for
  configured collectors (`/collectors` lists only the collector types),
  `/system/settings/auth|git-settings` for those settings.
- `health report` aggregates nodes, capacity alerts, versions, unhealthy IO
  (the same check as `health check`, collectors included), config status and
  error logs into a single command. Supports `--text`, `--skip-errors`, and `-g`
  group filter. `io_summary` carries each group's counts (own, `pack_*`,
  `unlisted_*`: they add up to its unhealthy items) and `healthy` (None: no health
  data, or the group could not be read and has `error`); the count is
  `summary.groups_health_unknown` (a group whose nodes are all disconnected
  counts). `degraded`/`degraded_reasons` say when part of the report is unknown;
  leader, license and node-memory read failures are `fetch_error` rows in
  `errors`, also under `--skip-errors`. `config_status` lists each group
  that has uncommitted changes (conflicted files included), a newest
  commit that is not the version it deploys (`not_deployed`, with
  `commits_not_deployed` when countable: the group's `configVersion` against
  `GET /m/{g}/version`, newest first; the UI's Deploy badge; a group never
  deployed counts), or connected nodes running another config
  (`nodes_out_of_sync`: the node's `info.cribl.config.version`). Uncommitted
  changes are checked on every group (config lives on the leader); the other
  two only on a worker group or fleet with nodes, since an idle group is
  routinely commits behind (`not_deployed` None, no error, commit log not
  read). The three are
  read independently; a part that cannot be read is None with the reason in
  `errors`, never 0. Commits are matched by prefix (`_same_commit`: they come
  in short and long forms); a node matches its group only if the uncommitted
  suffix (`<commit>-<hash>`) agrees too, also by prefix (`_same_config`).
  `summary.groups_config_unknown` counts the groups with `errors`.
- `ingest dashboard` shows daily ingest totals (events/bytes in/out) by source (Stream, Edge, Search). Supports `--text`, `--table`, and `--hours`.
- `ingest query` runs a raw metric query — accepts a JSON payload as argument.
- `dashboards/` contains Cribl Search dashboard definitions for Daily Ingest (overview, by source, by route). Deploy with `cribl dashboards create "$(cat dashboards/<file>.json)"`.
- `groups export`/`groups import` move a whole group's config; the resource list
  is derived from `commands/registry.py` group-scoped entries plus the
  hand-written sources/destinations/pipelines/packs/routes, so it never drifts.
  Export drops Cribl-shipped built-ins (`lib == "cribl"` or `destroyable` false)
  and pack-owned items (`id` prefixed `pack:`) — they list but 4xx/5xx on import,
  so only user-authored config is kept; the count is reported in `_meta.skipped.builtin`.
- When running CLI commands to read data, use default JSON output (no `--table`).
  JSON is structured and easier to parse. Only use `--table` if the user
  explicitly asks for it.
