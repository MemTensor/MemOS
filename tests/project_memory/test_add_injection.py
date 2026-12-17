"""Project Add must not turn retrieved memory into a new source."""

import json

from datetime import datetime, timezone

import pytest

from memos.project_memory.add_ingestion import message_fingerprint, normalize_turns, strip_injection


_HEADER = (
    "Before you start, here is what the team's shared memory returned for this task "
    "(retrieved automatically from earlier sessions of team members; it can be incomplete, "
    "and not everything in it need apply to you):\n"
)
_BLOCK = '<team_memory>\nDecision status guide\ndecisions: {"id":"old-id"}\n</team_memory>'
_CLIP = "\n…（后略 114523 字符）"


def _normalize(messages):
    return normalize_turns(messages, "task", datetime(2026, 1, 1, tzinfo=timezone.utc))[0]


def _call(name, key="m", arguments="{}"):
    return {"id": key, "type": "function", "function": {"name": name, "arguments": arguments}}


def _reply(text, key="m", **kwargs):
    return {"role": "tool", "tool_call_id": key, "content": text, **kwargs}


def test_complete_and_nested_blocks_keep_adjacent_text():
    text = "A" + _HEADER + _BLOCK + "\n\nFix the test"
    assert strip_injection(text) == "A\n\nFix the test"
    text = 'a<TEAM_MEMORY source="test">1<team_memory>2</team_memory>3</TEAM_MEMORY>b'
    assert (
        strip_injection(text + "<memos_context>x</memos_context><project_index>y</project_index>")
        == "ab"
    )


def test_clipped_rollout_from_terminal_output_does_not_survive_as_a_new_message():
    text = json.dumps({"payload": {"role": "user", "content": [{"text": _HEADER + _BLOCK}]}})
    clipped = (
        "[输出]\n/agent_home/sessions/day/rollout.jsonl:7:"
        + text.split("</team_memory>")[0]
        + _CLIP
    )
    (msg,) = _normalize([{"role": "assistant", "content": clipped}])
    assert not msg["content"].strip()


@pytest.mark.parametrize("separator", ["\n", r"\n", r"\\n"])
def test_clipped_result_preserves_real_output_before_and_after_it(separator):
    text = "build ok\n<team_memory>" + separator + 'decisions: {"id":"old-id"}' + _CLIP
    (out,) = _normalize([_reply(text + "\n[退出码] 0\nnext command")])
    assert out["content"] == "build ok\n\n[退出码] 0\nnext command"


@pytest.mark.parametrize("role", ["user", "assistant", "tool"])
@pytest.mark.parametrize(
    "text",
    [
        "Explain why <team_memory> has no closing tag.\nKeep this request.",
        "print('<team_memory>')\nassert result == 1",
        "Use </team_memory> here. <project_index>unfinished",
        "memory_search returned 4 records. Please review.",
        ' { "messages": [{"content":"test"}], "time": 2.50 } ',
    ],
)
def test_ordinary_text_and_missing_tags_are_not_a_reason_to_delete_a_message(text, role):
    msg = _reply(text) if role == "tool" else {"role": role, "content": text}
    assert _normalize([msg])[0]["content"] == text


def test_json_strings_are_cleaned_independently_even_when_the_tag_is_unclosed():
    inner = {"text": "before" + _HEADER + _BLOCK.split("</team_memory>")[0], "keep": "next"}
    text = json.dumps([{"output": json.dumps(inner)}, {"content": "unrelated </team_memory>"}])
    text = text.replace("<", r"\u003c").replace(">", r"\u003e")
    result = json.loads(strip_injection(text))
    assert json.loads(result[0]["output"]) == {"text": "before", "keep": "next"}
    assert result[1]["content"] == "unrelated </team_memory>"


def test_tool_arguments_keep_valid_json_and_the_original_request_is_not_mutated():
    args = json.dumps({"command": "head " + _BLOCK + " tail", "path": "a/b"})
    raw = [{"role": "assistant", "tool_calls": [_call("exec_command", arguments=args)]}]
    first = _normalize(raw)[0]
    assert json.loads(first["tool_calls"][0]["function"]["arguments"]) == {
        "command": "head  tail",
        "path": "a/b",
    }
    assert raw[0]["tool_calls"][0]["function"]["arguments"] == args
    assert message_fingerprint(first) == message_fingerprint(_normalize(raw)[0])


@pytest.mark.parametrize(
    "name", ["memory_search", "memos_search", "search_memories", "mcp__memos__search_memory"]
)
def test_only_results_of_matching_memory_calls_are_removed_in_chat_order(name):
    call = {
        "role": "assistant",
        "tool_calls": [_call(name), _call("search_memory_leaks", "r")],
        "chat_time": "2026-01-01T00:00:00Z",
    }
    reply = _reply("retrieved body", chat_time="2026-01-01T00:00:01Z")
    control = _reply('{"results":[1,2]}', "r", chat_time="2026-01-01T00:00:02Z")
    first, second, third = _normalize([reply, call, control])
    assert first["tool_calls"] == call["tool_calls"]
    assert second["content"] == "" and second["tool_call_id"] == "m"
    assert third["content"] == control["content"]


def test_standalone_tool_and_unknown_tool_are_distinct():
    assert _normalize([_reply("retrieved body", name="memory_search")])[0]["content"] == ""
    assert _normalize([_reply("command output")])[0]["content"] == "command output"
    assert (
        _normalize([_reply("command output", name="exec_command")])[0]["content"]
        == "command output"
    )


def test_a_later_call_or_a_reused_id_does_not_erase_unrelated_output():
    rows = _normalize(
        [
            _reply("a"),
            {"role": "assistant", "tool_calls": [_call("memory_search")]},
            _reply("b"),
            {"role": "assistant", "tool_calls": [_call("read_file")]},
            _reply("c"),
        ]
    )
    assert [r["content"] for r in rows if r["role"] == "tool"] == ["a", "", "c"]


def test_anonymous_product_search_envelope_only_loses_the_recalled_data_in_tool_output():
    data = {"project_mem": {"decisions": [{"content": "old-id"}]}, "total": 1}
    text = json.dumps({"data": data, "code": 200})
    result = _normalize([_reply(text), {"role": "user", "content": text}])
    assert json.loads(result[0]["content"]) == {"data": {"total": 1}, "code": 200}
    assert result[1]["content"] == text


def test_literal_marker_in_a_clipped_source_file_is_not_a_memory_result():
    output = "source.py: print('<team_memory>')\nimportant build failure" + _CLIP
    assert _normalize([_reply(output)])[0]["content"] == output


def test_clipped_escaped_tool_output_does_not_remove_later_terminal_lines():
    output = '[输出]\nrg:7:{"text":"<team_memory>\\nDecision status guide\\ndecisions: [old-id]'
    output += "\n[退出码] 0\nSecond result"
    assert _normalize([{"role": "assistant", "content": output}])[0]["content"].endswith(
        "\n[退出码] 0\nSecond result"
    )


def test_unclosed_result_does_not_consume_the_next_text_part():
    content = [
        {"type": "text", "text": _HEADER + _BLOCK.split("</team_memory>")[0]},
        {"type": "text", "text": "Keep my instructions."},
    ]
    assert (
        _normalize([{"role": "user", "content": content}])[0]["content"].strip()
        == "Keep my instructions."
    )


def test_complete_block_across_message_parts_is_removed():
    content = [
        {"type": "text", "text": "a<team_memory>\nDecision status guide"},
        {"type": "text", "text": "old-id</team_memory>b"},
    ]
    assert _normalize([{"role": "user", "content": content}])[0]["content"] == "ab"


def test_terminal_wrapper_keeps_sibling_fields_when_the_json_field_is_clipped():
    line = json.dumps({"text": "<team_memory>\nDecision status guide\nold-id", "exit": "keep"})
    content = "[输出]\n" + line + "\n[退出码] 0"
    (out,) = _normalize([{"role": "assistant", "content": content}])
    assert json.loads(out["content"].splitlines()[1]) == {"text": "", "exit": "keep"}


def test_an_explicitly_clipped_tool_block_can_have_an_unknown_result_format():
    content = "heading\n<team_memory>\nRecovered preferences from last session" + _CLIP
    assert _normalize([_reply(content)])[0]["content"] == "heading\n"


def test_tool_outputs_with_unrelated_project_mem_text_are_unchanged():
    content = '{"project_mem": {"messages": "count"}, "text":"unit test"}'
    assert _normalize([_reply(content)])[0]["content"] == content


def test_each_clipped_record_is_removed_independently():
    first = "<team_memory>\nDecision status guide\nold-A" + _CLIP
    second = "<team_memory>\nother memory format\nold-B" + _CLIP
    text = "keep\n" + first + "\nnext command\n" + second + "\nlast line"
    assert _normalize([_reply(text)])[0]["content"] == "keep\n\nnext command\n\nlast line"


def test_unterminated_task_prefix_stops_at_the_task_paragraph():
    task = "\n\nI'm Alex. Keep the tests in this module.\nMore details."
    raw = _HEADER + _BLOCK.split("\n</team_memory>")[0] + task
    assert _normalize([{"role": "user", "content": raw}])[0]["content"] == task


def test_named_tool_result_does_not_need_a_previous_call_lookup():
    # A result with an explicit name must not inherit the name of a previous call.
    def unexpected_lookup(ids):
        pytest.fail("unnecessary lookup")

    (turn,) = normalize_turns(
        [_reply("diagnostic", name="read_file")],
        "task",
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        prior_tools=unexpected_lookup,
    )
    assert turn[0]["content"] == "diagnostic"
