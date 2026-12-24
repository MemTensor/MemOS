"""Implementation and execution of a deliverable are separate milestones."""

from memos.project_memory.add_extraction import extract_episode
from memos.project_memory.extract import timeline
from tests.project_memory.test_add_extraction import Writer, row


def test_script_written_but_not_run_retains_the_execution_qualifier():
    text = "The recovery script is written but has not been run yet."
    draft = {"kind": "timeline", "message_id": "report", "quote": text, "content": text}
    writer = Writer({"episode_summary": text, "drafts": [draft]})
    result = extract_episode(
        writer, {"id": "ep"}, [row("report", "user", text)], entry_types={"timeline"}
    )
    (entry,) = result["drafts"]
    assert entry["content"] == entry["quote"] == text
    (prompt,) = writer.prompts_for(timeline.SCOPE)
    assert "written but not yet run" in prompt
    assert "plan to write" in prompt
