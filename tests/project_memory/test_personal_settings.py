"""Verify source attribution after extraction. The writer supplies fixed candidate drafts."""

import pytest

from memos.project_memory.add_extraction import extract_episode
from tests.project_memory.test_add_extraction import Writer, row


@pytest.mark.parametrize(
    ("kind", "report"),
    [
        ("decision", "团队评审通过生产回调等待上限为60秒。"),
        ("decision", "团队统一采用联调脚本默认等待25秒的设置。"),
        ("timeline", "本地联调发现回调丢单，已阻塞生产上线。"),
    ],
)
def test_shared_outcome_keeps_its_own_evidence_alongside_personal_settings(kind, report):
    local = "我的个人调试脚本等待25秒。"
    message = row("m", "user", local + report)
    candidate = {"kind": kind, "message_id": "m", "content": report, "quote": report}
    result = extract_episode(
        Writer({"episode_summary": local + report, "drafts": [candidate]}),
        {"id": "ep"},
        [message],
        entry_types={"decision", "timeline"},
    )
    (draft,) = result["drafts"]
    (ref,) = draft["source_refs"]
    assert ref["start"] == len(local)
    assert message["content"][ref["start"] : ref["end"]] == draft["quote"] == report
    assert result["episode_summary"] == local + report
