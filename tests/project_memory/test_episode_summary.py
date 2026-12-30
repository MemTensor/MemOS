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


def test_new_episode_omits_summary_when_all_attempts_fail():
    current = "本次座席采用环形布局"
    result, calls = summarize(
        "座席有 77 排", current, previous={"episode_summary": "海报选用绿色。"}
    )
    assert len(calls) == 3
    assert result["episode_summary"] == ""
    assert [draft["quote"] for draft in result["drafts"]] == [current]
    assert result["draft_notes"][-1]["fallback"] == "missing"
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


def test_switched_work_cannot_borrow_history_or_its_numbers_for_summary():
    current = "北馆负责举办棋赛"
    prior = row("p", "user", "剧场可容纳 99 人")
    writer = Writer(
        {
            "episode_summary": "北馆举办 99 人棋赛",
            "drafts": [
                {"kind": "decision", "message_id": "one", "content": current, "quote": current}
            ],
        },
        {"episode_summary": "棋赛将在北馆举行。"},
    )
    result = extract_episode(
        writer,
        {
            "id": "episode",
            "boundary": {"continues_previous": False},
            "previous": {"episode_summary": "剧场可容纳 99 人"},
        },
        [row("one", "user", current)],
        [prior],
        entry_types=["decision"],
    )
    assert result["episode_summary"] == "棋赛将在北馆举行。"
    first, repair = writer.inputs("episode.summary")
    assert "剧场" not in str(first) + str(repair)
    assert repair["validation_errors"]["summary"]["unwitnessed"] == ["99"]
    assert writer.inputs("episode.extract.decision")[0]["prior"][0]["id"] == "p"


@pytest.mark.parametrize("suffix", ["", "，观众席采用三面环绕。"])
def test_copy_of_previous_summary_is_repaired_even_when_it_appends_one_fact(suffix):
    old = "剧团海报采用靛蓝，主道具选木船，排练地点在西楼礼堂，演出服采用亚麻布。"
    current = "请记下剧场的观众席采用三面环绕"
    fresh = "剧场观众席布局确定为三面环绕。"
    writer = Writer(
        {
            "episode_summary": old.rstrip("。") + suffix,
            "drafts": [
                {"kind": "decision", "message_id": "one", "content": current, "quote": current}
            ],
        },
        {"episode_summary": fresh},
    )
    result = extract_episode(
        writer,
        {"id": "episode", "previous": {"episode_summary": old}},
        [row("one", "user", current)],
        [row("p", "user", old)],
        entry_types=["decision"],
    )
    assert result["episode_summary"] == fresh
    first, repair = writer.inputs("episode.summary")
    assert "previous_summary" not in first
    assert "reference_only" in first and "prior" not in first
    assert repair["validation_errors"]["summary"]["reason"] == "summary_copied_previous"
    assert "reference_only" not in repair


def test_adoption_keeps_prior_evidence_and_validates_the_referenced_value():
    old = "重试次数有两个方案。"
    source = "采用第二个方案"
    choice = "重试上限确定为 5 次。"
    writer = Writer(
        {
            "episode_summary": choice,
            "drafts": [
                {"kind": "decision", "message_id": "one", "content": source, "quote": source}
            ],
        }
    )
    prior = row("p", "assistant", "第一种是 3 次，第二种是 5 次。")
    result = extract_episode(
        writer,
        {
            "id": "ep",
            "previous": {"episode_summary": old},
            "boundary": {"continues_previous": True},
        },
        [row("one", "user", source)],
        [prior],
        entry_types=["decision"],
    )
    (inputs,) = writer.inputs("episode.summary")
    assert inputs["reference_only"]["messages"][0]["content"] == prior["content"]
    assert old not in str(inputs)
    assert result["episode_summary"] == choice


def test_batch_summary_instructions_follow_data_on_initial_and_repair_calls():
    messages = [
        row(f"m{i}", "user", text, turn_id=f"turn{i}")
        for i, text in enumerate(["场地选北馆", "棋盘用榉木", "饮品选茶水", "裁判着蓝衣"])
    ]
    writer = Writer(
        {"episode_summary": "棋赛有 99 人", "drafts": []}, {"episode_summary": "棋赛在北馆举行。"}
    )
    extract_episode(writer, {"id": "batch"}, messages, entry_types=["decision"])
    initial, repair = writer.inputs("episode.summary")
    for payload in [initial, repair]:
        assert "most important one or two concrete choices" in payload["briefing"]
        assert list(payload).index("briefing") > list(payload).index("episode")
    assert "briefing" not in writer.inputs("episode.extract.decision")[0]


@pytest.mark.parametrize("in_attachment", [False, True])
def test_source_list_numbers_cannot_witness_invented_business_values(in_attachment):
    source = "1. 棋盘用木质\n2. 会场在礼堂"
    if in_attachment:
        from tests.project_memory.test_add_extraction import _with_attachment

        message = _with_attachment(source)
    else:
        message = row("ask", "user", source)
    writer = Writer(
        {"episode_summary": "1. 棋盘用木质\n2. 单局 2 分钟", "drafts": []},
        {"episode_summary": "使用木质棋盘。"},
    )
    extract_episode(writer, {"id": "episode"}, [message], entry_types=["timeline"])
    _, repair = writer.inputs("episode.summary")
    assert repair["validation_errors"]["summary"]["unwitnessed"] == ["2"]


def test_verified_attachment_excerpt_stays_in_the_draft_after_summary_failure():
    from tests.project_memory.test_add_extraction import _with_attachment

    quote = "接口超时统一为 30 秒。"
    writer = Writer(
        {
            "episode_summary": "接口超时统一为 90 秒。",
            "drafts": [
                {
                    "kind": "timeline",
                    "content": quote,
                    "message_id": "ask",
                    "quote": quote,
                    "source_path": "/attachments/0/text",
                }
            ],
        }
    )
    result = extract_episode(
        writer, {"id": "ep"}, [_with_attachment("# 规范\n" + quote)], entry_types=["timeline"]
    )
    assert len(writer.inputs("episode.summary")) == 3
    assert result["episode_summary"] == ""
    assert [draft["quote"] for draft in result["drafts"]] == [quote]
    assert result["draft_notes"][-1]["fallback"] == "missing"


def test_repeated_empty_summary_does_not_publish_a_reformatted_source():
    result, calls = summarize("", "请改用 /Users/sample/project/config.yaml")
    assert len(calls) == 3
    assert result["episode_summary"] == ""
    assert result["draft_notes"][-1]["reason"] == "summary_empty"


@pytest.mark.parametrize(
    ("old", "source", "candidate"),
    [
        (
            "项目导出服务正式环境下单次允许下载的文件数量上限为 15。",
            "改为 150",
            "项目导出服务正式环境下单次允许下载的文件数量上限为 150。",
        ),
        (
            "项目导出服务正式环境下单文件大小上限（单位为兆）定为 15。",
            "改为 15.5",
            "项目导出服务正式环境下单文件大小上限（单位为兆）定为 15.5。",
        ),
        ("重试上限为 5 次。", "继续采用原方案", "重试上限为 5 次。"),
        (
            "网关在检测到出口连接异常之后，重试间隔统一调整为 1.5 秒。",
            "改为 15 秒",
            "网关在检测到出口连接异常之后，重试间隔统一调整为 15 秒。",
        ),
    ],
)
def test_reconfirmation_and_new_numeric_values_are_not_history_copies(old, source, candidate):
    writer = Writer(
        {
            "episode_summary": candidate,
            "drafts": [
                {"kind": "timeline", "content": source, "message_id": "one", "quote": source},
            ],
        }
    )
    result = extract_episode(
        writer,
        {"id": "ep", "previous": {"episode_summary": old}},
        [row("one", "user", source)],
        [row("p", "assistant", old)],
        entry_types=["timeline"],
    )
    assert len(writer.inputs("episode.summary")) == 1
    assert result["episode_summary"] == candidate


def test_switched_history_cannot_consume_the_summary_window():
    current = "a" * 1500 + "本段关键更新" + "b" * 1500
    previous = [row(f"p{i}", "user", "h" * 3000, turn_id=f"t{i}") for i in range(8)]
    writer = Writer({"episode_summary": "本段关键更新", "drafts": []})
    extract_episode(
        writer,
        {
            "id": "e",
            "previous": {"episode_summary": "另一项工作"},
            "boundary": {"continues_previous": False},
        },
        [row("one", "user", current)],
        previous,
        entry_types=["experience"],
    )
    (inputs,) = writer.inputs("episode.summary")
    assert inputs["episode"][0]["content"] == current
    assert "reference_only" not in inputs
    assert writer.inputs("episode.extract.experience")[0]["prior"]
