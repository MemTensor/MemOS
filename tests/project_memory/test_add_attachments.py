"""Background parsing of message attachments (Add 05): fake parsers, real PostgreSQL."""

from __future__ import annotations

import json

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from memos.project_memory.add_acceptance import AddAcceptance
from memos.project_memory.add_attachments import (
    MAX_ATTEMPTS,
    AttachmentParseError,
    AttachmentParser,
    ensure_attachments,
    markdown_file_parser,
    vision_image_parser,
)
from tests.project_memory import test_add_store


add_store = test_add_store.add_store

IMAGE = {"type": "image_url", "image_url": {"url": "https://cdn.example/chart.png"}}
FILE = {"type": "file", "file": {"file_data": "https://files.example/spec.md", "filename": "s.md"}}


def _accept(store, *parts, task="t1", text="Look at this chart", session=None):
    with store.transaction() as cursor:
        cursor.execute(
            """INSERT INTO spaces (id, project_id, space_name) VALUES ('space', 'project', 'S')
               ON CONFLICT DO NOTHING"""
        )
    request = SimpleNamespace(
        task_id=task,
        user_id="member",
        space_ids=["space"],
        session_id=session,
        messages=[
            {
                "role": "user",
                "message_id": f"{task}-m",
                "content": [{"type": "text", "text": text}, *parts],
            }
        ],
    )
    return AddAcceptance(store).accept(request)


def _attachments(store, message_id="t1-m"):
    """The message's attachments and text, rebuilt from its rows."""
    from memos.project_dbs.message_rows import ROW_COLUMNS, rebuild_messages

    with store.transaction(readonly=True) as cursor:
        cursor.execute(
            f"""SELECT {", ".join(ROW_COLUMNS)} FROM messages WHERE message_id = %s
                ORDER BY chunk_seq""",
            (message_id,),
        )
        (message,) = rebuild_messages(cursor.fetchall())
    return message["attachments"], message["content"]


def _placeholder_id(store, message_id="t1-m", index=0):
    with store.transaction(readonly=True) as cursor:
        cursor.execute(
            """SELECT id FROM messages WHERE message_id = %s AND source_path = %s""",
            (message_id, f"/attachments/{index}/text"),
        )
        return cursor.fetchone()["id"]


def _parser(store, image=None, file=None, **kwargs):
    calls = []

    def fake_image(url, context):
        calls.append(("image", url, context))
        return image(url, context) if image else "A bar chart of p95 latency"

    def fake_file(url, filename):
        calls.append(("file", url, filename))
        return file(url, filename) if file else ("# Spec\nUse the queue.", [{"page": 1}])

    return AttachmentParser(store, image=fake_image, file=fake_file, **kwargs), calls


def test_agent_image_uses_the_turn_user_request_as_context(add_store):
    _accept(add_store, task="setup")
    AddAcceptance(add_store).accept(
        SimpleNamespace(
            task_id="diagram",
            user_id="member",
            space_ids=["space"],
            session_id="charts",
            messages=[
                {"role": "user", "message_id": "ask", "content": "Draw a latency chart."},
                {
                    "role": "assistant",
                    "message_id": "answer",
                    "content": [{"type": "text", "text": "Here is the chart."}, IMAGE],
                },
            ],
        )
    )
    parser, calls = _parser(add_store)
    assert parser.parse_messages("project", "charts", ["answer"]) == 1
    assert calls[0][2] == "Draw a latency chart."


def test_pending_attachments_are_parsed_and_written_back(add_store):
    accepted = _accept(add_store, IMAGE, FILE)
    before, content = _attachments(add_store)
    parser, calls = _parser(add_store)
    assert parser.parse_messages("project", "task:t1", ["t1-m"]) == 2
    after, content_after = _attachments(add_store)
    assert content_after == content
    image, file = after
    assert (image["status"], image["text"], image["attempt"]) == (
        "done",
        "A bar chart of p95 latency",
        1,
    )
    assert image.get("error") is None
    assert (file["status"], file["text"], file["locations"]) == (
        "done",
        "# Spec\nUse the queue.",
        [{"page": 1}],
    )
    assert image["url"] == before[0]["url"] and image["update_time"]
    # The vision call sees the message's surrounding text.
    assert calls == [
        ("image", "https://cdn.example/chart.png", "Look at this chart"),
        ("file", "https://files.example/spec.md", "s.md"),
    ]
    assert accepted.task_id == "t1"
    # Nothing is pending any more.
    assert parser.parse_messages("project", "task:t1", ["t1-m"]) == 0


def test_failures_retry_up_to_three_attempts_then_fail(add_store):
    _accept(add_store, IMAGE)

    def broken(url, context):
        raise AttachmentParseError("vision model unavailable")

    parser, _ = _parser(add_store, image=broken)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        parser.parse_messages("project", "task:t1", ["t1-m"])
        (item,), _ = _attachments(add_store)
        assert item["attempt"] == attempt
        assert item["error"] == "vision model unavailable"
        assert item["status"] == ("failed" if attempt == MAX_ATTEMPTS else "pending")
    assert parser.parse_messages("project", "task:t1", ["t1-m"]) == 0


def test_write_back_is_conditional_on_the_claimed_attempt(add_store):
    """A claim in flight is not taken by another parser; a stale one is taken over, and the
    late result of the first claim is dropped."""
    _accept(add_store, IMAGE)
    clock = [datetime(2026, 11, 19, tzinfo=timezone.utc)]
    first, _ = _parser(add_store, clock=lambda: clock[0], claim_seconds=60)
    row_id = _placeholder_id(add_store)
    assert first.claim(row_id, attempt=0) == 1
    second, calls = _parser(add_store, clock=lambda: clock[0], claim_seconds=60)
    assert second.parse_messages("project", "task:t1", ["t1-m"]) == 0  # in flight
    assert calls == []
    clock[0] += timedelta(seconds=61)
    assert second.parse_messages("project", "task:t1", ["t1-m"]) == 1  # stale: taken over
    assert not first.finish(row_id, attempt=1, fields={"status": "done", "text": "late"})
    (item,), _ = _attachments(add_store)
    assert (item["status"], item["text"], item["attempt"]) == (
        "done",
        "A bar chart of p95 latency",
        2,
    )


def test_ensure_attachments_parses_what_an_episode_still_waits_for(add_store):
    accepted = _accept(add_store, IMAGE)
    (episode_id,) = accepted.closed_episode_ids
    parser, _ = _parser(add_store)
    ensure_attachments(None, episode_id)  # no parser: nothing to do
    assert _attachments(add_store)[0][0]["status"] == "pending"
    ensure_attachments(parser, episode_id)
    assert _attachments(add_store)[0][0]["status"] == "done"
    loaded = add_store.load_episode(episode_id)["messages"][0]["attachments"]
    assert loaded[0]["text"] == "A bar chart of p95 latency"

    # Best effort: a broken store never fails the stage.
    class Broken:
        def ensure_episode(self, episode_id):
            raise RuntimeError("database down")

    ensure_attachments(Broken(), episode_id)


def test_background_submit_parses_after_acceptance(add_store):
    _accept(add_store, IMAGE)
    parser, _ = _parser(add_store, threads=1)
    parser.submit("project", "task:t1", ["t1-m"])
    parser.close(wait=True)
    assert _attachments(add_store)[0][0]["status"] == "done"


@pytest.mark.parametrize("background", [True, False])
def test_attachment_retries_reach_terminal_state_without_another_submission(add_store, background):
    accepted = _accept(add_store, IMAGE, session="open" if background else None)

    def broken(url, context):
        raise AttachmentParseError("vision model unavailable")

    parser, calls = _parser(add_store, image=broken)
    if background:
        assert not accepted.closed_episode_ids
        parser.submit("project", "open", ["t1-m"])
        parser.close(wait=True)
    else:
        (episode_id,) = accepted.closed_episode_ids
        assert parser.ensure_episode(episode_id) == 0

    (item,), _ = _attachments(add_store)
    assert len(calls) == MAX_ATTEMPTS
    assert (item["status"], item["attempt"]) == ("failed", MAX_ATTEMPTS)


class _VisionLLM:
    def __init__(self, reply):
        self.reply = reply
        self.messages = None

    def generate(self, messages, **kwargs):
        self.messages = messages
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


@pytest.mark.parametrize("context", ["看看这个图表", "Check this chart", ""])
def test_vision_image_parser_reuses_the_image_parser_prompt(context):
    reply = json.dumps(
        {
            "summary": "Latency dashboard",
            "memory list": [{"key": "p95", "value": "p95 latency is 120 ms", "tags": []}],
        }
    )
    llm = _VisionLLM(reply)
    text = vision_image_parser(llm)("https://cdn.example/chart.png", context)
    assert text == "Latency dashboard\np95 latency is 120 ms"
    prompt, image = llm.messages[0]["content"]
    assert "language of the user's input" in prompt["text"]
    assert "memory_type" in prompt["text"]
    assert "every tag" in prompt["text"]
    assert "English request" in prompt["text"] and "Chinese request" in prompt["text"]
    assert prompt["text"].index("User request:") < prompt["text"].index("Check each item")
    if context:
        assert prompt["text"].count(context) == 1
    assert not any("一" <= c <= "龥" for c in prompt["text"].replace(context, ""))
    assert image["image_url"]["url"] == "https://cdn.example/chart.png"

    for failing in (_VisionLLM(RuntimeError("down")), _VisionLLM("")):
        with pytest.raises(AttachmentParseError):
            vision_image_parser(failing)("https://cdn.example/chart.png", "")
    with pytest.raises(AttachmentParseError):
        vision_image_parser(llm)("images/local.png", "")
    with pytest.raises(AttachmentParseError):
        vision_image_parser(None)("https://cdn.example/chart.png", "")


def test_markdown_file_parser_reuses_the_file_content_parser(monkeypatch):
    from memos.mem_reader.read_multi_modal.file_content_parser import FileContentParser

    def handle(self, url, filename):
        if "down" in url:
            return f"[File URL download failed: {url}]", None, False
        return "# Spec", None, True

    monkeypatch.setattr(FileContentParser, "_handle_url", handle)
    parse = markdown_file_parser()
    assert parse("https://files.example/spec.md", "spec.md") == "# Spec"
    with pytest.raises(AttachmentParseError):
        parse("https://down.example/spec.md", None)


def test_plugin_picks_the_vision_model_like_the_reader(monkeypatch):
    from memos.llms.factory import LLMFactory
    from memos.project_memory.plugin import CommunityProjectMemoryPlugin

    plugin = CommunityProjectMemoryPlugin()
    reader_llm, project_llm = object(), object()
    monkeypatch.setattr(LLMFactory, "from_config", lambda config: reader_llm)
    plugin.context = {"shared": {}, "configs": {}}
    assert plugin._vision_llm(project_llm) is project_llm
    image_config = SimpleNamespace(backend="openai")
    plugin.context["configs"]["mem_reader_config"] = SimpleNamespace(
        config=SimpleNamespace(image_parser_llm=image_config)
    )
    assert plugin._vision_llm(project_llm) is reader_llm
    plugin.context["shared"]["project_vision_llm"] = "override"
    assert plugin._vision_llm(project_llm) == "override"


def test_a_last_attempt_that_died_ends_failed(add_store):
    """The third attempt was claimed and its parser died: once the claim is stale the
    attachment fails for good instead of a fourth attempt."""
    _accept(add_store, IMAGE)
    clock = [datetime(2026, 11, 19, tzinfo=timezone.utc)]
    parser, calls = _parser(add_store, clock=lambda: clock[0], claim_seconds=60)
    row_id = _placeholder_id(add_store)
    with add_store.transaction() as cursor:
        cursor.execute("""UPDATE messages SET attachment = attachment || '{"attempt": 3}'::jsonb""")
    assert parser.claim(row_id, attempt=3) == 4
    clock[0] += timedelta(seconds=61)
    assert parser.parse_messages("project", "task:t1", ["t1-m"]) == 0
    (item,), _ = _attachments(add_store)
    assert (item["status"], item["error"]) == ("failed", "exhausted")
    assert calls == []


@pytest.mark.parametrize("reply", ['{"private-answer"', ValueError("private-provider-message")])
def test_vision_attachment_failures_have_a_scoped_redacted_log(reply, caplog):
    from memos.context.context import get_model_log_fields

    seen = []

    class Vision(_VisionLLM):
        def generate(self, messages, **kwargs):
            seen.append(get_model_log_fields().copy())
            return super().generate(messages, **kwargs)

    with caplog.at_level("INFO"), pytest.raises(AttachmentParseError):
        vision_image_parser(Vision(reply))("https://example.org/private-image", "private-context")
    assert "private-" not in caplog.text and "ImageParser" in caplog.text
    assert seen[0]["scope"] == "attachment.image" and not get_model_log_fields()


def test_file_download_does_not_log_signed_url(monkeypatch, caplog):
    from memos.context.context import get_model_log_fields

    def fail(url, **kwargs):
        raise ConnectionError(url)

    monkeypatch.setattr("requests.get", fail)
    with caplog.at_level("INFO"), pytest.raises(AttachmentParseError):
        markdown_file_parser()("https://example.org/data?query=private-url", "sample.md")
    assert "private-" not in caplog.text and "ConnectionError" in caplog.text
    assert not get_model_log_fields()


def test_attachment_write_takes_conversation_before_row_like_turn_continuation(
    add_store, monkeypatch
):
    from memos.project_memory import add_attachments

    _accept(add_store, IMAGE, session="chat")
    parser, _ = _parser(add_store)
    row_id = _placeholder_id(add_store)
    assert parser.claim(row_id, attempt=0) == 1
    lock = add_attachments.lock_add_key
    checked = []

    def before_lock(*args):
        # A concurrent Add can already hold the conversation lock at this point.
        # It must still be free to invalidate the old Turn vector on the placeholder.
        with add_store.transaction() as other:
            other.execute("SELECT id FROM messages WHERE id=%s FOR UPDATE NOWAIT", (row_id,))
            checked.append(other.fetchone()["id"])
        lock(*args)

    monkeypatch.setattr(add_attachments, "lock_add_key", before_lock)
    assert parser.finish(row_id, attempt=1, fields={"status": "done"}, text="Chart")
    assert checked == [row_id]
