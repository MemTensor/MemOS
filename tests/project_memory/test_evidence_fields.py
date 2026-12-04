from memos.project_dbs.item import EntrySource, ExperienceSource, Source
from memos.project_memory.topic_projection import topic_snapshot
from memos.project_memory.views import entry_view


def test_legacy_source_models_emit_member_lists():
    for cls in (EntrySource, ExperienceSource, Source):
        for legacy, expected in [
            (None, []),
            ("alice", ["alice"]),
            (["alice", "bob"], ["alice", "bob"]),
        ]:
            data = cls.model_validate({"user_id": legacy}).model_dump()
            assert "user_id" not in data
            assert data["user_ids"] == expected


def test_decision_views_keep_each_quote_and_its_submitters():
    quotes = [
        {"message_id": "a", "user_ids": ["alice", "bob"]},
        {"message_id": "b", "user_id": "c"},
    ]
    decision = {
        "id": "decision_x",
        "time": "2025-09-01",
        "user_ids": ["owner"],
        "content": "choice",
        "sources": quotes,
        "history": [{"content": "previous", "source": quotes[0], "change_sources": quotes}],
        "conflicts": [{"content": "other", "sources": quotes}],
    }
    topic = topic_snapshot(
        {
            "id": "topic_x",
            "domain": "default",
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
    assert len(out["conflicts"][0]["sources"]) == 2
