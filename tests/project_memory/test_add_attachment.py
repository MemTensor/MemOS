"""Real PostgreSQL tests for Stage 3 ownership and independent Entry publication."""

import pytest

from memos.project_memory.add_attachment import attach_plan, pending_formation_plans
from memos.project_memory.add_extraction import jsonable
from memos.project_memory.add_merge import VersionConflictError
from tests.project_memory import test_add_commit


store = test_add_commit.store


def make_plan(store, eid, *, standalone=False):
    draft = test_add_commit.draft_for(eid)
    test_add_commit.episode(store, eid, draft)
    with store.transaction() as cursor:
        cursor.execute(
            "UPDATE add_jobs SET stage = %s, outcome = %s WHERE episode_id = %s",
            ("done" if standalone else "organizing", "staged" if standalone else "pending", eid),
        )
    ep = store.load_episode(eid)
    return jsonable(
        {
            "space_id": "space",
            "episode_id": None if standalone else eid,
            "assignments": [
                {
                    "topic": {
                        "id": "placeholder",
                        "space_id": "space",
                        "domain": "project",
                        "topic_name": "Connection pool",
                        "version": None,
                    },
                    "episodes": [
                        {
                            "id": eid,
                            "space_id": "space",
                            "drafts": [draft],
                            "first_chat_time": ep["first_chat_time"],
                            "last_chat_time": ep["last_chat_time"],
                        }
                    ],
                }
            ],
            "staging": None,
            "staged_updates": [
                {
                    "episode_id": eid,
                    "expected_updated_at": ep["updated_at"],
                    "status": "moved",
                    "topic_id": "placeholder",
                    "attempts": 1,
                }
            ]
            if standalone
            else [],
            "formation": {"version": 0} if standalone else None,
            "warnings": [],
        }
    )


def test_stage3_persists_real_ownership_once_before_entries(store):
    plan = make_plan(store, "one")
    with pytest.raises(VersionConflictError):
        attach_plan(store, plan, carrier_id="one", attempt=1, work_token="stale")
    assert not store.read_topics("space")
    attached = attach_plan(store, plan, carrier_id="one", attempt=1, work_token="active-token")
    assert (
        attach_plan(store, plan, carrier_id="one", attempt=1, work_token="active-token") == attached
    )
    (topic,) = store.read_topics("space")
    assert topic["id"] == attached["assignments"][0]["topic"]["id"] != "placeholder"
    assert attached["attachment"]["created_topic_ids"] == [topic["id"]]
    assert topic["extra"]["metadata_generation"] == 1
    assert topic["extra"]["metadata_pending"] == ["one"]
    assert topic["extra"]["metadata_context"] == ["one"]
    assert topic["timeline"] == []
    current = store.load_episode("one")
    assert current["topic_id"] == topic["id"] and current["attached_plan"] == attached
    assert current["outcome"] == "pending"


def test_quiet_formation_attachment_survives_worker_loss(store):
    plan = make_plan(store, "staged", standalone=True)
    attached = attach_plan(store, plan)
    assert pending_formation_plans(store, "space") == [attached]
    assert attach_plan(store, plan) == attached
    assert store.read_staged("space") == []
    assert store.read_space("space")["formation_version"] == 1
    assert (
        store.load_episode("staged")["topic_id"] == attached["attachment"]["created_topic_ids"][0]
    )
