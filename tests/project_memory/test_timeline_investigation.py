"""A resolved incident and an open incident must remain separately searchable."""

from memos.project_memory.add_extraction import extract_episode
from memos.project_memory.extract import timeline
from tests.project_memory.test_add_extraction import Writer, row


def test_keep_an_open_investigation_independent_of_a_completed_fix():
    fixed = "The checkout error was fixed and verified."
    pending = "Duplicate credits are still under investigation."
    message = row("report", "user", f"{fixed} {pending}")
    writer = Writer(
        {
            "episode_summary": message["content"],
            "drafts": [
                {"kind": "timeline", "message_id": "report", "content": text, "quote": text}
                for text in (fixed, pending)
            ],
        }
    )
    result = extract_episode(writer, {"id": "ep"}, [message], entry_types={"timeline"})
    assert [d["content"] for d in result["drafts"]] == [fixed, pending]
    start = len(fixed) + 1
    assert result["drafts"][1]["source_refs"][0]["start"] == start
    (prompt,) = writer.prompts_for(timeline.SCOPE)
    assert "open investigation" in prompt and "routine activity" in prompt
