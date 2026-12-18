"""One Episode can cover several deliverables without broadcasting each progress note."""

from copy import deepcopy

import pytest

from memos.project_memory.add_merge import attach_metadata, prepare_merge
from tests.project_memory.test_add_merge import plan_for
from tests.project_memory.test_add_metadata import Writer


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
    return {"summary": "优化功能", "description": "开发中。", "timeline_matches": list(matches)}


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
    assert "同一事件" in writer.prompts[0] and "timeline_matches" in writer.prompts[0]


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
