"""An Add may carry the start, middle, end, or several Turns of a session."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from memos.project_memory.add_acceptance import AddAcceptance, CloseRules
from memos.project_memory.add_queue.steps import SegmentStep, StepContext
from memos.project_memory.add_vectors import SourceVectors
from tests.project_memory import test_add_segment
from tests.project_memory.helpers import drain, task_status


add_store = test_add_segment.add_store
space = test_add_segment.space
ASK = {"role": "user", "content": "Check export."}
CALL = {
    "role": "assistant",
    "content": "Checking.",
    "tool_calls": [
        {"id": "c", "type": "function", "function": {"name": "test", "arguments": "{}"}}
    ],
}
RESULT = {"role": "tool", "tool_call_id": "c", "content": "passed"}
ANSWER = {"role": "assistant", "content": "Export works."}


def _add(accept, task, *messages, session="chat", spaces=("s",), user="member", agent=None):
    return accept.accept(
        SimpleNamespace(
            task_id=task,
            user_id=user,
            session_id=session,
            space_ids=list(spaces),
            info={"related_id": agent},
            messages=list(messages),
        )
    )


def _seqs(receipt):
    return list(dict.fromkeys(row.turn_seq for row in receipt.rows))


def test_session_fragments_reach_s1_as_one_turn_and_keep_task_ranges(add_store, project_db, space):
    now = datetime.now(timezone.utc)

    def upload(task, *messages):
        # Workers may change between requests. Each gap is below the timeout, the sum is not.
        nonlocal now
        now += timedelta(seconds=59)
        return _add(AddAcceptance(add_store, clock=lambda: now), task, *messages)

    upload("before", {"role": "user", "content": "Write docs."}, ANSWER)
    upload("ask", ASK)
    upload("call", CALL)
    (result,) = upload("tool", {"role": "system", "content": "hidden"}, RESULT).rows
    assert result.tool_name == "test" and result.prefix.endswith("tool=test")
    last = upload("answer", ANSWER, ASK, ANSWER)
    assert [row.turn_seq for row in last.rows] == [2, 3, 3]
    accept = AddAcceptance(add_store, db=project_db)
    accept.close_open(space)
    calls = []
    step = SegmentStep(
        project_db, StepContext(add_store, test_add_segment._judge({"t1"}, calls=calls))
    )
    assert drain(project_db, [step]) == 1
    ((_, state),) = calls
    assert len(state["turns"]) == 3
    assert state["turns"][1]["member"] == ASK["content"]
    assert state["turns"][1]["agent"] == "Checking.\nExport works."
    first, second = test_add_segment._jobs(add_store)
    assert first["task_ids"] == ["before"]
    assert second["task_ids"] == ["ask", "call", "tool", "answer"]
    assert second["organize_result"]["task_ranges"] == {
        "ask": [3, 3],
        "call": [4, 4],
        "tool": [6, 6],
        "answer": [7, 9],
    }
    episode = add_store.load_episode(second["episode_id"])
    assert [m["turn_seq"] for m in episode["messages"]] == [2, 2, 2, 2, 3, 3]
    assert [m["origin_task_id"] for m in episode["messages"]] == [
        "ask",
        "call",
        "tool",
        "answer",
        "answer",
        "answer",
    ]
    assert (
        "[turn 2]\nMember: Check export.\nTools: test({}) → passed\nAgent: Checking.\nExport works."
        in episode["content"]
    )
    for task in second["task_ids"]:
        metrics = task_status(add_store, project_db, task)["memory_views"]["project"]["metrics"]
        (timeline,) = metrics["episodes"]
        assert (timeline["turns"], timeline["task_turns"]) == (2, 2 if task == "answer" else 1)


@pytest.mark.parametrize("gap,expected", [(59.999, 1), (60, 2), (61, 2)])
def test_turn_expiry_uses_last_acceptance_and_is_independent_of_episode_idle(
    add_store, project_db, space, gap, expected
):
    now = datetime.now(timezone.utc)
    accept = AddAcceptance(add_store, clock=lambda: now, db=project_db)
    _add(accept, "ask", ASK)
    now += timedelta(seconds=40)
    _add(accept, "call", CALL)
    now += timedelta(seconds=gap / 2)
    _add(accept, "unrelated", ASK, session="another")
    now += timedelta(seconds=gap / 2)
    assert _seqs(_add(accept, "reply", {**ANSWER, "chat_time": "2000-01-01T00:00:00Z"})) == [
        expected
    ]
    (eid,) = accept.close_open(space, "chat")
    assert len(add_store.load_episode(eid)["turns"]) == expected


def test_user_and_final_answer_end_continuation_and_flush_seals_the_tail(
    add_store, project_db, space
):
    accept = AddAcceptance(add_store, db=project_db)
    assert _seqs(_add(accept, "one", ASK, ANSWER, ASK)) == [1, 2]
    assert _seqs(_add(accept, "two", {"role": "assistant", "content": "[输出]\npassed"})) == [2]
    assert _seqs(_add(accept, "three", ANSWER)) == [2]
    assert _seqs(_add(accept, "extra", ANSWER)) == [3]
    assert _seqs(_add(accept, "four", ASK)) == [4]
    assert _seqs(_add(accept, "five", ASK, CALL)) == [5]
    accept.close_open(space)
    assert _seqs(_add(accept, "late", RESULT, ANSWER)) == [6]


@pytest.mark.parametrize("change", [{"user": "other"}, {"agent": "other"}, {"spaces": ["s"]}])
def test_incomplete_turn_cannot_cross_visibility_or_caller(add_store, space, change):
    with add_store.transaction() as cur:
        cur.execute("INSERT INTO spaces (id, project_id, space_name) VALUES ('b', 'p', 'B')")
    accept = AddAcceptance(add_store)
    _add(accept, "ask", ASK, spaces=["s", "b"])
    assert _seqs(_add(accept, "call", CALL, spaces=["b", "s"])) == [1]
    assert _seqs(_add(accept, "reply", ANSWER, **{"spaces": ["s", "b"], **change})) == [2]


def test_continuation_writes_only_the_final_turn_vector_on_every_row(add_store, project_db, space):
    vectors = SourceVectors(add_store, project_db, test_add_segment._embedder)
    accept = AddAcceptance(add_store)
    vectors.write(_add(accept, "ask", ASK).rows)
    assert not test_add_segment._turns(add_store)[0]["embedded"]
    vectors.write(_add(accept, "answer", ANSWER).rows)
    with add_store.transaction(readonly=True) as cur:
        cur.execute("""SELECT turn_seq, turn_embedding::text AS vec, embed_attempt
                       FROM messages ORDER BY message_seq""")
        rows = cur.fetchall()
    assert [row["turn_seq"] for row in rows] == [1, 1]
    assert [row["embed_attempt"] for row in rows] == [1, 1]
    skeleton = "Member: Check export.\nAgent: Export works."
    assert rows[0]["vec"] == rows[1]["vec"] == f"[1,{len(skeleton)},0.5]"


@pytest.mark.parametrize(
    "rules,reason",
    [(CloseRules(max_turns=1), "turn_count"), (CloseRules(max_characters=10), "volume")],
)
def test_budget_waits_for_final_answer_and_resets_on_tool_traffic(
    add_store, project_db, space, rules, reason
):
    now = datetime.now(timezone.utc)
    accept = AddAcceptance(add_store, rules, db=project_db, clock=lambda: now)
    for task, message in (("ask", ASK), ("call", CALL), ("tool", RESULT)):
        assert not _add(accept, task, message).closed_episode_ids
        (job,) = test_add_segment._jobs(add_store)
        assert job["stage"] == 0 and job["close_due_time"] == now + timedelta(seconds=60)
        now += timedelta(seconds=59)
    (eid,) = _add(accept, "answer", ANSWER).closed_episode_ids
    episode = add_store.load_episode(eid)
    assert episode["close_reason"] == reason
    assert [turn["message_count"] for turn in episode["turns"]] == [4]


@pytest.mark.parametrize("next_action", ["timer", "late_reply", "new_user"])
def test_expiry_or_next_user_releases_budget_without_losing_fragments(
    add_store, project_db, space, next_action
):
    now = datetime.now(timezone.utc) - timedelta(minutes=2)
    accept = AddAcceptance(add_store, CloseRules(max_turns=1), db=project_db, clock=lambda: now)
    assert not _add(accept, "ask", ASK).closed_episode_ids
    if next_action == "timer":
        (eid,) = accept.close_due()
        assert not accept.close_due()
    elif next_action == "late_reply":
        now += timedelta(seconds=60)
        late = _add(accept, "late", ANSWER)
        assert _seqs(late) == [2]
        eid = late.closed_episode_ids[0]
    else:
        (eid,) = _add(accept, "next", ASK).closed_episode_ids
    episode = add_store.load_episode(eid)
    assert episode["task_ids"] == ["ask"]
    assert episode["close_reason"] == "turn_count"


def test_fragments_do_not_count_as_new_turns_and_can_finish_before_next_qa(add_store, space):
    accept = AddAcceptance(add_store, CloseRules(max_turns=2))
    assert not _add(accept, "ask", ASK).closed_episode_ids
    assert not _add(accept, "call", CALL).closed_episode_ids
    assert not _add(accept, "result", RESULT).closed_episode_ids
    (eid,) = _add(accept, "answer", ANSWER, ASK, ANSWER, ASK).closed_episode_ids
    episode = add_store.load_episode(eid)
    assert [turn["message_count"] for turn in episode["turns"]] == [4, 2]
    assert episode["task_ranges"]["answer"] == [4, 6]
    assert [job["stage"] for job in test_add_segment._jobs(add_store)] == [1, 0]


@pytest.mark.parametrize(
    "rules,reason",
    [(CloseRules(wait_seconds=30), "max_wait"), (CloseRules(idle_seconds=30), "idle")],
)
def test_only_a_continuation_can_use_the_grace_period_past_the_episode_deadline(
    add_store, space, rules, reason
):
    now = datetime.now(timezone.utc)
    accept = AddAcceptance(add_store, rules, clock=lambda: now)
    _add(accept, "first", ASK)
    _add(accept, "second", ASK, session="continued")
    now += timedelta(seconds=35)
    (eid,) = _add(accept, "new", ASK, ANSWER).closed_episode_ids
    episode = add_store.load_episode(eid)
    assert episode["close_reason"] == reason and episode["task_ids"] == ["first"]
    reply = _add(accept, "end", ANSWER, session="continued")
    assert _seqs(reply) == [1]
    assert bool(reply.closed_episode_ids) == (reason == "max_wait")


def test_concurrent_tool_results_share_the_same_turn(add_store, project_db, space):
    accept = AddAcceptance(add_store, db=project_db)
    call = CALL["tool_calls"][0]
    _add(accept, "ask", ASK, {**CALL, "tool_calls": [call, {**call, "id": "d"}]})

    def upload(call_id):
        return _add(accept, call_id, {**RESULT, "tool_call_id": call_id})

    with ThreadPoolExecutor(max_workers=2) as pool:
        receipts = list(pool.map(upload, ("c", "d")))
    assert [_seqs(receipt) for receipt in receipts] == [[1], [1]]
    assert _seqs(_add(accept, "end", ANSWER)) == [1]
    (eid,) = accept.close_open(space)
    episode = add_store.load_episode(eid)
    assert [turn["message_count"] for turn in episode["turns"]] == [5]
    assert [m["message_seq"] for m in episode["messages"]] == [1, 2, 3, 4, 5]
    assert set(episode["task_ids"]) == {"ask", "c", "d", "end"}


def test_backfill_embeds_expired_turn_without_closing_its_episode(add_store, project_db, space):
    now = datetime.now(timezone.utc) - timedelta(seconds=61)
    accept = AddAcceptance(add_store, clock=lambda: now, db=project_db)
    vectors = SourceVectors(add_store, project_db, test_add_segment._embedder)
    _add(accept, "ask", ASK)
    assert not accept.close_due()
    assert project_db.list_pending_turns() == [("p", "chat", 1)]
    assert vectors.backfill() == 2
    assert test_add_segment._turns(add_store)[0]["embedded"]
    assert test_add_segment._jobs(add_store)[0]["stage"] == 0


@pytest.mark.parametrize("seal", ["partial_flush", "other_space"])
def test_shared_turn_is_ready_when_it_can_no_longer_continue(add_store, project_db, space, seal):
    with add_store.transaction() as cur:
        cur.execute(
            "INSERT INTO spaces (id, project_id, space_name) VALUES ('b', 'p', 'B'), ('c', 'p', 'C')"
        )
    accept = AddAcceptance(add_store, db=project_db)
    vectors = SourceVectors(add_store, project_db, test_add_segment._embedder)
    vectors.write(_add(accept, "ask", ASK, spaces=["s", "b"]).rows)
    assert not project_db.list_pending_turns()
    if seal == "partial_flush":
        accept.close_open("s")
    else:
        _add(accept, "next", ASK, spaces=["c"])
    assert project_db.list_pending_turns() == [("p", "chat", 1)]
    vectors.backfill()
    assert test_add_segment._turns(add_store)[0]["embedded"]


def test_continuation_changes_one_version_and_clears_legacy_vectors(add_store, project_db, space):
    accept = AddAcceptance(add_store, db=project_db)
    vectors = SourceVectors(add_store, project_db, test_add_segment._embedder)

    def versions():
        with add_store.transaction(readonly=True) as cur:
            cur.execute("SELECT id, xmin::text AS version FROM messages")
            return {r["id"]: r["version"] for r in cur.fetchall()}

    vectors.write(_add(accept, "ask", ASK, CALL).rows)
    before = versions()
    vectors.write(_add(accept, "result", RESULT).rows)
    after = versions()
    assert len(before) > 1
    assert sum(after[key] != version for key, version in before.items()) == 1
    # An older worker may already have projected a partial Turn.
    project_db.set_turn_vectors(None, {("p", "chat", 1): [1, 2, 3]})
    _add(accept, "more", CALL)
    with add_store.transaction(readonly=True) as cur:
        cur.execute("""SELECT count(*) AS stale FROM messages WHERE turn_embedding IS NOT NULL
                       OR turn_embed_attempt <> 0 OR turn_embed_status <> 'pending'""")
        assert cur.fetchone()["stale"] == 0
