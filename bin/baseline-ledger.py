"""Verify or regenerate the migration ledger appended to the schema-only baseline dump.

The pg_dump schema body is retained byte for byte. This is not a schema dumper:
when squashing schema changes, produce the schema-only dump separately first.
020 is deliberately recorded without inserting its optional list-price data.
Every migration listed in REPLAYED still runs on fresh databases; all migrations run on upgrades
unless their ledger entry already exists.
"""

from __future__ import annotations

import argparse
from pathlib import Path

SQL_DIR = Path(__file__).resolve().parents[1] / "src" / "agent_history" / "sql"
MARKER = "-- Seed data omitted by the schema-only dump.\n"
# The dump already contains 015-019's schema. 020's data is explicit opt-in.
RECORDED = (
    "015_preserve_journal_links.sql",
    "016_tool_output_offset.sql",
    "017_pi_artifact_evidence.sql",
    "018_git_owner_alias.sql",
    "019_message_record_origin.sql",
    "020_gpt_6_1_sol_pricing.sql",
)
REPLAYED = (
    "021_drop_git_owner_alias.sql",
    "022_live_loops.sql",
    "023_loop_identity.sql",
    "024_loop_progress.sql",
    "025_loop_receipts.sql",
    "026_loop_planner_signals.sql",
    "029_loop_live.sql",
    "030_collector_mutation_audit.sql",
    "032_loop_state_counts.sql",
    "033_nullable_telemetry.sql",
    # The schema-only baseline has no table-local autovacuum reloptions.
    "034_backlog_autovacuum.sql",
    # 025 creates the receipt table on fresh init, so its widened kind check must replay too.
    "035_loop_receipt_posted.sql",
    "036_request_progress.sql",
    "037_git_commit_tasks.sql",
    "038_loop_run_metadata.sql",
    "039_loop_wait_status.sql",
    "040_lane_returns.sql",
    "041_closeout_counts.sql",
    "042_reproject_closeout_edits.sql",
    "043_live_loop_tasks.sql",
    "044_live_loop_detail.sql",
    "045_task_mention.sql",
    "046_subagent_spawn_child_session_idx.sql",
    "047_embed_message_pending.sql",
    "048_session_sequence_queue.sql",
    "049_pi_cost_source.sql",
    "050_source_nul_tail.sql",
    "051_error_classification_queue.sql",
    "052_transcript_fields.sql",
    "053_loop_protocol.sql",
    "054_requeue_synthetic_rollups.sql",
    "055_drop_code_mode_model_calls.sql",
    # The baseline dump keeps the three-agent checks; this widens them on fresh init as well.
    "056_opencode_agent.sql",
    # Redefines the live loop functions in place; the baseline dump has the older bodies.
    "057_opencode_loop_tracking.sql",
    # Widens the agent checks again; the baseline dump keeps the three-agent checks.
    "058_antigravity_agent.sql",
    # Widens the prompt origin check and adds session.launch_kind; the baseline dump has neither.
    "059_automation_origin.sql",
    # Widens the file role check for the OpenCode native roles; the baseline dump has the older check.
    "060_opencode_native_roles.sql",
    # Reclassifies indexed rows; a fresh catalogue has none, so replaying it is a no-op.
    "061_automode_unchecked_denial.sql",
    # Creates ah.price_adjustment; the baseline dump has no such table.
    "062_price_adjustment.sql",
    "063_llm_call_perf.sql",
    "064_tool_call_duration_comment.sql",
    "065_run_tool_refusals.sql",
    "066_review_carry_view.sql",
    # Requeues uncoded refusal candidates; a fresh catalogue has none, so replaying it is a no-op.
    "067_run_refusal_sequences.sql",
    "068_pi_lane_usage_identity.sql",
    # Widens the file role check for the Antigravity raw role; the baseline dump has the older check.
    "069_antigravity_raw_role.sql",
    # Replaces ah.in_run_refusal_scope from 065 (which replays) to add Antigravity's run_command.
    "070_run_refusal_scope_agy_run_command.sql",
    # Replaces ah.v_review_carry from 066 (which replays) to add Antigravity's run_command.
    "071_review_carry_agy_run_command.sql",
    # Data clean-up for upgraded catalogues; it finds nothing on a fresh one.
    "072_antigravity_legacy_leftovers.sql",
    # Adds ah.tool_call.guard_code, its triggers, and bounded refusal/guard backfills.
    "073_run_refusal_and_guard_code.sql",
    # Adds orca_run_id/orca_task_id columns and Orca workspace repo_root/repo_name updates.
    "074_orca_workspace_repo_root_and_run_id.sql",
    # Enrichment columns, ah.tag_vocab and ah.enrich_failure; its price rows need prior opt-in.
    "075_session_enrichment.sql",
    # The enrichment call ledger and the failure fingerprint column.
    "076_enrich_call.sql",
    # Manual session tags (owner data) and ah.v_session_tags; the baseline dump has neither.
    "077_session_manual_tag.sql",
    # Derived Orca task -> run links and session_orca_task_id_idx; the baseline dump has neither.
    "078_orca_task_run_links.sql",
    # Revisit retained authority writes. A fresh catalogue has none.
    "079_requeue_run_authorities.sql",
    # Adds the closeout merge count and enqueues retained run and batch roots.
    "080_loop_execution.sql",
    # Replaces ah.v_review_carry from 071 (which replays) to require explicit exit 0 for agy run_command.
    "081_review_carry_agy_exit_code.sql",
    # Keys ah.parse_issue on (source_id, byte_offset, kind, detail) with a partial sentinel index.
    "082_parse_issue_detail_key.sql",
    # Adds bounded, redacted REPL/permission action columns to ah.permission_log.
    "083_permission_log_and_repl_context.sql",
    # Indexes source_id on every loader-owned table that lacks a leading source_id index.
    "084_owned_table_source_id_indexes.sql",
    # Revisit retained run roots to reconcile duplicate authority rewrites and Measures merges.
    "085_requeue_run_attribution.sql",
    "086_pi_resume_accounting.sql",
    # Adds ah.compaction method and checkpoint columns and classifies the retained pi rows.
    "087_compaction_method.sql",
    # Partial index on ah.request_progress (session_id, response_id) for loop-health lookups.
    "088_request_progress_session_response_idx.sql",
    "089_error_excerpt_candidates.sql",
    # Replaces the lane brief parser and detail projection installed by earlier migrations.
    "090_lane_brief_headers.sql",
    # Requeues uncoded refusal candidates; a fresh catalogue has none.
    "091_workflow_refusal_codes.sql",
    # Adds the collected census merge count and requeues heredoc run writers; a fresh catalogue has none.
    "092_run_census_and_heredoc.sql",
)


def render(sql_dir: Path) -> str:
    """Fail closed if a new migration has not been classified for fresh init."""
    actual = {path.name for path in (sql_dir / "migrations").glob("*.sql")}
    expected = set(RECORDED + REPLAYED)
    if actual != expected:
        raise ValueError(
            f"classify migrations first: missing={sorted(expected - actual)}, new={sorted(actual - expected)}"
        )
    original = (sql_dir / "baseline.sql").read_text()
    if original.count(MARKER) != 1:
        raise ValueError("baseline must contain exactly one seed-data boundary")
    schema, _ = original.split(MARKER)
    keys = ("chunks_reset_at", *(f"migration:{name}" for name in RECORDED))
    return (
        schema
        + MARKER
        + "".join(
            f"INSERT INTO ah.meta (key, value) VALUES ('{key}', now()::text) ON CONFLICT (key) DO NOTHING;\n"
            for key in keys
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write", action="store_true", help="regenerate only the baseline's seed-data trailer"
    )
    args = parser.parse_args()
    try:
        generated = render(SQL_DIR)
    except ValueError as error:
        parser.exit(1, f"{error}\n")
    baseline = SQL_DIR / "baseline.sql"
    if args.write:
        baseline.write_text(generated)
        print("baseline migration ledger regenerated; schema dump retained")
    elif baseline.read_text() != generated:
        parser.exit(1, "baseline migration ledger is stale; run just gen-baseline-ledger\n")
    else:
        print("baseline migration ledger matches classified migrations")


if __name__ == "__main__":
    main()
