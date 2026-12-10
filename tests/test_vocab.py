"""Vocabulary file validation and the version digest (vocab.py), without a database."""

from __future__ import annotations

import pytest

from agent_history import vocab

FILE = {
    "work_kind": [
        {"value": "build", "description": "Writing new code."},
        {"value": "debug", "description": "Finding a fault."},
    ],
    "topics": [
        {
            "slug": "synthetic-alpha",
            "description": "The first synthetic topic.",
            "aliases": ["alpha"],
        },
        {"slug": "synthetic-beta", "description": "The second synthetic topic.", "aliases": []},
    ],
    "notes": "ignored",
}


def test_parse_keeps_file_order_and_facets():
    entries = vocab.parse(FILE)
    assert [(e.facet, e.slug) for e in entries] == [
        ("work_kind", "build"),
        ("work_kind", "debug"),
        ("topic", "synthetic-alpha"),
        ("topic", "synthetic-beta"),
    ]
    assert entries[2].aliases == ("alpha",)


@pytest.mark.parametrize(
    "change, message",
    [
        ({"topic": []}, "unknown vocabulary keys: topic"),
        ({"topics": None}, "topics must be a list"),
        (
            {"topics": [{"slug": "Upper", "description": "x"}]},
            r"topics\[0\]\.slug must be lowercase",
        ),
        ({"topics": [{"slug": "a", "description": " "}]}, r"topics\[0\]\.description"),
        ({"topics": [{"slug": "a", "description": "x", "aliases": "a"}]}, r"topics\[0\]\.aliases"),
        (
            {"work_kind": [{"value": "a", "description": "x", "aliases": []}]},
            "unknown keys: aliases",
        ),
        (
            {"topics": [{"slug": "a", "description": "x"}, {"slug": "a", "description": "y"}]},
            r"topics\[1\]\.slug repeats",
        ),
    ],
)
def test_parse_refuses_a_malformed_file_without_echoing_values(change, message):
    with pytest.raises(vocab.VocabError, match=message) as error:
        vocab.parse({**FILE, **change})
    assert "Upper" not in str(error.value)


def test_digest_is_order_independent_and_covers_description_and_aliases():
    rows = [(e.facet, e.slug, e.description, list(e.aliases)) for e in vocab.parse(FILE)]
    assert vocab.digest(rows) == vocab.digest(list(reversed(rows)))
    assert len(vocab.digest(rows)) == 64
    changed_description = [(*rows[0][:2], "Other.", rows[0][3]), *rows[1:]]
    changed_aliases = [*rows[:2], (*rows[2][:3], ["alpha", "a"]), *rows[3:]]
    assert vocab.digest(changed_description) != vocab.digest(rows)
    assert vocab.digest(changed_aliases) != vocab.digest(rows)
