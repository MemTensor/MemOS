import pytest

from memos.project_memory.add_boundary import (
    CloseRules,
    continuation_questions,
    judge_continuation,
    judge_switch,
    parse_continuation,
    parse_switch,
    switch_questions,
    unjudged,
)
from memos.project_memory.judge import Answer, ModelError


class Judge:
    def __init__(self, values):
        self.values = values
        self.calls = []

    def judge(self, scope, state, questions):
        self.calls.append((scope, state, questions))
        if isinstance(self.values, Exception):
            raise self.values
        return {q: Answer(q, self.values.get(q, "unsure")) for q in questions}


TURNS = [
    {"member": "帮我把导出接口的失败重试改成 3 次", "agent": "已改为 3 次"},
    {"member": "重试间隔也加上指数退避", "agent": "已加上"},
    {"member": "另外看下税务规则里的起征点怎么算", "agent": "起征点为 5000"},
]
PREVIOUS_TURN = {"member": "先看下导出接口的重试", "agent": "看过了"}
PREVIOUS = {"episode_summary": "导出接口重试", "topic_name": "导出重试"}


# ── work switch, judged per Turn at Add time ───────────────────────────────


def test_one_question_per_new_turn():
    questions = switch_questions(TURNS, PREVIOUS_TURN)
    assert list(questions) == ["t0", "t1", "t2"]
    assert all(spec["type"] == "noul" for spec in questions.values())
    assert "`rule`" in questions["t0"]["instructions"]


def test_a_lone_turn_with_nothing_before_it_needs_no_call():
    judge = Judge({})
    assert judge_switch(judge, TURNS[:1], None).starts == ()
    assert judge.calls == []


def test_a_turn_answered_yes_starts_another_work():
    judge = Judge({"t0": "no", "t1": "no", "t2": "yes"})
    switch = judge_switch(judge, TURNS, PREVIOUS_TURN)
    scope, state, _ = judge.calls[0]
    assert scope == "episode.switch"
    assert next(row["before"] for row in state["turns"])["member"] == PREVIOUS_TURN["member"]
    assert switch.starts == (2,) and switch.judged


def test_the_first_new_turn_is_compared_with_the_open_episode():
    judge = Judge({"t0": "yes"})
    assert judge_switch(judge, TURNS[:1], PREVIOUS_TURN).starts == (0,)


@pytest.mark.parametrize("answer", ["no", "unsure"])
def test_doubt_keeps_the_turn_in_its_episode(answer):
    judge = Judge({"t0": answer, "t1": answer, "t2": answer})
    assert judge_switch(judge, TURNS, PREVIOUS_TURN).starts == ()


def test_an_outage_keeps_the_episode_together_and_does_not_fail_the_add():
    judge = Judge(ModelError("judge down"))
    assert judge_switch(judge, TURNS, PREVIOUS_TURN).starts == ()
    assert judge_switch(None, TURNS, PREVIOUS_TURN).starts == ()


def test_a_missing_switch_answer_raises_for_the_caller_to_fall_back():
    with pytest.raises(ModelError):
        parse_switch({"t0": Answer("t0", "no")}, TURNS, PREVIOUS_TURN)
    with pytest.raises(ModelError):
        parse_switch(None, TURNS, PREVIOUS_TURN)


# ── continuation, asked at extraction ──────────────────────────────────────


def test_continuation_is_one_question_about_the_first_turn():
    questions = continuation_questions(PREVIOUS)
    assert list(questions) == ["continues"]
    assert "continues" not in continuation_questions(None)


@pytest.mark.parametrize(
    ("continues", "expected"), [("yes", True), ("unsure", True), ("no", False)]
)
def test_unsure_counts_as_continuing(continues, expected):
    judge = Judge({"continues": continues})
    boundary = judge_continuation(judge, TURNS, PREVIOUS)
    scope, state, questions = judge.calls[0]
    assert scope == "episode.boundary" and list(questions) == ["continues"]
    assert state["previous"]["topic_name"] == "导出重试"
    assert state["turn"]["member"] == TURNS[0]["member"]
    assert boundary.starts == (0,) and boundary.continues_previous is expected


def test_continuation_needs_a_previous_episode():
    judge = Judge({})
    bounding = judge_continuation(judge, TURNS, None)
    assert judge.calls == [] and not bounding.continues_previous and not bounding.judged
    assert not parse_continuation({}, None).continues_previous


def test_missing_continuation_answer_raises_for_the_stage_to_retry():
    with pytest.raises(ModelError):
        parse_continuation({}, PREVIOUS)
    with pytest.raises(ModelError):
        parse_continuation(None, PREVIOUS)


def test_judge_outage_falls_back_to_one_episode_that_keeps_the_previous_topic():
    assert unjudged(PREVIOUS).starts == (0,) and unjudged(PREVIOUS).continues_previous
    assert not unjudged(None).continues_previous


# ── closure rules, all owned by M02 ───────────────────────────────────────


def test_before_turn_closes_only_on_a_gap():
    """A work switch is S1's (it splits the closed Episode); domains play no part in Add."""
    rules = CloseRules()
    assert rules.before_turn(contiguous=False) == "interleaved"
    assert rules.before_turn() is None


def test_after_turn_counts_turns_and_volume():
    rules = CloseRules(max_turns=2, max_characters=100)
    assert rules.after_turn(turns=1, characters=99) is None
    assert rules.after_turn(turns=2, characters=99) == "turn_count"
    assert rules.after_turn(turns=1, characters=100) == "volume"


def test_due_reason_prefers_idle_over_max_wait():
    from datetime import datetime, timedelta, timezone

    rules = CloseRules(idle_seconds=60, wait_seconds=120)
    accepted = datetime(2026, 1, 1, tzinfo=timezone.utc)
    due = rules.close_due(accepted, accepted + timedelta(seconds=10))
    assert due == accepted + timedelta(seconds=70)
    assert rules.due_reason(accepted, due, accepted + timedelta(seconds=69)) is None
    assert rules.due_reason(accepted, due, accepted + timedelta(seconds=70)) == "idle"
    assert rules.due_reason(accepted, due, accepted + timedelta(seconds=120)) == "max_wait"
    assert rules.due_reason(accepted, None, accepted + timedelta(seconds=999)) is None


def test_boundary_prompts_use_the_available_evidence_for_each_direction():
    judge = Judge({})
    judge_switch(judge, TURNS[:1], PREVIOUS_TURN)
    judge_continuation(judge, TURNS[:1], PREVIOUS)
    _, switch, questions = judge.calls[0]
    assert "unsolicited Agent suggestion" in switch["rule"]
    assert "independent acceptance" in switch["rule"]
    question = questions["t0"]["instructions"]
    assert "equals 0" in question and "yes for a switch" in question
    _, continuation, questions = judge.calls[1]
    assert continuation["rule"] == switch["rule"]
    assert set(continuation["previous"]) == {"summary", "topic_name"}
    question = questions["continues"]["instructions"]
    assert (
        "yes for continuation" in question and "summary" in question and "last turn" not in question
    )


def test_one_request_combines_switches_with_previous_episode():
    from memos.project_memory.add_boundary import judge_segment

    hub = Judge({"continues": "no", "t2": "yes"})
    switch, boundary = judge_segment(hub, TURNS, 0, PREVIOUS)
    assert switch.starts == (2,) and not boundary.continues_previous
    ((scope, state, questions),) = hub.calls
    assert scope == "episode.switch" and set(questions) == {"continues", "t1", "t2"}
    assert state["turn"] == TURNS[0] and state["previous"]["summary"] == PREVIOUS["episode_summary"]


def test_segment_outage_keeps_only_rule_boundaries():
    from memos.project_memory.add_boundary import judge_segment

    hub = Judge(ModelError("timeout"))
    switch, boundary = judge_segment(hub, TURNS, 1, PREVIOUS)
    assert not switch.starts and boundary.continues_previous and not boundary.judged
    assert len(hub.calls) == 1
