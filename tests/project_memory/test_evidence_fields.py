import pytest

from memos.project_memory.topic_projection import entry_snapshot, topic_snapshot
from memos.project_memory.views import entry_view


@pytest.mark.parametrize(
    "fields, expected",
    [({"subject": "Release schedule"}, "Release schedule"), ({}, None), ({"subject": []}, None)],
)
def test_decision_view_always_includes_subject(fields, expected):
    item = entry_snapshot("decision", {"id": "decision_x", "content": "Release now", **fields})
    view = entry_view("decision", item.model_dump(exclude_none=True), True)
    assert view["id"] == "decision_x"
    assert view["subject"] == expected
    assert view["content"] == "Release now"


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
        "subject": "Current choice",
        "history": [
            {
                "id": "decision_old",
                "subject": "Earlier choice",
                "content": "previous",
                "sources": quotes[:1],
                "change_sources": quotes,
            }
        ],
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
    assert out["history"][0]["id"] == "decision_old"
    assert out["history"][0]["subject"] == "Earlier choice"
    assert out["conflicts"][0]["id"] == "decision_y"
    assert out["conflicts"][0]["subject"] is None
    assert len(out["conflicts"][0]["sources"]) == 2
