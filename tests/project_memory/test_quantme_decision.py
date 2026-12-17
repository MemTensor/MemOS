"""Regression: a member's judgment of an Agent proposal, and a member revising their own rule.

The historical bug (QuantMe-work vs QuantMe-multica): the member asked a question, the Agent
proposed an absolute path, and extraction stored the question as the member's decision with the
same-turn reply's path as the content. When the member later corrected the path, the quote only
carried the values, so the explicit-change question answered no; the same member was the only
supporter of the current conclusion, so a conflict row would put them in two items at once.
"""

import pytest

from memos.project_memory.add_commit import (
    DraftWitnessError,
    _assert_witnesses,
    _has_adoption_witness,
)
from memos.project_memory.add_extraction import extract_episode
from memos.project_memory.judge import Answer
from memos.project_memory.merge_decision import _prepare_decision
from tests.project_memory.test_add_extraction import Writer, row
from tests.project_memory.test_add_merge import JudgingWriter, plan_for


def _proposal_judgment_draft():
    """The member judges the Agent's proposal; the Agent's own wording is a citation."""
    return {
        "kind": "decision",
        "message_id": "judge",
        "quote": "我同意这种逻辑，帮我实现吧，调整现在的配置",
        "content": (
            "资料目录 ~/Documents/QuantMe/ 只读，A股 agent 的产出写入 "
            "~/Documents/QuantMe-multica/A股/。"
        ),
        "category": "共同约定",
        "origin": "adopted",
        "agent_citations": [
            {
                "message_id": "proposal",
                "quote": "资料目录 ~/Documents/QuantMe/ 保持只读；A股 agent 的产出写入 "
                "~/Documents/QuantMe-multica/A股/。",
            }
        ],
    }


def _quantme_messages():
    ask = row(
        "ask",
        "user",
        "我的项目资料都在一个目录下，我想让不同的 agent 都能读这份资料，"
        "写可以写到不同 agent 自己的工作区，要怎么处理呢",
        role_id="u1",
    )
    proposal = row(
        "proposal",
        "assistant",
        "资料目录 ~/Documents/QuantMe/ 保持只读；A股 agent 的产出写入 "
        "~/Documents/QuantMe-multica/A股/。",
    )
    judge = row(
        "judge",
        "user",
        "我同意这种逻辑，帮我实现吧，调整现在的配置",
        role_id="u1",
        turn_id="turn-judgment",
        chat_time="2026-12-09T17:54:00+08:00",
    )
    return [ask, proposal, judge]


def test_a_member_judgment_keeps_the_agents_proposal_as_a_verified_citation():
    output = {"episode_summary": "产出写到 multica", "drafts": [_proposal_judgment_draft()]}
    result = extract_episode(Writer(output), {"id": "episode"}, _quantme_messages())

    (draft,) = result["drafts"]
    assert draft["source_refs"][0]["message_id"] == "judge"
    assert draft["origin"] == "adopted"
    assert draft["agent_citations"][0]["ref"]["message_id"] == "proposal"
    assert any(item.get("kind") == "agent_citation" for item in draft["evidence"])
    # The content's path is supported by the verified Agent citation, so it is kept.
    assert "QuantMe-multica/A股" in draft["content"]


def test_an_agent_citation_that_does_not_resolve_rejects_the_whole_draft():
    draft = _proposal_judgment_draft()
    draft["agent_citations"][0]["quote"] = "这句话不在 Agent 回复里"
    result = extract_episode(
        Writer({"episode_summary": "", "drafts": [draft]}), {"id": "episode"}, _quantme_messages()
    )

    assert result["drafts"] == []
    assert any(note["reason"] == "agent_citation_not_found" for note in result["draft_notes"])


class _QuestionJudge(Writer):
    """The extraction writer, with a judge that says the member's citation is a question and
    doubts the content's values."""

    def judge(self, scope, _state, questions):
        # The decision gate's `statement` question is answered "no": the member's words ask a
        # question instead of settling one. The content-witness check also answers "no".
        if scope == "episode.gate.decision":
            return {
                key: Answer(question=key, value="no" if key.startswith("statement:") else "")
                for key in questions
            }
        answer = "no" if scope == "episode.content.witnessed" else ""
        return {key: Answer(question=key, value=answer) for key in questions}


def test_a_member_question_with_the_agents_path_is_not_a_decision():
    """The historical shape: the question as the member's quote, the reply's path as content."""
    ask, proposal, _ = _quantme_messages()
    draft = {
        "kind": "decision",
        "message_id": "ask",
        "quote": "我想让不同的 agent 都能读这份资料，写可以写到不同 agent 自己的工作区",
        "content": "产出应写入 /Users/zhuangguomian/Documents/QuantMe-work/<你的市场>/",
        "category": "共同约定",
    }
    result = extract_episode(
        _QuestionJudge({"episode_summary": "", "drafts": [draft]}),
        {"id": "episode"},
        [ask, proposal],
        entry_types=["decision"],
    )

    assert result["drafts"] == []
    assert any(note["reason"] == "not_a_decision_statement" for note in result["draft_notes"])


def test_content_stores_a_relative_path_while_the_quote_keeps_the_absolute_one():
    member = row(
        "ask",
        "user",
        "产出写到 /Users/zhuangguomian/Documents/QuantMe-multica/A股/，资料目录只读。",
        role_id="u1",
    )
    output = {
        "episode_summary": "产出写到 multica",
        "drafts": [
            {
                "kind": "decision",
                "message_id": "ask",
                "quote": "产出写到 /Users/zhuangguomian/Documents/QuantMe-multica/A股/，资料目录只读。",
                "content": "产出写到 /Users/zhuangguomian/Documents/QuantMe-multica/A股/，资料目录只读。",
            }
        ],
    }
    (draft,) = extract_episode(Writer(output), {"id": "episode"}, [member])["drafts"]

    assert draft["content"] == "产出写到 ~/Documents/QuantMe-multica/A股/，资料目录只读。"
    assert draft["quote"].startswith("产出写到 /Users/zhuangguomian/Documents/")


def _stored_work_decision():
    return {
        "id": "output-dir",
        "content": "产出应写入 ~/Documents/QuantMe-work/<市场>/",
        "time": "2026-12-09T09:28:00Z",
        "user_ids": ["u1"],
        "sources": [{"quote": "要怎么处理呢", "message_id": "ask"}],
        "history": [],
        "conflicts": [],
    }


def test_a_sole_supporter_changing_the_value_rewrites_instead_of_conflicting():
    """One member cannot hold a disagreement against themselves: the next value rewrites."""
    data = plan_for(
        {
            "kind": "decision",
            "content": "产出应写入 ~/Documents/QuantMe-multica/<市场>/",
            "quote": "~/Documents/QuantMe-multica/A股/",
            "message_text": "~/Documents/QuantMe-multica/A股/  ← A股 agent 产出\n调整现在的配置",
            "authors": ["u1"],
            "author_name": "u1",
            "chat_time": "2026-12-09T17:54:00+08:00",
        }
    )
    data["assignments"][0]["topic"]["decisions"] = [_stored_work_decision()]
    writer = JudgingWriter(
        {"dec.update": {"results": [{"n": 1, "decision_id": "output-dir", "same_as": None}]}},
        change="no",  # the quote alone carries only the new path
    )

    change = _prepare_decision(writer, data["assignments"][0]["topic"],
                               {"id": "episode", "space_id": "space", "conversation_id": "session"},
                               data["assignments"][0]["episodes"][0]["drafts"][0])  # fmt: skip

    assert change is None  # _prepare_decision mutates the snapshot in place
    decision = data["assignments"][0]["topic"]["decisions"][0]
    assert "QuantMe-multica" in decision["content"]
    assert decision["conflicts"] == []
    assert any("QuantMe-work" in item["content"] for item in decision["history"])
    # The explicit-change question read the whole message, not only the quote.
    state = next(state for state, _ in writer.questions if "message" in state.get("new", {}))
    assert "调整现在的配置" in state["new"]["message"]


def test_the_explicit_change_question_sees_the_request_outside_the_quote():
    """Two supporters, so the sole-supporter fallback does not apply: the message decides."""
    stored = _stored_work_decision()
    stored["user_ids"] = ["u1", "u2"]
    data = plan_for(
        {
            "kind": "decision",
            "content": "产出应写入 ~/Documents/QuantMe-multica/<市场>/",
            "quote": "~/Documents/QuantMe-multica/A股/",
            "message_text": "~/Documents/QuantMe-multica/A股/\n我同意这种逻辑，帮我实现吧，调整现在的配置",
            "authors": ["u1"],
            "author_name": "u1",
            "chat_time": "2026-12-09T17:54:00+08:00",
        }
    )
    data["assignments"][0]["topic"]["decisions"] = [stored]
    writer = JudgingWriter(
        {"dec.update": {"results": [{"n": 1, "decision_id": "output-dir", "same_as": None}]}},
        change="yes",
    )

    _prepare_decision(
        writer,
        data["assignments"][0]["topic"],
        {"id": "episode", "space_id": "space", "conversation_id": "session"},
        data["assignments"][0]["episodes"][0]["drafts"][0],
    )

    decision = data["assignments"][0]["topic"]["decisions"][0]
    assert "QuantMe-multica" in decision["content"]
    assert any("QuantMe-work" in item["content"] for item in decision["history"])


def test_the_correction_end_to_end_replaces_the_agents_wrong_path():
    """The four-message fixture, through extraction and merge: multica ends up current."""
    messages = [
        row(
            "m1",
            "user",
            "我的项目资料都在一个目录下，我想让不同的 agent 都能读这份资料，"
            "写可以写到不同 agent 自己的工作区，要怎么处理呢",
            role_id="u1",
            chat_time="2026-12-09T17:28:00+08:00",
        ),
        row(
            "m2",
            "assistant",
            "推荐做法：~/Documents/QuantMe-work/A股/  ← A股 agent 产出",
            chat_time="2026-12-09T17:46:00+08:00",
        ),
        row(
            "m3",
            "user",
            "~/Documents/QuantMe/          资料，只读，不再作为 project resource\n"
            "~/Documents/QuantMe-multica/A股/  ← A股 agent 产出\n"
            "~/Documents/QuantMe-multica/美股/ ← 美股 agent 产出\n"
            "我同意这种逻辑，帮我实现吧，调整现在的配置",
            role_id="u1",
            turn_id="turn-judgment",
            chat_time="2026-12-09T17:54:00+08:00",
        ),
        row(
            "m4",
            "assistant",
            "已按新路径调整配置：A股 agent 的产出写入 ~/Documents/QuantMe-multica/A股/。",
            chat_time="2026-12-09T18:00:00+08:00",
        ),
    ]
    quote = messages[2]["content"]
    output = {
        "episode_summary": "产出目录从 QuantMe-work 改为 QuantMe-multica",
        "drafts": [
            {
                "kind": "decision",
                "message_id": "m3",
                "quote": quote,
                "content": "A股 agent 的产出写入 ~/Documents/QuantMe-multica/A股/，"
                "美股 agent 的产出写入 ~/Documents/QuantMe-multica/美股/，资料目录只读。",
                "category": "共同约定",
                "origin": "adopted",
                "agent_citations": [
                    {"message_id": "m2", "quote": "推荐做法：~/Documents/QuantMe-work/A股/"}
                ],
            }
        ],
    }
    (draft,) = extract_episode(Writer(output), {"id": "episode"}, messages)["drafts"]

    topic = {
        "id": "topic",
        "space_id": "space",
        "domain_id": "domain",
        "version": 1,
        "topic_name": "QuantMe 产出目录",
        "topic_summary": "",
        "topic_description": "",
        "decisions": [
            {
                "id": "output-dir",
                "content": "产出应写入 ~/Documents/QuantMe-work/<市场>/",
                "time": "2026-12-09T09:28:00Z",
                "user_ids": ["u1"],
                "sources": [{"quote": "要怎么处理呢", "message_id": "m1"}],
                "history": [],
                "conflicts": [],
            }
        ],
    }
    writer = JudgingWriter(
        {"dec.update": {"results": [{"n": 1, "decision_id": "output-dir", "same_as": None}]}},
        change="no",
    )

    _prepare_decision(
        writer, topic, {"id": "episode", "space_id": "space", "conversation_id": "session"}, draft
    )

    decision = topic["decisions"][0]
    assert "QuantMe-multica" in decision["content"]
    assert decision["conflicts"] == []
    assert any("QuantMe-work" in item["content"] for item in decision["history"])


def _committed_episode(citation_quote="方案", origin="adopted"):
    """The committed shape of the adopted draft: member quote plus one Agent citation."""
    member = {
        "message_id": "m1",
        "role": "user",
        "turn_id": "t1",
        "content": "就用这个方案",
        "message_seq": 2,
        "chat_time": "2026-12-09T17:54:00+08:00",
        "accept_time": "2026-12-09T17:54:00+08:00",
        "origin_task_id": "task",
        "user_id": "user",
    }
    agent = {
        "message_id": "m2",
        "role": "assistant",
        "turn_id": "t1",
        "content": "方案 B",
        "message_seq": 1,
        "chat_time": "2026-12-09T17:53:00+08:00",
        "accept_time": "2026-12-09T17:54:00+08:00",
        "origin_task_id": "task",
    }
    member_ref = {"message_id": "m1", "source_path": "/content", "start": 1, "end": 6}
    agent_ref = {"message_id": "m2", "source_path": "/content", "start": 0, "end": 2}
    draft = {
        "episode_id": "ep",
        "origin_task_id": "task",
        "kind": "decision",
        "origin": origin,
        "authors": ["user"],
        "quote": "用这个方案",
        "source_refs": [member_ref],
        "authorizing_evidence_refs": [member_ref],
        "agent_citations": [{"ref": agent_ref, "quote": citation_quote}],
        "evidence": [
            {"ref": member_ref, "quote": "用这个方案"},
            {"ref": agent_ref, "quote": citation_quote, "kind": "agent_citation"},
        ],
    }
    return {"id": "ep", "drafts": [draft], "messages": [agent, member]}


def test_commit_checks_an_agent_citation_against_the_committed_trajectory():
    episode = _committed_episode(origin="member")
    _assert_witnesses(None, episode)  # the verified citation passes

    episode = _committed_episode("不在 Agent 回复里的方案", origin="member")
    with pytest.raises(DraftWitnessError, match="Agent citation must quote"):
        _assert_witnesses(None, episode)


def test_an_agent_citation_can_be_the_adoption_witness():
    episode = _committed_episode()
    draft = episode["drafts"][0]
    rows = {message["message_id"]: message for message in episode["messages"]}
    assert _has_adoption_witness(draft, rows["m1"], rows)


def test_one_valid_proposal_cannot_hide_a_future_citation():
    episode = _committed_episode()
    draft = episode["drafts"][0]
    future = dict(episode["messages"][0], message_id="m3", message_seq=3)
    episode["messages"].append(future)
    citation = draft["agent_citations"][0]
    later = dict(citation, ref=dict(citation["ref"], message_id="m3"))
    draft["agent_citations"].append(later)
    draft["evidence"].append(dict(later, kind="agent_citation"))
    with pytest.raises(DraftWitnessError):
        _assert_witnesses(None, episode)
