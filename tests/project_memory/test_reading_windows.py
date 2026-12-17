from copy import deepcopy

from memos.project_memory.extract import reading


def msg(mid, role, content, turn=1, **extra):
    return {
        "message_id": mid,
        "role": role,
        "content": content,
        "turn_id": str(turn),
        "message_seq": turn,
        "origin_task_id": "task",
        "origin_user_id": "u",
        "chat_time": f"2026-12-01T12:00:{turn:02}+08:00",
        **extra,
    }


def test_reading_turns_drop_tool_traffic_and_notes_without_mutating_sources():
    calls = [{"function": {"name": "shell", "arguments": "x" * 1000}}]
    messages = [
        msg("m", "member", "使用附件", 2, role_name="Lin"),
        msg("a", "assistant", " ", 2, tool_calls=calls),
        msg("t", "tool", "x" * 30_000, 2),
        msg("n", "agent", "<experience_note>details</experience_note>", 2),
        msg(
            "s",
            "assistant",
            "结果。<experience_note>private</experience_note>",
            2,
            tool_calls=calls,
        ),
        msg("f", "user", "", attachments=[{"status": "done", "text": "spec"}]),
    ]
    original = deepcopy(messages)
    first, second = reading.reading_turns(messages)
    assert second == [
        {"id": "m", "role": "member", "content": "使用附件", "speaker": "Lin"},
        {"id": "s", "role": "assistant", "content": "结果。"},
    ]
    first[0]["attachments"][0]["text"] = "clipped"
    assert messages == original
