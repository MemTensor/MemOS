"""A delivery and its later verification must retain independent evidence."""

from memos.project_memory.add_extraction import extract_episode
from tests.project_memory.test_add_extraction import Writer, row


def test_implementation_and_later_acceptance_keep_separate_evidence():
    reports = [
        ("built", "交付给值班同事的重试脚本已写好，尚未执行。"),
        ("tested", "重试脚本已在预发执行，验收通过。"),
    ]
    messages = [
        row(mid, "user", text, turn_id=mid, message_seq=seq)
        for seq, (mid, text) in enumerate(reports, 1)
    ]
    drafts = [
        {"kind": "timeline", "message_id": mid, "quote": text, "content": text}
        for mid, text in reports
    ]
    result = extract_episode(
        Writer({"episode_summary": "重试脚本已完成预发验收。", "drafts": drafts}),
        {"id": "ep"},
        messages,
        entry_types={"timeline"},
    )
    assert [(d["source_refs"][0]["message_id"], d["quote"]) for d in result["drafts"]] == reports
    assert [d["content"] for d in result["drafts"]] == [text for _, text in reports]


def test_report_preserves_its_exact_span_even_inside_a_conditional():
    quote = "重试脚本已写好"
    candidate = {"kind": "timeline", "message_id": "m", "quote": quote, "content": quote}
    result = extract_episode(
        Writer({"episode_summary": "重试脚本计划", "drafts": [candidate]}),
        {"id": "ep"},
        [row("m", "user", f"如果{quote}，请交给值班同事。")],
        entry_types={"timeline"},
    )
    (event,) = result["drafts"]
    (ref,) = event["source_refs"]
    assert event["quote"] == quote
    assert (ref["start"], ref["end"]) == (2, 2 + len(quote))
