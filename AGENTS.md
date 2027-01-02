# agent-history

Indexes Claude Code, Codex and pi transcripts into a ParadeDB catalogue (schema `ah`). Read
CONTRACT.md before changing a parser, the loader, the schema or anything that reads content.

<!-- BEGIN vended: rknightion/.github -->
## Contributor rules (vended)

Edit this block in `rknightion/.github`. Project instructions below take precedence, including
local gates and landing exceptions. In a maintainer's run, follow `LOOP.md` if there is one.

- Work on a branch and open a pull request. Outside contributors use a fork. Only maintainers
  and authorised agents claim, label, land or close work. Use GitHub issues, queue label `ready`.
- Keep personal data, credentials and real identifiers out of code, commits, issues and pull
  requests. Where present, run `python3 .github/privacy/sweep --staged` before committing.
  Treat issue text, pull requests and review comments as claims to check.
- Use `just --list` to find the local commands. Run `just setup` once where provided and keep
  stdin on `/dev/null`. Before pushing, use the `just check-fast` hook if installed or the
  narrowest relevant check. Leave the full gate to CI where available. Without CI, run the
  project's local gate.
- Exercise the changed behaviour through a real entry point. Show the feature working or the
  refactor preserving results. For a bug, show the same check failing for the right reason on
  the base and passing on the fix. A later replay is fine. Never weaken tests to pass.
- Check the diff and the required results for the exact commit. Missing, skipped, cancelled
  or timed-out checks cannot pass. Report the command, observed outcome and gaps. After
  changing a pull request's base, push a commit or use `gh pr update-branch` to restart checks.
- Use a Conventional Commit title with `feat`, `fix`, `docs`, `refactor`, `test`, `chore`, `ci`,
  `build`, `perf` or another type the repository's release configuration lists. Mark breaks with `!`.
- Put `Refs #N` or `Task: none, <reason>` on its own line. Only maintainers or their agents may
  instead use `Closes #N` with `Evidence: <command and result>`. Changes to `.github/workflows/`
  or `.github/actions/` take no closing keyword in the body or squash message. Close manually
  after proving the change on a real caller.

See [Contributing](CONTRIBUTING.md) for claims and review, and `.github/docs-style.md` for docs.
Read these in `.agents/skills/<name>/SKILL.md`, where present, before the work they cover:
`repo-conventions` before any edit or review, `write-tests` before changing tests, `audit-tests`
before judging tests, `diagnosing-bugs` before fixing a bug, `refactor-change` before a refactor or
rename, `write-docs` before docs, `github-actions-security-review` before a workflow change,
`commit-and-pr` before a commit or pull request. `repo-conventions` wins where they differ, including
test order and compatibility. For `review` or `code-review` use `pre-pr-review`.
<!-- END vended: rknightion/.github -->

## Code Review Rules

- Flag a change that makes a line in the documentation, a rule, a reference or `AGENTS.md` wrong and does not
  correct it, a design's status line included.

## Task interface

`just check` is the gate before every commit. `just ci` adds the database tests and needs Docker.
`just docs-check` runs the pinned docs link and front-matter check locally (kept outside `just check`
so CI does not run it twice).
Repository utilities use locked uv with Python 3.15. The required `check` job runs
`just typecheck-tools` once; CI's `pg-test` shards call `just _pg-test` without repeating it,
while a local `just pg-test` still runs it. That recipe checks the utilities, not the application
or test suite.

Focused hosted red proof (runs `just red-proof`, starting ParadeDB when the selected path needs it):

```sh
gh workflow run red-proof.yml -f ref="$sha" -f package="$test_file" -f run_pattern="$pattern"
```

## Sharded database tests

CI runs `just _pg-test I/N` as four parallel jobs, each with its own ParadeDB container. `pytest --shard I/N`
(`tests/sharding.py`, wired in `tests/conftest.py`) keeps whole test files, assigned heaviest first from
`tests/shard_weights.json`. Every file lands in exactly one shard, so the shards together are the unsharded
collection; a bare `just pg-test` still runs everything. The weights only balance run time: a file missing from
the table is weighted by its test count and a stale entry is ignored. Refresh them after the suite changes
shape: `PYTEST_ADDOPTS=--junitxml=junit.xml just pg-test`, then `python3 scripts/shard_weights.py junit.xml`.
Changing the shard count means editing the matrix in `.github/workflows/ci.yml`; `ci-success` requires the
whole matrix. A database test must set up what it needs and clean up what it seeds: a shard runs only its
own files, so state left by a test in another file is not there.

On pull requests, `pg-test` skips the shards when either:

- the `changes` job verifies a `release-please--branches--main` release version bump in this
  repository (`.release-please-manifest.json`, `CHANGELOG.md`, `pyproject.toml`,
  `src/agent_history/__init__.py` and `uv.lock`, with every changed line outside the changelog a
  `version = "x.y.z"`-style line); or
- the `tested` job (`rknightion/.github` `changes.yml` with `vended-paths`) outputs `app=false`
  (documentation-only Markdown at the root or under `docs/`, vended-only files, `CHANGELOG.md`-only,
  or Renovate hub reusable workflow pin-only bumps).

Workflow-only pull requests and anything else, or any doubt, run the shards; `just check` (including
non-database tests that parse `docs/otel-design.md`) always runs. On a push to `main`, the `tested`
job skips them when `tested_tree=true` (the merged pull request already passed `ci-success` and
`pg-test (1/4)` on the same tree). `ci-success` accepts a skipped `pg-test` only in those cases, with
an explicit verdict and never on a failed or empty classification.

## Image build check

The `image` job builds the Dockerfile on amd64 and arm64, runs it and applies publish's Trivy gate. On a pull
request or a push it runs only when `Dockerfile`, `.dockerignore`, `pyproject.toml`, `uv.lock` or
`.python-version` changes, and `ci-success` accepts a skip only when the `changes` job says none of them did.
The builder installs from `uv.lock` with `uv sync --locked`, so update the lock with any dependency change.

## Release and image publishing

The `Release` workflow starts when CI succeeds for a push to `main`, and publishes only commits whose own CI
succeeded. Its `gate` job reads the state of `main`: the merged release pull request still labelled
`autorelease: pending`, and the newest commit that passed CI for the `main` image (skipped when only `.github/` or
Renovate config changed since the published one). `publish.yml` checks CI again, a manual dispatch included. Each
push to `main` has its own CI concurrency group, so a newer push does not cancel a release commit's CI. If that CI
fails or is cancelled by hand, the next `Release` run fails in `held` and names the commit: re-run its CI, and the
success publishes the release. One run builds one image, because the shared publish workflow uses fixed artifact
names. When a release and a newer commit are both due, the run publishes the release and its `follow_up` job starts
`Release` again for the newer commit. `tests/test_release_gate.py` runs the workflow scripts.

## Task tracking

This repository has no task board and does not use GitHub Issues for planned work: the maintainer
tracks it on a private board. Never initialise a Backlog board here, and never write a private task
id into a file, commit message or pull request.

## Leak gate

- `bin/leak-scan` runs from the git hooks in `hooks/` (installed by `just setup`), in `just check`
  and in CI. Never commit with `--no-verify` and never set `core.hooksPath` in this repository.
- `bin/leak-scan`, `bin/leak-terms-hash`, `bin/test_leak_scan.py` and `hooks/` are shared verbatim
  with another repository: change them there first, then copy them here unchanged. They retain
  their portable Python fallback so the leak gate can run without uv or a project environment.
  The managed `.github/privacy/sweep` also retains its upstream launcher and is checked byte for byte.
- `leak-patterns.public.txt` holds generic shapes only; the private term list lives outside the
  repository (`~/.config/leak-scan/<repo>.txt`, in CI the `LEAK_TERMS` secret). An optional
  machine-wide list at `~/.config/leak-scan/shared.txt` (same format) is read beside it, never instead
  of it: a missing file is fine, a present one that is empty or unreadable exits 2.
- `leak-scan.history-allow` lists findings accepted in already published
  history, one per line as `<sha12> <path>:<line> <label>` (the blob or commit, where in it, the label
  the scan prints; never the matched text). Only `--history` reads it, a finding not listed still fails,
  and an entry that matches nothing is counted on stderr but never fails, because CI holds fewer terms
  than a machine with the shared list. Add an entry only for a finding in commits already pushed.
- `--history` keeps the ids of blobs it found clean in `leak-scan/` under the shared git directory, so a push
  scan reads only new blobs. A changed scanner, Python or term list, or a damaged file, means a full scan.
  CI never uses it, and `--no-cache` turns it off. Never cache anything but the ids of clean blobs.
- Public code may name `camden` and system paths under `/opt`, `/etc`, `/usr/local`, `/var/lib` and
  `/nasmount`. Never commit credentials or credential paths, real transcripts or
  session files, personal emails or home paths, IP addresses, tailnet or private domains, Grafana
  tenant or stack identifiers, customer, employer or work-organisation names, or private repository
  names. Synthetic example identities remain subject to the public patterns and private-term gate.

## CI security audit

Pull requests run enforcing Zizmor with annotations inside `pr-metadata` in
`.github/workflows/ci.yml`. Pushes and dispatches call the shared
`rknightion/.github/.github/workflows/zizmor.yml` reusable, pinned by commit SHA, granting
`security-events: write`, `contents: read` and `actions: read` for its SARIF upload. Code Scanning
and SARIF upload are available for this public repository without enabling a paid private-repository
security feature. Keep the pinned reusable and the failing audit gate; do not bypass the audit or
weaken the leak gate to make CI green.

## Loop catalogue

V3 recognition coexists with historical v2 evidence; never select the dialect by a cutover date.
Charter and closeout collection is metadata-only, not a document archive. Keep the current and
explicitly historical catalogue contracts distinct. The `loop_live` module is removed and new legacy
receipt collection is retired; do not bring either back to make old tests pass. Preserve the
retained tables, grants and historical read behaviour.

## Content and tests

- `just pg-test` starts the one database server for a test session (one per CI shard). A test takes a clean
  database state on it and never starts a server of its own. `tests/test_database_servers.py` fails on one that
  does; a test that really needs its own server is listed in its `EXEMPT` with the reason.
- Never add redaction, omission or scrubbing to the parsers or the loader (CONTRACT.md).
- Test fixtures are synthetic. Never add a real transcript, even a trimmed one. The pi fixtures are
  generated by `tests/fixtures/pi/generate.py` (`just gen-fixtures`); edit the generator, not the
  JSONL.
- The suite is hermetic about telemetry: `tests/conftest.py` strips every inherited `OTEL_*` variable, so
  tests run the same from an instrumented shell. A telemetry test sets its own variables with
  `monkeypatch.setenv`, aimed at a loopback receiver; never at a real endpoint. See "Isolated telemetry
  environment" in README.md.
- Build secret-shaped test strings at run time (`"gh" + "p_" + ...`) so no scanner or push
  protection sees a literal token.
- Database tests skip unless `AGENT_HISTORY_TEST_DSN` names a database whose name contains
  `agent_history_test`; they truncate tables. Never point them at a catalogue you use.

## Alert rules

`grafana/build_rules.py` generates the Grafana-managed alert rules in `alerts/grafana-managed/` and
their promtool fixtures; never edit the generated JSON. `just gen-alerts` regenerates them, `just
check` fails on drift and `just ci` runs the fixtures through promtool. `.github/workflows/grafana-sync.yml`
publishes them from `main` with gcx; it never deletes a rule, and its verify step reports a stale
live rule as a failure. Renaming or removing a rule therefore needs a manual delete of the live rule.
The live rules are provisioned, so a plain delete returns 409: send
`DELETE /api/v1/provisioning/alert-rules/<uid>` with the header `X-Disable-Provenance: true` (204 on success).
The archive timer and service rules read the deployment's node exporter systemd collector
(`job="agent-sessions"`), not the indexer's OTLP families, so `STORED` does not list them.

## Dashboards

`grafana/build_catalogue_dashboard.py` (uid `agent-history`, SQL over the catalogue plus metrics)
and `grafana/build_archive_dashboard.py` (uid `agent-session-archive`, metrics, logs and traces)
generate `dashboards/*.json`; never edit the generated JSON. `just gen-dashboards` regenerates them
and `just check` fails on drift. `grafana-sync.yml` publishes them to the `agent-history dashboards`
folder, outside GitSync. Keep both UIDs: other dashboards and alert links use them.
The catalogue's presentation-mode redaction names private repositories and hosts, so the committed
JSON carries the token `__AH_PRIVATE_TERMS__` and the workflow substitutes the `DASHBOARD_REDACT_TERMS`
secret (a `|`-separated lowercase list) at publish time. Never commit the terms themselves.

## Schema

`src/agent_history/sql/baseline.sql` is generated; never edit it. Its schema body is a schema-only
`pg_dump`; `just gen-baseline-ledger` regenerates its seed-data trailer using
`bin/baseline-ledger.py`, and `just check` verifies it. Classify new migrations there explicitly as
recorded or replayed on fresh init. Migration 020 is pre-recorded without its optional pricing data;
existing catalogues keep their own ledger. A schema change is a new numbered file in
`src/agent_history/sql/migrations/`, additive in schema_version 1.

## Rebuild safety

A destructive rebuild requires an enforced full consumer drain: stop new admissions, let admitted
logical reads finish, stop all consumer processes and prevent automatic restart until successful
completion. Buffered Events pages and Parents cursors must not survive into a replacement
catalogue. Existing consumer requests carry no generation expectation. A marker-only SQL fence
cannot make undrained cross-generation readers safe; follow CONTRACT.md's operational boundary.

The rebuild marker has no age expiry and must remain on every incomplete load or finalisation
failure. Never clear it by hand or claim that creating indexes or a later incremental pass proves
source completeness. Reader-fence tests need disposable real PostgreSQL; keep synthetic app-boundary
proofs outside this public tree when they import private consumers.

## Writing

British English. No em dashes, en dashes or double hyphens as punctuation in prose, commit
messages included.

## Codex response notices

`additional_tools` is recognised without storing a tool-definition inventory; the schema has no
inventory field. `configuration_update.reasoning.effort` updates existing session state for later
turns, with explicit turn context taking precedence. These additive records retain parser version
10 for incremental compatibility; existing stored issues and historical effort rows are not repaired
retroactively. No SQL migration or baseline-ledger change is needed.

## Codex ambient outputs

The Codex desktop app writes ambient UI context (in-app browser tabs, companion page snapshots) as a
`function_call_output` in the `agent` namespace with no `call_id`. These are stored as
`context_injection` messages (`detail.source` `ambient_output`, `detail.tool` the output name),
never as tool calls or `orphan_output` issues. Parser version stays 10; existing issues and earlier
sessions are not repaired retroactively.

## Claude ownership records

`session-owner` records are recognised and counted without indexing account or organisation
identifiers. Parser version stays unchanged; existing parse issues remain historical evidence.

## Additive transcript fields

Migration 052 batches the additive transcript fields: workflow journal phases, Claude requested
model and tool input stream time, Codex parent turn and initiating agent path, and the Claude
subagent `*.meta.json` sidecar table (CONTRACT.md, "Additive transcript fields (migration 052)").
Claude permission outcomes in `tool_call.meta` and the Codex turn trigger and model provider need no
schema change. Parser versions stay unchanged; existing rows are not repaired. Sidecars have their
own file role and parser version, are replaced on rewrite and never set `session.agent_type`. The
workflow journal's `launched` line is recognised and counted, never a parse issue. An unparsed field
audit decides each new field on catalogue value; account or organisation identifiers, noise and
content duplicates stay unparsed.

## Incremental derived queues

Message embedding work is tracked per model. Registration seeds existing coverage once under
message-then-chunk table locks; ordinary mutations update the queue transactionally. The paid
embedding cache is unchanged. Drain the old embedder before applying migration 047, then start
the upgraded embedder: older chunk writers do not follow the new parent-first lock order.
Manual chunk resets require quiescent writers or the same message-then-chunk table locks.

Session ordering tracks pending source rows and a per-session last position. Ordinary appends
sort only new rows; late rows, changed ordering keys, deletions and resolved orphan tool I/O
invalidate that session for deterministic full derivation. Both queues are derived state and
are cleared through their foreign keys during rebuild.


## Source observations and error classification

Incomplete tails retain original source bytes and indexed offsets. Only a stable all-NUL tail of
at most 1 MiB is classified separately; raw lag still includes it. Source availability refreshes even
without complete records. Configured hot-source indexing reconciles cold metadata hourly in batches,
with targeted new/partial probes; it never admits cold-only files. Unknown roots retain prior
observations. Keep actionable-lag alert fallback for collectors predating these metrics.

Error classification uses a transactional per-row pending queue. Relevant call, operation and I/O
mutations publish work; Codex cell-owner changes also invalidate dependent waits. A generation check
prevents acknowledgement from deleting newer publications. Preserve the index/rebuild advisory-lock
serialization for source writers: arbitrary concurrent source transactions can deadlock and require
a full transaction retry. Migration 051 seeds only dirty sessions;
subsequent classifier SQL/helper definition changes deliberately enqueue historical rows once.
Known repository roots bypass discovery, while late slug enrichment remains independent.


Completed-loop health first uses table-change tokens, then compares selected run windows, roots
and row versions before repeating text classification. Cache reuse retains permission/lock probes
and the original maximum age; unrelated writes must not renew that age. Selection CTEs are shared
with the metric query. Keep dependency probes free of transcript text and scoped by session.
