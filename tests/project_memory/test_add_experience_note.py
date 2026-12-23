"""<experience_note> blocks: the Agent's own recorded experience, a key reference for extraction."""

from __future__ import annotations

from datetime import datetime, timezone

from memos.project_memory.add_extraction import experience_notes, extract_episode
from tests.project_memory.helpers import review_reply


NOTE = "先跑 pytest -k pool 再改配置，池大小 8 才不超时"
REPLY = (
    "已把连接池改成 8。\n<experience_note>\n" + NOTE + "\n</experience_note>\n"
    "另外 <EXPERIENCE_NOTE>重启前先 drain 队列</Experience_Note> 结束。"
)


def _row(mid, role, content, **extra):
    return {
        "message_id": mid,
        "turn_id": "ask",
        "role": role,
        "content": content,
        "origin_task_id": "task",
        "origin_user_id": "member",
        "chat_time": "2026-11-19T09:00:00+08:00",
        **extra,
    }


MESSAGES = [
    _row("ask", "user", "把连接池调好，别再超时。"),
    _row("reply", "assistant", REPLY),
    _row("out", "tool", "pytest -k pool: 3 passed"),
]


class Writer:
    def __init__(self, drafts):
        self.output = {"episode_summary": "连接池改成 8。", "drafts": drafts}
        self.calls = []
        self.prompts = []

    def write(self, scope, prompt, inputs):
        self.calls.append((scope, inputs))
        self.prompts.append(prompt)
        if scope == "episode.review.experience":
            return review_reply(inputs)
        if scope == "episode.summary":
            return {"episode_summary": self.output["episode_summary"]}
        kind = scope.rsplit(".", 1)[-1]
        return {"drafts": [d for d in self.output["drafts"] if d.get("kind") == kind]}

    @property
    def inputs(self):
        """Extraction inputs by scope."""
        return [inputs for scope, inputs in self.calls if scope.startswith("episode.extract.")]


def test_notes_are_found_case_insensitively_with_their_source_ref():
    notes = experience_notes(MESSAGES)
    assert [note["id"] for note in notes] == ["n1", "n2"]
    assert [note["text"] for note in notes] == [NOTE, "重启前先 drain 队列"]
    for note in notes:
        ref = note["source_ref"]
        assert (ref["message_id"], ref["source_path"]) == ("reply", "/content")
        assert REPLY[ref["start"] : ref["end"]] == note["text"]


def test_only_assistant_notes_count():
    user = _row("ask", "user", "<experience_note>member text</experience_note>")
    assert experience_notes([user]) == []


def test_notes_are_a_separate_input_and_not_fed_twice():
    writer = Writer([])
    extract_episode(writer, {"id": "ep"}, MESSAGES)
    inputs = dict(writer.calls)["episode.extract.experience"]
    assert [(n["id"], n["message_id"], n["text"]) for n in inputs["experience_notes"]] == [
        ("n1", "reply", NOTE),
        ("n2", "reply", "重启前先 drain 队列"),
    ]
    reply = next(row for row in inputs["episode"] if row["id"] == "reply")
    assert NOTE not in reply["content"] and "drain" not in reply["content"]
    assert "[experience_note n1]" in reply["content"]
    assert "[experience_note n2]" in reply["content"]
    assert "已把连接池改成 8。" in reply["content"]
    assert any("experience_notes" in p and "<experience_note>" in p for p in writer.prompts)


def test_without_experience_only_summary_retains_note_text():
    writer = Writer([])
    extract_episode(writer, {"id": "ep"}, MESSAGES, entry_types={"timeline"})
    inputs = writer.inputs[0]
    assert "experience_notes" not in inputs
    reply = next(row for row in inputs["episode"] if row["id"] == "reply")
    assert NOTE not in reply["content"]
    assert NOTE in dict(writer.calls)["episode.summary"]["episode"][1]["content"]


def _experience(**extra):
    return {
        "admission_basis": "type:feedback｜feedback_id:ask｜action_id:reply｜success_id:out｜reason:调整连接池后测试通过",
        "kind": "experience",
        "content": "池大小 8 才不超时",
        "message_id": "reply",
        "quote": NOTE,
        "card": {
            "task": "调连接池",
            "problem": "超时",
            "apply_steps": "池大小 8",
            "validation": "pytest -k pool: 3 passed",
            "signal": "test",
            "status": "verified",
        },
        **extra,
    }


def test_an_experience_quoting_a_note_carries_the_agent_note_signal():
    writer = Writer([_experience()])
    (draft,) = extract_episode(writer, {"id": "ep"}, MESSAGES)["drafts"]
    assert draft["signal"] == "agent_note"
    note = experience_notes(MESSAGES)[0]
    assert draft["experience_note"] == {"id": "n1", "ref": note["source_ref"]}
    (evidence,) = [e for e in draft["evidence"] if e.get("kind") == "experience_note"]
    assert evidence == {
        "ref": note["source_ref"],
        "quote": NOTE,
        "kind": "experience_note",
        "signal": "agent_note",
    }


def test_a_named_note_is_the_basis_even_when_the_quote_is_elsewhere():
    named = _experience(quote="已把连接池改成 8。", note="n2")
    unknown = _experience(quote="已把连接池改成 8。", note="n9", content="另一条经验")
    writer = Writer([named, unknown])
    drafts = extract_episode(writer, {"id": "ep"}, MESSAGES)["drafts"]
    by_content = {draft["content"]: draft for draft in drafts}
    assert by_content["池大小 8 才不超时"]["experience_note"]["id"] == "n2"
    assert "signal" not in by_content["另一条经验"]  # an unknown note id is no basis


def test_timeline_quoting_a_note_gets_no_signal():
    progress = {"kind": "timeline", "content": "重启前先 drain 队列", "message_id": "reply",
                "quote": "重启前先 drain 队列"}  # fmt: skip
    (draft,) = extract_episode(Writer([progress]), {"id": "ep"}, MESSAGES)["drafts"]
    assert "signal" not in draft and "experience_note" not in draft


def test_a_validation_stated_only_in_a_note_is_not_witnessed():
    claimed = _experience()
    claimed["card"] = {**claimed["card"], "validation": "池大小 8 才不超时"}
    tested = _experience(content="跑测试确认")
    result = extract_episode(Writer([claimed, tested]), {"id": "ep"}, MESSAGES)
    (draft,) = result["drafts"]
    assert draft["content"] == "跑测试确认"
    assert draft["card"]["validation_witnessed"] is True
    assert result["draft_notes"][0]["reason"] == "validation_unwitnessed"


def test_merge_records_the_agent_note_signal_on_the_evidence():
    from memos.project_memory.add_layout import entry_model
    from memos.project_memory.add_merge import prepare_merge
    from tests.project_memory.test_add_merge import plan_for

    (draft,) = extract_episode(Writer([_experience()]), {"id": "ep"}, MESSAGES)["drafts"]
    # Simulate a stored draft from before S2 required a verified result.
    draft["card"] = {k: draft["card"][k] for k in ("task", "problem", "apply_steps")}
    plan = plan_for({})
    plan["assignments"][0]["episodes"][0]["drafts"] = [draft]

    class NoModel:
        def write(self, *_args):
            raise AssertionError("no candidates, no merge call")

    change = prepare_merge(NoModel(), plan)
    (experience,) = change["topics"][0]["topic"]["experiences"]
    assert experience["exp_status"] == "candidate"  # a note alone verifies nothing
    assert experience["sources"][-1]["signal"] == "agent_note"
    stored = entry_model("experience", experience, datetime.now(timezone.utc))
    assert stored.extra.sources[-1].signal == "agent_note"
