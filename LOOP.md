# Loop: agent-history

landing: pr
gate: just check
ci-required: ci-success
guarded-paths: src/agent_history/sql/migrations/**, src/agent_history/sql/roles.sql, src/agent_history/sql/tagger_role.sql, src/agent_history/sql/live_loop_tasks_role.sql, src/agent_history/repl_context.py, .github/workflows/publish.yml, .github/workflows/release-please.yml, .github/workflows/grafana-sync.yml, .github/privacy/**, bin/leak-scan, bin/leak-terms-hash, leak-patterns.public.txt, leak-scan.*, hooks/**, LOOP.md

Run the narrowest relevant check locally. Hosted CI runs the full gate (`ci-success`) on each head.
Changes to guarded paths require a review verdict on the exact head before auto-merge.
