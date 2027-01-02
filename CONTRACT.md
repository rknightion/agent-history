# Catalogue contract

What the agent-history catalogue (Postgres schema `ah`) stores, what it guarantees and what it does
not. Code that writes the catalogue follows this file; code that reads it can rely on it.

## Content policy: everything, unredacted

**The catalogue stores full tool input and output, system prompts and every other piece of text the
transcripts contain, unredacted.** That includes prompts, replies, reasoning text where the harness
recorded it, sub-agent briefs and reports, compaction summaries, harness-injected text (system
prompts, reminders, instruction files, hook output, command and skill bodies), the complete input
and output of every tool call, and textual attachments. If an agent read a secret from a file or
printed one in a command's output, the secret is in the catalogue.

- Content lives in `ah.message.text`, `ah.tool_io` (`input_text`, `output_text`, `stdout_text`,
  `stderr_text`, `result_json`) and `ah.attachment.text`.
- The parsers and the loader never redact, omit or scrub content. Privacy is the operator's call:
  choose which agent homes to index, who can reach the database, and which namespaces each reader
  searches.
- Binary payloads (images, documents) are metadata only: `tool_io.output_parts` and
  `ah.attachment` keep type and size, never the bytes.
- `detail` and `meta` JSON columns hold structure and scalars, not content. Non-virtual Claude
  `REPL` `ah.tool_call.meta` rows may additionally store a bounded (at most 200 characters),
  whitespace-collapsed, secret-redacted `description` alongside statically extracted
  `inner_tools` and `cmd_verbs` (and leading `cmd_verb`), never raw `REPL` `code`. On
  `ah.permission_log`, all denied tools may store that bounded, secret-redacted `description`
  plus validated `agent_type` and `session_uid` identifiers, while `inner_tools` and `cmd_verbs`
  apply to `REPL` calls; raw command arguments, `REPL` code and `target` text are never stored.
- Embeddings are off by default. When enabled, the corpus embedder sends chunks of `human_prompt`,
  `queued_prompt`, `assistant_text`, `subagent_brief`, `subagent_report` and `compaction_summary`
  messages; session-summary title/objective/narrative text; and failed `tool_call`/`tool_op`
  `error_excerpt` text. Each chunk includes a class/type header and a cwd basename (or namespace when
  absent; session summaries use the project basename). Regex-matched secret-shaped spans are replaced
  with `[REDACTED]`; other sensitive text is not scrubbed. The stored text remains unredacted.
- Enrichment is off by default. When enabled, `agent-history enrich` sends each settled root session
  of the `[enrich]` namespaces to the configured OpenAI-compatible endpoint, packed from its
  `human_prompt`, `queued_prompt`, `assistant_text`, `compaction_summary` and `interrupt_marker`
  messages and its tool calls (names, failed calls' `error_excerpt`, and the stored result of each
  `AskUserQuestion` and `request_user_input` call, which holds the owner's answer), with the
  namespace and working directory. Sub-agent sessions, reasoning and other tool input and output are
  not sent. The embedder's regex-matched secret spans become `[REDACTED]`; other sensitive text is not
  scrubbed. Summary requests carry `store: true`, so the provider retains them; the Decisions
  request documents no such field and sends none.
- Embed run failures expose `agent_history_embed_last_failure_reason{reason="..."} 1` alongside
  `agent_history_embed_run_success 0`. The only reason labels are `auth` (401/403),
  `billing_quota` (402 or a 429 with a fixed structured quota/billing code), `rate_limit` (other 429),
  `route` (404), `provider_error` (5xx), `network` (status 0/408), and `other`. The recognised 429
  `error.code` or `error.type` strings are `insufficient_quota`, `billing_hard_limit_reached`,
  `billing_not_active` and `quota_exceeded`. Free-text messages never determine quota. The bounded
  reason is retained in catalogue metadata across failed runs and omitted from the snapshot after
  success. Labels never contain response bodies, status text, URLs or input text. Existing embed
  metric names, labels and help text are unchanged.
- `ah.embed_failure` holds inputs whose latest embedding attempt failed and that have no vector
  yet. Its lifecycle, in every successful batch and once at the end of every embed run:
  - A row whose input now has a vector is deleted unconditionally, even while vector GC would
    skip: a vector proves the input no longer fails, whatever state `ah.chunk` is in. A successful
    batch deletes its own rows at once.
  - A row that no chunk references and that no retry has touched for a day is an orphan and is
    deleted, but only when vector GC's guards allow it (`gc_skip_reason`, including its backlog
    test): never while a rebuild is in progress or while `chunks_reset_at` is missing, unparseable
    or under 7 days old, because an emptied `ah.chunk` makes every row look orphaned. The prune
    runs after the embed pass and skips with `backlog_pending` unless the pass drained the backlog
    (a pass stopped by a token cap, a stop request or a no-progress break did not), so a capped
    input still awaiting its re-chunk keeps its attempt count however slow the refill. The skip
    is logged with its reason.
  - A permanently failed input stays while its chunk references it.
  Both `agent_history_embed_failed_inputs` publications count every remaining row.
- Metric families are published only over OTLP, by the periodic indexer's metric collection
  (service `agent-history-index`). The package serves no metrics endpoint and writes no Prometheus
  textfile for a scraper; the worker run snapshots under `/var/lib/alloy/textfile-agent-history` are
  an internal hand-off read by that collection.
- Completed-loop health gauges select the latest finished loop per canonical repository and root
  harness, with exactly `repo` and `harness` attributes and no loop/session identity labels.
  Missing evidence removes a sample rather than publishing zero or retaining an older known field.
  Root timing requires complete persisted pi assistant request coverage; compaction and lane time
  are excluded. Questions, parks and ratification mentions are approximate root-text heuristics,
  not authoritative owner actions. See [completed-loop health](docs/loop-health.md) for window,
  coverage, count and cost definitions and the sampling limitations.

Treat the database like the transcript directories it was built from: local, access-controlled,
and never exposed to a network you do not trust. There is no row-level security.

Registering the MCP server gives the connected agent read access to every database row, including
stored tool inputs/outputs and secrets captured in transcripts. Its connected model provider may
receive that content when the agent includes returned tool results in its context. Contexts do not
limit the `sql` tool. If embeddings are enabled, hybrid MCP `search` sends the raw query (up to 12,000
characters, without redaction) to the configured embeddings endpoint; BM25-only search does not.
Setting `AGENT_HISTORY_EMBED_ENV` also enables the legacy query-embedding provider, even when
`[embedding]` is disabled. Hybrid/vector reader searches and hybrid MCP `search`/`search_summaries`
then send up to 12,000 unredacted query characters to that environment file's provider endpoint.

## Derived data

Everything except the collector tables is derived from the transcript files, which stay the
authority. `agent-history rebuild` empties the derived tables and re-reads every configured source.
With a source map it can only re-read what the agent homes still hold: if an agent has deleted old
transcripts (Claude Code removes sessions older than its `cleanupPeriodDays` setting), a rebuild
loses them. Keep your own copies if you want history to survive that.

Not truncated by `rebuild`: `ah.change_log`, `ah.refresh_log`, `ah.embedding` (a paid cache keyed by
model and input hash) and the collector tables (`git_commit`, `git_commit_file`, `ci_run`,
`backlog_task`, `backlog_done_event`, `backlog_done_scan`, `collector_mutation_audit`, `task_prefix`,
`installed_feature`, `permission_log`, `loop_receipt`, `loop_run_metadata`, `loop_state`), the
enrichment tables (`session_summary`, `session_topic`, `tag_vocab`, `enrich_failure`, `enrich_call`), the
owner-written `session_manual_tag` (migration 077) and the operator-written `live_loop_tasks_scope`.
`session_summary` and `session_topic` carry a `session_id` that rebuild clears and relinks by natural
key; `tag_vocab`, `enrich_failure`, `enrich_call` and `session_manual_tag` have no `session_id` and
need no relink. `session_manual_tag` is owner data that no transcript can regenerate.

### Rebuild reader boundary

Before a destructive rebuild, the operator must stop admission and drain every consumer's whole
logical read. This includes admitted jobs, buffered transcript pages and parent-pagination cursors,
not just active SQL statements or database connections. Stop all consumer processes and prevent
automatic restart throughout the transition. Resume with fresh processes only after the complete
rebuild succeeds. Existing requests carry no generation expectation, so the catalogue cannot detect
an old admission or cursor reused after completion. Draining is an operational precondition, not a
boolean claim the loader can independently verify.

`ah.v_session_state` preserves its existing columns but hides all rows while
`ah.meta.rebuild_in_progress` is present. The existing five-argument `ah.session_events` preserves
its arguments and result columns, and raises SQLSTATE `55000` while marked, including for missing
sessions and empty pages. A marker has no age expiry. This prevents incomplete projections from
invalidating cached owner state and prevents transcript pages from reporting a partial successful
completion. These guards do not fence arbitrary direct table reads or every search function.

Rebuild freezes a strictly readable inventory before destructive preparation and verifies that
every retained transcript/artifact produced its source row before reopening. Optional progress
sidecars keep their existing bounded validation/skip behaviour. The current SQL guards are applied
before the marker commits atomically with destructive preparation. The outer writer lock remains held
through source loading, post-passes, retained-summary relinking and BM25 index creation. Only their
complete success removes the marker. `chunks_reset_at` records both destructive chunk reset
and successful completion, preserving the paid-cache garbage-collection grace period. Source errors, a lock-held
load, post-pass/relink/index failure or an exception retain the fence. A pre-destructive refusal
leaves the existing generation and any existing marker unchanged. Incremental indexing or manual
index creation never clears a failed rebuild's marker: correct the failure, keep consumers stopped,
and run a complete source-preserving rebuild. Never remove the marker to reopen a partial load.

The reader-boundary proofs in `tests/test_rebuild_generation_boundary_pg.py` read only these two
surfaces as `ah_reader`. They cover the old, marked, failed and completed generations and a paged
read admitted before the marker that resumes from its cursor after completion. With unchanged
sources that resumed read equals a single-generation read, because `seq` is deterministic; with
changed sources it does not, which is why the drain above remains the operational precondition.

### Prompt reclassification

`agent-history reclassify-prompts` corrects stored `human_prompt` and `queued_prompt` rows that an
older prompt classifier left unsplit (harness wrappers and legacy peer envelopes), without a
rebuild or a parser-version change. It selects Claude and Codex sessions whose stored prompt text
the current classifier would split, and any Claude, Codex, pi, opencode or antigravity session whose
stored prompt origin disagrees with the configured `automation_prefixes` (a typed, pasted or skill prompt that
now matches, or an `automation` prompt that no longer does). It then reparses every source contributing to them from byte zero
in one transaction under the writer lock, followed by the post-pass. Readers see the previous
complete rows or the new complete rows, never a partial transcript, and the rebuild marker is not
used. Session human-activity bounds are reset before the reparse so they are recomputed. Each
reparsed session gets a `content` change-log row; its `content_fingerprint` changes only when a
lossless split adds a row. It refuses before writing while a rebuild is marked, while another run
holds the lock, or when a required source is missing, unreadable, not fully indexed, indexed by
another parser version or no longer matches its indexed prefix. `--dry-run` reports counts only. A second run finds nothing to do.

## Namespaces and contexts

Each source is a namespace `<agent>-<profile>` (`claude-local`, `codex-client`, `pi-lab`). Every
session, message and tool I/O row carries its namespace. A context is a named search scope (a set of
namespaces) in the config; search functions take a namespace list and the MCP server passes the
selected context's list. Contexts are not access-control boundaries: the `sql` tool is not filtered,
and any reader granted SELECT on these tables can read every row. Use separate databases for real
separation. Different reader roles on this shared schema do not isolate contexts without additional
row-level security or table-level partitioning, neither of which this package implements.

A namespace named `<agent>-standalone-<machine>` holds one machine's files, and its sessions and
source files carry that machine. A shared namespace (any other name) can hold several machines'
uploads in one tree, so its `source_file.machine` and `session.machine` come from a host sidecar
when one is present: `<transcript stem>.host.json` in the same directory as the transcript, in
either tier (`s.jsonl` has `s.host.json`, `ses_a.v2.jsonl` has `ses_a.v2.host.json`). It holds
exactly `{"version": 1, "machine": "<name>"}`, the name lowercase letters, digits and hyphens. A
missing, linked, oversized or malformed sidecar leaves the machine NULL, as before, and a sidecar
never overrides a standalone namespace's machine. Sidecars are not source files. `source_file.machine`
is set when the row is created; `session.machine` keeps the first machine written (`COALESCE`).
A sidecar that appears after its transcript was indexed is picked up by the next refresh: for a shared-namespace
source whose `machine` is NULL it sets `source_file.machine` and fills `session.machine` where NULL for the
sessions the source feeds (through `message`, `llm_call`, `session_event` and `turn`), without a reparse. A
machine already set is never replaced, and a changed sidecar does not move it; `rebuild` reads the sidecars again.

## Roles

`sql/roles.sql` creates `ah_writer` (owns schema `ah`, runs the indexer,
`paradedb.enable_aggregate_custom_scan = off`) and `ah_reader`
(SELECT only, `default_transaction_read_only = on`, a 60 s statement timeout). The MCP server checks
the role on every connection and refuses a superuser, the owner or a member of the owner of the
schema or any of its tables, a role with INSERT/UPDATE/DELETE/TRUNCATE on any `ah` table or CREATE
on the schema, a member of `pg_execute_server_program`, `pg_write_server_files` or
`pg_read_server_files`, and a role whose default transactions are not read-only.

`sql/live_loop_tasks_role.sql`, run as a superuser after `roles.sql`, creates `ah_loop_tasks`
for a consumer that calls `ah.live_loop_tasks` for named repositories and must read nothing else: LOGIN without a password
(set one with `\password`), `default_transaction_read_only = on`, a 30 s statement timeout,
CONNECT on the database, USAGE on schema `ah` and EXECUTE on that function and on
`ah.live_loop_detail` (migration 044). It holds no
privilege on any table, view or sequence and is a member of no role. It may still execute
other `ah` functions through the default PUBLIC grant, but those run with the caller's rights and
fail on the first table they read. The script is idempotent, grants EXECUTE whether it runs
before or after migrations 043 and 044, and fails if the role can reach any `ah` relation or column, for
example through a grant to PUBLIC. psql's `-v repo=owner/repo` adds that repository (lowercased) to
the role's scope; it needs migration 043 applied and is run once per repository. Without the
variable the script adds no scope, and the role can then call the function for no repository.
Scope is keyed on the login role exactly: membership of `ah_loop_tasks` does not confer its scope.

`sql/tagger_role.sql`, run as a superuser after `roles.sql` and migration 077, creates `ah_tagger` for
`agent-history tag`: LOGIN without a password (set one with `\password`), a 30 s statement timeout,
CONNECT on the database, USAGE on schema `ah`, SELECT on `ah.session` and SELECT, INSERT and DELETE
on `ah.session_manual_tag`. It holds no other privilege on any `ah` table, view or sequence (no
UPDATE or TRUNCATE on the tag table, and no write on `ah.session`), and is a member of no role. The
script is idempotent, refuses to run before migration 077, and fails if the role can reach any other
`ah` relation or column or more than those privileges, for example through a grant to PUBLIC. The
reader role and the MCP server stay read-only: they read manual tags but never write them.

## Schema changes

`sql/baseline.sql` is the squashed schema (schema_version 1), applied once to a database without
schema `ah`. Later changes are numbered files in `sql/migrations/`, applied once each and recorded in
`ah.meta` as `migration:<file>`. `analytics.sql`, `search.sql`, `structure.sql` and
`efficiency.sql` hold views and functions and are re-applied whenever their content changes. A
breaking change bumps `schema_version` and is rebuilt into a new schema, not altered in place.
A new transcript file role widens `source_file_file_role_check` in its own migration (060 for the
OpenCode native roles, 069 for `antigravity_raw`), replayed on fresh init because the baseline dump
keeps the older check.

## Stable keys

Surrogate ids (`session.id`, `message.id`, `tool_call.id`, ...) are reassigned by a rebuild. Key
anything you keep outside the catalogue on natural keys:

| Object | Natural key |
|---|---|
| session | `(agent, session_uid, agent_id)`: Claude main `(claude, sessionId, '')`, Claude sub-agent `(claude, parent sessionId, agentId)`, Codex `(codex, thread id, '')`, pi `(pi, header id, '')`, OpenCode native `(opencode, session id, '')` for every session, child sessions included, Antigravity raw `(antigravity, conversationId, '')` for every conversation, lanes included |
| message | `(agent, event_uid)` |
| tool_call, tool I/O of a call | `(agent, call_uid)`; `tool_io.io_uid = call_uid` |
| tool_op, tool I/O of an op | `(agent, item_uid)`; `tool_io.io_uid = 'item:' \|\| item_uid` |
| llm_call | `(agent, response_id)` |
| turn | session key + `turn_key` |
| subagent_spawn | `(agent, spawn_uid)` |
| hook_event, compaction, cost_state | `(agent, event_uid)` |
| attachment / file_touch | `(agent, attachment_uid)` / `(agent, touch_uid)` |
| loop_run | `launch_uid` |

`message.seq` and `tool_*.seq` are deterministic from the source position, so a rebuild reproduces
them; after a `kind = 'rebuild'` row in `ah.change_log`, re-page any cursor from 0.
`message.content_sha256` is the sha256 of `text` as stored (UTF-8, NUL characters dropped).

## Content model

- `message.message_class`: the conversation classes `human_prompt`, `queued_prompt`,
  `assistant_text`, `subagent_brief`, `subagent_report`, `compaction_summary`,
  `task_notification_summary` (`ah.conversation_classes()`), plus `reasoning`, `system_prompt`,
  `system_reminder`, `context_injection`, `hook_output`, `command_expansion`, `skill_body`,
  `local_command_output`, `agent_message` and `interrupt_marker`. `detail.source` names the
  attachment type, tag or pi custom message type. Codex desktop ambient UI context (a
  `function_call_output` in the `agent` namespace with no `call_id`) is `context_injection` with
  source `ambient_output` and `detail.tool` naming the output; an unchanged repeat of the same
  output name in a thread is not stored again.
Complete reserved harness wrappers carried inside user prompt text are split into separate classed
rows with source and `text_start`/`text_end` character offsets. A non-blank human remainder keeps
one prompt row and its existing `event_uid`; whitespace-only remainder is retained on injected
rows rather than classified as a human prompt. Top-level code-fenced, Markdown-quoted, inline,
unknown and incomplete markup remains human text. Fenced and Markdown-quoted literal tags inside
an unambiguously complete reserved wrapper inherit its outer class without defining its boundary.
Recognisers do not guess away provenance; stored content is retained losslessly. Updated parser versions require retained transcripts to be re-parsed or rebuilt before
historical search and class counts reflect this boundary.

A pi session or lane file, an OpenCode native export or hooks file, or an Antigravity raw file,
indexed under an older parser version is purged and reparsed from byte zero on the next refresh
(`parse_issue` kind `parser_reparsed`), once the whole file reads back.
pi artifact files replay from version `6` to `6-links1` in place, and pi progress files are outside
this check. Any other indexed file whose parser version changed is refused (`status = 'error'`, kind
`parser_upgraded`) until `agent-history rebuild`.

Incomplete final records retain their original bytes and indexed offsets. A bounded, stable read
of at most 1 MiB may diagnose an entirely NUL-filled tail as `nul_tail`, with only a byte count
in the diagnostic. Classification is checked again on each partial-source pass; historical issues
remain while the current byte count clears when the observation changes. Mixed, changing or oversized tails remain
actionable. `agent_history_lag_bytes` always includes all unindexed bytes. Separate NUL-tail and
actionable-lag metrics distinguish damaged padding from records the indexer can still process.
Source tier and archive-availability metadata refresh even when no complete new record is parsed,
without advancing parser state or the last indexed-content timestamp. Zero actionable lag does not
assert that damaged source content has been recovered.

Configured incremental indexing observes `cold_sources` only for files admitted by its hot
inventory. It never admits cold-only files or reads cold transcript content. An hourly metadata
census (also on mapping changes) refreshes existing archive availability in one transaction;
new and partial sources receive targeted observations each pass. Unchanged indexed sources use
cached availability between censuses. Missing or unreadable namespace roots are unknown and retain
prior observations, with a bounded run diagnostic; verified missing children and symlinks are not
available. These are last observations, not a guarantee that an archive mount is currently healthy.
Directory traversal uses bounded, no-follow directory handles. If the namespace root disappears or
changes identity during observation, that namespace's results are discarded as unknown. Removing a
configured cold mapping retires its census cache, including when the final mapping is removed;
filtering hot sources does not retire other configured mappings. Parser offsets, state and
indexed-content timestamps do not advance for availability updates.

- `message.prompt_origin` on prompts: `typed`, `pasted`, `slash_command`, `skill`, `local_command`,
  `launch_message` (a loop root's launch prompt), `automation` or `agent_message`. `automation` is a
  human or queued prompt whose text, after leading whitespace, starts with one of the operator's
  `[classification] automation_prefixes` (empty by default). Precedence: `launch_message`, then
  `automation`, then `pasted`, then `typed`. It is not genuine owner text: `ah.is_genuine_prompt` is false for
  it, so `first_human_at`, `first_prompt_*`, `human_prompts`, friction, corrections and orchestration
  ignore it. All parsers (Claude, Codex, pi, opencode and antigravity) apply it; the prefix list is
  not part of the parser version, so after changing it run `agent-history reclassify-prompts`.
- `ah.session.launch_kind` (`'automation'` or NULL): set on a root session whose first human prompt (the
  earliest genuine or automation prompt) has origin `automation`, inherited by every session that
  names it as `root_session_id`, and cleared when that stops holding. It is computed in the
  structure post-pass with the orchestration columns and shown in `ah.v_session_orchestration` and
  `ah.v_session_summary`.
- `ah.tool_io`: one row per call (`kind = 'call'`) and per Codex executed operation (`kind = 'op'`),
  with the text columns above, `*_truncated` when the source truncated it, and `*_bytes` /
  `*_sha256` of each stored text.
- `tool_call.error_class` on failed calls: `denied`, `timeout`, `interrupted`, `validation_error`,
  `not_found`, `permission`, `network`, `nonzero_exit`, `tool_error`, `fake_cell_wait` (a Codex
  code-mode wait on a cell id the session never returned) or `other`, with `error_excerpt`.
- `tool_call.refusal_code` records a recognised first-line refusal from a supported run tool.
  It is independent of `error_class`. See [run-tool refusals](#run-tool-refusals) for coverage.
- `tool_call.guard_code` records an allowlisted `[guard:<id>]` pre-tool guard denial from a verified
  harness denial envelope. It is independent of `refusal_code` and `error_class`. See
  [guard codes](#guard-codes).
- `session.agent_type` is the child's type with `agent_type_source` `explicit` (recorded in the
  child or its exact spawn request) or `default` (the request omitted it and the harness default is
  known). Display names never supply a type.
- pi: a `codemode` tool result carries `nestedCalls`, the tools its script ran. Each nested call is its
  own `tool_call` and `tool_io` row with the source's id (`<parent id>/<n>`), the parent's turn and
  window, `meta.nested_in` naming the parent, and the arguments exactly as recorded (a call whose
  arguments the source left out for size has an empty, truncated input). No file touch, artifact or
  git event is derived from a nested call.
- pi top-level tool results use the recorded boolean `isError`. A missing or invalid flag leaves
  `is_error` and `outcome` NULL unless a bash exit code establishes the outcome. For bash, a
  non-zero `details.exit_code` establishes failure even if the flag is false; zero never cancels
  an explicit error. If no valid structured code is present, a bash error can supply a code via
  the native `Command exited with code N` trailer. The parser requires the exact final status
  after a blank line in a single text part of a matching bash result with `isError: true`.
  An ordinary successful result without a recorded code stays successful with NULL `exit_code`;
  it is not assigned zero. Output and result details are retained unchanged. The next index of a
  readable older pi session or lane file reapplies these rules from its source, not from stored
  output alone. Rows whose source is no longer available are not repaired by this change.
- Claude Code, Code Mode: a tool a REPL script ran is recorded as a client-written assistant message
  (top-level `isVirtual`, model `<synthetic>`, zero usage, one `tool_use` whose id starts `repl_`) and
  a virtual result. It is not a model call: no `llm_call` row, response line count, model switch or
  turn change. The call is still a `tool_call` and `tool_io` row like any other, with an empty
  `response_id`. Any text or thinking such a record holds is still indexed as messages. A `<synthetic>`
  message without the flag is also left out when it holds nothing but `repl_` tool uses; a record with
  text or thinking, and every other `<synthetic>` record (API errors, notices), stays an `llm_call` row.
  Migration `055_drop_code_mode_model_calls.sql` removes the rows older parsers made (a `<synthetic>`
  row that is no API error, whose response held a `repl_` tool call and whose record has no message
  rows), empties that call's
  `response_id` and queues the sessions for a new rollup. The parser version is not bumped: a Claude
  parser upgrade stops every indexed source until a full rebuild.
- Claude Code, Code Mode links: the inner call's record names no parent, so `meta.nested_in` (the REPL
  call's id, as for pi) comes from the `data-flow-records` records, whose items hold `tool_use_id`
  (the REPL call), `inner_call_index` and `tool_name`. Records repeat, can come before or after
  their call and can be missing, so a call is paired with the oldest unpaired record of the same tool
  whose REPL call the session had shown by the time the call arrived (lowest index of that REPL call
  first), and a record with no such call waits for one. Nothing pairs, and so nothing links, when
  the REPL call was never seen in the session, when two records disagree on a slot's tool, when the
  records are malformed or absent, or when a `data-flow-incomplete` record arrives (calls and records
  still waiting are dropped). When more calls or records wait than the parser keeps, all of them are
  dropped and every REPL call seen up to then is cut off from later records: overflow gives no link,
  never a wrong one. A call linked later than it was written is updated, never duplicated.
  Calls recorded before this rule are not linked until their session is reparsed by a rebuild.
- Claude Code, Code Mode action context: non-virtual `REPL` calls extract static `inner_tools`,
  `cmd_verbs` (and leading `cmd_verb`), and a whitespace-collapsed, secret-redacted `description`
  (at most 200 characters) into `ah.tool_call.meta` without bumping `PARSER_VERSION_CLAUDE`.
  Call-side keys merge with result-side `permission_*` metadata whichever half arrives first. A
  one-off pass in `post_passes` gated by `ah.meta.repl_context_backfill_v1` backfills missing keys
  on retained denied Claude `REPL` calls from `ah.tool_io.input_text` without a rebuild, leaving
  `ah.tool_io` unredacted.
- pi: children of a pi-subagents run are linked to their parent by path; archived
  `subagent-artifacts/*_transcript.jsonl` copies pair a run id with the child's response id and are
  indexed as evidence only (no messages or model calls). Both direct run-id directories and
  legacy `run-<index>` children under a root session directory establish nested lineage. A child whose
  header `parentSession` names a file with no uid in its basename (a lane's own `run-0/session.jsonl`)
  gets `parent_session_uid` from the session whose indexed file path ends with that path. The first
  pass resolves every child and records `ah.meta.pi_lineage_converged_v1`; later passes resolve only
  the families of changed sessions, so a parent that arrives late still links its children. Explicit
  agent names from retained spawn/artifact metadata, including `-low` agents, supply lane roles;
  directory names and timing alone never choose an agent type.

### Run-tool refusals

`ah.tool_call.refusal_code` is nullable text (migration `065_run_tool_refusals.sql`). It holds
only a code from the [per-tool allowlist](src/agent_history/run_refusals.py), which admits codes
from the help for `run-check`, `run-drive` and `run-coordinator`. It does not hold arguments,
output or refusal text. The normal unredacted `ah.tool_io` payload and the existing error
classification are unchanged.

The projection needs a directly attributable invocation. The first form is a single literal
invocation with a bare name or path and a failed result. The second is a command sequence that
names exactly one run tool as a command word, with a quote, heredoc and substitution aware split
on `;`, `&&`, `||`, pipes and newlines. Every command before the tool must be silent (a
variable assignment, `cd`, `set`, `export`, `test`, `mkdir` and similar, or one that writes its
standard output to a file). The tool may sit behind one `timeout`, `env`, `time` or `command`
wrapper and a `~/` or `$HOME/` path, and may head a pipeline; it may not be a pipeline sink, sit in a
loop, group, subshell or substitution, or run in the background. A tool that is not the last command
must have run: only `;` or a newline may precede it, and no other command may mention `refused:`.
Every command after it must be silent or be `date`, `wc`, `pwd`, `sleep`, `echo`, `printf`, `true` or `:`;
a `head` with no file operand may also trim the tool's own pipe. Anything else (`cat`, `tail`, `grep`, a script)
could print an older refusal line, so the row is left uncoded. A command that runs a substitution
(`$(`, a backtick or `<(`, `>(` outside single quotes) is never silent, before or after the tool. A `>` inside
quotes is output text, not a redirection. In a sequence the call's status
is the last command's, so the status is ignored unless the tool is the last command: the producers
print `refused:` only on a failing path, and the anchored first line is the evidence. It accepts
captured first lines in stderr, stdout and combined output,
removing only known harness framing. Each line must start `refused: <code>: <text>`; no search
through later lines is performed. First-line refusals that disagree, are uncoded, or have a code
unknown to that executable cannot produce a value. Truncated I/O, a successful or non-terminal
result and a timeout, interruption or denial do not supply a code. Command substitutions in the
tool's own command, scripts that call a run tool internally and other unsupported command forms
are not inferred.

Supported evidence is Claude-shaped `Bash`, pi `bash` / `functions.bash`, a pi `watch_process`
whose native result proves its tail is complete, Codex `exec_command` with a recorded nonzero
process exit (framed output or matched native end event), and native OpenCode `shell`. Async
`watch_start`, later polls and Codex operation-only rows are not correlated into a call. NULL
means no attributable, recognised code, not success and not evidence that no refusal occurred.

The migration queues retained candidate calls starting at `2026-12-02 17:13:57 UTC`, the
producer landing, for the next successful refresh. Migration `067_run_refusal_sequences.sql`
queues the still uncoded candidates again, so history is reclassified for command sequences.
Migration `073_run_refusal_and_guard_code.sql` requeues still uncoded post-rollout candidates
(including Antigravity `run_command`) when admitting `run-check` (`return-invalid`,
`invalid-loop-md`, `invalid-state`) and `run-coordinator` (`no-runnable`, `at-ceiling`).
Migration `091_workflow_refusal_codes.sql` requeues uncoded candidates under the same rules for
`run-check` (`recipe-refused`, `rate-limited`) and `run-drive` (`privacy-finding`, `rate-limited`).
The transactional work queue recomputes appends and I/O changes, and a rebuild reprojects retained
source evidence with the same cutoff. No parser version changes or transcript replay are required
to backfill stored I/O. Missing calls and unsupported or uncaptured result shapes cannot be
recovered. Coverage reports should state the date window, count NULLs separately for their
selected direct invocations, and not add old prose or unobserved calls to the refusal count.

### Guard codes

`ah.tool_call.guard_code` is nullable text (migration `073_run_refusal_and_guard_code.sql`),
projected separately from `refusal_code` by `guard_codes.py`. It stores only a closed, public-safe
guard id from the canonical `[guard:<id>] <reason>` denial prefix (`staging`, `backlog`, `pr-body`,
`gh-leak`, `bash-validator`, `agy-lane`, `agy-unattended`, `opencode-lane`, `loop-lane`,
`loop-root`, `loop-hook`, `loop-rule`). It never stores arguments, output or denial text.

To prevent false positives from shell output, stderr, user-quoted text or ordinary non-zero command
exits, projection requires a verified pre-execution harness denial envelope with no recorded process
exit code, no shell stdout/stderr, non-MCP tool family, and non-truncated, non-timeout,
non-interrupted, non-deadline-hit state:

- Claude Code: a non-user, non-auto-mode denial (`outcome = 'denied'` or qualifying
  `denial_kind`), or an explicit `PreToolUse:<Tool> hook error:` envelope.
- Codex: a `Command|Tool|Tool call blocked by PreToolUse hook:` prefix on a direct tool call with
  no framed process exit, a `Script failed ... Script error:\nCommand|Tool|Tool call blocked by
  PreToolUse hook:` envelope on `exec`, or an explicit denial.
- pi: an errored or denied call with empty/absent structured `details` and no executed-command
  trailer (`Command exited with code`, `Command timed out`, `Command aborted`, or `watch_process`
  frame).
- OpenCode: a `permission.rejected` denial or a structured `result_json.error.message` error
  without completed/exit metadata.
- Antigravity: a `tool call denied by pre-tool hook:` envelope in `result_json.error` and/or
  `output_text` (or legacy Claude-shaped hook denial).

When both structured `result_json` and `output_text` carry denial envelopes, they must agree on the
same allowlisted code. Oversized (`> 16384` characters) `output_text` or `result_json`, and
malformed structured `result_json`, fail closed rather than being clipped or treated as absent.
NULL means no attributable recognised guard denial.

### Review carry attestations

`ah.v_review_carry` (migration `066_review_carry_view.sql`, replaced by
`071_review_carry_agy_run_command.sql` and `081_review_carry_agy_exit_code.sql` to read
Antigravity's `run_command` and its `CommandLine` beside the legacy `Bash` shape and require
explicit exit 0 proof) reads retained `run-drive carry-review`
results in place. It returns `repo`, `pr`, `old_sha`, `new_sha`, `reason`, the natural session key
(`agent`, `session_uid`, `agent_id`) and `ts` (recorded call completion). The reason is a decoded
producer-attested string, not independently verified or redacted. The view exposes no raw tool I/O,
changes no grants, and needs no transcript reparse or rebuild.

Only attributable, completed, successful literal shell calls qualify. The view checks whole
lines in stdout, stderr and combined output, collapsing copies of the same line within one call
and excluding ambiguous or malformed evidence. It accepts bounded complete pi watch tails and
requires recorded exit 0 proof for Codex (`exec_command`) and Antigravity (`run_command`, where
`DONE` alone does not establish exit 0). Shell wrappers, async continuations, operation-only
rows and absent or truncated evidence are not inferred. Reason validation uses the database's
Unicode tables, so a character not yet assigned there is conservatively excluded.

### OpenCode native transcripts

An `opencode-*` namespace spools each OpenCode session as append-only files in
`projects/<encoded-cwd>/` (the session's first directory with every `/` and `.` replaced by `-`):

| File | Writer | Role | Parser |
|---|---|---|---|
| `<session>.v2.jsonl` | exporter, from OpenCode's own database | `opencode_v2` | `parse_opencode.OpenCodeParser` |
| `<session>.hooks.jsonl` | plugin, what the database does not hold | `opencode_hooks` | `parse_opencode.OpenCodeHooksParser` |
| `<session>.jsonl` | the older Claude-shaped plugin | `main` | the Claude parser, until superseded |

Every line is an envelope `{"format": "opencode.v2", "record", "uuid", "timestamp", "sessionId", ...}`.
The `uuid` is a hash of the record kind, key and payload, so an unchanged re-export repeats it. A
later line with the same record key supersedes an earlier one. Raw OpenCode columns keep their epoch
millisecond times; only the envelope `timestamp` is ISO 8601. Export records: `session` (key the
session id: the `session_v2` columns by name plus `cwd` and `gitBranch`), `message` (key the
message id: the `session_message` row with `data`, its `session_part` rows as `parts` ordered by
`ordinal`, and `settled`), `instructions` (resolved instruction state), `blob` (one per
referenced blob, base64), `job` (background job rows) and `removed` (a message that no longer
exists). Plugin records: `context` (the system parts and tool listing of one model request, once
per distinct hash) and `nested_call` (one Code Mode inner call, with `parentCallID` naming its
`execute` call when known). Five more export records carry what the database holds beyond a
transcript: `schema` (`tables`: every table name mapped to its column names; `opencodeVersion`),
`inbox` (a `session_inbox` row, keyed by `id`), `instruction_entry` (an `instruction_entry` row, keyed
by `<session_id>:<key>`), `blob_v2` (a `blob_v2` row, keyed by `id`, with the exporter's base64
`data`) and `automation` (an `automation` row, keyed by `id`). A row body sits under the record's own name, as `job` does. An unknown record kind,
message type or part type is a parse issue (`unknown_type`, its detail naming `format/`, `record/`,
`message/` or `part/` and the value), never a crash.

**Drift.** `parse_opencode.KNOWN_COLUMNS` holds every table and column of OpenCode 2.5.0 (observed
9 December 2026), plus the `env_secret` table OpenCode 2.5.1 adds, the `automation.timeout` column
and `blob_ref_v2` table a newer OpenCode adds (seen in 2.6.4), the `session_asset` table (seen in
2.6.6), the `session_v2.doorbell` column (upstream migration 20261218030000) and the `tool_blob` and
`tool_state` tables (seen in 2.7.0), exported or not;
the agent-history change that adopts a new OpenCode version updates it.
`env_secret`, `blob_ref_v2`, `session_asset`, `tool_blob` and `tool_state` are known by name only: they
have no export record and the parser reads none of their rows. `tool_blob` holds tool definitions by
hash and `tool_state` each session's model and lists of tool names and definition hashes; neither holds
messages or tool calls. `session_v2.doorbell` is also known by name only: the parser
stores nothing from it. A column of a `session`, `message` (and each of its
`parts`), `job`, `blob`, `inbox`,
`instruction_entry`, `blob_v2` or `automation` body that is not in its table's set is an `unknown_field` parse issue
(detail `column/<table>.<column>`, with `session_v2`, `session_message`, `session_part`, `job`, `blob`,
`session_inbox`, `instruction_entry`, `blob_v2` or `automation` as the table). A `schema` record is checked the same
way for every table it names, so a new column of a table that is not exported is reported too, and a
table outside the known set is `unknown_type` `table/<name>`. Each detail is raised once per file, and
the record still fills every row it can. Parse issues are keyed by file, byte offset, kind and
detail (treating NULL detail as equal), so multiple new columns or unknown types on one line each
keep their own stored issue.

**Supersession.** A legacy `<session>.jsonl`, and any file the older plugin wrote under
`<session>/subagents/`, is superseded when `<session>.v2.jsonl` exists: in the same inventory, on
either tier's copy on disk, or among the sources the catalogue already holds. A superseded file
owns no rows and parses nothing: rows it contributed earlier are purged once, and its
`source_file` row stays `indexed` with `parser_version = 'superseded'` and `indexed_offset = size_bytes`, so it is neither lag nor a missing source to a
rebuild. Incremental index, rebuild and `reclassify-prompts` all apply it; a reclassify that meets a
legacy file superseded since it was indexed purges it instead of reparsing it. A legacy file with no
native sibling is parsed by the Claude parser as before. The efficiency collector skips the same
files and starts a native file's counts after what its legacy file already counted.

**Rewritten messages.** A `message` line whose id an earlier line of the same file already wrote
replaces it: the parser yields a retraction for the earlier line, and the loader deletes every row
that line wrote (turn rows excepted, which merge) before writing the new ones, whether the earlier
line is in the same batch or an earlier run. The message keeps the turn it was first written in.
The parser remembers line offsets for a day of transcript time (at most 4096 messages); a rewrite
of an older message upserts by the same keys without deleting, so text first written stays.
`removed` records keep the earlier rows and add a `session_event` (`message_removed`).

**Mapping.** The agent label stays `opencode`. Rows carry `raw_record_origin` = the OpenCode
message type.

- Session: `title`, `cwd` (envelope, else `directory`), `git_branch`, `cli_version_*` = `version`,
  `model_provider`, `entrypoint` `opencode`. `parent_id` sets `is_subagent`,
  `parent_session_uid`, `spawn_kind` `subagent` and `agent_type` = the session's agent
  (`explicit`). `fork_session_id` sets `forked_from_uid` and a `fork` continuation. Parent, root
  and depth are resolved after each pass from the parent chain, so a child indexed before its parent
  (at any depth) links when the parent arrives; root and depth are written only once the chain
  reaches a top-level session.
- Turns follow OpenCode's idle markers: a prompt while idle opens a turn keyed by its message id
  (origin `human`; in a child `subagent_brief` for the first, `peer` after), a prompt while busy
  is a `queued_prompt` in the open turn, and `idle` closes it with status `completed`, `error` or
  `aborted` (abort reason the error type). A synthetic, system or skill message while idle belongs
  to a pending turn that the next model call opens (origin `task_notification` for a subagent
  result, `other` otherwise).
- `user` is `human_prompt`/`queued_prompt` with the shared prompt origin (in a child: the first is
  `subagent_brief`, later ones `agent_message`); its files are `prompt` attachments (textual ones
  decoded, media refs keep `detail.hash`) and its skills with text are `skill_body`. `synthetic` is
  `system_reminder` (`detail.source` its metadata source), except a subagent background result,
  which is `subagent_report` and completes the spawn. `system` is `context_injection`, `skill` is
  `skill_body` plus a `skill_invoke` event, and a user's `shell` is `local_command_output` (command,
  newline, output). Agent, model and location switches are `session_event` rows.
- `assistant` is one `llm_call` keyed by message id: model, provider, effort (`model.variant` unless
  `default`), `input_uncached` = `tokens.input`, `cache_read`, `cache_write_5m` = `tokens.cache.write`
  (no TTL split is recorded), **`output` = `tokens.output` + `tokens.reasoning`**, `reasoning`,
  `cost_usd` = `cost` (provenance unknown, so `cost_from_provider` stays NULL), `stop_reason` =
  `finish`, `raw_stop_reason` = `rawFinish`, the error type and status, `attempts` = retry attempt
  + 1 when a retry is recorded, `ttft_ms` and `duration_ms` (created to first token and to stream
  end). Parts are read in ordinal order (inline `data.content` when there are none): text is
  `assistant_text` (`<message>:text:<ordinal>`), reasoning is `reasoning`
  (`<message>:reasoning:<ordinal>`; native data with no text is an empty row with `detail.encrypted`
  or `detail.opaque` and the native key names).
- A tool part is a `tool_call` and `tool_io` row keyed by its call id: input, output text, output
  file parts as metadata and `tool_result` attachments, `result_json` = `{metadata, error}`. The
  outcome is `error` when the state is `error`, `metadata.error` is true or `metadata.exit` is
  non-zero (`exit_code` = `metadata.exit`); `denied` for `permission.rejected`, `interrupted` for
  `aborted` (and a killed shell), `timeout` for a shell timeout. A running or streaming part has no
  outcome until a later line settles it. Shell calls feed the same commit and push extraction as a
  Claude `Bash` call.
- MCP calls: `tool_family` `mcp`, `mcp_server` and `mcp_tool`, as for Claude Code and Codex. The
  session's server list comes from its instructions (an `instructions` record's `initial` and
  `current` sets, or an `instruction_entry`): every `core/mcp-guidance` server, under OpenCode's
  namespace for it (each character outside `[a-zA-Z0-9_-]` becomes `_`), and every
  `core/codemode` namespace except `opencode` and any that carries a description, which OpenCode
  gives only its own namespaces (`automation`, `opencode`). `mcp_server` is the server's name as
  the guidance gives it, else the namespace. A direct call `<namespace>_<tool>` is split on the
  longest known namespace (server names may hold `_` or `-`); a Code Mode call
  `<namespace>.<tool>` on its first `.`. A name no known server prefixes stays as it is, with no
  MCP columns: the parser never guesses a server. The export writes the instructions after the
  messages they cover, so a call that may be an MCP call waits in the parser state (at most 4096,
  oldest dropped first) until a server list names it, then gets the MCP columns by an update of the
  same row; a retracted line's waiting calls are dropped, so an update never recreates a row.
- Code Mode inner calls: each entry of an `execute` call's `metadata.toolCalls` (`tool`,
  `status`, `input`) is its own `tool_call` and `tool_io` row, uid `<execute call id>/<index>`,
  tool name as recorded (`firecrawl.firecrawl_search`, or a built-in such as `search` or
  `fetch`), the parent's turn and start, its end when both have settled, no `response_id` (it is
  not a model call), `meta` `{codemode: true, nested_in: <execute call id>, nested_index}`, outcome
  from the status (`completed` ok, `error` error, `interrupted`
  interrupted, `running` none) and the input as recorded
  (OpenCode itself caps long strings in this list for display; nothing more is cut). An entry
  without an input has none. The `execute` call keeps its own row and `result_json`. No file
  touch, artifact or git event comes from an inner call, and the efficiency collector counts only
  the `execute` call.
- `file_touch`: `read` (read), `write` (create, or edit when it reports an overwrite; lines from the
  written content), `edit` (edit; additions and deletions from `metadata.files`), and every entry of
  `metadata.files` of `patch` and `execute` (added, deleted, modified as create, delete, edit, with
  their counts). Code Mode inner calls never add file touches.
- The `subagent` tool without `sessionID` is a `subagent_spawn` (spawn uid the call id, child
  session uid `metadata.sessionID`, requested type and model, description, background) plus a
  `<call>:brief` `subagent_brief` in the parent; with `sessionID` it is a follow-up
  (`meta.followup_session`), not a spawn. A spawn links to its child only when the child names the
  spawning session as its parent. Job records and subagent results set its completion.
- `compaction`: completed is a `compaction` row (trigger the reason), a `compaction` session event
  and a `compaction_summary` message; failed and unsettled ones are session events. Its usage is an
  `llm_call` with `stop_reason` `compaction`, which the efficiency classifier leaves out.
- `instructions` values and `context` system parts are `system_prompt` rows keyed by content
  (`<session>:system:<sha>`), so a repeat adds nothing; a context's tool listing is
  `context_injection`. `blob` records are `attachment_record` attachments (`<session>:blob:<hash>`),
  `job` records are `job` session events.
- `inbox` (a prompt admitted but not yet delivered, so outside the model-visible history) is an
  `inbox` session event holding structure only (`type`, `delivery`, `enqueued_seq`,
  `wake_on_restart` and `message`, the uid of its content row) plus, when the payload is not empty,
  a `context_injection` message `<session>:inbox:<id>` (role `user`, no turn, `detail.source`
  `inbox` with its `type` and `delivery`) holding the whole payload: a string as it is, anything else
  as JSON. It is never a prompt: delivery writes the visible message, which the export carries.
  `blob_v2` records are `attachment_record` attachments (`<session>:blob_v2:<id>`).
  `instruction_entry` values are `system_prompt` rows keyed by content like `instructions`
  (`detail.source` `instruction_entry`, its `key` and `removed`), so an entry added and later removed,
  which neither resolved state holds, keeps its text.
  `automation` records are `automation` session events (value `status` or `name`, `detail` carrying
  bounded scalar metadata `id`, `name`, `trigger`, `status`, `run_count`, `failures`, `last_run_at`,
  `last_message_id` and `last_outcome`, omitting unbounded `action`, `state` and `last_output` text).
- `nested_call`: when `<session>.v2.jsonl` covers the session (in the same inventory, on either
  tier on disk, or already indexed in `ah.source_file`), `OpenCodeHooksParser` skips emitting
  `tool_call`, `tool_io`, `attachment` and `git_event` rows for `nested_call` records (while still
  counting them in `record_type_seen`) so Code Mode inner calls are not counted twice alongside the
  export's `<execute call id>/<index>` rows. Hooks `context` records (`system_prompt` and
  `context_injection`) stay indexed. If `<session>.v2.jsonl` arrives after `<session>.hooks.jsonl`
  was already indexed without it, the next refresh purges and reparses the hooks file from byte 0
  with `skip_nested_calls` enabled so duplicate hooks `tool_call` rows are removed while `context`
  messages remain (incremental index, rebuild and `reclassify-prompts` all apply the same flag).
  For a hooks-only session with no `.v2.jsonl` export, `nested_call` keeps its row mapping (call
  uid `callID`, `meta.codemode`, `meta.nested_in` the `execute` call when recorded, no
  `response_id` or turn, outcome as above, and no MCP columns).
- Parser version 2 (MCP columns and Code Mode inner rows) and version 3 (OpenCode 2.5.0 schema
  tables and `automation` records) reparse every `opencode_v2` file once; hooks parser version 2
  reparses every `opencode_hooks` file once so previously indexed sessions covered by `.v2.jsonl`
  drop duplicate `nested_call` rows.

### Antigravity raw transcripts

An `antigravity-*` namespace holds the Antigravity (agy) capture: one append-only file per
conversation, subagent or not, at `projects/<encoded-cwd>/<conversationId>.agy.jsonl` (the first
workspace path known when the file was created, every `/` and `.` replaced by `-`, else
`-unknown-workspace`; the directory is only a grouping and never moves). Its role is
`antigravity_raw` (migration 069), its logical uid the conversation id and its parser
`parse_antigravity.AntigravityParser`. The client interprets nothing: all mapping happens here, so a
parser fix reparses history.

| File | Writer | Role | Parser |
|---|---|---|---|
| `<conversationId>.agy.jsonl` | the capture, from agy's `transcript_full.jsonl` | `antigravity_raw` | `parse_antigravity.AntigravityParser` |
| `<conversationId>.fork-<machine>-<12 hex>.agy.jsonl` | diverged fork settled beside the canonical raw file (machine segment optional) | `antigravity_raw` | `parse_antigravity.AntigravityParser` (session keyed by full file stem, `fork` continuation to `<conversationId>`) |
| `<conversationId>.jsonl`, `<root>/subagents/agent-<conversationId>.jsonl` | the retired Claude-shaped converter | `main`, `subagent` | the Claude parser, until superseded |

Every line is an envelope `{"format": "agy.raw.v1", "record", "key", "uuid", "capturedAt",
"conversationId", <body>}`. `uuid` is the sha256 of the canonical JSON of `[record, key, body]`.
Records: `step` (key the step index, body `step`: agy's line unchanged), `workspace` (key `hook`,
`history` or `cli_log`, body `paths`), `capture` (body `capture`: `captureVersion` and
`agyVersion`) and `raw_line` (body `line`: unkeyed line counted as `raw_line` and emitted once per
file as `unknown_type` `capture/unkeyed_line` without touching the step fold or triggering reparse).
A later line with a key already written supersedes the earlier one.

**Fold, then interpret.** agy results carry no call id: a result answers the oldest unanswered call.
So a pass never interprets line by line: it folds its lines into a last-wins table keyed by step index
and interprets that table in step order, reading the whole pass as one batch. A later pass that meets
a step at or below the highest step already interpreted (agy rewrote a step, for example a
backgrounded command's result going from `RUNNING` to `DONE`, or a missing step arrived late) writes
nothing of that pass: the loader purges every row the file owns and parses the whole file again in
one fold, in one transaction. `source_file.rewrite_count` counts these; they are not parse issues.
A parser version change also purges and reparses the file.

**Drift.** The parser holds the step types (`USER_INPUT`, `PLANNER_RESPONSE`, `GENERIC`,
`SYSTEM_MESSAGE`, `CHECKPOINT`, `ERROR_MESSAGE`), sources (`USER_EXPLICIT`, `MODEL`, `SYSTEM`,
`SYSTEM_SDK`), statuses (`DONE`, `RUNNING`, `ERROR`, `CANCELED`), step fields (plus `exit_code`,
and `error_code` and `response_id`, which are recognised and not stored) and tool-call fields
(`name`, `args`) of agy 1.5.25, and the status `INVALID` agy has written
since: like `RUNNING`, it gives a tool result no outcome. Anything else is a parse issue, once per
file and value: `unknown_type` (`step/<type>`, `source/<source>`, `status/<status>`, `format/`,
`record/`, `workspace/`) or `unknown_field` (`step/<field>`, `tool_call/<field>`), and the step
still fills what rows it can (an unknown step type keeps its content as a `system_reminder`). Two or
more consecutive missing step indexes are `unknown_type` `capture/step_gap` (agy's own transcript can
skip a single index, so one missing step is not flagged), and a `raw_line` record is `unknown_type`
`capture/unkeyed_line`. Every distinct `(kind, detail)` on a line is emitted and stored on that line
without deferring to a later line.

**Supersession.** A legacy Claude-shaped file is superseded when a `.agy.jsonl` for the same
conversation exists anywhere in the namespace: in the same inventory, among the sources the catalogue
already holds, or under `projects/` beside either tier's copy on disk. The key is the conversation
id: a main file's stem, the child id of `agent-<childId>.jsonl` (not the root it was filed under).
The semantics are OpenCode's: the legacy file's rows are purged once and its `source_file` row stays
`indexed` with `parser_version = 'superseded'`. A legacy file with no raw sibling is parsed by the
Claude parser as before. Its empty legacy lane session `(antigravity, <root>, <childId>)` keeps its
session row until a rebuild, as OpenCode's legacy lanes do.

**Mapping.** The agent label is `antigravity`; tool names stay agy's. Rows carry
`raw_record_origin` = the step type. Ids: message `<conversationId>:<step_index>` (suffixes
`:think`, `:context`, `:error`), `llm_call` `<conversationId>:<step_index>`, tool call
`<conversationId>:<step_index>:<n>` (the call's place in `tool_calls`), brief `<call_uid>:brief`.

- Session `(antigravity, conversationId, '')` for every conversation. `cwd` is the first path of the
  `hook` workspace record, else `history`, else `cli_log`; `cli_version_*` = `agyVersion`;
  `entrypoint` `antigravity`; `model_provider` from the latest planner response's model id (`gemini-` is
  `google`, `claude-` is `anthropic`, any other family stays NULL), because agy records no provider (parser
  version 4 added this and reparses every raw file once). The session table has no model column.
  A conversation whose step 0 is a `SYSTEM_MESSAGE` from `sender=<id>` is a subagent of `<id>` (`is_subagent`, `parent_session_uid`, `spawn_kind`
  `subagent`). Parent, root, depth, the spawn link and, for a lane with no workspace, the nearest
  ancestor's `cwd` are resolved after each pass with OpenCode's native lineage, so a child indexed
  before its parent (at any depth) links when the parent arrives. The `cwd` precedence holds across
  passes, so an incremental load agrees with a fresh one: the session row's `cwd` is the latest the
  parser emitted (always its best source so far), so a `hook` workspace arriving after a `history`
  one replaces it, and a lane whose file names no workspace (an empty `ws` in its parser state)
  takes the `cwd` of its nearest ancestor that has a workspace of its own, again after every pass.
- `USER_INPUT` opens a turn (origin `human`): a `human_prompt` holding the `<USER_REQUEST>` body
  (with the shared prompt origin) and a `context_injection` (`:context`) holding the rest of the
  step's text. Its `media` items are `prompt` attachments (mime, file name, `detail.uri`; never the
  bytes); media on another step is an `attachment_record` attachment.
- `PLANNER_RESPONSE` is an `llm_call`: model, `input_uncached` = `input_tokens`, `cache_read` =
  `cache_read_tokens`, `output` = `output_tokens` (agy records no cache write or reasoning
  count), `stop_reason` `tool_use` or `end_turn` when `DONE`, `raw_stop_reason` the status,
  `is_api_error` on `ERROR`. `thinking` is `reasoning` (`:think`), `content` is
  `assistant_text`, and each `tool_calls` entry is a `tool_call` and `tool_io` row (input the
  `args` JSON as recorded). `call_mcp_tool` (args `ServerName`, `ToolName`, `Arguments`) is an
  MCP call: `tool_family` `mcp`, `mcp_server` = `ServerName`, `mcp_tool` = `ToolName`; without a
  `ServerName` it stays `builtin` with no MCP columns. Parser version 2 added this, and reparses
  every raw file once so earlier rows gain it. `CANCELED` aborts the turn (abort reason `canceled`) with an
  `interrupt` session event.
- `GENERIC` from `MODEL` is the result of the oldest unanswered call of the latest planner
  response: output text, `result_json` `{status, exit_code, error}` (omitting unset keys), outcome
  `ok` (`DONE`), `error` (`ERROR`), `interrupted` (`CANCELED`), none while `RUNNING` (`background`).
  `exit_code` comes from structured `step.exit_code` (signed 32-bit integer, never boolean) or,
  when absent on a `DONE` `run_command` step, from the anchored leading framing header (`Created At:`
  and `Completed At:` with optional `Duration:`, doubled timestamp header, or truncated preview
  wrapper, before `Command exited with code <N>.`). Because agy marks non-zero `run_command` exits
  `DONE`, a non-zero `exit_code` sets `outcome = 'error'` and `is_error = true` (skipping git event
  extraction) while keeping `status = 'DONE'` in `result_json` so `guard_codes` does not confuse
  echoed hook text from an executed command with a pre-tool hook denial. `run_command` with
  `outcome = 'ok'` feeds the same commit and push extraction as a Claude `Bash` call (`CommandLine`).
  Any other `GENERIC` is a `system_reminder`.
- `read_file`, `write_file` and `edit_file` with a `Path` are file touches (`read`; `create`
  with the lines of `Content`; `edit` with a line diff of `Target` and `Replacement`) and
  `tool_input` artifacts.
- `invoke_subagent` is a `subagent_spawn` (spawn uid the call uid, requested type `TypeName`,
  model `Model`, name and description `Role`, isolation `worktree` for `Workspace` `branch` and
  `share` for `share`, background) plus a `<call_uid>:brief` `subagent_brief` in the parent; its
  result names the child (`child_session_uid`, launch status `async_launched`, or `error`).
- `SYSTEM_MESSAGE`: from a spawned child (`send_message`) or the idle notice of one, a
  `subagent_report` (always emitted, with `""` when the report body is empty, so SQL efficiency
  and notify lag see empty notices too) that opens a `task_notification` turn and completes the
  spawn; in a lane, the parent's first message is the `subagent_brief` (turn origin `subagent_brief`)
  and later ones are `agent_message` (origin `peer`); anything else is a `system_reminder` in the
  open turn. Parser version 5 added `run_command` `exit_code` parsing and empty `subagent_report`
  rows and reparses every raw file once.
- `CHECKPOINT` is a `compaction` row, a `compaction` session event and a `compaction_summary`
  (its `content`). When integer token counts (`input_tokens`, `cache_read_tokens`, `output_tokens`)
  are present, `compaction.pre_tokens` is the sum of recorded input and cache-read tokens (NULL when
  neither is recorded), and a synthetic `llm_call` (`response_id` `<conversationId>:<step_index>:compaction`,
  `stop_reason` `compaction`, `model` from the step else the session's model) records the compaction
  usage, excluded from conversation call counts like OpenCode and pi. Parser version 3 added this
  and reparses every raw file once. `ERROR_MESSAGE` is an `error` session event (value the status) and a
  `system_reminder` with its text. A step's `error` field outside a result is a `system_reminder`
  (`:error`).

### pi compaction and custom session events

Each recorded pi compaction also produces `ah.session_event` kind `compaction` with the same
`event_uid` as `ah.compaction`. `detail.before_tokens` is the recorded `tokensBefore` value when
it is a valid non-negative integer; `detail.before_tokens_source` is `compaction.tokensBefore`
when known and NULL otherwise. `detail.after_tokens` and `detail.after_tokens_source` are NULL
when no authoritative post-context measurement is captured. Summary-generation usage is never a
post-compaction context measurement. Existing compaction rows, summary content, summary-generation
model usage and rollups are unchanged. Branch summaries are not asserted to be compaction events.

Unknown before/after measurements are independent. Validly recorded zero is known; absence,
invalid values and inferred summary-token estimates are not zero. Historical session-event rows
require retained transcripts to be re-parsed or rebuilt after the parser version changes.

A pi `custom` entry with `customType` `loop-root-context-budget` produces `ah.session_event` kind
`context_budget` (value `latched` when `data.latched` is boolean true, else `active`, with scalar
`attempts`, `latched`, `binding` and `v` fields in `detail`). Parser version 14 added this and
reparses existing pi session and lane files once.

### pi compaction method and `ah.v_compaction` (migration 087)

`ah.compaction.method` is `native` or `summary` for pi rows and NULL (not classified) for every other
agent. A pi `compaction` entry is `native` exactly when `details.kind` is the string
`loop-pi-native-compaction`; a missing, malformed or different details value is `summary`, never a parse
issue. `trigger` is unchanged and does not identify a native compaction. For a native one the parser keeps
`checkpoint_id` (`details.item.id`, else the id in the summary's leading `[loop-pi native checkpoint <id>]`
marker), `checkpoint_model` (`details.model`), `checkpoint_chars` (the length of
`details.item.encrypted_content`) and `retained_messages` (the length of `details.retained`), each NULL when
absent or malformed. The encrypted content and the retained messages are never stored. These columns are
filled for new and reparsed rows; the migration does not bump the parser version. It backfills retained pi
rows instead: `native` and `checkpoint_id` from the stored `compaction_summary` message with the same
`event_uid` when its text starts with the marker, `checkpoint_model` from the model of the compaction's own
`llm_call`, and every other pi row `summary`. `checkpoint_chars` and `retained_messages` stay NULL on
backfilled rows. Stored `post_tokens` remains NULL on every pi row.

For a native checkpoint, `duration_ms` records the successful compaction request's duration from
`details.durationMs`. It accepts non-negative JSON integers that fit the PostgreSQL `integer` column,
including zero. Missing or invalid values and summary compactions leave `duration_ms` NULL. There is
no parser version bump or backfill for duration.

`ah.v_compaction` has one row per compaction for every agent: `compaction_id`, `session_id`, `session_uid`,
`namespace`, `agent`, `is_subagent`, `agent_type`, the stored columns (`event_uid`, `ts`, `trigger`, `method`,
`pre_tokens`, `duration_ms`, the window columns and the checkpoint columns) and derived values. `post_tokens`
is the stored value (`post_tokens_source` `recorded`); otherwise, for pi only, the `context_tokens` of the
session's first own conversation call strictly after the compaction and before the next compaction in that
session (`next_call`). That call is the first prompt sent after the boundary, so it is not a measurement of
the context at the boundary. It never reads a whole-lane total (`pi_lane_run_id` set), a `compaction`,
`branch_summary` or `usage:*` row, a `<synthetic>` model, an API error, or a call with NULL or zero context.
With no such call both are NULL. `dropped_tokens` is the stored value, else `pre_tokens` minus the derived
`post_tokens` when both are known (negative when the context grew), else NULL. `call_input_uncached`,
`call_cache_read`, `call_output` and `call_cost_usd` describe the pi compaction request, the `llm_call` row
with `response_id` `pi:<event_uid>` in the same session, priced by `ah.cost_usd`; they are NULL for other
agents and when no such row exists. The `ah.session_event` detail for a pi compaction still
carries `after_tokens` NULL: only the view derives an after-size, and the stored rows do not.
`ah.v_session_summary.compactions_native` counts the session's own `method = 'native'` compactions and
`ah.v_loop_summary.compactions_native` counts them as `compactions` is counted (the root's compactions inside
the launch window plus linked sessions whole). Both are appended as the last column.

### Nullable transcript telemetry

Migration `033_nullable_telemetry.sql` adds the following optional seam in schema_version 1.
Every column is nullable, with no default or backfill. Source transcripts remain authoritative:
missing, invalid or unattributable evidence means NULL independently for each field. Validly
recorded zero, false and empty arrays are known values, not absence. Applying the migration alone
does not populate historical rows; the corresponding parser upgrade and a rebuild from retained
transcripts are required. No live catalogue rebuild is implied by migration application.

| Table | New columns and SQL types | Authoritative source and meaning |
|---|---|---|
| `ah.llm_call` | `duration_ms int`, `latency_basis text` | The observed per-call timestamp interval described below, never a turn duration or an inferred server duration. |
| `ah.llm_call` | usage counts | A Claude or pi usage record whose counts are all zero and which carries no stop reason stores every count (and a zero recorded cost) as NULL: Claude Code writes each content block with message_start usage, which a provider-adapting proxy can send as all zero. Codex token records carry no stop reason, so their zeros stay known. With a configured `[litellm]` spend-log DSN, unknown counts in the named Claude namespaces are filled from `LiteLLM_SpendLogs` by request id; a known count is never overwritten. If the spend logs cannot be read (DSN file, connection or query), the fill is rolled back, the counts stay NULL and the index pass still succeeds. |
| `ah.llm_call` | `cost_usd numeric` | A call's explicitly recorded USD usage cost (including pi assistant usage cost), not catalogue list-price accounting or an allocation from cumulative session cost. |
| `ah.llm_call` | `cost_from_provider boolean`, `cost_estimate_usd numeric` (migration 049) | pi only. `cost_from_provider` is pi's `usage.cost.totalFromProvider` (pi-ai 1.5.0): true when `cost_usd` is the provider's reported billed cost, false when it is pi's catalogue estimate; only a JSON boolean is stored and absence (pi before 1.5.0) stays NULL, never false. `cost_estimate_usd` is the sum of pi's four catalogue-derived component costs (`usage.cost.input`, `output`, `cacheRead`, `cacheWrite`), NULL unless every component is a finite non-negative number, so pi's estimate survives when the provider's figure replaces the total. An all-zero usage record without a stop reason stores a zero estimate as NULL, as it does a zero cost, and stores no provenance for a cost it does not keep. Historical rows keep NULL until re-parsed; the pi parser version is unchanged. |
| `ah.llm_call` | `thinking_ms int` | Explicit recorded thinking duration in milliseconds, not reasoning tokens converted to time. |
| `ah.llm_call` | `raw_stop_reason text` | The provider/harness stop reason verbatim before any existing normalisation; `stop_reason` semantics are unchanged. |
| `ah.llm_call` | `api text`, `provider text` | Explicit call API and provider identifiers in retained assistant/request metadata, not inferred from model names. |
| `ah.llm_call` | `cache_miss_type text`, `cache_missed_tokens bigint` | Explicit per-call cache miss classification and token count in retained usage metadata, not uncached input used as a proxy. |
| `ah.llm_call` | `input_transform_types text[]` | Recorded input transform type names in source order, not transform bodies or inferred transformations. |
| `ah.llm_call` | `advisor_model text`, `inference_geo text` | Explicit advisor model and inference geography in retained call metadata, not the indexer's model or location. |
| `ah.llm_call` | `iterations int`, `ttft_ms int`, `attempts int`, `processing_ms int` | Explicit call iteration count, time to first token in milliseconds, attempt count and processing time in milliseconds. No counts or timings are synthesised from neighbouring calls. |
| `ah.cost_state` | `has_unknown_model_cost bool` | The explicit cumulative cost-state flag for unknown model cost (Claude cost telemetry), not absence of a catalogue price. |
| `ah.message` | `phase text` | The explicitly recorded message phase (including Codex response-message phase), not a phase inferred from message class or position. |
| `ah.turn` | `reasoning_summary text` | The explicitly recorded Codex `turn_context.summary` reasoning-summary mode (`none` or `detailed`), not reasoning text, a generated summary or a substitute assembled from reasoning messages. |
| `ah.turn` | `trace_id text`, `root_turn_key text`, `origin_hint text` | Explicit trace, root-turn reference and origin hint from retained turn metadata; no identity guessed from timing, paths or the indexer's environment. Existing turn keys and `origin` are unchanged. |
| `ah.turn` | `prompt_index int`, `turn_index int`, `pending_bg_agents int`, `pending_workflows int` | Explicit source indices and recorded pending-background-agent/workflow counts, not row ordinals or counts of indexed children. |
| `ah.tool_call` | `deadline_hit bool` | Explicit deadline-hit result metadata; neither an inferred timeout nor a non-zero exit code. The existing `exit_code` column is unchanged. |
| `ah.subagent_spawn` | `timeout_ms bigint`, `deadline_at timestamptz` | Explicit valid integer spawn timeout in milliseconds. A deadline is a recorded timezone-aware ISO timestamp or explicit epoch-millisecond value converted to UTC, never computed from completion or a relative timeout. Invalid or non-finite values remain NULL. |
| `ah.subagent_spawn` | `run_fanout_budget int`, `spawn_budget int`, `active_async_capacity int`, `lifecycle_status text` | Explicit retained spawn/run budget, capacity and lifecycle metadata. Budget/capacity objects contribute only a valid finite integer `.limit`; legacy scalar integers are retained directly. Unlimited/invalid values remain NULL; `.used`, `.remaining`, observed child counts and liveness are not limits. Existing launch/completion status policies are unchanged. |
| `ah.tool_op` | `mcp_plugin_id text`, `mcp_read_only bool` | Explicit executed MCP-operation plugin identifier and read-only annotation (including Codex operation metadata), not classification from tool name or arguments. |

`ah.tool_call.duration_ms` is not directly comparable across pi and Claude. For top-level pi calls,
this is the elapsed time from the assistant entry containing the call to the matched tool result
entry (using the parser's last entry timestamp when one is missing). It can include scheduling or
queue time and is not the shell process runtime. A pi Code Mode inner call uses its recorded
`durationMs`. Claude prefers recorded result duration and falls back to a call-to-result timestamp
interval. Migration `064_tool_call_duration_comment.sql` documents this distinction in the schema;
it changes no values.

### Additive transcript fields (migration 052)

Migration `052_transcript_fields.sql` adds the following, all nullable with no backfill:

| Table | Columns | Source and meaning |
|---|---|---|
| `ah.subagent_spawn` | `workflow_phase text` | The `phase` a Claude workflow journal records on an agent's `started` line. Its `label` goes in the existing `description`. |
| `ah.llm_call` | `requested_model text` | Claude `requestedModel`, verbatim, including a `[1m]` suffix. `context_window` is never inferred from it. |
| `ah.llm_call` | `tool_input_stream_ms int` | Claude `toolInputStreamMs`. It is recorded per tool_use line, so a response with several tool calls keeps the longest (MAX policy): the longest single tool input stream of the response, not a total. |
| `ah.turn` | `parent_turn_key text` | Codex `task_started.turn_attribution.parent_turn_id`: the parent thread's turn id, verbatim, which is that parent session's `turn_key` (join through `session.parent_session_id`). Not `root_turn_key`. |
| `ah.turn` | `initiating_agent_path text` | Codex `turn_attribution.initiating_agent_path`, the agent path (`/root`, ...) that initiated the turn. |
| `ah.subagent_meta` | one row per Claude subagent session | The latest Claude subagent `agent-<id>.meta.json` sidecar, below. |

The journal's opening `{"type":"launched"}` line carries no agent, time or other field; it is
counted in `record_type_seen` without a parse issue, because the parent's `Workflow` call already
records the launch (its spawn row's `workflow_id` is the run id).

Claude subagent sidecars (`projects/**/subagents/[workflows/<run>/]agent-<id>.meta.json`) are
indexed under file role `claude_subagent_meta` with their own parser version. A sidecar is a
whole-file snapshot that Claude Code rewrites in place: an unchanged file is skipped on its size and
mtime, and a changed one replaces its session's `ah.subagent_meta` row (keyed by `session_id`), so
a key the harness drops becomes NULL. Columns: `agent_type`, `model`, `picked_effort_model`,
`effort`, `spawn_depth`, `request_shape`, `request_non_interactive`, `workflow_phase`,
`tool_use_id`, `parent_agent_id`, `finished`, `stopped_by_user`, `launched_with_defaults`, `is_fork`,
and `unknown_keys` (the sorted names of unrecognised keys, never values). `description`, `isBuiltIn`
and the worktree path and branch keys are recognised and not stored. `spawnDepth` is also copied to
`ah.session.spawn_depth`; `agentType` never changes `ah.session.agent_type`, which keeps its
spawn-derived value. A sidecar can precede its transcript and then identifies a session stub only.
Files over 64 KiB, mid-rewrite or not a JSON object are skipped without rows or issues. Sidecars are
optional observations: rebuild completeness and prompt reclassification do not require them.

`ah.tool_call.meta` on Claude calls gains the tool result line's recorded permission outcome:
`permission_decision`, `permission_source`, `permission_reason`, `permission_code`,
`permission_rule_source`, `permission_scope`, `permission_category` and `permission_breaker` (short
enumerated codes from `permissionDecision`), and `sandboxed`. Classifier requests and context are
never stored. The call and result halves merge their `meta` keys, so neither half's keys are lost
whichever line is read first.

Codex `task_started.turn_attribution.turn_trigger` supplies `ah.turn.origin_hint`, and
`thread_settings.model_provider_id` is kept as `model_provider` in the `thread_settings` session
event detail. Account and user identifiers in the same records stay unindexed.

Additional additive Claude and Codex records indexed without a schema migration or parser-version
bump (Claude and Codex are outside `REPARSE_ROLES`, so bumping their parser versions would stop
existing indexed files with `parser_upgraded` until a full rebuild; rows indexed earlier pick these
up on a rebuild):

- Claude `host-row` is recognised and counted only. It repeats a `tool_use` or `tool_result` block of a
  call run inside another tool call, which the ordinary assistant and user records already carry.
- Claude `isolation-latch` is recognised as client resume bookkeeping (counted in `record_type_seen`,
  no parse issue). `derived-from` emits `ah.session_continuation` rows (`evidence = 'derived-from'`,
  `via` mapped `clear` -> `clear`, `compact` -> `compaction_continuation`, else `other`, skipping
  self-links, deferring pre-timestamp records until the first observed timestamp).
  `api-request-route` populates `ah.session.model_provider` and emits `api_request_route`
  (`value = provider`, `detail.credential`). `system` subtype `informational` emits `system_notice`
  (`value = tag` else `level` else `informational`, bounded `tag`/`level` in `detail`). `repl-mode`
  emits `repl_mode` (`"true"`/`"false"`), `tag` emits `tag`, and `attachment` subtype
  `thinking_drop` emits `thinking_drop` (`value = model`, scalar `newlyDropped`,
  `thinkingBlocksSent`, `thinkingTurnsSent`, `model` and `requestId` in `detail`, staying out of
  `ah.message`).
- A Claude main file named `<id>.fork-<machine>-<12 hex>.jsonl` (a diverged copy) whose records carry
  `sessionId` `<id>` is keyed by its full file stem and linked to `<id>` in
  `ah.session_continuation` (`kind = 'other'`, `evidence = 'sessionId_mismatch'`), with no
  `session_mismatch` parse issue. Any other `sessionId` that differs from the path still raises one.
- Codex `retained_context` with `payload.type = 'verified_answer'` is recognised as compaction
  bookkeeping (unknown `retained_context` subtypes still report `unknown_type`).
  `event_msg/item_completed` for `ContextCompaction` computes `duration_ms` from positive
  `started_at_ms`/`completed_at_ms` and merges `duration_ms` onto the paired `ah.compaction` row
  (or emits a compaction row if none preceded it). `EnteredReviewMode` and `ExitedReviewMode` items are
  recognised and counted only. `event_msg/error` and `event_msg/stream_error`
  emit `api_error` and `stream_error` session events with bounded scalar error details;
  `entered_review_mode` and `exited_review_mode` emit `review_mode` (`"enter"`/`"exit"`); and
  `response_item/configuration_update` emits `effort_change` when effort changes (matching
  `turn_context`).

These fields are additive: the Claude and Codex parser versions remain `"10"`, and rows indexed
before them keep NULL or lack the keys until their transcripts are re-read by a rebuild. Existing
sidecars are picked up as new sources on the next pass.

Codex Guardian records, indexed without a schema migration or parser-version bump (older lines are
picked up at the next rebuild):

- `response_item/compaction` is recognised and counted only. It holds an encrypted checkpoint of an
  earlier compaction (a Guardian reviewer's history carries the requesting thread's); `compacted`
  records a compaction.
- `event_msg/raw_response_completed` with `guardian` is usage for a Guardian reviewer, background
  compaction or classifier response, written into the requesting thread's rollout outside its token
  totals. It becomes one `ah.llm_call` per `response_id` with `api = 'codex_guardian'`, the
  requesting session and `parent_turn_id` as `turn_key`. Classifier and background compaction
  responses are recorded nowhere else. A persisted reviewer also writes its own `token_usage_record`
  for the same `response_id`; that record takes the row over (session, turn, source, `api` NULL) in
  whichever order the two files are read. Without `guardian` the record adds nothing to
  `token_usage_record` and emits no row.

For retained native pi single-agent launches, existing `ah.subagent_spawn.spawned_at` is the matched call-entry **dispatch** timestamp. It is not an OS process-start timestamp or tool-result completion time. A successful native single-mode result with matching `asyncId`/`runId` may establish an asynchronous launch when `async` was omitted; management calls, failures and ambiguous result shapes do not establish a spawn.

`latency_basis` is one of these source-specific descriptions when a valid interval is available:

- `pi_request_to_entry`: pi assistant message request/start timestamp to its enclosing retained
  session-entry timestamp.
- `claude_parent_to_last_line`: the causally referenced Claude parent record's timestamp to the
  last observed assistant line for the same response id. Streaming lines do not create extra calls.
- `codex_prev_boundary_to_usage`: the preceding recorded Codex call boundary to its attributable
  usage record. This is a boundary-to-usage interval, not a measured provider processing time.

An absent endpoint, ambiguous attribution or negative interval leaves both `duration_ms` and
`latency_basis` NULL. These bases are not interchangeable performance measurements. A source with
no applicable observed interval supplies no guessed basis. Explicit `ttft_ms`, `thinking_ms` and
`processing_ms` remain independent of that interval.

On natural-key conflict, `thinking_ms` takes the maximum non-NULL observation. All other new
columns take the latest non-NULL observation in loader order, including false, zero and an empty
array. NULL never erases a known value. Existing columns retain their previous policies: in
particular, message content and cumulative cost-state rows remain immutable, while their new
`phase` and `has_unknown_model_cost` fields alone can be enriched. No rename, content omission,
redaction, new grant or change to existing list-price views is introduced.

## Structure, change feed and search

- `ah.v_session_orchestration`: whether a session is a loop, wave or fan-out root, a lane, a poller,
  a reviewer or a plain sub-agent, and its orchestration root.
- Change feed: every index run gets a `refresh_id` (`ah.refresh_log`), appends one `ah.change_log`
  row per changed session and sends `NOTIFY ah_refresh, '<refresh_id>'` on commit.
- `ah.search(q, namespaces, since, lim, mode, classes, automation)`: BM25 over message text (`all`, `any` or
  `phrase`). `ah.hybrid_search(q, qvec, namespaces, since, lim, w_vec, classes, automation)`: reciprocal rank
  fusion of message BM25, tool I/O BM25 and message-chunk vectors; `qvec` NULL means BM25 only.
- `automation` on `ah.search`, `ah.hybrid_search` and `ah.find_sessions(q, namespaces, lim, automation, tag)` is
  NULL or `include` (the default: no filter), `exclude` (drop sessions with `launch_kind = 'automation'`) or
  `only`; anything else raises. The reader CLI (`search` and `resume`: `--automation`) and the MCP `search`
  and `find_sessions` tools (`automation`) pass it only when it is not `include`. The filter reaches the
  BM25 and vector candidate sets before any limit or ranking (`ah.vector_candidates` takes the same
  argument after `summaries`), in the CLI's `--mode vector` too.
- `tag` on `ah.find_sessions` (migration 077, default NULL: no filter) keeps sessions whose root
  (`root_session_id`, else the session) carries that tag in `ah.v_session_tags`: a manual tag
  outright, or a Decisions tag at confidence 0.5 or above. It applies inside the BM25 candidate sets,
  before their limits. With a tag and a NULL or blank `q` it returns the tagged root sessions, newest
  `last_event_at` first, with `score` NULL, `message_hits` 0 and `summary_hit` false. The MCP
  `find_sessions` tool (`tag`, `query` now optional) and the reader's `resume --tag` pass it.
- `ah.session_timeline` returns the session's tags first, as `kind = 'tag'` rows with NULL `ts` and
  `detail` `<tag> manual` or `<tag> decisions <confidence to 2 places>` (Decisions at 0.5 or above),
  ordered by detail; its other rows and their order are unchanged.
- `ah.session_timeline`, `ah.find_sessions`, `ah.why`, `ah.who_touched`, `ah.recent_loops`,
  `ah.active_sessions`, `ah.infra_actions` back the MCP tools.

## Live loop lifecycle (`ah.loops`)

`ah.loops` is a migration-owned table, not an analytics alias. Consumers may grant SELECT on it;
analytics re-application and rebuild preserve that grant. Each recognised, timestamped launch has
one row keyed by `launch_uid` (the same stable natural key as `ah.loop_run`). The indexer applies
migration `022_live_loops.sql` on its first schema pass and fills the table during the following
refresh post-pass, including refreshes with no dirty sessions. Rebuild re-reads retained transcripts
and refills it; rows whose source transcripts are gone cannot be recovered.

### Current v3 recognition, identity and completion

Recognition is shape-based. Inline operator text must contain `You are the root` or
`You are the campaign root` and one distinct accepted terminal target. Historical report tokens
keep precedence: an accepted report target selects the historical grammar even if closeout tokens
are also present, and several distinct report targets reject the launch rather than falling
through to v3. Without accepted report tokens, exactly one distinct
`codex/closeout-<name>-loop<N>.md` target selects `mode = 'v3'`. No `Contract` declaration or date
cutover is required. Historical v2-shaped launches remain valid after v3 appears.

The token prefix may be `codex/`, `./codex/` or an absolute path ending in `codex/`; names use
word characters, dots and hyphens before `-loop<N>.md`. Token boundaries reject suffixes such as
`.backup`. Relative targets resolve against the recorded cwd. An absolute spelling and its
matching relative suffix describe one target; distinct resolved targets remain ambiguous.
Inline recognition and the efficiency recogniser do not inspect the filesystem. Historical
bare launch paths remain a separate compatibility route, including complete captured exact-path
reads described below, not permission for v3 projection to open local files.

The existing columns are compatibility slots, not new v3 names:

| Column | Meaning for `mode = 'v3'` |
|---|---|
| `loop_run.report_path` | Exact closeout path. |
| `loop_run.goal_path` | Sibling charter path, replacing the closeout basename prefix with `charter-`. |
| `ah.loops.goal_sha256` | Charter SHA-256, never the launch-file hash. |
| `ah.loops.repo`, `loop` | Explicit origin `owner/repo` and exact recognised `loop<N>`. |

Migration `038_loop_run_metadata.sql` adds the collector table `ah.loop_run_metadata`, keyed by
`(machine, kind, path)`. For explicitly configured checkouts it records `charter` and `closeout`
files directly below `codex/`, named `charter-*-loop<N>.md` and `closeout-*-loop<N>.md`.
Rows retain only whole-file `sha256`, `file_mtime`, `repo_origin`, `seen_at` and nullable `line1`,
plus the key, and the closeout counts and charter task IDs described below. Charter line 1 is always NULL. Closeout line 1 is retained only when the bounded
4096-byte read contains the complete qualified header:

```text
# Closeout: <name or owner/repo> loop<N> · Charter: <64 lowercase hex>
```

Migration `041_closeout_counts.sql` adds nullable `landed_count integer` and `parked_count integer`.
For a closeout whose header qualifies, they hold the number of distinct task IDs or `#N` issue numbers that open an entry under its
`## Landed` and `## Parked` headings: level-2 headings whose text starts with `Landed` or `Parked`
in any case (trailing words allowed), each section running to the next level-2 heading, so
level-3 sub-headings, bullets and tables stay inside it. Headings inside fenced code blocks do
not count. IDs match `[A-Z][A-Z0-9]*-[0-9]+(?:\.[0-9]+)*`, case-sensitive and not embedded in a
longer word, or are a `#N` issue number (`#` and one to seven digits, not embedded and not followed
by a letter, digit, `-`, `_` or `.` and a digit). An entry is a list item (`-`, `*`, `+`, `1.` or
`1)`) or a table row whose first token is the ID or issue number, optionally in bold or code; an
ID later in an entry or in prose is a reference and does not count. Repeats count once; a task ID
and an issue number are distinct entries. Charter first-wave IDs are unchanged and never take a
`#N`. A missing section is NULL and a section without IDs is 0.
Charters, unqualified closeouts, files over 1 MiB and non-UTF-8 bodies are NULL. The body is
counted from the same descriptor and snapshot it is hashed from and is not retained; only the two
integers are stored. Rows collected before this migration stay NULL until collected again.

Migration `044_live_loop_detail.sql` adds nullable `task_ids text[]`. For a charter it holds the
ordered distinct task IDs that open a row under its `## First wave` heading: level-2 headings whose
text starts with `First wave` in any case, sections and fences bounded exactly as for the closeout
counts, and rows that are list items or table rows whose first token is the ID, optionally in bold
or code, so a first table cell such as `ID (short note)` yields the ID only. IDs must match
`^[A-Z][A-Z0-9]{0,15}-[0-9]{1,6}(\.[0-9]{1,4}){0,3}$`; a longer token is skipped rather than cut.
At most 200 IDs are kept, in first-seen order. IDs later in a row, in prose or under any other
heading, and every other part of the body (titles, notes, scope, routes) are not stored. A
readable charter without that section stores `[]`; closeouts, charters over 1 MiB and non-UTF-8
charters store NULL, as do rows collected before this migration until they are collected again.

No charter or closeout body or `## Data` is stored by this collector, and there is no body-copy
step to a transcript archive or NAS. Hashing reads the whole stable file without retaining its
body. Canonical checkout boundaries, anchored no-follow descriptors and snapshot identity checks
reject links, special files and changed inputs. Rejected inputs are reported and retried without
partial metadata. Rebuild preserves this collector table. The migration copies existing receipt
SELECT grants and grants only SELECT, INSERT and UPDATE to an existing `ah_ingest`; roles created
later need explicit equivalent grants. Existing relation grants remain unchanged.

V3 identity requires exact origin, loop and charter evidence. Collected origin supplies repo,
never the closeout display name, a basename or `ah.repo.slug`. Candidate collected origins and
captured remotes are canonicalised through `ah.meta.git_repo_aliases` before checking agreement,
so copies or remotes split across a repository transfer agree on the canonical `owner/repo` while
genuinely distinct repositories and malformed origins still fail closed. The charter digest must
agree across exact-path charter metadata, the captured exact-path launch manifest and qualified
closeout headers when present. Without collected origin, explicit captured root/relaunch remote
metadata or eligible git-event remotes can supply origin; conflicting or malformed collected
evidence cannot be bypassed with a convenient remote. Missing pieces stay NULL; conflicting copies
are not chosen by mtime or proximity. No new state log establishes identity by itself.

Checkout fallback: a launch whose identity above leaves `ah.loops.repo` NULL is attributed, in
order, to the root session's own explicit `git_remote_url`, then the exact checkout root before
`/codex/` in `COALESCE(report_path, goal_path)` (unanimous canonicalised sibling
`loop_run_metadata` origins under `<checkout_root>/codex/` excluding the run's own `report_path`
and `goal_path` so fail-closed rejections of the run's documents are never bypassed, else a unique
canonicalised `git_commit` basename match when no sibling metadata origins exist for that checkout,
else `ah.repo` on that checkout root or `ah.repo_root`), else the root session's `ah.repo.slug`. Every candidate is canonicalised through
`ah.canonical_repo`, and `local/<name>` slugs never count. Repository discovery in `ah.repo` runs
before loop attribution on each refresh, prefers explicit session remotes over commit basename
matches, deduplicates commit matches by canonical repository and refreshes pre-transfer
`ah.repo.slug` rows. Checkout fallback is inference, not collected evidence: it never overrides an
identity-derived repo, is re-applied on every refresh to backfill finished rows and refreshes
unversioned `batch` rows (which have no collected identity). Because `ah.loops.repo` then feeds
`tasks_done`, `tasks_landed` and the repo-scoped live-task reader, those projections count against
the inferred repository.

A qualified exact-path closeout can finish the run with `end_evidence = 'closeout'`. Its mtime
must be in the half-open launch window bounded by the next launch on the same root or exact
closeout path. Equal-time attribution is ambiguous. Repo, loop and charter must be known and
consistent; a later linked lane start blocks that candidate end. A complete successful captured
structured `Write`/`write`, `apply_patch` Add File or executed FileChange add of that exact path can
supply the same hash/header fallback. Both dispatch and completion must belong to the window.
Failed or truncated results, shell text, output-only path lists and partial edits do not prove a
complete closeout. Update, move, delete or string-replacement edit evidence (`Edit`, `MultiEdit`,
pi `edit`) cannot reconstruct a body and conservatively invalidates an older transcript-only
fallback. When such an edit is the latest in-window mutation, a collected closeout whose mtime is
at or after the edit's start (whole seconds) and whose header is valid supplies the evidence; with
no such copy the run does not finish on its closeout.

Collector-only refreshes re-evaluate identity and closeout evidence, including finished runs.
Conflicting hashes, invalid headers, ambiguous attribution or subsequent incomplete mutations
cannot preserve a closeout-only finish. Invalidated closeout evidence restores the ordinary
lifecycle unless independent replacement or qualified state-close evidence still establishes an
end. A v3 closeout does not require a legacy notification receipt. Projection reads retained
catalogue evidence only, never the indexer's local document paths.

### Run-folder dialect (protocols v5, v5.5 and v5.6) and declared protocol (migration 053)

Migration `053_loop_protocol.sql` adds nullable `ah.loop_run.protocol`, nullable
`ah.loop_run_metadata.protocol`, the metadata kinds `authority` and `run_closeout`, and nullable
`ah.session_rollup.synthetic_calls`. `loop_run.mode` keeps its meaning, the dialect of the run's
terminal document; `protocol` is separate and never selects a dialect.

A collected document's `protocol` is the token of a `protocol: <token>` line that is the first
non-empty line after its first line, exactly: lower-case `protocol`, one space, `v`, one to three
digits not starting with 0, and optionally `.` and one to three digits, then only trailing spaces
or tabs. Any other line, position or token stores NULL. Only the token is stored. Rows collected
before this migration stay NULL until collected again.

For a run of the earlier dialects, `loop_run.protocol` is the one token declared by the
exact-path charter (`goal_path`) and closeout (`report_path`) snapshots, re-projected on every
refresh; no declaration, or two different tokens, is NULL. It never changes identity, completion,
counts or `mode`.

The run-folder dialect has no charter and no launch text. A run folder is
`codex/run-<YYYYMMDD>-<n>/` directly below `codex/` of a repository, with a real calendar date and
`n` counting from 1. Its documents are `AUTHORITY.md`, whose first line is
`# Authority: <repo> run-<YYYYMMDD>-<n>`, and `CLOSEOUT.md`, whose first line is
`# Closeout: <repo> run-<YYYYMMDD>-<n>`; in both the run name must equal the folder name and the
declared protocol must be `v5`, `v5.5` or `v5.6`. Both documents must declare the same version.
The collector records them for configured checkouts as kinds
`authority` and `run_closeout` under the same metadata-only rules as charters and closeouts:
anchored no-follow descriptors for `codex/`, the run folder and the file, a qualified line 1 or
NULL, the protocol token, and for a qualified `run_closeout` the `landed_count` and
`parked_count` of its `## Landed` and `## Parked` headings, counted exactly as for a v3 closeout
(a `- #<n> <title>` line is one entry). The `run_closeout` row also carries `merged_count` from the
folder's `census.json` receipt (or legacy `census.csv` when `census.json` is absent; see `merged_prs`
below). No other file of the folder is read.

A run of this dialect is recognised from the root's own transcript, never from a collected file alone.
Its root is the top-level session whose complete successful structured write (`Write`/`write`,
`apply_patch` Add File or executed FileChange add) creates an exact `AUTHORITY.md` path of a run
folder with the qualified first line and a supported protocol. Edits, shell text (with the one
exception below), a subagent's write (also
while its parent is not yet indexed), one write that creates several `AUTHORITY.md` files and any
other path start nothing. A write that amends an existing `AUTHORITY.md` does not start a competing
run: a prior completed structured read or edit of that exact path by the writing session proves the
file already existed, and an earlier unclosed run on the same folder in the same profile also vetoes
a secondary rewrite when the authority body names a single non-empty `Root:` harness different from
the writer, the writer is already that run's bound executor, or that earlier run has dispatched
lanes and either was handed over, had root activity or lane starts after the write, or this writer
did not close out the folder. Refresh retracts retained duplicate rewrite rows on the same folder, re-projects the
surviving run's window and closeout, and re-tags its post-split lanes. One `ah.loop_run` row per folder and root, keyed by the root and the
first such write's tool I/O uid, has `mode = 'run'`, `protocol` from that write, `naming = 'run'`,
`goal_path` the `AUTHORITY.md` path, `report_path` the sibling `CLOSEOUT.md` path, `launch_ts` the
write's time and no loop number or launch hash. Its lanes are the root's sessions that start in
the half-open window up to the root's next run. `ah.loops.loop` holds the run name and
`goal_sha256` is NULL; `ah.loops.repo` is the collected origin of the run's documents, else the
captured remote of the root, else the checkout fallback. This is telemetry attribution, not
verified launch checkout identity. A shared native namespace can lack a session machine, and
paths and document bytes can be identical across machines. Neither this repository field nor a
`finished` status based on path attribution authorises claim cleanup. No v3 or historical rule
reads these rows, and no rule of this dialect reads rows of another dialect: on a shared root, a run of
one dialect never bounds a window, tie or lifecycle line of the other.

A planning session can hand over to the harness named by a single `Root:` line in the original
authority write, updated by any completed, successful, untruncated structured mutations of that
exact `AUTHORITY.md` path by the planning session at or before the candidate executor's read
(failing closed on any unreconstructable mutation). The first top-level session of that harness in
the same profile must start after launch, complete a structured read of the exact authority path
and dispatch lanes. Relative reads resolve against the reader's working directory. A planner's
scouts do not prevent a handover to a different named harness, unless the original authority write
named the writer's own harness (or left `Root:` unset) and the writer dispatched lanes during
execution, in which case a later `Root:` edit is a mid-run transfer and does not hand over the
run. Without a declaration, only a pi reader can take over. That fallback and a same-harness
handover require the planner to have no lane during execution. The run keeps its `launch_uid` and
`launch_ts`. The planner's link becomes `plan`, and any earlier run still owned by the planner is
re-projected without the handed-over run as its successor. For the new root, a verified closeout or
next launch bounds lane starts, whichever comes first. Existing catalogues revisit retained
unhanded-over runs whose writer later mutated `AUTHORITY.md` once behind the transactional
`ah.meta.loops_amended_handover_v1` marker, without a schema migration.

A folder can also be prepared without any recorded structured write. Such a run starts at its root's first completed structured read of the exact
`AUTHORITY.md` path, and only when that top-level session's first `Run protocol <version>:` human prompt
came earlier, names exactly one run folder and not the coordinator protocol, lanes started after the
read completed, and every collected copy of the file has the qualified line 1 and the prompt's protocol. With no
collected copy there is no run yet. A run on the same path, or one of the same folder name on the same
root, takes precedence. When the write that created the folder is indexed later, the read's row is
removed and the root takes over the written run as above. A pass that finds the collected `AUTHORITY.md`
headers changed, or has no record of them, revisits every unlinked top-level session with such a prompt (after the first pass, those active in the last seven days), so
a copy collected after the transcript still starts the run, and removes a run of this kind that a collected
copy now contradicts.

A shell heredoc is the last resort, and the one place where shell text is read. It counts only when a
complete successful untruncated shell call (`Bash`, `bash`, `exec_command`, `shell` or `run_command`) of a
top-level session runs `cat` with a quoted heredoc (`<<'X'` or `<<"X"`, optionally `<<-`) redirected by `>`
to a path ending in `AUTHORITY.md`, and its literal body has the qualified first line and a supported
protocol. The call ran in the foreground and its process did not fail; a Codex call needs a recorded exit
code of 0. A call that creates several `AUTHORITY.md` files, an unquoted delimiter, `printf`, an append, a
command quoted inside another text and a command that may not have run (after `&&` or `||`, or anywhere
after a function, a branch, a loop or an `exit` that can succeed) start nothing. Nothing is expanded: the
folder is the one collected `AUTHORITY.md` path with the same first line and protocol that fits every literal part of the
target in order and was saved no earlier than the call. Of several such paths only the one whose checkout is the
session's working directory or an ancestor of it counts, and every collected copy of the path must agree.
The earliest such call claims the path, unless its session had already read or edited the file. A run on
that path from a structured write or a prepared read takes precedence and removes this one, whichever is
indexed first. The run needs an executor under the handover rules above, or lanes that its writer started
after the call. The writer's own lanes do not count when the body names another harness as `Root:`.
`ah.meta` keeps the uids of such calls under `loops_heredoc_writes_v1`, so a copy or an executor that
arrives later needs no new search. Migration `092_run_census_and_heredoc.sql` queues the sessions of
existing catalogues that hold such a call for a collected path without a run.

A top-level Orca worker can link as a lane with `link_method = 'orca'` in one matching run window
and profile. Its first human or queued prompt must name its own task ID and the exact run folder.
The dispatch window ends strictly before a closeout or replacement launch, not at the root's last
recorded event. The task mapping must come from the root, or from an active coordinator in the same checkout
with a matching run branch on the worker. For a task with no mapping, the root must have recorded
that exact task ID in its tool output during the run. Working directory and time alone never
establish a link. The worker retains its native session lineage.

An unlinked worker is searched again only after something that the match reads has changed: its own
session, its task mapping, a run window that holds it, or the transcript of a root whose run its
prompt names. `ah.meta.loops_orca_checked_v1` keeps a digest of those stored facts per worker.
`stats` leaves that value out of its report.

A separate unversioned `batch` has one top-level root, a single linked
`codex/batch-<YYYYMMDD>-<n>/PLAN.md` in its checkout and a matching folder name in a spawned
child's report. Its date and sequence follow the run-folder rules. The root must have no competing
launch. Its session start supplies the window start, so early spawns count even if the plan link
comes later. The plan supplies neither protocol nor terminal evidence.

The run ends with `end_evidence = 'closeout'` when its `CLOSEOUT.md` qualifies in the half-open
window bounded by the next run on the same root or exact path. Every in-window collected
authority and closeout must agree with the original protocol. Collected closeouts must have
the run's qualified line 1 and share one hash. The latest in-window captured mutation of the
exact path must be unique. Its complete bytes must qualify and match a collected copy when
one exists. An edit needs a collected copy saved at or after it. The end is the earliest
remaining evidence, which may be the transcript write alone. A later lane start does not move
or block it. Malformed origins, origins that still conflict after canonicalising through
`ah.meta.git_repo_aliases`, tied starts and any failed condition leave no closeout end. Without a
qualified closeout, the next run on the same root or exact path finishes the run with
`end_evidence = 'next_launch'`; without either end, only the root's last event is recorded. For a run
finished by its closeout, a qualified collected
`run_closeout` with the same protocol supplies `tasks_landed`, `tasks_done` and `parks_total` exactly
as v3 closeout counts do, on every refresh; counts come only from collected copies.

Migration `080_loop_execution.sql` adds `ah.loop_run.merged_prs` and queues retained run roots and
linked batch plans for refresh. A verified full closeout write supplies this count from a unique
explicit `## Landed` bullet such as `- 4 pull requests merged.` or `- 4 project PRs merged.`, or
from a unique `| Merges |` row's `Whole run` column in a markdown table under `## Measures` (such
as `| Merges | - | 85 (3.826/h) | 36 (12/h) |`). When both appear they must agree; conflicting or
malformed values give no total. Without a total from the closeout, `merged_prs` is the collected
`ah.loop_run_metadata.merged_count` (migration 092): when `census.json` sits beside the closeout, its
`counts.merges` integer after verifying `version == 1`, the canonical `sha256:` digest (over the JSON
payload excluding `digest` and `generated_at`), `run.name` equal to the folder name,
`coverage.reconciled` equal to `true` and agreement with `speed.whole.merges` when present; when
`census.json` is absent, the distinct `(repo, number)` rows with `kind=pr` and `github=merged` in the
legacy 11-column `census.csv` beside the closeout. A present `census.json` that is unverified,
unreconciled, malformed, oversized or changing stores NULL and never falls back to `census.csv`. The
collector reads either file under the same anchored rules, up to 1 MiB, and stores only the integer. A
missing, malformed, oversized or changing census stores NULL. The count needs a collected closeout in the
run's window but not a qualified one. Copies that disagree, or another run on the same folder, leave
`merged_prs` NULL. Task counts and repository activity are independent. Both
`ah.v_loop_summary` and `ah.loop_compare` report this value and `lanes_per_merge`, the lane count
divided by positive merged PRs to three decimal places. An unknown or zero denominator yields NULL.
Migration `085_requeue_run_attribution.sql` queues retained run roots once so existing catalogues
reconcile duplicate authority rewrites and backfill `## Measures` merge totals without a rebuild.

Migration `053_loop_protocol.sql` marks for one recomputation every session that holds a `<synthetic>` model call and
every root that wrote a run folder's `AUTHORITY.md`, so existing roots are recognised without a
rebuild. `session_rollup.synthetic_calls` counts a session's `llm_call` rows whose model is Claude
Code's `<synthetic>` marker; it is NULL until the session is rolled up by a rollup that writes it.
Migration `054_requeue_synthetic_rollups.sql` marks those sessions once more with the same statement,
so a catalogue that applied 053 before its rollup wrote `synthetic_calls` is recomputed without a
manual step or a rebuild; on any other catalogue it only recomputes them again.

Migration `079_requeue_run_authorities.sql` schedules retained roots with possible authority
writes for recognition on the next refresh, including writes nested in pi tool calls.
The efficiency collector rechecks earlier `other` labels against retained first prompts.
Only subsequent calls use the recovered protocol. Previous counts keep their original labels.

### pi lane usage summaries

A pi `usage` entry retains its recorded provider on the `ah.llm_call` row. For a `subagent`
entry the canonical `run <id> step <index>` note supplies `pi_lane_run_id` and `pi_lane_step`
(migration 068). The run id is case-sensitive and is not a child session id. Missing or
unrecognised notes leave both fields NULL without removing the summary. Applying the migration
leaves existing rows NULL; the parser version is unchanged and existing offsets are not replayed.

The raw row is kept. Combined accounting uses the lane's indexed calls instead of the summary
once the native `<owner transcript stem>/<run id>/run-<step>/session.jsonl` has a model call in
that file's custody and resolves to the exact owner and root in the same namespace. Tokens, cost,
models and timestamps never establish identity. `ah.v_pi_lane_usage_detail` exposes the positive
matches and `ah.v_accounted_llm_call` applies them across the catalogue. Selected loop totals and
exports suppress only if they include the exact child as a whole member. Detail keeps its own day,
model, namespace and service tier. The first indexed call can replace an entire summary; totals
can read low temporarily or permanently if the rest is never indexed.

For step zero, a successful single subagent resume in the same owner file links its result run id
to the prior id in its request. Chained resumes follow those links to the original native path.
Ambiguous, cyclic or incomplete links keep the summary. Artifact copies, generic spawn links and
summary-only child files are not positive matches. Migration 086 queues existing resume owners
for a rollup refresh without replaying transcripts.

After migration 068, `agent-history backfill-pi-lane-usage --namespace <namespace> --session <uid>`
can recover missing summary identity for one existing owner from its configured hot source. Start
with `--dry-run`. The command takes the writer lock and refuses a marked rebuild. It checks the
source's indexed size, mtime, checkpoints, header and exact summary response key at the indexed
byte offset. An unavailable, changed or unreadable source aborts writes for that owner. An
unrecognised note stays unmatched. Only the additive identity and missing provider are filled;
raw usage, custody, offsets and parser state are unchanged. The normal post-pass refreshes the
stored aggregates in the same transaction. There is no implicit historical reparse or archive
admission.

### Pricing

`ah.priced_usd(model, day, ...)` is the list price of a token bundle from `ah.model_pricing`.
`ah.cost_usd(namespace, model, day, service_tier, ..., recorded)` is what every reported cost uses:
the list price times `ah.price_factor(namespace, day)`, the multiplier of the namespace's latest
`ah.price_adjustment` row in effect on that day (1 when it has none), and the service tier multiplier.
The [OpenAI API token rates](https://developers.openai.com/api/docs/pricing) put Fast (`priority`
or `fast`) at 2× Standard. GPT-6.2 Astra and Sol Ultrafast use 3× through the pricing day of
2027-02-28 and 6× from 2027-03-01. GPT-6 Astra and GPT-6.1 Sol Ultrafast use 6×. GPT-6.3 Astra has no Ultrafast tier.
These USD estimates are based on known rates and tier evidence. Subscription allowance and credit
consumption follow the account's own terms. A model with no catalogue price falls back to
`recorded`, the sum of the calls' `llm_call.cost_usd` when every call recorded one,
taken as list price and so also times the multiplier. `ah.v_daily_usage` is NULL for a model and day
when any of its groups is. `ah.price_adjustment` is
empty unless an operator loads rows (for example with `seed-pricing --file`): a namespace billed
at a negotiated rate, a promotion that billed nothing (multiplier 0) or a credit price above list.
`ah.v_session_cost` and `ah.v_daily_usage` also report `list_cost_usd`, the same tokens at list
price with no adjustment, tier or fallback. Stored copies (`session_rollup.priced_cost_usd`,
`loops.priced_cost_usd`) take a changed adjustment when they are next recomputed.

### Model calls, squash merges and run time in the read side

A `<synthetic>` row is never a model call on the read side. `session_rollup.llm_calls`,
`snapshot_calls` and `models` leave it out and `synthetic_calls` counts it; `api_errors` keeps
it, because a synthetic row is the only record of some API errors. The same split applies to
`ah.v_session_cost` (`synthetic_calls`; the unpriced `<synthetic>` group adds no unpriced call),
`ah.v_session_summary`, `ah.v_session_tree`, `ah.v_loop_summary`, `ah.loop_lanes` and
`ah.v_daily_usage` (the `<synthetic>` model keeps its row with `llm_calls` 0). For every one of them
`llm_calls + synthetic_calls` is the earlier `llm_calls`. `ah.efficiency_calls`, the
fake-cell-wait views, `ah.v_notify_lag`, `ah.active_sessions` and the loop health query skip
the row; `loop --usage` prints it as one "Synthetic records" line.

`ah.llm_call_perf` projects real call rows with their timestamp, namespace, model, effort, service
tier and session role. Top-level sessions use `root`, children use their recorded agent type,
and children without a recorded type use `(unknown lane)`. Generation time is duration minus
time to first token (TTFT), in milliseconds. A missing or negative input or an out-of-order
interval leaves generation time NULL. Output tokens per second use the catalogue's output token
count, which already includes any recorded reasoning tokens, and require positive generation time.
The rates are based on the harness's recorded timings and keep its measurement limits.

`ah.llm_call_perf_daily` groups by UTC day, model, service tier and role across namespaces.
It provides a call count and separate counts, sums, minima and maxima for TTFT, generation time
and output tokens per second. Measurement aggregates ignore NULL. When `pg_ivm` is installed before
migration 063, the view reads a rollup maintained transactionally as calls or session roles change.
With the extension absent at migration time, the same view computes the rollup on read.
`ah.llm_call_perf_percentiles(from, to)` computes p50 and p90 for TTFT and output tokens per second
from calls in a half-open timestamp range. It filters on the indexed `llm_call.ts` and uses the same
UTC grouping.

`ah.v_agent_commit_quality` resolves a commit its sha does not resolve through the same session's
nearest pull request event at or after it (else the latest before it). Lookups do not count: a `view`,
or an `output_regex` row with no action, which is another `gh` command that printed the URL. A comment
or review counts only when the same session also created, edited, readied or merged (auto-merge
included) that pull request of that repository, or has its `pr_link` row. A session with no event that
counts leaves the commit unresolved. The match is the earliest default-branch
`git_commit` of that pull request's repository, at or after the commit, whose subject ends with
`(#<number>)`, GitHub's squash subject. `resolved_by` is `sha`, `pr_number` or NULL and
`pr_number` names the pull request used. Every commit squashed into one pull request resolves to
the same merge commit, so `ah.v_agent_commit_quality_weekly` counts that commit's lines once per
week and repository and adds `resolved_by_sha`, `resolved_by_pr` and `pr_merge_commits`. Limits:
pull request events must be in the committing session (pi records none), the repository's
default branch must be collected, and merge-commit or rebase subjects are not read.

`ah.v_loop_summary` adds `protocol` beside `mode`; `closeout_ts`, the earliest collected
modification time of the run's closeout document (kinds `closeout` and `run_closeout`) at or after
launch, and `closeout_wall_s` from launch to it; `active_s`, the time inside `[launch_ts, end_ts]`
covered by the run's sessions' model calls (points) and tool calls (spans), where activity less than
15 minutes apart joins one span, so it never exceeds `wall_s`; and `ah.loops`'
`tasks_admitted`, `tasks_landed`, `tasks_done` and `parks_total`. `end_ts`, `end_evidence` and
`wall_s` keep their meaning. No view special-cases `mode = 'v3'`. The loop health window ends
only at a later launch of the same dialect (`mode = 'run'` or not).

### HISTORICAL v2 identity and retained compatibility

The following report/goal rules describe historical v2 and legacy launches, not v3 closeouts.
Stored receipts remain usable, but new legacy receipt collection is retired globally.
Report targets use `codex/report-<name>-loop<N>.md` with the same token boundaries and path
resolution as closeouts. The older legacy grammar additionally accepts `-wave<N>.md` and keeps
its existing historical activation rules. Those rules never impose a v3 date cutover.

Migration `023_loop_identity.sql` adds the nullable receiver join fields `repo text`, `loop text`
and `goal_sha256 text`. `repo` is an explicitly recorded `owner/repo`, never a directory or report
basename. `loop` is the recognised launch's `loop<N>` label. `goal_sha256` is 64 lowercase hex for
the goal, never the launch file's hash. Each unknown field is independently NULL, not guessed.

A running launch can supply identity through an explicit canonical `# Loop: <owner/repo> loop<N> ·
Goal: <sha256>` line, and its goal hash through a same-line manifest entry naming the exact goal
path. Conflicting goal hashes leave only that hash unknown. Directory names and the indexer's own
checkouts are never consulted. A bare-path launch whose contents were not collected supplies no
identity itself; a captured report, a start receipt or a valid completion receipt (below) may
populate its fields later. Legacy `wave<N>` launches are not
asserted to have a `loop<N>` identity.

Recorded report identity supersedes launch identity when a completed successful structured `Write`
or `write` call records the exact report path and complete contents beginning with the header at
byte zero. Its `## Data` identity, if present, must match line 1; invalid or ambiguous Data leaves
repo and goal hash unknown. A legacy basename-only header leaves repo NULL while preserving its
exact loop and goal hash. Shell commands and partial edits are not interpreted to reconstruct
reports; absent captured report contents cannot establish report identity. These columns describe
observed identity, independently of terminal-status evidence or report outcome.

The first refresh after migration projects identity for every existing launch, even without dirty
sessions; no rebuild is needed. A transactional `ah.meta` projection-version marker avoids repeated
historical report scans. Subsequent refreshes project running loops and the roots of dirty root or
child sessions, updating identity only when a value changes. Rebuild recreates values from retained
transcript evidence and preserves consumer table-level SELECT grants.
The migration changes no grants or roles, and imposes no constraint or default on existing rows.

Path-only launches can also resolve from a complete, successful structured read of the exact
recorded launch path. Resolution uses captured bytes and the recorded working directory, never
files on the indexer's machine. Partial, failed or conflicting reads supply no launch contents.
A relaunched root joins an existing loop only through its exact launch-file path or a successful
final simple `loop-state append` invocation naming that loop's existing state path. Ambiguous
matches remain unlinked. A linked relaunch is another root session, not a lane; its activity
contributes to the original loop without changing the dialect's terminal evidence rules.

Historical linkage repair visits at most 128 retained sessions per refresh with a transactional
`ah.meta` cursor. Existing structured foreground spawn results can repair missing child paths;
metadata-only replay separately visits at most 128 retained pi artifact files per refresh. Neither
path rebuilds session content or invents missing evidence. A content rebuild resets the linkage
cursor; grants and collector tables retain their existing rebuild guarantees.

### Current lifecycle status

The receiver seam includes `status text`, `launch_ts timestamptz`, `end_ts timestamptz` and nullable
`waiting_until timestamptz` (migration `039_loop_wait_status.sql`). Terminal evidence takes
precedence over quiet-state observations:

- `running`: no qualifying v3 closeout, historical completion receipt, replacement-launch or attributed state-close
  evidence or current quiet-state override (a v2 report write alone is not evidence), and the root's last recorded activity
  (or launch, if later) is within 24 hours of refresh. `end_ts` is NULL.
- `finished`: a valid completion receipt exists for the launch (`end_evidence =
  'completion_receipt'`, below), a recognised successor replaces it (`next_launch`), or a valid
  complete collected state snapshot supplies an exactly attributed
  root/dispatcher `close` as described under retained state-log outcomes. `end_ts` is that
  evidence timestamp; qualifying v3 closeout also establishes `finished` with `end_evidence =
  'closeout'`. Existing closeout/receipt/replacement evidence keeps precedence over state close. This is an observed end, not a claim of
  success or a parsed report outcome. A historical v2 transcript write of the report is not terminal
  evidence; unstructured transcript or shell-command text never decides an end. `report_write` is
  retained only as the value on rows tagged before receipts existed.
- `waiting`: the latest eligible root line records a valid future wait. `waiting_until` is that
  explicit deadline and `end_ts` is NULL.
- `paused`: the latest eligible root line records a pause. Both `waiting_until` and `end_ts` are NULL.
- `stale`: no terminal or current quiet-state evidence and no root activity within 24 hours. `end_ts` is the last recorded
  root activity (at least `launch_ts`), not an inferred death time. A loop that died without a
  report becomes stale, never finished; new root activity can make it running again.

`launch_ts` is the operator launch message timestamp. `observed_at timestamptz` is the last refresh's
transaction timestamp. Running means running **as of that refresh**, not verified process liveness.
A silent live root may be stale after 24 hours; a dead root may appear running for up to 24 hours,
plus the delay until the next successful refresh. No refresh schedule or maximum indexing lag is
guaranteed by this package. Consumers should check `observed_at` when freshness matters. Child-only
activity is not root activity. Neither report-path parsing quality (`loop_run.status`) nor its
fallback `root_last_event` end timestamp is terminal evidence. No heartbeat or phase feed is used for this lifecycle.

`ah.v_live_loops` (in `sql/analytics.sql`, readable by `ah_reader`) projects open loops
(`ah.loops.status IN ('running', 'waiting', 'paused')`) joined to `ah.loop_run` and the root
`ah.session` without altering `ah.loops.status`'s 24-hour window. It exposes `launch_uid`, raw
`repo`, `canonical_repo` (`ah.canonical_repo(repo)`), `loop`, `mode`, `protocol`, `status`,
`launch_ts`, `last_activity_at` (root and linked lanes), `root_last_activity_at`, `observed_at`,
`waiting_until`, `lanes_total`, `lanes_returned`, `root_agent` and `is_active`. `is_active` is
true for `paused` loops, `waiting` loops whose `waiting_until` is NULL or in the future, and
`running` loops whose `COALESCE(last_activity_at, launch_ts)` is within 2 hours of query time; it
is false otherwise.

For v3 only, the last nonempty line of the latest original-root or exactly linked relaunch
assistant message may be `WAITING: <reason> until <UTC timestamp>` or `PAUSED: <reason>`, with a
nonempty reason. Waits use canonical minute or second UTC forms, for example
`2030-01-02T03:04Z` or `2030-01-02T03:04:05Z`; explicit `+00:00` and second fractions up to six
digits are also accepted. A missing, malformed, non-UTC or nonfuture deadline supplies no waiting
override. `waiting_until` is an explicit observation, never a calculated process deadline.
Newer root conversation, tool or model activity clears an older marker, including physically
later activity at tied timestamps. Child-only activity cannot set, invalidate or revive it.
Expiry is re-evaluated without new transcript bytes and restores ordinary running/stale semantics;
paused has no invented expiry. Terminal evidence wins and clears `waiting_until`.

The efficiency collector labels a root's calls and time by protocol from the `loop_run` window
they fall in, using that run's declared `protocol`. Outside a window, or when the run declares
none, it uses the thread's first human prompt. The stalled-root gauges use the same label. Counts
made before the catalogue knew of the run keep the label they were given.
For the prompt it recognises v3 inline launches through the same pure target grammar.
It labels declared contracts as `v2.0`, `v2.1`, `v4`, `v5`, `v5.5`, `v5.6` or `other` and uses `none`
when no contract or v3 launch is recognised. Explicit unexpired waits
and pauses suppress stalled-root observations, not token/call accounting. Expiry or new root
activity restores the existing stall rules; missing or invalid quiet evidence never suppresses
by inference. Cache upgrades recover retained launch/quiet evidence in bounded scans without
resetting offsets or cumulative counters. This does not establish process liveness or change
unrelated collectors.

### HISTORICAL receipts: `completion_receipt` and start identity

The following describes retained rows and their historical read projection. The supported
collector no longer scans or writes legacy receipts for any harness, including enabled legacy
configurations. It collects new run metadata and state independently. Receipt tables, columns,
history, grants and read queries remain; this is not a deletion or schema retirement.

Migration `025_loop_receipts.sql` adds the collector table `ah.loop_receipt`, primary key
`(machine, kind, path)`, indexed on `(kind, path)`. Historically the hourly collector read, for every configured
repository, the exact files `codex/report-*.md.posted`, `codex/report-*.md.notified` and
`codex/goal-*.md.started` that the wave-notify tool writes beside a report or goal only after the
receiver accepted the report (`.posted`), a successful, non-degraded send (`.notified`) or an
accepted start (`.started`). Current
wave-notify writes `.posted` and no longer writes `.notified`; both remain readable as historical
completion receipts. A `.tmp.notified` or `.tmp.posted` name is not a receipt. A row holds `kind`
(`posted`, `notified` or `started`; migration `035_loop_receipt_posted.sql` adds `posted`), the absolute `path` of the receipt's target (the report or the goal), the receipt text
`content`, its mtime `receipt_mtime`, whether the target exists (`target_exists`, true also when it exists but could not be read, in which
case the hash and line are NULL), `target_sha256`
and, for reports only, `target_line1` (stored only when it is a loop header line, else NULL; the read of
the first line is bounded to 4096 bytes while the digest covers the whole file); plus `repo_origin`, the `owner/repo` of the checkout's
`origin` remote when parsable, and `seen_at`. No report or goal body is stored. The table is not
truncated by rebuild or analytics re-application. Work and Personal repositories are handled
identically. The collector role needs `SELECT, INSERT, UPDATE` on it, which the migration grants to
`ah_ingest` when that role exists at migration time (otherwise provision it with the other
collector tables), and never `DELETE`; readers of `ah.loop_run` receive `SELECT`.

A launch is finished with `end_evidence = 'completion_receipt'` when a `posted` or `notified`
receipt exists for its exact report path and

- its mtime is at or after `launch_ts` and before the next launch of the same report path
  (launches of one report path with equal `launch_ts` leave it unfinished; launches of other
  report paths, including other campaigns in the same `codex/` directory, do not bound it);
- no lane session of the loop starts after the receipt;
- if the content is `sha256:<64 hex> request <id>`, the report existed when collected, the digest
  equals `target_sha256` and `target_line1` is a loop header naming the launch's loop number (a
  digest receipt whose report is missing does not finish the loop); a legacy `request <id>`
  receipt counts on the exact path alone;
- a `posted` receipt's content must be `sha256:<64 hex> receiver <JSON object>` on one line, and
  is checked exactly as a digest `notified` receipt is. It never counts on the path alone.

`end_ts` is the earliest qualifying receipt mtime across machines. Only launches that have a
receipt and are not already finished are examined. A root that pings before moving its report into
place has no receipt, so its loop stays running or stale.

The finish is an observed end, not a claim that nothing happened afterwards. A lane session linked
to the loop that starts after the receipt blocks the finish whenever the loop is next evaluated, but
a loop is re-evaluated only when its root or one of its sessions is re-indexed, so a late lane not
yet indexed, or a root that sends the notification and carries on, leaves it finished. Re-tagging a
root or a rebuild drops `report_write` evidence for good (rows already carrying it stay finished
until then), so a loop with no receipt then reads running or stale unless replacement-launch
or valid exactly attributed state-close evidence establishes its end.

A `started` receipt at the exact goal path of a launch (`loop_run.goal_path`) supplies `repo`,
`loop` and `goal_sha256` when its content is exactly `<owner>/<repo>#loop<N>#<goal sha256>` (`owner/repo`
characters `A-Za-z0-9_.-`, `loop<N>` the launch's own label, 64 lowercase hex). A receipt row is
keyed by goal path and a relaunch overwrites it, so a receipt belongs to a launch only when its
mtime is at most 120 seconds before the launch (clock skew allowance) and before the next launch of
the same goal path. A receipt outside that window is not evidence about the launch and is ignored; a
receipt inside the window of more than one launch (including equal `launch_ts`) cannot be
attributed and leaves all three NULL for each of them. A receipt naming a different loop number is
also ignored. Every other receipt for that goal on every machine must name the same repository as
its own `repo_origin` (compared case-insensitively), agree with the others and not contradict
identity already recorded from the launch or report. Any conflict or missing piece (different
origin, no origin, disagreeing machines, malformed content, or a contradiction) leaves `repo`,
`loop` and `goal_sha256` all NULL; repo is never filled from the origin alone and never from a
basename. A launch finished by a valid completion receipt (the rule above; a running loop gets nothing from
this path) also takes identity from it when the start receipt supplies none. `repo` is the
receipt's `repo_origin`, never the name written in the report header. `loop` and `goal_sha256` are
parsed from `target_line1`, which must match `# Loop: <name> loop<N> · Goal: <64 lowercase hex>`
with `loop<N>` equal to the launch's own label. A receipt with no origin, no usable header (for
example a legacy header without a goal digest) or a header naming another loop contributes
nothing, leaving the other rules' result. Valid receipts on different machines that disagree on
origin or header, or that contradict identity already recorded, leave all three NULL. A valid start
receipt's identity wins; if both exist and disagree on any field, all three are NULL.
Without a receipt the identity rules above are unchanged. The receiver seam
cites this section and "Live loop lifecycle" for both rules.

### Progress fields

Migration `024_loop_progress.sql` adds nullable columns on the same grant-preserving table:

- `lanes_total bigint`: indexed lane sessions; `lanes_returned bigint`: lanes with a recorded
  `lane-return` value. No lanes or no captured returns means NULL, never a fabricated zero. A
  return count does not imply success, nor that every scheduled lane's return was captured.
- `last_activity_at timestamptz`: newest recorded session event time across the root and linked
  lanes; `root_agent text`: the root's recorded harness (`pi`, `claude` or `codex`).
- `llm_calls bigint`: recorded model calls; `input_uncached`, `cache_read`, `cache_write` and
  `output` (all bigint): token totals. Cache writes combine the 5-minute and 1-hour buckets.
  Missing calls or any missing component of a token total leaves that total NULL.
- `priced_cost_usd numeric`: USD through `ah.cost_usd` (see "Pricing" below). No calls,
  any unpriced call or any missing token component leaves the total NULL, not a partial cost or
  zero. It is an estimate from tokens, not an invoice.
- `tool_errors bigint` and `api_errors bigint`: recorded tool failures and API-error calls.
  No tool/call evidence leaves the respective count NULL; known outcomes can establish zero.
  `commits bigint` includes recorded commits/cherry-picks; `pushes bigint` counts recorded pushes,
  one per distinct pushed range and branch (a range reported twice is one push) plus each push
  recorded without a range. A ref range under a `From <url>` fetch header is not a push; only
  ranges under `To <url>`, or with no header, are read as pushes.
  No matching git event leaves the count NULL, rather than claiming none happened.

Lane completion and counts. `ah.v_spawn_outcome.completion_status` and `ah.loop_lanes.spawn_completion` are the
spawn row's own status; where the spawn recorded none they take the child session's lane-return status
(`complete` reads as `completed`, any other status as written), and `lane_return_status` stays the raw value.
A lane resumed after a hand-back has several spawn rows for one child session: `ah.loop_lanes` returns it once,
with its latest spawn's status, and `ah.v_loop_summary.subagents` counts distinct child sessions (a spawn whose
child is not linked yet counts as one). `ah.session_rollup.subagents` still counts spawn rows. These are view
changes: no reparse, no migration.

These project existing catalogue evidence, with the same membership convention as
`ah.v_loop_summary`: root calls/actions inside the launch window and linked lane sessions whole.
Running, waiting, paused and stale roots have no terminal cutoff for progress;
finished roots stop at the recorded end. Session
activity timestamps describe the newest observed root/lane event, not process liveness. There is
no new collector or heartbeat. NULL always means unknown, never an alias for zero.

Every successful refresh post-pass updates open rows (`running`, `waiting` and `paused`) and
roots of dirty root/child sessions, including heuristic lanes and descendants. Dirty-owner
selection uses `loop_run_progress_owner_idx`; it does not walk finished-loop history. Receiver
queries for open loops should include all three statuses, not only `running`. This bounds
progress selection, not the separate lifecycle and identity refreshes described above.
Initial historical fill processes at most 128 additional rows per pass with a transactional cursor
in `ah.meta`, so existing finished rows fill without rebuild and work stays bounded. No refresh
cadence is guaranteed; historical fill may therefore take several passes. Rebuild re-projects
retained transcript evidence. Analytics re-application
preserves values, and both operations preserve table-level consumer SELECT grants. Identity and
lifecycle meanings above are unchanged; consumers should still inspect `observed_at` for freshness.

### Planner and report signals

Migration `026_loop_planner_signals.sql` adds the collector tables `ah.backlog_done_event`, primary key
`(repo_slug, task_key, sha)`, and `ah.backlog_done_scan`, and three nullable `ah.loops` columns:

- `backlog_done_event`: one row per first-parent commit of each explicitly configured read branch
  (the default plus `git.extra_branches`). A merge counts at the merge on that branch, not at its
  second-parent commits. Common `(repo_slug, task_key, sha)` rows count once across branches.
  The backlog task file has frontmatter `status` Done where
  its first parent had another status. Only frontmatter counts; a `status:` line in a task body does
  not. A task file created as Done, or moved while already Done, is not a flip. The collector reads
  the same window as `git_commit`, widens it once per repo to every stored commit (recorded in the
  collector table `ah.backlog_done_scan`, `repo_slug` and `widened_at`), and removes rows in the
  window only when the clone proves the commit is off every configured read branch. A failed extra
  branch fetch refuses the repository pass rather than reconciling a partial scope. Rebuild keeps both tables.
- `tasks_done bigint`: distinct tasks with a Done flip in the loop's `repo` between `launch_ts` and
  `end_ts`, whatever session made the change. Running/waiting/paused windows are open; a stale loop's
  ends at its `end_ts`, the root's last observed activity. NULL when `repo` is unknown or the collector
  has not yet finished that repo's first Done scan (`ah.backlog_done_scan`). Recomputed on every
  refresh because collector rows can arrive after a loop finishes. Qualifying retained state
  evidence, and for a v3 run its counted closeout, supersede this legacy fallback as described below.
- `lanes_reported bigint`: all lanes in the `lanes` list of the latest captured report's
  `## Data`, read under the identity rules above. NULL when no report was captured, its Data is
  absent, invalid or names another identity, or has no `lanes` list. `lanes_total` is unchanged: indexed lane sessions.
  `lanes_accepted` now requires qualifying retained state evidence as described below; report
  Data supplies only `lanes_reported`, never a fallback accepted outcome.

`ah.lane.returns` (migration `040_lane_returns.sql`) holds every `lane-return` block of the lane, oldest first, as a
JSON array of `{at, source, event_uid, status, return}`. `source` is `report` for a block in the lane session's own
`subagent_report` messages, `final_message` for a block in a Claude lane session's last `assistant_text` message
(where a Claude subagent writes its final message), or `hand_back` for a block in a Claude subagent hand-back
(`[Subagent hand-back]`, `<agent-message from="<the lane's agent id>">`) relayed to the lane's parent as an
`agent_message` or `queued_prompt`: a lane resumed after a one-shot hand-back returns again only that way. A block
equal to one already held is the same return. `ah.lane.return_status` and `lane_return` are the latest entry's.
A `report` or `final_message` without a fenced block is a return only when its first non-empty line is exactly
`Status: <complete|partial|blocked|failed>` (trailing spaces allowed); it is stored as
`{"status": <status>, "form": "status_line"}` and nothing else of the message is projected. No status is
inferred from any other text. Lanes indexed before these two sources are re-read once, in bounded batches
behind a transactional cursor, without a rebuild.
A versioned block needs a non-blank string `lane` and a JSON integer `v`. Version 2 accepts
`complete|partial|blocked|failed`. Version 3 also accepts `candidate` for a change awaiting checks.
Every object is stored whole. A new block with an invalid version, lane or status clears an earlier
`return_status`. A refresh with no return preserves the previous pair. This change starts no historical
replay. The earlier free-form object (no `v`) keeps any string `status`.
The block's JSON is decoded, so a fence inside a string never ends it;
the closing fence may sit on its own line or end the JSON's last line, and CRLF line endings are
accepted. `ah.lane.lane_name` is the `lane` of the latest valid v2 or v3 block when the lane has one, else the
spawn name, agent path or agent type as before.

`ah.v_loop_summary.status` is the lifecycle status of `ah.loops` (`running`, `waiting`, `paused`, `stale` or
`finished`), and the launch-resolution `loop_run.status` only while no lifecycle row exists. Its `turns_human`
counts root `human_prompt` and `queued_prompt` messages inside the launch window except relayed agent messages
(`prompt_origin = 'agent_message'`, or text opening `<agent-message `). pi parent wake notices
(`PARENT_WAKE_TEXTS`, sent after a subagent notice) are `task_notification_summary`, not prompts.

`ah.v_notify_lag` has one row per completion notification a session received (message class
`task_notification_summary`, source `subagent-notify` / `subagent-incremental-child-notify`, or raw
Antigravity `subagent_report` with `detail.source` `send_message` / `idle`):
`lag_s` is the wait to the session's next successful assistant model call, and `steered` marks
notifications that joined a turn already running. Notifications steered into a running turn open no
`task_notification` turn, so a turn-origin count under-reports them.

Session capture rules that changed with these columns (parser versions bumped, so a rebuild or
re-parse applies them): a `git commit`, `git push` or `git cherry-pick` that the successful command's
exit status proves ran and succeeded, but that printed no `[branch sha]` line or push range, yields a
`git_event` with `evidence = 'command'`, NULL `sha_short` and `event_uid` `<call>:<op>:cmd<n>`;
output-matched events are not duplicated. Nothing later in the same list or in an enclosing group may
absorb a failure (a later `||`, `;` or newline then another command, `&`, or a pipe without an earlier
`set -o pipefail`), and nothing under `!`, in a keyword compound, a command substitution or a function
body counts; here-document bodies are not commands. pi
`cacheWrite` is stored as `cache_write_5m` with `cache_write_1h = 0` (0 stays 0), so loop
`cache_write` and `priced_cost_usd` are known for pi loops. Codex `cache_write_input_tokens` is stored the
same way (absent means 0, `cache_write_1h = 0`). A zeroed breakdown beside a non-zero total stays NULL.
For pi calls, `llm_call.service_tier` uses the assistant's `loopPiTiming.requestedServiceTier`
(`priority` or `ultrafast`), falling back to the `service-tier` response header and then NULL.
NULL covers calls with no tier evidence, including standard requests with no response header.
The speed change did not bump parser version 12, so it applied to new records, including appends,
without changing tiers that were already indexed. On a later pi parser-version replay, including
version 13 for shell outcomes, the loader keeps a previously known tier for a call at the same
source, byte offset, session and response id when the indexed prefix passes the normal checkpoint
checks. This leaves the call in its existing pricing and performance tier even if the parser's
current precedence would differ. A rewritten or truncated prefix does not inherit tiers. Legacy
runtime hints and stored parser state never supply a tier to a new call. The replay and tier
preservation commit together for each pi transcript.
`loop-pi-speed` custom entries record `speed_change` session events, with the selected root speed
as `value` and the selected lane speed as `detail.lanes`. A pi
`Background task completed|failed: **<agent>**` notification
sets `completion_status` on the spawn row of the async launch named by its
`async-subagent-runs/<runId>` line.

### Retained state-log counts

Two strict body schemas share integer wire `v = 1`; selection is by the open event's fields,
not wire version or date. The original frozen schema uses `open.goal_sha256` and actors
`root`/`dispatcher`/`ext`/`daemon` as defined by that schema. The second pi schema is selected by
`open.charter_sha256`, requires `root = 'llm'`, `root_model` and `first_wave`, and permits
`by` values `root`, `ext` and `daemon`. Its frozen producer SHA-256 is
`2c8b1f7c410536e75c3228d0c85c38c3d27ad1145003099f52dc9bf257d8f21d`.
A `return` may carry an optional `verdict`, `PASS` or `FAIL`.
It rejects legacy-only dispatcher actors, envelope-source admits, gate events and gate/triage
dispatch kinds. Unknown events, unknown members and invalid types invalidate the snapshot;
this is a second validator, not a relaxation of the original validator.

In the pi dialect a valid open, first-wave task list, dispatch or return does not establish
admitted, landed, parked or accepted outcomes. Missing events remain independently NULL, never
invented zero. Explicit valid events project independently, with only `by = 'root'` lands proving
publication. Extension/daemon observations and a return's `landed` claim cannot prove a land.
Shared-position fingerprint conflicts still withhold the affected outcome; a conflicting open
withholds all outcomes. Close attribution and terminal proof retain the full-ledger agreement
requirement. The original dialect's valid-open known-zero policy is unchanged.

The detailed original-dialect rules below retain their historical meaning. References to
`open.goal_sha256` use `open.charter_sha256` for the pi dialect through the same compatibility
slot and exact origin/loop/digest attribution. References to root/dispatcher authority apply to
root alone in the pi dialect. Statements that an open establishes zero apply only to the original
dialect. See [count precedence](docs/loop-counts.md) for the independent v3 trailer fallback.

Migration `032_loop_state_counts.sql` adds `ah.loop_state`, a collector table keyed by
`(machine, path)`. The hourly collector reads exact `codex/state-*-loop<N>.jsonl` files from
explicitly configured repository copies, retaining complete UTF-8 JSONL `content`, absolute
`path`, filename `loop`, checkout `repo_origin`, `state_mtime` and `seen_at`. Contents are
unredacted; rebuild and analytics re-application preserve the table. Files above 16 MiB,
non-regular or unreadable files, invalid UTF-8 and concurrent rewrites are skipped, reported as
`loop_state` errors and retried without a partial snapshot. The configured checkout's canonical
root defines the source boundary; state files and their `codex` directory are opened through
anchored no-follow descriptors. File or directory links and replaced input identities are rejected.

Snapshots join only to already observed `repo`, `loop` and `goal_sha256`: origin matches repo
case-insensitively, the explicit filename loop label matches, and a valid frozen-v1
`open.goal_sha256` matches. Local copy paths need not equal transcript paths. State contents do
not establish identity or lifecycle root activity. A valid attributed root/dispatcher close can
establish completion under the outcome rules below. The open must lie at most 120
seconds before launch and before the next launch of that identity. An open attributable to more
than one same-identity launch, including overlapping skew windows or equal timestamps, supplies
no state override; proximity never chooses a root. Count events lie at or after launch and before the next
launch of that identity; a stale root timestamp is not a state-event cutoff.

With qualifying evidence, `lanes_accepted` counts distinct lanes on `ev=accept` events with JSON
boolean `accepted=true`. A non-empty explicit `lane` is authoritative. A task-only acceptance
identifies a lane only when that exact task has one distinct preceding dispatched lane in the
qualifying cohort; never choose a worker over a reviewer, use timing proximity or infer from a
return. Any unresolved true acceptance leaves `lanes_accepted` NULL, independently of known
landed-task counts. False and string-shaped booleans and return statuses do not add lanes. This
counts observed acceptance events, not final acceptance state: later rejection does not erase an
earlier true event. In the original dialect a valid open without true acceptance establishes zero for `lanes_accepted`.
The separate legacy `tasks_done` override requires a valid attributed closed state log, with
root/dispatcher close authority and agreement across machine copies. It counts distinct exact
tracker IDs on root/dispatcher `ev=land` events using the `tasks_landed` projection, never alias
lands, worker observations or a return's `landed` claim. In the original dialect a qualifying closed log with no such lands
establishes zero; in the pi dialect a qualifying close with absent lands supplies NULL, not zero.
Duplicate events and machine copies do not inflate counts. Without a qualifying closed-state
override, collected Done-flip task counts remain the unchanged fallback. See `docs/loop-counts.md` for precedence.
Invalid framing supplies no state override; torn non-events are ignored while original bytes remain
stored. Without qualifying state evidence, `lanes_accepted` is NULL. No state-only outcome column
takes the Done-flip fallback. `lanes_reported` and `lanes_total` are unchanged.

#### Observed v3 Task-trailer lands

For launches explicitly recorded with `loop_run.mode = 'v3'`, `tasks_landed` can also count
observed Git Task trailers when no qualifying retained state cohort exists. Authoritative state evidence,
including unknown outcomes from conflicting qualified snapshots, keeps precedence. A valid pi
cohort with no explicit root land and no invalid/open/land conflict does not assert a known land
count, so it permits this independent fallback. An invalid or conflicting cohort cannot be used
to claim that lands were absent. v2 launches
and the other state outcome fields retain their existing meanings.

The observed repository set is the authoritative `ah.loops.repo` plus explicit captured
`git_event.remote_url` values on the root or linked sessions inside the launch window. Remotes
are normalised with `ah.remote_slug`; collector repository slugs lose exactly their first
component, retaining owner/repo. Host is not part of this identity. No basename, inferred
`ah.repo.slug`, local file or uncaptured charter supplies repository evidence. This set describes
observed repositories, not proof that every charter repository has been collected.

Only `on_default` commits in the half-open launch window qualify. Its upper bound is the earlier
recorded loop end or following launch on the same root or exact report path. Equal-time launches
on that root or path are ambiguous and supply no trailer count. Exact task IDs are deduplicated
across repositories, collector copies and commits. No matching commit evidence, or any matching
commit whose trailers are still unknown, leaves the count NULL. Observed commits with known
empty Task-trailer arrays can establish zero. Collector-only refreshes recompute these counts,
including finished launches, without changing legacy `tasks_done` or deleting commit history.

Migration `037_git_commit_tasks.sql` adds nullable `ah.git_commit.task_ids text[]` without a
default or historical backfill. The collector retains distinct exact tracker IDs from Git's
terminal Task trailers, validating complete unfolded values rather than body mentions or aliases.
Existing rows stay NULL until rescanned; an observed commit without valid IDs supplies `[]`.
Metadata, statistics and trailers come from one snapshot per pass: the ref resolved once to a
commit and the window fixed once as an absolute cutoff. A commit missing from any of those reads
fails that repository's `git_commit` step and leaves its stored `ah.git_commit` rows and their
off-default reconciliation unchanged; it never supplies `[]` or zeros.
A neutral public alias (`Task: loop<N>-<lane>`, any case) is never a task, even when its lane is
numeric and so has the tracker shape: the collector drops it and the count ignores any already
collected. The private commit that consumes the work carries one `Task: <ID>` per delivered task,
and those IDs are the landed count.

#### V3 closeout delivery counts

The closeout is a v3 run's authoritative delivery record. For a `mode = 'v3'` run that is
`finished` with `end_evidence = 'closeout'`, a non-NULL collected `landed_count` sets both
`tasks_landed` and `tasks_done`, and a non-NULL `parked_count` sets `parks_total`. The counted rows
are the exact-path closeout snapshots with a qualified line 1 whose mtime lies in the run's
half-open window (bounded by the next launch on the same root or exact closeout path); they must
share one hash, and machine copies of that snapshot agree. This override is applied after the
Done-flip, state and Task-trailer projections on every refresh, collector-only passes included,
so it takes precedence over all three for that run. A NULL count leaves that column as the other
projections computed it. When the closeout end is revoked, the next refresh restores the ordinary
values; a v3 run whose repository identity is withdrawn has `tasks_done` NULL. Runs whose end
came only from a transcript write, v3 runs without a counted closeout, and v2 or legacy runs
keep the projections described above. The dialect is never selected by date.

#### State-only outcome normalization

Existing nullable `tasks_admitted`, `tasks_landed`, `parks_total` and `lanes_accepted` columns
project complete qualified wire-v1 state snapshots on every successful refresh, including closed loops
and collector-only passes. There is no new column, default, schema replacement or grant. Projection
uses the same exact origin, filename loop, frozen open-goal and launch-window attribution above.
No report, transcript append, return claim or local-file lookup is a state outcome fallback.
The separately observed v3 Task-trailer fallback for `tasks_landed` is described above. Missing,
invalid or ambiguously attributed state evidence leaves these numeric columns NULL, independently
of legacy transcript structure or progress telemetry. In the original dialect a qualifying valid open establishes known
zero, including when its envelope names tasks but no admit occurred. The pi dialect requires
explicit events and retains NULL for absent outcomes.

- `tasks_admitted`: distinct exact tracker IDs on explicit valid `admit` events. Envelope entries,
  dispatches, accepts and parks do not admit tasks.
- `tasks_landed`: distinct exact tracker IDs on explicit valid `land` events recorded by `root`
  or `dispatcher`. A worker return's `landed` claim is not publication proof. Duplicate lands do
  not add tasks; later `revert` does not erase historical publication.
- `parks_total`: cumulative valid `park` events, including operational aliases. Two parks of the
  same task at different sequence positions are two events. Machine snapshots of the same
  frozen event are one observation, never two parks.
- `lanes_accepted`: the cumulative distinct true-accept lane attribution above, unchanged by later
  rejection. Ambiguous task-only acceptance leaves this field NULL independently of the others.

Tracker IDs match `[A-Za-z][A-Za-z0-9]*-[0-9]+(?:\.[0-9]+)*`, including subtasks; comparisons retain
exact spelling. All other task values are operational aliases, retained in collected bytes but
excluded from admitted/landed tracker totals. Parks and lane attribution still observe aliases.
These counts normalize the canonical state log's events, not its live recovery fold's final task
state; accepting, rejecting, reverting or replaying a return cannot rewrite historical events.

A `close` requires a canonical reason (`nothing-admissible`, `owner-stop`, `blocked` or `budget`),
valid framing, an earlier frozen open and attribution to exactly one launch. Only `root` or
`dispatcher` observations establish this end. `status` becomes the existing enum `finished`, not
an inferred success/partial/blocked outcome. With no existing receipt/replacement end,
`end_evidence` is `state_close` and `end_ts` is the earliest qualifying close across machine copies.
Shared sequence positions must agree before a close is terminal. A torn close, conflicting copies,
wrong identity or overlapping open attribution cannot finish a launch. Lifecycle re-evaluation
starts from existing transcript/receipt evidence each pass, so a removed or invalidated state
snapshot cannot retain a state-only finish. Identity and root activity remain unchanged.

For the original body dialect, every complete framed event is validated against the frozen
public `bin/loop-state` v1 `validate_event` schema before observations are extracted. Its source SHA-256 is
`f44713f19942be7296feb377c79c6e9db4310c0796a0f4869dcd5ecadba00561`; the catalogue contains a local
frozen validator, with no runtime dependency on that CLI or a checkout. The additive optional
`return.artifact` field extends that baseline: it must be a nonempty absolute POSIX path without
NUL and is retained as event metadata, never dereferenced. Existing logs without it remain valid.
The producer supplies the resolved native package artifact path from correlated completion
metadata, not lane-authored text. It names package-normalized output, not raw provider bytes.
Compatible readers must be deployed before producers emit the field. All thirteen event types
retain their existing validation. Unknown events, unknown
members, missing required members and invalid types invalidate the snapshot, including unprojected
return, gate, watch and judgement events. Invalid heartbeat activity alone retains its established
independent unknown-activity policy; it supplies no activity and cannot erase independent counts.
Torn non-events remain ignored.

A complete framed-event fingerprint ledger is retained before projection, actor and launch-window
filters. Frozen `(open timestamp, seq)` identifies repeated snapshots; every shared position must
agree for terminal proof, including returns and non-root closes. Conflicting observations involving
an outcome event leave that count NULL rather than choosing a machine by mtime. Same-position
true/false accepts are contradictory copies and leave acceptance NULL, not a chronological rejection
of an earlier true accept. Dispatch conflicts also withhold acceptance attribution; unrelated counts
remain independent. A conflicting open withholds every outcome.

The migration copies existing receipt SELECT grants to the new table and grants only SELECT,
INSERT and UPDATE to existing `ah_ingest`. Provision these privileges if that role is created
later. Existing relation grants are unchanged.

### Retired live phase and loop summaries

The live phase projection and the paid loop summariser (`loop_live`) are removed. Refresh no
longer writes these `ah.loops` columns: `live_phase`, `phase_since`, `jev_phase`,
`jev_phase_probs`, `active_lanes`, `last_gate`, `last_park`, `last_judgement`,
`last_judgement_at`, `ops_state`, `headline`, `summary`, `summary_generated_at`,
`summary_model`, `final_summary` and `summary_error`. Nor does it append to
`ah.loop_phase_event` or advance the `loops_live_projection_v1` key in `ah.meta`. The columns, the
phase history table and the `loop_live_job`, `loop_live_cache`, `loop_live_budget` and
`loop_live_reservation` tables stay, with their grants, as history. A column holds the value the
projection last wrote before the removal, or NULL; a reader treats either as unknown, not as the
loop's current state. A rebuild truncates `ah.loops` and, through its cascading foreign key,
`ah.loop_phase_event`, so afterwards the columns are NULL and the phase history is empty. The paid
cache keeps the replies it already holds; nothing reads it back. Outcome counts (`parks_total`,
`tasks_admitted`, `tasks_landed`) are unaffected: they follow the collected-state rules above.

The values that remain keep their historical meaning. `live_phase` and `jev_phase` were one of
preparing, working, reviewing, gating, landing, waiting or closing, and `phase_since` the observed
transition time. `active_lanes` was a JSON array of lane, task, title, agent and started_at
objects, `last_gate` an object of sha, scope, exit and at, and `last_park` an object of task, needs
and reason. `last_judgement` was at most 500 characters, `headline` at most 120 and `summary` at
most 600. `summary_error` held finite reason and status labels only.

Migration 029 revokes inherited and default reader and PUBLIC privileges on only the four
`loop_live_*` tables; that is unchanged. A configuration file may still carry a `[loop_live]`
table: loading ignores it.

## Live loop tasks (`ah.live_loop_tasks`)

Migration `043_live_loop_tasks.sql` adds `ah.live_loop_tasks(repo text) RETURNS jsonb`, a
SECURITY DEFINER function with `search_path` pinned to `pg_catalog, pg_temp`, for a consumer that
must not read the catalogue itself. It is migration-owned, not part of the re-applied analytics
files, so EXECUTE grants survive analytics re-application and rebuild. EXECUTE is revoked from
PUBLIC; the migration grants it to `ah_reader` and `ah_loop_tasks` when they exist, and
`roles.sql` grants it to `ah_reader` when it runs after the migration.

`repo` must be an `owner/repo` slug (otherwise SQLSTATE `22023`) and is compared
case-insensitively with `ah.loops.repo`; a loop whose repository identity is unknown is never
returned. The function then admits the caller by its login role, `session_user`, which SET ROLE
cannot change (inside the function `current_user` is the owner): a member of `ah_reader` or of the
schema owner, which can read every row anyway, or a role with a row for that repository in
`ah.live_loop_tasks_scope (role_name name, repo text)`, compared case-insensitively. Anyone else
gets SQLSTATE `42501`, including a login that holds EXECUTE only by switching to a scoped role.
The scope table is migration-owned, revoked from PUBLIC and written by the role script below; no
consumer role can read or write it, and rebuild does not truncate it. While
`ah.meta.rebuild_in_progress` is present the function raises SQLSTATE `55000`.
The result has one entry per `ah.loops` row of that repository whose status is `running`,
`waiting` or `paused`, ordered by launch:

```json
{"loops": [{"loop": 7, "launched_at": "2026-10-19T09:00:00.000000Z", "status": "waiting",
            "waiting_until": "2026-10-19T12:00:00.000000Z", "observed_at": "2026-10-19T10:00:00.000000Z",
            "active_lanes": 3, "tasks": [{"id": "ABC-0123", "title": "Fix the widget"}]}]}
```

`loop` is the number in `ah.loops.loop` (NULL when unknown). Timestamps use the RFC3339
microsecond UTC profile; `waiting_until` is JSON null unless the loop is waiting. `observed_at` is
the last refresh that evaluated the loop: these are observations as of that refresh, not process
liveness. Nothing else is emitted: no session or call ids, paths, hosts, models, costs or
transcript text other than each task's id and title.

A lane is one `subagent_brief` message in the loop's root, or in a session exactly linked to the
run as a relaunch, timestamped at or after `launch_ts`. `active_lanes` counts those whose return
is not recorded. A brief whose first line is exactly
`Lane: <id> · Task: <ID> [(<title>)] · Tier: routine|guarded` names a task (`ah.lane_brief_task`,
migration `090_lane_brief_headers.sql`). The ID is a prefixed tracker ID such as `ABC-0123.2` or a
bare or `#`-prefixed issue number. The ID is returned as written. The parenthesised title is
optional. When present it must contain 1 to 500 characters. An omitted title is returned as an
empty string. Any other brief is a live lane with no task: no task is read from any other line or
text. `tasks` lists the distinct task IDs of live lanes in order of first dispatch, each with the
title of its latest brief. The title is untrusted header text; consumers escape it.

A brief is linked to its dispatching tool call and from there to what the catalogue records:

| Harness | Brief to dispatch | Return recorded when |
|---|---|---|
| Claude Code | brief `event_uid` is `<call_uid>:brief` of the `Agent` call | the spawn row (`spawn_uid` = call) has a completion (a completed foreground result or a task notification), or its child lane holds a `lane-return` |
| Codex | the `spawn_agent` call on the brief's own source line (same session, source and byte offset) | the spawn row has completion from `sub_agent_activity` (`completed` or `interrupted`) or `launch_status = 'error'`, or its child lane holds a `lane-return` |
| pi | brief `event_uid` is `<session>:<entry>:brief:<call_uid>:<index>` of the `subagent` call | an async single launch's spawn row (`spawn_uid` = call) has completion from its notice; a foreground call has ended (its children finished); or, for an asynchronous parallel or workflow run, as many child spawn rows of that run as the call has briefs record completion |

In every harness a dispatch call whose outcome is `error`, `denied`, `interrupted` or `timeout`
started no running lane. Missing evidence is not a return: a brief whose dispatch or completion
is not yet indexed stays live. Known limits: the children of an asynchronous pi parallel or
workflow run return together, because completed children cannot be matched to individual
briefs; Codex lanes spawned from inside a code-mode `exec` script have no brief row and are not
counted; a lane resumed after a recorded return is not live again; and a lane whose process died
without any recorded end stays live until its loop leaves the open statuses.

`sql/live_loop_tasks_role.sql` provisions the consumer role `ah_loop_tasks` (see Roles).

## Live loop detail (`ah.live_loop_detail`)

Migration `044_live_loop_detail.sql` adds `ah.live_loop_detail(repo text) RETURNS jsonb`, a richer
deploy-time snapshot for the same narrow consumer. It is migration-owned, SECURITY DEFINER, STABLE
and pinned to `search_path = pg_catalog, pg_temp`; EXECUTE is revoked from PUBLIC and granted to
exactly the roles `ah.live_loop_tasks` is granted to (`ah_reader` and `ah_loop_tasks` when they
exist, and later by `roles.sql` and `sql/live_loop_tasks_role.sql`). Its slug check (`22023`),
admission by login role against `ah.live_loop_tasks_scope` (`42501`) and rebuild check (`55000`)
are those of `ah.live_loop_tasks`. Lanes, their dispatch and the recorded-return
test are also that function's, with briefs bounded above by the loop window below.

```json
{"schema": 1, "loops": [{"loop": 7, "status": "running", "launched_at": "2026-10-19T09:00:00.000000Z",
  "waiting_until": null, "observed_at": "2026-10-19T10:00:00.000000Z", "last_activity_at": null,
  "lanes": {"total": 3, "running": 1, "returned": 2, "blocked": 1}, "tasks_landed": 1, "commits": 2,
  "tasks": [{"id": "ABC-0123", "title": "Fix the widget", "planned": true, "state": "running"}],
  "events": [{"at": "2026-10-19T09:30:00.000000Z", "lane": "w1", "role": "worker",
              "task_id": "ABC-0123", "kind": "returned", "status": "complete"}],
  "landings": [{"sha": "0123abc", "subject": "feat: widget", "at": "2026-10-19T09:40:00.000000Z",
                "task_ids": ["ABC-0122"]}]}]}
```

Every key is always present and no other key is emitted. `loops` holds the 20 most recently
launched open (`running`, `waiting`, `paused`) loops of the repository, ordered by launch.
Timestamps use the RFC3339 microsecond UTC profile; `waiting_until` and `last_activity_at` may be
null. `tasks_landed` and `commits` are `ah.loops`' columns.

The loop window runs from launch to the earlier of the recorded loop end and the next launch on
the same root or exact report path. `lanes.running` counts lanes without a recorded return,
`returned` those with one, `blocked` returned lanes whose `ah.lane.return_status` is `blocked` or
`partial`, and `total` is their sum. A lane's catalogue row is the `ah.lane` of the child session
its spawn row links to; its role class is `ah.lane.role` after the last `:`. A returned lane is for
the task its lane-return's `task` names when that is a valid ID, otherwise its brief header's.

`tasks` lists the run's first-wave IDs in charter order, then the other IDs named by brief headers
or lane-returns in order of first brief, at most 200. The charter is the newest
`loop_run_metadata` charter row (by `file_mtime`) of the run's exact `goal_path` whose `task_ids`
is not NULL and whose `repo_origin` (ignoring a `github.com/` prefix, case-insensitive) is the
requested repository, so a copy from a collector without the column never hides one that has it
and a same-path copy from another repository or with no origin is never used. Tracker IDs from
brief headers, charters, lane-returns and commit trailers match
`^[A-Z][A-Z0-9]{0,15}-[0-9]{1,6}(\.[0-9]{1,4}){0,3}$`. Only brief headers can also supply bare or
`#`-prefixed issue numbers. `title` comes from the latest brief header for the ID, with an empty
string for an omitted title, or null if no brief names the ID. `planned` is true for first-wave
IDs. `state` is the first that applies: `landed`
(the ID is in the Task trailers of a landing below), `running` (a live lane's header names it),
`blocked` or `returned` (a returned lane for it whose role class starts with `worker` or `senior`
exists: `blocked` when the latest one's `return_status` is `blocked`/`partial`, otherwise `returned`,
including a null or other status), otherwise `planned`.

`events` are the 20 newest lane events: a `dispatched` event at each brief and a `returned` event
at each recorded return (spawn completion, else the lane session's last event), each with the lane
name (the lane row's, else the brief header's, or null), role class, task ID and, for returns only,
the raw `return_status`. Nothing else from `lane_return` is read. `landings` are the 10 newest
on-default `ah.git_commit` rows of the repository, compared after dropping a leading `github.com/`
slug component, committed inside the loop window, whose Task trailers intersect the loop's task
IDs; machine and slug copies count once. Each carries the first seven SHA characters, the first
subject line cut to 200 characters, the commit time and the commit's valid trailer IDs sorted.

## Efficiency classifier

`ah.efficiency_calls(namespaces, session_uid, agent_id)` returns one row per model call with its
`trigger`; `ah.efficiency(...)` sums them per session. Definitions are at the top of
`sql/efficiency.sql`. Rows from pi `usage` entries and compaction summaries are not model calls of
the conversation and are excluded.

Supported today: Claude Code, Codex, pi and OpenCode sessions (OpenCode's native tools: `subagent`
orchestrates, `question` waits on a human, `shell` follows the `Bash` rules with `background` and a
recorded timeout), and Antigravity raw sessions under agy's own tool names: `invoke_subagent` and
`send_message` orchestrate, `ask_question` waits on a human, `schedule` is a wait, `manage_task` and
`manage_subagents` are `status` for the `Action` `list` or `status` (`kill`, and any other
`manage_subagents` action, orchestrate; other `manage_task` actions are work), and `run_command`
follows the `Bash` rules on its `CommandLine`, a `RUNNING` result (moved to the background) counting
as a launch and a `CANCELED` one as an interrupted wait. File, step, web and MCP tools are work, and
the Claude names of the retired converter keep their rules. In a raw session every `USER_INPUT` prompt
sets the trigger `user`; a `SYSTEM_MESSAGE` from another conversation (a lane's brief or report, a
parent's message) sets `agent_msg` and one from the harness (a timer, an idle lane) `event`. The
streaming collector applies the same rules. The classifier uses tool-result byte offsets
and Claude raw-record origin to order events where recorded timestamps tie or disagree with their
physical position. Existing catalogue rows do not acquire these fields merely by applying the
migrations: rebuild from retained transcripts before relying on exact per-call parity. A rebuild
cannot recover transcripts already deleted from their source homes.

## Collector metadata

The collector writes `task_prefix`, `backlog_task`, `backlog_done_event`, `backlog_done_scan`, `collector_mutation_audit`, `git_commit`,
`git_commit_file`, `ci_run`, `installed_feature`, `permission_log` and `loop_run_metadata`. Git subjects, tracker titles, labels and project values,
file paths, repository slugs, workflow names and installed-feature names are stored verbatim.
The collector also writes `loop_state`: complete unredacted JSONL snapshots, including judgement
text, protected like transcripts. They supply progress counts and exactly attributed valid close
evidence for completion, never identity or inferred lifecycle root activity.
Author emails are compared to configured identities but only `author_is_owner` is stored.
Permission logs contribute timestamps, line hashes, tool names, command verbs, classifier reasons
and sub-agent flags, plus bounded metadata added in migration `083_permission_log_and_repl_context.sql`:
a whitespace-collapsed, secret-redacted `description` (at most 200 characters), validated
`agent_type` and `session_uid` identifiers, and for `REPL` rows, re-validated or statically
extracted `inner_tools` and `cmd_verbs` lists (with `cmd_verb` populated from the first verb).
Raw command arguments, `REPL` code and `target` text are never stored. New run metadata contributes only
hashes, qualified closeout, authority and run closeout line 1, mtime, origin, two closeout task counts, one
declared protocol token and a charter's ordered first-wave task IDs (the IDs opening rows under its
`## First wave` heading, and nothing else from the body) alongside its key, never document bodies, titles,
notes or any other task IDs.
Legacy `loop_receipt` rows retain receipt text, qualified report line 1, hashes and origin for
historical reads; new receipt collection is retired globally. These metadata fields may themselves
be sensitive. Protect collector homes, configuration and the catalogue accordingly.

Repositories and homes are explicitly configured. `identities.git_repos` admits exact
`host/owner/name` origins in addition to `git_owners`; admitting one repo never admits or enumerates
its owner's siblings. Fork checks for exact GitHub entries query only those repositories.
The writer's `collect-git` also enforces exact-only admission when no owner is configured,
and reads the explicitly configured extra branches through the same commit/file path.
`git.extra_branches` maps exact origins to additional branch names. Only those heads are fetched,
into remote-tracking refs; local branches and the checkout are unchanged. Commit/file rows are
unioned by natural key and `on_default` retains its literal default-branch meaning. Ordinary
upserts can insert new extra-only commits as false, but preserve existing true flags; only a
successful default fetch followed by atomic audited reconciliation can demote them. That
reconciliation compares default membership, not the observed branch union. Tracker tip
snapshots choose the newest task `updated_at`, default first on ties, and conflicting tracker
configurations refuse the step. Multi-branch snapshots do not infer task removals. When adding a
branch to an already scanned repo, use an explicit `--rescan-days` covering the desired historical
window; adding a branch does not reset its existing scan receipt.

`git.repo_aliases` declares flat `owner/repo` transfers for readers, never source admission.
The writer's `collect-git` publishes the map to the retained `ah.meta.git_repo_aliases` value (key
`git_repo_aliases`); the hourly ingest role receives no new privilege and cannot publish it.
Publication is additive: missing configuration preserves prior mappings and conflicting, chained
or cyclic mappings refuse. Old collector rows, scan receipts and raw transcript evidence are never
rewritten or deleted by alias publication. `ah.canonical_repo(text)` returns the final owner/repo
from either a collector slug or owner/repo; as with existing loop joins, host is not part of that
reader identity. Loop Done counts, v3 Task-trailer counts, v3 and run-folder origin agreement,
`ah.repo` slug resolution, checkout fallback, state-cohort matching and `ah.v_live_loops` use this
seam so pre-transfer and post-transfer origins agree on the canonical repository without failing
closed. Narrow SECURITY DEFINER live-reader functions keep their exact repository admission checks
unchanged; other direct-table readers must explicitly use the canonical seam when grouping
transfers.

`git.ci_retired` skips polling CI runs for the listed repository slugs. The collector still
ingests their commits and retains previously stored CI rows. A failed CI query is an attributable
collection error, not a failed or successful CI run. Other repositories continue independently.
New metadata or state inputs that cannot be read or change during collection are skipped, reported in the
run's `errors` and retried next run; like other step errors they do not fail the run (only
`gh_unavailable` does). Feature
snapshots reconcile removed features; task removal and off-default git flags require a successful
remote fetch. The collector changes remote-tracking git refs, never the working tree or tracker.
The hourly collector validates the server's session and current role as dedicated `ah_ingest`,
rejecting administrative privileges and catalogue-owning role membership before collection.
The guard completes its transaction before writes so each metadata write can commit normally.
The pre-existing writer/indexer `collect-git` path accepts the indexer's connection separately.

Migration `030_collector_mutation_audit.sql` adds the collector table `ah.collector_mutation_audit`.
Each proven off-default reconciliation appends its table name, operation, full natural key in
`row_key`, repository slug, compared ref and resolved commit SHA, and transaction timestamp
`deleted_at`, before mutation in the same transaction. `operation = 'off_default'` records the
existing `git_commit.on_default = false` UPDATE: the commit and its file rows are retained, not
deleted. `operation = 'delete'` records the actual `backlog_done_event` DELETE. For an off-default
UPDATE, `deleted_at` is the reconciliation timestamp, not evidence of physical deletion. Audit
and mutation commit or roll back together; only exact locked rows are mutated. Unknown commits,
on-default commits, unsuccessful fetches and dry runs produce neither mutation nor audit. A shallow
clone never proves a commit left the branch, so it reconciles nothing, and its boundary commits
(those whose parents it cut) supply no `git_commit` or `git_commit_file` rows.
Rebuild preserves this table. The dedicated collector receives SELECT and INSERT on it, never
UPDATE or DELETE; a role provisioned after migration needs those permissions and USAGE on its
identity sequence.

## MCP compatibility

The package supplies one MCP server, including `search_summaries`, `task` and `efficiency`.
Explicit namespace overrides and configured contexts select search scopes, not permissions.
Legacy provenance tools (`session`, `why`, `touched`, `loops`, `task`) default to unscoped output;
the first four support explicit context filtering. Plain-reader role validation and the extended-protocol single-statement SQL guard remain required.
Registering it can disclose unredacted catalogue content to the connected model provider, as
stated above.

## Session enrichment tables (migration 075)

`ah.session_summary` and `ah.session_topic` hold session summaries and topic tags. The rows the
retired `journal-sync` command copied from agentic-journal are kept unchanged; the command, its
`collector.journal_db` key (now refused as unknown), its `agent-history-journal-sync` service and
its `journal_sync.pass` and `journal.read` spans are gone. None of these tables has a foreign key to
`ah.session` (migration 015), so `rebuild` keeps every row.

- `ah.session_summary` gains `source` (`agentic-journal`, the default for existing rows, or
  `catalogue`), `status`, `work_kind`, `content_fingerprint`, `prompt_version`, `effort`,
  `input_tokens`, `output_tokens`, `reasoning_tokens` and `cost_usd`, all NULL on journal rows. A
  unique index on `(agent, session_uid, agent_id)` allows one summary per session; rows whose key is
  not recorded (NULL) never conflict, per PostgreSQL's NULL semantics.
- `ah.session_topic` gains `vocab_version` and `content_fingerprint`, NULL on journal rows.
- `ah.tag_vocab` (`facet` `topic` or `work_kind`, `slug`, `description`, `aliases`, `active`,
  `added_at`) is the controlled vocabulary, loaded only by `agent-history vocab load` from an
  operator file; the package ships none. Deactivated rows are kept. The vocabulary version is the
  sha256 of the active rows sorted by facet and slug, descriptions and aliases included.
- `ah.enrich_failure` (`agent`, `session_uid`, `agent_id`, `step` `summary` or `tags`,
  `attempts`, `last_reason`, `last_at`) records a failing enrichment step by natural key.
- Migration 075 adds `gpt-6-luna` list prices from 2026-09-22 only to a catalogue that already holds
  prices: list prices stay opt-in (`seed-pricing`), so a fresh or unseeded catalogue stays unpriced.

## Session enrichment worker (migration 076)

`agent-history enrich [--every N] [--once] [--limit N] [--session UID]` writes catalogue summaries and
topic tags; `agent-history enrich retag [--topic SLUG | --summaries]` marks them stale. Both use the
writer DSN. It is off unless `[enrich] enabled = true`.

- **Lock and fences.** A pass takes its own advisory lock (`ADVISORY_LOCK + 3`) and skips
  (`enrich_running`, `refresh_running`, `rebuild_in_progress`) while another pass runs, a refresh
  holds the catalogue lock, or the `rebuild_in_progress` marker exists at any age; a marker that
  appears mid-pass stops it before the next batch. Model calls never run inside a database
  transaction.
- **Queue.** Root sessions (`NOT is_subagent`) of `ah.v_session_state` (so never stubs) that are
  settled (`settled_at` not NULL), have a `content_fingerprint` and sit in an `[enrich] namespaces`
  namespace (every `[sources]` namespace when the list is empty), newest `last_event_at` first, at
  most `--limit` (200) a pass. A session is due for one or both steps:
  - **summary:** no summary row, a row whose `source` is not `catalogue`, or a row whose
    `content_fingerprint` or `prompt_version` differs from the session's fingerprint and the current
    prompt version (`summary-v1`);
  - **tags:** at least one active vocabulary topic, and no successful, unsuperseded `ah.enrich_call`
    `tags` row at the session's fingerprint and the active vocabulary version. Loading a changed
    vocabulary therefore makes every session's tags due.
  and that step's `ah.enrich_failure` row, if any, allows a retry (below).
- **Deterministic rows.** A session with no `human_prompt` message, or under 500 bytes of packed
  transcript, gets a summary row with `model = 'none'`, `status = 'unclear'`, `cost_usd = 0`, empty
  outcome lists and as title the first line of its first prompt (80 characters) or `(no content)`, and
  a `tags` ledger row with `model = 'none'`. Nothing is sent and its topic rows are left as they are.
- **Summary row.** One per session by natural key, upserted in place: an existing row keeps its `id`
  (so `ah.chunk.summary_id` stays valid) and its `journal_conversation_id`; a new row gets
  `'ah:' || agent || ':' || session_uid || ':' || agent_id`. The worker sets `source = 'catalogue'`,
  `journal_revision_id = content_fingerprint || ':' || prompt_version || ':' ||` the first 16 hex
  characters of the sha256 of the generated summary (the embedder re-embeds a summary whose revision
  changes, so a regenerated summary with new text is re-embedded and an identical one is not),
  `model`, `effort`, `status`, `work_kind` (NULL without a vocabulary work kind), token counts,
  `cost_usd`, `analysed_at = now()`, `classification` (`work`
  when the namespace profile is `work` or starts with `work-`, else `personal`) and `project` (the
  session repository's name, else the model's `project`, else NULL).
- **Tags.** One predicate per active topic (`This coding-agent session substantively involves:
  <description>`), at most 400 per Decisions call. In one transaction the session's topic rows of
  both provenances are deleted and every answer at or above `[enrich] min_probability` (0.2) is
  inserted with `provenance = 'decisions'`, `confidence` the probability, `vocab_version` and
  `content_fingerprint`, keyed by the summary's `journal_conversation_id` (or the `ah:` form when the
  session has no summary yet). Refused questions get no row.
- **`ah.enrich_call`** is the ledger: one row per step attempted or completed (`outcome` `ok` or
  `failed`), with model, fingerprint, `version` (prompt version or vocabulary version), tokens and
  `cost_usd` from `ah.priced_usd` at the UTC day's list price (Decisions output tokens are free). A
  failed call that reported usage is priced too, including Decisions batches paid for before a later
  batch of the same step failed. `enrich retag` sets `superseded` on `tags` rows (all, or those of
  sessions now tagged with `--topic`); `--summaries` clears `prompt_version` on
  every catalogue summary, whose text stays until it is replaced. Each also clears the step's failure
  rows for the sessions it covers.
- **Budget.** Before each batch of `[enrich] concurrency` sessions the pass sums today's (UTC) ledger
  `cost_usd`; at or above `daily_budget_usd` it stops with `skipped = deferred_budget` and the
  number of sessions left, which is not a failure. Calls in flight may overshoot by one batch. A pass
  whose summary or Decisions model has no `ah.model_pricing` row skips as `unpriced`.
- **Failures.** A step whose call fails, or whose output is not valid against the strict schema
  (reason `other`), was refused (`refused`) or ended early (`incomplete`), records an `enrich_failure`
  row (`attempts`, `last_reason`, `last_at`, `content_fingerprint`) and a `failed` ledger row; the
  previous summary or tags stay. It is retried 5, 30 and 120 minutes after the first, second and
  third failure, then daily; after 5 attempts only a changed content fingerprint (which restarts the
  count) retries it. Success deletes the row. `auth`, `billing_quota` and `route` failures blame no
  session and fail the pass (any usage they report still gets a `failed` ledger row); `rate_limit`,
  `provider_error` and `network` are recorded against the session and end the pass, whether the
  client raised them or returned them (a stream ending in `response.failed` is `provider_error`).
  Reasons are the embedder's fixed set plus `incomplete` and `refused`.

## Manual session tags (migration 077)

The owner can tag a root session by hand, beside the generated Decisions tags, for example to track a
project's cost over time. The enricher and `enrich retag` never write, change or remove manual tags.

- **`ah.session_manual_tag`** (`agent`, `session_uid`, `agent_id`, `tag`, `note`, `added_at`,
  `added_by`), primary key `(agent, session_uid, agent_id, tag)`. `agent_id` is always `''`:
  manual tags attach to root sessions (checked). `tag add`, `rm` and `ls` resolve a sub-agent to its
  root: by `root_session_id`, else, before the root is indexed, by the `root_session_uid` the child
  recorded; a child that recorded none is refused. There is no `session_id` and no foreign key: readers
  join `ah.session` on the natural key, so a tag added before the indexer has seen the session links
  itself when the session appears, and a rebuild or restore needs no relink. It is owner data on the
  rebuild keep-list (Derived data).
- **Format** (checked by the table and the CLI): lowercase letters, digits and `. _ : -`, starting
  with a letter or digit, at most 64 characters, matched against the whole string (a trailing newline
  is refused), so key-value tags such as `project:example` work. Manual tags need not be in the
  vocabulary. `added_by` is a short client label (`cli` by default, `[a-z0-9][a-z0-9._-]{0,31}`);
  `note` is at most 500 characters. Removing a tag deletes its row; there is no history.
- **`ah.v_session_tags`** (`agent`, `session_uid`, `agent_id`, `tag`, `source`, `confidence`,
  `namespace`, `session_id`) unions manual tags (`source = 'manual'`, `confidence` NULL) and
  `ah.session_topic` rows with `provenance = 'decisions'` (`source = 'decisions'`, `confidence` the
  probability, every stored row), for indexed non-stub sessions only. Journal topic rows are left out.
  Readers match a manual tag outright and a Decisions tag at 0.5 or above.
- **`ah.v_manual_tag_cost_daily`** (`tag`, `day`, `sessions`, `priced_cost_usd`, `unpriced_calls`),
  in `analytics.sql` because it reads views that file recreates: per manual tag and UTC day of the
  root session's first event, the number of tagged root sessions, their `ah.v_session_cost` priced
  cost with every descendant session (sub-agents, Codex children; `ah.v_session_tree`'s rule) summed
  once, and the calls left unpriced. Decisions tags are not included. A session with several manual
  tags counts under each, so totals across tags are not additive.
- **Writing.** `agent-history tag add <session_uid> <tag> [--agent A] [--note N] [--by B]`,
  `tag rm <session_uid> <tag> [--agent A]` and `tag ls [<session_uid>] [--agent A]` connect with
  `--dsn`, else the PG variables (`PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER`, `PGPASSWORD`, ...)
  in `$AGENT_HISTORY_TAGGER_ENV`, else `~/.config/agent-history/tagger.env` (under `XDG_CONFIG_HOME`
  when set), meant for the `ah_tagger` role (Roles); they never fall back to the writer DSN. `add`
  resolves an indexed session or sub-agent uid to its root (a Claude sub-agent shares its root's uid;
  other children point at it through `root_session_id`). A session not indexed yet needs `--agent`,
  and so does a uid that more than one agent uses. Adding an existing tag changes nothing (`added`
  false). `add` and `rm` print one JSON object; `ls` prints every tag with its session count and
  latest `added_at`, or one session's tags, tab-separated or as JSON with `--format json`. A
  malformed tag is refused (exit 2) before connecting.
