"""The S4 model gets current candidates and only explicitly addressed revisions."""

from unittest.mock import Mock

import pytest

from memos.project_memory.decision_history import require_specific_history
from memos.project_memory.judge import ModelError
from tests.project_memory import test_decision_status as db
from tests.project_memory.test_decision_join import join, member
from tests.project_memory.test_decision_overwrite import overwrite
from tests.project_memory.test_decision_s4_targets import fetch, prepare, root_of


setup = db.setup


def _chain(store, space, count):
    ids = []
    for i in range(1, count + 1):
        plan = db.stage(store, space, f"e{i}", i, f"Pool capacity = {i}.")
        result = prepare(store, plan, overwrite) if i > 1 else prepare(store, plan)
        db.commit(store, result)
        ids.append(root_of(result))
    return ids


@pytest.mark.parametrize(
    "text", ["Pool capacity = 9.", "修改当前连接池上限", "Discard older backup files"]
)
def test_regular_edit_never_reads_or_presents_archived_statements(setup, text):
    store, _, _, _, space, _ = setup
    _chain(store, space, 3)

    def edit(old, key):
        assert len(old) == 1 and old[0]["content"] == "Pool capacity = 3."
        assert "history" not in old[0]
        return overwrite(old, key)

    prepare(store, db.stage(store, space, "edit", 4, text), edit)


@pytest.mark.parametrize(
    "reference",
    [
        "确认旧决策「Pool capacity = 1.」",
        "I confirm the previous decision Pool capacity = 1.",
        "I confirm the January 1 rule",
        "确认 2026年1月1日 的那条决策",
        "确认 2026-01-01 的决策",
        "确认指定版本 {old_id}",
    ],
)
def test_named_decision_older_than_five_revisions_is_the_only_visible_revision(setup, reference):
    store, _, _, _, space, _ = setup
    ids = _chain(store, space, 8)

    def confirm(old, key):
        (prior,) = old[0]["history"]
        assert prior["content"] == "Pool capacity = 1."
        return [dict(join(key, prior["id"]), target_mode="fixed")]

    plan = member(store, space, "bob", 9, reference.format(old_id=ids[0]))
    result = prepare(store, plan, confirm)
    db.commit(store, result)
    rows = fetch(store)
    assert "bob" in rows["Pool capacity = 1."]["user_ids"]
    assert "bob" not in rows["Pool capacity = 8."]["user_ids"]


def test_a_sibling_cannot_target_another_drafts_archived_alias():
    alias = {"id": "d0.h1", "status": 1, "referenced_by": ["d1"]}
    with pytest.raises(ModelError):
        require_specific_history(alias, {"id": "d2"}, {"d0.h1": alias})


def test_plain_edit_skips_the_archive_query():
    from memos.project_memory.decision_history import referenced_history

    cur = Mock()
    old = [{"id": "root", "status": 0}]
    rows = {"d1": {"source_message": "Update the current pool size."}}
    assert referenced_history(cur, "s", old, rows) == []
    cur.execute.assert_not_called()


def test_plain_draft_cannot_read_an_alias_loaded_for_another_window():
    from memos.project_memory.decision_status import judge_batch
    from tests.project_memory.test_decision_s4_targets import create

    hub = Mock()
    active = db.event("d0", 2)
    active["history"] = [{**db.event("d0.h1", 1, 1), "referenced_by": ["d1"]}]
    hub.write.return_value = {"actions": create([], "d2")}
    judge_batch(hub, [active], [db.event("d2", 3)])
    assert "history" not in hub.write.call_args.args[2]["existing_decisions"][0]
    assert active["history"][0]["id"] == "d0.h1"


def test_reference_only_applies_inside_one_drafts_candidates(setup):
    from memos.project_memory.decision_history import referenced_history

    store, _, _, _, space, _ = setup
    ids = _chain(store, space, 3)
    prior = [{"id": ids[-1], "status": 0}]
    rows = {key: {"source_message": f"Confirm previous version {ids[0]}"} for key in ["a", "b"]}
    with store.transaction() as cur:
        (result,) = referenced_history(cur, space, prior, rows, {"a": [ids[-1]], "b": []})
    assert result["id"] == ids[0] and result["referenced_by"] == ["a"]


def test_ambiguous_date_never_guesses_between_chains(setup):
    from memos.project_memory.decision_history import referenced_history

    store, _, _, _, space, _ = setup
    ids = _chain(store, space, 3)
    with store.transaction() as cur:
        cur.execute(
            "UPDATE project_entries SET chat_time='2026-01-01T10:00:00Z' WHERE id=%s", (ids[1],)
        )
        result = referenced_history(
            cur,
            space,
            [{"id": ids[-1], "status": 0}],
            {"a": {"source_message": "Confirm the January 1 rule."}},
        )
    assert not result


@pytest.mark.parametrize(
    "source",
    [
        "New rule: allow 10-12 connections.",
        "保留当前的规则，每天维护 1-3 小时。",
        "确认 2027-01-01 生效的规则。",
    ],
)
def test_numeric_ranges_are_not_version_references(source):
    from memos.project_memory.decision_history import referenced_history

    cur = Mock()
    assert not referenced_history(
        cur, "s", [{"id": "root", "status": 0}], {"a": {"source_message": source}}
    )
    cur.execute.assert_not_called()


def test_references_with_a_year_cannot_match_another_year(setup):
    from memos.project_memory.decision_history import referenced_history

    store, _, _, _, space, _ = setup
    ids = _chain(store, space, 3)
    prior = [{"id": ids[-1], "status": 0}]
    with store.transaction() as cur:
        assert not referenced_history(
            cur, space, prior, {"a": {"source_message": "I confirm the January 1, 2025 rule."}}
        )
