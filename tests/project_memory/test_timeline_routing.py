"""One Episode can cover several deliverables without broadcasting each progress note."""

from copy import deepcopy

import pytest

from memos.project_memory.add_merge import attach_metadata, prepare_merge
from tests.project_memory import test_add_store, test_add_topics
from tests.project_memory.test_add_merge import plan_for
from tests.project_memory.test_add_metadata import Writer


add_store = test_add_store.add_store
space = test_add_topics.space


def _plan(*texts):
    plan = plan_for({"kind": "timeline", "content": texts[0]})
    first = plan["assignments"][0]
    ep = first["episodes"][0]
    template = ep["drafts"][0]
    ep["drafts"] = [
        {
            **template,
            "draft_id": f"d{i}",
            "content": text,
            "quote": text,
            "source_refs": [
                {"message_id": f"m{i}", "source_path": "/content", "start": 0, "end": len(text)}
            ],
        }
        for i, text in enumerate(texts, 1)
    ]
    first["topic"].update(id="search", topic_name="搜索")
    other = deepcopy(first)
    other["topic"].update(id="export", topic_name="导出")
    plan["assignments"].append(other)
    return plan


def _reply(*matches):
    return {
        "summary": "优化功能",
        "description": "当前做法：按模块开发。\n\n当前进展：开发中。",
        "timeline_matches": list(matches),
    }


def _notes(changes):
    return {
        edit["topic"]["id"]: [row["content"] for row in edit["topic"]["timeline"]]
        for edit in changes["topics"]
    }


def test_split_progress_per_draft_in_existing_overview_calls():
    plan = _plan("导出已上线", "搜索已暂停")
    before = deepcopy(plan)
    writer = Writer(
        _reply({"n": 1, "confidence": 0.1}, {"n": 2, "confidence": 0.95}),
        _reply({"n": 2, "confidence": 0.3}, {"n": 1, "confidence": 0.93}),
    )
    routed = attach_metadata(writer, plan)
    changes = prepare_merge(writer, routed)
    assert _notes(changes) == {"search": ["搜索已暂停"], "export": ["导出已上线"]}
    assert changes["linked_topic_ids"] == ["search", "export"]
    assert plan == before
    assert len(writer.inputs) == 2
    assert [r["content"] for r in writer.inputs[0]["pending_timeline"]] == [
        "导出已上线",
        "搜索已暂停",
    ]
    assert "same event" in writer.prompts[0] and "timeline_matches" in writer.prompts[0]


@pytest.mark.parametrize(
    ("score", "witness", "shared"),
    [
        (0.90, "搜索", True),
        (0.89, "搜索", False),
        (1.0, "其他", False),
        (True, "搜索", False),
        (1.1, "搜索", False),
        ("0.99", "搜索", False),
        (0.96, "导出", False),
        (0.92, "", False),
    ],
)
def test_shared_requires_strong_independent_evidence_for_every_topic(score, witness, shared):
    text = "导出和搜索联合验收通过"
    writer = Writer(
        _reply({"n": 1, "confidence": score, "joint_object": witness}),
        _reply({"n": 1, "confidence": 1.0, "joint_object": "导出"}),
    )
    plan = attach_metadata(writer, _plan(text))
    changes = prepare_merge(writer, plan)
    assert _notes(changes) == {"search": [text] if shared else [], "export": [text]}
    assert len(changes["draft_entries"]["d1"]["entries"]) == (2 if shared else 1)


def test_missing_scores_and_legacy_plan_keep_one_copy_and_never_guess_multiple():
    plan = _plan("导出已上线")
    writer = Writer(_reply(), _reply())
    for candidate in [plan, attach_metadata(writer, plan)]:
        assert _notes(prepare_merge(writer, candidate)) == {"search": [], "export": ["导出已上线"]}


def test_independent_topics_are_not_shared_just_because_both_scores_are_high():
    plan = _plan("报告验收通过")
    writer = Writer(_reply({"n": 1, "confidence": 0.91}), _reply({"n": 1, "confidence": 0.95}))
    routed = attach_metadata(writer, plan)
    assert _notes(prepare_merge(writer, routed)) == {"search": [], "export": ["报告验收通过"]}
    routed["assignments"][0]["topic"]["topic_summary"] = "另一次并发提交"
    writer.answers.append(_reply({"n": 1, "confidence": 1.0}))
    refreshed = attach_metadata(writer, routed)
    assert "pending_timeline" not in writer.inputs[-1]
    assert writer.inputs[-1]["evidence"]["drafts"] == []
    assert _notes(prepare_merge(writer, refreshed)) == {"search": [], "export": ["报告验收通过"]}


def test_neighbor_in_same_quote_cannot_share_a_different_progress_note():
    plan = _plan("导出已上线")
    for assignment in plan["assignments"]:
        assignment["episodes"][0]["drafts"][0]["quote"] = "导出已上线，搜索已暂停。"
    writer = Writer(
        _reply({"n": 1, "confidence": 0.99, "joint_object": "搜索"}),
        _reply({"n": 1, "confidence": 0.95, "joint_object": "导出"}),
    )
    assert _notes(prepare_merge(writer, attach_metadata(writer, plan))) == {
        "search": [],
        "export": ["导出已上线"],
    }


def test_duplicated_local_index_cannot_authorize_a_second_topic():
    text = "导出和搜索联合验收通过"
    match = {"n": 1, "confidence": 0.92, "joint_object": "搜索"}
    writer = Writer(
        _reply(match, match, dict(match, n=2)),
        _reply({"n": 1, "confidence": 0.91, "joint_object": "导出"}),
    )
    assert _notes(prepare_merge(writer, attach_metadata(writer, _plan(text)))) == {
        "search": [],
        "export": [text],
    }


@pytest.mark.parametrize("joint", [False, True])
@pytest.mark.parametrize("queued", [False, True, "invalid_summary", "summary_outage"])
def test_postgres_replays_only_the_planned_timeline_destinations(
    add_store, project_db, space, joint, queued
):
    from memos.project_memory.add_acceptance import AddAcceptance
    from tests.project_memory.helpers import drain
    from tests.project_memory.test_add_entries import (
        _all_steps,
        _lane_hub,
        _restart_after_publications,
    )
    from tests.project_memory.test_add_topics import _add

    with add_store.transaction() as cur:
        for tid in ("search", "export"):
            cur.execute(
                """INSERT INTO topics(id,space_id,topic_name,topic_summary,topic_description,
                first_chat_time,last_chat_time) VALUES (%s,%s,%s,'connection pool sizing','',now(),now())""",
                (tid, space, tid),
            )

    hub = _lane_hub()
    base = hub.write.side_effect
    calls = []
    offline = queued == "summary_outage"

    def write(scope, prompt, inputs):
        calls.append(scope)
        if scope == "episode.assign":
            item = base(scope, prompt, inputs)["attachments"][0]
            return {"attachments": [dict(item, topic_id=t["id"]) for t in inputs["candidates"]]}
        if scope == "episode.metadata":
            if inputs["field"] == "topic_summary":
                if offline and inputs["name"] == "export":
                    from memos.project_memory.judge import ModelRequestError

                    raise ModelRequestError("offline")
                if queued == "invalid_summary" and inputs["name"] == "search":
                    return {}
            reply = _reply(
                {
                    "n": 1,
                    "confidence": 0.98 if joint or inputs["name"] == "export" else 0.12,
                    "joint_object": inputs["name"] if joint else "",
                }
            )
            reply["entry_matches"] = [
                {"n": 1, "confidence": 0.97 if inputs["name"] == "export" else 0.1}
            ]
            return reply
        return base(scope, prompt, inputs)

    hub.write.side_effect = write
    text = (
        "The joint export and search release passed acceptance."
        if joint
        else "The export release passed acceptance."
    )
    acceptance = AddAcceptance(add_store, db=project_db)
    eid = _add(acceptance, "t1", text)
    steps = _all_steps(project_db, add_store, hub)
    drain(project_db, steps[:3])
    stored = add_store.load_episode(eid)
    assert stored["stage"] == 4
    assert set(stored["topic_ids"]) == {"search", "export"}
    assert "episode.metadata" not in calls
    (did,) = (d["draft_id"] for d in stored["drafts"] if d["kind"] == "timeline")
    # No valid search score permits a second copy, even for joint evidence.
    targets = {"search", "export"} if joint and queued != "invalid_summary" else {"export"}
    if offline:
        from datetime import timedelta

        from memos.project_memory.add_queue import Worker
        from tests.project_memory.test_s4_claim import _take

        Worker(project_db, steps[-1], 1, timedelta(seconds=90)).run_job(_take(project_db))
        partial = add_store.load_episode(eid)
        assert partial["stage"] == 4 and not partial["receipt_topic_ids"]
        assert set(partial["topic_plan"]["route_scores"]) == {"search"}
        assert did in partial["topic_plan"]["pending_routes"]
        assert not partial["topic_plan"].get("timeline_routes")
        with add_store.transaction() as cur:
            cur.execute("UPDATE add_jobs SET next_retry_time=NULL WHERE episode_id=%s", (eid,))
        offline = False
    if queued is True:
        from tests.project_memory.test_decision_status import stage
        from tests.project_memory.test_s4_ready import _release, _save

        stage(add_store, space, "previous", 1, "earlier")
        _save(
            add_store,
            "previous",
            {},
            {
                "attachment": {"owner": "previous"},
                "s4_started_at": 1,
                "assignments": [{"topic": {"id": "export"}, "episodes": []}],
            },
        )
        with add_store.transaction() as cur:
            cur.execute("""UPDATE add_jobs SET lease_token='active',lease_until=now()+interval '5 minutes'
                           WHERE episode_id='previous'""")
        assert drain(project_db, steps[3:]) == 1
        partial = add_store.load_episode(eid)
        assert partial["stage"] == 4 and calls.count("episode.metadata") == 2
        assert partial["organize_result"]["retry"]["reason"] == "OVERVIEW_QUEUE_WAIT"
        assert set(partial["topic_plan"]["route_scores"]) == {"search"}
        assert did in partial["topic_plan"]["pending_routes"]
        assert not any(
            d.get("committed")
            for a in partial["topic_plan"]["assignments"]
            for ep in a["episodes"]
            for d in ep["drafts"]
        )
        _release(add_store, "previous")
    plan = _restart_after_publications(add_store, project_db, hub)["topic_plan"]
    assert calls.count("episode.assign") == 1 and calls.count("episode.metadata") == (
        6 if queued == "summary_outage" else 5 if queued == "invalid_summary" else 4
    )
    status = acceptance.status("t1", "member")
    assert status["status"] == "completed"
    assert set(status["memory_views"]["project"]["memory_ids"]) == {"search", "export"}
    with add_store.transaction(readonly=True) as cur:
        cur.execute("SELECT topic_ids,content FROM project_entries WHERE entry_type='timeline'")
        rows = cur.fetchall()
        assert len(rows) == len(targets)
        assert {tuple(row["topic_ids"]) for row in rows} == {(tid,) for tid in targets}
        assert all(row["content"] == text for row in rows)
        cur.execute("SELECT topic_ids FROM project_entries WHERE entry_type='experience'")
        # The Timeline's shared score cannot authorize the experience in the same Episode.
        assert cur.fetchone()["topic_ids"] == ["export"]
    assert set(plan["timeline_routes"][did]) == targets
    assert {
        g["topic_id"] for g in plan["groups"] if any(d["draft_id"] == did for d in g["drafts"])
    } == targets


def test_weak_route_uses_direct_evidence_then_stable_id_and_flags_ties():
    for reverse in (False, True):
        for quote, message, target in [
            ("搜索已部署", "", "search"),
            ("已完成", "搜索上线", "search"),
            ("已完成", "", "export"),
        ]:
            plan = _plan("Completed a release")
            if reverse:
                plan["assignments"].reverse()
            for group in plan["assignments"]:
                group["episodes"][0]["drafts"][0].update(quote=quote, message_text=message)
            routed = attach_metadata(Writer(_reply(), _reply()), plan)
            assert routed["timeline_routes"]["d1"] == [target]
            assert ("LOW_CONFIDENCE_ROUTE:d1" in routed["warnings"]) == (target == "export")
