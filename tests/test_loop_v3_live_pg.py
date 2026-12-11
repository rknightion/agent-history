"""Outcome counts from the collected v3 state log the pi extension writes."""

import test_loops_pg as helpers
from test_loop_outcomes import encoded
from test_loop_outcomes_pg import collect, launch
from test_loop_v3_state import v3_framed

from agent_history import load

clean = helpers.clean
conn = helpers.conn
pytestmark = helpers.pytestmark


def ext_state():
    """Extension-written dispatches and returns plus a root judgement and park, as a pi v3 run records."""
    rows = v3_framed(
        {
            "ev": "dispatch",
            "task": "EX-1",
            "lane": "one",
            "agent": "worker",
            "run": "run-one",
            "base": "base",
        },
        {
            "ev": "dispatch",
            "task": "EX-2",
            "lane": "two",
            "agent": "senior",
            "run": "run-two",
            "base": "base",
        },
        {"ev": "return", "lane": "one", "run": "run-one", "status": "complete"},
        {"ev": "park", "task": "EX-3", "reason": "decision", "needs": "owner"},
        {"ev": "judgement", "text": "Lane two owns the remaining migration."},
    )
    for row in rows[:4]:
        row["by"] = "ext"
    return rows


def test_v3_state_log_counts_its_park_once_across_machine_copies(clean, tmp_path):
    launch(clean, tmp_path)
    clean.execute("UPDATE ah.loop_run SET mode='v3'")
    clean.commit()
    collect(clean, tmp_path, encoded(ext_state()), copies=2)
    load.post_passes(clean)
    assert clean.execute("SELECT parks_total FROM ah.loops").fetchone() == (1,)
