"""Multi-Topic Episodes must not broadcast individual decisions or experience cards."""

from copy import deepcopy

import pytest

from memos.project_memory.add_merge import attach_metadata
from tests.project_memory import test_add_store, test_add_topics
from tests.project_memory.test_add_metadata import Writer
from tests.project_memory.test_timeline_routing import _plan


add_store = test_add_store.add_store
space = test_add_topics.space


def _mixed():
    plan = _plan("导出已上线", "搜索只允许中文", "超时后改用分批读取")
    for group in plan["assignments"]:
        _, rule, lesson = group["episodes"][0]["drafts"]
        rule.update(kind="decision")
        lesson.update(
            kind="experience",
            quote="导出超时后改用分批读取",
            card={
                "task": "导出订单",
                "problem": "超时",
                "apply_steps": "分批读取",
                "apply_conditions": "大批量",
            },
        )
    return plan


def _reply(*matches):
    return {
        "summary": "优化服务",
        "description": "当前做法：按模块开发。\n\n当前进展：正在开发。",
        "entry_matches": list(matches),
    }


def match(n, score, obj=""):
    return {"n": n, "confidence": score, "joint_object": obj}


def test_route_before_decision_and_experience_merge():
    plan = _mixed()
    snapshot = deepcopy(plan)
    writer = Writer(
        dict(_reply(match(2, 0.1), match(1, 0.95)), timeline_matches=[match(1, 0.2)]),
        dict(_reply(match(1, 0.2), match(2, 0.97)), timeline_matches=[match(1, 0.9)]),
    )
    routed = attach_metadata(writer, plan)
    from tests.project_memory.helpers import plan_new_entries

    changes = plan_new_entries(routed)
    search, export = [edit["append"] for edit in changes["topics"]]
    (decision,) = changes["decision_batch"]["rows"].values()
    assert decision["topic_ids"] == ["search"]
    assert not search["experiences"] and export["experiences"][0]["topic_ids"] == ["export"]
    assert not search["timeline"] and len(export["timeline"]) == 1
    assert plan == snapshot and len(writer.inputs) == 2
    assert routed["entry_routes"] == {"d2": ["search"], "d3": ["export"]}
    assert routed["timeline_routes"] == {"d1": ["export"]}
    assert [r["kind"] for r in writer.inputs[0]["pending_entries"]] == ["decision", "experience"]
    assert "导出订单" in str(writer.inputs[0]["pending_entries"][1])
    assert "applicability" in writer.prompts[0] and "same rule" in writer.prompts[0]
    assert changes["linked_topic_ids"] == ["search", "export"]


@pytest.mark.parametrize("kind", ["decision", "experience"])
@pytest.mark.parametrize(
    ("score", "obj", "shared"),
    [
        (0.90, "搜索", True),
        (0.89, "搜索", False),
        (0.99, "", False),
        (1.0, "导出", False),
        (True, "搜索", False),
        ("high", "搜索", False),
    ],
)
def test_joint_entries_need_two_independent_direct_witnesses(kind, score, obj, shared):
    plan = _plan("导出与搜索统一按租户隔离")
    for group in plan["assignments"]:
        group["episodes"][0]["drafts"][0]["kind"] = kind
    writer = Writer(_reply(match(1, score, obj)), _reply(match(1, 1.0, "导出")))
    routed = attach_metadata(writer, plan)
    assert set(routed["entry_routes"]["d1"]) == ({"search", "export"} if shared else {"export"})
    assert len(writer.inputs) == 2 and "pending_timeline" not in writer.inputs[0]


def test_conservative_fallback_uses_card_scope_and_stays_frozen():
    plan = _mixed()
    writer = Writer(_reply(), _reply())
    routed = attach_metadata(writer, plan)
    assert routed["entry_routes"] == {"d2": ["search"], "d3": ["export"]}
    routed["assignments"][0]["topic"]["topic_summary"] = "导出订单"
    writer.answers.append(_reply(match(1, 1.0)))
    refreshed = attach_metadata(writer, routed)
    assert "pending_entries" not in writer.inputs[-1]
    assert writer.inputs[-1]["evidence"]["drafts"] == ["搜索只允许中文"]
    assert refreshed["entry_routes"] == routed["entry_routes"]


def test_disabled_kinds_do_not_get_scored(monkeypatch):
    from memos.project_memory import config

    monkeypatch.setattr(config, "ENTRY_TYPES", frozenset({"decision"}))
    writer = Writer(_reply(match(1, 0.9)), _reply(match(1, 0.1)))
    out = attach_metadata(writer, _mixed())
    assert out["entry_routes"] == {"d2": ["search"]}
    assert [r["kind"] for r in writer.inputs[0]["pending_entries"]] == ["decision"]
    assert "pending_timeline" not in writer.inputs[0]


@pytest.mark.parametrize("experience_mode", ["all", "recall"])
@pytest.mark.parametrize("joint", [False, True])
def test_postgres_entry_membership_after_worker_restart(
    add_store, project_db, space, monkeypatch, experience_mode, joint
):
    from memos.project_memory import add_attachment
    from memos.project_memory.add_acceptance import AddAcceptance
    from tests.project_memory.helpers import drain, extract_reply
    from tests.project_memory.test_add_entries import _all_steps, _lane_hub
    from tests.project_memory.test_decision_status import change

    monkeypatch.setenv("PROJECT_MEMORY_EXPERIENCE_TOPIC_MODE", experience_mode)
    both = {"export", "search"}
    with add_store.transaction() as cur:
        for tid in sorted(both):
            cur.execute(
                """INSERT INTO topics(id,space_id,topic_name,topic_summary,topic_description,
                first_chat_time,last_chat_time) VALUES (%s,%s,%s,'connection pool sizing','',now(),now())""",
                (tid, space, tid),
            )

    hub = _lane_hub()
    base = hub.write.side_effect
    calls = []
    rule = "Disable plaintext in search and export." if joint else "Disable plaintext in search."
    lesson = "Batch reads fixed export and search." if joint else "Batch reads fixed export."

    def write(scope, prompt, inputs):
        calls.append(scope)
        if scope.startswith("episode.extract."):
            mid = inputs["episode"][0]["id"]
            result = inputs["episode"][-1]["id"]
            return extract_reply(
                scope,
                {
                    "drafts": [
                        {"kind": "decision", "message_id": mid, "quote": rule, "content": rule},
                        {
                            "admission_basis": (
                                f"type:feedback｜feedback_id:{mid}｜action_id:{result}｜"
                                f"success_id:{result}｜reason:Batch reads fixed the timeout"
                            ),
                            "kind": "experience",
                            "message_id": result,
                            "quote": lesson,
                            "content": lesson,
                            "card": {
                                "task": "pool",
                                "problem": "timeout",
                                "apply_steps": lesson,
                                "validation": lesson,
                                "signal": "test",
                                "status": "verified",
                            },
                        },
                    ]
                },
            )
        if scope == "episode.assign":
            item = base(scope, prompt, inputs)["attachments"][0]
            return {"attachments": [dict(item, topic_id=t["id"]) for t in inputs["candidates"]]}
        if scope == "episode.metadata":
            name = inputs["name"]
            return _reply(
                *(
                    match(
                        row["n"],
                        0.97 if joint or name in row["content"] else 0.1,
                        name if joint else "",
                    )
                    for row in inputs.get("pending_entries", [])
                )
            )
        if scope == "dec.status":
            return {"actions": [change(row["id"], "active") for row in inputs["new_decisions"]]}
        return base(scope, prompt, inputs)

    hub.write.side_effect = write
    acceptance = AddAcceptance(add_store, db=project_db)
    eid = test_add_topics._add(
        acceptance,
        "t1",
        f"{rule} Single reads time out. Use batches.",
        reply=f"Tests passed. {lesson}",
    )
    drain(project_db, _all_steps(project_db, add_store, hub)[:3])
    stored = add_store.load_episode(eid)
    assert stored["stage"] == 4 and set(stored["topic_ids"]) == both
    assert not calls.count("episode.metadata")
    assert not stored["topic_plan"].get("entry_routes")
    assert all(len(g["drafts"]) == 2 for g in stored["topic_plan"]["groups"])
    original = add_attachment.recall_entries
    scopes = {}

    def recall(cur, **kwargs):
        scopes[kwargs["draft"]["kind"]] = set(kwargs["topic_ids"])
        return original(cur, **kwargs)

    monkeypatch.setattr(add_attachment, "recall_entries", recall)
    from tests.project_memory.test_add_entries import _restart_after_publications

    stored = _restart_after_publications(add_store, project_db, hub)
    assert acceptance.status("t1", "member")["status"] == "completed"
    assert calls.count("episode.assign") == 1 and calls.count("episode.metadata") == 2
    with add_store.transaction(readonly=True) as cur:
        cur.execute("SELECT entry_type,topic_ids FROM project_entries")
        rows = cur.fetchall()
    expected = {
        "decision": both if joint else {"search"},
        "experience": both if joint else {"export"},
    }
    actual = {}
    for row in rows:
        actual.setdefault(row["entry_type"], set()).update(row["topic_ids"])
    assert actual == expected
    assert len(rows) == 2
    assert scopes["experience"] == expected["experience"]
    assert not scopes.get("decision")
    assert {
        d["kind"]: set(stored["topic_plan"]["entry_routes"][d["draft_id"]])
        for d in stored["drafts"]
    } == expected


@pytest.mark.parametrize("kind", ["decision", "experience"])
def test_shared_generic_noun_does_not_link_an_independent_clause(kind):
    plan = _plan("导出服务改用分批读取")
    for group in plan["assignments"]:
        group["topic"]["topic_name"] += "服务"
        group["episodes"][0]["drafts"][0].update(
            kind=kind, quote="导出服务改用分批读取，搜索服务保持原样"
        )
    writer = Writer(_reply(match(1, 0.99, "搜索服务")), _reply(match(1, 0.95, "导出服务")))
    assert attach_metadata(writer, plan)["entry_routes"] == {"d1": ["export"]}
