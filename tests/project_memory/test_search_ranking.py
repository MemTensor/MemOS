"""Hybrid ranking and redacted candidate diagnostics at the search boundary."""

import asyncio
import json
import logging

from contextlib import closing, nullcontext
from datetime import datetime, timezone
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from memos.context.context import RequestContext, get_current_trace_id, set_request_context
from memos.log import text_hash
from memos.project_dbs.base import BaseProjectDB
from memos.project_dbs.item import Decision, EntryHit, Experience, SearchHit, Timeline, Topic
from memos.project_memory import search_ranking, store
from memos.project_memory.index import Vector
from memos.project_memory.retrieval import ProjectRetrieval
from memos.project_memory.store import RetrievalStore, Scope


NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
QUERY = "synthetic private search"
VECTOR = Vector(model="fixture", values=[1.0, 0.0, 0.0])


@pytest.fixture
def db(monkeypatch):
    # Ranking assertions should not depend on CI workers meeting production latency targets.
    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "5")
    db = Mock(spec=BaseProjectDB)
    db.assert_spaces.return_value = [SimpleNamespace(project_id="tenant")]
    db.transaction.side_effect = lambda *_: nullcontext(object())
    db.savepoint.side_effect = lambda *_: nullcontext()
    db.get_topics_detail.return_value = []
    for kind in ("topics", "entries", "message_rows", "episodes"):
        getattr(db, f"search_{kind}_by_fulltext").return_value = []
        getattr(db, f"search_{kind}_by_embedding").return_value = []
    db.search_turns_by_embedding.return_value = []
    return db


def search(db, *, limit=1, spaces=5, threshold=0.45, embed=True):
    scope = Scope("tenant", tuple(f"s{i}" for i in range(spaces)))
    with closing(
        ProjectRetrieval(RetrievalStore(db), (lambda _: VECTOR) if embed else None)
    ) as svc:
        data = asyncio.run(svc.search(scope, QUERY, None, ["project"], limit, threshold=threshold))
    assert set(data) == {"project_mem"}
    return data["project_mem"]


def topic(key, value, space="s0"):
    return SearchHit(
        topic=Topic(
            id=key,
            space_id=space,
            topic_name="private topic",
            topic_description="",
            topic_summary="private summary",
            first_chat_time=NOW,
            last_chat_time=NOW,
            create_time=NOW,
            update_time=NOW,
        ),
        score=value,
    )


def decision(key, parent, score, space="s0"):
    return EntryHit(
        entry=Decision(
            id=key,
            space_id=space,
            topic_ids=[parent] if parent else [],
            chat_time=NOW,
            create_time=NOW,
            content="private statement",
            user_ids=[],
        ),
        topic_id=parent,
        score=score,
    )


def message(key, score, seq=1):
    return SimpleNamespace(
        row=SimpleNamespace(
            id=key,
            message_id=key,
            project_id="tenant",
            conversation_key="private session",
            message_seq=seq,
            role="user",
            content=f"private message {key}",
        ),
        space_id="s0",
        score=score,
    )


def episode(key, score):
    return SimpleNamespace(
        episode=SimpleNamespace(
            id=key,
            space_id="s0",
            episode_summary="private summary",
            topic_ids=[],
            create_time=NOW,
        ),
        score=score,
    )


def entry_hit(key, score, parent=None, kind=Timeline):
    fields = {}
    if kind is Experience:
        fields["extra"] = {"card": {"task": "test", "problem": "build", "apply_steps": "cache"}}
    return EntryHit(
        entry=kind(
            id=key,
            space_id="s0",
            topic_ids=[parent] if parent else [],
            chat_time=NOW,
            create_time=NOW,
            content="synthetic event",
            user_ids=[],
            **fields,
        ),
        topic_id=parent,
        score=score,
    )


def test_unfiled_timeline_competes_with_nine_topics_and_keeps_attached_entries(db):
    db.search_topics_by_embedding.return_value = [
        topic(f"topic-{i}", 0.90 - i / 100) for i in range(9)
    ]
    db.search_entries_by_embedding.return_value = [
        entry_hit("target", 1.0),
        *(entry_hit(f"filed-{i}", 0.60, f"topic-{i}") for i in range(7)),
    ]
    result = search(db, limit=9, spaces=1)
    assert [t["id"] for t in result["topics"]] == [f"topic-{i}" for i in range(8)]
    assert {t["id"] for t in result["timelines"]} == {"target", *(f"filed-{i}" for i in range(7))}
    assert result["timelines"][0]["relativity"] == 1.0


@pytest.mark.parametrize("score, wins", [(0.94, False), (0.96, True)])
@pytest.mark.parametrize(
    "kind, group", [(Timeline, "timelines"), (Decision, "decisions"), (Experience, "experiences")]
)
def test_unfiled_entry_weight_only_changes_root_order(db, score, wins, kind, group):
    db.search_topics_by_embedding.return_value = [topic("filed", 0.90)]
    db.search_entries_by_embedding.return_value = [entry_hit("unfiled", score, kind=kind)]
    result = search(db, spaces=1)
    assert bool(result["topics"]) is not wins
    assert [row["relativity"] for row in result[group]] == ([score] if wins else [])


def test_weighted_tie_favors_topic_using_its_strongest_entry(db):
    db.search_topics_by_embedding.return_value = [topic("filed", 0.5)]
    db.search_entries_by_embedding.return_value = [
        entry_hit("unfiled", 1.0),
        entry_hit("child", 0.95, "filed"),
    ]
    result = search(db, spaces=1)
    assert [t["relativity"] for t in result["topics"]] == [0.95]
    assert [t["id"] for t in result["timelines"]] == ["child"]


def test_unfiled_weight_does_not_change_threshold(db):
    db.search_topics_by_embedding.return_value = [topic("filed", 0.8)]
    db.search_entries_by_embedding.return_value = [entry_hit("pass", 0.46), entry_hit("fail", 0.44)]
    result = search(db, limit=3, spaces=1)
    assert [t["id"] for t in result["timelines"]] == ["pass"]
    assert result["timelines"][0]["relativity"] == pytest.approx(0.46)


@pytest.mark.parametrize("parent", ["filed", None])
def test_weighted_roots_preserve_multi_space_decision_reservation(db, parent):
    db.search_topics_by_embedding.return_value = [topic("other", 0.92), topic("filed", 0.80)]
    db.search_entries_by_embedding.return_value = [
        entry_hit("target", 1.0),
        decision("rule", parent, 0.82),
    ]
    result = search(db, limit=2)
    assert [t["id"] for t in result["timelines"]] == ["target"]
    assert [d["id"] for d in result["decisions"]] == ["rule"]


def test_unfiled_decision_keeps_its_slot_without_inheriting_a_higher_score(db, monkeypatch):
    # With one spare slot the existing policy selects an active rule over a report.
    monkeypatch.setattr(RetrievalStore, "_diversify", lambda *args: None)
    db.search_topics_by_embedding.return_value = [topic("filed", 0.90)]
    db.search_entries_by_embedding.return_value = [
        entry_hit("report", 1.0),
        decision("rule", None, 0.70),
    ]
    hits, partial = RetrievalStore(db).recall(Scope("tenant", ("s0",)), QUERY, VECTOR, None, 2)
    assert not partial
    assert [hit.data["id"] for hit in hits] == ["filed", "rule", "report"]


def test_semantic_hit_beats_saturated_text_across_channels(db):
    db.search_topics_by_fulltext.return_value = [topic("noise", 1.6), topic("target", 0.1)]
    db.search_topics_by_embedding.return_value = [topic("target", 0.9), topic("noise", 0.52)]
    db.search_entries_by_fulltext.return_value = [decision("wrong", "noise", 1.6)]
    db.search_entries_by_embedding.return_value = [
        decision("rule", "target", 0.9),
        decision("wrong", "noise", 0.52),
    ]
    db.search_message_rows_by_fulltext.return_value = [message("noise", 1.6)]
    db.search_message_rows_by_embedding.return_value = [message("noise", 0.52)]
    db.search_turns_by_embedding.return_value = [message("target", 0.9, 2)]
    db.search_episodes_by_fulltext.return_value = [episode("noise", 1.6)]
    db.search_episodes_by_embedding.return_value = [episode("target", 0.9)]
    result = search(db)
    assert [r["id"] for r in result["topics"]] == ["target"]
    assert [r["id"] for r in result["decisions"]] == ["rule"]
    assert [r["message_id"] for r in result["messages"]] == ["target"]
    assert [r["id"] for r in result["episodes"]] == ["target"]
    assert all(0.45 <= r["relativity"] <= 1 for rows in result.values() for r in rows)


def test_no_usable_vector_keeps_legacy_text_score_and_threshold(db):
    db.search_topics_by_fulltext.return_value = [topic("exact", 1.6), topic("weak", 0.1)]
    db.search_topics_by_embedding.return_value = [topic("weak", 0.51)]
    for embed in (True, False):
        result = search(db, threshold=0.93, limit=3, embed=embed)
        assert [r["id"] for r in result["topics"]] == ["exact"]
        assert result["topics"][0]["relativity"] == pytest.approx(1.6 / 1.7)


@pytest.mark.parametrize("filed", [True, False])
def test_multi_space_preserves_best_active_decision_inside_existing_budget(db, filed):
    # The target is outside both the expanded topic shortlist and the final top three.
    db.search_topics_by_embedding.return_value = [
        topic(f"other-{i}", 0.96, f"s{1 + i % 4}") for i in range(10)
    ]
    db.search_entries_by_embedding.return_value = [
        decision("rule", "target" if filed else None, 0.89),
        decision("less relevant", "other-0", 0.63, "s1"),
    ]
    if filed:
        db.get_topics_detail.return_value = [topic("target", 0.89).topic]
    result = search(db, limit=3)
    assert "rule" in {r["id"] for r in result["decisions"]}
    assert len(result["topics"]) == (3 if filed else 2)
    assert [r["id"] for r in result["topics"][:2]] == ["other-0", "other-1"]
    assert db.search_entries_by_embedding.call_count == 1
    assert db.search_entries_by_fulltext.call_count == 1


@pytest.mark.parametrize(
    ("spaces", "score", "threshold"), [(1, 0.89, 0.45), (5, 0.48, 0.45), (5, 0.89, 0.9)]
)
def test_reservation_does_not_bypass_scope_strength_or_threshold(db, spaces, score, threshold):
    db.search_topics_by_embedding.return_value = [topic("strong", 0.96), topic("target", 0.5)]
    db.search_entries_by_embedding.return_value = [decision("rule", "target", score)]
    result = search(db, spaces=spaces, threshold=threshold)
    assert [r["id"] for r in result["topics"]] == ["strong"]
    assert not result["decisions"]


def test_trace_accounts_for_filtered_truncated_and_returned_candidates(db, caplog, monkeypatch):
    monkeypatch.setenv("MEMOS_PROJECT_SEARCH_TRACE", "1")
    caplog.set_level(logging.INFO)
    db.search_topics_by_embedding.return_value = [topic("winner", 0.94), topic("lost", 0.82)]
    db.search_entries_by_fulltext.return_value = [decision("below", "winner", 0.02)]
    db.search_entries_by_embedding.return_value = [decision("omitted", "lost", 0.53)]
    db.search_message_rows_by_fulltext.return_value = [message("miss", 0.02)]
    db.search_turns_by_embedding.return_value = [message("picked", 0.9, 2)]
    result = search(db)
    assert [r["id"] for r in result["topics"]] == ["winner"]
    lines = [r.message for r in caplog.records if "stage=search_rank " in r.message]
    assert lines
    assert all(
        "private" not in line and "winner" not in line and "omitted" not in line for line in lines
    )
    candidates = {
        c["id"]: c
        for line in lines
        if " candidates=" in line
        for c in json.loads(line.split(" candidates=")[1])
    }
    assert candidates[text_hash("winner")]["final_rank"] == 1
    assert candidates[text_hash("below")]["reason"] == "threshold"
    assert candidates[text_hash("omitted")]["reason"] == "root_limit"
    assert candidates[text_hash("miss")]["reason"] == "threshold"
    assert candidates[text_hash("picked")]["turn_rank"] == 1
    assert candidates[text_hash("picked")]["score"] == 0.9


def test_default_search_skips_candidate_tracing(db, caplog, monkeypatch):
    monkeypatch.delenv("MEMOS_PROJECT_SEARCH_TRACE", raising=False)
    caplog.set_level(logging.INFO)
    db.search_topics_by_embedding.return_value = [topic("winner", 0.94), topic("lost", 0.82)]
    db.search_entries_by_embedding.return_value = [decision("chosen", "winner", 0.85)]
    db.search_message_rows_by_fulltext.return_value = [message("private-msg", 0.01)]
    db.search_episodes_by_embedding.return_value = [episode("matched", 0.84)]
    hashed = Mock(wraps=text_hash)
    monkeypatch.setattr(search_ranking, "text_hash", hashed)
    shortlist = Mock(wraps=store._trace_shortlist)
    monkeypatch.setattr(store, "_trace_shortlist", shortlist)
    states = []

    def capture_state(*args, **kwargs):
        state = store.ChannelRead(*args, **kwargs)
        states.append(state)
        return state

    monkeypatch.setattr("memos.project_memory.retrieval.ChannelRead", capture_state)
    search(db)
    assert len(states) == 3 and all(state.ranking is None for state in states)
    shortlist.assert_not_called()
    hashed.assert_not_called()
    assert not any("stage=search_rank " in r.message for r in caplog.records)


def test_trace_sink_never_blocks_search_or_queues_behind_slow_writer(db, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    db.search_topics_by_embedding.return_value = [topic("winner", 0.94), topic("lost", 0.82)]
    db.search_entries_by_embedding.return_value = [decision("chosen", "winner", 0.85)]
    db.search_turns_by_embedding.return_value = [message("picked", 0.9, 2)]
    db.search_episodes_by_embedding.return_value = [episode("matched", 0.84)]
    monkeypatch.delenv("MEMOS_PROJECT_SEARCH_TRACE", raising=False)
    expected = search(db)
    monkeypatch.setenv("MEMOS_PROJECT_SEARCH_TRACE", "1")
    entered = Event()
    release = Event()
    writer = []
    main_thread = get_ident()

    def slow_sink(batch):
        writer.append((get_ident(), get_current_trace_id()))
        entered.set()
        if get_ident() != main_thread:
            release.wait(5)

    monkeypatch.setattr(search_ranking, "_emit", slow_sink)
    scope = Scope("tenant", tuple(f"s{i}" for i in range(5)))
    with closing(ProjectRetrieval(RetrievalStore(db), lambda _: VECTOR)) as svc:
        set_request_context(RequestContext(trace_id="synthetic-trace"))
        try:
            for _ in range(2):
                result = asyncio.run(svc.search(scope, QUERY, None, ["project"], 1))
                assert result == {"project_mem": expected}
                assert entered.wait(1)
                assert writer[0][0] != main_thread
        finally:
            release.set()
            set_request_context(None)
    assert len(writer) == 1
    assert writer[0][1] == "synthetic-trace"


def test_fused_score_keeps_text_eligibility_and_does_not_inflate_with_threshold(db):
    db.search_topics_by_fulltext.return_value = [topic("exact", 1.6)]
    db.search_topics_by_embedding.return_value = [topic("target", 0.90), topic("exact", 0.52)]
    results = [search(db, limit=2, threshold=t)["topics"] for t in (0.45, 0.6, 0.88)]
    for rows in results:
        assert [r["id"] for r in rows] == ["target", "exact"]
    assert results[0][1]["relativity"] == results[1][1]["relativity"]
    assert results[2][1]["relativity"] >= 0.88


def test_trace_tracks_parent_cutoff_and_reserved_decision(db, caplog, monkeypatch):
    monkeypatch.setenv("MEMOS_PROJECT_SEARCH_TRACE", "1")
    caplog.set_level(logging.INFO)
    db.search_topics_by_embedding.return_value = [
        topic(f"other-{i}", 0.96, "s1") for i in range(10)
    ]
    db.search_entries_by_embedding.return_value = [
        decision("chosen", "rescued", 0.89),
        decision("outside", "excluded", 0.75),
    ]
    db.get_topics_detail.return_value = [topic("rescued", 0.89).topic]
    search(db, limit=3)
    candidates = {
        c["id"]: c
        for r in caplog.records
        if "stage=search_rank candidates=" in r.message
        for c in json.loads(r.message.split(" candidates=")[1])
    }
    saved = candidates[text_hash("chosen")]
    assert saved["reason"] == "returned" and saved["reserved"]
    assert saved["root_rank"] == 11 and saved["parent"] == text_hash("rescued")
    assert candidates[text_hash("outside")]["reason"] == "topic_limit"


def test_episode_ties_keep_stable_id_order(db):
    db.search_episodes_by_embedding.return_value = [episode("z", 0.85), episode("a", 0.85)]
    assert [r["id"] for r in search(db)["episodes"]] == ["a"]


def test_negative_similarity_is_not_a_match_at_threshold_zero(db):
    db.search_message_rows_by_embedding.return_value = [message("opposite", -0.8)]
    db.search_episodes_by_embedding.return_value = [episode("opposite", -0.8)]
    result = search(db, threshold=0)
    assert not result["messages"] and not result["episodes"]


def test_parent_text_cannot_outrank_a_semantic_entry_on_another_topic(db):
    # Topic and Entry compete for the same root positions, including when the
    # target's parent has no indexed topic vector of its own.
    db.search_topics_by_fulltext.return_value = [topic("loud", 1.6, "s1")]
    db.search_entries_by_embedding.return_value = [decision("good", "target", 0.9)]
    db.get_topics_detail.return_value = [topic("target", 0.9).topic]
    result = search(db, limit=2)
    assert [t["id"] for t in result["topics"]] == ["target", "loud"]


def test_vector_topic_cannot_be_displaced_by_a_text_only_entry(db):
    db.search_topics_by_embedding.return_value = [topic("target", 0.90)]
    db.search_entries_by_fulltext.return_value = [decision("wrong", "loud", 1.6, "s1")]
    db.get_topics_detail.return_value = [topic("loud", 1.6, "s1").topic]
    result = search(db)
    assert [t["id"] for t in result["topics"]] == ["target"]


def test_trace_marks_dropped_chunks_and_duplicate_content(db, caplog, monkeypatch):
    monkeypatch.setenv("MEMOS_PROJECT_SEARCH_TRACE", "1")
    caplog.set_level(logging.INFO)
    first = message("first", 0.98)
    duplicate = message("same", 0.87, 2)
    duplicate.row.content = first.row.content
    db.search_message_rows_by_embedding.return_value = [
        first,
        message("other-part", 0.91),
        duplicate,
    ]
    result = search(db, limit=3)
    assert [m["message_id"] for m in result["messages"]] == ["first"]
    reasons = {
        row["id"]: row["reason"]
        for r in caplog.records
        if "stage=search_rank candidates=" in r.message
        for row in json.loads(r.message.split(" candidates=")[1])
    }
    assert reasons == {
        text_hash("first"): "returned",
        text_hash("same"): "content_dedup",
        text_hash("other-part"): "chunk_dedup",
    }
    assert not any("stage=search_rank spaces=" in r.message for r in caplog.records)
