"""`agent-history vocab load` and `vocab version` against a disposable catalogue."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from agent_history import load, vocab

DSN = os.environ.get("AGENT_HISTORY_TEST_DSN", "")
pytestmark = pytest.mark.skipif(
    not DSN or "agent_history_test" not in DSN,
    reason="AGENT_HISTORY_TEST_DSN (a *_test database) not set",
)


def synthetic_file(topics=("alpha", "beta", "gamma"), description="A synthetic topic."):
    return {
        "work_kind": [{"value": "build", "description": "Writing new code."}],
        "topics": [
            {"slug": f"synthetic-{t}", "description": description, "aliases": [t]} for t in topics
        ],
    }


@pytest.fixture
def conn():
    connection = load.connect(DSN)
    load.apply_schema(connection)
    connection.execute("DELETE FROM ah.tag_vocab")
    connection.commit()
    yield connection
    connection.rollback()
    connection.execute("DELETE FROM ah.tag_vocab")
    connection.commit()
    connection.close()


def rows(conn):
    result = conn.execute(
        "SELECT facet, slug, description, aliases, active, added_at FROM ah.tag_vocab ORDER BY facet, slug"
    ).fetchall()
    conn.commit()
    return result


def cli(*argv):
    # The DSN travels in the environment, never in argv, so a failing assertion cannot print it.
    return subprocess.run(
        [sys.executable, "-m", "agent_history.cli", *argv],
        env={**os.environ, "AGENT_HISTORY_DSN": DSN, "AGENT_HISTORY_CONFIG": "/dev/null/absent"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_load_is_idempotent_and_the_version_is_stable(conn, tmp_path):
    path = tmp_path / "vocab.json"
    path.write_text(json.dumps(synthetic_file()))
    first = cli("vocab", "load", str(path))
    assert first.returncode == 0, first.stderr
    summary = json.loads(first.stdout)
    assert summary["inserted"] == 4 and summary["updated"] == 0 and summary["deactivated"] == 0
    before = rows(conn)
    version = cli("vocab", "version")
    assert version.returncode == 0 and version.stdout.strip() == summary["version"]

    again = cli("vocab", "load", str(path))
    assert again.returncode == 0, again.stderr
    assert json.loads(again.stdout) == {**summary, "inserted": 0}
    assert rows(conn) == before  # added_at included: nothing was rewritten
    assert cli("vocab", "version").stdout.strip() == summary["version"]


def test_load_deactivates_absent_rows_and_reactivates_returning_ones(conn):
    first = vocab.load(conn, vocab.parse(synthetic_file()))
    second = vocab.load(conn, vocab.parse(synthetic_file(topics=("alpha", "beta"))))
    assert second["deactivated"] == 1 and second["inserted"] == 0
    assert ("topic", "synthetic-gamma", False) in [(f, s, a) for f, s, _, _, a, _ in rows(conn)]
    assert second["version"] != first["version"]
    third = vocab.load(conn, vocab.parse(synthetic_file()))
    assert third == {**first, "inserted": 0, "updated": 1}
    assert all(active for *_, active, _ in rows(conn))


def test_a_changed_description_or_alias_changes_the_version(conn):
    base = vocab.load(conn, vocab.parse(synthetic_file()))["version"]
    changed = vocab.load(conn, vocab.parse(synthetic_file(description="Reworded.")))
    assert changed["updated"] == 3 and changed["version"] != base
    edited = synthetic_file()
    edited["topics"][0]["aliases"] = ["alpha", "first"]
    assert vocab.load(conn, vocab.parse(edited))["version"] not in (base, changed["version"])
    assert vocab.version(conn) == vocab.load(conn, vocab.parse(edited))["version"]


def test_a_malformed_file_changes_nothing(conn, tmp_path):
    vocab.load(conn, vocab.parse(synthetic_file()))
    conn.commit()
    before = rows(conn)
    path = tmp_path / "bad.json"
    path.write_text(
        json.dumps({"work_kind": [], "topics": [{"slug": "Bad Slug", "description": "x"}]})
    )
    result = cli("vocab", "load", str(path))
    assert result.returncode == 2
    assert "Bad Slug" not in result.stderr and "topics[0].slug" in result.stderr
    assert rows(conn) == before
