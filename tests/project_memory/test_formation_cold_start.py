"""Per-participant Formation on the existing Space recall snapshot."""

from unittest.mock import Mock

from memos.project_memory.judge import Answer
from tests.project_memory import test_add_runtime as queue


store = queue.store
add_store = queue.add_store


def test_participation_counts_distinct_visible_topics_for_each_speaker():
    from memos.project_memory.add_algorithm import RecallIndex
    from memos.project_memory.formation_policy import participant_topic_counts

    rows = [
        {"id": "a", "sources": [{"user_ids": ["old", "new"]}, {"user_ids": ["old"]}]},
        {"id": "b", "sources": [{"user_ids": "old"}]},
        {"id": "c", "sources": [{"user_ids": ["new"]}], "created_by_episode_id": "pending"},
        {"id": "d", "sources": [{"user_ids": ["new"]}], "space_id": "other"},
    ]
    index = RecallIndex("test", [{"space_id": "test", **row} for row in rows])
    episodes = [
        {"id": "one", "user_id": "old"},
        {"id": "two", "speaker_ids": ["old", "new"]},
        {"id": "three", "user_id": "absent"},
        {"id": "legacy"},
    ]
    assert participant_topic_counts(episodes, index.by_id.values()) == {
        "one": 2,
        "two": 1,
        "three": 0,
    }


def seed_topics(store, users, count):
    with store.transaction() as cur:
        cur.execute(
            """INSERT INTO topics (id, space_id, topic_name, topic_summary, topic_description,
                                   first_chat_time, last_chat_time, sources)
               SELECT 't' || i, 'test', 'Report ' || i, 'Report', '', now(), now(),
                      jsonb_build_array(jsonb_build_object('user_ids', %s::text[]))
               FROM generate_series(1, %s) i""",
            (users, count),
        )


def test_formation_refreshes_counts_once_per_batch_before_judging(store, project_db, monkeypatch):
    hub = queue._staging_hub(cluster=False)
    runtime = queue._runtime(store, project_db, hub)
    snapshot = Mock(wraps=store.read_candidate_snapshot)
    monkeypatch.setattr(store, "read_candidate_snapshot", snapshot)
    for user in ("new", "returning"):
        queue._add(runtime, user, "Set a pool timeout.", run=False)
    runtime.acceptance.close_open("test")
    queue._drain(runtime)
    staged = store.read_staged("test")
    assert len(staged) == snapshot.call_count == 2
    assert {e["participant_topic_count"] for e in staged} == {0}
    # Participation changed since S3. Judging must use the full current Space,
    # even if some of the user's Topics are outside the recalled candidates.
    seed_topics(store, ["returning"], 25)
    hub.judge.reset_mock()
    hub.has_topic_jev = True
    hub.judge.side_effect = lambda scope, state, questions: {
        eid: Answer(eid, "create", confidence=0.56) for eid in questions
    }
    assert runtime.form_space("test", force=True)["ran"]
    assert snapshot.call_count == 3
    hub.judge.assert_called_once()
    (creation,) = [
        call.args[2] for call in hub.write.call_args_list if call.args[0] == "episode.formation"
    ]
    assert [e["id"] for e in creation["episodes"]] == [
        e["id"] for e in staged if e["user_id"] == "new"
    ]
    assert "participant_topic_count" not in str(hub.judge.call_args)
