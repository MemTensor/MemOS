"""Per-operation receipts must survive retries and Formation replays."""

import pytest

from memos.project_memory.entry_progress import _failed_drafts, advance_plan
from tests.project_memory import test_experience_writes as experience_cases
from tests.project_memory.test_experience_writes import action, change, stored


@pytest.mark.parametrize("key", ["draft_ids", "deferred_drafts"])
def test_same_entry_two_drafts_only_one_conflicted(key):
    changes = {
        "draft_entries": {d: {"kind": "experience", "entries": ["x", "y"]} for d in ("a", "b")}
    }
    failures = [
        {"entry_ids": ["x"], key: ["a"], "reason": "version_conflict"},
        {"entry_ids": ["y"], key: ["b"], "reason": "model_call_failed"},
    ]
    a, b = _failed_drafts(changes, failures)
    assert a["reason"] == "version_conflict"
    assert b["reason"] == "model_call_failed"
    drafts = [{"draft_id": d} for d in ("a", "b")]
    advance_plan({"staging_episode": {"drafts": drafts}}, changes, failures)
    assert drafts[0]["committed_entry_ids"] == ["y"]
    assert drafts[1]["retry_entry_ids"] == ["y"]
    assert _failed_drafts(changes, failures[:1]) == [a]


@pytest.mark.parametrize(
    "field,payload",
    [
        ("decision_edit", {"key": "x", "source": "old"}),
        ("experience_actions", {"x": {"action": "update"}}),
    ],
)
def test_partial_retains_matching_edit_only(field, payload):
    items = {
        "a": {"kind": "decision", "entries": ["x"]},
        "b": {"kind": "decision", "entries": ["x"]},
    }
    failures = [{"entry_ids": ["x"], "draft_ids": ["a"], field: payload}]
    a, b = {"draft_id": "a"}, {"draft_id": "b"}
    plan = {"assignments": [{"topic": {"id": "t"}, "episodes": [{"drafts": [a, b]}]}]}
    advance_plan(plan, {"draft_entries": items}, failures)
    assert a[field] == payload and not a["committed"]
    assert b["committed"] and field not in b


def test_legacy_failure_without_draft_identity():
    changes = {"draft_entries": {"d": {"entries": ["x"]}}}
    assert _failed_drafts(changes, [{"entry_ids": ["x"]}]) == [
        {"draft_id": "d", "kind": "entry", "reason": "entry_failed"}
    ]


cards = experience_cases.cards
space = experience_cases.space
add_store = experience_cases.add_store


def test_staged_confirmation_is_not_replayed_when_sibling_edit_waits(cards, space, monkeypatch):
    from memos.project_memory import entry_hot
    from memos.project_memory.add_merge import prepare_merge
    from memos.project_memory.add_store import json_value
    from tests.project_memory.test_decision_status import commit, stage
    from tests.project_memory.test_experience_batches import Hub

    did = "edit"
    plan = stage(cards, space, did, 1, "检查连接池")
    ep = plan["staging_episode"]
    d = ep["drafts"][0]
    d.update(kind="experience", card=change()["card"])
    ep["drafts"].append(dict(d, draft_id="zzz"))
    with cards.transaction() as cur:
        cur.execute(
            "UPDATE add_jobs SET drafts=%s WHERE episode_id=%s", (json_value(ep["drafts"]), did)
        )
    plan.update(
        staging_recall={"edit": ["X"], "zzz": ["X"]},
        recall_topics={r["id"]: r for r in cards.read_topics(space) if r["id"] == "A"},
    )
    calls = iter([[change(why="新原因")], [action("X")]])
    changes = prepare_merge(Hub(lambda ids: next(calls)), plan, store=cards)
    assert changes["merged_draft_ids"] == ["edit", "zzz"]
    monkeypatch.setattr(entry_hot, "reserved", lambda *args: {"experience:X"})
    receipt = commit(cards, changes)
    assert receipt["entries_failed"][0]["draft_ids"] == ["edit"]
    assert [s["action"] for s in stored(cards)["extra"]["sources"]] == ["confirm"]
    assert receipt.get("merged_draft_ids") == ["zzz"]
    retry = cards.load_episode(did)
    assert [d["draft_id"] for d in retry["drafts"] if d.get("committed")] == ["zzz"]


def test_formation_only_holds_the_episode_with_the_failed_edit():
    from unittest.mock import Mock

    from memos.project_dbs import sql
    from memos.project_memory.add_commit import _receipt_moved

    cur = Mock()
    changes = {
        "draft_entries": {
            did: {"kind": "experience", "entries": ["X"], "episode_id": did + "-ep"}
            for did in ["hold", "done"]
        },
        "topics": [{"topic": {"id": "A"}, "episode_ids": ["hold-ep", "done-ep"]}],
    }
    failures = [{"entry_ids": ["X"], "draft_ids": ["hold"]}]
    _receipt_moved(cur, changes, {"A": "A"}, 123, None, failures)
    cur.execute.assert_any_call(sql.RECEIPT_MOVED, (["A"], 123, ["done-ep"]))
    cur.execute.assert_any_call(sql.BIND_EPISODES, (["A"], ["done-ep"]))
    assert not any("hold-ep" in repr(call) for call in cur.execute.call_args_list)
