---
description: Search past sessions with BM25 and hybrid search, read the efficiency classifier, tag sessions and query the ah schema with read-only SQL from the CLI or MCP.
kind: reference
reader: user
---

# Search and SQL

This page covers the read side of agent-history: the commands that search and report on the catalogue, the efficiency classifier, session tags, and direct SQL. Everything here uses read-only access.

## The reader commands

The reader commands run SQL through `psql`, so install the `psql` client on the machine where you run them. They connect with `AGENT_HISTORY_READER_DSN` or `reader_dsn` (see [Configuration](configuration.md#connections)), open the session read-only and cap each statement at 60 seconds. Query embeddings do not require the optional MCP dependency.

The application container has no `psql`. From the Compose template, use `bm25-search` and `efficiency`, which connect directly:

```sh
docker compose run --rm indexer bm25-search "flaky test"
docker compose run --rm indexer efficiency
```

Put the global options before the command: `--format aligned|csv|json|expanded`, `--config` and `--dsn`.
`bm25-search`, `efficiency` and `tag ls` print tab-separated text (`aligned`) or `json`, and refuse `csv` and `expanded`.

With `--format json`, `loop` returns one object with `summary` and `lanes` arrays. The `--usage` and `--spend-by-role` reports remain Markdown. `rules` returns `changes` and `effects` arrays in one object. `--similar` adds a `similar` array with before and after counts for each change it could compare. `cache` returns `by_model` and `sessions` arrays in one object. Notices go to standard error.

After upgrading, update scripts that consume separate `loop` or `rules` JSON outputs to read these object properties. For `sql` with several queries, read the array of result arrays described under [Run SQL](#run-sql).

```sh
agent-history --format csv search "flaky test" --mode bm25 --since 7d
```

## Search

`search QUERY` searches prompts, replies, sub-agent briefs and reports, and compaction summaries.

| Option | Meaning |
| --- | --- |
| `--mode hybrid|bm25|vector` | The default is `hybrid` when a query vector is available, otherwise `bm25`. `bm25` never calls an embeddings endpoint. |
| `--since` | `<N>h`, `<N>d` or `<N>w`. |
| `--limit` | Hits to return. The default is 20. |
| `--class` | Restrict to a message class. Repeatable. |
| `--automation include|exclude|only` | Filter on sessions launched by automation. The default keeps every session. |
| `--w-vec` | Override the vector weight in hybrid ranking. The default is 0.35 for queries of at most three words or containing `_`, `.`, `/`, `::`, `--`, a lowercase-to-uppercase transition, or adjacent letters and digits. Otherwise it is 0.7. The MCP search tools use the same default. |
| `--all`, `--ns NAMESPACE` | Search every namespace, or only the named ones. Without them the configured context decides. |

If no query vector can be built, `search` prints `vector search unavailable ... falling back to BM25` to standard error and runs as BM25. Vector search needs [embeddings](configuration.md#embeddings) to be configured.

`bm25-search QUERY` is the direct-connection variant. It takes `--mode all|any|phrase` (default `all`), `--since` as an ISO timestamp, `--limit` (default 20), `--context` and `--json` (the same output as `--format json` before the command name).

`summaries QUERY` searches session summaries the same way as `search`. It takes `--mode`, `--since`, `--limit` and `--w-vec`.

`resume [QUERY]` finds a session by phrase and prints its resume command. It takes `--tag`, `--pick N`, `--limit N` and `--automation`.

## Other reader commands

| Command | What it reports |
| --- | --- |
| `session UID` | The structural timeline of one session. |
| `why SHA` | The session, prompt and CI behind a commit. |
| `touched PATTERN` | Sessions that touched a path. The pattern is a SQL `LIKE` pattern. |
| `commits` | Git commits and pushes made by agents. `--quality` resolves to ground truth, and `--weekly` summarises per repository and week. |
| `tools` | Tool reliability. |
| `usage`, `cost` | Daily token usage, and daily priced cost per namespace, agent and model. |
| `cache` | Weekly cached share of input by harness and model, plus sessions with more than 10 turns and less than 75% reuse (harnesses without cache reporting are left out). |
| `limits` | Rate-limit forecast per window. |
| `hooks` | Hook latency per event and name (Claude Code only). |
| `denials`, `permissions` | User rejections, auto-mode blocks and permission-log prompts, and the denial patterns worth a permission rule. |
| `unused` | Installed skills, plugins and MCP servers, and whether they were used. |
| `routing` | Model routing and sub-agent spawn outcomes. |
| `rules` | Policy-file changes with a before and after effect summary. |
| `changes --host HOST` | Infrastructure actions (`ssh` and remote execution) around a host and time. |
| `ps` | Root sessions that are active now. |
| `threads` | Open threads: unfinished journals, unmerged edits and stale tasks. |
| `week`, `digest`, `lessons`, `wrapped` | Summaries over a period: per day and project, corrections, belief-correction phrases and a year-in-review. |
| `loops`, `loop ID`, `compare IDS`, `outcomes IDS` | Loop runs, one run with its lanes, runs side by side, and JSON run evidence. |
| `task KEY` | Effort on one task key. |

Most take `--since` with the `<N>h`, `<N>d` or `<N>w` form, and `--all` or `--ns` to set the namespaces. Run `agent-history <command> --help` for the options of one command. Some of these, such as `unused` and `denials`, read tables that the [collector](operations.md#collectors) fills, so they have less to report until you run it.

For `commits --quality`, a commit that cannot be matched by SHA can resolve through a pull request event in the same session. The report chooses the nearest qualifying event at or after the commit, or the latest before it, then looks for the earliest default-branch commit in that repository at or after the commit whose subject ends in `(#<number>)`. Views and URL-only lookups do not qualify. A comment or review qualifies only if the same session also created, edited, readied or merged that pull request, enabled auto-merge for it, or recorded its `pr_link`. Without a qualifying event or a matching squash commit, the commit stays unresolved. The repository's default branch must be collected; merge-commit and rebase subjects are not matched by this fallback.

`outcomes IDS` orders recognised pi watch receipts by their command's finish time when `last_observed_at` has a valid time zone. Otherwise it uses the recorded observation time. A later read of an older receipt therefore does not replace a newer pull request outcome when the finish time is available.

`cache` defaults to `--since 7d`. Its weekly rows use UTC weeks. Cached share is cache-read tokens divided by uncached input plus cache-read and both cache-write token counts. Calls without `cache_read` and `<synthetic>` model calls are excluded; compaction calls are included. The low-reuse report counts all turns in each session, while its token totals cover calls in the selected window. The SQL functions also accept an exclusive `until` timestamp.

`rules --similar` compares embedded human and queued prompts with the rule text at each change. It reports the number of matches out of all human and queued prompts, and the rate per 100, for the selected namespaces on each side. Only prompts with embeddings can match, and broad vector searches are approximate and can miss matches. Each side is capped at 5000 matches; a capped count and rate say `at least`, and the rate is rounded down to one decimal place. With no human turns, it prints `no rate`. The window is 14 days on each side by default; set `--days` to change it. An unfinished after window ends at the current time, and the output can show how much of it is covered. The command needs a configured local checkout and query embeddings; see [Privacy and redaction](privacy.md#what-leaves-the-database) for what is sent.

`loop ID` also takes the absolute path of a run's closeout file. `loop ID --spend-by-role` prints the cost table by role, and `loop ID --usage` prints a Markdown usage block. A figure the catalogue does not record prints as `unknown` or `not recorded`, never as 0. The count rules are in [Loop task count precedence](https://github.com/rknightion/agent-history/blob/main/docs/loop-counts.md) and [Completed-loop health observations](https://github.com/rknightion/agent-history/blob/main/docs/loop-health.md), and the definitions are in the [catalogue contract](https://github.com/rknightion/agent-history/blob/main/CONTRACT.md).

For an execution run, a qualifying closeout ends the run. Without one, a later launch on the same root or exact report path ends it; otherwise the recorded end is the root's last event, not proof of completion. A matching Orca worker can link after that last event, but only before a closeout or replacement launch. The worker must also satisfy the identity and task-evidence rules in the catalogue contract.

Run-folder protocols `v5`, `v5.5` and `v5.6` use matching declarations in `AUTHORITY.md` and `CLOSEOUT.md`. The merge count comes from an explicit total in the closeout, or from the collected census when the closeout has no usable total. The collector accepts `census.json` only when its version is 1 and its digest, run name, reconciled coverage and optional whole-run merge count validate. If that file is absent, it counts distinct merged pull requests in the legacy `census.csv`. Either file must be at most 1048576 bytes. An invalid, unreadable, changing or oversized `census.json` supplies no count and does not fall back to CSV. Conflicting collected counts or another run sharing the folder can also leave the census count unknown.

## The efficiency classifier

`agent-history efficiency`, and `ah.efficiency()` and `ah.efficiency_calls()` in SQL, attribute every model call to the event that last changed the agent's state before it:

| Trigger | Meaning |
| --- | --- |
| `user` | A human prompt, a queued prompt, or in a sub-agent a message from its parent. |
| `model` | The previous model call, with no tool result or event in between. |
| `work` | The result of an ordinary tool call. |
| `status` | The result of a status look, such as a list or status call or a shell command classified as reading state. |
| `wait` | The result of a wait that timed out or only slept. |
| `event` | A wait that delivered something, or an event the harness injected. |
| `noop` | The result of an empty or trivial command. |
| `orchestrate` | The result of spawning or messaging an agent, or of arming a wake. |
| `agent_msg` | A sub-agent completion notice. |

Shell classification uses heuristics. For foreground shell calls from Claude Code, Codex, pi, OpenCode and Antigravity, a simple list of recognised test or build commands and recognised status or sleep steps is classified as `work`, for example `git status && just check`. Lists with other steps or shell syntax use whole-command rules, which can classify a command containing work as `status` or `wait`. Codex `exec_command` and `shell` calls use these rules, including shell commands passed as argument arrays.

An elapsed shell wait such as `sleep 1 && gh run view 7` is a `wait` even when the command exits. This also applies to a recognised literal `exec_command` inside a Codex code cell. A Codex `write_stdin` poll with empty `chars` is a `wait` until its result reports a process exit, which is an `event`.

A Codex `wait_agent` result containing `timed_out: false` is an `event`, including when the result is plain text rather than a JSON object.

A root whose calls are mostly `wait` and `status` is polling instead of waiting on events.

Pass `--session UID` to limit it to one session, `--agent-id` for a sub-agent, `--calls` for one row per call, `--context` to choose the namespaces and `--json` for JSON. Without `--session`, `agent-history efficiency` considers at most 200 of the most recently active non-stub sessions with model calls in the selected namespaces. It selects them within a budget of 4000 tool calls from `ah.session_rollup.tool_calls`, skipping any single session that exceeds the budget on its own. It stops when the next session would exceed the remaining budget, ranks the selected sessions by call count, and prints the session count, oldest activity covered and any skipped oversized sessions to standard error. Pass `--session UID` to inspect any other session. The MCP `efficiency` tool uses the same selection.

Exact per-call ordering needs result offsets and Claude record origins that a rebuild populates. Older rows without them cannot establish same-millisecond ordering. A rebuild cannot recover transcripts that an agent has already deleted. See [Operations](operations.md#rebuild-the-catalogue).

## Tag sessions

You can tag a session yourself, for example to follow a project's cost over time. A tag is 1 to 64 characters of lowercase letters, digits and `. _ : -`, starting with a letter or digit, so key-value tags such as `project:example` work. Tags need not be in the vocabulary.

```sh
agent-history tag add <session_uid> project:example --agent claude --by my-script
agent-history tag rm <session_uid> project:example
agent-history tag ls                  # every tag with its session count
agent-history tag ls <session_uid>    # one session's tags
```

- A tag belongs to the root session. A sub-agent's UID tags its root. A sub-agent indexed before its root tags the root UID it recorded, and is refused when it recorded none.
- A session the indexer has not seen yet needs `--agent` (`claude`, `codex`, `pi`, `opencode` or `antigravity`). The tag links itself when the session is indexed, and survives a rebuild.
- `--note` adds a note of up to 500 characters, and `--by` labels the client.
- The enricher never touches manual tags. `find_sessions(tag=...)` in the MCP server and `resume --tag` match them outright.

The `tag` commands write as a narrow `ah_tagger` role that can read sessions and change only the tag table. Once the indexer has applied migration 077, create it as a superuser:

```sh
psql -X -v ON_ERROR_STOP=1 -d agent_history -f src/agent_history/sql/tagger_role.sql
psql -X -d agent_history -c '\password ah_tagger'
```

Then put its connection in `~/.config/agent-history/tagger.env`, or in the file named by `AGENT_HISTORY_TAGGER_ENV`, as PG variables one per line: `PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER=ah_tagger` and `PGPASSWORD`. `--dsn` overrides the file. Keep the file private. Tags appear in `ah.v_session_tags`, and `ah.v_manual_tag_cost_daily` gives each manual tag's root sessions and priced cost per UTC day.

### Topic vocabulary

Generated topic tags come from a controlled vocabulary in `ah.tag_vocab`, which the package does not ship. Load one from a JSON file:

```json
{"work_kind": [{"value": "build", "description": "Writing new code."}],
 "topics": [{"slug": "example-topic", "description": "What the topic covers.", "aliases": ["example"]}]}
```

```sh
agent-history vocab load vocabulary.json
agent-history vocab version
```

Each entry is upserted as active. A row the file no longer lists is deactivated, not deleted. Loading the same file again changes nothing. An optional top-level `notes` string is ignored, and any other key is refused. A malformed file is refused with its position, such as `topics[3].slug`, and never its text. `vocab version` prints the sha256 of the active rows. Both use the writer connection.

## Run SQL

`agent-history sql "<statement>"` runs read-only SQL directly on the server. Several semicolon-separated statements are allowed, psql backslash commands are not, and a failed query exits with status 1. With `--format json`, one query returns an array of rows and several queries return an array of those arrays in statement order. Use queries that can appear in a `FROM` subquery for this format. `agent-history schema` lists tables, views and functions. The [MCP server](mcp.md) offers `sql` (limited to one read-only statement) and `schema` tools.

The search and report commands are SQL functions you can call yourself:

| Function | Purpose |
| --- | --- |
| `ah.search(q, namespaces, since, lim, mode, classes, automation)` | BM25 over message text. `mode` is `all`, `any` or `phrase`. |
| `ah.hybrid_search(q, qvec, namespaces, since, lim, w_vec, classes, automation)` | Reciprocal rank fusion of message BM25, tool input and output BM25 and message-chunk vectors. A NULL `qvec` means BM25 only. |
| `ah.find_sessions(q, namespaces, lim, automation, tag)` | Sessions that match a phrase or tag. |
| `ah.session_timeline(...)` | The timeline behind the `session` command and tool. |
| `ah.why(sha_prefix[, namespaces])`, `ah.who_touched(path_like, lim)` | Commit provenance, and sessions that touched a path. |
| `ah.recent_loops(repo, lim)`, `ah.active_sessions(minutes)`, `ah.infra_actions(...)` | Loops, running sessions and remote actions. |
| `ah.weekly_cache_share(since, namespaces, until)`, `ah.low_cache_sessions(since, namespaces, until)` | Weekly cached input share by harness and model, and sessions over 10 turns with under 75% reuse (omitting harnesses without `cache_read`). |
| `ah.efficiency(namespaces, session_uid, agent_id)`, `ah.efficiency_calls(...)` | The efficiency classifier. |

Some examples:

```sql
-- Sessions per namespace and agent.
SELECT namespace, agent, count(*) AS sessions
FROM ah.session
WHERE NOT is_stub
GROUP BY namespace, agent
ORDER BY sessions DESC;
```

```sql
-- Model calls per day and model over the last week.
SELECT date_trunc('day', c.ts) AS day, c.model, count(*) AS calls
FROM ah.llm_call c
WHERE c.ts >= now() - interval '7 days'
GROUP BY 1, 2
ORDER BY 1 DESC, 3 DESC;
```

```sql
-- Compactions in the last week: how each was made, the context it dropped and what the request cost.
-- For pi, post_tokens is the context of the next call (post_tokens_source = 'next_call').
SELECT c.ts, c.agent, c.method, c.pre_tokens, c.post_tokens, c.post_tokens_source,
       c.dropped_tokens, c.call_cost_usd
FROM ah.v_compaction c
WHERE c.ts >= now() - interval '7 days'
ORDER BY c.ts DESC;
```

```sql
-- BM25 search over one namespace for the last 30 days.
SELECT ts, namespace, session_uid, message_class, round(score::numeric, 3) AS score, snippet
FROM ah.search('flaky test', ARRAY['claude-local'], now() - interval '30 days', 20, 'all');
```

```sql
-- Sessions that spend most of their calls waiting or looking at status.
SELECT session_uid, role, calls, wait_calls, status_calls, poll_share
FROM ah.efficiency(ARRAY['claude-local'], NULL, NULL)
ORDER BY calls DESC
LIMIT 20;
```

The [catalogue comparison queries](https://github.com/rknightion/agent-history/blob/main/docs/catalogue-queries.md) in the repository are longer examples that compare recorded telemetry with the catalogue's own classification.

### Keys that survive a rebuild

A rebuild reassigns surrogate ids such as `session.id` and `message.id`. Key anything you keep outside the catalogue on natural keys:

| Object | Natural key |
| --- | --- |
| session | `(agent, session_uid, agent_id)` |
| message | `(agent, event_uid)` |
| tool call | `(agent, call_uid)` |
| model call | `(agent, response_id)` |
| turn | the session key plus `turn_key` |

`message.seq` is deterministic from the source position, so a rebuild reproduces it. After a `kind = 'rebuild'` row in `ah.change_log`, page any cursor again from 0. The [catalogue contract](https://github.com/rknightion/agent-history/blob/main/CONTRACT.md) has the full table.

!!! note "Namespaces are not filtered in SQL"
    A context only scopes the search commands. Your own SQL reads every namespace unless you filter it, for example with `WHERE namespace = ANY(...)`.
