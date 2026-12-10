"""The enrichment packer: the evaluated caps, secret scrubbing before anything leaves, tiny sessions."""

from __future__ import annotations

from itertools import count

from agent_history import enrich

SEQ = count(1)


def m(cls, text):
    return (None, next(SEQ), "m", cls, text, None, None)


def t(name, error="", is_error=False, answer=None):
    return (None, 0, "t", name, error, is_error, answer)


def body(packed):
    return packed.text.split("<transcript>\n", 1)[1].split("\n</transcript>", 1)[0]


def test_lines_are_labelled_and_clipped_at_the_evaluated_caps():
    packed = enrich.pack(
        [
            m("human_prompt", "h" * 5000),
            m("assistant_text", "w" * 7000),
            m("compaction_summary", "k" * 3000),
            m("interrupt_marker", "ignored"),
            m("queued_prompt", "queued"),
            m("reasoning", "never sent"),
            t("Bash", "z" * 600, is_error=True),
            t("AskUserQuestion", answer="yes, ship it"),
            t("Read"),
        ],
        "claude-synthetic",
        "/work/project",
    )
    lines = body(packed).split("\n")
    assert lines[0] == "human: " + "h" * 4096 + " [...]"
    assert lines[1] == "assistant: " + "w" * 6000 + " [...]"
    assert lines[2] == "compaction: " + "k" * 2048 + " [...]"
    assert lines[3] == "interrupt:"
    assert lines[4] == "human: queued"
    assert lines[5] == "tool Bash: error " + "z" * 400 + " [...]"
    assert lines[6] == "tool AskUserQuestion: answer: yes, ship it"
    assert lines[7] == "tool Read"
    assert "never sent" not in packed.text
    assert packed.text.endswith(
        "<metadata>\nnamespace: claude-synthetic\nworking directory: /work/project\n</metadata>\n"
    )
    assert packed.human_prompts == 1 and not packed.tiny


def test_routine_tool_names_have_a_budget_then_a_count():
    packed = enrich.pack([m("human_prompt", "go")] + [t("Read")] * 1000, "claude-synthetic", None)
    lines = body(packed).split("\n")
    listed = [line for line in lines if line == "tool Read"]
    assert 0 < len(listed) < 1000
    assert lines[-1] == f"[{1000 - len(listed)} routine tool calls omitted]"


def test_head_and_tail_cap_keeps_both_ends():
    rows = [m("human_prompt", "first prompt")]
    rows += [m("assistant_text", f"reply {i} " + "r" * 5000) for i in range(80)]
    rows += [m("human_prompt", "last prompt")]
    packed = enrich.pack(rows, "claude-synthetic", None)
    text = body(packed)
    assert packed.body_bytes > enrich.PACK_CAP
    assert len(text.encode()) <= enrich.PACK_CAP + len("\n[... trimmed ...]\n")
    assert text.startswith("human: first prompt") and text.endswith("human: last prompt")
    assert "\n[... trimmed ...]\n" in text


def test_secrets_are_redacted_before_clipping_and_sending():
    token = "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    long_prompt = "x" * 4089 + " " + token  # the 4096-character clip would cut through the token
    packed = enrich.pack(
        [
            m("human_prompt", f"use {token} now"),
            m("assistant_text", f"export GITHUB_TOKEN={token}"),
            m("human_prompt", long_prompt),
            t("Bash", f"auth failed for {token}", is_error=True),
        ],
        "claude-synthetic",
        None,
    )
    assert "A1b2C3d4" not in packed.text
    assert "[REDACTED]" in packed.text
    assert "gh" + "p_A1" not in packed.text


def test_tiny_sessions_and_their_deterministic_title():
    no_prompt = enrich.pack([m("assistant_text", "a" * 2000)], "claude-synthetic", None)
    assert no_prompt.tiny and enrich.fallback_title(no_prompt) == "(no content)"
    short = enrich.pack(
        [m("human_prompt", "\n  fix the build  \nplease")], "claude-synthetic", None
    )
    assert short.tiny and enrich.fallback_title(short) == "fix the build"
    long_title = enrich.pack([m("human_prompt", "t" * 200)], "claude-synthetic", None)
    assert enrich.fallback_title(long_title) == "t" * 80 + " [...]"
    enough = enrich.pack(
        [m("human_prompt", "p" * enrich.MIN_PACKED_BYTES)], "claude-synthetic", None
    )
    assert not enough.tiny


def test_summary_schema_and_validation():
    schema = enrich.summary_schema(["feature", "bug-fix"])
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(schema["properties"])
    assert schema["properties"]["work_kind"]["enum"] == ["feature", "bug-fix"]
    assert "work_kind" not in enrich.summary_schema([])["properties"]
    good = {
        "title": "t",
        "objective": "o",
        "narrative": "n",
        "outcomes": ["a"],
        "unfinished": [],
        "status": "completed",
        "project": "",
        "work_kind": "feature",
    }
    assert enrich.valid_summary(good, ["feature", "bug-fix"])
    assert not enrich.valid_summary({**good, "work_kind": "other"}, ["feature", "bug-fix"])
    assert not enrich.valid_summary({**good, "status": "done"}, ["feature", "bug-fix"])
    assert not enrich.valid_summary({**good, "outcomes": "a"}, ["feature", "bug-fix"])
    assert not enrich.valid_summary({**good, "extra": 1}, ["feature", "bug-fix"])
    assert not enrich.valid_summary(good, [])  # work_kind present without a vocabulary


def test_instructions_append_only_the_vocabulary_work_kinds():
    assert enrich.instructions([]) == enrich.PROMPT
    text = enrich.instructions([("feature", "New behaviour.")])
    assert text.startswith(enrich.PROMPT) and "<work_kinds>\nfeature: New behaviour.\n" in text


def test_classification_comes_from_the_namespace():
    assert enrich.classification("opencode-work") == "work"
    assert enrich.classification("antigravity-work-b") == "work"
    assert enrich.classification("claude-personal") == "personal"
    assert enrich.classification("pi-workshop") == "personal"
