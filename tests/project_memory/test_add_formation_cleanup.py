import pytest

from memos.project_memory.add_attachment import attach_formation, pending_formation_plans
from memos.project_memory.add_commit import commit_formation
from memos.project_memory.add_merge import prepare_merge
from memos.project_memory.add_view import RelationalProjectView
from tests.project_memory import test_add_commit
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
    return attach_formation(store, first)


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
    assert store.load_episode("three")["topic_ids"] == [kept]
    assert store.read_topics("space")[0]["timeline"][0]["content"] == "池大小设为 16"


def _multi_topic_plan(store, *, sibling=False):
    from copy import deepcopy

    plan = make_plan(store, "one", standalone=True)
    another = deepcopy(plan["assignments"][0])
    another["topic"].update(id="second", topic_name="Pool timeout")
    plan["assignments"].append(another)
    if sibling:
        extra = make_plan(store, "other", standalone=True)
        plan["assignments"][0]["episodes"].extend(extra["assignments"][0]["episodes"])
        plan["staged_updates"].extend(extra["staged_updates"])
    return attach_formation(store, plan)


def test_deleted_primary_leaves_one_publishable_destination(store):
    attached = _multi_topic_plan(store)
    assert attached["pending_routes"] == ["one"]
    first, second = attached["attachment"]["created_topic_ids"]
    RelationalProjectView(store).delete_topics_by_id([first])
    (plan,) = pending_formation_plans(store)
    assert not plan.get("pending_routes")
    assert plan["staged_updates"][0]["topic_id"] == second
    receipt = commit_formation(store, prepare_merge(None, plan))
    assert receipt["moved"] == {"one": second}
    assert store.load_episode("one")["receipt_topic_ids"] == [second]
    assert not pending_formation_plans(store)


def test_detached_s4_retry_only_waits_for_its_own_unresolved_drafts(store):
    from memos.project_memory.formation_run import FormationRun

    plan = _multi_topic_plan(store, sibling=True)
    assert plan["pending_routes"] == ["one"]
    run = FormationRun(store, plan)
    with store.transaction() as cur:
        results = {p["attachment"]["owner"]: p for p in run._isolate(cur, plan)}
    assert results["one"]["pending_routes"] == ["one"]
    assert not results["other"].get("pending_routes")
