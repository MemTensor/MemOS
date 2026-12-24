"""Personal defaults and reviewed project requirements can share a report."""

from memos.project_memory.add_extraction import extract_episode
from memos.project_memory.extract import decision, summary, timeline
from tests.project_memory.test_add_extraction import Writer, row
from tests.project_memory.test_add_metadata import Writer as MetadataWriter
from tests.project_memory.test_add_metadata import _episodes, _status, topic_metadata


def test_review_only_applies_to_the_shared_setting():
    local = "My test driver waits 20 seconds."
    shared = "The team approved a 50 second production timeout."
    writer = Writer(
        {
            "episode_summary": shared,
            "drafts": [
                {
                    "kind": "decision",
                    "message_id": "m",
                    "subject": "Production timeout",
                    "content": shared,
                    "quote": shared,
                }
            ],
        }
    )
    result = extract_episode(
        writer,
        {"id": "ep"},
        [row("m", "user", f"{local} {shared}")],
        entry_types={"decision", "timeline"},
    )
    (rule,) = result["drafts"]
    assert rule["quote"] == rule["content"] == shared
    for spec in (decision, timeline, summary):
        (prompt,) = writer.prompts_for(spec.SCOPE)
        assert "personal setting" in prompt and "approval" in prompt


def test_private_default_cannot_become_the_team_method_on_metadata_retry():
    writer = MetadataWriter(
        {"summary": "验收", "description": ""},
        {"summary": "验收", "description": _status("审批通过。", "生产超时为50秒。")},
    )
    topic_metadata(
        writer, {"topic_name": "验收"}, _episodes("个人脚本等待20秒。生产超时50秒已审批。")
    )
    assert len(writer.prompts) == 2
    assert all("personal setting" in p and "compatibility" in p for p in writer.prompts)
