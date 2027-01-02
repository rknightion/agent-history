---
description: Which agent homes agent-history reads for Claude Code, Codex, pi, OpenCode and Antigravity, their file layouts, and how namespaces and machines are named.
kind: reference
reader: operator
---

# Supported transcript sources

agent-history reads transcript files that coding agents write to disk. This page lists the agents it supports, the files it reads in each agent home, and how a home becomes a namespace. You choose the homes in [Configuration](configuration.md#sources).

## Supported agents

| Agent | Namespace prefix | Default home | Subtrees read |
| --- | --- | --- | --- |
| Claude Code | `claude-` | `~/.claude` | `projects/` |
| Codex CLI | `codex-` | `~/.codex` | `sessions/` and `archived_sessions/` |
| pi coding agent | `pi-` | `~/.pi/agent` | `sessions/` and `progress/` |
| OpenCode | `opencode-` | none | `projects/` |
| Antigravity | `antigravity-` | none | `projects/` |

The three defaults apply only when you write no `[sources]` table. OpenCode and Antigravity have no default home: you add them as namespaces.

The prefix of a namespace picks the parser. You can configure several homes of the same agent as several namespaces, for example `claude-local` and `claude-client`.

## Files read in each home

agent-history walks only the subtrees in the table above. It skips symlinked files and directories, directories whose names start with `.`, and any directory called `_history`.

### Claude Code

| Path below the home | What it holds |
| --- | --- |
| `projects/<project>/<session>.jsonl` | A main session. |
| `projects/<project>/<session>/subagents/agent-<id>.jsonl` | A sub-agent session, linked to its parent. |
| `projects/<project>/<session>/subagents/agent-<id>.meta.json` | A sub-agent sidecar. It never sets the session's agent type. |
| `.../subagents/workflows/.../agent-*.jsonl` and `journal.jsonl` | Workflow agent transcripts and workflow journals. |

A diverged main file named `<session>.fork-<machine>-<12 hex>.jsonl` is indexed as a separate session using its full file stem. At the first record that carries the original `sessionId` and has a timestamp, or follows a record that has one, agent-history links it to the original in `ah.session_continuation` with `kind = 'other'` and `evidence = 'sessionId_mismatch'`, without a `session_mismatch` issue. Other mismatched session IDs still raise an issue.

### Codex CLI

Every `.jsonl` file under `sessions/` and `archived_sessions/` is read.

Codex `response_item/compaction` records are recognised and counted in `ah.record_type_seen`; they are encrypted checkpoints and do not create compaction rows. The `compacted` record supplies a compaction.

Codex `EnteredReviewMode` and `ExitedReviewMode` items in `event_msg/item_completed` records are recognised and counted in `ah.record_type_seen`. The items themselves create no rows; `review_mode` session events come from the `entered_review_mode` and `exited_review_mode` events.

For a Guardian reviewer, background compaction or classifier response, Codex can write usage outside the requesting thread's token totals. A `raw_response_completed` event with a `guardian` object, token usage, response ID and timestamp can create an `ah.llm_call` for the requesting session, with `api = 'codex_guardian'`, the Guardian's `parent_turn_id` as `turn_key` and its `model` as the call's model. An event without `guardian` creates no call. If a reviewer's own `token_usage_record` has the same response ID, the catalogue keeps one call and attributes it to the reviewer, regardless of which file is read first.

These records are recognised without changing the parser version. To include them from already indexed lines or clear their historical unknown-type issues, [rebuild](operations.md#rebuild-the-catalogue) from retained transcripts.

### pi coding agent

| Path below the home | What it holds |
| --- | --- |
| `sessions/<cwd-slug>/<file>.jsonl` | A main session. |
| `sessions/...` below a run directory | Children started by pi-subagents. |
| `sessions/<cwd-slug>/subagent-artifacts/*_transcript.jsonl` | A transcript copy. It contributes run and response evidence only, never messages or model calls. |
| `progress/<id>.json` | Request progress files. |

An artifact that arrives after its child transcript can resolve a sub-agent link on a later indexing pass, even if the parent and child transcripts have not changed. Conflicting run-to-child or agent-type evidence does not establish a link.

### OpenCode

An `opencode-` namespace is a spool. For each session, in `projects/<encoded-cwd>/`:

| File | Role |
| --- | --- |
| `<session>.v2.jsonl` | The native export from OpenCode's own database. |
| `<session>.hooks.jsonl` | What a plugin recorded that the database does not hold. |
| `<session>.jsonl` | The older Claude-shaped file. It is parsed only until the session's native export appears. |

`<encoded-cwd>` is the session's first directory with every `/` and `.` replaced by `-`. The repository does not include the exporter or plugin that writes these files. See the [OpenCode section of the contract](https://github.com/rknightion/agent-history/blob/main/CONTRACT.md#opencode-native-transcripts) for the record formats.

The parser recognises `session_asset`, `tool_blob` and `tool_state` in schema records and `session_v2.doorbell` without reporting schema drift. It does not read the rows of those three tables or store the `doorbell` value.

In native exports, Code Mode `execute` inner calls are stored as separate tool calls. An inner call with status `interrupted` has outcome `interrupted` and is marked as an error. Existing rows are not corrected automatically; a [rebuild](operations.md#rebuild-the-catalogue) re-reads retained transcripts if you need to correct their outcomes.

### Antigravity

An `antigravity-` namespace holds one append-only file per conversation: `projects/<encoded-cwd>/<conversationId>.agy.jsonl`. A diverged fork is stored beside it as `<conversationId>.fork-<machine>-<12 hex>.agy.jsonl`, with the machine segment optional. The repository does not include the capture that writes them. The older Claude-shaped files of the retired converter are parsed only until a raw file supersedes them. See the [Antigravity section of the contract](https://github.com/rknightion/agent-history/blob/main/CONTRACT.md#antigravity-raw-transcripts).

The parser recognises the step fields `error_code` and `response_id` without recording a parse issue, but does not store their values.

An Antigravity transcript can skip one step index without a parse issue. Two or more consecutive missing indexes produce an `unknown_type` issue with detail `capture/step_gap`, at most once per file. Existing gap issues are not automatically recalculated on upgrade. A [rebuild](operations.md#rebuild-the-catalogue) re-reads the retained transcripts if you need to refresh them.

## Incremental indexing

`agent-history index` remembers how far it has read each file and parses only the new bytes. Where Antigravity rewrites an earlier step of a conversation, agent-history purges the rows that file owns and parses the whole file again in one transaction. Bytes after the last complete record are left unindexed and show up as lag in `agent_history_lag_bytes`.

A record that cannot be read, or a record, message or field type that the parser does not know, is recorded as a parse issue with a kind such as `unknown_type` or `unknown_field`. It does not stop indexing. The catalogue collector reports parse issues by kind in `agent_history_parse_issues_total` (see [Telemetry and dashboards](telemetry.md)).

Claude `call-started`, `host-row` and `curious-sprout` records are recognised and counted in `ah.record_type_seen`. A `call-started` or `host-row` record does not create a separate tool call; the assistant and user records supply that data. Existing issues for these record types, recognised Claude forks, OpenCode schema names and Antigravity `error_code` and `response_id` fields are not automatically removed on upgrade. A [rebuild](operations.md#rebuild-the-catalogue) re-reads the retained transcripts if you need to refresh historical issues and fork links.

## Namespaces and machines

A namespace is `<agent>-<label>`. A namespace named `<agent>-standalone-<machine>` holds the files of one machine, and its sessions carry that machine name.

A shared namespace is any other name. It can hold uploads from several machines in one tree. To record the machine, put a sidecar next to each transcript, named after the transcript's stem: `s.jsonl` has `s.host.json`, and `ses_a.v2.jsonl` has `ses_a.v2.host.json`. The sidecar contains exactly:

```json
{"version": 1, "machine": "worker-a"}
```

The machine name is lowercase letters, digits and hyphens. A missing, linked, oversized or malformed sidecar leaves the machine unset. A sidecar never overrides a standalone namespace's machine. A sidecar that appears after its transcript was indexed is picked up on the next pass, and a machine that is already set is never replaced.

## Efficiency classification by agent

The efficiency classifier covers Claude Code, Codex, pi, OpenCode and Antigravity raw sessions. See [Search and SQL](search-and-sql.md#the-efficiency-classifier). The counters read Claude sessions and their direct sub-agents, Claude workflow agent transcripts, Codex `sessions/` and pi sessions. Workflow journals and Codex `archived_sessions/` copies are never counted. Set `[efficiency] workflow_transcripts = false` to leave workflow agents out.

## Transcripts that agents delete

The transcript files stay the authority for everything except the collector tables. Claude Code removes sessions older than its `cleanupPeriodDays` setting. A rebuild re-reads only what the agent homes still hold, so it cannot recover transcripts that have been deleted. Keep your own copies, or configure [cold sources](configuration.md#cold-sources), if you want history to survive that.
