"""Topic-scoped Decisions and splitting a shared rule under a write lock."""

from unittest.mock import Mock

import pytest

from memos.project_memory.add_merge import prepare_merge
from tests.project_memory import test_decision_status as db
from tests.project_memory.test_decision_overwrite import overwrite
from tests.project_memory.test_decision_s4_targets import modify, prepare, root_of


setup = db.setup


def shared_seed(store, space):
    seed = prepare(store, db.stage(store, space, "seed", 1, "Write documentation"))
    db.commit(store, seed)
    with store.transaction() as cur:
        for topic, name in [
            ("dev", "API development"),
            ("contracts", "Contract negotiation"),
            ("legal", "Court filing"),
        ]:
            cur.execute(
                "INSERT INTO topics(id,space_id,topic_name,topic_summary,topic_description,first_chat_time,last_chat_time) VALUES (%s,%s,%s,%s,'',now(),now())",
                (topic, space, name, name + " guidelines"),
            )
        cur.execute(
            "UPDATE project_entries SET topic_ids=ARRAY['dev','contracts','legal'] WHERE id=%s",
            (root_of(seed),),
        )
    return root_of(seed)


@pytest.mark.parametrize("kind", ["overwrite", "modify"])
def test_staged_topic_selection_splits_only_the_requested_scope(setup, monkeypatch, kind):
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", "false")
    store, _, _, _, space, _ = setup
    seed = shared_seed(store, space)
    plan = db.stage(store, space, "dev", 2, "Write API docs")
    plan["staging_episode"]["episode_summary"] = "Develop the SDK"
    hub = Mock()

    def answer(scope, prompt, inputs):
        (old,) = inputs["existing_decisions"]
        (new,) = inputs["new_decisions"]
        assert [c["title"] for c in old["topics"]] == [
            "API development",
            "Contract negotiation",
            "Court filing",
        ]
        assert old["topics"][1]["summary"] == "Contract negotiation guidelines"
        assert (
            new["episode_summary"] == "Develop the SDK"
            and new["source_message"] == "Write API docs"
        )
        assert "target_topic_ids" in prompt
        retirement, decision = (modify if kind == "modify" else overwrite)([old], new["id"])
        decision["target_topic_ids"] = ["dev"]
        return {"actions": [retirement, decision], "partial_replacements": []}

    hub.write.side_effect = answer
    changes = prepare_merge(hub, plan, store=store)
    successor = root_of(changes)
    assert not db.commit(store, changes).get("entries_failed")
    with store.transaction() as cur:
        cur.execute("SELECT * FROM project_entries WHERE entry_type='decision'")
        rows = {r["id"]: r for r in cur.fetchall()}
    assert rows[seed]["status"] == 0 and rows[seed]["topic_ids"] == ["contracts", "legal"]
    assert rows[seed]["extra"]["item_version"] == 1
    assert rows[successor]["status"] == 0 and rows[successor]["topic_ids"] == ["dev"]
    (history,) = [r for r in rows.values() if r["status"] == 1]
    assert history["content"] == "Write documentation" and history["topic_ids"] == ["dev"]
    assert history["parent_decision_id"] == successor
    assert history["extra"]["sources"] == rows[seed]["extra"]["sources"]


def test_rejects_topic_outside_candidate_scope(setup):
    store, _, _, _, space, _ = setup
    seed = shared_seed(store, space)
    plan = db.stage(store, space, "new", 2, "Write API docs")
    hub = Mock()
    retirement, decision = modify([{"id": "d0"}], "d1")
    decision["target_topic_ids"] = ["another_space"]
    hub.write.return_value = {"actions": [retirement, decision], "partial_replacements": []}
    changes = prepare_merge(hub, plan, store=store)
    assert hub.write.call_count == 2
    assert changes["draft_entries"]["new"]["entries"] == []
    db.commit(store, changes)
    with store.transaction() as cur:
        cur.execute("SELECT status,topic_ids FROM project_entries WHERE id=%s", (seed,))
        row = cur.fetchone()
        assert row["status"] == 0 and len(row["topic_ids"]) == 3


def test_only_same_topic_follows_the_new_branch(setup):
    from memos.project_memory.decision_targets import resolve_target

    store, _, _, _, space, _ = setup
    seed = shared_seed(store, space)

    def edit(old, key):
        retirement, decision = modify(old, key)
        return [retirement, dict(decision, target_topic_ids=["dev"])]

    waiting = prepare(store, db.stage(store, space, "second", 3, "Write API docs again"), edit)
    winner = prepare(store, db.stage(store, space, "first", 2, "Write API docs"), edit)
    db.commit(store, winner)
    with store.transaction(readonly=True) as cur:
        assert resolve_target(cur, space, seed, {"topic_ids": ["contracts"]}) == seed
        assert resolve_target(cur, space, seed, {"topic_ids": ["dev"]}) == root_of(winner)
    (failure,) = db.commit(store, waiting)["entries_failed"]
    assert failure["roots"] == [root_of(winner)] and not failure.get("deferred")
    assert failure["actual_version"] == 2
    assert failure["topic_ids"] == ["dev"]


@pytest.mark.parametrize("racer", [overwrite, modify])
def test_stale_overwrite_targets_new_topic_branch_only(setup, racer):
    store, _, _, _, space, _ = setup
    seed = shared_seed(store, space)

    def scoped(kind):
        def reply(old, key):
            retirement, decision = kind(old, key)
            return [retirement, dict(decision, target_topic_ids=["dev"])]

        return reply

    later = prepare(
        store, db.stage(store, space, "later", 3, "Staff write API docs"), scoped(overwrite)
    )
    earlier = prepare(store, db.stage(store, space, "earlier", 2, "API doc updates"), scoped(racer))
    db.commit(store, earlier)
    assert not db.commit(store, later).get("entries_failed")
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT * FROM project_entries WHERE entry_type='decision'")
        rows = {r["id"]: r for r in cur.fetchall()}
    assert rows[seed]["status"] == 0 and rows[seed]["topic_ids"] == ["contracts", "legal"]
    assert rows[root_of(earlier)]["parent_decision_id"] == root_of(later)
    assert rows[root_of(later)]["status"] == 0 and rows[root_of(later)]["topic_ids"] == ["dev"]


def test_unfiled_draft_must_not_retire_an_unchanged_topic(setup, monkeypatch):
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", "false")
    store, _, _, _, space, _ = setup
    seed = shared_seed(store, space)
    text = "Switch API development to Markdown. Contract negotiation stays on Word."
    plan = db.stage(store, space, "change", 2, text)
    hub = Mock()
    retired, changed = modify([{"id": "d0"}], "d1")
    broad = dict(changed, target_topic_ids=["dev", "contracts"])
    precise = dict(
        changed,
        target_topic_ids=["dev"],
        updated_content="Use Markdown for API development.",
        inherit_from=[],
    )
    hub.write.side_effect = [
        {"actions": [retired, broad], "partial_replacements": []},
        {"actions": [retired, precise], "partial_replacements": []},
    ]
    changes = prepare_merge(hub, plan, store=store)
    assert hub.write.call_count == 2
    _, prompt, repair = hub.write.call_args.args
    assert "topic_change_quote" in prompt and "topic_change_quote" in repair["validation_error"]
    assert not db.commit(store, changes).get("entries_failed")
    with store.transaction() as cur:
        cur.execute("SELECT id,topic_ids,status,content FROM project_entries")
        live = {r["id"]: r for r in cur.fetchall() if r["status"] == 0}
    assert live[seed]["topic_ids"] == ["contracts", "legal"]
    assert live[seed]["content"] == "Write documentation"
    only_dev = live[root_of(changes)]
    assert only_dev["topic_ids"] == ["dev"]
    assert only_dev["content"] == precise["updated_content"]


def _shared_judgment(source, evidence, *, attached=False):
    old = db.event("d0", 1)
    old["topics"] = [{"id": "a", "title": "Alpha"}, {"id": "b", "title": "Beta"}]
    new = dict(db.event("d1", 2), source_message=source, quote=source)
    if attached:
        new["topics"] = old["topics"]
    retired, changed = overwrite([old], new["id"])
    changed["target_topic_ids"] = ["a", "b"]
    if evidence is not None:
        changed["topic_change_quote"] = evidence
    hub = Mock()
    hub.write.return_value = {"actions": [retired, changed]}
    return db.judge_batch(hub, [old], [new], isolate_actions=True)


@pytest.mark.parametrize(
    "evidence",
    [None, [], " ", "Switch Alpha and Beta.", "Change Alpha.", "Change Alpha. Beta stays."],
)
def test_unfiled_shared_change_requires_a_single_grounded_instruction(evidence):
    result = _shared_judgment("Change Alpha. Beta stays.", evidence)
    assert result.keys() == {"d1"} and result["d1"]["reject"]


@pytest.mark.parametrize(
    "source", ["Change Alpha and Beta.", "Change all workstreams.", "甲乙两组全部更新。"]
)
def test_one_explicit_change_for_all_topics_is_valid(source):
    result = _shared_judgment(source, source)
    assert result["d1"]["target_topic_ids"] == ["a", "b"]
    assert result["d0"]["target_id"] == "d1"


def test_matching_formal_assignments_do_not_require_an_extra_quote():
    result = _shared_judgment("Change the rule.", None, attached=True)
    assert result["d1"]["target_topic_ids"] == ["a", "b"]


@pytest.mark.parametrize(
    "changed",
    ["Switch Alpha to Markdown. Beta stays on Word.", "甲组采用 Markdown。乙组继续使用 Word。"],
)
def test_repair_content_that_reasserts_a_separate_excluded_topic(changed):
    old = db.event("d0", 1)
    names = ("Alpha", "Beta") if "Alpha" in changed else ("甲组", "乙组")
    old["topics"] = [{"id": "a", "title": names[0]}, {"id": "b", "title": names[1]}]
    new = dict(db.event("d1", 2), content=changed, source_message=changed, quote=changed)
    retired, change = modify([old], new["id"])
    change.update(target_topic_ids=["a"], updated_content=changed, inherit_from=[])
    good = {**change, "updated_content": names[0] + " uses Markdown."}
    hub = Mock()
    hub.write.side_effect = [{"actions": [retired, change]}, {"actions": [retired, good]}]
    writes = db.judge_batch(hub, [old], [new], isolate_actions=True)
    assert hub.write.call_count == 2
    assert writes["d1"]["updated_content"] == good["updated_content"]
