---
description: Self-hosted PostgreSQL catalogue that indexes Claude Code, Codex, pi, OpenCode and Antigravity transcripts for search, SQL, an MCP server and OpenTelemetry.
---

# agent-history

agent-history indexes coding-agent transcripts into one PostgreSQL schema, `ah`, running on ParadeDB. You can then search past sessions, trace tool and git activity, measure how model calls were spent, let an agent query its own history through a read-only MCP server, and export OpenTelemetry metrics, logs and traces.

It reads the session files written by Claude Code, the Codex CLI, the pi coding agent, OpenCode and Antigravity. See [Supported transcript sources](sources.md) for the directories and file layouts.

!!! warning "The catalogue stores transcripts unredacted"
    Tool input and output, system prompts and everything else in a transcript go into the database as written. If an agent read or printed a secret, the secret is in the catalogue. Read [Privacy and redaction](privacy.md) before you point agent-history at real transcripts.

## What it stores

- Sessions, turns, prompts, replies, reasoning text where the agent recorded it, sub-agent briefs and reports, and compaction summaries.
- Every tool call with its full input and output, and every model call with its token counts.
- Sub-agent spawns linked to the child sessions they started, loops and lanes, git commits and pushes seen in tool output, file touches, and errors classified by kind.
- BM25 full-text search over the text surface and the tool input and output (ParadeDB `pg_search`), with optional vector search when you configure an embeddings endpoint.
- An efficiency classifier that attributes every model call to what triggered it: a prompt, a tool result, a status look, a wait that timed out, or an injected event. A root session that polls shows up as one that is mostly waiting.

## How it fits together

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

The indexer is incremental: it remembers how far it has read each file and parses only new bytes. The database is reached through two roles. `ah_writer` owns the schema and runs the workers. `ah_reader` can only read, and is the role the MCP server and read-only commands use.

## Requirements

- Docker with Compose, for the supported deployment template. The template builds the application image and keeps the database on the internal Compose network, with no host database port.
- A directory of transcripts that the indexer can read. It is mounted read-only.
- Python 3.15 or later, only if you run the CLI outside the container.

## Where to go next

| You want to | Read |
| --- | --- |
| Install it and index your first transcripts | [Getting started](getting-started.md) |
| Change what is indexed, or turn on embeddings and enrichment | [Configuration](configuration.md) |
| Know which files are read for each agent | [Supported transcript sources](sources.md) |
| Let an agent query its own history | [MCP server](mcp.md) |
| Search sessions and run SQL | [Search and SQL](search-and-sql.md) |
| Export metrics, logs and traces, or load the dashboards | [Telemetry and dashboards](telemetry.md) |
| Run, upgrade and rebuild the catalogue | [Operations](operations.md) |
| Understand what is stored and who can read it | [Privacy and redaction](privacy.md) |

The repository also holds the [catalogue contract](https://github.com/rknightion/agent-history/blob/main/CONTRACT.md), which defines what the catalogue stores and guarantees, and an [annotated configuration example](https://github.com/rknightion/agent-history/blob/main/config.example.toml).

## Licence

agent-history is released under the MIT licence. ParadeDB is licensed AGPL-3.0; agent-history talks to it over the network as a separate service and neither includes nor links its code.
