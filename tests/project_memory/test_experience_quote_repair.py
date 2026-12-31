"""Repair only an unambiguous, visible verbatim source for an experience."""

import pytest

from memos.project_memory.add_extraction import extract_episode
from tests.project_memory.test_add_extraction import Writer, row


QUOTE = "The dry run skipped archived records."
RESULT = "Export passed the row count check."


def _output(**changes):
    draft = {
        "kind": "experience",
        "message_id": "result",
        "quote": QUOTE,
        "content": "Check whether the dry run skipped archived records.",
        "card": {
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
        row("result", "tool", RESULT),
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
                reply["reviews"][0]["facts_supported"] = False
            return reply

    result = _extract(Reject(_output()), _rows())
    assert not result["drafts"]
    (note,) = result["draft_notes"]
    assert note["message_id"] == "explain"
    assert note["reason"] == "experience_review_facts_supported"


def test_decision_never_relocates_a_bad_quote():
    writer = Writer(_output(kind="decision", message_id="ask"))
    result = extract_episode(writer, {"id": "e"}, _rows(), entry_types=["decision"])
    assert not result["drafts"]
    assert result["draft_notes"][0]["reason"] == "quote_not_found"


def test_timeline_falls_back_to_the_named_message_even_when_another_matches():
    from memos.project_memory.add_commit import _assert_witnesses

    messages = _rows()
    writer = Writer(_output(kind="timeline", message_id="ask"))
    result = extract_episode(writer, {"id": "e"}, messages, entry_types=["timeline"])
    (draft,) = result["drafts"]
    (ref,) = draft["source_refs"]
    assert ref["message_id"] == "ask"
    assert draft["sources"][0]["message_ids"] == ["ask"]
    assert draft["quote"] == messages[0]["content"] != QUOTE
    assert draft["evidence"] == [{"ref": ref, "quote": draft["quote"]}]
    assert len(writer.inputs("episode.extract.timeline")) == 1
    _assert_witnesses(None, {"id": "e", "messages": messages, "drafts": [draft]})


def test_regenerate_unsupported_experience_without_repeating_good_siblings():
    first = _output(content="Skip the 900 archived records.")
    good = _output(message_id="result", quote=RESULT, content="Verify the export row count.")[
        "drafts"
    ][0]
    first["drafts"].append(good)
    retry = _output(message_id="explain", content="Inspect archived records after the dry run.")
    retry["drafts"].append({**good, "content": "Replace the verified sibling."})
    writer = Writer(first, retry)
    result = _extract(writer, _rows())
    calls = writer.inputs("episode.extract.experience")
    assert len(calls) == 2
    assert [item["message_id"] for item in calls[1]["validation_errors"]["drafts"]] == ["explain"]
    assert {d["quote"]: d["content"] for d in result["drafts"]} == {
        QUOTE: "Inspect archived records after the dry run.",
        RESULT: good["content"],
    }
    assert len(result["drafts"]) == 2 and result["dropped_drafts"] == 0
    assert len(writer.inputs("episode.review.experience")) == 1


@pytest.mark.parametrize(
    "repair",
    [
        _output(content="Skip the 800 archived records."),
        _output(content=QUOTE),
        _output(content=QUOTE.rstrip(".") + "!"),
        _output(message_id="result", quote=RESULT, content="Use another message instead."),
        {"drafts": []},
        {"error": "malformed"},
    ],
)
def test_exhausted_experience_rewrite_never_uses_the_source_as_content(repair):
    writer = Writer(_output(content="Skip the 900 archived records."), repair)
    result = _extract(writer, _rows())
    assert len(writer.inputs("episode.extract.experience")) == 3
    assert not result["drafts"] and result["dropped_drafts"] == 1
    assert result["draft_notes"][0]["reason"] == "unsupported_experience_content"
    assert not writer.inputs("episode.review.experience")


_LONG_QUOTE = "Check the archived rows. " * 11 + "Use 25 counts." + " Preserve the row counts." * 11


class _EchoFeedback(Writer):
    """Return the exact evidence identifier requested by the retry prompt."""

    def __init__(self, first, **changes):
        super().__init__(first)
        self.changes = changes

    def write(self, scope, prompt, inputs):
        output = super().write(scope, prompt, inputs)
        if scope != "episode.extract.experience" or "validation_errors" not in inputs:
            return output
        item = inputs["validation_errors"]["drafts"][0]
        fixed = _output(
            message_id=item["message_id"],
            source_path=item["source_path"],
            quote=item["quote"],
            content="Verify 25 counts before exporting.",
        )
        fixed["drafts"][0].update(self.changes)
        return fixed


@pytest.mark.parametrize("path", ["/content", "/attachments/0/text"])
def test_retry_expands_exact_bounded_feedback_before_verifying_experience(path):
    from memos.project_memory.add_commit import _assert_witnesses
    from memos.project_memory.add_limits import LIMITS

    messages = _rows()
    text = "Notes: " + _LONG_QUOTE
    if path == "/content":
        messages[-1]["content"] = text
    else:
        messages[-1]["attachments"] = [{"status": "done", "text": text}]
    writer = _EchoFeedback(_output(quote=_LONG_QUOTE, content="Verify 900 counts."))
    result = _extract(writer, messages)
    first, retry = writer.inputs("episode.extract.experience")
    (feedback,) = retry["validation_errors"]["drafts"]
    assert first["episode"] == retry["episode"]
    assert len(feedback["quote"]) == LIMITS.quote < len(_LONG_QUOTE)
    assert "25" not in feedback["quote"]
    (draft,) = result["drafts"]
    assert draft["content"] == "Verify 25 counts before exporting."
    assert draft["quote"] == _LONG_QUOTE
    (ref,) = draft["source_refs"]
    assert ref == {"message_id": "explain", "source_path": path, "start": 7, "end": len(text)}
    assert result["dropped_drafts"] == 0
    _assert_witnesses(None, {"id": "e", "messages": messages, "drafts": [draft]})


@pytest.mark.parametrize("case", ["ambiguous", "wrong_message", "wrong_field", "unsupported"])
def test_short_feedback_never_guesses_a_span_or_bypasses_validation(case):
    messages = _rows()
    messages[-1]["content"] = _LONG_QUOTE
    first = _output(quote=_LONG_QUOTE, content="Verify 900 counts.")
    changes = {}
    if case == "ambiguous":
        other = _LONG_QUOTE.replace("Use 25 counts.", "Use 35 counts.")
        messages[-1]["content"] += "\n" + other
        first["drafts"].append(dict(first["drafts"][0], quote=other))
    elif case == "wrong_message":
        changes["message_id"] = "result"
    elif case == "wrong_field":
        changes["source_path"] = "/attachments/0/text"
    else:
        changes["content"] = "Verify 800 counts."
    writer = _EchoFeedback(first, **changes)
    result = _extract(writer, messages)
    assert len(writer.inputs("episode.extract.experience")) == 3
    assert not result["drafts"] and result["dropped_drafts"] == len(first["drafts"])
    assert not writer.inputs("episode.review.experience")
