import json

from copy import deepcopy

import pytest

from memos.project_memory.add_limits import LIMITS
from memos.project_memory.extract.common import _bounded_input, _input_rows, _windows


def _size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


@pytest.mark.parametrize("extra", [0, 1])
def test_window_accounts_for_envelope_and_commas_at_exact_json_boundary(extra):
    messages = [
        {
            "message_id": str(i),
            "message_seq": i,
            "turn_id": str(i),
            "role": "user",
            "content": '中"\n',
        }
        for i in range(5)
    ]
    rows = _input_rows(messages, [])
    rows[-1]["content"] += "x" * (600 - _size([[], rows]) + extra)
    windows = _windows(rows, messages, 300)
    assert [len(w) for w in windows] == ([4, 1] if extra else [5])
    assert all(_size([[], w]) <= 600 for w in windows)


def test_short_tail_keeps_turns_intact_and_isolates_oversized_turn():
    messages = [
        {"message_id": str(i), "message_seq": i, "turn_id": t, "role": "user", "content": "x" * n}
        for i, (t, n) in enumerate([("a", 400), ("b", 400), ("c", 500), ("c", 300), ("d", 80)])
    ]
    rows = _input_rows(messages, [])
    windows = _windows(rows, messages, 300)
    assert windows == [rows[:1], rows[1:2], rows[2:4], rows[4:]]


def _turn(prefix, member_length):
    messages = [
        {
            "message_id": f"{prefix}{i}",
            "role": role,
            "content": "甲" * (n // 2 - 3) + "关键约束保留" + "乙" * (n // 2 - 3),
        }
        for i, (role, n) in enumerate(
            [("user", member_length), ("assistant", 250), ("tool", 1200), ("assistant", 420)]
        )
    ]
    messages[0]["attachments"] = [{"status": "done", "filename": "test.md", "text": "丙" * 600}]
    messages[1]["tool_calls"] = [{"function": {"name": "read"}}]
    return messages


def test_long_current_member_shares_half_a_window_with_short_prior_member():
    previous = _turn("P", 500)
    previous[1]["content"] = "甲" * 240
    previous[3]["content"] = "乙" * 340
    prior = _input_rows(previous, [])
    current = _input_rows(_turn("C", 18800), [])
    assert _size([prior, current]) == 24705
    assert _bounded_input(prior, current, 12000) == ["C0"]
    assert "关键约束保留" in prior[0]["content"]
    assert len(prior[2]["content"]) == 1200
    assert len(current[0]["content"]) == 11500


def test_extreme_member_is_capped_at_half_and_preserves_other_evidence():
    messages = _turn("C", 23000)
    current = _input_rows(messages, [])
    assert _size([[], current]) == 25751
    assert _bounded_input([], current, 12000) == ["C0"]
    assert current[1:] == _input_rows(messages, [])[1:]
    assert current[0]["attachments"][0]["text"] == "丙" * 600
    assert current[0]["content"].count("…[omitted]…") == 1
    assert len(current[0]["content"]) == 12000
    assert len(messages[0]["content"]) == 23000
    assert _bounded_input([], current, 12000) == []


@pytest.mark.parametrize("level", range(8))
def test_field_order_preserves_every_higher_priority_level(level):
    def context(prefix, member, agent):
        return [
            {
                "id": prefix + "m",
                "role": member,
                "content": "m" * 300,
                "attachments": [{"text": "x" * 300}],
            },
            {"id": prefix + "a", "role": agent, "content": "a" * 300},
            {"id": prefix + "t", "role": "tool", "content": "t" * 300},
        ]

    prior = context("p", "member", "agent")
    current = context("c", "user", "assistant")
    fields = [
        (prior[2], "content"),
        (prior[0]["attachments"][0], "text"),
        (current[2], "content"),
        (current[0]["attachments"][0], "text"),
        (prior[1], "content"),
        (current[1], "content"),
        (prior[0], "content"),
        (current[0], "content"),
    ]
    floors = [LIMITS.topic_summary] * 8
    excess = sum(300 - floor for floor in floors[:level]) + 50
    budget = (_size([prior, current]) - excess) // 2
    changed = _bounded_input(prior, current, budget)
    assert len(changed) == len(set(changed))
    lengths = [len(holder[key]) for holder, key in fields]
    assert lengths[:level] == floors[:level]
    assert 248 <= lengths[level] <= 250
    assert lengths[level + 1 :] == [300] * (7 - level)
    assert _size([prior, current]) <= budget * 2


@pytest.mark.parametrize("sizes", [(160, 600, 600), (600, 600, 160)])
def test_equally_long_tools_share_the_cut_and_short_tool_stays_intact(sizes):
    rows = [{"id": str(i), "role": "tool", "content": "t" * n} for i, n in enumerate(sizes)]
    budget = (_size([[], rows]) - 400) // 2
    _bounded_input([], rows, budget)
    kept = sorted(len(r["content"]) for r in rows)
    assert kept[0] == 160
    assert 398 <= kept[1] <= kept[2] <= 400


def test_json_escapes_count_toward_the_member_limit_and_clipping_preserves_edges():
    text = "头" + '"\n' * 5500 + "尾"
    rows = [
        {"id": "m", "role": "member", "content": text},
        {"id": "t", "role": "tool", "content": "x" * 3000},
    ]
    assert _bounded_input([], rows, 12000) == ["m"]
    assert 11996 <= _size(rows[0]["content"]) - 2 <= 12000
    assert rows[0]["content"].startswith("头") and rows[0]["content"].endswith("尾")


@pytest.mark.parametrize("steps", range(1, 7))
def test_deletion_follows_clipping_order_and_stops_as_soon_as_input_fits(steps):
    def context(prefix, member, agent):
        return [
            {
                "id": prefix + "m",
                "role": member,
                "speaker": "Lin",
                "content": "x" * 110,
                "attachments": [{"text": "x" * 80}],
            },
            {"id": prefix + "a", "role": agent, "content": "ok", "tools": ["read"], "paths": ["a"]},
            {"id": prefix + "t", "role": "tool", "content": "log"},
        ]

    prior = context("p", "member", "agent")
    current = context("c", "user", "assistant")
    expected = deepcopy([prior, current])
    previous, window = expected
    previous.pop()  # prior tool
    if steps >= 2:
        previous[0].pop("attachments")
    if steps >= 3:
        window.pop()  # current tool
    if steps >= 4:
        window[0].pop("attachments")
    if steps >= 5:
        previous.pop()  # prior agent
    if steps >= 6:
        window.pop()  # current agent
    budget = (_size(expected) + 1) // 2
    changed = _bounded_input(prior, current, budget)
    assert changed == ["pt", "pm", "ct", "cm", "pa", "ca"][:steps]
    assert [prior, current] == expected


def test_deletion_stops_with_members_even_over_budget_and_deduplicates_ids():
    prior = [{"id": "p", "role": "member", "content": "p" * 150}]
    member = {"id": "m", "role": "user", "content": "constraint", "speaker": "x" * 300}
    current = [
        dict(member),
        {"id": "t", "role": "tool", "content": "t" * 500},
        {"id": "a", "role": "assistant", "content": "a" * 500},
    ]
    expected_prior = deepcopy(prior)
    assert _bounded_input(prior, current, 128) == ["t", "a"]
    assert prior == expected_prior and current == [member]
    assert _size([prior, current]) > 256
    assert _bounded_input(prior, current, 128) == []


def test_only_remove_as_many_attachments_as_needed():
    row = {
        "id": "m",
        "role": "user",
        "content": "x" * 100,
        "attachments": [{"text": "a" * 100}, {"text": "b" * 100}],
    }
    assert _bounded_input([], [row], 150) == ["m"]
    assert row["attachments"] == [{"text": "b" * 100}]


def test_deletion_preserves_member_excerpts_and_speaker_across_episodes():
    prior = [{"id": "p", "role": "user", "speaker": "Lin", "content": "p" * 400}]
    current = [{"id": "c", "role": "member", "speaker": "Dan", "content": "c" * 400}]
    assert _bounded_input(prior, current, 128) == ["p", "c"]
    assert [(r["id"], r["speaker"]) for r in prior + current] == [("p", "Lin"), ("c", "Dan")]
    for row in prior + current:
        assert len(row["content"]) == LIMITS.topic_summary
        assert row["content"].count("…[omitted]…") == 1


def test_unmodified_escaped_field_at_raw_floor_is_not_reported_as_clipped():
    rows = [
        {"id": "a", "role": "assistant", "content": "\x01" * 95},
    ]
    prior = [{"id": "b", "role": "tool", "content": "y" * 150}]
    assert _bounded_input(prior, rows, 355) == ["b"]
    assert rows[0]["content"] == "\x01" * 95


def test_oversized_member_id_does_not_cost_the_request():
    member = {"id": "i" * 300, "role": "user", "content": "keep"}
    rows = [dict(member)]
    assert _bounded_input([], rows, 128) == []
    assert rows == [member]


def test_topic_summary_setting_controls_every_minimum_including_odd_lengths(monkeypatch):
    from dataclasses import replace

    from memos.project_memory.extract import common

    monkeypatch.setattr(common, "LIMITS", replace(LIMITS, topic_summary=121))
    current = [
        {"id": "m", "role": "user", "content": "成" * 600, "attachments": [{"text": "附" * 600}]},
        {"id": "a", "role": "assistant", "content": "助" * 600},
        {"id": "t", "role": "tool", "content": "工" * 600},
    ]
    budget = (_size([[], current]) - (600 - 121) * 4 + 1) // 2
    _bounded_input([], current, budget)
    assert len(current) == 3
    member, agent, tool = current
    assert (
        len(agent["content"])
        == len(tool["content"])
        == len(member["attachments"][0]["text"])
        == 121
    )
    assert 121 <= len(member["content"]) <= 122
    assert _size([[], current]) <= budget * 2


@pytest.mark.parametrize("extra", [0, 1, 4000])
def test_member_share_applies_only_when_the_whole_window_overflows(extra):
    current = [
        {"id": "first", "role": "user", "content": "甲" * 6000},
        {"id": "second", "role": "member", "content": "乙" * (6000 + extra)},
        {"id": "agent", "role": "agent", "content": "答" * 1000},
    ]
    current[2]["content"] += "答" * (24000 - _size([[], current]))
    assert _size([[], current]) == 24000
    assert _bounded_input([], current, 12000) == []
    assert len(current[1]["content"]) == 6000 + extra
    current[2]["content"] += "答"
    assert _bounded_input([], current, 12000) == (["second"] if extra else ["agent"])
    assert [len(r["content"]) for r in current[:2]] == [6000, 6000]
    assert _size([[], current]) <= 24000


def test_large_tool_can_use_the_reserved_space_beyond_half_a_window():
    current = [
        {"id": "member", "role": "user", "content": "要求"},
        {"id": "tool", "role": "tool", "content": "t" * 18000},
    ]
    assert _bounded_input([], current, 12000) == []


def test_minimum_wins_when_a_tiny_member_allowance_cannot_fit_the_floor():
    rows = [{"id": "m", "role": "member", "content": "甲" * 300}]
    assert _bounded_input([], rows, 128) == ["m"]
    assert len(rows[0]["content"]) == LIMITS.topic_summary
    assert _bounded_input([], rows, 128) == []


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_trim_inside_fence_before_markdown_and_prose_and_resolve_the_quote(fence):
    from memos.project_memory.add_evidence import resolve_quote

    before = f"请执行。\n{fence}python\n"
    after = f"\n{fence}\n\n必须保留这条约束。\n\n" + "| 证据 | 结果 |\n" * 40 + "不要发布。"
    text = before + "first\n" + "print(1)\n" * 160 + "last" + after
    message = {"message_id": "m", "role": "user", "content": text}
    current = _input_rows([message], [])
    assert _bounded_input([], current, 800) == ["m"]
    excerpt = current[0]["content"]
    assert excerpt.startswith(before + "first\n")
    assert excerpt.endswith("last" + after)
    assert excerpt.count("…[omitted]…") == 1
    assert _size(excerpt) - 2 <= 800
    _, ref = resolve_quote(message, excerpt, clipped=True)
    assert (ref["start"], ref["end"]) == (0, len(text))


@pytest.mark.parametrize(
    "block",
    ["| value | ok |\n" * 150, "> output\n" * 200, "- result\n" * 200, "## 日志\n" + "内容" * 1000],
    ids=["table", "quote", "list", "heading"],
)
def test_markdown_block_gives_way_before_surrounding_instructions(block):
    suffix = "\n\n保留中间决定。\n" + "说明" * 230 + "不要重试。"
    text = "看这里。\n\n" + block + suffix
    current = [{"id": "m", "role": "user", "content": text}]
    _bounded_input([], current, 900)
    assert current[0]["content"].endswith(suffix)
    assert _size(current[0]["content"]) - 2 <= 900


@pytest.mark.parametrize("separator", ["\n\n", "\n---\n", "。", "; "])
def test_member_cut_uses_nearby_paragraph_or_sentence_boundaries(separator):
    head, tail = "开始" * 90, "结束" * 90
    text = head + separator + "中" * 1000 + separator + tail
    current = [{"id": "m", "role": "user", "content": text}]
    _bounded_input([], current, 420)
    result = current[0]["content"]
    assert result.startswith(head) and result.endswith(tail)
    assert "中" not in result
    assert LIMITS.topic_summary <= len(result) <= 420


def test_second_member_cut_still_has_only_one_evidence_gap():
    text = "开头\n```txt\n" + "大" * 1500 + "\n```\n" + "尾" * 500
    current = [
        {"id": "m", "role": "user", "content": text},
        *[{"id": str(i), "role": "tool", "content": "t" * 150} for i in range(5)],
    ]
    _bounded_input([], current, 660)
    assert _size([[], current]) <= 1320
    assert current[0]["content"].count("…[omitted]…") == 1
    left, right = current[0]["content"].split(" …[omitted]… ")
    assert text.startswith(left) and text.endswith(right)
