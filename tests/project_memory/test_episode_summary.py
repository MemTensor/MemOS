"""Regression tests for summary-only evidence and recovery."""

import pytest

from memos.project_memory.add_evidence import unwitnessed_tokens
from memos.project_memory.add_extraction import extract_episode
from tests.project_memory.test_add_extraction import Writer, row


def summarize(candidate, source, *, previous=None):
    draft = {"kind": "decision", "content": source, "message_id": "one", "quote": source}
    writer = Writer({"episode_summary": candidate, "drafts": [draft]})
    result = extract_episode(
        writer,
        {"id": "episode", "previous": previous},
        [row("one", "user", source)],
        entry_types=["decision"],
    )
    return result, writer.inputs("episode.summary")


@pytest.mark.parametrize("marker", ["{}. ", "{}、", "{}) ", "（{}）", "{}．"])
@pytest.mark.parametrize("size", [7, 8])
def test_numbered_list_checks_each_fact_without_its_ordinal(marker, size):
    items = [
        "棋盘用木质",
        "棋子用黑白",
        "赛场在礼堂",
        "奖励为奖牌",
        "裁判穿蓝衣",
        "使用电子钟",
        "配备茶水",
        "赛制为循环赛",
    ][:size]
    candidate = "赛务安排：\n" + "\n".join(
        "  " + marker.format(i) + item for i, item in enumerate(items, 1)
    )
    result, calls = summarize(candidate, "，".join(items))
    assert len(calls) == 1
    assert result["episode_summary"] == "赛务安排：\n" + "\n".join(items)
    assert result["draft_notes"] == []
    assert "1" in unwitnessed_tokens(candidate, "，".join(items))


@pytest.mark.parametrize(
    ("claim", "missing"),
    [
        ("1. 棋盘用木质\n2. 单局 2 分钟", ["2"]),
        ("1、棋盘用木质\n2、缩短到 1.5 分钟", ["1.5"]),
        ("1.5 分钟\n2.5 分钟", ["1.5", "2.5"]),
        ("2026. 比赛开始\n2027. 比赛结束", ["2026", "2027"]),
        ("1. 棋盘用木质\n3. 赛场在礼堂", ["1", "3"]),
        ("单局 1. 棋盘用木质", ["1"]),
        ("1. 改用 PG17\n2. 改用 api/v1", ["PG17", "api/v1"]),
    ],
)
def test_unsupported_values_inside_or_outside_a_list_are_still_rejected(claim, missing):
    result, calls = summarize(claim, "棋盘用木质，赛场在礼堂")
    assert result["episode_summary"] != claim
    assert calls[-1]["validation_errors"]["summary"]["unwitnessed"] == missing
