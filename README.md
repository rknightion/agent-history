# agent-history - coding-agent transcript catalogue for PostgreSQL and ParadeDB

[![CI](https://github.com/rknightion/agent-history/actions/workflows/ci.yml/badge.svg)](https://github.com/rknightion/agent-history/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/rknightion/agent-history)](https://github.com/rknightion/agent-history/releases)
[![Container](https://img.shields.io/badge/ghcr.io-agent--history-003f40)](https://github.com/rknightion/agent-history/pkgs/container/agent-history)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/rknightion/agent-history/badge)](https://scorecard.dev/viewer/?uri=github.com/rknightion/agent-history)
[![Licence: MIT](https://img.shields.io/github/license/rknightion/agent-history)](LICENSE)

agent-history is a self-hosted search and analytics catalogue for coding-agent transcripts. It
indexes sessions in PostgreSQL with ParadeDB for BM25 full-text search, optional hybrid vector
search and SQL. Trace tool calls and git activity, see where model calls went, export OpenTelemetry
metrics, or let agents query their past sessions through a read-only MCP server.

**The catalogue stores transcripts unredacted.** Tool input and output, system prompts and any
secrets captured in those transcripts go into the database. Read [Privacy and redaction](docs/privacy.md)
and the [catalogue contract](CONTRACT.md) before indexing real sessions.

[Get started](#quick-start) · [Search and SQL](docs/search-and-sql.md) · [MCP server setup](docs/mcp.md)
· [Full documentation](https://m7kni.io/agent-history/)

It parses session files written by Claude Code (`~/.claude/projects`), the Codex CLI
(`~/.codex/sessions`), the pi coding agent (`~/.pi/agent/sessions`, including pi-subagents
children), OpenCode (`opencode-` spool files) and Antigravity (`antigravity-` raw captures), and
loads them into one schema:

- sessions, turns, prompts, replies, reasoning, sub-agent briefs and reports, compaction summaries;
- every tool call with its full input and output, every model call with its token counts;
- sub-agent spawns linked to the child sessions they started, loops and lanes, git commits and
  pushes seen in tool output, file touches, errors classified by kind;
- BM25 full-text search over the text surface and the tool I/O (ParadeDB `pg_search`), with
  optional vector search if you configure an embeddings endpoint;
- an efficiency classifier: every model call attributed to what triggered it (a prompt, a tool
  result, a status look, a wait that timed out, an injected event), so a root that polls shows up;
- a read-only MCP server so an agent can query its own history;
- OpenTelemetry OTLP metrics, logs and traces, with Grafana dashboards and Grafana-managed alert
  rules in this repository.

## Architecture

```mermaid
flowchart LR
    subgraph Sources["Read-only sources"]
        T["Agent transcripts (Claude Code, Codex, pi, OpenCode, Antigravity)"]
        G["Local git checkouts and loop metadata"]
    end

    subgraph Workers["Periodic workers"]
        I["indexer (incremental parse and load)"]
        E["embedder and enricher (optional)"]
        C["collect (git and loop metadata)"]
    end

    DB[("ParadeDB / PostgreSQL (ah schema, BM25, pg_ivm)")]

    subgraph Consumers["Read-only consumers and telemetry"]
        CLI["agent-history CLI"]
        MCP["Read-only MCP server (ah_reader)"]
        OTEL["OTLP metrics, logs and traces (Grafana dashboards and alerts)"]
    end

    T --> I
    T -. "optional chunks and summaries" .-> E
    G --> C
    I --> DB
    E --> DB
    C --> DB
    DB --> CLI
    DB --> MCP
    I -. "OTLP export" .-> OTEL
```

## Quick start

Needs Docker with Compose. The template builds the application image and keeps ParadeDB on the
internal Compose network, with **no host database port** and no other published port. Metrics,
traces and logs leave only over OTLP, when you configure an endpoint (see [Metrics](#metrics)).

Copy `.env.example` to `.env` and fill every required value: `POSTGRES_PASSWORD`,
`AH_WRITER_PASSWORD`, `AH_READER_PASSWORD`, `AGENT_HISTORY_DSN`, `AGENT_HISTORY_READER_DSN`,
`TRANSCRIPTS_ROOT` and `AGENT_HISTORY_CONFIG_FILE`. Use long random passwords. The DSNs use the
Compose service `db`, port `5432`, database `agent_history` and the corresponding writer/reader
passwords (URL-encode passwords when necessary). The two mount variables must name an existing
absolute directory and a readable TOML file on the host. Keep `.env` private and out of version
control.

Prepare a transcript tree with agent homes below it, for example `claude/`, `codex/` and `pi/`.
The directory is mounted read-only as `/transcripts`. Create the config file named by
`AGENT_HISTORY_CONFIG_FILE` with container paths, not host paths:

```toml
[sources]
claude-local = "/transcripts/claude"
codex-local = "/transcripts/codex"
pi-local = "/transcripts/pi"

[embedding]
enabled = false

[exporter]
state_dir = "/state"
```

Bootstrap the catalogue before starting the periodic workers:

```sh
docker compose config --quiet              # validate required environment and mounts
docker compose up -d db
docker compose run --build --rm indexer init
docker compose run --rm indexer index      # configured read-only /transcripts sources
docker compose run --rm indexer bm25-search "flaky test"
docker compose run --rm indexer efficiency
docker compose up -d indexer
```

`index` is incremental: it remembers how far it read each file and only parses new bytes. The
indexer repeats every 60 seconds by default, and BM25 indexes are created after the first load.
When replaying retained pi sessions, it updates tool exit outcomes without clearing previously
indexed model service tiers. A result with no recorded outcome evidence stays unknown rather than
being marked successful.
Embeddings are off by default; do not start the embedder (`--profile embed`) unless you have explicitly configured and
approved an embeddings endpoint. This is a local deployment template, not evidence of a live
cutover or successful deployment.

For a database outside this Compose setup, install and preload `pg_ivm` before migration 063
to enable incremental performance rollups. Append it to `shared_preload_libraries` or
`session_preload_libraries` and restart PostgreSQL. With pg_ivm 1.13, recreate incremental
materialised views after a logical restore or `pg_upgrade`. See the
[pg_ivm 1.13 setup and restore notes](https://github.com/sraoss/pg_ivm/blob/v1.13/README.md#configuration).

## Configuration

Optional, in `~/.config/agent-history/config.toml` (or `$AGENT_HISTORY_CONFIG`); see
[config.example.toml](config.example.toml). The parts that matter most:

- **sources**: which agent homes to read, as `namespace = "directory"`. The namespace prefix
  (`claude-`, `codex-`, `pi-`, `opencode-`, `antigravity-`) picks the parser. Several homes of one agent are
  several namespaces. An `opencode-` home is a spool with `projects/<dir>/<session>.v2.jsonl` (the native
  export) and `<session>.hooks.jsonl` (the plugin); an older Claude-shaped `<session>.jsonl` there is parsed
  only until the session's native export appears (CONTRACT.md, "OpenCode native transcripts").
- **contexts**: named search scopes, each a set of namespaces. They filter search results, but are
  not an access-control boundary: a database reader can query every row through `sql` or another
  context. For real separation, use separate databases; reader roles on the same tables do not
  isolate rows without row-level security, which this package does not implement.
- **identities** and **git**: your email addresses and the local checkouts whose history
  `agent-history collect-git` ingests, so `why <sha>` can join a commit to the session that made it.
  Migration 021 removes the legacy owner alias; move all catalogue readers and writers to `author_is_owner` before deploying it.
- **embedding**: off by default. When enabled, the indexer sends chunks of `human_prompt`,
  `queued_prompt`, `assistant_text`, `subagent_brief`, `subagent_report` and `compaction_summary`
  messages, session-summary title/objective/narrative text, and failed tool-call/tool-op error
  excerpts to the configured embeddings endpoint. Each input includes a header with its class/type
  and a cwd basename (or namespace when absent; summaries use the project basename). Pattern-matched
  secret-shaped spans are replaced with `[REDACTED]`; other sensitive text is not scrubbed.

## MCP server

The stock application image does not install the optional `mcp` dependency. Only if you build
an image with that extra installed can you use `docker compose run --rm -T indexer mcp` as the
stdio command from the project directory with the internal reader DSN. For a separately
managed database, install the CLI with `uv tool install '.[mcp]'` and register
`agent-history mcp` with `AGENT_HISTORY_READER_DSN` pointing at that database. The template does
not publish a database port for a host CLI. Tools: `search`, `find_sessions`, `session`, `why`, `touched`, `loops`, `active_sessions`,
`infra_actions`, `efficiency`, `search_summaries`, `task`, `sql` and `schema`.

Registering this server gives the connected agent read access to every database row, including every
stored tool output and any secrets captured in transcripts. The connected model provider may receive
that content when the agent puts returned tool results into its context. Contexts do not limit the
`sql` tool. With embeddings enabled, hybrid `search` sends the raw query (up to 12,000 characters,
without redaction) to the configured embeddings endpoint; `mode="bm25"` does not send a query there.

The server refuses superusers, schema or table owners, roles with write privileges on the
catalogue, roles with membership in PostgreSQL's `pg_execute_server_program`,
`pg_write_server_files` or `pg_read_server_files` roles, and roles without
`default_transaction_read_only = on`. Use the `ah_reader` role the compose file creates
(`src/agent_history/sql/roles.sql`). The `sql`
tool runs one statement per call in a read-only transaction with a 30 second timeout; the server
rejects a second statement.

## The efficiency classifier

`agent-history efficiency` (and `ah.efficiency()` / `ah.efficiency_calls()` in SQL) attribute every
model call to the event that last changed the agent's state before it: `user`, `model`, `work`,
`status`, `wait`, `event`, `noop`, `orchestrate` or `agent_msg` (definitions in
`src/agent_history/sql/efficiency.sql`). A root whose calls are mostly `wait` and `status` is
polling instead of waiting on events. It classifies Claude Code, Codex and pi. Exact per-call
ordering needs result offsets and Claude record origins populated by a rebuild; older catalogue rows
without them cannot establish the same-millisecond ordering. A rebuild cannot recover transcripts
that have already been deleted (see CONTRACT.md). Optional `[cold_sources]` preserves cold-only history on rebuild; run `agent-history rebuild-check` for read-only tier counts and refusal decisions before rebuilding. `agent-history reclassify-prompts` (with `--dry-run` first) re-applies the current prompt classifier to historical sessions without a rebuild (see CONTRACT.md).

Automation sessions can be marked: list the opening phrases your scheduled jobs use in
`[classification] automation_prefixes` (see `config.example.toml`). A prompt that starts with one gets
`prompt_origin = 'automation'`, is not counted as owner text, and a root session it opens gets
`ah.session.launch_kind = 'automation'`, inherited by its sub-agents. `agent-history search` and
`agent-history resume` take `--automation include|exclude|only` (the MCP `search` and `find_sessions` tools
take `automation`); the default keeps every session. Run `reclassify-prompts` after changing the list.

The package ships the catalogue, search, classifier and application container. The Compose
template is for local deployment.

## Loop recognition and lifecycle

Inline root launches recognise both historical report targets and v3 closeout targets. A v3
launch uses `codex/closeout-<name>-loop<N>.md`, its sibling charter and an explicit charter digest;
it needs no date cutover or `Contract` declaration. Existing report tokens keep precedence,
including ambiguous-target rejection. Recognition is pure for inline text, not a lookup of files
on the indexer's machine. The compatibility columns remain `report_path`, `goal_path` and
`goal_sha256`, meaning closeout path, charter path and charter digest for `mode = 'v3'`.

Qualified closeout evidence can finish a v3 run, and its collected Landed and Parked task counts
then supply that run's `tasks_landed`, `tasks_done` and `parks_total` ahead of every other
count source ([count precedence](docs/loop-counts.md)). Retained state has two strictly validated body
dialects, both still wire version 1; the pi charter/first-wave dialect does not invent zero
outcomes when events are absent. Observed Git Task trailers provide an independent v3 landed-task
fallback, not proof of complete charter coverage. `WAITING` and `PAUSED` root lines can project
`waiting` and `paused` with nullable `waiting_until`; expiry or new root activity restores the
ordinary lifecycle, and terminal evidence wins. These are observations, not process liveness.

The live phase projection and the paid loop summariser (`loop_live`) are removed. Their `ah.loops`
columns, phase history and paid tables stay as history, and nothing writes them any more. A
leftover `[loop_live]` table in the configuration file is ignored. See [CONTRACT.md](CONTRACT.md)
for what the retained values mean.

### Live loop tasks for a narrow consumer

`ah.live_loop_tasks('owner/repo')` returns a JSON document listing that repository's running,
waiting and paused loops, each with its number, launch time, status, `waiting_until`, the count of
lanes whose return is not yet recorded and the tasks those lanes are on. A lane's task comes only
from the header on the first line of the root's brief; a brief without it is a live lane with no
task. The document carries nothing else from the catalogue. The header format, linking and
per-harness limits are in [CONTRACT.md](CONTRACT.md).

The function runs with its owner's rights, so a role that can execute it needs no table access,
and it answers a narrow role only for the repositories that role is scoped to. To give a build job
such a role on an existing catalogue, let the indexer apply migration 043 (any `agent-history index`
or `init` does), then as a superuser:

```sh
psql -X -v ON_ERROR_STOP=1 -d agent_history -v repo=owner/repo -f src/agent_history/sql/live_loop_tasks_role.sql
psql -X -d agent_history -c '\password ah_loop_tasks'
```

Run the first command again with another `-v repo` to add a repository; without `-v repo` it adds
none. The migration also grants EXECUTE to the role if it already exists. The script refuses to
finish if the role could read any `ah` relation. Connect as `ah_loop_tasks` and run
`SELECT ah.live_loop_tasks('owner/repo')`; another repository is refused with SQLSTATE 42501 and
anything else in `ah` is refused. `agent-history loops --live --repo owner/repo` prints the same
document with `--format json`, or one line per loop and task otherwise.

`ah.live_loop_detail('owner/repo')` (migration 044) returns a richer document for the same role
and scope: per open loop, lane counts, the charter's first-wave tasks and every other task the
loop's lanes name, each with a state (`landed`, `running`, `blocked`, `returned` or `planned`),
the 20 newest lane events and the 10 newest commits that land one of the loop's tasks. Re-run the
role script once after migration 044 if the role predates it and the migration did not grant it.
The exact shape is in [CONTRACT.md](CONTRACT.md).

## Metrics

The container image runs two periodic processes from the same image: `index --every 60` indexes the
configured sources and `embed --every 60` (`--profile embed`) processes pending chunks. A third,
`enrich --every 300` (`--profile enrich`), writes summaries and tags once `[enrich]` is enabled. Set the three database
passwords, writer and reader DSNs, `TRANSCRIPTS_ROOT` and `AGENT_HISTORY_CONFIG_FILE` in your
environment before running `docker compose -f compose.yml up --build`. Never store passwords in the
compose file.

Metrics are OTLP only; nothing serves `/metrics`. The periodic indexer also hosts the metric
collectors, on their own thread and at their own cadence (`[exporter] refresh_interval`, 15 seconds
by default): a slow or failing index pass never stops metrics, and a failing collector never fails an
index pass. Collection runs only when the optional `otel` extra is installed and
`OTEL_EXPORTER_OTLP_ENDPOINT` (or the metrics-specific endpoint) is set; otherwise nothing is
collected and no collector state is written. A one-shot `index` never collects. If collection cannot
start, the indexer keeps indexing, prints `metric collection disabled (config)` and emits a
`telemetry.configuration.invalid` OTLP log; the `agent-history-metrics-stale` alert rule catches a
collection that is absent or no longer completes runs.

The catalogue collector runs its cheap sections (refresh, dirty sessions, row estimates) on every
refresh, but the table-scanning ones (sources, lag, parse issues, links, embedding counts and loop
health) recompute only when a table they read has changed. Change is detected from each table's file
node and its insert, update and delete counters in the database statistics, read before the section
queries run. An unchanged section republishes its last values after a zero-row probe of every table
it reads, so a lost permission or a held exclusive lock still fails it. A changed section recomputes
at most once every 60 seconds, and any section recomputes after 15 minutes regardless. Values can
therefore lag a committed change by up to a minute or so (statistics flush delay plus the 60-second
floor), and by 15 minutes at worst for a change the statistics never reflect; the cadence of the published samples is
unchanged.

Each periodic iteration prints one line: `<command> succeeded`, or `<command> failed (<category>);
retrying`, where the category is fixed (`config: <key>` names the config key at fault, e.g.
`config: dsn_file`, never its value or path; then `database`, `io`, `provider`, `status` or `error`).
A pass that refuses to run ends the worker instead, with `<command> stopped (message withheld; run
one pass without --every to see it)`.
An index pass that could not read its optional `[litellm]` usage source still succeeds and prints
`index succeeded (usage unknown: litellm.<stage>)`.

The `[exporter]` table keeps its historical name and configures this collection; its `listen` key
is accepted and ignored. Set `state_dir = "/state"`: the state volume preserves the collectors'
counter offsets and efficiency state through restarts, and must be writable by the indexer. Set
`[exporter] collectors = ["archive", "catalogue", "self"]` explicitly when using only these
three collectors. The default collector set also includes `efficiency`, which **reads transcript
contents** from the configured sources to classify model calls. Archive collection reads file
metadata and receipts, and catalogue collection reads database aggregates; those two collectors
do not read transcript content. Archive roots (`hot`, `cold`, `incoming`, `conflicts`) are optional
and must be mounted read-only if set.

The indexer publishes every `agent_history_*`, `agent_sessions_*` and `agent_efficiency_*` family
through the OpenTelemetry meter as service `agent-history-index`, as the mapping in
`docs/otel-design.md` describes. Use `OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE=CUMULATIVE` or
leave it unset; any other value switches metric publication off. A label value outside its producer's
vocabulary is refused, never rewritten. Each collection also renders the same samples as Prometheus
text in process, which the tests use as the proof format: `just otlp-parity` runs one synthetic
collection, decodes the real OTLP request and compares every mapped family against that text.

A backend may translate names. Grafana Cloud maps `service.name` to the `job` label and appends a
unit suffix to some names: a gauge with unit `1` gains `_ratio` (`agent_history_run_success_ratio`),
`agent_efficiency_wait_timeout_ms_total` becomes `agent_efficiency_wait_timeout_ms_milliseconds_total`,
and the legacy histogram components gain `_total` (`agent_efficiency_lane_seconds_bucket_total`).
The alert rules in `alerts/grafana-managed/` select those stored names.

Non-string pi model values are treated as missing: the model remains unknown unless a valid string was previously recorded.
At the public exposition boundary, `model` label values are restricted to an explicit literal
allowlist of public model identifiers. Unlisted values become `other`, and empty values become
`unknown`; persisted historical collector series pass through the same boundary. Counters are
reset-adjusted durably by original source identity before privacy-mapped labelsets are summed.
Histogram buckets, sums and counts follow the same policy. Original pre-privacy counter offsets
are retained, and temporarily absent sources keep their already-counted contribution, so restarts
and source disappearance/reappearance do not reset or double-count the public total.
Loop offsets are removed only on an explicit successful collector retirement after the retention window; a falling raw is a reset except when the previous non-integer raw exactly equals the current raw rendered to 12 significant digits (the legacy rounding alias, which cannot distinguish a genuine reset to that same alias).
Standalone archive namespace values become `<agent>-standalone`, and their machine values become
`other`; counts and byte totals are summed, and modification-time extrema are retained. Metric
family names, help, types and label keys do not change. An optional private `[metrics_labels]`
table can trust exact `machines` and `models` values for verbatim exposition (see
`config.example.toml`). Absent, empty or malformed tables grant no extra trust. This section is
loaded by the shared CLI/MCP loader; it does not relax other config validation. Configured archive
namespaces emit zero file/byte series for empty hot and cold tiers.

Efficiency counters read Claude session transcripts and their direct subagents, Claude workflow
agent transcripts (`subagents/workflows/*/agent-*.jsonl`), Codex `sessions/` and pi sessions.
Workflow journals and Codex `archived_sessions/` copies are never counted. Set
`[efficiency] workflow_transcripts = false` to leave workflow agents out, for example to compare
with a collector that never read them; turning it back on adds their calls from that point.

Each collection parses transcripts for at most 20 seconds, smallest remaining work first; lines
left unread keep their offset and are parsed by the next collection, so a long first parse delays
counts rather than metric freshness. A complete record the parser cannot read is skipped and
counted in `agent_efficiency_malformed_records_total` (`agent`, `namespace`; zero until one is
seen, no record content), stored under that same name.

Self-health keeps `storage`, `archive`, `efficiency` and `loops` separate from worker `runs`.
`loops` times the optional catalogue loop-map fetch: a failed fetch sets its success to zero,
records duration and retains its last-success timestamp, without failing overall collection.

This is not general metadata sanitisation. Other operator-configured namespaces, loop names and
collector state can be sensitive. Local collector and counter state retain original source
identities, including transcript-derived model identifiers and paths; protect the trusted state
volume as well as the transcript mounts and database. Periodic index/embed logs
discard nested command stdout/stderr and use only fixed status/error categories, without raw
exception messages. `SystemExit` still exits rather than retrying, but its payload is replaced
with a numeric status; interrupts and other `BaseException` types still escape. A one-shot worker
command that fails with an unhandled exception also prints one line with the command, a fixed
category and the exception type, never the exception message. Configuration errors and ordinary
command output can still name keys and other details, so run and capture one-shot commands only in
a private environment.

## Documentation

| Document | Covers |
| --- | --- |
| [m7kni.io/agent-history](https://m7kni.io/agent-history/) | The published documentation: getting started, configuration, sources, MCP server, search and SQL, telemetry, operations, privacy |
| [CONTRACT.md](CONTRACT.md) | Unredacted storage policy, parser mappings, schema contracts, rebuild safety and loop lifecycle rules |
| [config.example.toml](config.example.toml) | Annotated configuration reference for sources, cold archives, contexts, git, enrichment and telemetry |
| [docs/catalogue-queries.md](docs/catalogue-queries.md) | Read-only SQL comparison queries for `ah_reader` connections |
| [docs/loop-counts.md](docs/loop-counts.md) | Task-count precedence across closeout, state and git surfaces |
| [docs/loop-health.md](docs/loop-health.md) | Completed-loop health gauge semantics and attribution |
| [docs/otel-design.md](docs/otel-design.md) | OpenTelemetry metric, log and trace design and OTLP mapping |
| [dashboards/](dashboards/) | Generated Grafana dashboards for the catalogue and session archive |
| [alerts/grafana-managed/](alerts/grafana-managed/) | Generated Grafana-managed alert rules and promtool fixtures |

## Development

```sh
just setup      # dev virtualenv and the leak-gate git hooks
just check      # format, lint, unit tests, leak gate
just ci         # check plus the database tests against a throwaway ParadeDB container
just pg-test 2/4  # one quarter of the database test files (CI runs the four shards in parallel)
```

Test fixtures are synthetic. Never add a real transcript to `tests/fixtures`.

### Isolated telemetry environment

The test suite never inherits OpenTelemetry settings from the shell that runs it. `tests/conftest.py`
removes every `OTEL_*` variable when pytest starts, so a shell that exports an OTLP endpoint, headers or a
service name cannot start exporters in a test process or in a subprocess a test spawns, and nothing can
export to an inherited destination. A test that covers telemetry sets its own variables with
`monkeypatch.setenv` (or builds an explicit subprocess environment) and points them at a loopback receiver
it starts itself, never at a real endpoint. `tests/test_hermetic_telemetry_env.py` pins this behaviour. Run
`just check` as usual from an instrumented shell; no variable needs unsetting first.

## Licence

MIT, see [LICENSE](LICENSE). ParadeDB is AGPL-3.0; this project talks to it over the network as a
separate service and neither includes nor links its code.

## Collector

`agent-history collect` and `agent-history-collect` run the metadata collector once. Use
`--dry-run` without a database, or `--rescan-days N` for an explicit wider git rescan. Configure
`[git].repos` as explicit checkout paths and `[identities].git_owners` as allowed `host/owner`
strings. Unlisted owners, forks and unknown fork status are skipped. The collector fetches the
remote default branch before reading git objects; it never edits the checkout or its tracker.
Independently of that classification, it collects `codex/charter-*-loop<N>.md` and
`codex/closeout-*-loop<N>.md` into the metadata-only `ah.loop_run_metadata` table: whole-file
hash, qualified closeout line 1, mtime and explicit checkout origin, never document bodies. A
qualified closeout also records two integers, the distinct task IDs or `#N` issue numbers opening a
list item or table row under its `## Landed` and `## Parked` headings (migration 041); titles and
those IDs are not stored.
A charter records the ordered task IDs opening the rows under its `## First wave` heading
(migration 044) and nothing else from its body.
Migration 038 adds this table and the narrow metadata grants for an existing `ah_ingest` role;
provision those grants separately when creating the role later. Exact state JSONL snapshots
continue to populate `ah.loop_state`. This does not copy charter or closeout bodies to a transcript
archive or NAS. See [the loop contract](CONTRACT.md#live-loop-lifecycle-ahloops) and
[count precedence](docs/loop-counts.md).

Legacy wave-notify receipt collection is retired globally, not merely disabled by default.
Existing `ah.loop_receipt` rows and historical read projections remain available; no upgrade
receipt scan is required. Git, task, feature, permission, journal and archive collectors retain
their separate existing behaviour. GitHub CI requires an authenticated `gh` CLI. A failed Actions request is reported against its
repository and does not create a CI observation or prevent collection of other repositories.

`[collector].homes` maps feature/permission-log home paths to namespace names. Feature locations
are the homes' skills, plugins and MCP configuration; permission logs are `logs/permission-denied.jsonl`
below each configured home. Optional keys are `machine`, `repo_contexts` (a `host/owner/name` or
`host/owner` to its context, the exact repository winning; without an entry each host writes its own
`default_context`, so hosts with different defaults overwrite each other's value),
`lock_file`. `journal_db` went with the retired journal-sync command and is now refused as an
unknown key. Machine defaults to the local machine name, with
`AGENT_HISTORY_MACHINE` as an override. There are no implicit repository or home scan roots.
The collector DSN comes from `--dsn` on `collect`, then `AGENT_HISTORY_INGEST_DSN`,
`AGENT_HISTORY_DSN` or the configured `dsn`. The legacy `AGENT_HISTORY_INGEST_ENV` PG-variable
file is also supported when no DSN is configured. Both hourly entry points require session and
current identity `ah_ingest`, without administrative privileges, schema/table ownership or
membership in owning roles. Provision it separately with only the metadata-table privileges
needed by the collector. This check does not apply to the separate writer/indexer `collect-git`
command, which uses the indexer's existing connection.

## Reader and MCP

The reader commands retain their arguments and aligned/CSV/JSON/expanded output via
`agent-history --format csv search QUERY --mode bm25 --since 7d`. `search` keeps the reader's
hybrid/BM25/vector meanings; the former indexer BM25 command is now `bm25-search`. Reader commands
use `AGENT_HISTORY_READER_DSN` or configured `reader_dsn`; a legacy PG-variable file may be
selected with `AGENT_HISTORY_ENV`. Install `psql` for reader commands. Context and repository
lookup come from the package configuration, with `AGENT_HISTORY_CONTEXT` and
`AGENT_HISTORY_NATIVE_CONTEXT` available to select search and native resume-home contexts.
When resolving a reader connection service, `connect_timeout` takes precedence from the explicit
DSN, then the service file, then `PGCONNECT_TIMEOUT`, then a five-second default. Explicit long
values and zero (unlimited) are preserved. The default bounds libpq's connection handshake per
host/address, not DNS resolution or the total time across multiple hosts. Resolution runs in a
child with an isolated environment; credentials use pipes, never command arguments, and failures
report a generic error without connection details.

Run `agent-history mcp` or `agent-history-mcp` after installing the `mcp` extra. The tool set
includes `search_summaries` and `task`, retains explicit `namespaces` overrides, and includes
`efficiency`. The existing plain-reader role checks and single-statement SQL guard remain in force.
Contexts are search scopes, not access-control boundaries. For compatibility, `session`, `why`,
`touched`, `loops` and `task` keep the reader's unscoped defaults; an explicit `context` on the
first four opts into context filtering. Without one, their response header starts with
`[context=all (unscoped)` (with `session` adding its row range and total), as it does for `sql` and `schema`. The optional legacy embedding adapters
read `AGENT_HISTORY_EMBED_ENV`; OpenAI/Cohere gateway routes require `EMBED_BASE_URL` alongside
`EMBED_PROVIDER`, `EMBED_MODEL` and `CF_AIG_TOKEN`. Workers AI also reads `CF_ACCOUNT_ID` and optional
`CF_AIG_GATEWAY_ID`. Otherwise query embedding uses `[embedding]` from the public config.

`agent-history loop <id>` prints one run's summary and lanes. The argument may instead be the
run's absolute closeout path; when several launches share that closeout (a relaunch), they are
shown together and the output says so. `agent-history loop <id or closeout path> --spend-by-role` prints only the closeout's `## Spend by role` table:
per role (the root first, then each lane role from `ah.lane.role`, `unknown` for none), sessions, model calls, tokens
(input, output, cache read, cache write) and list-price cost, with a total row. A token figure no call recorded
prints `-`, never 0; a role with an unpriced call is marked `(partial)` or `unpriced`.
`agent-history loop <id or closeout path> --usage` prints
a Markdown block for a root to paste into its closeout Notes: an `as of` UTC timestamp,
wall time, LLM calls, the list-price cost total, then the numbers a v4 closeout carries (harness
and version, landing mode, landed and parked tasks, root calls and root calls per landed task,
peak root context, compactions and how many the owner typed, root question-tool calls and the
hours they blocked, lane Bash timeouts), and tables of cost and calls by role (root, then each
lane role from `ah.lane.role`, `unattributed` for linked sessions without a lane) and model,
spend share by role, lane complete rate by role and denials by class. Scope follows
`ah.v_loop_summary` (root calls inside each launch window, linked sessions whole) and prices
follow `ah.v_session_cost`. A role with an unpriced call is marked `unpriced` or `(partial)` and
its share is of priced cost only. A number the catalogue does not record prints `unknown` or
`not recorded`, never 0: timeouts and denials are recorded for Claude sessions only, question
tools for Claude and Codex, and owner-typed compactions only where the compaction has a trigger.
Plugin and agent-docs versions are not recorded in the catalogue. When the closeout's run
directory (`codex/loop<N>/` beside `codex/closeout-<date>-loop<N>.md`) is on the machine running
the command and holds `landings.jsonl`, the block adds landings per hour, each landing's outcome
and slot time, and takes the landed count from the ledger's issues when every landed landing names
at least one issue (otherwise the closeout's count stands). A landing is its pull request within
the run, as the landing tool keys it; the ledger has no repository key, so two repositories' pull
requests with one number are not told apart. The file is read locally and never stored. Unpriced calls and heuristic-linked sessions are stated when non-zero. It prints
no prompt text or lane names. An unknown id or path exits non-zero with a one-line reason. The catalogue lags the transcripts by an indexer pass, hence the timestamp.

`agent-history --format json outcomes 12 13` reads the specified launch ids in the current context.
Use `--ns pi-lab` (repeatable) or `--all` to change scope. The JSON has three sections.

- `sessions` lists the launch root, linked relaunch roots in scope and lanes in their namespaces.
  It compares dispatch requests with model and effort on calls from launch up to the finish time
  (exclusive). An unfinished run stays open beyond the root's last event. The call groups preserve
  changes and gaps. A single value with gaps counts as `mixed`, all gaps as `unknown`. API errors,
  synthetic calls and pi subagent usage summaries are excluded. The reader interprets the latest raw
  return without rewriting stored history. A `candidate` still needs checks.
- `capacity` reads recorded `run-coordinator` snapshots. With runnable work below the effective
  ceiling, it measures seconds to the first observed root dispatch before the next snapshot.
  A missing dispatch or insufficient evidence leaves the delay null.
- `missing` counts lanes without each piece of evidence. A full commit SHA or SHA-256 patch digest
  must match a unique origin in the latest recorded `run-drive` outcomes for a pull request.
  Shared heads are marked. A review on a previous head has no current verdict. The count of CI
  runs matches the exact GitHub repository and head. Required check status, repairs and merge
  come from the recorded outcome. A CI run alone proves none of these.

The reader uses complete JSON results of attributable root shell calls. It leaves missing or
conflicting evidence unresolved and makes no network requests to the code host.

Private command add-ons can import `agent_history.reader.main(argv, register, dispatch)`.
`register(subparsers)` adds parsers; `dispatch(args)` returns an integer status when handled or
`None` for public dispatch. The public reader exposes `run`, `query`, `since_sql`, `namespaces`
and `context` for those add-ons.

## Session summaries and tag vocabulary

`ah.session_summary` and `ah.session_topic` hold one summary and a set of topic tags per session.
Rows written by the retired agentic-journal application are kept, marked `source = 'agentic-journal'`;
the `journal-sync` command that copied them is gone. The catalogue's own enricher writes
`source = 'catalogue'` rows into the same tables.

`agent-history enrich` (off unless `[enrich] enabled = true`; see config.example.toml) summarises
and tags settled root sessions, newest first: a streamed Responses call with a strict JSON schema for
the summary and OpenAI Decisions, one predicate per active topic, for the tags. It sends the packed
transcript to the configured endpoint with secret-shaped spans redacted, and stops for the UTC day at
`daily_budget_usd`, counted from list prices. `enrich --every 300` runs it periodically;
`enrich retag` (or `--topic SLUG`, or `--summaries`) queues work again. See
[CONTRACT.md](CONTRACT.md) for the queue, backoff and ledger.

Topic tags come from a controlled vocabulary in `ah.tag_vocab`, which the package does not ship.
`agent-history vocab load <file>` loads it from a JSON file of this shape:

```json
{"work_kind": [{"value": "build", "description": "Writing new code."}],
 "topics": [{"slug": "example-topic", "description": "What the topic covers.", "aliases": ["example"]}]}
```

An optional top-level `notes` string is ignored; any other key is refused. Each entry is upserted as
active, and a row the file no longer lists is deactivated, not deleted. Loading the same file again
changes nothing. `agent-history vocab version` prints the vocabulary version: the sha256 of the
active rows sorted by facet and slug, descriptions and aliases included. Both use the writer DSN.
A malformed file is refused with its position (`topics[3].slug`), never its text.

### Manual tags

You can tag a session yourself, beside the generated topics, for example to follow a project's cost
over time. Tags are lowercase letters, digits and `. _ : -`, up to 64 characters, so key-value tags
such as `project:example` work, and they need not be in the vocabulary:

```sh
agent-history tag add <session_uid> project:example --agent claude --by cc-mod
agent-history tag rm <session_uid> project:example
agent-history tag ls               # every tag with its session count
agent-history tag ls <session_uid> # one session's tags
```

A tag belongs to the root session: a sub-agent's uid tags its root. A sub-agent indexed before its
root tags the root uid it recorded, and is refused when it recorded none. A session the indexer has
not seen yet needs `--agent`; the tag links itself when the session is indexed and survives a rebuild.
The enricher never touches manual tags. `find_sessions(tag=...)` in the MCP server and
`agent-history resume --tag` match them outright, and Decisions topics at probability 0.9 or above;
the `session` timeline lists both with their source. `ah.v_session_tags` unions the two kinds and
`ah.v_manual_tag_cost_daily` gives each manual tag's root sessions and priced cost (sub-agents
included) per UTC day.

The `tag` commands write as a narrow role that can read sessions and change only the tag table. Once
the indexer has applied migration 077, create it as a superuser:

```sh
psql -X -v ON_ERROR_STOP=1 -d agent_history -f src/agent_history/sql/tagger_role.sql
psql -X -d agent_history -c '\password ah_tagger'
```

Then put its connection in `~/.config/agent-history/tagger.env` (or point `AGENT_HISTORY_TAGGER_ENV`
at another file) as PG variables, one per line: `PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER=ah_tagger`
and `PGPASSWORD`. `--dsn` overrides the file. Keep the file private.

## Synthetic fixture provenance

All parser fixtures are toy records, not captures of real sessions or private prompt content.
The pi records are generated by `tests/fixtures/pi/generate.py` (`just gen-fixtures`); the existing
Claude and Codex fixtures were assembled synthetically for parser contracts. Collector and
enrichment integration tests construct their own toy git repositories, vocabulary files and
disposable catalogue rows at runtime. Keep this provenance: do not replace them with actual transcripts or credentials.
