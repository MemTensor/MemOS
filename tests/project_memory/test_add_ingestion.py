from datetime import datetime, timezone

import pytest

from memos.project_memory.add_ingestion import (
    AddRequestError,
    message_fingerprint,
    normalize_turns,
)


def _normalize(messages):
    return normalize_turns(messages, "task", datetime.now(timezone.utc))


@pytest.mark.parametrize("text_blocks", [False, True])
def test_tool_output_escapes_nul_without_changing_source_identity(text_blocks):
    raw = "路径 C:\\tmp\\x00\n" + "\x00result" * 7
    expected = "路径 C:\\\\tmp\\\\x00\n" + r"\x00result" * 7
    call = {"id": "call", "type": "function", "function": {"name": "read", "arguments": "{}"}}
    messages = [
        {"role": "user", "content": "Read a file"},
        {"role": "assistant", "tool_calls": [call]},
        {
            "role": "tool",
            "message_id": "result",
            "tool_call_id": "call",
            "content": [{"type": "text", "text": raw}] if text_blocks else raw,
        },
    ]

    first = _normalize(messages)[0][-1]
    assert first["content"] == expected
    assert first["message_id"] == "result"
    assert first["tool_call_id"] == "call"
    assert first["tool_calls"] is None
    assert message_fingerprint(_normalize(messages)[0][-1]) == message_fingerprint(first)
    assert messages[-1]["content"] == ([{"type": "text", "text": raw}] if text_blocks else raw)

    messages[-1]["content"] = expected
    literal = _normalize(messages)[0][-1]
    assert literal["content"] == expected.replace("\\", r"\\")
    assert message_fingerprint(literal) != message_fingerprint(first)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("content", "not supported \x00"),
        ("message_id", "message\x00"),
        ("tool_call_id", "call\x00"),
    ],
)
def test_unstorable_message_fields_report_original_message_number(field, value):
    messages = [
        {"role": "user", "content": "Start"},
        {"role": "assistant", "content": "Continue", field: value},
    ]

    with pytest.raises(AddRequestError, match=rf"message 2 {field} contains a NUL") as error:
        _normalize(messages)

    assert error.value.status_code == 422
    assert error.value.reason == "INVALID_PARAM"


@pytest.mark.parametrize("with_result", [False, True])
def test_unstorable_tool_arguments_report_the_original_call_message(with_result):
    call = {
        "id": "call",
        "type": "function",
        "function": {"name": "read", "arguments": "raw\x00value"},
    }
    messages = [
        {"role": "user", "content": "Read a file"},
        {"role": "assistant", "tool_calls": [call]},
    ]
    if with_result:
        messages.append({"role": "tool", "tool_call_id": "call", "content": "File read"})

    with pytest.raises(AddRequestError, match="message 2 tool_calls contains a NUL") as error:
        _normalize(messages)

    assert error.value.status_code == 422
    assert error.value.reason == "INVALID_PARAM"


def test_speaker_fields_are_not_read():
    """role_id, role_name and experience_notes belong to the retired multi-member design:
    they are neither stored nor part of the source fingerprint; content is kept whole."""
    note = "<experience_note>Run the migration before the deploy.</experience_note>"
    plain = [
        {"role": "user", "content": "Start"},
        {"role": "assistant", "content": f"Done. {note}"},
    ]
    speaker = [
        {**plain[0], "role_id": "member\x00", "role_name": "Ann"},
        {**plain[1], "experience_notes": [{"note": "nested\x00"}]},
    ]
    now = datetime.now(timezone.utc)
    (turn,) = normalize_turns(plain, "task", now)
    assert normalize_turns(speaker, "task", now) == [turn]
    assert turn[1]["content"] == f"Done. {note}"
    assert not {"role_id", "role_name", "experience_notes"} & set(turn[1])


def test_role_less_parts_from_memory_content_and_doc_path_are_ignored():
    """APIADDRequest turns memory_content / doc_path into role-less parts appended to
    messages; personal memory reads them, project acceptance skips them."""
    (turn,) = _normalize(
        [
            {"role": "user", "content": "Ship it"},
            {"type": "text", "text": "legacy memory_content"},
            {"type": "file", "file": {"path": "/tmp/doc.md"}},
        ]
    )
    assert [m["content"] for m in turn] == ["Ship it"]
    with pytest.raises(AddRequestError, match="project trajectory"):
        _normalize([{"type": "text", "text": "only legacy content"}])


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-11-19T10:00:00Z", "2026-11-19T10:00:00+00:00"),
        ("2026-11-19t10:00:00z", "2026-11-19T10:00:00+00:00"),
        ("2026-11-19 10:00:00+08:00", "2026-11-19T02:00:00+00:00"),
        ("2026-11-19T10:00:00.123456789-05:30", "2026-11-19T15:30:00.123456+00:00"),
        ("2026-11-19T10:00:00.5", "2026-11-19T02:00:00.500000+00:00"),  # naive: +08:00
        ("2026-11-19T10:00:00.123Z", "2026-11-19T10:00:00.123000+00:00"),  # milliseconds
        ("2026-11-19T10:00:00.1234567Z", "2026-11-19T10:00:00.123456+00:00"),  # truncated
        ("2026-11-19T10:00:00,25Z", "2026-11-19T10:00:00.250000+00:00"),  # ISO comma
        ("2026-11-19T10:00:00+0800", "2026-11-19T02:00:00+00:00"),  # compact offset
    ],
)
def test_chat_time_accepts_rfc3339_date_times_and_stores_utc(monkeypatch, value, expected):
    monkeypatch.setenv("PROJECT_MEMORY_NAIVE_TZ", "+08:00")
    (turn,) = _normalize([{"role": "user", "content": "Ship", "chat_time": value}])
    assert turn[0]["chat_time"].isoformat() == expected


@pytest.mark.parametrize(
    ("zone", "value", "expected"),
    [
        ("Asia/Shanghai", "2026-12-01T08:00:00", "2026-12-01T00:00:00+00:00"),
        ("America/New_York", "2026-07-01T08:00:00", "2026-07-01T12:00:00+00:00"),
    ],
)
def test_naive_chat_time_uses_the_deployed_time_zone(monkeypatch, zone, value, expected):
    monkeypatch.setenv("PROJECT_MEMORY_NAIVE_TZ", zone)
    (turn,) = _normalize([{"role": "user", "content": "Ship", "chat_time": value}])
    assert turn[0]["chat_time"].isoformat() == expected


@pytest.mark.parametrize(
    "value",
    [
        "昨天",
        "3 days ago",
        "2026-11-19",
        "2026-11-19T10:00",
        "20261119T100000Z",
        "2026-11-19T10:00:00+08:00:00",
        "2026-11-19T10:00:60Z",
        "2026-13-01T00:00:00Z",
        "2026-11-19T24:00:00Z",
        " 2026-11-19T10:00:00Z",
        1_700_000_000,
    ],
)
def test_chat_time_rejects_anything_but_a_date_time(value):
    with pytest.raises(AddRequestError, match="chat_time") as error:
        _normalize([{"role": "user", "content": "Ship", "chat_time": value}])
    assert (error.value.status_code, error.value.reason) == (422, "INVALID_PARAM")


def test_missing_chat_time_is_the_acceptance_time():
    now = datetime(2026, 11, 19, 1, 2, 3, tzinfo=timezone.utc)
    (turn,) = normalize_turns([{"role": "user", "content": "Ship", "chat_time": ""}], "t", now)
    assert turn[0]["chat_time"] == now


def test_request_messages_are_ordered_by_chat_time_then_input_position():
    """message_seq follows chat_time; equal times keep the caller's order. Tool calls pair on
    the input order before the sort."""
    call = {"id": "call", "type": "function", "function": {"name": "read", "arguments": "{}"}}
    turns = _normalize(
        [
            {"role": "assistant", "message_id": "a", "content": "Done",
             "chat_time": "2026-11-19T10:00:03Z"},
            {"role": "user", "message_id": "u", "content": "Read it",
             "chat_time": "2026-11-19T10:00:00Z"},
            {"role": "assistant", "message_id": "c", "tool_calls": [call],
             "chat_time": "2026-11-19T10:00:01Z"},
            {"role": "tool", "message_id": "r", "tool_call_id": "call", "content": "text",
             "chat_time": "2026-11-19T10:00:01Z"},
        ]
    )  # fmt: skip
    (turn,) = turns
    assert [m["message_id"] for m in turn] == ["u", "c", "r", "a"]
    assert turn[1]["tool_calls"] == [call]
    assert turn[2]["tool_calls"] is None


def _parts(*parts, role="user"):
    (turn,) = _normalize([{"role": role, "message_id": "m", "content": list(parts)}])
    return turn[0]


def test_image_and_file_parts_are_registered_as_attachments_not_content():
    pixel = "data:image/png;base64,iVBORw0KGgo="
    message = _parts(
        {"type": "text", "text": "See the screenshot"},
        {"type": "image_url", "image_url": {"url": "https://cdn.example/a.png"}},
        {"type": "image_url", "image_url": {"url": pixel, "detail": "low"}},
        {"type": "image_url", "image_url": {"url": "images/local.jpg"}},
        {"type": "file", "file": {"file_data": "# Design\nUse the queue.", "filename": "d.md"}},
        {"type": "file", "file": {"file_data": "https://files.example/spec.pdf"}},
        {"type": "file", "file": {"file_id": "file-123", "filename": "upload.pdf"}},
        {"type": "input_audio", "input_audio": {"data": "UklGRg==", "format": "wav"}},
        {"type": "text", "text": "and the spec"},
    )
    assert message["content"] == "See the screenshot\nand the spec"
    got = [
        (a["part_index"], a["type"], a["status"], a.get("url"), a.get("text"))
        for a in message["attachments"]
    ]
    assert got == [
        (1, "image", "pending", "https://cdn.example/a.png", None),
        (2, "image", "pending", pixel, None),
        (3, "image", "unsupported", "images/local.jpg", None),
        (4, "file", "done", None, "# Design\nUse the queue."),
        (5, "file", "pending", "https://files.example/spec.pdf", None),
        (6, "file", "unsupported", None, None),
        (7, "file", "unsupported", None, None),
    ]
    file_done, upload = message["attachments"][3], message["attachments"][5]
    assert (file_done["inline_text"], file_done["filename"]) == ("# Design\nUse the queue.", "d.md")
    assert (upload["file_id"], upload["filename"]) == ("file-123", "upload.pdf")
    assert message["attachments"][6]["error"] == "input_audio is not supported"


def test_a_message_of_attachments_only_is_valid_and_hashes_its_references():
    image = {"type": "image_url", "image_url": {"url": "https://cdn.example/a.png"}}
    message = _parts(image)
    assert (message["content"], message["attachments"][0]["status"]) == ("", "pending")
    # A single part as content is one attachment too.
    (turn,) = _normalize([{"role": "user", "message_id": "m", "content": image}])
    assert message_fingerprint(turn[0]) == message_fingerprint(message)
    other = _parts({"type": "image_url", "image_url": {"url": "https://cdn.example/b.png"}})
    assert message_fingerprint(other) != message_fingerprint(message)
    # Parse results written back later do not change the fingerprint.
    parsed = {**message, "attachments": [{**message["attachments"][0], "status": "done",
                                          "text": "A chart", "attempt": 1}]}  # fmt: skip
    assert message_fingerprint(parsed) == message_fingerprint(message)
    text_only = _parts({"type": "text", "text": "hi"})
    assert message_fingerprint({**text_only, "attachments": []}) == message_fingerprint(text_only)


def test_request_keeps_one_turn_with_multiple_users_and_a_standalone_tool_result():
    (turn,) = _normalize(
        [
            {"role": "user", "message_id": "u1", "content": "Start"},
            {
                "role": "tool",
                "message_id": "result",
                "tool_call_id": "previous-call",
                "content": "Result",
            },
            {"role": "user", "message_id": "u2", "content": "Follow up"},
        ]
    )
    assert [row["message_id"] for row in turn] == ["u1", "result", "u2"]
    assert turn[1]["tool_calls"] is None


def test_a_tool_reply_without_output_is_accepted():
    """A tool reply is identified by tool_call_id, not by its text: exec_command can succeed
    without printing anything, so empty output must not reject the request."""
    call = {
        "id": "call",
        "type": "function",
        "function": {"name": "exec_command", "arguments": '{"command":"mkdir out"}'},
    }
    (turn,) = _normalize(
        [
            {"role": "user", "message_id": "u", "content": "Create the directory"},
            {"role": "assistant", "message_id": "a", "tool_calls": [call]},
            {"role": "tool", "message_id": "r", "tool_call_id": "call", "content": ""},
        ]
    )
    result = turn[-1]
    assert (result["message_id"], result["tool_call_id"], result["content"]) == ("r", "call", "")
    assert turn[1]["tool_calls"] == [call]


@pytest.mark.parametrize("role", ["user", "assistant", "system"])
def test_a_message_without_text_or_calls_is_still_rejected(role):
    with pytest.raises(AddRequestError, match="message content cannot be empty"):
        _normalize([{"role": "user", "content": "Start"}, {"role": role, "content": ""}])


def test_partially_timed_batch_keeps_the_member_before_their_reply():
    now = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)
    (messages,) = normalize_turns(
        [
            {"role": "user", "content": "Check the rollout."},
            {"role": "assistant", "content": "Paused.", "chat_time": "2026-12-10T09:10:00Z"},
            {"role": "user", "content": "Resume it.", "chat_time": "2026-12-10T09:20:00Z"},
            {"role": "assistant", "content": "Resumed."},
        ],
        "task",
        now,
    )
    assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant"]
    assert messages[0]["chat_time"] == messages[-1]["chat_time"] == now
