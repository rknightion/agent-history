---
description: Run, monitor, upgrade and rebuild an agent-history catalogue, manage its database roles and workers, and fix the errors you are most likely to see.
kind: guide
reader: operator
---

# Operations

This page covers day-to-day running of agent-history: the periodic workers, what they print, how to upgrade and rebuild, the optional collectors and embedding jobs, and the common errors.

## Periodic workers

The Compose template runs the workers from one image. Each runs one pass, sleeps, and repeats.

| Service | Command | Default interval | Starts |
| --- | --- | --- | --- |
| `indexer` | `index --every 60` | `INDEX_INTERVAL_SECONDS`, 60 seconds | With `docker compose up -d indexer`. It also hosts the metric collection. |
| `embedder` | `embed --every 60` | `EMBED_INTERVAL_SECONDS`, 60 seconds | With `docker compose --profile embed up -d embedder`. Needs `[embedding] enabled = true`. |
| `enricher` | `enrich --every 300` | `ENRICH_INTERVAL_SECONDS`, 300 seconds | With `docker compose --profile enrich up -d enricher`. Needs `[enrich] enabled = true`. |

The services run as user `10001` with a read-only root file system and a temporary `/tmp`. The transcripts and configuration are mounted read-only. The `state` volume at `/state` holds the collectors' state, and must be writable by the indexer.

Each pass prints one line to standard error: `agent-history: <command> succeeded`, or `agent-history: <command> failed (<category>); retrying`. The category is one of `config: <key>` (the config key at fault, never its value or path), `database`, `io`, `provider`, `status` or `error`. An index pass that could not read the optional [LiteLLM source](configuration.md#litellm-usage) still succeeds and prints `index succeeded (usage unknown: litellm.<stage>)`. The worker discards the nested output of each pass and never prints raw exception messages, because those can quote a connection string, a path or row text.

A pass that refuses to run, for example because the embedding model differs from the catalogue's, ends the worker with a non-zero status instead of a retry. It prints `agent-history: <command> stopped (message withheld; run one pass without --every to see it)`.

A periodic worker stops cleanly on SIGTERM or SIGINT. The pass in flight runs to its own commit or rollback, no new pass starts, and the worker exits with status 0. A stopped container stays stopped until you start it. The enricher has a five-minute grace period because a summary call can take minutes.

When another run holds the database lock, maintenance commands such as `init`, `postpass` and `create-indexes` print `another index run holds the lock; exiting` and leave the work to that run.

## Check health

`agent-history stats` prints row counts and catalogue metadata as JSON. For ongoing monitoring, export metrics and load the alert rules from [Telemetry and dashboards](telemetry.md). The alert `agent-history-index-stale` fires when no index pass has succeeded for 1800 seconds and that lasts 30 minutes, and `agent-history-metrics-stale` fires when the metric collection stops.

## Upgrade

The schema changes through numbered, additive migrations in `src/agent_history/sql/migrations/`. Each is applied once and recorded in `ah.meta`. A breaking change bumps `schema_version` and is rebuilt into a new schema rather than altered in place.

To upgrade:

1. Pull the new checkout or image and rebuild it: `docker compose build`.
2. Run `docker compose run --rm indexer init`. Any `index` or `init` run applies pending migrations. `init` prints `applied` or `unchanged`.
3. Restart the workers: `docker compose up -d` (add `--profile embed` or `--profile enrich` if you run those optional workers).

Include the relevant profiles when restarting optional workers after an upgrade. Without them, a worker that is stopped will not start with the default Compose services.

Migrations do not enrich historical rows on their own. When a release adds a field that the parsers now record, you must re-parse retained transcripts with a [rebuild](#rebuild-the-catalogue) before you rely on it for old sessions. The same is true for exact per-call efficiency ordering.

Check the [changelog](https://github.com/rknightion/agent-history/blob/main/CHANGELOG.md) for what each release changed.

## Roles

| Role | Created by | Can do |
| --- | --- | --- |
| `ah_writer` | `sql/roles.sql` | Owns schema `ah` and runs the indexer, embedder, enricher and `collect-git`. |
| `ah_reader` | `sql/roles.sql` | Reads every `ah` table. Every transaction is read-only and has a 60 second statement timeout. Used by the MCP server and reader commands. |
| `ah_tagger` | `sql/tagger_role.sql` | Reads sessions and writes only the manual tag table. See [Search and SQL](search-and-sql.md#tag-sessions). |
| `ah_loop_tasks` | `sql/live_loop_tasks_role.sql` | Calls `ah.live_loop_tasks('owner/repo')` and `ah.live_loop_detail('owner/repo')` for named repositories, with no direct table access. |
| `ah_ingest` | You provision it | Runs `agent-history collect` with only the metadata-table privileges the collector needs. |

The Compose template creates `ah_writer` and `ah_reader` on the first start of the database, from the passwords in `.env`. The other scripts are run as a superuser with `psql`, after `roles.sql`.

`ah.live_loop_tasks('owner/repo')` returns a JSON document of that repository's running, waiting and paused loops and their live tasks. To give a build job a role that can call it, let the indexer apply migration 043, then as a superuser run `psql -X -v ON_ERROR_STOP=1 -d agent_history -v repo=owner/repo -f src/agent_history/sql/live_loop_tasks_role.sql` and set a password for `ah_loop_tasks`. Run it again with another `-v repo` to add a repository. The script refuses to finish if the role could read any `ah` relation. `agent-history loops --live --repo owner/repo` prints the same document.

The task comes from the first line of a lane brief, for example `Lane: w1 · Task: #43 (Check the widget) · Tier: routine`. The ID can be a prefixed tracker ID, a bare issue number or an issue number prefixed with `#`, and is returned as written. The parenthesised title is optional; an omitted title is returned as an empty string. A present title must contain 1 to 500 characters. Escape titles when displaying them: they are untrusted brief text. A brief without a valid header still counts as a live lane but contributes no task. `ah.live_loop_detail` applies stricter validation to prefixed tracker IDs, as described in the [catalogue contract](https://github.com/rknightion/agent-history/blob/main/CONTRACT.md). Its task title is null when no brief names the task. Numbered IDs come only from brief headers, so they do not match the tracker IDs in charter, lane-return or commit-trailer evidence. Migration 090 applies this header parsing to both functions.

## Rebuild the catalogue

`agent-history rebuild` empties every derived table and re-indexes from the configured sources. Use it to apply a parser change to history, or to recover from a failed load.

!!! warning "A rebuild can lose history"
    A rebuild re-reads only what the agent homes still hold. If an agent has deleted old transcripts, as Claude Code does after its `cleanupPeriodDays` setting, the rebuild drops those sessions. Configure [cold sources](configuration.md#cold-sources) or keep your own copies first.

Before a rebuild:

1. Run `agent-history rebuild-check`. It prints per-namespace hot, cold and cold-only counts and the refusal decision as JSON, and exits with status 1 if any namespace would be refused.
2. Drain every consumer. Stop admitting new reads, let admitted reads finish, stop every process that reads the catalogue (including MCP servers and dashboards), and make sure none restarts automatically. A paged read that began before the rebuild can resume against the new catalogue after it. Existing requests carry no generation expectation, so the catalogue cannot detect that.
3. Run `agent-history rebuild`. It exits with status 1 if the rebuild recorded errors.

A rebuild keeps these tables: `ah.change_log`, `ah.refresh_log`, `ah.embedding` (the paid embedding cache), the collector tables, the enrichment tables, the manual tag table `session_manual_tag`, and `live_loop_tasks_scope`. The manual tags cannot be regenerated from transcripts.

While a rebuild is running or has failed, a marker is set in `ah.meta` (`rebuild_in_progress`). `ah.v_session_state` then returns no rows, and `ah.session_events` raises SQLSTATE `55000`. The marker has no expiry, and a failed load or finalisation leaves it set. Do not clear it by hand, and do not treat an incremental index or an index created later as proof that the load was complete. Correct the cause, keep the consumers stopped, and run a complete rebuild again. The marker clears only when the whole rebuild succeeds.

### Reclassify prompts

`agent-history reclassify-prompts` corrects stored prompt rows an older classifier left unsplit, and re-applies a changed [`automation_prefixes` list](configuration.md#prompt-classification), without a rebuild. It re-parses the affected sources from byte zero in one transaction under the writer lock, so readers see either the old rows or the new ones. Run it with `--dry-run` first to see counts only. It refuses while a rebuild is marked, while another run holds the lock, or when a required source is missing or changed. A second run finds nothing to do.

## Collectors

`agent-history collect-git` ingests the commit history of the configured [`git` repositories](configuration.md#owner-identities-and-git-history) into `ah.git_commit`, so that `why` can join a commit to a session. It uses the writer connection.

`agent-history collect` (also installed as `agent-history-collect`) is a separate one-shot collector for repository, CI, tracker, feature, permission and loop metadata. Both entry points run the collector once and are written to be run hourly.

- `--dry-run` collects without touching the database.
- `--rescan-days N` rescans N days of git history for every repository.
- It connects with the global `--dsn` of `agent-history collect`, then `AGENT_HISTORY_INGEST_DSN`, then `AGENT_HISTORY_DSN`, then `dsn` in the configuration file. The `AGENT_HISTORY_INGEST_ENV` file of PG variables is used when no connection string is configured.
- It requires both the session user and the current user to be `ah_ingest`, without administrative privileges, schema or table ownership or membership of an owning role.
- A lock file stops two runs overlapping; a second prints `{"ok": false, "error": "already_running"}`.
- It fetches each repository's remote default branch before reading git objects. It changes remote-tracking refs, never the working tree.
- GitHub repositories need an authenticated `gh` command-line client for the fork check, even when [CI polling is skipped](configuration.md#owner-identities-and-git-history). If the check fails, GitHub repositories are skipped. A failed Actions request is reported against its repository and does not stop the others.

Repository fetch and CI queries share a pool of at most six workers. Database writes and repository results remain in discovery order. The JSON summary includes `step_s` totals for `fetch`, `git_log`, `ci_query`, `backlog` and `off_branch`, in seconds rounded to three decimal places. Concurrent step totals can exceed the run's elapsed `duration_s`.

The collector stores git subjects, file paths, repository slugs and workflow names verbatim, and a few counts from loop closeout files. See [Privacy and redaction](privacy.md).

## Embeddings and enrichment jobs

Both jobs send transcript text to an external endpoint. Check [Privacy and redaction](privacy.md) before you enable either.

| Command | Purpose |
| --- | --- |
| `embed` | Embed new message chunks. `--cap` is the token cap for a run (default 3000000, 0 for none), `--daily-cap` is the cap per UTC day (default 30000000, 0 for none) and `--every` repeats. |
| `embed-gc` | Delete orphan `ah.embedding` rows. `--dry-run` reports without deleting, and `--max-rows` bounds the run (default 50000). |
| `create-vector-index` | Build the HNSW index on `ah.embedding`, after a backfill. |
| `enrich` | Summarise and tag settled root sessions, newest first. `--limit` (default 200), `--session UID`, `--once` and `--every`. |
| `enrich retag` | Mark tags stale so the normal queue redoes them. `--topic SLUG` limits it to one topic and `--summaries` marks every summary stale instead. |

The enricher stops for the UTC day at `daily_budget_usd`. Each embedding failure is reported with a bounded reason in `agent_history_embed_last_failure_reason`: `auth`, `billing_quota`, `rate_limit`, `route`, `provider_error`, `network` or `other`.

The embedding cache in `ah.embedding` is keyed by model and input hash, and survives a rebuild.

## Other jobs

| Command | Purpose |
| --- | --- |
| `seed-pricing` | Run the optional list-price seed, or `--file FILE.sql`, such as `ah.price_adjustment` rows. |
| `create-indexes` | Create the BM25 indexes. `index` does this after the first load. |
| `postpass` | Run link resolution, rollups and loop tagging for dirty sessions. |
| `litellm-usage --days N` | Fill unknown proxied usage from LiteLLM spend logs (default 90 days). |
| `backfill-pi-lane-usage` | Restore missing pi lane summary identity for one indexed session. It needs `--namespace` and `--session`, and takes `--dry-run`. |

Run `agent-history seed-pricing` after upgrading if you use the optional list prices and want the current seed's models, including `gpt-6.2-sol-fast`, `gpt-6.2-astra-fast`, `deepseek-flash`, `deepseek-v4p1-flash-1214`, `deepseek-v4p1-flash-1214-ultrafast`, `gemini-helium-high`, `gemini-helium-medium`, `gemini-helium-tiered-xhigh`, `codex-auto-review`, `accounts/fireworks/models/kimi-k3p1-pro` and `accounts/fireworks/routers/deepseek-flash-latest`, priced in an existing catalogue. The GPT fast model IDs use Fast rates for calls that carry the tier in the model ID and have no service tier. Estimates use short-context prices and omit long-context surcharges. The seed uses off-peak rates for `deepseek-flash`; peak rates are double. For the two `deepseek-v4p1-flash-1214` IDs, the seed uses Fireworks serverless Standard and Ultra-fast Preview rates respectively. For `accounts/fireworks/models/kimi-k3p1-pro` and `accounts/fireworks/routers/deepseek-flash-latest`, it uses Fireworks serverless Standard rates; the router is priced at the DeepSeek V4.1 Flash 1017 rate, the version it tracked on 2027-01-01. The `codex-auto-review` rate is an assumption: no vendor price is published for it, so the seed uses the `gpt-5.6-luna` rate. The seed leaves rows with the same model and effective date unchanged. `ah.cost_usd` uses an applicable catalogue price in preference to recorded cost. Without an applicable price, cost estimates use recorded cost when available; otherwise they remain unknown. The [pricing seed](https://github.com/rknightion/agent-history/blob/main/src/agent_history/sql/seed_pricing.sql) lists the models and rates.

## Troubleshooting

| You see | Likely cause and fix |
| --- | --- |
| `agent-history: config: <reason>`, exit status 2 | The configuration file cannot be read, is not valid TOML, or has an invalid or unknown key. Check the selected file and fix the reported problem. See [Configuration](configuration.md#the-configuration-file). |
| `agent-history: no database DSN (set AGENT_HISTORY_DSN or dsn in the config)` | The command found no connection string. A periodic worker reports this as `config: dsn` and retries. For writer commands, set `AGENT_HISTORY_DSN` or a DSN in the selected configuration file. For `bm25-search`, `efficiency` or `rebuild-check`, set `AGENT_HISTORY_READER_DSN` or `AGENT_HISTORY_DSN`. See [connection order](configuration.md#connections). |
| `agent-history: configure AGENT_HISTORY_ENV or a reader DSN` | A `psql` reader command has no reader connection. Set `AGENT_HISTORY_READER_DSN` or `reader_dsn`. |
| `agent-history: psql is required for this command. In the container, use bm25-search or efficiency.` | The `psql` client is missing. Install it where you run the command, or use the direct-connection commands in the container as shown in [Search and SQL](search-and-sql.md#the-reader-commands). |
| `no reader DSN: set AGENT_HISTORY_READER_DSN or reader_dsn in the config` | The MCP server has no connection string. |
| `refusing to run as a writable role` | The MCP server's role can write or is privileged. Connect as `ah_reader`. See [MCP server](mcp.md). |
| `vector search unavailable ... falling back to BM25` | Embeddings are off, or the embeddings call failed or timed out. Search still works as BM25. |
| `--since takes <N>h, <N>d or <N>w` | A reader command got a different format. `bm25-search --since` takes an ISO timestamp. |
| `metric collection disabled (config)` | The indexer could not start metric collection, for example because the `[exporter]` table is invalid. Indexing continues, and a `telemetry.configuration.invalid` log is emitted. |
| An enricher pass fails with exit status 2 | `[enrich] enabled` is false. Enable it before you start the `enricher` service. |
