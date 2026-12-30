set shell := ["bash", "-euo", "pipefail", "-c"]

# Match the locked project environment and its .python-version.
python := "uv run --locked python"

# renovate: datasource=docker depName=paradedb/paradedb
paradedb_image := "paradedb/paradedb:18-v0.27.1@sha256:5b4acb9de782433c2c990d2285dcc66db7bf85a1f3b2bc2025ac4660408193e3"

# renovate: datasource=docker depName=prom/prometheus
prometheus_image := "prom/prometheus:v3.15.0@sha256:efd719c99d83b060d9daefdcf00360461adf279f45ef5391f8d111892118753e"

# List the recipes
default:
    @just --list

# Create the dev virtualenv and install the leak-gate git hooks
setup: hooks
    uv sync --locked --group dev

# Keep these exact paths at 120 for the shared container smoke, pinned pi fixture
# sources, two fixture bindings on one noqa, and the exact scanner guard.
fmt_120_paths := "./tests/container_writer.py ./tests/fixtures/pi/generate.py ./tests/fixtures/pi/lineage.py ./tests/fixtures/pi/parent_wake.py ./tests/test_loop_health_pg.py ./tests/test_python_floor.py"
fmt_100_excludes := prepend("--extend-exclude ", fmt_120_paths)

# Format at the default width, with a separate 120-column pass for the retained paths
[group('dev')]
fmt:
    uv run --locked --group dev ruff format {{ fmt_100_excludes }} .
    uv run --locked --group dev ruff format --line-length 120 --force-exclude -- {{ fmt_120_paths }}
    just --fmt

# Check the same formatter partition without changing anything
[group('check')]
fmt-check:
    uv run --locked --group dev ruff format --check {{ fmt_100_excludes }} .
    uv run --locked --group dev ruff format --check --line-length 120 --force-exclude -- {{ fmt_120_paths }}
    just --fmt --check

# Lint Python and the justfile
[group('check')]
lint:
    uv run --locked --group dev ruff check --select E4,E7,E9,F,PGH,TID251 --ignore E731,E741 .
    uv run --locked --group dev python scripts/check_python.py ruff
    just --dump --dump-format json > /dev/null

# Type-check the same tracked Python inventory as the wider Ruff pass.
[group('check')]
typecheck-tools:
    uv run --locked --group dev python scripts/check_python.py ty

# Unit tests (database tests skip without AGENT_HISTORY_TEST_DSN; `just ci` runs them).
# Run serially when AGENT_HISTORY_TEST_DSN is set, because database tests truncate shared tables.
[group('check')]
test:
    #!/usr/bin/env bash
    set -euo pipefail
    parallel=(-n auto)
    if [ -n "${AGENT_HISTORY_TEST_DSN:-}" ]; then parallel=(); fi
    uv run --locked --group dev python -m pytest ${parallel[@]+"${parallel[@]}"} -q
    python3 -m unittest discover -s bin -p 'test_leak_scan.py'

# One synthetic collection rendered as Prometheus text and decoded OTLP, every mapped family compared
[group('check')]
otlp-parity:
    uv run --locked --group dev python -m pytest -q -rs tests/test_otlp_bridge.py tests/test_metrics_exposition_golden.py

# The pre-commit gate: format, lint, tests and the leak gate
[group('check')]
check: fmt-check lint typecheck-tools baseline-ledger-check alerts-check dashboards-check test leak

# check plus the legs that need a Docker daemon
[group('check')]
ci: check pg-test alerts-test

# Needs a Docker daemon: the database tests against a disposable ParadeDB container. With no
# argument it runs every test; "I/N" runs shard I of N (whole test files, balanced by recorded
# run time), so CI can give each shard its own container. See tests/sharding.py.
[group('check')]
[positional-arguments]
pg-test shard="": typecheck-tools (_pg-test shard)

# Run the database shard without typecheck-tools; CI runs the type check once in the required check job.
[positional-arguments]
[private]
_pg-test shard="":
    #!/usr/bin/env bash
    set -euo pipefail
    shard_args=()
    if [ -n "${1:-}" ]; then shard_args=(--shard "$1"); fi
    {{ just_executable() }} --justfile "{{ justfile() }}" --working-directory "$(pwd)" _pg-pytest ${shard_args[@]+"${shard_args[@]}"} tests

# Run one focused pytest path and -k selector for hosted red-proof runs, starting ParadeDB when needed
[group('check')]
[positional-arguments]
red-proof package run_pattern:
    #!/usr/bin/env bash
    set -euo pipefail
    package="$1"
    run_pattern="$2"
    if [ ! -e "$package" ]; then
        echo "missing test path: $package" >&2
        exit 1
    fi
    needs_pg=false
    if [ -d "$package" ] && [ -n "$(find "$package" -name '*_pg.py' -print -quit)" ]; then
        needs_pg=true
    elif [[ "$package" == *_pg.py ]]; then
        needs_pg=true
    elif grep -rqE 'AGENT_HISTORY_TEST_DSN|scratch_conn|test_loop_identity_pg|pytest\.mark\.pg' "$package"; then
        needs_pg=true
    fi
    tmp="$(mktemp -d)"
    trap 'rm -rf "$tmp"' EXIT
    report="$tmp/proof.xml"
    if [ "$needs_pg" = true ]; then
        {{ just_executable() }} --justfile "{{ justfile() }}" --working-directory "$(pwd)" _pg-pytest "--junitxml=$report" -k "$run_pattern" -- "$package"
    else
        uv run --locked --group dev python -m pytest -q -rs "--junitxml=$report" -k "$run_pattern" -- "$package"
    fi
    {{ python }} - "$report" <<'PY'
    import sys
    import xml.etree.ElementTree as ET

    cases = list(ET.parse(sys.argv[1]).iter("testcase"))
    if not any(
        case.find("skipped") is None
        and case.find("failure") is None
        and case.find("error") is None
        for case in cases
    ):
        sys.exit("No selected test passed (none matched or all were skipped)")
    PY

[positional-arguments]
[private]
_pg-pytest *args:
    #!/usr/bin/env bash
    set -euo pipefail
    name="agent-history-test-$$"
    admin="$({{ python }} -c 'import secrets; print(secrets.token_hex(16))')"
    writer="$({{ python }} -c 'import secrets; print(secrets.token_hex(16))')"
    reader="$({{ python }} -c 'import secrets; print(secrets.token_hex(16))')"
    docker run -d --rm --name "$name" -e POSTGRES_PASSWORD="$admin" -e POSTGRES_DB=agent_history_test \
        -p 127.0.0.1::5432 "{{ paradedb_image }}" postgres -c session_preload_libraries=pg_ivm > /dev/null
    trap 'docker rm -f -v "$name" > /dev/null 2>&1 || true' EXIT
    for _ in $(seq 1 90); do
        docker exec "$name" pg_isready -h 127.0.0.1 -U postgres -d agent_history_test > /dev/null 2>&1 && break
        sleep 1
    done
    docker exec "$name" pg_isready -h 127.0.0.1 -U postgres -d agent_history_test > /dev/null
    docker exec -i "$name" psql -q -X -U postgres -d agent_history_test \
        -v writer_password="$writer" -v reader_password="$reader" < src/agent_history/sql/roles.sql
    port="$(docker port "$name" 5432/tcp | head -n 1 | sed 's/.*://')"
    base="127.0.0.1:${port}/agent_history_test"
    AGENT_HISTORY_TEST_DSN="postgresql://ah_writer:${writer}@${base}" \
    AGENT_HISTORY_TEST_READER_DSN="postgresql://ah_reader:${reader}@${base}" \
    AGENT_HISTORY_TEST_ADMIN_DSN="postgresql://postgres:${admin}@${base}" \
    AGENT_HISTORY_CONFIG=/dev/null \
        uv run --locked --group dev python -m pytest -q -rs "$@"

# Check docs/ page kinds and links using the docs-check pin in .github/workflows/ci.yml
[group('check')]
docs-check:
    #!/usr/bin/env bash
    set -euo pipefail
    sha="$({{ python }} -c '
    import re
    from pathlib import Path
    m = re.search(
        r"uses:\s*rknightion/\.github/\.github/actions/docs-check@([0-9a-f]{40})\b",
        Path(".github/workflows/ci.yml").read_text(encoding="utf-8"),
    )
    if not m:
        raise SystemExit("docs-check pin not found in .github/workflows/ci.yml")
    print(m.group(1))
    ')"
    uv run --no-config "https://raw.githubusercontent.com/rknightion/.github/${sha}/.github/actions/docs-check/docs_check.py"

# Read-only natural-key readback after deployment. Supply the exact candidate schema_hash, not
# a moving installed version; AGENT_HISTORY_READER_DSN stays in the environment, never argv.
# Output contains IDs and scalar telemetry only. Producer v1 is not proof of a producer build SHA.
[group('verify')]
[positional-arguments]
verify-request-progress-catalogue namespace session request expected_schema_hash:
    #!/usr/bin/env bash
    set -euo pipefail
    export AH_VERIFY_NAMESPACE="$1" AH_VERIFY_SESSION="$2"
    export AH_VERIFY_REQUEST="$3" AH_VERIFY_SCHEMA="$4"
    uv run --locked --group dev python - <<'PY'
    import json
    import os
    import re
    import psycopg
    from agent_history.parse_pi import PARSER_VERSION
    expected = os.environ['AH_VERIFY_SCHEMA']
    if not re.fullmatch('[0-9a-f]{64}', expected):
        raise SystemExit('expected_schema_hash must be an exact 64-character lowercase digest')
    with psycopg.connect(os.environ['AGENT_HISTORY_READER_DSN'], connect_timeout=5) as conn:
        conn.execute('SET TRANSACTION READ ONLY')
        conn.execute("SET LOCAL statement_timeout='60s'")
        metadata = dict(conn.execute("SELECT key,value FROM ah.meta WHERE key IN ('schema_hash','parser_version_pi')"))
        if metadata.get('schema_hash') != expected or metadata.get('parser_version_pi') != PARSER_VERSION:
            raise SystemExit('exact catalogue schema/parser version mismatch')
        row = conn.execute('SELECT p.request_uid,p.producer_version,p.provenance,p.state,p.started_at,p.ended_at,'
                           'p.written_at,p.last_model_event_at,p.last_provider_event_at,p.last_keepalive_at,'
                           'p.model_events,p.reasoning_completed,p.reasoning_deltas,p.provider_events,p.keepalives,'
                           'p.response_id,r.attempt_uid,r.code,r.disposition,r.reason '
                           'FROM ah.request_progress p JOIN ah.session s ON s.id=p.session_id '
                           'LEFT JOIN ah.request_recovery r ON r.session_id=p.session_id AND r.response_id=p.response_id '
                           'WHERE p.namespace=%s AND s.agent=\'pi\' AND s.session_uid=%s AND s.agent_id=\'\' '
                           'AND p.request_uid=%s AND p.producer_version=1 LIMIT 1',
                           (os.environ['AH_VERIFY_NAMESPACE'],os.environ['AH_VERIFY_SESSION'],os.environ['AH_VERIFY_REQUEST'])).fetchone()
        if row is None:
            raise SystemExit('no matching natural request evidence; deployment/transport not proved')
        print(json.dumps({'schema_hash':expected,'parser_version_pi':PARSER_VERSION,'request_evidence':row},default=str))
    PY

# Verify the generated fresh-init migration ledger against the classified migrations
[group('check')]
baseline-ledger-check:
    {{ python }} bin/baseline-ledger.py

# Verify the generated Grafana alert rules and fixtures match grafana/build_rules.py
[group('check')]
alerts-check:
    {{ python }} grafana/build_rules.py --check

# Verify the generated dashboards match their generators in grafana/
[group('check')]
dashboards-check:
    {{ python }} grafana/build_catalogue_dashboard.py --check
    {{ python }} grafana/build_archive_dashboard.py --check

# Needs a Docker daemon: run the alert rule fixtures through promtool
[group('check')]
alerts-test:
    docker run --rm --entrypoint promtool -v "{{ justfile_directory() }}/alerts/grafana-managed/fixtures:/fixtures:ro" \
        "{{ prometheus_image }}" test rules /fixtures/embed.test.yaml /fixtures/indexer.test.yaml

# Regenerate the Grafana alert rules and their promtool fixtures
[group('gen')]
gen-alerts:
    {{ python }} grafana/build_rules.py

# Regenerate the dashboards from their generators in grafana/
[group('gen')]
gen-dashboards:
    {{ python }} grafana/build_catalogue_dashboard.py
    {{ python }} grafana/build_archive_dashboard.py

# Regenerate the baseline's seed-data trailer, retaining the schema-only dump
[group('gen')]
gen-baseline-ledger:
    {{ python }} bin/baseline-ledger.py --write

# Regenerate the synthetic pi session fixtures
[group('gen')]
gen-fixtures:
    {{ python }} tests/fixtures/pi/generate.py

# Install the leak-gate git hooks from hooks/
[group('dev')]
hooks:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ -n "$(git config --get core.hooksPath || true)" ]; then echo "core.hooksPath is set; unset it" >&2; exit 1; fi
    dir="$(git rev-parse --git-path hooks)"
    mkdir -p "$dir"
    for hook in pre-commit commit-msg pre-push; do install -m 0755 "hooks/$hook" "$dir/$hook"; done

# Scan the tree and every reachable commit for forbidden terms; verify the installed hooks
[group('check')]
leak:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ -n "$(git config --get core.hooksPath || true)" ]; then echo "core.hooksPath is set; unset it" >&2; exit 1; fi
    dir="$(git rev-parse --git-path hooks)"
    for hook in pre-commit commit-msg pre-push; do
      cmp -s "hooks/$hook" "$dir/$hook" && [ -x "$dir/$hook" ] || { echo "hook $hook is missing or differs from hooks/$hook; run just setup" >&2; exit 1; }
    done
    # CI sets LEAK_SCAN_PUBLIC_ONLY=1 for fork pull requests, which get no secrets; the scan says so.
    flag=()
    if [ "${LEAK_SCAN_PUBLIC_ONLY:-}" = "1" ]; then flag=(--public-only); fi
    python3 bin/leak-scan --path . ${flag[@]+"${flag[@]}"}
    python3 bin/leak-scan --history ${flag[@]+"${flag[@]}"}
