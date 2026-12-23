"""Repair only an unambiguous, visible verbatim source for an experience."""

import pytest

from memos.project_memory.add_extraction import extract_episode
from tests.project_memory.test_add_extraction import Writer, _correction, row


QUOTE = "The dry run skipped archived records."
RESULT = "Export passed the row count check."


def _output(**changes):
    draft = {
        "kind": "experience",
        "message_id": "result",
        "quote": QUOTE,
        "content": "Check whether the dry run skipped archived records.",
        "admission_basis": "type:feedback｜feedback_id:ask｜action_id:result｜success_id:result｜reason:Export checked",
        "card": {
            "task": "Export",
            "problem": "Archived records",
            "apply_steps": "Check whether the dry run skipped archived records.",
            "validation": RESULT,
            "signal": "test",
            "status": "verified",
        },
        **changes,
    }
    return {"episode_summary": "Export checks", "drafts": [draft]}


def _rows():
    return [
        row("ask", "user", "Check the export.", role_id="alice"),
        row("result", "assistant", RESULT),
        row("explain", "assistant", "Observation: " + QUOTE),
    ]


def _extract(writer, messages, **kwargs):
    return extract_episode(writer, {"id": "e"}, messages, entry_types=["experience"], **kwargs)


@pytest.mark.parametrize("signal, witnessed", [("test", True), ("user", False)])
def test_corrects_the_source_before_validation_and_review_without_retry(signal, witnessed):
    output = _output(context=[{"message_id": "result", "quote": RESULT}])
    raw = output["drafts"][0]
    raw["card"]["signal"] = signal
    writer = Writer(output)
    result = _extract(writer, _rows())

    if not witnessed:
        assert not result["drafts"] and not writer.inputs("episode.review.experience")
        assert result["draft_notes"][0]["reason"] == "validation_unwitnessed"
        return
    (draft,) = result["drafts"]
    (ref,) = draft["source_refs"]
    assert ref == {
        "message_id": "explain",
        "source_path": "/content",
        "start": len("Observation: "),
        "end": len("Observation: " + QUOTE),
    }
    assert draft["sources"][0]["message_ids"] == ["explain"]
    assert draft["evidence"][0]["ref"] == ref
    assert draft["context_refs"][0]["message_id"] == "result"
    assert draft["origin"] == "delegated" and not draft["authorizing_evidence_refs"]
    assert draft["card"]["validation_witnessed"] is witnessed
    assert draft["content"] == raw["content"] and raw["message_id"] == "result"
    assert len(writer.inputs("episode.extract.experience")) == 1
    (review,) = writer.inputs("episode.review.experience")
    assert review["drafts"][0]["success_id"] == "result"
    assert review["drafts"][0]["message_id"] == "explain"


@pytest.mark.parametrize("case", ["duplicate", "repeated", "loose", "missing", "hidden", "prior"])
def test_ambiguous_or_invisible_quotes_keep_the_normal_retry_path(case):
    messages = _rows()
    prior = []
    if case == "duplicate":
        messages.append(row("again", "tool", QUOTE))
    elif case == "repeated":
        messages[-1]["content"] += QUOTE
    elif case == "loose":
        messages[-1]["content"] = QUOTE.lower()
    elif case == "hidden":
        messages[-1]["content"] = "x" * 5000 + QUOTE + "y" * 5000
    elif case == "prior":
        prior.append(messages.pop())
    else:
        messages.pop()
    writer = Writer(_output())
    result = _extract(writer, messages, previous_messages=prior, input_budget=500)
    assert not result["drafts"]
    assert result["draft_notes"][0]["reason"] == "quote_not_found"
    assert len(writer.inputs("episode.extract.experience")) == 3
    assert not writer.inputs("episode.review.experience")


def test_correct_id_takes_precedence_over_an_identical_quote_elsewhere():
    messages = _rows()
    messages[1]["content"] += " " + QUOTE
    (draft,) = _extract(Writer(_output()), messages)["drafts"]
    assert draft["source_refs"][0]["message_id"] == "result"


def test_visible_attachment_keeps_its_original_path_and_offsets():
    messages = _rows()
    messages[-1].update(
        content="See report.",
        attachments=[{"status": "pending"}, {"status": "done", "text": "Log: " + QUOTE}],
    )
    (draft,) = _extract(Writer(_output()), messages)["drafts"]
    (ref,) = draft["source_refs"]
    assert ref["message_id"] == "explain"
    assert ref["source_path"] == "/attachments/1/text"
    assert (ref["start"], ref["end"]) == (5, 5 + len(QUOTE))


def test_later_window_cannot_supply_a_quote_even_for_the_same_caller():
    messages = _rows()
    messages[1]["content"] += "x" * 800
    messages[-1].update(turn_id="later", content=QUOTE + "y" * 800)
    writer = Writer(_output())
    result = _extract(writer, messages, input_budget=600)
    assert result["windows_done"] == 2
    windows = [{r["id"] for r in i["episode"]} for i in writer.inputs("episode.extract.experience")]
    assert {"ask", "result"} in windows and {"explain"} in windows
    assert not result["drafts"]


def test_source_cannot_move_to_another_member_in_the_same_window():
    messages = _rows()
    messages.insert(2, row("other", "user", "My report", turn_id="other", role_id="bob"))
    messages[-1]["turn_id"] = "other"
    result = _extract(Writer(_output()), messages)
    assert result["windows_done"] == 1
    assert not result["drafts"]


def test_corrected_source_restores_the_aliased_message_occurrence():
    messages = _rows()
    messages[-1]["message_seq"] = 3
    messages.append(row("explain", "assistant", "See the next report.", message_seq=4))
    (draft,) = _extract(Writer(_output()), messages)["drafts"]
    (ref,) = draft["source_refs"]
    assert (ref["message_id"], ref["message_seq"]) == ("explain", 3)
    assert draft["evidence"][0]["ref"] == ref


def test_review_can_still_reject_a_relocated_draft():
    class Reject(Writer):
        def write(self, scope, prompt, inputs):
            reply = super().write(scope, prompt, inputs)
            if scope == "episode.review.experience":
                reply["reviews"][0]["facts_supported"] = "no"
            return reply

    result = _extract(Reject(_output()), _rows())
    assert not result["drafts"]
    (note,) = result["draft_notes"]
    assert note["message_id"] == "explain"
    assert note["reason"] == "experience_review_facts_supported"


@pytest.mark.parametrize("kind", ["decision", "timeline"])
def test_other_entry_types_never_relocate_a_bad_quote(kind):
    writer = Writer(_output(kind=kind, message_id="ask"))
    result = extract_episode(writer, {"id": "e"}, _rows(), entry_types=[kind])
    assert not result["drafts"]
    assert result["draft_notes"][0]["reason"] == "quote_not_found"


def test_only_unresolved_quote_falls_back_to_original_message():
    from tests.project_memory.test_add_extraction import SoftJudge

    hub = SoftJudge(_output(), {})
    assert _extract(hub, _rows())["drafts"]
    assert not any(scope == "episode.quote.semantic.experience" for scope, *_ in hub.asked)
    messages = _rows()
    messages.append(row("again", "tool", QUOTE))
    hub = SoftJudge(_output(), {})
    assert not _extract(hub, messages)["drafts"]
    checks = [
        state["message"]
        for scope, state, _ in hub.asked
        if scope == "episode.quote.semantic.experience"
    ]
    assert checks and all(message == {"/content": RESULT} for message in checks)


@pytest.mark.parametrize("source", ["attachment", "wrong_field", "reply", "paraphrase", "loose"])
def test_candidate_requires_exact_member_quote_in_designated_field(source, monkeypatch):
    draft = _correction()
    quote = draft["quote"]
    ask = row("ask", "user", "请改一下。")
    reply = row("reply", "assistant", "明白。")
    if source in ("attachment", "wrong_field"):
        ask["attachments"] = [{"status": "done", "text": quote}]
        if source == "attachment":
            draft["source_path"] = "/attachments/0/text"
    elif source == "reply":
        reply["content"] = quote
    elif source == "loose":
        ask["content"] = quote.replace("，", "， ")
    else:
        ask["content"] = "总数不可靠，改成逐个核对编号次数。"
    writer = Writer({"episode_summary": "核对导入", "drafts": [draft]})

    def unexpected_judge(*args, **kwargs):
        pytest.fail("Candidate corrections cannot use semantic quote repair")

    monkeypatch.setattr("memos.project_memory.extract.soft.quote_meaning", unexpected_judge)
    result = _extract(writer, [ask, reply])
    if source == "attachment":
        (stored,) = result["drafts"]
        assert stored["source_refs"][0]["source_path"] == draft["source_path"]
    else:
        assert not result["drafts"]
        assert not writer.inputs("episode.review.experience")
