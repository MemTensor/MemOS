from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from memos.project_dbs.item import AddStage
from memos.project_memory.add_acceptance import AddAcceptance, AddRequestError, CloseRules
from memos.project_memory.add_commit import _advance_formation
from tests.project_memory import test_add_store
from tests.project_memory.helpers import task_status


add_store = test_add_store.add_store


def _jobs(store):
    with store.transaction(readonly=True) as cursor:
        cursor.execute(
            """SELECT j.episode_id, j.stage, e.previous_episode_id, j.close_due_time,
                      j.previous_episode_id AS job_previous
               FROM add_jobs j JOIN episodes e ON e.id = j.episode_id
               ORDER BY e.message_seq_start, j.space_id"""
        )
        return cursor.fetchall()


def _spaces(store, *names):
    with store.transaction() as cursor:
        for name in names:
            cursor.execute(
                "INSERT INTO spaces (id, project_id, space_name) VALUES (%s, %s, %s)",
                (name, "project-a", name),
            )


def _request(task_id, message_id, *, spaces=None, conversation_id="chat", text="Ship the text"):
    return SimpleNamespace(
        project_id="project-a",
        task_id=task_id,
        user_id="member-a",
        space_ids=spaces or ["space-a"],
        session_id=conversation_id,
        messages=[{"role": "user", "message_id": message_id, "content": text}],
    )


def test_acceptance_can_commit_during_formation_clock_update(add_store):
    _spaces(add_store, "space-a")
    now = datetime.now(timezone.utc)
    accept = AddAcceptance(add_store)
    with ThreadPoolExecutor(1) as pool, add_store.transaction() as cur:
        _advance_formation(cur, "space-a", now)
        # The new task must be durable before Formation releases its row lock.
        submitted = pool.submit(accept.accept, _request("task-a", "message-a"))
        assert submitted.result(timeout=3).task_id == "task-a"
        cur.execute("SELECT count(*) AS n FROM add_jobs WHERE space_id = 'space-a'")
        assert cur.fetchone()["n"] == 1
    assert add_store.read_space("space-a")["last_formation_time"] == now


def test_formation_clock_can_advance_during_acceptance(add_store):
    _spaces(add_store, "space-a")
    now = datetime.now(timezone.utc)

    def clock():
        # Add holds its Space lock here. Use another connection to update that Space.
        with add_store.transaction() as cur:
            cur.execute("SET LOCAL lock_timeout = '1s'")
            _advance_formation(cur, "space-a", now)
        return now

    AddAcceptance(add_store, clock=clock).accept(_request("task-a", "message-a"))
    assert add_store.read_space("space-a")["last_formation_time"] == now


@pytest.mark.parametrize("operation", ["clear_space", "delete_space"])
def test_space_removal_still_waits_for_acceptance(add_store, project_db, monkeypatch, operation):
    from psycopg2.errors import LockNotAvailable

    _spaces(add_store, "space-a")
    remove = getattr(project_db, operation)
    lock = project_db._lock_space

    def bounded_lock(cur, space_id, *, exclusive):
        cur.execute("SET LOCAL lock_timeout = '150ms'")
        return lock(cur, space_id, exclusive=exclusive)

    monkeypatch.setattr(project_db, "_lock_space", bounded_lock)

    def clock():
        # No Episode has been inserted yet, so only the acceptance lock protects the Space.
        with pytest.raises(LockNotAvailable):
            remove("space-a")
        return datetime.now(timezone.utc)

    AddAcceptance(add_store, clock=clock).accept(_request("task-a", "message-a"))
    assert len(_jobs(add_store)) == 1
    remove("space-a")
    assert not _jobs(add_store)


def test_multispace_acceptance_dedup_status_and_reopen(add_store, project_db):
    _spaces(add_store, "space-a", "space-b")
    clock = [datetime(2026, 11, 19, 0, 0, tzinfo=timezone.utc)]
    accept = AddAcceptance(add_store, clock=lambda: clock[0], db=project_db)
    first = _request("task-a", "message-a", spaces=["space-a", "space-b"])
    assert accept.accept(first).closed_episode_ids == []
    assert task_status(add_store, project_db, "task-a")["status"] == "completed"
    assert task_status(add_store, project_db, "unknown-task") is None

    # A re-delivery is stored again: no Task is matched and no message is deduplicated.
    assert (
        accept.accept(_request("replay", "message-a", spaces=first.space_ids)).task_id == "replay"
    )
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT COUNT(*) AS count FROM messages")
        assert cursor.fetchone()["count"] == 2
        cursor.execute("SELECT COUNT(*) AS count FROM episodes")
        assert cursor.fetchone()["count"] == 2
        cursor.execute("SELECT message_seq FROM messages ORDER BY message_seq")
        assert [row["message_seq"] for row in cursor.fetchall()] == [1, 2]

    # The storage closes due Episodes by the database clock.
    with add_store.transaction() as cursor:
        cursor.execute("UPDATE add_jobs SET close_due_time = now() - interval '1 second'")
    due = accept.close_due()
    assert len(due) == 2
    assert accept.close_due() == []
    # Closing the Episode queues its work: stage 1 is running until S1..S4 finish.
    active = task_status(add_store, project_db, "task-a")
    assert active["status"] == "running"
    assert active["memory_views"]["project"]["open_episode_messages"] == 0
    assert {add_store.load_episode(eid)["close_reason"] for eid in due} == {"idle"}
    clock[0] += timedelta(minutes=15)

    accept.accept(_request("task-b", "message-b"))
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT episode_id FROM add_jobs WHERE space_id = 'space-a' AND stage = 0")
        episode_id = cursor.fetchone()["episode_id"]
    reopened = add_store.load_episode(episode_id)
    assert reopened["owner_task_id"] == "task-b"
    assert reopened["previous"]["space_id"] == "space-a"
    assert reopened["previous"]["id"] in due
    assert [m["origin_task_id"] for m in reopened["messages"]] == ["task-b"]
    assert [m["origin_task_id"] for m in reopened["previous"]["messages"]] == [
        "task-a", "replay"]  # fmt: skip
    assert (reopened["message_seq_start"], reopened["previous"]["message_seq_end"]) == (3, 2)
    (job,) = [row for row in _jobs(add_store) if row["episode_id"] == episode_id]
    assert job["job_previous"] == job["previous_episode_id"] == reopened["previous"]["id"]


def test_status_counts_stored_messages_not_sequence_holes(add_store, project_db):
    _spaces(add_store, "space-a")
    accept = AddAcceptance(add_store, db=project_db)
    accept.accept(
        SimpleNamespace(
            project_id="project-a",
            task_id="task",
            user_id="member-a",
            space_ids=["space-a"],
            session_id="chat",
            messages=[
                {"role": "user", "message_id": "ask", "content": "Ship the text"},
                {"role": "system", "message_id": "system", "content": "Synthetic instruction."},
                {"role": "assistant", "message_id": "reply", "content": "Shipped."},
            ],
        )
    )
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT message_id FROM messages ORDER BY message_seq")
        assert [row["message_id"] for row in cursor.fetchall()] == ["ask", "reply"]
    project = task_status(add_store, project_db, "task")["memory_views"]["project"]
    assert project["open_episode_messages"] == 2


@pytest.mark.parametrize("due", [True, False], ids=["timer", "flush"])
def test_segment_claim_waits_for_the_close_event(add_store, project_db, monkeypatch, due):
    _spaces(add_store, "space-a")
    accept = AddAcceptance(add_store, db=project_db)
    accept.accept(_request("task-a", "message-a"))
    if due:
        with add_store.transaction() as cursor:
            cursor.execute("UPDATE add_jobs SET close_due_time = now() - interval '1 second'")
    close_method = "close_due_episodes" if due else "close_open_episodes"
    close = getattr(project_db, close_method)

    def claim_after_storage_close(*args, **kwargs):
        result = close(*args, **kwargs)
        assert project_db.claim_job(AddStage.SEGMENT, timedelta(minutes=5)) is None
        return result

    monkeypatch.setattr(project_db, close_method, claim_after_storage_close)
    closed = accept.close_due() if due else accept.close_open("space-a")
    job = project_db.claim_job(AddStage.SEGMENT, timedelta(minutes=5))
    assert closed == [job.episode_id]
    assert [event.event for event in job.stage_events] == ["opened", "turn", "closed", "claimed"]
    assert job.organize_result.close["reason"] == "idle"


def test_acceptance_writes_the_queue_layout_without_a_model(add_store, project_db):
    """Jobs open at stage 0 with no domains; closing moves them to stage 1 (SEGMENT)."""
    with add_store.transaction() as cursor:
        # A Space without domains: Add does not need any.
        cursor.execute(
            "INSERT INTO spaces (id, project_id, space_name) VALUES ('bare', 'project-a', 'B')"
        )
    accept = AddAcceptance(add_store, CloseRules(max_turns=2), db=project_db)
    assert not hasattr(accept, "judge")
    first = _request("t1", "m1", spaces=["bare"])
    first.domains = ["not-registered"]  # ignored
    assert accept.accept(first).closed_episode_ids == []
    (job,) = _jobs(add_store)
    assert (job["stage"], job["previous_episode_id"]) == (0, None)
    assert job["job_previous"] is None
    assert job["close_due_time"] is not None
    second = _request("t2", "m2", spaces=["bare"])
    second.messages.append({"role": "assistant", "content": "Done."})
    (closed,) = accept.accept(second).closed_episode_ids
    (job,) = _jobs(add_store)
    assert (job["episode_id"], job["stage"], job["close_due_time"]) == (closed, 1, None)
    assert add_store.load_episode(closed)["close_reason"] == "turn_count"
    accept.accept(_request("t3", "m3", spaces=["bare"]))
    second = _jobs(add_store)[1]
    assert (second["stage"], second["previous_episode_id"]) == (0, closed)
    assert accept.close_open("bare") == [second["episode_id"]]
    assert add_store.load_episode(second["episode_id"])["close_reason"] == "idle"
    assert [row["stage"] for row in _jobs(add_store)] == [1, 1]
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT COUNT(*) AS count FROM messages")
        assert cursor.fetchone()["count"] == 4
        cursor.execute("SELECT turn_seq FROM messages ORDER BY message_seq")
        assert [row["turn_seq"] for row in cursor.fetchall()] == [1, 2, 2, 3]


def test_a_request_without_a_conversation_id_closes_once_at_its_last_message(add_store, project_db):
    _spaces(add_store, "space-a")
    accept = AddAcceptance(add_store, db=project_db)
    messages = []
    for index in range(3):
        messages.append({"role": "user", "message_id": f"u{index}", "content": f"Turn {index}"})
        messages.append(
            {"role": "assistant", "message_id": f"a{index}", "content": f"Reply {index}"}
        )
    receipt = accept.accept(
        SimpleNamespace(
            project_id="project-a",
            task_id="task-a",
            user_id="member-a",
            space_ids=["space-a"],
            session_id=None,
            messages=messages,
        )
    )
    (episode_id,) = receipt.closed_episode_ids
    episode = add_store.load_episode(episode_id)
    assert (episode["message_seq_start"], episode["message_seq_end"]) == (1, 6)
    assert episode["close_reason"] == "no_conversation"
    assert [job["episode_id"] for job in _jobs(add_store)] == [episode_id]


def test_redelivery_with_changed_content_is_a_new_message_and_no_conversation_closes(
    add_store, project_db
):
    _spaces(add_store, "space-a", "space-b")
    accept = AddAcceptance(add_store, db=project_db)
    request = _request("task-a", "message-a", conversation_id=None)
    receipt = accept.accept(request)
    assert len(receipt.closed_episode_ids) == 1
    assert (
        add_store.load_episode(receipt.closed_episode_ids[0])["close_reason"] == "no_conversation"
    )
    changed = _request("task-a", "message-a", conversation_id=None, text="Changed input")
    accept.accept(changed)  # no re-delivery dedup: stored as another message
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT content FROM messages ORDER BY message_seq")
        assert [row["content"] for row in cursor.fetchall()] == ["Ship the text", "Changed input"]
    with pytest.raises(AddRequestError) as missing:
        accept.accept(_request("task-b", "message-b", spaces=["space-a", "missing"]))
    assert missing.value.reason == "SPACE_NOT_FOUND"
    assert task_status(add_store, project_db, "task-b") is None


def test_concurrent_delivery_of_one_message_is_stored_twice(add_store):
    _spaces(add_store, "space-a", "space-b")
    accept = AddAcceptance(add_store)
    concurrent_requests = [
        _request(name, "message-a", spaces=["space-b", "space-a"]) for name in ("task-a", "task-b")
    ]
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(accept.accept, concurrent_requests))
    assert {result.task_id for result in results} == {"task-a", "task-b"}
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT COUNT(*) AS count FROM messages")
        assert cursor.fetchone()["count"] == 2


def test_a_redelivery_gets_its_own_task(add_store):
    _spaces(add_store, "space-a")
    accept = AddAcceptance(add_store)
    assert accept.accept(_request("original", "message-a")).task_id == "original"
    replay = _request("different-id", "message-a")
    replay.domains = ["new-work"]  # domains play no part in Add
    assert accept.accept(replay).task_id == "different-id"


def test_closed_at_turn_count_and_a_mixed_task_redelivery_stores_again(add_store):
    _spaces(add_store, "space-a")
    accept = AddAcceptance(add_store, CloseRules(max_turns=2))
    first = _request("task-a", "message-a")
    second = _request("task-b", "message-b", text="Agree with that decision")
    second.messages.append({"role": "assistant", "content": "Done."})
    assert accept.accept(first).closed_episode_ids == []
    closed = accept.accept(second).closed_episode_ids
    episode = add_store.load_episode(closed[0])
    assert episode["close_reason"] == "turn_count"
    assert [turn["task_id"] for turn in episode["turns"]] == ["task-a", "task-b"]
    assert episode["task_ranges"] == {"task-a": [1, 1], "task-b": [2, 3]}
    assert episode["task_ids"] == ["task-a", "task-b"]
    replay = _request("task-c", "unused")
    replay.messages = first.messages + second.messages
    assert accept.accept(replay).task_id == "task-c"  # all messages are stored again
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT COUNT(*) AS count FROM messages")
        assert cursor.fetchone()["count"] == 6


def test_same_source_text_can_be_a_new_message_and_a_redelivery_stores_again(add_store):
    _spaces(add_store, "space-a")
    accept = AddAcceptance(add_store)
    original = _request("task-a", "message-a")
    original.messages.append({"role": "assistant", "message_id": "reply", "content": "OK"})
    accept.accept(original)
    accept.accept(original)  # stored again: no re-delivery dedup
    another = _request("task-b", "message-b")
    accept.accept(another)
    assert another.messages[0]["content"] == original.messages[0]["content"]
    partial = _request("task-c", "message-a")
    accept.accept(partial)
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT COUNT(*) AS count FROM messages")
        assert cursor.fetchone()["count"] == 6


def test_preserves_assistant_tool_link_and_full_original_output(add_store):
    _spaces(add_store, "space-a")
    accept = AddAcceptance(add_store)
    request = _request("task-a", "message-a", conversation_id=None)
    raw_output = "output line\n" * 20_000
    request.messages.extend(
        [
            {
                "role": "assistant",
                "content": "<memos_context>hidden</memos_context>调用工具",
                "message_id": "call-message",
                "tool_calls": [
                    {
                        "id": "call",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path":"x.py"}'},
                    }
                ],
            },
            {
                "role": "tool",
                "message_id": "output-message",
                "tool_call_id": "call",
                "content": raw_output,
            },
        ]
    )
    episode = add_store.load_episode(accept.accept(request).closed_episode_ids[0])
    _, call, output = episode["messages"]
    assert call["content"] == request.messages[1]["content"]
    assert output["message_id"] == "output-message"
    assert output["tool_calls"] is None
    assert call["tool_calls"] == [
        {
            "id": output["tool_call_id"],
            "type": "function",
            "function": {"name": "read_file", "arguments": '{"path":"x.py"}'},
        }
    ]
    assert output["content"] == raw_output


def test_accepts_nul_in_tool_output_and_stores_each_field_as_rows(add_store):
    _spaces(add_store, "space-a")
    accept = AddAcceptance(add_store)
    request = _request("task-a", "message-a", conversation_id=None)
    call = {"id": "call", "type": "function", "function": {"name": "read", "arguments": "{}"}}
    output = {
        "role": "tool",
        "message_id": "output-message",
        "tool_call_id": "call",
        "content": "prefix\x00suffix",
    }
    request.messages.extend([{"role": "assistant", "tool_calls": [call]}, output])

    receipt = accept.accept(request)
    episode = add_store.load_episode(receipt.closed_episode_ids[0])
    saved = episode["messages"][-1]
    assert saved["message_id"] == "output-message"
    assert saved["tool_call_id"] == "call"
    assert saved["content"] == r"prefix\x00suffix"

    with add_store.transaction(readonly=True) as cursor:
        cursor.execute(
            """SELECT role, source_path, tool_name, embed_status FROM messages
               ORDER BY chunk_seq"""
        )
        assert [tuple(row.values()) for row in cursor.fetchall()] == [
            ("user", "/content", None, "pending"),
            ("assistant", "/tool_calls/0/function/arguments", "read", "skipped"),
            ("tool", "/content", "read", "pending"),
        ]


def test_accepts_a_tool_reply_without_output(add_store):
    """An empty tool reply still belongs to its task and references its call."""
    _spaces(add_store, "space-a")
    accept = AddAcceptance(add_store)
    request = _request("task-a", "message-a", conversation_id=None)
    request.messages.extend(
        [
            {
                "role": "assistant",
                "message_id": "call-message",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call",
                        "type": "function",
                        "function": {
                            "name": "exec_command",
                            "arguments": '{"command":"mkdir out"}',
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "message_id": "output-message",
                "tool_call_id": "call",
                "content": "",
            },
        ]
    )

    (closed,) = accept.accept(request).closed_episode_ids
    episode = add_store.load_episode(closed)
    assert [message["message_id"] for message in episode["messages"]] == [
        "message-a",
        "call-message",
        "output-message",
    ]
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT role, source_path, tool_name FROM messages ORDER BY chunk_seq")
        assert [tuple(row.values()) for row in cursor.fetchall()] == [
            ("user", "/content", None),
            ("assistant", "/tool_calls/0/function/arguments", "exec_command"),
            ("tool", "/content", "exec_command"),
        ]


def test_keeps_system_source_without_turn_or_anchor_authority(add_store):
    from memos.project_memory.add_extraction import extract_episode

    _spaces(add_store, "space-a")
    accept = AddAcceptance(add_store)
    request = _request("task-a", "message-a", conversation_id=None)
    system = {
        "role": "system",
        "message_id": "system",
        "content": "new task. Reference: src/internal.py",
    }
    request.messages.insert(0, system)
    episode = add_store.load_episode(accept.accept(request).closed_episode_ids[0])
    # A system message stores no row and opens no turn, but takes a message_seq.
    assert [row["role"] for row in episode["messages"]] == ["user"]
    assert [row["message_seq"] for row in episode["messages"]] == [2]
    assert [row["message_id"] for row in episode["messages"]] == ["message-a"]
    assert episode["messages"][0]["turn_id"] == episode["turns"][0]["turn_id"] == "turn:1"
    assert "role_id" not in episode["messages"][0]
    # Anchors come from extraction, which never reads the system context.
    writer = SimpleNamespace(write=lambda *_args: {"episode_summary": "", "drafts": []})
    result = extract_episode(writer, episode, episode["messages"])
    assert result["anchors"] == []
    request.task_id = "system-only"
    request.messages = [system]
    with pytest.raises(AddRequestError) as error:
        accept.accept(request)
    assert error.value.reason == "INVALID_PARAM"


def test_project_comes_from_the_spaces(add_store):
    """project_id is optional: the write lands in the Spaces' project; a named project must match."""
    _spaces(add_store, "space-a")
    with add_store.transaction() as cursor:
        cursor.execute(
            "INSERT INTO spaces (id, project_id, space_name) VALUES ('space-x', 'project-x', 'X')"
        )
    accept = AddAcceptance(add_store)

    with pytest.raises(AddRequestError) as error:
        accept.accept(_request("task-a", "message-a", spaces=["space-a", "space-x"]))
    assert (error.value.status_code, error.value.reason) == (422, "INVALID_PARAM")
    with pytest.raises(AddRequestError) as error:
        accept.accept(_request("task-a", "message-a", spaces=["space-x"]))
    assert error.value.reason == "SPACE_NOT_FOUND"
    mixed = _request("task-a", "message-a", spaces=["space-a", "space-x"])
    mixed.project_id = None
    with pytest.raises(AddRequestError) as error:
        accept.accept(mixed)
    assert error.value.reason == "INVALID_PARAM"

    unnamed = _request("task-x", "message-a", spaces=["space-x"])
    unnamed.project_id = None
    accept.accept(unnamed)
    accept.accept(_request("task-a", "message-a"))
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute(
            """SELECT s.project_id, j.space_id FROM add_jobs j JOIN spaces s ON s.id = j.space_id
               ORDER BY j.space_id"""
        )
        assert [(row["project_id"], row["space_id"]) for row in cursor.fetchall()] == [
            ("project-a", "space-a"),
            ("project-x", "space-x"),
        ]
        cursor.execute("SELECT project_id FROM messages ORDER BY project_id")
        assert [row["project_id"] for row in cursor.fetchall()] == ["project-a", "project-x"]


def test_closes_on_budgets_not_on_phrases_or_domains(add_store):
    """A task-switch phrase or another domain set does not close the Episode; budgets do."""
    _spaces(add_store, "space-a")
    accept = AddAcceptance(add_store, CloseRules(max_turns=3))
    assert accept.accept(_request("t1", "m1")).closed_episode_ids == []
    assert accept.accept(_request("t2", "m2", text="换个任务，看看发布")).closed_episode_ids == []
    request = _request("t3", "m3")
    request.domains = ["operations"]
    request.messages.append({"role": "assistant", "message_id": "a3", "content": "Done."})
    (closed,) = accept.accept(request).closed_episode_ids
    episode = add_store.load_episode(closed)
    assert episode["close_reason"] == "turn_count"
    assert [m["message_id"] for m in episode["messages"]] == ["m1", "m2", "m3", "a3"]


def test_a_rowless_message_does_not_split_the_open_episode(add_store):
    """A system message takes a message_seq but stores no row; the next batch still continues
    the Episode's stored range and only messages of another Space may split it."""
    _spaces(add_store, "space-a")
    accept = AddAcceptance(add_store)
    first = _request("task-a", "message-a")
    first.messages.append({"role": "system", "message_id": "context", "content": "context"})
    assert accept.accept(first).closed_episode_ids == []
    # The system message took seq 2 (no row); the user message of the next batch is seq 3.
    assert accept.accept(_request("task-b", "message-b")).closed_episode_ids == []
    (job,) = _jobs(add_store)
    assert (job["stage"], job["previous_episode_id"]) == (0, None)


def test_a_batch_that_starts_with_a_rowless_message_continues_the_open_episode(add_store):
    """A system message at the head of a batch takes the next seq but stores no row; the batch
    still continues the Episode's range and is not another Space's interleaving."""
    _spaces(add_store, "space-a")
    accept = AddAcceptance(add_store)
    assert accept.accept(_request("task-a", "message-a")).closed_episode_ids == []
    second = _request("task-b", "message-b")
    second.messages.insert(0, {"role": "system", "message_id": "context", "content": "context"})
    assert accept.accept(second).closed_episode_ids == []
    (job,) = _jobs(add_store)
    assert (job["stage"], job["previous_episode_id"]) == (0, None)


def test_interleaved_messages_of_another_space_split_the_range(add_store):
    _spaces(add_store, "space-a", "space-b")
    accept = AddAcceptance(add_store)
    accept.accept(_request("t1", "m1", spaces=["space-a"]))
    accept.accept(_request("t2", "m2", spaces=["space-b"]))
    (closed,) = accept.accept(_request("t3", "m3", spaces=["space-a"])).closed_episode_ids
    first = add_store.load_episode(closed)
    assert first["close_reason"] == "interleaved"
    assert (first["message_seq_start"], first["message_seq_end"]) == (1, 1)
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute(
            """SELECT e.message_seq_start, e.message_seq_end, e.previous_episode_id
               FROM add_jobs j JOIN episodes e ON e.id = j.episode_id
               WHERE j.space_id = 'space-a' AND j.stage = 0"""
        )
        assert cursor.fetchone() == {
            "message_seq_start": 3,
            "message_seq_end": 3,
            "previous_episode_id": closed,
        }


def test_a_redelivered_message_takes_a_new_seq_and_agent_is_info_related_id(add_store):
    _spaces(add_store, "space-a")
    accept = AddAcceptance(add_store)
    request = _request("t1", "m1")
    request.info = {"related_id": "codex", "app_id": "app"}
    request.agent_id = "ignored"  # not a project field any more
    accept.accept(request)
    accept.accept(_request("t2", "m2"))
    replay = _request("t3", "m1")
    replay.info = {"related_id": "codex"}
    accept.accept(replay)
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute(
            "SELECT message_id, message_seq, agent_id FROM messages ORDER BY message_seq"
        )
        assert cursor.fetchall() == [
            {"message_id": "m1", "message_seq": 1, "agent_id": "codex"},
            {"message_id": "m2", "message_seq": 2, "agent_id": None},
            {"message_id": "m1", "message_seq": 3, "agent_id": "codex"},
        ]


@pytest.mark.parametrize("session_id", ["", "default_session", None])
def test_session_id_is_the_conversation_and_default_session_is_none(add_store, session_id):
    _spaces(add_store, "space-a")
    accept = AddAcceptance(add_store)
    request = _request("task-a", "message-a", conversation_id=session_id)
    request.conversation_id = "not-a-project-field"
    (closed,) = accept.accept(request).closed_episode_ids
    episode = add_store.load_episode(closed)
    assert episode["conversation_key"] == "task:task-a"
    assert episode["close_reason"] == "no_conversation"
    accept.accept(_request("task-b", "message-b", conversation_id="chat-1"))
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT conversation_key FROM messages ORDER BY conversation_key")
        assert [row["conversation_key"] for row in cursor.fetchall()] == ["chat-1", "task:task-a"]


def test_reserved_task_prefix_is_an_invalid_param(add_store):
    _spaces(add_store, "space-a")
    with pytest.raises(AddRequestError) as error:
        AddAcceptance(add_store).accept(_request("t", "m", conversation_id="task:other"))
    assert (error.value.status_code, error.value.reason) == (422, "INVALID_PARAM")


def test_message_seq_follows_chat_time_and_late_messages_append(add_store):
    """A request's new messages take seqs in chat_time order (ties: input order); a message
    older than the conversation's end is still appended at the end, stored in UTC."""
    _spaces(add_store, "space-a")
    accept = AddAcceptance(add_store)
    request = _request("t1", "late-reply")
    request.messages = [
        {"role": "assistant", "message_id": "reply", "content": "Done",
         "chat_time": "2026-11-19T10:05:00+08:00"},
        {"role": "user", "message_id": "ask", "content": "Do it",
         "chat_time": "2026-11-19T02:00:00Z"},
        {"role": "assistant", "message_id": "same-time", "content": "Also",
         "chat_time": "2026-11-19 10:05:00+08:00"},
    ]  # fmt: skip
    accept.accept(request)
    older = _request("t2", "older")
    older.messages[0]["chat_time"] = "2026-11-18T00:00:00Z"
    accept.accept(older)
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute(
            "SELECT message_id, message_seq, chat_time FROM messages ORDER BY message_seq"
        )
        rows = cursor.fetchall()
    assert [(row["message_id"], row["message_seq"]) for row in rows] == [
        ("ask", 1),
        ("reply", 2),
        ("same-time", 3),
        ("older", 4),
    ]
    assert rows[1]["chat_time"] == datetime(2026, 11, 19, 2, 5, tzinfo=timezone.utc)


def test_relative_chat_time_is_rejected_before_anything_is_stored(add_store):
    _spaces(add_store, "space-a")
    request = _request("t1", "m1")
    request.messages[0]["chat_time"] = "昨天"
    with pytest.raises(AddRequestError) as error:
        AddAcceptance(add_store).accept(request)
    assert (error.value.status_code, error.value.reason) == (422, "INVALID_PARAM")
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT COUNT(*) AS n FROM messages")
        assert cursor.fetchone()["n"] == 0


def test_attachments_are_stored_and_loaded_with_the_episode(add_store):
    _spaces(add_store, "space-a")
    request = _request("t1", "m1", conversation_id=None)
    request.messages[0]["content"] = [
        {"type": "image_url", "image_url": {"url": "https://cdn.example/chart.png"}},
        {"type": "file", "file": {"file_data": "# Notes", "filename": "notes.md"}},
    ]
    (closed,) = AddAcceptance(add_store).accept(request).closed_episode_ids
    (message,) = add_store.load_episode(closed)["messages"]
    assert message["content"] == ""
    assert [(a["type"], a["status"]) for a in message["attachments"]] == [
        ("image", "pending"),
        ("file", "done"),
    ]


def test_memory_tool_result_can_arrive_in_a_later_add_in_the_same_conversation(add_store):
    _spaces(add_store, "space-a")
    accept = AddAcceptance(add_store)
    start = _request("start", "u1")
    start.messages.append(
        {
            "role": "assistant",
            "message_id": "a1",
            "tool_calls": [
                {
                    "id": "mem",
                    "type": "function",
                    "function": {"name": "memos_search", "arguments": '{"query":"tests"}'},
                },
                {
                    "id": "cmd",
                    "type": "function",
                    "function": {"name": "exec_command", "arguments": '{"cmd":"pytest"}'},
                },
            ],
        }
    )
    accept.accept(start)
    second = _request("next", "u2")
    second.messages = [
        {"role": "tool", "message_id": "retrieved", "tool_call_id": "mem", "content": "old result"},
        {"role": "tool", "message_id": "kept", "tool_call_id": "cmd", "content": "tests passed"},
    ]
    assert [(m.tool_name, m.content) for m in accept.accept(second).rows] == [
        ("memos_search", "old result"),
        ("exec_command", "tests passed"),
    ]
    other = _request("other", "u3", conversation_id="different")
    other.messages = second.messages
    assert [m.message_id for m in accept.accept(other).rows] == ["retrieved", "kept"]
    agent = _request("agent", "u4")
    agent.info = {"related_id": "another-agent"}
    agent.messages = second.messages
    assert [m.message_id for m in accept.accept(agent).rows] == ["retrieved", "kept"]


def test_failed_task_waits_for_active_sibling_and_keeps_success(add_store, project_db):
    _spaces(add_store, "space-a", "space-b")
    accept = AddAcceptance(add_store, db=project_db)
    accept.accept(_request("multi", "m", spaces=["space-a", "space-b"]))
    with add_store.transaction() as cur:
        cur.execute("""UPDATE add_jobs SET stage=6,failed_stage=4,
                      error='{"reason":"MODEL_CALL_FAILED"}' WHERE space_id='space-a'""")
        cur.execute("UPDATE add_jobs SET stage=4 WHERE space_id='space-b'")
    assert task_status(add_store, project_db, "multi")["status"] == "running"
    with add_store.transaction() as cur:
        cur.execute("UPDATE add_jobs SET stage=5,topic_ids='{topic_ok}' WHERE space_id='space-b'")
    result = task_status(add_store, project_db, "multi")
    assert result["status"] == "failed"
    assert result["memory_views"]["project"]["memory_ids"] == ["topic_ok"]
    assert result["memory_views"]["project"]["error"]["reason"] == "MODEL_CALL_FAILED"
