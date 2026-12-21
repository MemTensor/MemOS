"""S1 (SegmentStep) on PostgreSQL: one Add request is one Turn; a work switch splits."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest

from memos.project_dbs.item import AddStage, add_outcome
from memos.project_dbs.message_rows import ROW_COLUMNS, rebuild_messages
from memos.project_memory.add_acceptance import AddAcceptance
from memos.project_memory.add_queue.steps import SegmentStep, StepContext
from memos.project_memory.add_turns import turn_skeleton
from memos.project_memory.extract.reading import reading_turns
from memos.project_memory.judge import Answer, ModelError
from tests.project_memory import test_add_store
from tests.project_memory.helpers import drain, model_hub


add_store = test_add_store.add_store


@pytest.fixture
def space(add_store):
    with add_store.transaction() as cursor:
        cursor.execute("INSERT INTO spaces (id, project_id, space_name) VALUES ('s', 'p', 'S')")
    return "s"


def _accept(acceptance, task, *texts, conversation="chat", tag=None):
    ids = tag or task
    return acceptance.accept(
        SimpleNamespace(
            task_id=task,
            user_id=f"user-{task}",
            space_ids=["s"],
            session_id=conversation,
            messages=[
                message
                for i, text in enumerate(texts)
                for message in (
                    {"message_id": f"{ids}:{i}", "role": "user", "content": text},
                    {"message_id": f"{ids}:{i}:a", "role": "assistant", "content": "ok " + text},
                )
            ],
        )
    )


def _judge(switch=(), continues="yes", calls=None):
    """Switch answers per question key ("t1", ...) and the continuation answer."""

    def judge(scope, state, questions):
        if calls is not None:
            calls.append((scope, state))
        if scope == "episode.switch":
            return {q: Answer(q, "yes" if q in switch else "no") for q in questions}
        return {q: Answer(q, continues) for q in questions}

    hub = model_hub()
    hub.judge.side_effect = judge
    return hub


def _embedder(texts):
    return [[1.0, float(len(text)), 0.5] for text in texts]


def _jobs(store):
    with store.transaction(readonly=True) as cursor:
        cursor.execute(
            """SELECT j.*, e.message_seq_start, e.message_seq_end, e.previous_episode_id AS ep_prev
               FROM add_jobs j JOIN episodes e ON e.id = j.episode_id
               ORDER BY e.message_seq_start"""
        )
        rows = cursor.fetchall()
    for row in rows:  # not a column: derived the way item.add_outcome does
        row["outcome"] = add_outcome(row["stage"], row["topic_ids"], row["drafts"]).value
    return rows


def _turns(store):
    """The Turns of the messages rows: their first message id, messages and rule skeleton."""
    columns = ", ".join(ROW_COLUMNS)
    with store.transaction(readonly=True) as cursor:
        cursor.execute(
            f"""SELECT {columns}, turn_embedding IS NOT NULL AS embedded
                FROM messages ORDER BY conversation_key, turn_seq, message_seq, chunk_seq"""
        )
        rows = cursor.fetchall()
    grouped: dict[tuple[str, int], list[dict]] = {}
    for row in rows:
        grouped.setdefault((row["conversation_key"], row["turn_seq"]), []).append(row)
    turns = []
    for group in grouped.values():
        messages = rebuild_messages(group)
        turns.append(
            {
                "turn_id": messages[0]["message_id"],
                "message_ids": [message["message_id"] for message in messages],
                "content": turn_skeleton(messages),
                "embedded": all(row["embedded"] for row in group),
            }
        )
    return turns


def test_reused_message_ids_keep_separate_turns(add_store, project_db, space):
    acceptance = AddAcceptance(add_store, db=project_db)
    _accept(acceptance, "first", "Export", tag="same")
    _accept(acceptance, "second", "Login migration", tag="same")
    (eid,) = acceptance.close_open(space)
    episode = add_store.load_episode(eid)
    assert [t["task_id"] for t in episode["turns"]] == ["first", "second"]
    assert [len(t) for t in reading_turns(episode["messages"])] == [2, 2]
    metrics = acceptance.status("first", "user-first")["memory_views"]["project"]["metrics"]
    assert metrics["episodes"][0]["share"] == round(15 / (15 + 33), 6)


def test_split_moves_only_the_matching_turn_when_message_ids_repeat(add_store, project_db, space):
    acceptance = AddAcceptance(add_store, db=project_db)
    _accept(acceptance, "first", "Export", tag="same")
    _accept(acceptance, "second", "Login migration", tag="same")
    acceptance.close_open(space)
    step = SegmentStep(project_db, StepContext(add_store, _judge({"t1"}), embedder=_embedder))
    assert drain(project_db, [step]) == 1
    assert [
        [e["detail"]["task_id"] for e in job["stage_events"] if e["event"] == "turn"]
        for job in _jobs(add_store)
    ] == [["first"], ["second"]]


def test_each_user_message_opens_a_turn_and_a_switch_splits(add_store, project_db, space):
    calls = []
    acceptance = AddAcceptance(add_store, db=project_db)
    _accept(acceptance, "t1", "Fix the export.", "And its retry.")
    _accept(acceptance, "t2", "Now the docs.")
    _accept(acceptance, "t3", "Docs: add the index.")
    (episode_id,) = acceptance.close_open("s")
    step = SegmentStep(
        project_db, StepContext(add_store, _judge({"t2"}, calls=calls), embedder=_embedder)
    )
    assert drain(project_db, [step]) == 1

    # Every user message opens a Turn; the assistant messages continue it.
    turns = _turns(add_store)
    assert [(t["turn_id"], t["message_ids"]) for t in turns] == [
        ("t1:0", ["t1:0", "t1:0:a"]),
        ("t1:1", ["t1:1", "t1:1:a"]),
        ("t2:0", ["t2:0", "t2:0:a"]),
        ("t3:0", ["t3:0", "t3:0:a"]),
    ]
    assert turns[0]["content"].startswith("成员：Fix the export.")
    # Turn vectors belong to the fast path after acceptance, not to S1.
    assert not any(t["embedded"] for t in turns)
    ((scope, state),) = calls  # no previous Episode: only the switch question
    assert scope == "episode.switch" and len(state["turns"]) == 4

    first, second = _jobs(add_store)
    assert first["episode_id"] == episode_id
    assert (first["message_seq_start"], first["message_seq_end"], first["stage"]) == (1, 4, 2)
    assert (second["message_seq_start"], second["message_seq_end"], second["stage"]) == (5, 8, 2)
    assert second["ep_prev"] == episode_id
    assert first["task_ids"] == ["t1"] and second["task_ids"] == ["t2", "t3"]
    assert second["user_id"] == "user-t2"
    assert first["organize_result"]["task_ranges"] == {"t1": [1, 4]}
    assert second["organize_result"]["task_ranges"] == {"t2": [5, 6], "t3": [7, 8]}
    assert set(second["organize_result"]["task_owners"]) == {"t2", "t3"}
    assert first["organize_result"]["close"]["reason"] == "work_switch"
    assert second["organize_result"]["close"]["reason"] == "idle"
    assert first["organize_result"]["boundary"]["continues_previous"] is False
    assert second["organize_result"]["boundary"]["switch"] is True
    assert first["lease_token"] is None and first["attempt"] == 0

    # Each Task's status follows its own Episode; Turn sizes moved with the Turns.
    assert acceptance.status("t2", "user-t2")["status"] == "running"
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute(
            """SELECT episode_id, value->>'event' AS event, value->'detail' AS detail
               FROM add_jobs CROSS JOIN LATERAL jsonb_array_elements(stage_events) WITH ORDINALITY
               ORDER BY episode_id, ordinality"""
        )
        events = cursor.fetchall()
    by_episode = {}
    for row in events:
        by_episode.setdefault(row["episode_id"], []).append(row)
    assert [(r["detail"]["turn_id"], r["detail"]["message_id"])
            for r in by_episode[second["episode_id"]] if r["event"] == "turn"
            ] == [("turn:3", "t2:0"), ("turn:4", "t3:0")]  # fmt: skip
    assert [r["event"] for r in by_episode[episode_id] if r["event"] != "turn"] == [
        "opened", "closed", "claimed", "stage_done"
    ]  # fmt: skip
    done = by_episode[episode_id][-1]["detail"]
    assert done["next_stage"] == "extract" and done["label"] == "segment"
    # A split-off Episode skips S1: it waits for S2.
    assert project_db.claim_job(AddStage.SEGMENT, timedelta(seconds=5)) is None


def test_a_split_inside_a_task_keeps_every_later_task(add_store, project_db, space):
    """A work switch inside task t2's range must not drop the tasks that only appear after it
    from the split-off Episode's task_ids: get/status looks a Task up by that column."""
    acceptance = AddAcceptance(add_store, db=project_db)
    _accept(acceptance, "t1", "Fix the export.")
    _accept(acceptance, "t2", "The export retries twice.")
    _accept(acceptance, "t2", "Export: cap the retries.", tag="t2b")
    _accept(acceptance, "t3", "Docs: add the index.")
    _accept(acceptance, "t4", "CI: pin the runner.")
    (episode_id,) = acceptance.close_open("s")
    step = SegmentStep(project_db, StepContext(add_store, _judge({"t2"}), embedder=_embedder))
    assert drain(project_db, [step]) == 1

    first, second = _jobs(add_store)
    assert first["episode_id"] == episode_id
    assert (first["message_seq_start"], first["message_seq_end"]) == (1, 4)
    assert (second["message_seq_start"], second["message_seq_end"]) == (5, 10)
    assert first["task_ids"] == ["t1", "t2"]
    assert first["organize_result"]["task_ranges"] == {"t1": [1, 2], "t2": [3, 4]}
    # t2 spans the split, so it alone would survive a filter against the first segment.
    assert second["task_ids"] == ["t2", "t3", "t4"]
    assert second["organize_result"]["task_ranges"] == {
        "t2": [5, 6],
        "t3": [7, 8],
        "t4": [9, 10],
    }
    assert set(second["organize_result"]["task_owners"]) == {"t2", "t3", "t4"}
    # Every Task of the conversation is still found by get/status.
    assert [acceptance.status(f"t{i}", f"user-t{i}")["status"] for i in (1, 2, 3, 4)] == [
        "running",
        "running",
        "running",
        "running",
    ]


def test_continuation_compares_with_the_previous_episode(add_store, project_db, space):
    calls = []
    acceptance = AddAcceptance(add_store, db=project_db)
    step = SegmentStep(project_db, StepContext(add_store, _judge(continues="no", calls=calls)))
    _accept(acceptance, "t1", "Fix the export.")
    acceptance.close_open("s")
    drain(project_db, [step])
    _accept(acceptance, "t2", "Now the docs.")
    (second,) = acceptance.close_open("s")
    drain(project_db, [step])
    # The previous Episode is not extracted yet: its last Turn stands in for its summary.
    assert [scope for scope, _ in calls] == ["episode.boundary"]
    assert calls[0][1]["previous"]["summary"] == "成员：Fix the export.\nAgent：ok Fix the export."
    job = next(row for row in _jobs(add_store) if row["episode_id"] == second)
    assert job["organize_result"]["boundary"] == {
        "starts": [0], "continues_previous": False, "judged": True, "reasons": []
    }  # fmt: skip
    assert len(_turns(add_store)) == 2 and not any(t["embedded"] for t in _turns(add_store))


def test_continuation_outage_is_retried_then_assumes_continuity(add_store, project_db, space):
    acceptance = AddAcceptance(add_store, db=project_db)
    hub = model_hub()
    hub.judge.side_effect = ModelError("judge down")

    def embed(_texts):
        raise RuntimeError("embedder down")

    step = SegmentStep(project_db, StepContext(add_store, hub, embedder=embed))
    _accept(acceptance, "t1", "Fix the export.")
    acceptance.close_open("s")
    drain(project_db, [step])
    _accept(acceptance, "t2", "More on the export.")
    (second,) = acceptance.close_open("s")
    # Two failed tries are counted; the third falls back instead of failing the Episode.
    assert drain(project_db, [step]) == 3
    job = next(row for row in _jobs(add_store) if row["episode_id"] == second)
    assert (job["stage"], job["outcome"], job["attempt"]) == (2, "pending", 0)
    assert job["organize_result"]["warnings"] == ["BOUNDARY_MODEL_UNAVAILABLE"]
    assert job["organize_result"]["boundary"]["continues_previous"] is True
    assert job["organize_result"]["boundary"]["judged"] is False
    # The Turns are kept without vectors when the embedder is down.
    assert [t["embedded"] for t in _turns(add_store)] == [False, False]
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute(
            """SELECT value->'detail'->>'next_stage' AS next, value->'detail'->>'error' AS error
               FROM add_jobs CROSS JOIN LATERAL jsonb_array_elements(stage_events) WITH ORDINALITY
               WHERE episode_id = %s AND value->>'event' = 'stage_done'
               ORDER BY ordinality""",
            (second,),
        )
        assert [(r["next"], r["error"]) for r in cursor.fetchall()] == [
            ("retry_wait", "ModelError"), ("retry_wait", "ModelError"), ("extract", None)
        ]  # fmt: skip
