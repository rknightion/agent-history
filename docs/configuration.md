---
description: Reference for the agent-history configuration file, connection settings, environment variables and Compose variables, with every key's default.
kind: reference
reader: operator
---

# Configuration

This page lists every configuration key, environment variable and Compose variable that agent-history reads. An annotated copy of the file is in the repository as [config.example.toml](https://github.com/rknightion/agent-history/blob/main/config.example.toml).

## The configuration file

agent-history reads one TOML file. It looks in this order and uses the first that applies:

1. The path in the `--config` option.
2. The path in `AGENT_HISTORY_CONFIG`.
3. `$XDG_CONFIG_HOME/agent-history/config.toml` when `XDG_CONFIG_HOME` is set.
4. `~/.config/agent-history/config.toml`.

A path supplied by `--config` or a non-empty `AGENT_HISTORY_CONFIG` must name a readable file. If neither is supplied, a missing default file uses built-in defaults; an existing default file must be readable. To select built-in defaults explicitly, point `--config` at an empty file.

When upgrading, replace any explicitly configured missing path with a readable TOML file, or unset it to use the optional default path. Otherwise one-shot commands fail and periodic workers retry without running their pass.

Every key is optional. Without a file, the indexer reads the three default agent homes listed under [Sources](#sources). A configuration error makes a one-shot command exit with status 2 and print `agent-history: config: <reason>`. Unknown keys are errors at the top level and in `[collector]`, `[enrich]`, `[efficiency]`, `[litellm]`, `[exporter]` and `[classification]`. A periodic worker reports `<command> failed (config: <key>); retrying` and tries again on the next pass. The line names the key at fault, never its value or a path.

A leftover `[loop_live]` table from an earlier release is ignored.

## Connections

| Key | Meaning |
| --- | --- |
| `dsn` | Writer connection string, for `init`, `index`, `rebuild`, `embed`, `enrich` and the other writer commands. |
| `dsn_file` | A file whose first line is the writer connection string. It takes precedence over `dsn`, so the password need not be in the configuration file. |
| `reader_dsn` | Reader connection string, for the MCP server and read-only commands. |
| `reader_dsn_file` | A file whose first line is the reader connection string. It takes precedence over `reader_dsn`. |

The reader role must be SELECT-only with `default_transaction_read_only = on`. The `src/agent_history/sql/roles.sql` script creates it. The MCP server refuses any role that is not a plain reader (see [MCP server](mcp.md)).

Which connection string a command uses, highest priority first:

| Commands | Order |
| --- | --- |
| Writer commands (`init`, `index`, `rebuild`, `embed`, `enrich`, `collect-git`, `vocab` and the others) | `--dsn`, `AGENT_HISTORY_DSN`, then `dsn` or `dsn_file` |
| `bm25-search` and `efficiency` | `--dsn`, `AGENT_HISTORY_READER_DSN`, `reader_dsn`, `AGENT_HISTORY_DSN`, then `dsn` |
| Reader commands that run through `psql` (`search`, `sql`, `loops` and the rest) | `--dsn`, `AGENT_HISTORY_READER_DSN`, then `reader_dsn`. With none of them, the PG variables in the file named by `AGENT_HISTORY_ENV`. |
| `agent-history mcp` | `--dsn`, `AGENT_HISTORY_READER_DSN`, `AGENT_HISTORY_MCP_DSN`, then `reader_dsn` |
| `tag` | `--dsn`, then the PG variables in `AGENT_HISTORY_TAGGER_ENV` or `~/.config/agent-history/tagger.env`. It never falls back to the writer. |

When upgrading, ensure the selected configuration file contains `dsn` or `dsn_file`, or supply `--dsn` or `AGENT_HISTORY_DSN` for writer commands. If none is set, a writer command stops without connecting; it does not look for a DSN in another configuration file. A periodic worker prints `<command> failed (config: dsn); retrying` and reads the configuration again on the next pass.

## Sources

`[sources]` maps a namespace to an agent home. The namespace prefix picks the parser and the rest is your label. Several homes of one agent are several namespaces.

```toml
[sources]
claude-local = "~/.claude"
codex-local = "~/.codex"
pi-local = "~/.pi/agent"
# A second Claude Code home (CLAUDE_CONFIG_DIR) is another namespace:
# claude-client = "~/.claude-client"
```

- A namespace is `<agent>-<label>` where the agent is `claude`, `codex`, `pi`, `opencode` or `antigravity`, and the label is 1 to 63 characters: it starts with a lowercase letter or digit and continues with lowercase letters, digits, `_` or `-`. Any other key is an error.
- Those three homes are the defaults. Once you write a `[sources]` table, only the namespaces you list are used.
- Indexing skips a home that does not exist. A leading `~` is expanded.
- `agent-history index --source NAMESPACE=DIR` replaces the configured sources for one run. It can be repeated.

[Supported transcript sources](sources.md) describes which files are read in each home.

### Cold sources

`[cold_sources]` maps a configured source namespace to a second home with the same layout, for transcripts you have moved out of the hot home.

```toml
[cold_sources]
claude-local = "/archive/claude-local"
```

A rebuild reads the hot and cold homes together and prefers the hot copy. A rebuild refuses to start if a cold tree is unreadable, or if a catalogued transcript is missing from both tiers. Routine indexing admits only hot files and checks their cold availability hourly, with targeted checks for new or partially indexed files between censuses. An unreadable directory retains its previous availability observations. Each key must be a namespace that is also in `[sources]`. Run `agent-history rebuild-check` for the per-namespace counts and the refusal decision before you rebuild.

## Contexts

A context is a named set of namespaces that search commands and the MCP tools scope to.

| Key | Default | Meaning |
| --- | --- | --- |
| `[contexts]` | One context named `default` holding every source | Context name to a list of namespaces. |
| `default_context` | `default` if that context exists, otherwise the first name in sorted order | The context used when none is selected. |

An MCP tool picks a context from its `context` argument, then from `AGENT_HISTORY_CONTEXT`, then from `default_context`. `bm25-search` and `efficiency` take `--context`.

For reader commands such as `search`, `--ns` or `--all` sets the scope directly. Otherwise, `AGENT_HISTORY_CONTEXT` takes precedence over the `-work` or `-personal` suffix of `CLAUDE_CONFIG_DIR` or `CODEX_HOME` (checked in that order). With entries in `[contexts]`, an unknown `AGENT_HISTORY_CONTEXT` fails and lists the configured names. An unknown suffix-derived name, or no suffix, uses `default_context`.

Without entries in `[contexts]`, the implicit `default` context still covers every source. Any other name selected by the environment or a home suffix searches `claude-<name>` and `codex-<name>`.

!!! warning "A context is not an access boundary"
    A context only narrows what a search returns. Anyone who can read the database can query every row through `sql` or another context. For real separation, use separate databases.

## Owner identities and git history

`[identities]` and `[git]` configure `agent-history collect-git` and `agent-history collect`. They control commit ingestion so that `why <sha>` can join a commit to the session that made it.

| Setting | Default | Meaning |
| --- | --- | --- |
| `identities.owner_emails` | `[]` | Commits whose author email is listed are marked as yours in `ah.git_commit.author_is_owner`. Emails are compared, never stored. |
| `identities.git_owners` | none | When set, limits ingestion to remotes under these `host/owner` prefixes. |
| `identities.git_repos` | none | Exact `host/owner/name` entries to admit, without admitting siblings under their owner. |
| `git.repos` | `[]` | Explicit paths of local checkouts to ingest. |
| `git.repo_roots` | none | Directories scanned two levels deep for full clones. Linked worktrees and symlinks are skipped. The `git_owners` and `git_repos` gates and fork exclusion still apply. |
| `git.days` | `180` | Days of default-branch history to ingest. |
| `git.extra_branches` | none | A table of `"host/owner/name" = ["branch"]`. Only those exact heads are fetched, into remote-tracking refs. |
| `git.repo_aliases` | none | A flat table of `"old-owner/repo" = "new-owner/repo"` for repositories that moved. Chains, cycles and self-aliases are errors. It aliases reader identity only and never admits a source. |
| `git.ci_retired` | `[]` | Exact `github.com/owner/name` slugs for which `agent-history collect` skips polling CI runs, matched without regard to case. Listed checkouts still contribute commits, and the catalogue retains their existing CI rows. |

Repository names are exact slugs, never URLs or owner-wide patterns. A fork, and a repository whose fork status is unknown, are skipped.

## Collector

`agent-history collect` collects repository, CI, tracker, feature and permission metadata. It is configured by `[collector]` together with `[identities]` and `[git]`.

| Key | Default | Meaning |
| --- | --- | --- |
| `collector.homes` | none | Maps the home paths holding feature and permission logs to namespace names. |
| `collector.repo_contexts` | none | Maps a `host/owner/name` or `host/owner` to its context. The exact repository wins. |
| `collector.workspace_roots` | none | Directories scanned two levels deep for checkouts that hold loop metadata. They never feed commit ingestion. |
| `collector.machine` | the local machine name | Machine name. `AGENT_HISTORY_MACHINE` overrides it. |
| `collector.lock_file` | `~/.local/state/agent-history/collect.lock` | Lock file that stops two collections running at once. |

There are no implicit repository or home scan roots. The collector connects as a dedicated `ah_ingest` role, and refuses a role with administrative privileges. [Operations](operations.md) describes it.

## Embeddings

Embeddings are off by default. When you enable them, `agent-history embed` sends message chunks to an external `/v1/embeddings` endpoint. Query embedding uses the provider selected below.

| Key | Default | Meaning |
| --- | --- | --- |
| `enabled` | `false` | Turn embedding on. |
| `base_url` | `https://api.openai.com/v1` | Base URL of an OpenAI-compatible endpoint. |
| `model` | `text-embedding-3-large` | Model name sent in the request. |
| `dimensions` | `1024` | Must be `1024`, the size of the vector column. Any other value is an error. |
| `batch` | `96` | Inputs per request. |
| `api_key_env` | `OPENAI_API_KEY` | Name of the environment variable that holds the key. |
| `api_key_file` | none | A file whose first line is the key. The environment variable wins when both are set. |
| `headers` | none | Extra request headers, as a table of strings. |

The table is `[embedding]`. [Privacy and redaction](privacy.md) lists what is sent.

For CLI `search`, `summaries` and `rules --similar`, a non-empty `AGENT_HISTORY_EMBED_ENV` selects its legacy provider file even when `[embedding]` is enabled. Otherwise, the CLI uses `[embedding]` when enabled. MCP searches use `[embedding]` when enabled, and the legacy file only when it is disabled. A missing or unusable legacy file, including one that cannot be read or decoded as UTF-8, does not make the CLI try `[embedding]`. A provider failure does not switch to another provider.

Query embedding requests have a 3 second timeout. Configured providers must return a finite vector with exactly `1024` dimensions. The legacy provider uses the first `1024` dimensions and needs at least that many. If the selected provider is unavailable, a request fails or returns an invalid vector, search falls back to BM25; `rules --similar` skips similarity narrowing.

## Enrichment

Session summaries and topic tags are off by default. When enabled, `agent-history enrich` sends each settled root session to an OpenAI-compatible endpoint.

| Key | Default | Meaning |
| --- | --- | --- |
| `enabled` | `false` | Turn enrichment on. |
| `base_url` | `https://api.openai.com/v1` | Base URL of the endpoint. |
| `api_key_env` | `OPENAI_API_KEY` | Name of the environment variable that holds the key. |
| `api_key_file` | none | A file whose first line is the key. The environment variable wins when both are set. |
| `headers` | none | Extra request headers, as a table of strings. They add to or override the defaults, so a gateway alias can go here. |
| `namespaces` | every `[sources]` namespace | Namespaces to enrich. |
| `summary_model` | `gpt-6-luna` | Model for the summary call. |
| `summary_effort` | `max` | Effort level for the summary call. |
| `decisions_model` | `gpt-6-luna` | Model for the topic-tag calls. |
| `daily_budget_usd` | `2.0` | Spend cap for the UTC day, at least 0. Cost is counted from the list prices in `ah.model_pricing`. A model with no price makes the pass skip. |
| `concurrency` | `4` | Parallel requests, 1 to 32. |
| `min_probability` | `0.2` | Minimum probability for a topic tag, 0 to 1. |

The table is `[enrich]`. Unknown keys are refused. Load a vocabulary first with `agent-history vocab load` (see [Search and SQL](search-and-sql.md)); with no active topics nothing is tagged.

## Efficiency

These settings are in `[efficiency]`.

| Setting | Default | Meaning |
| --- | --- | --- |
| `workflow_transcripts` | `true` | Count Claude workflow agent transcripts in the efficiency counters. Set it to `false` to leave them out. Turning it back on adds their calls from that point. |
| `loop_dsn` | none | Read-only catalogue connection string for loop attribution in efficiency metrics. The `ah_reader` role has the required access. See [Metric collection](telemetry.md#metric-collection) for cache and fallback behaviour. |

## LiteLLM usage

Claude Code homes routed through a LiteLLM proxy can record sub-agent usage as all zeros. agent-history stores that as unknown. With `[litellm]` configured, each index pass fills unknown usage from the proxy's `LiteLLM_SpendLogs` table by request id.

| Key | Default | Meaning |
| --- | --- | --- |
| `dsn`, `dsn_file` | none | Read-only connection to the proxy's spend-log database. |
| `dsn_env` | `AGENT_HISTORY_LITELLM_DSN` | Name of the environment variable that overrides `dsn` and `dsn_file`. |
| `namespaces` | `[]` | `claude-<label>` namespaces to fill. The source is off without a connection and at least one namespace. |
| `lookback_days` | `3` | Days to look back, 1 to 366. |
| `batch` | `500` | Rows per batch, 1 to 10000. |

A failure reading the proxy leaves the usage unknown and the index pass still succeeds. A periodic indexer prints `index succeeded (usage unknown: litellm.<config|connect|query>)`. `agent-history litellm-usage --days N` backfills older rows within the proxy's log retention.

## Metric collection

`[exporter]` configures metric collection. The table keeps its historical name. Collection runs inside the periodic indexer only when OpenTelemetry export is on (see [Telemetry and dashboards](telemetry.md)).

| Key | Default | Meaning |
| --- | --- | --- |
| `refresh_interval` | `15` | Seconds between collections. Must be finite and greater than 0. |
| `state_dir` | `~/.local/state/agent-history` | Directory for the collectors' counter offsets and efficiency state. It must be writable by the indexer. Set `"/state"` in the Compose template. |
| `collectors` | `["archive", "catalogue", "runs", "efficiency", "self"]` | Collectors to run. A unique list drawn from those five names. |
| `hot`, `cold`, `incoming`, `conflicts` | none | Optional archive roots. Mount them read-only if you set them. |
| `retention_days` | `90` | Hot-tier age threshold in days (1 to 365) used by the archive collector's `agent_sessions_hot_retention_*` gauges. |
| `retention_exclude_namespaces` | `[]` | Namespaces deliberately retained unpruned in the hot tier, excluded from `agent_sessions_hot_retention_*` eligibility and overdue gauges. |
| `listen` | n/a | Accepted and ignored. |

`[metrics_labels]` can trust exact values for verbatim use as metric labels:

```toml
[metrics_labels]
machines = ["worker-a"]
models = ["example-model"]
```

Each list holds strings of up to 128 characters. A machine name is lowercase letters, digits and hyphens, up to 48 characters, starting with a letter or digit. Without the table, or with an empty or malformed one, only the built-in allowlist of public model identifiers is trusted. Other models appear as `other`. See [Privacy and redaction](privacy.md).

## Prompt classification

`[classification]` marks scheduled or scripted prompts so they do not count as your own words.

| Key | Default | Meaning |
| --- | --- | --- |
| `automation_prefixes` | `[]` | A list of non-empty strings. A human or queued prompt whose text starts with one of them, after leading whitespace, gets `prompt_origin = 'automation'`. |

A root session whose first human prompt is automation gets `ah.session.launch_kind = 'automation'`, and its sub-agents inherit it. A launch message still wins over automation. After you change the list, run `agent-history reclassify-prompts` to apply it to sessions already indexed. Search takes `--automation include|exclude|only`.

## Environment variables

| Variable | Used by | Meaning |
| --- | --- | --- |
| `AGENT_HISTORY_CONFIG` | all commands | Path of the configuration file. |
| `AGENT_HISTORY_DSN` | writer commands | Writer connection string. |
| `AGENT_HISTORY_READER_DSN` | reader commands, MCP server | Reader connection string. |
| `AGENT_HISTORY_MCP_DSN` | MCP server | Reader connection string, used when `AGENT_HISTORY_READER_DSN` is unset. |
| `AGENT_HISTORY_CONTEXT` | reader commands, MCP server | Context to search when none is given. |
| `AGENT_HISTORY_ENV` | reader commands | A file of PG variables, used when no reader connection string is configured. |
| `AGENT_HISTORY_TAGGER_ENV` | `tag` | A file of PG variables for the `ah_tagger` role. |
| `AGENT_HISTORY_INGEST_DSN` | `collect` | Connection string for the `ah_ingest` role. |
| `AGENT_HISTORY_INGEST_ENV` | `collect` | A file of PG variables for the `ah_ingest` role, used when no connection string is configured. |
| `AGENT_HISTORY_MACHINE` | `collect` | Machine name. Overrides `collector.machine`. |
| `AGENT_HISTORY_LITELLM_DSN` | `[litellm]` | Spend-log database connection string. |
| `AGENT_HISTORY_EMBED_ENV` | legacy query embedding | Path to the legacy query-embedding provider file. See [Embeddings](#embeddings) for provider selection. |
| `OTEL_*` | indexer and workers | Standard OpenTelemetry exporter settings. See [Telemetry and dashboards](telemetry.md). |

## Compose variables

The Compose template reads these from `.env`. The three password variables, the two DSNs, `TRANSCRIPTS_ROOT` and `AGENT_HISTORY_CONFIG_FILE` are required; [Getting started](getting-started.md) describes them.

| Variable | Default | Meaning |
| --- | --- | --- |
| `INDEX_INTERVAL_SECONDS` | `60` | Seconds between index passes. |
| `EMBED_INTERVAL_SECONDS` | `60` | Seconds between embedding passes. |
| `ENRICH_INTERVAL_SECONDS` | `300` | Seconds between enrichment passes. |

Compose does not forward variables from `.env` into the containers on its own. Only the variables the Compose file lists reach them.
