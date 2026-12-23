"""Pure helpers of the PostgreSQL writer: derived columns and experience content."""

from memos.configs.project_memory_limits import LIMITS, count_units
from memos.project_dbs.item import ExperienceCard, JsonPart, Source
from memos.project_dbs.postgres_writer import (
    anchor_keys,
    conversation_ids,
    experience_content,
    merge_sources,
)


def test_merge_sources_one_item_per_conversation():
    existing = [{"conversation_id": "c1", "user_ids": ["a"], "agent_id": None, "note": 1}]
    merged = merge_sources(
        existing,
        [
            Source(conversation_id="c1", user_ids=["b", "a"]),
            Source(conversation_id="c1", user_ids=["c"], agent_id="codex"),  # other agent
            Source(user_ids=["a"]),
            Source(user_ids=["a"]),  # duplicate without a conversation
            Source(user_ids=["b"]),  # other member without a conversation
        ],
    )
    assert merged == [
        {"conversation_id": "c1", "user_ids": ["a", "b"], "agent_id": None, "note": 1},
        {"conversation_id": "c1", "user_ids": ["c"], "agent_id": "codex"},
        {"conversation_id": None, "user_ids": ["a"], "agent_id": None},
        {"conversation_id": None, "user_ids": ["b"], "agent_id": None},
    ]


def test_conversation_ids_skip_empty_and_dedupe():
    sources = [
        {"conversation_id": "c2"},
        {"conversation_id": None},
        {"conversation_id": ""},
        {"conversation_id": "c1"},
        {"conversation_id": "c2"},
    ]
    assert conversation_ids(sources) == ["c2", "c1"]


def test_anchor_keys_use_key_or_canonical_json():
    anchors = [
        JsonPart.model_validate({"key": "file:a.py", "line": 3}),
        {"path": "b.py", "kind": "file"},
        {"key": ""},  # empty key: falls back to the JSON form
        {"key": "file:a.py"},  # duplicate
    ]
    assert anchor_keys(anchors) == [
        "file:a.py",
        '{"kind": "file", "path": "b.py"}',
        '{"key": ""}',
    ]


def test_experience_content_joins_card_parts_and_caps_length():
    card = ExperienceCard(task="导出", problem="", apply_steps="先读代码")
    assert experience_content(card) == "导出｜先读代码"
    long = ExperienceCard(task="导" * 300, problem="出" * 300, apply_steps="z")
    assert count_units(experience_content(long)) <= LIMITS.experience


def test_experience_content_indexes_context_without_evidence_or_unknown_metadata():
    card = ExperienceCard(
        task="export",
        problem="timeout",
        apply_steps="paginate",
        apply_conditions="nightly",
        failed_attempt="fullscan",
        why="backpressure",
        anchors=["export.py", "scheduler.py"],
        validation="quoted evidence",
        internal_note="private metadata",
    )
    text = experience_content(card)
    assert card.summary() == "export｜timeout｜nightly｜paginate"
    assert text.startswith(card.summary())
    assert text.count("nightly") == 1
    for term in ("nightly", "fullscan", "backpressure", "export.py", "scheduler.py"):
        assert term in text
    assert "quoted evidence" not in text and "private metadata" not in text
    assert (
        count_units(experience_content(card.model_copy(update={"why": "长" * 800})))
        <= LIMITS.experience
    )
