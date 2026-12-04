"""The automation filter reaches the vector candidate set before its limits (disposable database)."""

from __future__ import annotations

import pytest
from test_embed_pg import DSN, FakeProvider, db, qvec, run  # noqa: F401
from test_structure_pg import msg, session_row, write

pytestmark = pytest.mark.skipif(
    not DSN or "agent_history_test" not in DSN,
    reason="AGENT_HISTORY_TEST_DSN (a *_test database) not set",
)

from agent_history import load  # noqa: E402
from agent_history.model import SessionKey  # noqa: E402

QUERY = "why were host labels dropped after reload"


def test_exclude_and_only_filter_before_the_vector_limit(db):  # noqa: F811
    conn, ids = db
    auto = SessionKey("claude", "auto-vec")
    rows = [session_row(auto)]
    # 230 automation prompts, each nearer to the query than the eligible paraphrase
    for n in range(230):
        rows.append(
            msg(
                auto,
                f"auto-vec-{n}",
                n + 1,
                "human_prompt",
                f"{QUERY} variant {n}",
                "automation",
                "user",
            )
        )
    write(conn, rows, rel="projects/p/auto-vec.jsonl")
    load.post_passes(conn, None)
    conn.commit()
    assert (
        conn.execute(
            "SELECT launch_kind FROM ah.session WHERE session_uid = 'auto-vec'"
        ).fetchone()[0]
        == "automation"
    )
    provider = FakeProvider()
    run(conn, provider)
    sql = "SELECT message_id, vec_rank FROM ah.hybrid_search(%s, %s::halfvec, NULL, NULL, 20, 0.7, NULL, %s)"
    vec = qvec(provider, QUERY)
    excluded = conn.execute(sql, (QUERY, vec, "exclude")).fetchall()
    # the eligible message is found by the vector branch, not only by BM25
    assert (ids["alloy"], 1) in excluded
    auto_ids = {
        r[0]
        for r in conn.execute(
            "SELECT m.id FROM ah.message m JOIN ah.session s ON s.id = m.session_id WHERE s.launch_kind = 'automation'"
        )
    }
    assert not auto_ids & {mid for mid, _ in excluded}
    only = conn.execute(sql, (QUERY, vec, "only")).fetchall()
    assert (
        only
        and {mid for mid, _ in only} <= auto_ids
        and ids["alloy"] not in {mid for mid, _ in only}
    )
    # the default is unchanged: automation prompts nearer than the paraphrase are returned
    default = conn.execute(
        "SELECT message_id, vec_rank FROM ah.hybrid_search(%s, %s::halfvec, NULL, NULL, 20)",
        (QUERY, vec),
    ).fetchall()
    assert default[0][0] in auto_ids
