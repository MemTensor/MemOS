"""Exercise late versions independently of the examples used by the model."""

from unittest.mock import Mock

import pytest

from memos.project_memory.decision_status import ARCHIVED, judge_batch
from tests.project_memory.test_decision_status import active, commit, db, event, prepare, stage


setup = db.setup


@pytest.mark.parametrize("partial", [False, True])
def test_late_version_preserves_the_supplied_explanation(partial):
    later = dict(event("latest", 3), content="Set 30. Retire the earlier limit of 25.")
    earlier = dict(event("prior", 2), content="Set 25 because of queue delays.")
    hub = Mock()
    reason = "This earlier version was replaced at review."
    response = {
        "actions": [
            {
                "id": "prior",
                "action": "archived",
                "target_id": "latest",
                "write_type": "overwrite",
                "reason": reason,
            }
        ]
    }
    if partial:
        response["partial_replacements"] = []
    hub.write.return_value = response
    result = judge_batch(hub, [later], [earlier], retained={} if partial else None)
    assert result["prior"]["status"] == ARCHIVED
    assert result["prior"]["target_id"] == "latest"
    assert result["prior"]["reason"] == reason
    assert "latest" not in result


def test_chronological_confirmation_uses_ordinary_prompt():
    hub = Mock()
    hub.write.return_value = {"actions": [{"id": "d1", "action": "join", "target_id": "d0"}]}
    assert judge_batch(hub, [event("d0", 1)], [event("d1", 2)]) == {"d1": {"join": "d0"}}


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
    assert changes["first"]["reason"]
    assert changes["first"]["reason"] not in {
        later["content"],
        "The 10 second rule replaces 20.",
        "10 replaces 20.",
    }
    if not late:
        assert changes["second"]["reason"]
        assert changes["second"]["reason"] != later["content"]
        assert changes["second"]["reason"] != "The 10 second rule replaces 20."


def test_approval_and_scope_are_evidence_when_signature_sets_effective_date():
    from memos.project_memory.add_extraction import extract_episode
    from tests.project_memory.test_add_extraction import Writer, row

    texts = [
        "Limit exports to 40 rows.",
        "Approved because of queue delays.",
        "This takes effect today.",
    ]
    messages = [row(f"m{i}", "user", text, message_seq=i) for i, text in enumerate(texts, 1)]
    rule = {
        "subject": "Export limit",
        "content": "The 40-row limit takes effect today because of queue delays.",
        "quote": texts[-1],
        "context": [{"message_id": f"m{i}", "quote": text} for i, text in enumerate(texts[:2], 1)],
    }
    group = {"kind": "decision", "message_id": "m3", "rules": [rule]}
    result = extract_episode(
        Writer({"episode_summary": "Export limits", "drafts": [group]}),
        {"id": "ep"},
        messages,
        entry_types={"decision"},
    )
    (draft,) = result["drafts"]
    assert draft["content"] == rule["content"]
    assert draft["quote"] == texts[-1]
    assert {s["quote"] for s in draft["supporting_sources"]} == set(texts[:2])
