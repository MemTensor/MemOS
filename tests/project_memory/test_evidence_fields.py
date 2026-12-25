from memos.project_memory.topic_projection import topic_snapshot
from memos.project_memory.views import entry_view


def test_decision_views_keep_each_quote_and_its_submitters():
    quotes = [
        {"message_id": "a", "user_ids": ["alice", "bob"]},
        {"message_id": "b", "user_ids": ["c"]},
    ]
    decision = {
        "id": "decision_x",
        "time": "2025-09-01",
        "user_ids": ["owner"],
        "content": "choice",
        "sources": quotes,
        "history": [{"content": "previous", "sources": quotes[:1], "change_sources": quotes}],
        "conflicts": [{"id": "decision_y", "content": "other", "sources": quotes}],
    }
    topic = topic_snapshot(
        {
            "id": "topic_x",
            "topic_name": "name",
            "topic_summary": "",
            "topic_description": "",
            "create_time": "",
            "update_time": "",
            "decisions": [decision],
            "experiences": [],
            "timeline": [],
            "sources": [],
        }
    )
    out = entry_view("decision", topic.decisions[0].model_dump(exclude_none=True), True)
    for section in (out, out["history"][0], out["conflicts"][0]):
        assert "source" not in section
    assert [s["user_ids"] for s in out["sources"]] == [["alice", "bob"], ["c"]]
    assert [s["user_ids"] for s in out["history"][0]["change_sources"]] == [["alice", "bob"], ["c"]]
    assert out["conflicts"][0]["id"] == "decision_y"
    assert len(out["conflicts"][0]["sources"]) == 2
