"""A decision's object is separate from its rule and participates in vector recall."""

from datetime import datetime, timezone
from unittest.mock import MagicMock, Mock

import pytest

from memos.project_memory.add_commit import _retain_vectors, _stamp_entries
from memos.project_memory.add_extraction import extract_episode
from memos.project_memory.add_index import index_changeset, projection_key
from memos.project_memory.add_layout import entry_model
from memos.project_memory.add_limits import LIMITS
from memos.project_memory.add_store import json_value
from memos.project_memory.decision_evidence import decision_text
from memos.project_memory.decision_recall import prepare_vectors
from memos.project_memory.decision_retained import validate_partials
from memos.project_memory.decision_status import _collect, _read, _statement
from memos.project_memory.entry_recall import _query_text
from memos.project_memory.entry_routing import entry_text
from memos.project_memory.index import Vector
from memos.project_memory.store import Scope
from tests.project_memory import test_decision_status as db
from tests.project_memory.test_add_extraction import Writer, row
from tests.project_memory.test_decision_recall import capture
from tests.project_memory.test_decision_retained import _case


QUOTE = "For the spring brochure and the autumn brochure, use blue headings in print."
CONTENT = "Use blue headings in print."
setup = db.setup


def extract(*subjects, episode=None):
    rules = [{"subject": s, "content": CONTENT, "quote": QUOTE} for s in subjects]
    group = {"kind": "decision", "message_id": "m", "rules": rules}
    writer = Writer({"episode_summary": "Brochure style", "drafts": [group]})
    episode = episode or {"id": "e", "messages": [row("m", "user", QUOTE)]}
    return extract_episode(writer, episode, episode["messages"], entry_types=["decision"])["drafts"]


def test_shared_quote_and_rule_keep_distinct_objects_through_status():
    drafts = extract(" spring brochure ", "autumn brochure", "spring brochure")
    assert [d["subject"] for d in drafts] == ["spring brochure", "autumn brochure"]
    episode = {"id": "e", "drafts": drafts}
    rows = _collect("s", [{"topicless": True, "episodes": [episode]}])
    assert len(rows) == 2
    for draft, record in zip(drafts, rows.values(), strict=True):
        assert record["extra"]["subject"] == _statement(record)["subject"] == draft["subject"]
        assert entry_text(draft) == f"{draft['subject']}\n{CONTENT}"
        assert record["content"] == CONTENT
        assert _query_text(record) == f"{CONTENT} {QUOTE}"


@pytest.mark.parametrize(
    "subject", [None, "  ", [], {"name": "spring"}, "a\x00b", "册" * (LIMITS.decision + 1)]
)
def test_missing_or_malformed_subject_preserves_legacy_draft(subject):
    (draft,) = extract(subject)
    assert "subject" not in draft
    assert draft["content"] == CONTENT


@pytest.mark.parametrize(
    "subject", ["Atlas3.0 宣传册", "Atlas 3.0 宣传册", "docs/v2/guide.md", "API42"]
)
def test_subject_can_use_context_outside_the_rule_quote(subject):
    quote = "把“春日计划”改成“春日指南”。"
    content = "将标题从“春日计划”改为“春日指南”。"
    rule = {"subject": subject, "content": content, "quote": quote}
    group = {"kind": "decision", "message_id": "b", "rules": [rule]}
    writer = Writer({"episode_summary": "宣传册改名", "drafts": [group]})
    result = extract_episode(
        writer,
        {"id": "e"},
        [row("a", "user", f"正在编辑 {subject}。"), row("b", "user", quote)],
        entry_types=["decision"],
    )
    (draft,) = result["drafts"]
    assert draft["content"] == content
    assert draft["quote"] == quote
    assert decision_text(draft) == f"{subject}\n{content}"
    assert not result["draft_notes"]


def test_subject_cannot_authorize_an_unsupported_value_in_content():
    rule = {"subject": "Edition 42", "content": "Use 42 blue headings in print.", "quote": QUOTE}
    group = {"kind": "decision", "message_id": "m", "rules": [rule]}
    writer = Writer(
        {"episode_summary": "Brochure style", "drafts": [group]}, decision_rewrite=CONTENT
    )
    result = extract_episode(
        writer, {"id": "e"}, [row("m", "user", QUOTE)], entry_types=["decision"]
    )
    (draft,) = result["drafts"]
    assert draft["content"] == CONTENT and draft["quote"] == QUOTE
    assert draft["subject"] == rule["subject"]
    assert result["draft_notes"][0]["unwitnessed"] == ["42"]


def test_earlier_member_quote_can_identify_the_document_without_prefixing_the_rule():
    earlier = "我们在讨论星河 2.0 宣传册。"
    change = "印刷版标题统一使用蓝色。"
    rule = {
        "subject": "星河 2.0 宣传册的标题",
        "content": change,
        "quote": change,
        "context": [{"message_id": "a", "quote": earlier}],
    }
    group = {"kind": "decision", "message_id": "b", "rules": [rule]}
    writer = Writer({"episode_summary": "宣传册排版", "drafts": [group]})
    (draft,) = extract_episode(
        writer,
        {"id": "e"},
        [row("a", "user", earlier), row("b", "user", change)],
        entry_types=["decision"],
    )["drafts"]
    assert draft["subject"] == rule["subject"]
    assert draft["content"] == change
    assert draft["supporting_sources"][0]["quote"] == earlier


def test_partial_replacement_preserves_the_original_object():
    old, new, updates, split = _case()
    old["subject"] = "Platform API"
    new["subject"] = "Payment API"
    retained = validate_partials([split], [old], [new], updates)
    assert retained["R1"]["subject"] == old["subject"]


def test_projection_stamp_matches_vector_input():
    item = {"id": "d", "subject": "spring brochure", "content": CONTENT, "user_ids": ["u"]}
    entry = entry_model("decision", item, datetime.now(timezone.utc), {"d": [1, 0, 0]}, new=True)
    _stamp_entries([entry], "model")
    assert entry.extra._projection_key == projection_key(f"spring brochure\n{CONTENT}", "model", 3)
    assert entry.content == CONTENT


def test_changed_subject_cannot_reuse_same_body_vector_after_embedder_failure():
    item = {"id": "d", "subject": "spring brochure", "content": CONTENT, "user_ids": ["u"]}
    entry = entry_model("decision", item, datetime.now(timezone.utc))
    update = Mock(topic_id="t", upsert_entries=[entry])
    cursor = Mock()
    cursor.fetchall.return_value = [
        {"id": "d", "content": CONTENT, "projection_key": None, "vector": "[1,0,0]"}
    ]
    _retain_vectors(cursor, update, {"decisions": [{**item, "subject": "autumn brochure"}]})
    assert entry.embedding is None
    _retain_vectors(cursor, update, {"decisions": [item]})
    assert entry.embedding is not None


def test_stored_subject_reaches_status_and_replay():
    cursor = Mock()
    cursor.fetchall.side_effect = [
        [{"id": key, "status": 0, "content": CONTENT} for key in ("old", "replay")],
        [{"id": key, "extra": {"subject": key}} for key in ("old", "replay")],
    ]
    rows = _read(cursor, "s", ["replay"])
    assert [decision_text(r) for r in rows] == [f"old\n{CONTENT}", f"replay\n{CONTENT}"]


def test_status_and_index_share_embeddings_with_legacy_fallback():
    records = {
        "a": {"extra": {"subject": "spring brochure"}, "content": CONTENT},
        "b": {"extra": {"subject": "autumn brochure"}, "content": CONTENT},
        "c": {"extra": {}, "content": CONTENT},
    }
    store = MagicMock(dim=3)
    store.transaction.return_value.__enter__.return_value.fetchall.return_value = []
    embed = Mock(side_effect=lambda texts: [[1, 0, 0] for _ in texts])
    prepare_vectors(store, "s", records, embed)
    expected = [f"spring brochure\n{CONTENT}", f"autumn brochure\n{CONTENT}", CONTENT]
    embed.assert_called_once_with(expected)
    changes = {
        "topics": [{"topic": {"id": "t"}, "topicless": True}],
        "decision_batch": {"snapshot": {}, "rows": records},
        "warnings": [],
    }
    index_changeset(changes, embed, 3)
    embed.assert_called_once()
    for record in records.values():
        record.pop("embedding")
    embed.reset_mock()
    index_changeset(changes, embed, 3)
    embed.assert_called_once_with(expected)


def test_refresh_and_projection_cache_use_the_object_but_leave_content_intact():
    item = {"id": "d", "subject": "spring brochure", "content": CONTENT}
    topic = {"id": "t", "decisions": [item]}
    keys = {"d": projection_key(CONTENT, "model", 3)}
    basis = {"id": "t", "space_id": "s", "projection_keys": keys}
    edit = {"topic": topic, "basis": basis, "topicless": True}
    changes = {"space_id": "s", "topics": [edit], "warnings": []}
    embed = Mock(return_value=[[1, 0, 0]])
    result = index_changeset(changes, embed, 3, model_id="model")
    text = f"spring brochure\n{CONTENT}"
    embed.assert_called_once_with([text])
    assert result["topics"][0]["topic"]["decisions"][0]["content"] == CONTENT
    keys["d"] = projection_key(text, "model", 3)
    index_changeset(changes, embed, 3, model_id="model")
    embed.assert_called_once()


def test_vector_search_distinguishes_objects_with_identical_content(setup, monkeypatch):
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", "false")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_PARTIAL", "false")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_STATUS_TOP_K", "16")
    store, _, retrieval, tenant, space, _ = setup
    plan = db.stage(store, space, "m", 1, QUOTE)
    drafts = extract("spring brochure", "autumn brochure", episode=plan["staging_episode"])
    with store.transaction() as cur:
        cur.execute("UPDATE add_jobs SET drafts=%s WHERE episode_id='m'", (json_value(drafts),))
    plan["staging_episode"] = store.load_episode("m")

    def embed(texts):
        return [[1, 0, 0] if text.startswith("spring") else [0, 1, 0] for text in texts]

    changes, payload = capture(store, plan, embed)
    assert {d["subject"] for d in payload["new_decisions"]} == {
        "spring brochure",
        "autumn brochure",
    }
    db.commit(store, index_changeset(changes, embed, 3))
    with store.transaction(readonly=True) as cur:
        cur.execute("""SELECT id, content, extra->>'subject' AS subject,
                       search_tsv @@ plainto_tsquery('simple', 'spring') AS lexical
                       FROM project_entries WHERE entry_type='decision'""")
        stored = cur.fetchall()
    assert len(stored) == 2
    assert all(r["content"] == CONTENT and not r["lexical"] for r in stored)
    for record in stored:
        query = record["subject"]
        vector = Vector(model="fixture", values=embed([query])[0])
        hits, _ = retrieval.recall(Scope(tenant, (space,)), query, vector, None, 1, threshold=0)
        assert hits[0].data["id"] == record["id"]
