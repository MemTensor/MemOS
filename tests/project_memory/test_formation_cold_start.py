"""Per-participant Formation on the existing Space recall snapshot."""

from datetime import datetime, timedelta, timezone
from itertools import pairwise
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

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
    queue._seed_participation(store, ["returning"], 25)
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


@pytest.mark.parametrize("recent,target", [(2, 3), (5, 5), (20, 10)])
def test_fresh_episode_trigger_ramps_slowly_to_existing_space_volume(recent, target):
    from memos.project_memory.add_algorithm import formation_due

    now = datetime.now(timezone.utc)
    space = {"last_formation_at": now}
    thresholds = []
    for count in range(31):
        staged = [{"awaiting_formation": True, "participant_topic_count": count, "staged_at": now}]
        thresholds.append(
            next(
                n
                for n in range(1, 11)
                if formation_due(
                    {**space, "staged_since_last_formation": n},
                    staged * n,
                    now,
                    formation_count=5,
                    formation_interval=1800,
                    recent_episodes=recent,
                )
            )
        )
    assert thresholds[:5] == [1] * 5
    assert thresholds[5] == 2
    assert thresholds[15] == (2 + target) // 2
    assert thresholds[25:] == [target] * 6
    assert all(0 <= b - a <= 1 for a, b in pairwise(thresholds))


def stage(runtime, user, seq):
    runtime.accept(
        SimpleNamespace(
            user_id=user,
            session_id=f"conversation-{user}-{seq}",
            space_ids=["test"],
            messages=[
                {"message_id": str(seq), "role": "user", "content": f"Use a {seq} second timeout."}
            ],
        )
    )
    (eid,) = runtime.acceptance.close_open("test")
    queue._drain(runtime)
    return eid


def test_each_cold_arrival_is_due_without_aging_retries_or_mature_speakers(store, project_db):
    hub = queue._staging_hub(cluster=False)
    runtime = queue._runtime(store, project_db, hub)
    peer = queue._runtime(store, project_db, hub)
    queue._seed_participation(store, ["experienced"], 25)
    with store.transaction() as cur:
        cur.execute("UPDATE spaces SET last_formation_time=now() WHERE id='test'")
    waiting = stage(runtime, "experienced", 1)
    assert peer.form_space("test")["reason"] == "NOT_DUE"
    cold = []
    for seq in range(2, 6):
        cold.append(stage(runtime, "starter", seq))
        assert peer.form_space("test")["ran"]
        assert runtime.form_space("test")["reason"] == "NOT_DUE"
        rows = {e["id"]: e for e in store.read_staged("test")}
        assert rows[waiting]["awaiting_formation"] and rows[waiting]["staged_attempts"] == 0
        assert all(
            rows[eid]["staged_attempts"] == 1 and not rows[eid]["awaiting_formation"]
            for eid in cold
        )
    # A stream of fast attempts cannot postpone the waiting regular batch indefinitely.
    runtime.now = lambda: rows[waiting]["staged_at"] + timedelta(minutes=30)
    assert runtime.form_space("test")["ran"]
    assert store.load_episode(waiting)["staged_attempts"] == 1


def test_fifth_participation_ends_single_episode_trigger(store, project_db):
    runtime = queue._runtime(store, project_db, queue._staging_hub(cluster=False))
    queue._seed_participation(store, ["member"], 5)
    with store.transaction() as cur:
        cur.execute("UPDATE spaces SET last_formation_time=now() WHERE id='test'")
    first = stage(runtime, "member", 1)
    assert store.load_episode(first)["participant_topic_count"] == 5
    assert runtime.form_space("test")["reason"] == "NOT_DUE"
    stage(runtime, "member", 2)
    assert runtime.form_space("test")["ran"]
    assert runtime.form_space("test")["reason"] == "NOT_DUE"


def test_legacy_sources_and_multiple_task_callers_use_one_consistent_count():
    from memos.project_memory.formation_policy import participant_topic_counts

    topics = [
        {"sources": [{"user_id": "owner"}]},
        {"sources": [{"user_id": ["owner", "guest"]}]},
        {"sources": [{"user_ids": ["owner", None, "unrelated"]}]},
    ]
    callers = {"a": {"user_id": "owner"}, "b": {"user_id": "guest"}}
    episodes = [
        {"id": "single", "user_id": "owner"},
        {"id": "s3", "task_owners": callers, "speaker_ids": ["owner"]},
        {"id": "formation", "task_owners": callers, "speaker_ids": ["owner", "guest"]},
    ]
    assert participant_topic_counts(episodes, topics) == {"single": 3, "s3": 1, "formation": 1}
