"""Decision status retrieval is a write-side, per-batch limit."""

from unittest.mock import Mock

import pytest

from memos.project_memory import config, decision_status
from memos.project_memory.add_index import index_changeset
from memos.project_memory.add_merge import prepare_merge
from tests.project_memory import test_decision_status as db


setup = db.setup
SETTING = "PROJECT_MEMORY_DECISION_STATUS_TOP_K"


@pytest.fixture(autouse=True)
def use_recall(monkeypatch):
    # A shared per-batch recall budget applies only when selection is disabled.
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", "false")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_PARTIAL", "false")
    monkeypatch.setenv(SETTING, "16")


def test_top_k_is_opt_in(monkeypatch):
    assert config.decision_status_top_k() == 16
    monkeypatch.delenv(SETTING)
    assert config.decision_status_top_k() == 0
    for bad in ("-2", "1.5", "auto"):
        monkeypatch.setenv(SETTING, bad)
        with pytest.raises(ValueError, match=SETTING):
            config.decision_status_top_k()


def insert(store, space, key, text, status=0, parent=None, vector=None, topics=None, extra="{}"):
    with store.transaction() as cur:
        cur.execute(
            """INSERT INTO project_entries
               (id,space_id,entry_type,status,parent_decision_id,content,chat_time,
                embedding,topic_ids,extra,user_ids)
               VALUES (%s,%s,'decision',%s,%s,%s,'2025-02-01',%s::vector,%s,%s,'{member}')""",
            (key, space, status, parent, text, vector, topics or [], extra),
        )


def capture(store, plan, embedder=None):
    hub = Mock()

    def answer(scope, prompt, request):
        assert scope == "dec.status"
        return {
            "actions": [
                dict(db.change(r["id"], "active"), write_type="create")
                for r in request["new_decisions"]
            ]
        }

    hub.write.side_effect = answer
    changes = prepare_merge(hub, plan, store=store, embedder=embedder)
    hub.write.assert_called_once()
    return changes, hub.write.call_args.args[2]


def test_limit_applies_to_batch_and_only_visible_history_can_be_changed(setup):
    store, _, _, tenant, space, project = setup
    other = project.create_space(tenant, "other").id
    for n in range(24):
        insert(store, space, f"r{n:02}", f"Packing guideline {n}", vector="[0,1,0]")
    insert(store, space, "semantic", "Send consignments before noon", vector="[1,0,0]")
    insert(store, space, "lexical", "Use amber parcel labels")
    insert(store, other, "elsewhere", "Use amber parcel labels", vector="[1,0,0]")
    insert(store, space, "obsolete", "Use amber parcel labels", 1, "lexical", "[1,0,0]")
    plan = db.stage(store, space, "incoming", 3, "Use amber labels for shipments")
    embedder = Mock(side_effect=lambda texts: [[1.0, 0.0, 0.0] for _ in texts])
    changes, payload = capture(store, plan, embedder)
    old = payload["existing_decisions"]
    assert len(old) == 16
    assert {r["content"] for r in old} >= {
        "Send consignments before noon",
        "Use amber parcel labels",
    }
    assert all(r["status"] == 0 for r in old)
    assert set(changes["decision_batch"]["snapshot"]).isdisjoint({"elsewhere", "obsolete"})
    assert len(changes["decision_batch"]["snapshot"]) == 16
    indexed = index_changeset(changes, embedder, 3)
    embedder.assert_called_once()
    db.commit(store, indexed)
    hub = Mock()
    replay = prepare_merge(hub, plan, store=store, embedder=embedder)
    assert replay["decision_batch"]["updates"] == {}
    hub.write.assert_not_called()
    embedder.assert_called_once()


def test_competing_position_and_parent_fit_together_or_neither(setup, monkeypatch):
    store, _, _, _, space, _ = setup
    insert(store, space, "current", "Use white plastic")
    insert(store, space, "objection", "Use amber labels", 2, "current")
    insert(store, space, "backup", "Use paper packaging")
    plan = db.stage(store, space, "finish", 3, "Amber labels for packaging")
    monkeypatch.setenv(SETTING, "2")
    _, payload = capture(store, plan)
    old = payload["existing_decisions"]
    assert len(old) == 2
    by_status = {r["status"]: r for r in old}
    assert by_status[2]["parent_decision_id"] == by_status[0]["id"]
    monkeypatch.setenv(SETTING, "1")
    _, payload = capture(store, plan)
    assert [r["content"] for r in payload["existing_decisions"]] == ["Use paper packaging"]


def test_create_can_commit_after_top_k_changes(setup):
    store, _, _, _, space, _ = setup
    plan = db.stage(store, space, "first", 1, "Change retention")
    changes, payload = capture(store, plan)
    assert payload["existing_decisions"] == []
    insert(store, space, "race", "Change retention to seven days")
    assert not db.commit(store, changes).get("entries_failed")


def test_index_uses_final_text_after_a_scope_is_inherited(setup):
    store, _, _, _, space, _ = setup
    insert(store, space, "base", "For volunteers, use blue badges.")
    plan = db.stage(store, space, "update", 3, "Use green badges instead.")
    hub = Mock()

    def replace(scope, prompt, payload):
        old = payload["existing_decisions"][0]["id"]
        new = payload["new_decisions"][0]["id"]
        return {
            "actions": [
                db.change(old, "archived", new),
                dict(db.change(new, "active"), scope_from=old, scope_quote="For volunteers"),
            ]
        }

    hub.write.side_effect = replace
    embedder = Mock(side_effect=[[[1, 0, 0]], [[0, 1, 0]]])
    changes = prepare_merge(hub, plan, store=store, embedder=embedder)
    changes = index_changeset(changes, embedder, 3)
    assert embedder.call_count == 2
    assert embedder.call_args.args[0] == ["[Scope: For volunteers] Use green badges instead."]
    (row,) = changes["decision_batch"]["rows"].values()
    assert row["embedding"] == "[0.0,1.0,0.0]"
    db.commit(store, changes)


def test_missing_vector_uses_other_channels_without_loading_unrelated_history(setup):
    store, _, _, _, space, _ = setup
    insert(store, space, "related", "Restrict warehouse loading hours.")
    insert(store, space, "unrelated", "Temporary address")
    plan = db.stage(store, space, "change", 3, "Expand warehouse hours.")
    changes, payload = capture(store, plan, Mock(side_effect=TimeoutError))
    assert [item["content"] for item in payload["existing_decisions"]] == [
        "Restrict warehouse loading hours."
    ]
    (row,) = changes["decision_batch"]["rows"].values()
    stats = row["extra"]["status_recall"]
    assert stats["selected"] == 1 and stats["eligible"] == 2
    assert stats["channels"]["fts"] == 1 and "vector" not in stats["channels"]


def test_top_k_channels_and_drafts_share_one_budget(setup, monkeypatch):
    store, _, _, _, space, _ = setup
    insert(store, space, "unrelated", "Other subject")
    insert(
        store,
        space,
        "matching",
        "Existing handbook",
        topics=["t"],
        extra='{"anchor_keys":["path:policy.txt"]}',
    )
    insert(store, space, "words", "Archived paper notices")
    insert(store, space, "same-topic", "Tool colors", topics=["t"])
    first = db.stage(store, space, "e", 3, "Arrange inventory")["staging_episode"]
    first["anchor_keys"] = ["path:policy.txt"]
    second = db.stage(store, space, "e2", 4, "Change paper notices")["staging_episode"]
    hub = Mock()
    hub.write.side_effect = lambda s, p, x: {
        "actions": [
            dict(db.change(r["id"], "active"), write_type="create") for r in x["new_decisions"]
        ]
    }
    monkeypatch.setenv(SETTING, "1")
    decision_status.plan_status(
        store, hub, space, [{"topic": {"id": "t"}, "episodes": [first, second]}]
    )
    hub.write.assert_called_once()
    payload = hub.write.call_args.args[2]
    assert len(payload["new_decisions"]) == 2
    assert [r["content"] for r in payload["existing_decisions"]] == ["Existing handbook"]
