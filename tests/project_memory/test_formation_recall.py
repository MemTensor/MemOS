"""Formation must use the same indexed recall and Episode boundaries as S3."""

from unittest.mock import Mock

from memos.project_memory.add_queue import QueueSettings
from memos.project_memory.add_runtime import EpisodeAddRuntime
from tests.project_memory import test_add_runtime as queue


store = queue.store
add_store = queue.add_store


def test_formation_ranks_each_episode_in_a_single_topic_snapshot(store, project_db, monkeypatch):
    embed = Mock(
        side_effect=lambda texts: [[1, 0, 0] if "alpha" in t else [0, 1, 0] for t in texts]
    )
    runtime = EpisodeAddRuntime(
        store,
        queue._staging_hub(cluster=False),
        project_db,
        embedder=embed,
        embedding_model_id="v1",
        queue_settings=QueueSettings(worker=False),
    )
    queue._add(runtime, "alice", "Configure alpha.", run=False)
    queue._add(runtime, "bob", "Configure beta.", run=False)
    runtime.acceptance.close_open("test")
    queue._drain(runtime)
    staged = store.read_staged("test")
    assert len(staged) == 2
    for ep in staged:
        ep["previous"] = {"result": {"topic_ids": ["old"]}}
        ep["boundary"] = {"continues_previous": "beta" in ep["episode_summary"]}
    monkeypatch.setattr(store, "read_staged", Mock(return_value=staged))

    # Only the index can rank these Topics. The predecessor has no vector.
    with store.transaction() as cur:
        cur.execute("""INSERT INTO topics (id,space_id,topic_name,topic_summary,topic_description,
                         first_chat_time,last_chat_time,embedding) VALUES
                       ('a','test','Mail','Mail','Mail',now(),now(),'[1,0,0]'),
                       ('b','test','Files','Files','Files',now(),now(),'[0,1,0]'),
                       ('old','test','Billing','Billing','Billing',now(),now(),NULL)""")
    snapshots = []
    read = store.read_candidate_snapshot

    def snapshot(episodes, rank):
        result = read(episodes, rank)
        snapshots.append(result)
        return result

    monkeypatch.setattr(store, "read_candidate_snapshot", snapshot)
    embed.reset_mock()
    assert runtime.form_space("test", force=True)["ran"]
    embed.assert_not_called()  # Reuse the summaries already projected in S2/S3.
    ((candidates, titles, counts),) = snapshots
    assert counts == {ep["id"]: 0 for ep in staged}
    assert titles == {"Mail", "Files", "Billing"}
    for ep in staged:
        rows = candidates[ep["id"]]
        expected = ["a", "b"] if "alpha" in ep["episode_summary"] else ["b", "a", "old"]
        assert [row["id"] for row in rows] == expected
        assert rows[0]["recall"]["channels"] == ["index"]
        assert rows[0]["recall"]["degraded"] is False
