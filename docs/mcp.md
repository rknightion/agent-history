---
description: Run the read-only agent-history MCP server over stdio, register it with an agent, and see each tool, its arguments, its limits and its database role checks.
kind: reference
reader: integrator
---

# MCP server

The MCP server lets an agent query the catalogue: find earlier sessions, see why a commit was made, check how a root spent its model calls, or run read-only SQL. It runs over stdio, never writes, and never runs a program.

!!! warning "Registering the server gives the agent every row"
    The connected agent can read every row in the database, including every stored tool output and any secret captured in a transcript. The model provider may receive that content when the agent puts a tool result into its context. Contexts do not limit the `sql` tool. Read [Privacy and redaction](privacy.md) first.

## Install

The MCP server needs the optional `mcp` dependency. The stock application image does not install it, so run the server from a host install:

```sh
uv tool install '.[mcp]'
```

Run that from a checkout of the repository. The command needs Python 3.15 or later. You can start the server with `agent-history mcp` or with `agent-history-mcp`.

For a database you manage yourself, that is enough. The Compose template publishes no database port, so a host CLI cannot reach its database. Only if you build an image with the `mcp` extra installed can you use `docker compose run --rm -T indexer mcp` from the project directory as the stdio command, with the internal reader DSN.

## Register the server

Register the command as a stdio server in your agent or MCP client, with the reader connection string in its environment. Clients that read an `mcpServers` map accept this shape:

```json
{
  "mcpServers": {
    "agent-history": {
      "command": "agent-history",
      "args": ["mcp"],
      "env": {
        "AGENT_HISTORY_READER_DSN": "postgresql://ah_reader:<reader password>@<host>:5432/agent_history"
      }
    }
  }
}
```

The server takes its connection string from `AGENT_HISTORY_READER_DSN`, then `AGENT_HISTORY_MCP_DSN`, then `reader_dsn` or `reader_dsn_file` in the [configuration file](configuration.md). Without any of them every call fails with `no reader DSN: set AGENT_HISTORY_READER_DSN or reader_dsn in the config`.

## The role checks

For each query, the server opens a fresh connection, checks the role, runs the query in a read-only transaction with a 30 second statement timeout, and closes the connection. Use the `ah_reader` role that `src/agent_history/sql/roles.sql` creates.

The server refuses to run a query as a role that is any of these:

- a superuser;
- the owner of schema `ah` or of any of its tables, or a member of that owner;
- able to `CREATE` in schema `ah`, or able to `INSERT`, `UPDATE`, `DELETE` or `TRUNCATE` any `ah` table;
- a member of `pg_execute_server_program`, `pg_write_server_files` or `pg_read_server_files`;
- without `default_transaction_read_only = on` for the role.

The error reads `refusing to run as a writable role: <reasons>. Connect as a SELECT-only reader (sql/roles.sql).` Fix the role, not the check.

## Scoping

Search tools read the namespaces of one configured context. A tool takes a `context` argument, else the server uses `AGENT_HISTORY_CONTEXT`, else `default_context`. Where a tool takes `namespaces`, that list overrides the context.

The first line of every response names what was searched, or says that it is unscoped. A scoped example is `[context=default namespaces=claude-local,codex-local]`. A note after it says when a search fell back to BM25.

Contexts are search scopes, not permissions. The `session`, `why`, `touched`, `loops` and `task` tools keep unscoped defaults. For the first four, an explicit `context` opts into filtering. When no context filter is applied, and for `sql` and `schema`, the first line starts with `[context=all (unscoped)` (`[context=all (unscoped)]` for the other tools, and `[context=all (unscoped) rows ... of ...]` for `session`).

## Tools

| Tool | Arguments | What it returns |
| --- | --- | --- |
| `search` | `query`; `mode` (`hybrid` or `bm25`, default `hybrid`); `since`; `limit` (default 20, 1 to 200); `context`; `namespaces`; `automation` | Prompts, replies, sub-agent briefs and reports, and compaction summaries that match a phrase. |
| `find_sessions` | `query`; `context`; `namespaces`; `automation`; `tag` | Up to 10 sessions. A sub-agent hit carries its `root_session_uid`, the session to resume. It needs a query or a tag. |
| `session` | `session_uid`; `agent_id` (default `""`, the main thread); `context`; `offset` (default `0`); `limit` (default `300`, 1 to 300); `kinds` (optional list of timeline kinds, e.g. `["human_prompt"]`) | A structural timeline in stable order: tags first, then turns, bounded message excerpts, tool calls, sub-agent spawns, compactions and git events, ordered by timestamp, kind and detail. The header states the row range returned and the total matching rows. |
| `why` | `sha` (7 to 40 hex characters); `context` | The session and event that made a commit, the prompt or brief before it, and ingested `git_commit` rows. |
| `touched` | `path` (a SQL `LIKE` pattern such as `%/load.py`); `context` | Up to 50 sessions that touched a file. |
| `loops` | `limit` (default 20, 1 to 100); `context` | Recent fan-out loop runs: status, repository, lanes, sessions, tokens, tool calls and commits. |
| `active_sessions` | `minutes` (default 15, 1 to 1440); `context`; `namespaces` | Root sessions with events in the last `minutes` minutes. |
| `infra_actions` | `host`; `around`; `window` (default `2 hours`); `context`; `namespaces` | Agent-driven `ssh`, `scp` and `rsync` actions against one host around a time. |
| `efficiency` | `session_uid`; `agent_id`; `calls` (default `false`); `context`; `namespaces` | How sessions spent their model calls, by trigger. Without `session_uid`, summarises the most recently active sessions within a tool-call budget and names the coverage in the header; pass `session_uid` for any other session. With `calls` true, every call of one session. |
| `search_summaries` | `query`; `since`; `limit` (default 20, 1 to 200); `namespaces`; `context` | Matches in session summary titles, objectives and narratives, with BM25 fallback. |
| `task` | `task_key` | Effort, tokens, priced cost and commits attributed to one task key. |
| `sql` | `query` | Rows from one read-only SQL statement. |
| `schema` | `table` (optional) | Tables, views and columns of schema `ah`, and function signatures. |

`since` takes `<N>h`, `<N>d`, `<N>w` or an ISO timestamp. `automation` is `include` (the default), `exclude` or `only`, and filters on sessions launched by automation (see [Configuration](configuration.md#prompt-classification)). `tag` keeps sessions whose root carries a manual tag, or a topic tag at probability 0.9 or above. With a tag and no query, `find_sessions` lists the tagged root sessions, newest first.

### Limits

- `sql` runs exactly one statement. The server sends it with the extended protocol, so PostgreSQL rejects a second `;`-separated statement. Writes and DDL fail because the role is read-only.
- `sql` returns at most 200 rows and cuts any cell at 2000 characters. It does not filter by namespace, so add `namespace = ANY(...)` yourself.
- `session` returns at most 300 rows per call; pass `offset` and `limit` (1 to 300) to page through long timelines, and `kinds` to filter by timeline kind. The response header states the returned row range and the total matching rows.
- Other tools that return a list cap it at 300 rows.
- Without `session_uid`, `efficiency` classifies only the most recently active sessions that fit within a tool-call budget from `ah.session_rollup.tool_calls`, skipping any single session that exceeds the budget on its own. The response header names the session count, oldest activity covered and any skipped oversized sessions; pass `session_uid` to inspect any other session.
- A query that runs longer than 30 seconds is cancelled.

### Hybrid search and your query text

With embeddings configured, `search` in `hybrid` mode and `search_summaries` send the raw query, up to 12000 characters and without redaction, to the embeddings endpoint. `mode="bm25"` sends nothing. Both tools use BM25 if no query vector can be built. If a search with a vector hits the database statement timeout, the tool retries once with BM25 under the same scope. The response header notes the fallback.

The MCP server can also use a legacy query-embedding provider. See [Configuration](configuration.md#embeddings) for provider selection and [Privacy and redaction](privacy.md) for what is sent.
