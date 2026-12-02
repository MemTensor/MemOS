"""Real PostgreSQL tests for Stage 3 ownership and independent Entry publication."""

import pytest

from memos.project_memory.add_attachment import attach_plan, pending_formation_plans
from memos.project_memory.add_extraction import jsonable
from memos.project_memory.add_merge import VersionConflictError
from tests.project_memory import test_add_commit, test_committed_retrieval


store = test_add_commit.store
setup = test_committed_retrieval.setup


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


@pytest.mark.parametrize("standalone", [False, True])
def test_entry_commit_keeps_independent_metadata_and_replays_once(store, standalone):
    from memos.project_memory.add_commit import commit_changeset, commit_formation
    from memos.project_memory.add_merge import prepare_merge

    plan = make_plan(store, "one", standalone=standalone)
    kwargs = {} if standalone else {"carrier_id": "one", "attempt": 1, "work_token": "active-token"}
    attached = attach_plan(store, plan, **kwargs)
    edit = prepare_merge(None, attached)
    edit["attachment"] = attached["attachment"]
    old = attached["assignments"][0]["topic"]
    # Simulate a metadata-only write after Stage 4 read its Entry baseline.
    with store.transaction() as cur:
        cur.execute(
            """UPDATE topics SET topic_summary = 'generated', topic_description = 'verified',
               extra = extra || '{"metadata_writes":1,"metadata_pending":[]}'::jsonb,
               embedding = '[1,0,0]'::vector, version = version + 1 WHERE id = %s""",
            (old["id"],),
        )
        if not standalone:
            cur.execute("UPDATE add_jobs SET stage = 'committing' WHERE episode_id = 'one'")
    edit["topics"][0]["embedding"] = [0, 1, 0]

    def finish():
        if standalone:
            return commit_formation(store, edit)
        return commit_changeset(store, "one", 1, edit, work_token="active-token")

    receipt = finish()
    assert finish() == receipt
    assert receipt["created_topic_ids"] == [old["id"]]
    (topic,) = store.read_topics("space")
    assert (topic["topic_summary"], topic["topic_description"], topic["embedding"]) == (
        "generated",
        "verified",
        "[1,0,0]",
    )
    assert [row["content"] for row in topic["timeline"]] == ["池大小设为 16"]
    assert topic["extra"]["metadata_context"] == []
    assert pending_formation_plans(store) == []
    assert store.load_episode("one")["attached_plan"] is None


def test_entry_commit_detects_real_entry_change_and_allows_fixed_target_retry(store):
    from memos.project_memory.add_attachment import refresh_attached_plan
    from memos.project_memory.add_commit import commit_changeset
    from memos.project_memory.add_merge import prepare_merge

    plan = make_plan(store, "one")
    attached = attach_plan(store, plan, carrier_id="one", attempt=1, work_token="active-token")
    with store.transaction() as cur:
        cur.execute("UPDATE topics SET version = version + 1")
        cur.execute("UPDATE add_jobs SET stage = 'committing'")
    edit = prepare_merge(None, attached)
    edit["attachment"] = attached["attachment"]
    with pytest.raises(VersionConflictError):
        commit_changeset(store, "one", 1, edit)
    fresh = refresh_attached_plan(store, store.load_episode("one")["attached_plan"])
    edit = prepare_merge(None, fresh)
    edit["attachment"] = fresh["attachment"]
    assert (
        commit_changeset(store, "one", 1, edit)["topic_ids"]
        == attached["attachment"]["created_topic_ids"]
    )


@pytest.mark.parametrize("mode", ["disabled", "unavailable", "new_model"])
def test_attached_entries_keep_legacy_vector_provenance(setup, mode):
    from unittest.mock import Mock

    from memos.project_memory.add_commit import commit_changeset
    from memos.project_memory.add_index import index_changeset
    from memos.project_memory.add_merge import prepare_merge
    from tests.project_memory.test_committed_retrieval import _episode

    store, _, _, tenant, space, _ = setup
    eid, text = "first", "池大小设为 16"
    _episode(store, space, eid, text, "开发")
    initial = {
        "id": "pending",
        "topic_name": "数据库连接配置",
        "space_id": space,
        "domain": "开发",
        "version": None,
        "topic_summary": "",
        "topic_description": "",
    }

    def plan_for(eid, basis, author):
        draft = dict(
            test_add_commit.draft_for(eid),
            kind="decision",
            authors=[author],
        )
        drafts = [draft]
        if eid == "first":
            drafts.append(dict(draft, kind="timeline", draft_id="unchanged"))
        with store.transaction() as cur:
            cur.execute("UPDATE messages SET role_id=%s WHERE message_id=%s", (author, eid))
            cur.execute(
                "UPDATE add_jobs SET drafts=%s WHERE episode_id=%s",
                (test_add_commit.json_value(drafts), eid),
            )
        return jsonable(
            {
                "episode_id": eid,
                "space_id": space,
                "staged_updates": [],
                "staging": None,
                "formation": None,
                "warnings": [],
                "assignments": [
                    {
                        "topic": basis,
                        "episodes": [
                            {
                                "id": eid,
                                "space_id": space,
                                "drafts": drafts,
                            }
                        ],
                    }
                ],
            }
        )

    first = prepare_merge(None, plan_for(eid, initial, "owner"))
    commit_changeset(
        store,
        eid,
        1,
        index_changeset(first, lambda xs: [[1, 0, 0]] * len(xs), 3, model_id="legacy"),
    )
    (old,) = store.read_topics(space)
    did = old["decisions"][0]["id"]
    eid = "second"
    _episode(store, space, eid, text, "开发")
    with store.transaction() as cur:
        cur.execute("UPDATE add_jobs SET stage='organizing' WHERE episode_id=%s", (eid,))
    attached = attach_plan(
        store, plan_for(eid, old, "reviewer"), carrier_id=eid, attempt=1, work_token="t"
    )
    with store.transaction() as cur:
        cur.execute("UPDATE add_jobs SET stage='committing' WHERE episode_id=%s", (eid,))
    hub = Mock()
    hub.write.return_value = {
        "results": [{"n": 1, "decision_id": did, "same_as": "current", "action": "join"}]
    }
    edit = prepare_merge(hub, attached)
    # A reaffirmation updates provenance while the Decision's embedding input stays identical.
    assert set(edit["topics"][0]["topic"]["decisions"][0]["user_ids"]) == {"owner", "reviewer"}
    embed = {
        "disabled": None,
        "unavailable": Mock(side_effect=ValueError("offline")),
        "new_model": lambda texts: [[0, 1, 0]] * len(texts),
    }[mode]
    commit_changeset(store, eid, 1, index_changeset(edit, embed, 3, model_id="next"))
    with store.transaction(readonly=True) as cur:
        cur.execute(
            "SELECT id, embedding::text AS vector FROM project_entries WHERE topic_id=%s",
            (old["id"],),
        )
        entries = {row["id"]: row["vector"] for row in cur.fetchall()}
        cur.execute("SELECT embedding::text AS vector, extra FROM topics WHERE id=%s", (old["id"],))
        topic = cur.fetchone()
    # The overview keeps the legacy model; Entries switch model only with their vectors.
    entry_model = topic["extra"]["embedding_model_id"]
    overview_model = topic["extra"].get("topic_embedding_model_id", entry_model)
    assert (overview_model, topic["vector"]) == ("legacy", "[1,0,0]")
    expected = ("next", "[0,1,0]") if mode == "new_model" else ("legacy", "[1,0,0]")
    assert (entry_model, entries[did]) == expected
    assert (entry_model, entries[old["timeline"][0]["id"]]) == expected
