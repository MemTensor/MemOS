from unittest.mock import Mock

from memos.llms.usage import CHAT, record_usage
from memos.project_memory.add_index import index_changeset
from memos.project_memory.add_metadata import MetadataWorker
from memos.project_memory.add_store import json_value
from tests.project_memory import test_committed_retrieval
from tests.project_memory.test_committed_retrieval import _commit, _episode, _recall


metadata_db = test_committed_retrieval.setup


def test_attachment_indexes_entries_without_touching_the_topic_vector():
    embed = Mock(return_value=[[0.5, 0.5, 0.5]])
    changeset = {
        "attachment": {"key": "batch"},
        "topics": [
            {
                "topic": {
                    "topic_name": "Queue",
                    "topic_summary": "Old overview",
                    "topic_description": "Old description",
                    "timeline": [{"id": "release", "content": "Release prepared"}],
                }
            }
        ],
        "warnings": [],
    }
    edit = index_changeset(changeset, embed, 3, model_id="entry-model")["topics"][0]
    embed.assert_called_once_with(["Release prepared"])
    assert edit["item_embeddings"] == {"release": "[0.5,0.5,0.5]"}
    assert "embedding" not in edit


def _seed(store, space):
    basis = {
        "id": "placeholder",
        "space_id": space,
        "domain": "开发",
        "version": None,
        "topic_name": "Release",
        "topic_summary": "",
        "topic_description": "",
    }
    return _commit(store, space, "original", "Published release", basis)


def _attach(store, space, topic, eid, content, generation, pending, context=()):
    _episode(store, space, eid, content, "开发")
    with store.transaction() as cur:
        cur.execute(
            "UPDATE episodes SET topic_id = %s, episode_summary = %s WHERE id = %s",
            (topic, content, eid),
        )
        cur.execute(
            "UPDATE add_jobs SET drafts = %s WHERE episode_id = %s",
            (json_value([{"kind": "timeline", "content": content}]), eid),
        )
        cur.execute(
            "UPDATE topics SET extra = extra || %s WHERE id = %s",
            (
                json_value(
                    {
                        "metadata_generation": generation,
                        "metadata_pending": list(pending),
                        "metadata_context": list(context),
                    }
                ),
                topic,
            ),
        )


def _hub(summary):
    hub = Mock()

    def write(_scope, _prompt, _inputs):
        record_usage(CHAT, "writer", {"prompt_tokens": 3, "completion_tokens": 2})
        return {"summary": summary, "description": summary}

    hub.write.side_effect = write
    return hub


def test_worker_recovers_publishes_and_retains_unmerged_context(metadata_db):
    store, _, _, _, space, _ = metadata_db
    topic = _seed(store, space)
    _attach(store, space, topic, "pending", "Rehearsal", 1, ["pending"])
    hub = _hub("Rehearsal")
    worker = MetadataWorker(store, hub, lambda texts: [[0.25, 0.5, 1] for _ in texts], "overview")
    assert worker.process_one()
    assert not worker.process_one()
    (row,) = store.read_topics(space)
    assert row["topic_summary"] == "Rehearsal"
    assert row["metadata_writes"] == 1
    assert row["extra"]["metadata_pending"] == []
    # The overview vector records its own model; the Entries keep theirs.
    assert row["extra"]["topic_embedding_model_id"] == "overview"
    assert row["embedding_model_id"] == "fixture"
    with store.transaction(readonly=True) as cur:
        cur.execute(
            """SELECT value->'detail' AS detail
               FROM add_jobs CROSS JOIN LATERAL jsonb_array_elements(stage_events) WITH ORDINALITY
               WHERE value->>'event' = 'metadata_done'
               ORDER BY value->>'at', episode_id, ordinality"""
        )
        detail = cur.fetchone()["detail"]
        assert detail["applied"] and detail["usage"][0]["total_tokens"] == 5
    _attach(store, space, topic, "new", "Deploy", 2, ["new"], ["pending", "new"])
    later = _hub("Deploy")
    worker = MetadataWorker(store, later, None, None)
    assert worker.process_one()
    (updated,) = store.read_topics(space)
    assert updated["topic_summary"] == "Deploy" and updated["embedding"] is None
    assert set(later.write.call_args.args[2]["new_facts"]) == {"Deploy", "Rehearsal"}


def test_new_generation_wins_even_if_old_worker_finishes_last(metadata_db):
    store, _, _, _, space, _ = metadata_db
    topic = _seed(store, space)
    _attach(store, space, topic, "a", "Earlier update", 1, ["a"])
    old = Mock()

    def replace_while_generating(_scope, _prompt, _inputs):
        assert not MetadataWorker(store, _hub("Earlier"), None, None).process_one()
        _attach(store, space, topic, "b", "Latest update", 2, ["a", "b"])
        assert MetadataWorker(store, _hub("Latest update"), None, None).process_one()
        return {"summary": "Earlier update", "description": "Earlier update"}

    old.write.side_effect = replace_while_generating
    assert MetadataWorker(store, old, None, None).process_one()
    (updated,) = store.read_topics(space)
    assert updated["topic_summary"] == "Latest update" and updated["metadata_writes"] == 1
    with store.transaction(readonly=True) as cur:
        cur.execute(
            """SELECT value->'detail' AS detail
               FROM add_jobs CROSS JOIN LATERAL jsonb_array_elements(stage_events) WITH ORDINALITY
               WHERE value->>'event' = 'metadata_done'
               ORDER BY value->>'at', episode_id, ordinality"""
        )
        costs = [r["detail"] for r in cur]
        assert len(costs) == 3 and sum(item["applied"] for item in costs) == 2
        assert sum(r["total_tokens"] for item in costs for r in item["usage"]) == 5


def test_clearing_space_during_model_call_never_revives_topic(metadata_db):
    store, view, retrieval, tenant, space, _ = metadata_db
    topic = _seed(store, space)
    _attach(store, space, topic, "a", "Milestone reached", 1, ["a"])
    hub = Mock()

    def clear_in_flight(*args):
        view.clear_space_topics(space)
        return {"summary": "Milestone reached", "description": "Milestone reached"}

    hub.write.side_effect = clear_in_flight
    assert MetadataWorker(store, hub, None, None).process_one()
    assert store.read_topics(space) == []
    assert not _recall(retrieval, tenant, space, "Published release")
    assert not _recall(retrieval, tenant, space, "Milestone reached")


def test_start_recovers_expired_lease_without_new_add_request(metadata_db):
    from threading import Event

    store, _, _, _, space, _ = metadata_db
    topic = _seed(store, space)
    _attach(store, space, topic, "a", "Rehearsal", 1, ["a"])
    with store.transaction() as cur:
        cur.execute(
            "UPDATE topics SET extra = extra || %s WHERE id = %s",
            (
                json_value(
                    {
                        "metadata_lease": {
                            "generation": 1,
                            "token": "lost",
                            "until": "2001-01-01T00:00:00Z",
                        }
                    }
                ),
                topic,
            ),
        )
    entered, proceed = Event(), Event()
    hub = Mock()

    def blocked_writer(*args):
        entered.set()
        assert proceed.wait(3)
        return {"summary": "Rehearsal", "description": "Rehearsal"}

    hub.write.side_effect = blocked_writer
    worker = MetadataWorker(store, hub, None, None)
    worker.start()
    try:
        assert entered.wait(3)
        # Repeated wake-ups return while the model is parked, without running the job again.
        worker.wake()
        worker.wake()
    finally:
        proceed.set()
        worker.stop()
    (result,) = store.read_topics(space)
    assert result["topic_summary"] == "Rehearsal" and hub.write.call_count == 1


def test_failed_metadata_write_rolls_back_and_recovery_retries_only_the_side_task(
    metadata_db, monkeypatch
):
    import pytest

    from memos.project_memory import add_metadata

    store, _, _, _, space, _ = metadata_db
    topic = _seed(store, space)
    _attach(store, space, topic, "a", "Rehearsal", 1, ["a"])
    hub = _hub("Rehearsal")
    worker = MetadataWorker(store, hub, None, None)
    record, calls = add_metadata._record, []

    def offline_once(*args, **kwargs):
        # The first record is written in the metadata transaction, after the Topic update.
        calls.append(args)
        if len(calls) == 1:
            raise ConnectionError("offline")
        return record(*args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(add_metadata, "_record", offline_once)
        with pytest.raises(ConnectionError):
            worker.process_one()
    (previous,) = store.read_topics(space)
    assert previous["topic_summary"] == "Published release" and previous["metadata_writes"] == 0
    assert not worker.process_one()
    with store.transaction() as cur:
        cur.execute(
            """UPDATE topics SET extra=jsonb_set(extra, '{metadata_lease,until}',
                         to_jsonb(clock_timestamp() - interval '1 second')) WHERE id=%s""",
            (topic,),
        )
    assert worker.process_one()
    (updated,) = store.read_topics(space)
    assert updated["topic_summary"] == "Rehearsal" and updated["metadata_writes"] == 1
    with store.transaction(readonly=True) as cur:
        cur.execute(
            """SELECT value->'detail' AS detail
               FROM add_jobs CROSS JOIN LATERAL jsonb_array_elements(stage_events) WITH ORDINALITY
               WHERE value->>'event' = 'metadata_done'
               ORDER BY value->>'at', episode_id, ordinality"""
        )
        failed, success = [r["detail"] for r in cur]
        assert failed["warnings"] == ["METADATA_RETRY"] and not failed["applied"]
        assert success["applied"]
        assert sum(detail["usage"][0]["calls"] for detail in (failed, success)) == 2
