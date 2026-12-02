import os

import pytest

from memos.project_dbs.item import DomainUpdate
from memos.project_memory.add_attachment import attach_plan, pending_formation_plans
from memos.project_memory.add_commit import EpisodeFenceError, commit_formation
from memos.project_memory.add_merge import VersionConflictError, prepare_merge
from memos.project_memory.add_view import RelationalProjectView
from tests.project_memory import test_add_commit
from tests.project_memory.helpers import project_db_on
from tests.project_memory.test_add_attachment import make_plan


store = test_add_commit.store


def _batch(store, members):
    plans = [make_plan(store, eid, standalone=True) for eid in members]
    first = plans[0]
    for plan, eid in zip(plans, members, strict=True):
        (assignment,) = plan["assignments"]
        assignment["topic"].update(id=eid, topic_name=eid)
        plan["staged_updates"][0]["topic_id"] = eid
    first["assignments"] = [p["assignments"][0] for p in plans]
    first["staged_updates"] = [p["staged_updates"][0] for p in plans]
    first["formation"]["version"] = store.read_space("space")["formation_version"]
    return attach_plan(store, first)


def _stored(store, owner):
    return store.load_episode(owner)["organize_result"].get("formation_plan")


def test_clear_retires_detached_work_and_next_batch_completes(store):
    attached = _batch(store, ["one", "two"])
    owner = attached["attachment"]["owner"]
    previous = store.load_episode(owner)["result"]
    view = RelationalProjectView(store)
    view.clear_space_topics("space")
    assert _stored(store, owner) is None
    assert pending_formation_plans(store) == []
    assert store.load_episode(owner)["result"] == previous
    following = _batch(store, ["new"])
    (topic_id,) = following["attachment"]["created_topic_ids"]
    assert commit_formation(store, prepare_merge(None, following))["moved"] == {"new": topic_id}


@pytest.mark.parametrize("delete", ["single", "batch", "storage"])
def test_prune_only_missing_topics_and_commit_the_rest_after_restart(store, delete):
    attached = _batch(store, ["one", "two", "three"])
    owner = attached["attachment"]["owner"]
    retired, another, kept = [a["topic"]["id"] for a in attached["assignments"]]
    view = RelationalProjectView(store)
    if delete == "single":
        for tid in (retired, another):
            view.delete_topics_by_id([tid])
    elif delete == "batch":
        view.delete_topics_by_id([retired, another])
    else:
        # Other storage producers share these tables and bypass the Add view.
        with store.transaction() as cur:
            cur.execute("DELETE FROM topics WHERE id = ANY(%s)", ([retired, another],))
    if delete != "storage":
        stored = _stored(store, owner)
        assert [a["topic"]["id"] for a in stored["assignments"]] == [kept]
    (pending,) = pending_formation_plans(store, "space")
    assert [a["topic"]["id"] for a in pending["assignments"]] == [kept]
    assert pending["attachment"] == {**attached["attachment"], "created_topic_ids": [kept]}
    assert [u["episode_id"] for u in pending["staged_updates"]] == ["three"]
    receipt = commit_formation(store, prepare_merge(None, pending))
    assert receipt["moved"] == {"three": kept} and receipt["created_topic_ids"] == [kept]
    assert not pending_formation_plans(store)
    assert store.load_episode("three")["topic_id"] == kept
    assert store.read_topics("space")[0]["timeline"][0]["content"] == "池大小设为 16"


@pytest.mark.parametrize("external_writer", [False, True])
def test_detached_formation_keeps_the_same_domain_across_renames(store, external_writer):
    from memos.project_memory.add_attachment import refresh_attached_plan

    before = _batch(store, ["work"])
    if external_writer:
        with store.transaction() as cur:
            cur.execute("UPDATE domains SET domain='renamed' WHERE id='domain'")
    else:
        # The update/domains interface renames through project_dbs, keeping the domain ID.
        db = project_db_on(os.environ["PG_TEST_DSN"], store.schema_name)
        try:
            db.update_domains("space", [DomainUpdate(domain_id="domain", new_domain="renamed")])
        finally:
            db.close()

    with pytest.raises(VersionConflictError):
        commit_formation(store, prepare_merge(None, before))
    (plan,) = pending_formation_plans(store, "space")
    updated = refresh_attached_plan(store, plan)
    assert updated["assignments"][0]["topic"]["domain"] == "renamed"
    receipt = commit_formation(store, prepare_merge(None, updated))
    assert receipt["moved"] == {"work": updated["assignments"][0]["topic"]["id"]}


def test_same_topic_moved_to_another_domain_cannot_publish_old_drafts(store):
    from memos.project_memory.add_attachment import refresh_attached_plan

    plan = _batch(store, ["work"])
    topic_id = plan["assignments"][0]["topic"]["id"]
    with store.transaction() as cur:
        cur.execute("INSERT INTO domains (id, space_id, domain) VALUES ('other','space','other')")
        cur.execute("UPDATE topics SET domain_id='other' WHERE id=%s", (topic_id,))
    refreshed = refresh_attached_plan(store, plan)
    with pytest.raises(EpisodeFenceError):
        commit_formation(store, prepare_merge(None, refreshed))
    assert not pending_formation_plans(store, "space")
    assert not store.read_topics("space")[0]["timeline"]
