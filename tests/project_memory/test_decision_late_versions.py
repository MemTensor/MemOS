"""Run the late-version example through the actual Decision status validator."""

import json

from unittest.mock import Mock

import pytest

from memos.project_memory.decision_status import ARCHIVED, judge_batch
from tests.project_memory.test_decision_status import active, commit, db, event, prepare, stage


setup = db.setup


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("screened", [False, True])
def test_late_version_keeps_one_history_item_with_its_reason(partial, screened):
    latest = dict(event("d0", 3), content="Use 20 seconds. Retire 10 and 15 seconds.")
    earlier = [
        dict(event("d1", 2), content="Use 15 seconds."),
        dict(event("d2", 2), content="Approved due to queue delays."),
        dict(event("d3", 2), content="This version is signed and in effect."),
    ]

    def answer(scope, prompt, inputs):
        assert scope == "dec.status"
        assert "Late arrival example" in prompt
        example = prompt.split("Late arrival example", 1)[1]
        return json.JSONDecoder().raw_decode(example[example.index('{"actions":') :])[0]

    hub = Mock()
    hub.write.side_effect = answer
    result = judge_batch(
        hub,
        [latest],
        earlier,
        history_matches={r["id"]: [{"id": "d0"}] for r in earlier} if screened else None,
        retained={} if partial else None,
    )
    assert result["d1"]["status"] == ARCHIVED
    assert result["d1"]["target_id"] == "d0"
    assert "queue delays" in result["d1"]["reason"]
    assert all("reject" in result[key] for key in ("d2", "d3"))
    assert "d0" not in result


def test_chronological_confirmation_uses_ordinary_prompt():
    hub = Mock()
    hub.write.return_value = {"actions": [{"id": "d1", "action": "join", "target_id": "d0"}]}
    assert judge_batch(hub, [event("d0", 1)], [event("d1", 2)]) == {"d1": {"join": "d0"}}
    assert "Late arrival example" not in hub.write.call_args.args[1]


def test_same_member_versions_read_back_in_chat_order(setup, monkeypatch):
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", "false")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_STATUS_TOP_K", "0")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_PARTIAL", "false")
    store, _, _, _, space, _ = setup

    def archive(old, new):
        return [
            {
                "id": new,
                "action": "archived",
                "target_id": old[0]["id"],
                "write_type": "overwrite",
                "reason": "Replaced by the final limit.",
            }
        ]

    for day, text in [
        (3, "Set 20 seconds and retire 10 and 15."),
        (1, "Set 10 seconds."),
        (2, "Set 15 seconds due to queue delays."),
    ]:
        plan = stage(store, space, f"ep{day}", day, text)
        commit(store, prepare(store, plan, active if day == 3 else archive))
    with store.transaction(readonly=True) as cur:
        cur.execute(
            "SELECT id,status,parent_decision_id,content FROM project_entries "
            "WHERE space_id=%s ORDER BY chat_time",
            (space,),
        )
        first, second, latest = cur.fetchall()
    assert latest["status"] == 0
    assert "queue delays" in second["content"]
    for row in (first, second):
        assert row["status"] == ARCHIVED
        assert row["parent_decision_id"] == latest["id"]


@pytest.mark.parametrize("late", [False, True])
def test_correcting_an_inverted_overwrite_also_corrects_its_explanation(late):
    earlier = dict(event("first", 1), content="Set 10 seconds.")
    later = dict(event("second", 2), content="Replace 10 with 20 seconds due to queue delays.")
    hub = Mock()
    actions = [
        {
            "id": "second",
            "action": "archived",
            "target_id": "first",
            "reason": "The 10 second rule replaces 20.",
        },
    ]
    if late:
        actions.append(
            {
                "id": "first",
                "action": "active",
                "target_id": None,
                "reason": "10 replaces 20.",
                "write_type": "overwrite",
            }
        )
    else:
        actions[0]["write_type"] = "overwrite"
    hub.write.return_value = {"actions": actions}
    old, new = (later, earlier) if late else (earlier, later)
    changes = judge_batch(hub, [old], [new])
    assert changes["first"]["status"] == ARCHIVED
    assert changes["first"]["target_id"] == "second"
    assert changes["first"]["reason"] == later["content"]
    if not late:
        assert changes["second"]["reason"] == later["content"]
