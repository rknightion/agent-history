---
description: Install agent-history with Docker Compose, point it at your transcripts, build the catalogue, start the workers and run your first search.
kind: guide
reader: operator
---

# Getting started

This page takes you from a fresh checkout to an indexed catalogue that you can search. It uses the Docker Compose template in the repository. For a database you manage yourself, see [Without Docker Compose](#without-docker-compose).

## Before you begin

You need Docker with Compose and a directory that holds copies or mounts of your agent homes. Put one agent home below it for each source, for example `claude/`, `codex/` and `pi/`. The directory is mounted read-only into the containers as `/transcripts`, so agent-history never writes to it.

Read [Privacy and redaction](privacy.md) first. Everything an agent read or printed ends up in the database.

## Install

1. Clone the repository and change into it.

    ```sh
    git clone https://github.com/rknightion/agent-history.git
    cd agent-history
    ```

2. Copy `.env.example` to `.env` and fill every required value. Keep `.env` private and out of version control.

    | Variable | Meaning |
    | --- | --- |
    | `POSTGRES_PASSWORD` | Password of the database superuser. |
    | `AH_WRITER_PASSWORD` | Password of the `ah_writer` role, which owns the schema and runs the workers. |
    | `AH_READER_PASSWORD` | Password of the `ah_reader` role, which can only read. |
    | `AGENT_HISTORY_DSN` | Writer connection string, for example `postgresql://ah_writer:<writer password>@db:5432/agent_history`. |
    | `AGENT_HISTORY_READER_DSN` | Reader connection string, for example `postgresql://ah_reader:<reader password>@db:5432/agent_history`. |
    | `TRANSCRIPTS_ROOT` | Absolute path of the transcript directory on the host. It must exist. |
    | `AGENT_HISTORY_CONFIG_FILE` | Absolute path of a readable TOML configuration file on the host. |

    Use long random passwords, and URL-encode a password where it appears in a DSN. The DSNs use the Compose service name `db`, port `5432` and database `agent_history`. `INDEX_INTERVAL_SECONDS` and `EMBED_INTERVAL_SECONDS` are optional and default to 60.

3. Write the configuration file named by `AGENT_HISTORY_CONFIG_FILE`. It is read inside the container, so use container paths, not host paths.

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

    `state_dir` is where the collectors keep their counter offsets and efficiency state. The `state` volume preserves them across restarts. See [Configuration](configuration.md) for every key.

## Build the catalogue

Run these commands from the repository directory. The database must be up before the first command that needs it.

```sh
docker compose config --quiet              # validate required environment and mounts
docker compose up -d db
docker compose run --build --rm indexer init
docker compose run --rm indexer index      # configured read-only /transcripts sources
docker compose run --rm indexer stats      # row counts and metadata
```

- `init` applies the baseline schema, the numbered migrations and the analytics SQL.
- `index` reads every configured source and parses new bytes. It exits with status 1 if the pass recorded errors. After the first load it also creates the BM25 search indexes.
- `stats` prints row counts and catalogue metadata as JSON.

Then run a first query. The application image installs only the Python package, so it has no `psql` client. Use `bm25-search`, which connects directly:

```sh
docker compose run --rm indexer bm25-search "flaky test"
docker compose run --rm indexer efficiency
```

`bm25-search` prints one tab-separated row per hit: timestamp, namespace, session UID, agent ID, message class, score and a snippet. `efficiency` prints per-session model-call totals. See [Search and SQL](search-and-sql.md) for the other commands.

## Start the periodic workers

```sh
docker compose up -d indexer
```

The `indexer` service runs `index --every 60`. It also hosts the metric collection when OpenTelemetry is configured. See [Telemetry and dashboards](telemetry.md).

The template defines two more services under Compose profiles that you start only when you need them:

- `embedder` (`--profile embed`) runs `embed --every 60`. Do not start it until you have set `[embedding] enabled = true` and approved the embeddings endpoint, for example with `docker compose --profile embed up -d embedder`. The Compose file does not pass a provider API key to the containers, so also supply the key your `api_key_env` names, or point `api_key_file` at a file the container can read.
- `enricher` (`--profile enrich`) runs `enrich --every 300`. Start it only once `[enrich] enabled = true`, for example with `docker compose --profile enrich up -d enricher`. A disabled pass exits with status 2, which the periodic loop reports as a failure.

Both send transcript text to an external endpoint. [Privacy and redaction](privacy.md) lists exactly what.

## Register the MCP server

To let an agent query the catalogue, see [MCP server](mcp.md). The application image does not include the optional `mcp` dependency.

## Without Docker Compose

Use this route when you already run PostgreSQL with ParadeDB, or want the CLI on the host.

1. Provide a PostgreSQL server that has the `pg_search` and `vector` extensions installed. The template uses the `paradedb/paradedb` image. The role script also creates `pg_ivm` when it is available.
2. As a superuser, in the target database, create the roles and extensions. The script is idempotent.

    ```sh
    psql -d agent_history \
         -v writer_password="$AH_WRITER_PASSWORD" -v reader_password="$AH_READER_PASSWORD" \
         -f src/agent_history/sql/roles.sql
    ```

3. Install the CLI from the checkout. It needs Python 3.15 or later. The `mcp` extra adds the MCP server and the `otel` extra adds OpenTelemetry export.

    ```sh
    uv tool install '.[mcp,otel]'
    ```

4. Create `~/.config/agent-history/config.toml`, or point `AGENT_HISTORY_CONFIG` at your file. Without a file, the indexer reads `~/.claude`, `~/.codex` and `~/.pi/agent`.
5. Set the writer connection and bootstrap:

    ```sh
    export AGENT_HISTORY_DSN='postgresql://ah_writer:<writer password>@<host>:5432/agent_history'
    agent-history init
    agent-history index
    ```

6. Reader commands such as `search` run through `psql`, so install it on the host. Set `AGENT_HISTORY_READER_DSN` to a `ah_reader` connection string, or `reader_dsn` in the configuration file.

To use incremental performance rollups outside the Compose template, install `pg_ivm` and preload it before migration 063. Append it to `shared_preload_libraries` or `session_preload_libraries` and restart PostgreSQL. With pg_ivm 1.13, recreate incremental materialised views after a logical restore or `pg_upgrade`. See the [pg_ivm 1.13 setup and restore notes](https://github.com/sraoss/pg_ivm/blob/v1.13/README.md#configuration).
