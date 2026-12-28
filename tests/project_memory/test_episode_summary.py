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


@pytest.mark.parametrize("invalid", [None, "", "棋赛改为 99 局"])
def test_recovery_prefers_existing_summary_of_this_episode(invalid):
    source = "比赛采用循环赛制"
    stored = "棋赛采用循环赛。"
    writer = Writer(
        {
            "episode_summary": invalid,
            "drafts": [
                {"kind": "decision", "content": source, "message_id": "one", "quote": source}
            ],
        }
    )
    result = extract_episode(
        writer,
        {
            "id": "episode",
            "episode_summary": stored,
            "previous": {"episode_summary": "旧赛场在礼堂。"},
        },
        [row("one", "user", source)],
        entry_types=["decision"],
    )
    assert result["episode_summary"] == stored
    assert result["draft_notes"][-1]["fallback"] == "stored"
    assert len(writer.inputs("episode.summary")) == 3


def test_new_episode_uses_current_evidence_instead_of_previous_episode_or_bad_candidate():
    current = "本次座席采用环形布局"
    result, calls = summarize(
        "座席有 77 排", current, previous={"episode_summary": "海报选用绿色。"}
    )
    assert len(calls) == 3
    assert result["episode_summary"] == current
    assert result["draft_notes"][-1]["fallback"] == "quote"
    assert result["draft_notes"][-1]["reason"] == "summary_unwitnessed_tokens"


def test_last_good_window_survives_a_later_summary_failure_and_resume():
    body = "x" * 200
    messages = [row(f"m{i}", "user", body, turn_id=f"t{i}") for i in range(1, 6)]
    writer = Writer(
        {
            "episode_summary": "设置缓存",
            "carry": "待验证",
            "drafts": [
                {"kind": "decision", "content": "设置缓存", "message_id": "m1", "quote": body[:40]}
            ],
        },
        {"episode_summary": "缓存容量 55 GB", "carry": "discard", "drafts": []},
    )
    states = []
    episode = {"id": "episode", "previous": {"episode_summary": "旧项目"}}
    result = extract_episode(writer, episode, messages, input_budget=400, on_window=states.append)
    assert result["episode_summary"] == "设置缓存"
    assert result["carry"] == "待验证"
    assert result["draft_notes"][-1]["fallback"] == "running"
    resumed = Writer({})
    assert (
        extract_episode(resumed, episode, messages, input_budget=400, checkpoint=states[-1])
        == result
    )
    assert not resumed.calls
