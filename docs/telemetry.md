---
description: Turn on OpenTelemetry export for agent-history, see the traces, logs and metric families it emits, and load the Grafana dashboards and alert rules.
kind: reference
reader: operator
---

# Telemetry and dashboards

agent-history can export OpenTelemetry metrics, traces and logs over OTLP, and the repository ships Grafana dashboards and alert rules built on them. Export is off until you configure an endpoint. This page covers how to turn it on, what is emitted, and how to load the dashboards and rules.

Telemetry is content-free. It carries counts, durations, fixed enums and identifiers, and never transcript text, SQL, paths or exception messages. Metrics are published only over OTLP: nothing serves a `/metrics` endpoint.

## Turn on export

Export needs the optional `otel` extra. The Compose image has it. For a host install, use `uv tool install '.[otel]'` from a checkout.

A signal is exported only when its endpoint is set.

| Variable | Effect |
| --- | --- |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Base URL. Enables traces, metrics and logs. |
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`, `OTEL_EXPORTER_OTLP_LOGS_ENDPOINT` | Enable only that signal. |
| `OTEL_EXPORTER_OTLP_HEADERS` | Request headers such as authentication, read by the OpenTelemetry SDK. |
| `OTEL_EXPORTER_OTLP_PROTOCOL` and the per-signal forms | Must be `http/protobuf`, the default. Any other value turns export off. |
| `OTEL_EXPORTER_OTLP_TIMEOUT` and the per-signal forms | Export timeout in seconds. The value is held between 0.01 and 10. |
| `OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE` | Leave unset or set to `CUMULATIVE`. Any other value switches metric publication off. |

`OTEL_SERVICE_NAME` and `OTEL_RESOURCE_ATTRIBUTES` are ignored. The resource holds only `service.name`, `service.version` and the SDK's name, language and version, so operator environment never reaches an exported resource.

The Compose file passes only `AGENT_HISTORY_*` variables to the workers. Add the `OTEL_*` variables to the `indexer` service yourself, for example in a `compose.override.yml`:

```yaml
services:
  indexer:
    environment:
      OTEL_EXPORTER_OTLP_ENDPOINT: https://otlp.example.com/otlp
      OTEL_EXPORTER_OTLP_HEADERS: ${OTEL_EXPORTER_OTLP_HEADERS}
```

Set the endpoint to your own OTLP receiver, and keep the credentials in `.env`.

### Metric collection

Metrics come from collectors that run inside the periodic indexer (`index --every`), on their own thread, every `[exporter] refresh_interval` seconds (15 by default). A slow or failing index pass never stops metrics, and a failing collector never fails an index pass.

Collection starts only when the `otel` extra is installed and a metrics endpoint is set. A one-shot `index` never collects. Set `[exporter] state_dir` to a writable directory: it holds the counter offsets and efficiency state that keep counters correct across restarts. If collection cannot start, the indexer keeps indexing, prints `metric collection disabled (config)` and emits a `telemetry.configuration.invalid` log. The `agent-history-metrics-stale` alert rule catches a collection that is absent or no longer completes runs.

If a metric instrument cannot be registered, export keeps the last successfully published snapshot, or has no samples if none has been published. The indexer retries registration when the instrument appears in a later collection and publishes the current snapshot once all its instruments are registered. The failure emits `telemetry.export.failed` when log export is enabled.

By default the collectors are `archive`, `catalogue`, `runs`, `efficiency` and `self`. Of these, `efficiency` reads transcript contents from the configured sources to classify model calls. Archive collection reads file metadata and receipts, and catalogue collection reads database aggregates. Neither reads transcript content. To run without the `efficiency` collector, set `[exporter] collectors` explicitly, for example `["archive", "catalogue", "self"]`.

The archive collector can reuse cold-tier and `.versions` file scans for up to 300 seconds. A change to the newest recognised receipt or the newest entry in the receipt directory invalidates the cache sooner. Unavailable roots or incomplete scans are not cached. Otherwise, cold file and version metrics may not reflect filesystem changes until the next scan.

The catalogue collector runs its cheap sections on every refresh. The table-scanning sections (sources, lag, parse issues, links, embedding counts and loop health) recompute only when a table they read has changed, at most once every 60 seconds, and in any case after 15 minutes. A value can lag a committed change by about a minute, and by 15 minutes at worst.

Each efficiency collection parses transcripts for at most 20 seconds, smallest remaining work first. Unread lines keep their offset for the next collection, so a long first parse delays counts rather than metric freshness. Stored counters are not reclassified when the [classification rules](search-and-sql.md#the-efficiency-classifier) change; new records use the current rules.

For a forked Codex session, the efficiency collector excludes replayed ancestor work and counts the fork's own work. On the next append to a fork tracked by an older collector, it re-reads the file to recover the replay boundary. Already published counter totals remain unchanged, including any ancestor work counted earlier.

With `[efficiency] loop_dsn` configured, each collection fetches a catalogue loop map for metric attribution. An unchanged map is checkpointed on the first collection at least 3600 seconds after its last checkpoint; a changed map is checkpointed immediately. Other state changes can also write `efficiency-state.json`, so its modification time is not a collection health check. If the catalogue fetch fails, the collector uses the last checkpoint for up to 21600 seconds from its fetch time. After that, new events have the loop label `none` until a map is available. `agent_efficiency_loop_map_age_seconds` reports the age of the map used: zero for a successful live fetch and the checkpoint age during fallback. It is absent when no map is available.

## Services

Every worker has a fixed `service.name`.

| Command | `service.name` |
| --- | --- |
| `index`, including `--every` | `agent-history-index` |
| `postpass` run on its own | `agent-history-postpass` |
| `embed` | `agent-history-embed` |
| `enrich` | `agent-history-enrich` |
| `collect-git` | `agent-history-collect-git` |
| `collect` and `agent-history-collect` | `agent-history-collect` |

A post-pass run inside an index pass reports as `agent-history-index`. The metric families are published under `agent-history-index`.

## Traces

Each pass is one internal span. A pass ends before the worker sleeps, so no span covers an idle interval.

| Span | Pass |
| --- | --- |
| `index.pass` | One index pass. |
| `postpass.pass` | A post-pass. |
| `embed.pass` | One embedding pass. |
| `enrich.pass` | One enrichment pass. |
| `collect_git.pass` | One `collect-git` run. |
| `collect.pass` | One `collect` run. |

Span attributes are limited to an allowlist: `agent_history.outcome` (`success`, `skipped` or `error`), `agent_history.skip_reason`, `error.type`, `agent_history.config_key` (the fixed key of a failed configuration), integer counts such as files, lines, rows and errors, and a duration. A failed span has status `ERROR` with no description.

`postpass.pass` also emits fixed `postpass.*` internal child spans for each post-pass step, and `embed.pass` emits `embed.candidates.message`, `embed.candidates.summary`, `embed.candidates.tool_call` and `embed.candidates.tool_op` internal child spans for candidate selection. None of them record SQL statement text or row content. Post-pass result counts can include `dirty_sessions`, `live_loops`, `session_embeddings`, `orchestration_changed`, `loop_roots`, `launches` and `repl_context_backfill`.

An index pass emits an `index.cold_availability.census` internal span for each cold-source census. Its `files` attribute is the number of hot files considered in that namespace; the span duration covers the census.

Embedding and enrichment requests also emit client spans and the GenAI histograms `gen_ai.client.operation.duration` and `gen_ai.client.token.usage`, using the released OpenTelemetry GenAI conventions. They record the model identifier, the provider as `openai-compatible`, token usage when the response states it, and the outcome. They never record input text, vectors, response bodies, headers or URLs. The enricher also counts `agent_history.enrich.steps` and `agent_history.enrich.cost`.

## Logs

Logs are a small set of fixed events, not a copy of the worker output. Each has a constant body equal to its name.

| Event | Severity | Meaning |
| --- | --- | --- |
| `worker.pass.completed` | INFO | A pass finished. |
| `worker.pass.skipped` | INFO | A pass was skipped, for example because another run held the lock. |
| `worker.pass.failed` | ERROR | A pass failed. |
| `outbound.call.failed` | ERROR | An outbound call failed, with a bounded category and any HTTP status. |
| `telemetry.configuration.invalid` | WARN | The telemetry or collection configuration is invalid. |
| `telemetry.export.failed` | ERROR | A metric family was rejected or metric publication failed. |

Worker console output still goes to standard output and error. It is not duplicated into OTLP.

## Metrics

Families fall into five groups. The list is not exhaustive; query your backend for the full set under the `agent_history_`, `agent_sessions_` and `agent_efficiency_` prefixes.

### Index and embedding runs

These describe the latest run, not lifetime totals.

- `agent_history_run_success`, `agent_history_run_duration_seconds`, `agent_history_lock_held`, `agent_history_run_files` (label `result`), `agent_history_run_lines`, `agent_history_run_rows` and `agent_history_last_success_timestamp_seconds`.
- `agent_history_embed_run_success`, `agent_history_embed_run_duration_seconds`, `agent_history_embed_run_items`, `agent_history_embed_run_chunks`, `agent_history_embed_run_api_inputs`, `agent_history_embed_run_cached_inputs`, `agent_history_embed_run_tokens`, `agent_history_embed_run_skipped` (label `reason`), `agent_history_embed_last_success_timestamp_seconds` and `agent_history_embed_last_failure_reason` (label `reason`).
- `agent_history_embed_gc_*` for the embedding vector garbage collection.

### Catalogue state

- `agent_history_sources` (label `status`): source files by status.
- `agent_history_lag_bytes`, `agent_history_nul_tail_bytes` and `agent_history_actionable_lag_bytes`: unindexed source bytes, the part that is an invalid NUL-only tail, and the remainder.
- `agent_history_parse_issues_total` (label `kind`): current parse issues by kind. It is a gauge despite its name.
- `agent_history_unresolved_links` (label `kind`): `spawn_child` and `session_root`.
- `agent_history_dirty_sessions`, `agent_history_rows` (label `table`, an estimate), `agent_history_recent_sessions` (label `machine_state`).
- `agent_history_embed_pending_messages` (chunks awaiting embeddings), `agent_history_embed_failed_inputs` and `agent_history_embed_vectors`.

### Loop health

`agent_history_loop_health_*` gauges describe the latest completed loop per canonical repository and root harness (`pi`, `claude` or `codex`). They carry only the labels `repo` and `harness`, never a loop, session or task. Missing evidence removes a sample rather than publishing zero. See [Completed-loop health observations](https://github.com/rknightion/agent-history/blob/main/docs/loop-health.md) for the definitions.

### Storage and archive

- `agent_sessions_storage_*`, `agent_sessions_filesystem_bytes`, `agent_sessions_filesystem_inodes` and `agent_sessions_hot_retention_*`: files, bytes, age and overdue retention duration of the transcript tiers, with labels such as `tier`, `namespace`, `agent` and `machine`.
- `agent_sessions_archive_*` and `agent_sessions_cold_nfs_mounted`: cold archive receipts, versions and mounts. Configured archive namespaces emit zero file and byte series for empty hot and cold tiers.

### Collector self-health

`agent_sessions_metrics_collection_success`, `agent_sessions_metrics_collection_runs_total`, `agent_sessions_metrics_collection_failures_total`, `agent_sessions_metrics_collection_duration_seconds`, `agent_sessions_metrics_last_success_timestamp_seconds`, and per-section `agent_sessions_metrics_section_*` gauges (label `section`). `agent_history_exporter_collection_duration_seconds` and `agent_history_exporter_collection_errors_total` carry a `collector` label.

### Efficiency

`agent_efficiency_*` counters are derived from the transcripts and carry `agent` and `namespace` labels. Among them:

- `agent_efficiency_llm_calls_total` (labels `role`, `trigger`), `agent_efficiency_input_tokens_total`, `agent_efficiency_output_tokens_total`, `agent_efficiency_model_calls_total` and `agent_efficiency_model_seconds_total`.
- `agent_efficiency_time_seconds_total` (label `state`), `agent_efficiency_poll_calls_total`, `agent_efficiency_poll_seconds_total`, `agent_efficiency_wait_requests_total` and `agent_efficiency_wait_timeout_ms_total`.
- `agent_efficiency_tool_calls_total`, `agent_efficiency_tool_failures_total`, `agent_efficiency_spawns_total`, `agent_efficiency_spawn_errors_total`, `agent_efficiency_compactions_total`, `agent_efficiency_turn_errors_total`, `agent_efficiency_git_pushes_total`, `agent_efficiency_interventions_total`.
- `agent_efficiency_lane_seconds` and `agent_efficiency_first_spawn_seconds` are histograms published as their `_bucket`, `_count` and `_sum` components, each a cumulative counter.
- `agent_efficiency_malformed_records_total` counts complete transcript records the parser could not read. It is zero until one is seen and carries no record content.
- Gauges such as `agent_efficiency_rate_limit_used_percent`, `agent_efficiency_context_fill_ratio`, `agent_efficiency_active_threads` and `agent_efficiency_roots_without_lanes`.

The `protocol` label on `agent_efficiency_root_llm_calls_by_protocol_total` and `agent_efficiency_root_time_seconds_by_protocol_total` includes `v5.6`. The collector uses the declared protocol of the catalogue run window when available, otherwise the first human prompt. Counts recorded before a protocol was recognised retain their original label.

Which transcripts the efficiency counters read is described in [Supported transcript sources](sources.md#efficiency-classification-by-agent).
The Codex efficiency counters do not count usage from forwarded `raw_response_completed` events, even though the [catalogue can record it](sources.md#codex-cli). A reviewer's own token usage record can contribute when its transcript is read.

For a recognised elapsed shell wait, the poll result is `timed_out` even if the command exits. The target still reflects the command: `sleep 1 && gh run view 7` uses `target="ci"`. A Codex empty-input `write_stdin` poll inherits the process target when tracked, or uses `target="other"` otherwise. It reports `result="event"` when its result contains a process exit marker. See [The efficiency classifier](search-and-sql.md#the-efficiency-classifier) for the corresponding call triggers.

For Claude Code, a `Poll` is counted as a sleep wait when it is the only block in its message and the sole pending call is a `REPL` containing only `await sleep(<positive integer>)`. Other `Poll` calls count as work. The sleep wait's poll metrics use `target="sleep"` and `result="timed_out"`; its duration comes from the observed call and result timestamps, not the requested sleep.

The idle-worker and stalled-loop gauges associate native OpenCode and Antigravity lanes with their roots. Catalogue-linked Orca members count as children of their owning root rather than separate roots. An active Orca member prevents its root being counted as idle; an in-flight member also prevents a stall.

### Label values

A label value outside its producer's vocabulary is refused, never rewritten. The `model` label allows only an [explicit list of public model identifiers](https://github.com/rknightion/agent-history/blob/main/src/agent_history/metrics/collection.py), including `auto` (Fireworks Nexus Auto), `codex-auto-review`, `gpt-6.2-sol-fast`, `gpt-6.2-astra-fast`, `deepseek-flash`, `deepseek-v4p1-flash-1214`, `deepseek-v4p1-flash-1214-ultrafast`, `gemini-helium-high`, `gemini-helium-medium`, `gemini-helium-tiered-xhigh`, `accounts/fireworks/models/kimi-k3p1-pro` and `accounts/fireworks/routers/deepseek-flash-latest`: other values become `other` and empty values become `unknown`. Standalone archive namespaces become `<agent>-standalone` and their machine becomes `other`. You can trust exact values through [`[metrics_labels]`](configuration.md#metric-collection). Counters are reset-adjusted per original source before these labels are applied, so restarts and a source disappearing and returning do not reset or double-count a total.

### Names in your backend

A backend can translate metric names. Grafana Cloud maps `service.name` to the `job` label and appends a unit suffix to some names. A gauge with unit `1` gains `_ratio`, so `agent_history_run_success` is `agent_history_run_success_ratio`. `agent_efficiency_wait_timeout_ms_total` becomes `agent_efficiency_wait_timeout_ms_milliseconds_total`, and the histogram components gain `_total`, as in `agent_efficiency_lane_seconds_bucket_total`. The alert rules select those stored names.

## Dashboards

The repository holds two generated Grafana dashboards in [`dashboards/`](https://github.com/rknightion/agent-history/tree/main/dashboards).

| File | UID | Data sources |
| --- | --- | --- |
| `agent-history.json` | `agent-history` | A PostgreSQL data source named `agent-history`, plus `grafanacloud-prom` and `grafanacloud-logs`. SQL over the catalogue with metric panels, including a Loop health tab. |
| `agent-session-archive.json` | `agent-session-archive` | A Prometheus data source chosen by the `datasource` variable (default `grafanacloud-prom`), `grafanacloud-logs` and `grafanacloud-traces`. Health, capacity, worker pipeline, embedding and enrichment, and efficiency. |

Create data sources with these names, or change the constants at the top of the generator scripts and regenerate the files. Point the PostgreSQL data source at the `ah_reader` role, not the writer.

The archive dashboard links to the catalogue dashboard and keeps the selected time range.

The archive dashboard's enrichment panels show estimated step counts by outcome and estimated list-price cost by step over the preceding hour. A session can have several steps or attempts. Enrichment cost is separate from agent session usage. Configure metric export for the enricher as well as the indexer; these panels select `job="agent-history-enrich"`.

On the catalogue dashboard, **Distinct files touched** includes moved and deleted artifact paths. **Most-touched files** ranks file and document paths by changes; reads and links do not count as writes. **Projects in range** weights summary coverage by the number of returned root sessions. Its source returns at most 300 day and project combinations across agents.

The loop panels include reported merge counts, lanes per merge and native compactions. A blank merge count means no verified count, and lanes per merge requires a positive count. Compare `reporting_loops` with `loops` before comparing reported merges across repositories. **No recorded end** does not establish that a process is running.

The compaction measurements distinguish recorded after-sizes from sizes inferred from the next eligible pi call, which can include new input. Unknown token changes are excluded from the total; a negative value means the context grew. The table separately counts known changes and priced compaction calls.

The search panels show summary outcomes and work kinds. An automatic placeholder has no model assessment, and a completed assessment is not a verified merge. Top summary topics count distinct sessions, including journal topics and Decisions matches at confidence `0.5` or above. The session drill-down shows catalogue or journal summaries with their source, status and work kind.

Tool refusals and guard codes are grouped by their recorded pair and are independent of error class. Request recovery decisions include only sessions with recovery telemetry; an unchanged decision does not imply a retry or failure.

Both files are Grafana App Platform `dashboard.grafana.app/v2` resources. Their folder annotation is the placeholder `REPLACE_WITH_FOLDER_UID`. Create a folder, replace the placeholder with its UID, then push the files with `gcx`, the Grafana command-line client:

```sh
gcx resources validate -p <directory> --context <context>
gcx resources push -p <directory> --context <context> --on-error abort
```

To turn on presentation mode on the catalogue dashboard, add `var-redact=on` to its URL. Repository and project fields using the redaction rule hide names outside the [public repository allowlist](https://github.com/rknightion/agent-history/blob/main/grafana/build_catalogue_dashboard.py). An `owner/name` must match the full entry. A bare name matches only a legacy short-name entry, so another repository with a legacy bare name can still remain visible. Names matching your private terms are hidden even if they match the allowlist. Names beginning with `(` are exempt from this rule.

The committed dashboard holds `__AH_PRIVATE_TERMS__` in its redaction pattern. Replace it with your own `|`-separated lowercase list of terms before sharing screenshots. The list is used as a regular expression. Without your list, the pattern does not hide your private terms. Other panels, such as the Loop health tab, show real repository names even in presentation mode. Check the dashboard view for sensitive information before sharing it.

The dashboards are generated by `grafana/build_catalogue_dashboard.py` and `grafana/build_archive_dashboard.py`. Do not edit the JSON by hand.

## Alert rules

[`alerts/grafana-managed/`](https://github.com/rknightion/agent-history/tree/main/alerts/grafana-managed) holds 16 generated alert rules as `rules.alerting.grafana.app/v0alpha1` resources. They read the stored metric names with `job="agent-history-index"` from a data source with the UID `grafanacloud-prom`. Replace `REPLACE_WITH_FOLDER_UID` in the folder annotation and label, then push them with `gcx` as above.

| Rule | Fires when |
| --- | --- |
| `agent-history-index-stale` | No successful index pass for 1800 seconds, held for 30 minutes. Warning, with `page="false"` and `skipinvestigation="true"` labels. |
| `agent-history-index-run-failed` | The latest index run did not succeed. |
| `agent-history-index-lag-stuck` | Unindexed source bytes have not cleared for an hour. |
| `agent-history-metrics-stale` | The metric collection stopped or is absent. Critical. |
| `agent-history-collection-runtime-high` | A metric collection takes more than 60 seconds. |
| `agent-history-collector-section-failing` | A collector section keeps failing. |
| `agent-history-embed-run-failed` | The latest embedding run failed. |
| `agent-history-embed-stale-pending` | No embedding success for an hour while chunks are pending. Critical. |
| `agent-history-sessions-machine-missing` | More than half of recent sessions in shared namespaces have no machine. |
| `agent-history-hot-filesystem-pressure`, `agent-history-cold-filesystem-pressure` | Hot tier above 85 percent used, cold tier above 90 percent. |
| `agent-history-hot-retention-backlog` | The oldest file in a pruned hot namespace is more than 129600 seconds (36 hours) past the configured hot retention period. |
| `agent-history-cold-nfs-unavailable` | The cold archive is not on NFS. Critical. |
| `agent-history-archive-stale` | The latest archive receipt is more than 129600 seconds old. |
| `agent-history-archive-job-failed`, `agent-history-archive-timer-inactive` | The `agent-session-archive` systemd service failed, or its timer is inactive. |

The last two rules read systemd unit state from a node exporter job named `agent-sessions`, and the archive rules assume a cold archive tier. This repository provides neither, so remove the rules you do not use.
