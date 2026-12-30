---
description: What agent-history stores, what it sends to external endpoints, where it redacts, and how to control who can read the catalogue.
kind: explanation
reader: operator
---

# Privacy and redaction

agent-history stores the text of your transcripts without redaction. This page lists what is stored, what leaves the database, where redaction does and does not apply, and how to limit who can read the data. Read it before you point the indexer at real transcripts.

## What the catalogue stores

The catalogue stores every piece of text the transcripts contain, unredacted:

- prompts, replies, reasoning text where the agent recorded it, sub-agent briefs and reports, and compaction summaries;
- harness-injected text, such as system prompts, reminders, instruction files, hook output, and command and skill bodies;
- the complete input and output of every tool call, and textual attachments.

If an agent read a secret from a file or printed one in a command's output, the secret is in the catalogue. The parsers and the loader never redact, omit or scrub content. The privacy decision is yours: which agent homes you index, who can reach the database, and which namespaces each reader searches.

Some data is kept as metadata only:

- Images and documents are stored as a type and a size, never as bytes.
- Author emails are compared with your configured `owner_emails` and only the result, `author_is_owner`, is stored.
- Claude `session-owner` and `curious-sprout` records are counted, but their account and organisation identifiers are not indexed.
- Permission-log and `REPL` call metadata hold a bounded description of at most 200 characters, with secret-shaped spans redacted, plus validated identifiers. Raw command arguments, `REPL` code and target text are not stored.
- Loop closeout and charter files contribute hashes, one qualified line, timestamps and a few task counts. A run-folder census contributes only its merged pull request count. The document and census bodies are not stored.

The collector tables store git subjects, tracker titles, file paths, repository slugs, workflow names and installed-feature names verbatim. Treat them like the transcripts.

## What leaves the database

Nothing leaves unless you turn it on.

| Feature | Off by default | What it sends | Where |
| --- | --- | --- | --- |
| Embeddings | yes | Chunks of `human_prompt`, `queued_prompt`, `assistant_text`, `subagent_brief`, `subagent_report` and `compaction_summary` messages, session-summary text and the excerpts of failed tool calls. Each chunk has a header with its class and the working-directory basename, or the namespace when there is none. | The `[embedding]` endpoint |
| Hybrid or vector search, including summary search | with query embeddings | The raw search query, up to 12000 characters, with no redaction. `--mode bm25` and `mode="bm25"` send nothing. | The selected query embedding provider |
| `rules --similar` | with query embeddings | Up to 12000 characters of the rule text at each commit, with no redaction. | The query embedding provider |
| Enrichment | yes | For each settled root session of the `[enrich]` namespaces: its prompts, replies, compaction summaries, interrupt markers and tool calls (names, the excerpts of failed calls, and the stored result of each `AskUserQuestion` and `request_user_input` call, which holds your answer), with the namespace and working directory. Sub-agent sessions, reasoning and other tool input and output are not sent. | The `[enrich]` endpoint |
| LiteLLM usage fill | yes | Request IDs, in queries to the spend-log database you name. No transcript text. | The `[litellm]` database |
| OpenTelemetry | yes | Content-free counts, durations and fixed names. See [Telemetry and dashboards](telemetry.md). | Your OTLP endpoint |

Enrichment summary requests carry `store: true`, so the provider retains them. The Decisions request has no such field and sends none. Enrichment requests also send a `User-Agent` and the headers `cf-aig-collect-log-payload: false` and `cf-aig-skip-cache: true`, which the `headers` table can add to or override. Embedding requests send a `User-Agent` and any `headers` you configure.

The CLI and MCP server can select different query embedding providers when both `[embedding]` and `AGENT_HISTORY_EMBED_ENV` are set. Check [provider selection](configuration.md#embeddings) before sending queries.

## Where redaction applies

Redaction is narrow and applies only on the way out:

- Embedding and enrichment replace pattern-matched, secret-shaped spans with `[REDACTED]`. Other sensitive text is not scrubbed. The stored text stays unredacted.
- The bounded permission-log and `REPL` descriptions are redacted as above before they are stored.
- Metric labels never carry transcript text. The `model` label allows only an explicit list of public model identifiers, and everything else becomes `other`. Standalone machine names become `other` unless you trust them in [`[metrics_labels]`](configuration.md#metric-collection). This is not general metadata sanitisation: other namespaces, loop names and collector state can still be sensitive.
- Traces and logs never carry SQL, paths, URLs, headers, response bodies or exception messages.
- Worker log lines use fixed categories. A periodic worker discards the output of each pass and prints a category such as `database` or `config: <key>`, never an exception message. An interactive one-shot command prints detailed errors, so run it where its output stays private.
- The catalogue dashboard's presentation mode hides some names using an allowlist and a list you supply. Check its limits in [Telemetry and dashboards](telemetry.md#dashboards) before sharing a view.

## Controlling access

- Treat the database like the transcript directories it was built from: local, access-controlled and never exposed to a network you do not trust. There is no row-level security.
- A context is a search scope, not an access boundary. Anyone with `SELECT` on the tables can read every row, through `sql` or any other context. For real separation, use separate databases.
- The Compose template publishes no database port. The transcripts and configuration are mounted read-only.
- Use `ah_reader` for every read-only consumer. The MCP server refuses a role that can write or is privileged (see [MCP server](mcp.md)).
- Registering the MCP server gives the connected agent read access to every row, including secrets captured in transcripts. The model provider may receive that content when the agent puts a returned tool result into its context.
- Protect the `state` volume as well as the transcript mounts and the database. Collector state keeps original source identities, including transcript-derived model identifiers and paths.
- The collector and tag roles are narrow by design: `ah_ingest` writes only the collector's metadata tables, and `ah_tagger` writes only manual tags. See [Operations](operations.md#roles).

## Removing data

A rebuild empties the derived tables and re-reads only the configured sources, but it keeps `ah.embedding`, the collector tables, the enrichment tables and manual tags (see [Operations](operations.md#rebuild-the-catalogue)). Removing a source from the configuration does not delete rows already stored until you rebuild, and a rebuild does not clear the tables it keeps.
