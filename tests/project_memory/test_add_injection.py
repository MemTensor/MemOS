"""Add preserves the trajectory supplied by a client, including literal retrieval examples."""

import json

from datetime import datetime, timezone

import pytest

from memos.project_memory.add_ingestion import normalize_turns


@pytest.mark.parametrize(
    "text",
    [
        "<team_memory>one<team_memory>two</team_memory></team_memory>",
        "<team_memory>\nDecision status guide\ndecisions: [",
        r'{"text":"\u003cteam_memory\u003eexample\u003c/team_memory\u003e"}',
        "<memos_context>example</memos_context><project_index>docs</project_index>",
        '{"project_mem": {"decisions": [{"content": "example"}]}}',
    ],
)
def test_add_keeps_text_arguments_and_replies_verbatim(text):
    arguments = json.dumps({"query": text})
    messages = [
        {"role": "user", "content": text},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "call",
                    "type": "function",
                    "function": {"name": "memory_search", "arguments": arguments},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call", "content": text},
        {"role": "tool", "tool_call_id": "other", "name": "memos_search", "content": text},
    ]
    (turn,) = normalize_turns(messages, "task", datetime.now(timezone.utc))
    assert [m["content"] for m in turn] == [text, "", text, text]
    assert turn[1]["tool_calls"][0]["function"]["arguments"] == arguments
