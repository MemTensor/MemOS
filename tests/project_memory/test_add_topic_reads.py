"""Differential and query-plan checks for Add's Topic snapshots."""

import pytest

from memos.project_dbs import sql
from tests.project_memory import test_add_commit


store = test_add_commit.store


def _seed(store, count, size):
    with store.transaction() as cur:
        cur.execute(
            """INSERT INTO topics (id,space_id,topic_name,topic_summary,topic_description,
                         first_chat_time,last_chat_time)
                       SELECT 'topic_'||i,'space','Feature '||i,'Delivery '||i,'Description '||i,now(),now()
                       FROM generate_series(1,%s) i""",
            (count,),
        )
        cur.execute(
            """INSERT INTO project_entries(id,topic_ids,space_id,entry_type,content,chat_time)
                       SELECT 'timeline_'||i||'_'||j, ARRAY['topic_'||i], 'space','timeline',
                         'Progress feature '||i||' change '||j,now()+j*interval '1s'
                       FROM generate_series(1,%s) i,generate_series(1,%s) j""",
            (count, size),
        )
        cur.execute("ANALYZE project_entries; ANALYZE topics")


def _plans(node):
    yield node
    for child in node.get("Plans", []):
        yield from _plans(child)


def test_selected_progress_avoids_pairwise_space_scan(store):
    _seed(store, 1000, 10)
    with store.transaction(readonly=True) as cur:
        cur.execute(
            "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql.add_entries(False),
            ([f"topic_{i + 1}" for i in range(20)], 0, 1),
        )
        plan = cur.fetchone()["QUERY PLAN"][0]["Plan"]
    assert plan["Actual Rows"] == 200
    pairs = sum(n.get("Rows Removed by Join Filter", 0) * n["Actual Loops"] for n in _plans(plan))
    assert pairs < 200 * 10000 // 10


@pytest.mark.parametrize("ids", [None, ["repeat", "shared", "different", "earlier", "archived"]])
def test_add_visibility_matches_reference_even_outside_selected_topics(store, ids):
    _seed(store, 3, 0)
    with store.transaction() as cur:
        cur.execute(
            "INSERT INTO spaces(id,project_id,space_name) VALUES ('foreign','project','Other')"
        )
        cur.execute("""INSERT INTO project_entries(id,topic_ids,space_id,entry_type,status,content,chat_time,extra)
          SELECT id,topics,space,kind,status,body,now()+n*interval '1s',data::jsonb FROM (VALUES
           ('shared','{topic_1,topic_2}'::text[],'space','timeline',0,'do A!',2,'{}'),
           ('decision','{topic_2}','space','decision',0,'doA。',9,'{}'),
           ('mirror','{topic_1}','space','timeline',0,'mirror',3,'{"derived_from":"d"}'),
           ('earlier','{topic_1}','space','timeline',0,'step.',1,'{"episode_id":"e","source_refs":[{"start":1}]}'),
           ('repeat','{topic_1}','space','timeline',0,'s tep',2,'{"episode_id":"e","source_refs":[{"start":1}]}'),
           ('different','{topic_1}','space','timeline',0,'step',2,'{"episode_id":"e","source_refs":[{"start":2}]}'),
           ('again','{topic_1}','space','timeline',0,'step',3,'{"episode_id":"new","source_refs":[{"start":1}]}'),
           ('absent','{topic_1}','space','timeline',0,'step',1,'{"episode_id":"e"}'),
           ('absent2','{topic_1}','space','timeline',0,'step',2,'{"episode_id":"e"}'),
           ('unknown','{topic_1}','space','timeline',0,'step',3,'{}'),
           ('unknown2','{topic_1}','space','timeline',0,'step',3,'{}'),
           ('tie_a','{topic_1}','space','timeline',0,'tie',4,'{"episode_id":"t"}'),
           ('tie_b','{topic_1}','space','timeline',0,'tie',4,'{"episode_id":"t"}'),
           ('archived','{topic_1}','space','experience',1,'step',4,'{}'),
           ('staged','{}','space','decision',0,'step',4,'{}'),
           ('other','{topic_3}','space','decision',0,'step',4,'{}'),
           ('foreign','{topic_1}','foreign','decision',0,'step',4,'{}')
          ) rows(id,topics,space,kind,status,body,n,data)""")
        args = (["topic_1"], 0, 1) + ((ids,) if ids else ())
        reference = f"""SELECT e.id,e.content,e.topic_ids,e.extra,e.status FROM project_entries e
            WHERE e.topic_ids && %s AND e.parent_decision_id IS NULL
            AND (e.status=%s OR (e.entry_type='experience' AND e.status=%s))
            AND {sql._visible_progress("")} {"AND e.id=ANY(%s)" if ids else ""}
            ORDER BY {sql.CHRONOLOGICAL_ORDER} COLLATE "C" """
        cur.execute(reference, args)
        expected = cur.fetchall()
        cur.execute(sql.add_entries(bool(ids)), args)
        actual = [
            {key: r[key] for key in ("id", "content", "topic_ids", "extra", "status")}
            for r in cur.fetchall()
        ]
    assert actual == expected
    assert {"repeat", "shared", "absent2", "tie_b", "mirror", "staged"}.isdisjoint(
        r["id"] for r in actual
    )


def test_two_stage_recall_keeps_full_evidence_order_and_forced_candidates(store, monkeypatch):
    from memos.project_memory import add_algorithm as algo
    from memos.project_memory import add_store
    from tests.project_memory.test_add_assignment import Writer, episode

    _seed(store, 40, 10)
    with store.transaction() as cur:
        cur.execute(
            """UPDATE topics SET extra='{"created_by_episode_id":"pending"}' WHERE id='topic_4'"""
        )
        cur.execute("""UPDATE topics SET sources='[{"conversation_id":"conversation"}]'
                       WHERE id='topic_22'""")
        cur.execute("""UPDATE topics SET anchors='[{"binding_id":"b","anchor_id":"item",
                         "status":"resolved","trust":"verified"}]' WHERE id='topic_38'""")
        cur.execute(
            """UPDATE project_entries SET topic_ids='{topic_35,topic_36}' WHERE id='timeline_35_1'"""
        )
        cur.execute("""UPDATE project_entries SET chat_time='2026-11-19',
                         extra=jsonb_build_object('message_seq',split_part(id,'_',3)::int)
                         WHERE 'topic_3'=ANY(topic_ids)""")
        cur.execute("""UPDATE project_entries SET content='onlyrecent' WHERE id='timeline_3_10'""")
        cur.execute("""UPDATE project_entries SET content='onlyold' WHERE id='timeline_3_1'""")
    eps = [
        episode(
            "a",
            episode_summary="Feature timeline_35_1",
            anchor_keys=["anchor:b:item"],
            previous={"result": {"topic_ids": ["topic_39", "topic_4"]}},
        ),
        episode("b", episode_summary="onlyrecent onlyold", conversation_id=None),
    ]
    full = store.read_topics("space")
    expected = {ep["id"]: algo.recall_candidates(ep, full) for ep in eps}
    assert len(expected["a"]) >= 24
    assert [c["id"] for c in expected["b"]] == ["topic_3"]
    calls = []
    original = add_store.load_space_topics

    def capture(cur, space, ids):
        calls.append(set(ids))
        return original(cur, space, ids)

    monkeypatch.setattr(add_store, "load_space_topics", capture)
    actual = store.read_candidates(eps, algo.recall_candidates)
    assert actual == expected
    assert calls == [{row["id"] for rows in expected.values() for row in rows}]
    assert "topic_4" not in calls[0] and len(calls[0]) < 40
    choice = {
        "attachments": [
            {
                "topic_id": "topic_38",
                "same_deliverable": True,
                "relationship": "same_work",
                "positive_basis": "same_goal",
                "affects_existing_decisions": True,
                "independently_deliverable": False,
            }
        ]
    }

    def plan(rows):
        hub = Writer([choice])
        plan = algo.organize_episode(hub, eps[0], rows, {"id": "space"})
        return hub.calls, plan

    assert plan(actual["a"]) == plan(expected["a"])
    assert plan(actual["a"])[1]["assignments"][0]["topic"]["id"] == "topic_38"


def test_recall_batch_reuses_statistics_but_never_a_previous_snapshot(store, monkeypatch):
    from unittest.mock import Mock

    from memos.project_memory import add_algorithm as algo
    from tests.project_memory.test_add_assignment import episode

    _seed(store, 25, 6)
    eps = [episode(str(i), episode_summary="feature") for i in range(6)]
    overview = Mock(wraps=algo._overview)
    monkeypatch.setattr(algo, "_overview", overview)
    before = store.read_candidates(eps, algo.recall_candidates)
    assert overview.call_count == 25
    assert all(len(items) == 20 for items in before.values())
    with store.transaction() as cur:
        cur.execute(
            "UPDATE topics SET topic_summary='newterm',version=version+1 WHERE id='topic_9'"
        )
    newer = store.read_candidates(
        [episode("new", episode_summary="newterm")], algo.recall_candidates
    )
    assert [r["id"] for r in newer["new"]] == ["topic_9"]


def test_attached_commit_does_not_reload_full_entries_under_the_space_lock(store, monkeypatch):
    from unittest.mock import Mock

    from memos.project_memory import add_attachment, add_commit
    from tests.project_memory.test_add_incremental_vectors import (
        _attached,
        _backend,
        index_changeset,
    )
    from tests.project_memory.test_add_incremental_vectors import _seed as seed_vectors

    basis = seed_vectors(store, 20)
    reads = Mock(wraps=add_attachment._snapshots)
    monkeypatch.setattr(add_attachment, "_snapshots", reads)
    changes = _attached(store, basis)
    # One durable assignment snapshot, one current baseline before model work.
    assert reads.call_count == 2
    edit = index_changeset(changes, _backend(), 3, model_id="model")
    full = Mock(wraps=add_commit.load_space_topics)
    monkeypatch.setattr(add_commit, "load_space_topics", full)
    test_add_commit.commit(store, "attached", edit)
    assert not full.called
    (after,) = store.read_topics("space")
    assert len(after["timeline"]) == 21


def test_commit_inputs_retain_visibility_versions_and_conflict_keys(store):
    from copy import deepcopy

    from memos.project_memory import add_layout
    from memos.project_memory.add_commit import _entry_versions
    from memos.project_memory.add_index import index_changeset
    from tests.project_memory.test_add_incremental_vectors import _backend, _proposal
    from tests.project_memory.test_add_incremental_vectors import _seed as seed_vectors
    from tests.project_memory.test_add_layout import TOPIC

    base = seed_vectors(store, 3)
    change = _proposal(store, "cards", base)
    topic = change["topics"][0]["topic"]
    topic["decisions"] = deepcopy(TOPIC["decisions"])
    topic["experiences"] = deepcopy(TOPIC["experiences"])
    test_add_commit.commit(store, "cards", index_changeset(change, _backend(), 3, model_id="model"))
    (full,) = store.read_topics("space")
    with store.transaction(readonly=True) as cur:
        (small,) = add_layout.load_commit_topics(cur, "space", [full["id"]])
        assert not add_layout.load_commit_topics(cur, "other", [full["id"]])
    assert _entry_versions(small) == _entry_versions(full)
    assert small["projection_keys"] == full["projection_keys"]
    assert small["decisions"][0]["content"] == full["decisions"][0]["content"]
    for key in ("problem", "apply_steps"):
        assert small["experiences"][0]["card"][key] == full["experiences"][0]["card"][key]
    assert "history" not in small["decisions"][0]
    assert "content" not in small["timeline"][0]
    assert "sources" not in small["experiences"][0]
