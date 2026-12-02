"""PostgreSQL-only: the Episode, message and Turn methods of the Add pipeline, and splitting."""

import threading
import time
import uuid

from datetime import datetime, timedelta, timezone

import pytest

from memos.project_dbs.exceptions import LeaseLostError
from memos.project_dbs.item import AddStage, JsonPart, Turn
from tests.project_dbs.conftest import DIM
from tests.project_dbs.test_add_jobs import LEASE, add_job, job_row


T0 = datetime(2026, 11, 1, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def no_other_jobs(pg_db):
    with pg_db._tx() as cur:
        cur.execute("DELETE FROM project_memory.add_jobs")


@pytest.fixture
def space(pg_db):
    project = f"p_{uuid.uuid4().hex}"
    space, _ = pg_db.create_space(project, "s")
    yield project, space.id
    with pg_db._tx() as cur:
        cur.execute("DELETE FROM project_memory.messages WHERE project_id = %s", (project,))
        cur.execute("DELETE FROM project_memory.turns WHERE project_id = %s", (project,))
    pg_db.delete_space(space.id)


def add_messages(pg_db, project, conversation, seqs, *, role="user"):
    with pg_db._tx() as cur:
        for seq in seqs:
            cur.execute(
                """INSERT INTO project_memory.messages (project_id, conversation_key, message_id,
                       message_seq, role, content, chat_time, accept_time, task_id, content_sha256)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, now(), 't', 'h')""",
                (project, conversation, f"m{seq}", seq, role, f"text {seq}",
                 T0 + timedelta(minutes=seq)),
            )  # fmt: skip


def episode_row(pg_db, episode_id):
    with pg_db._tx() as cur:
        cur.execute(
            """SELECT message_seq_start, message_seq_end, previous_episode_id, episode_summary,
                      embedding IS NOT NULL FROM project_memory.episodes WHERE id = %s""",
            (episode_id,),
        )
        return cur.fetchone()


def test_get_episodes_keeps_the_given_order(pg_db, space):
    _, space_id = space
    a = add_job(pg_db, space_id, AddStage.EXTRACT, conversation="a")
    b = add_job(pg_db, space_id, AddStage.EXTRACT, conversation="b")
    got = pg_db.get_episodes([b, "ep_missing", a, b])
    assert [e.id for e in got] == [b, a]
    assert got[1].space_id == space_id and got[1].conversation_key == "a"
    assert pg_db.get_episodes([]) == []


def test_episode_messages_are_its_range_in_order(pg_db, space):
    project, space_id = space
    add_messages(pg_db, project, "c", [1, 2, 3, 4, 5])
    add_messages(pg_db, f"{project}_other", "c", [2])  # same conversation key, other project
    episode = add_job(pg_db, space_id, AddStage.SEGMENT, conversation="c", start=2)
    with pg_db._tx() as cur:
        cur.execute(
            "UPDATE project_memory.episodes SET message_seq_end = 4 WHERE id = %s", (episode,)
        )
    messages = pg_db.list_episode_messages(episode)
    assert [(m.message_seq, m.project_id) for m in messages] == [(2, project), (3, project),
                                                             (4, project)]  # fmt: skip
    assert pg_db.list_episode_messages("ep_missing") == []
    with pg_db._tx() as cur:
        cur.execute("DELETE FROM project_memory.messages WHERE project_id = %s",
                    (f"{project}_other",))  # fmt: skip


def test_update_episode_writes_and_clears_the_summary(pg_db, space):
    _, space_id = space
    episode = add_job(pg_db, space_id, AddStage.EXTRACT)
    pg_db.update_episode(None, episode, "deploy rollback plan", [1.0] + [0.0] * (DIM - 1))
    assert episode_row(pg_db, episode)[3:] == ("deploy rollback plan", True)
    hits = pg_db.search_episodes_by_fulltext(None, [space_id], "rollback")
    assert [h.episode.id for h in hits] == [episode]  # search reads what was written
    pg_db.update_episode(None, episode, None, None)
    assert episode_row(pg_db, episode)[3:] == (None, False)
    pg_db.update_episode(None, "ep_missing", "x", None)  # nothing happens


def test_upsert_turns_replaces_only_with_a_covering_turn(pg_db, space):
    project, _ = space
    vec = [1.0] + [0.0] * (DIM - 1)
    add_messages(pg_db, project, "c", [1])  # a Turn's id is its first message (foreign key)

    def turn(msg_ids, content):
        return Turn(project_id=project, conversation_key="c", turn_id="m1", message_ids=msg_ids,
                    content=content, embedding=vec)  # fmt: skip

    def stored():
        with pg_db._tx() as cur:
            cur.execute(
                """SELECT message_ids, content, embedding IS NOT NULL FROM project_memory.turns
                   WHERE project_id = %s AND turn_id = 'm1'""",
                (project,),
            )
            return cur.fetchone()

    pg_db.upsert_turns(None, [turn(["m1", "m2"], "q a")])
    assert stored() == (["m1", "m2"], "q a", True)
    pg_db.upsert_turns(None, [turn(["m1", "m2", "m3"], "q a b")])  # the Turn grew
    assert stored() == (["m1", "m2", "m3"], "q a b", True)
    pg_db.upsert_turns(None, [turn(["m1"], "q")])  # a shorter one does not replace it
    assert stored() == (["m1", "m2", "m3"], "q a b", True)
    pg_db.upsert_turns(None, [])


@pytest.fixture
def chain(pg_db, space):
    """A claimed stage-1 Episode over messages 1-6 and an Episode that follows it."""
    project, space_id = space
    add_messages(pg_db, project, "c", range(1, 9))
    current = add_job(pg_db, space_id, AddStage.SEGMENT, conversation="c", start=1)
    with pg_db._tx() as cur:
        cur.execute(
            "UPDATE project_memory.episodes SET message_seq_end = 6 WHERE id = %s", (current,)
        )
    successor = add_job(pg_db, space_id, AddStage.EPISODE_OPEN, conversation="c", start=7,
                        previous=current, close_due="2099-01-01T00:00:00Z")  # fmt: skip
    job = pg_db.claim_job(AddStage.SEGMENT, LEASE)
    assert job.episode_id == current
    (episode,) = pg_db.get_episodes([current])
    return project, space_id, job, episode, successor


def _segment(episode, start, end, previous, episode_id=None):
    return episode.model_copy(
        update={"id": episode_id or episode.id, "message_seq_start": start,
                "message_seq_end": end, "previous_episode_id": previous,
                "first_chat_time": T0 + timedelta(minutes=start),
                "last_chat_time": T0 + timedelta(minutes=end)}
    )  # fmt: skip


def _segment_in_one_transaction(pg_db, job, current, segments, jobs):
    """What the S1 worker does: advance the claimed job, then split, in one transaction."""
    with pg_db.transaction(snapshot=False) as tx:
        pg_db.advance_job(tx, job, AddStage.EXTRACT)
        pg_db.split_episode(tx, current, segments, jobs)


def test_split_episode_writes_the_segments_and_relinks_the_successor(pg_db, chain):
    _, _, job, episode, successor = chain
    n1, n2 = f"ep_{uuid.uuid4().hex}", f"ep_{uuid.uuid4().hex}"
    current = _segment(episode, 1, 2, episode.previous_episode_id)
    segments = [_segment(episode, 3, 4, episode.id, n1), _segment(episode, 5, 6, n1, n2)]
    jobs = [
        job.model_copy(update={"episode_id": n1, "previous_episode_id": episode.id,
                               "task_ids": ["t2"], "user_id": "u2"}),
        job.model_copy(update={"episode_id": n2, "previous_episode_id": n1, "task_ids": ["t3"],
                               "user_id": "u3"}),
    ]  # fmt: skip
    claimed = job.model_copy(
        update={"task_ids": ["t1"], "organize_result": JsonPart.model_validate({"split": True})}
    )
    _segment_in_one_transaction(pg_db, claimed, current, segments, jobs)

    assert [episode_row(pg_db, e)[:3] for e in (episode.id, n1, n2, successor)] == [
        (1, 2, None), (3, 4, episode.id), (5, 6, n1), (7, 7, n2),
    ]  # fmt: skip
    stage, outcome, attempt, token, leased, _, _, organize, *_ = job_row(pg_db, episode.id)
    assert (stage, outcome, attempt, token, leased, organize) == (2, "pending", 0, None, False,
                                                                  {"split": True})  # fmt: skip
    with pg_db._tx() as cur:
        cur.execute(
            """SELECT episode_id, stage, previous_episode_id, task_ids, user_id
               FROM project_memory.add_jobs WHERE episode_id = ANY(%s) ORDER BY stage, task_ids""",
            ([episode.id, n1, n2, successor],),
        )
        rows = cur.fetchall()
    assert rows == [
        (successor, 0, n2, ["t"], "u"),
        (episode.id, 2, None, ["t1"], "u"),
        (n1, 2, episode.id, ["t2"], "u2"),
        (n2, 2, n1, ["t3"], "u3"),
    ]
    assert [m.message_seq for m in pg_db.list_episode_messages(n2)] == [5, 6]


def test_a_lost_lease_rolls_the_split_back(pg_db, chain):
    """advance_job comes first: a lost lease stops the stage before its business writes."""
    _, _, job, episode, _ = chain
    n1 = f"ep_{uuid.uuid4().hex}"
    current = _segment(episode, 1, 3, None)
    segments = [_segment(episode, 4, 6, episode.id, n1)]
    jobs = [job.model_copy(update={"episode_id": n1, "previous_episode_id": episode.id})]
    with pytest.raises(LeaseLostError):
        _segment_in_one_transaction(
            pg_db, job.model_copy(update={"lease_token": "other"}), current, segments, jobs
        )
    with pytest.raises(ValueError):
        pg_db.split_episode(None, current, segments, [])
    assert episode_row(pg_db, episode.id)[:2] == (1, 6)  # nothing was written
    assert job_row(pg_db, episode.id)[0] == 1
    assert pg_db.get_episodes([n1]) == []


def test_stage_writes_roll_back_with_the_advance(pg_db, chain):
    """A failing write after advance_job rolls the advance back too: the job stays claimed."""
    _, _, job, episode, _ = chain
    with pytest.raises(RuntimeError), pg_db.transaction(snapshot=False) as tx:
        pg_db.advance_job(tx, job, AddStage.EXTRACT)
        pg_db.update_episode(tx, episode.id, "summary", None)
        raise RuntimeError("the stage failed after writing")
    assert job_row(pg_db, episode.id)[:4] == (1, "pending", 0, job.lease_token)
    assert episode_row(pg_db, episode.id)[3] is None


def test_upsert_turns_batches_and_rejects_bad_input(pg_db, space):
    project, _ = space
    vec = [1.0] + [0.0] * (DIM - 1)
    add_messages(pg_db, project, "c", range(150))
    turns = [Turn(project_id=project, conversation_key="c", turn_id=f"m{i}", message_ids=[f"m{i}"],
                  content=f"t{i}", embedding=vec) for i in range(150)]  # fmt: skip
    pg_db.upsert_turns(None, turns)  # more than one execute_values page
    with pg_db._tx() as cur:
        cur.execute("SELECT count(*) FROM project_memory.turns WHERE project_id = %s", (project,))
        assert cur.fetchone()[0] == 150
    pg_db.upsert_turns(None, [turns[0].model_copy(update={"embedding": None})])  # same message_ids
    with pg_db._tx() as cur:
        cur.execute(
            """SELECT embedding IS NULL FROM project_memory.turns
               WHERE project_id = %s AND turn_id = 'm0'""",
            (project,),
        )
        assert cur.fetchone()[0] is True  # documented: None clears the vector
    with pytest.raises(ValueError, match="once"):
        pg_db.upsert_turns(None, [turns[1], turns[1]])
    with pytest.raises(ValueError, match="message id"):
        pg_db.upsert_turns(None, [turns[2].model_copy(update={"message_ids": []})])


def _two_way_split(job, episode):
    n1 = f"ep_{uuid.uuid4().hex}"
    current = _segment(episode, 1, 3, episode.previous_episode_id)
    segments = [_segment(episode, 4, 6, episode.id, n1)]
    jobs = [job.model_copy(update={"episode_id": n1, "previous_episode_id": episode.id})]
    return n1, current, segments, jobs


def test_split_relinks_the_successor_job_before_its_episode(pg_db, chain):
    """Acceptance locks the open Episode's job and then updates the Episode; the split must
    take the same order or the two deadlock."""
    _, _, job, episode, successor = chain
    with pg_db._tx() as cur:
        cur.execute(
            "SELECT update_time FROM project_memory.add_jobs WHERE episode_id = %s", (successor,)
        )
        (touched_before,) = cur.fetchone()
    n1, current, segments, jobs = _two_way_split(job, episode)
    conn = pg_db.pool.getconn()
    errors = []
    try:
        with conn.cursor() as acceptance:
            acceptance.execute(
                "SELECT 1 FROM project_memory.add_jobs WHERE episode_id = %s FOR UPDATE",
                (successor,),
            )
            splitter = threading.Thread(
                target=lambda: _record(
                    errors, _segment_in_one_transaction, pg_db, job, current, segments, jobs
                ),
                daemon=True,
            )
            splitter.start()
            time.sleep(0.5)  # the split now waits on the successor's job row
            assert splitter.is_alive()
            acceptance.execute(
                "UPDATE project_memory.episodes SET message_seq_end = 8 WHERE id = %s",
                (successor,),
            )
        conn.commit()
    finally:
        pg_db.pool.putconn(conn)
    splitter.join(10)
    assert errors == []
    assert episode_row(pg_db, successor)[:3] == (7, 8, n1)
    with pg_db._tx() as cur:
        cur.execute(
            """SELECT previous_episode_id, update_time > %s FROM project_memory.add_jobs
               WHERE episode_id = %s""",
            (touched_before, successor),
        )
        assert cur.fetchone() == (n1, True)


def _record(errors, fn, *args):
    try:
        fn(*args)
    except Exception as exc:  # surfaced by the test
        errors.append(exc)


def test_split_rejects_overlapping_ranges_and_bad_outcomes(pg_db, chain):
    _, _, job, episode, successor = chain
    n1, current, segments, jobs = _two_way_split(job, episode)
    overlapping = [_segment(episode, 4, 7, episode.id, n1)]  # message 7 is the successor's
    bad = [jobs[0].model_copy(update={"outcome": "nope"})]
    # An overlap aborts the transaction: the advance before it rolls back too.
    with pytest.raises(ValueError, match="ranges"):
        _segment_in_one_transaction(pg_db, job, current, overlapping, jobs)
    assert episode_row(pg_db, episode.id)[:2] == (1, 6)
    assert job_row(pg_db, episode.id)[:4] == (1, "pending", 0, job.lease_token)
    assert pg_db.get_episodes([n1]) == []
    # A bad outcome is rejected before anything is written.
    with pytest.raises(ValueError, match="nope"):
        _segment_in_one_transaction(pg_db, job, current, segments, bad)
    assert job_row(pg_db, episode.id)[0] == 1
    # The lease is still held, so the valid split goes through.
    _segment_in_one_transaction(pg_db, job, current, segments, jobs)
    assert episode_row(pg_db, episode.id)[:2] == (1, 3)
    assert episode_row(pg_db, successor)[2] == n1
    assert job_row(pg_db, episode.id)[0] == 2


def test_split_of_an_unknown_episode_writes_nothing(pg_db, chain):
    _, _, job, episode, successor = chain
    n1, current, segments, jobs = _two_way_split(job, episode)
    missing = current.model_copy(update={"id": f"ep_{uuid.uuid4().hex}"})
    with pytest.raises(ValueError, match="not found"):
        pg_db.split_episode(None, missing, segments, jobs)
    assert pg_db.get_episodes([n1]) == []
    assert episode_row(pg_db, successor)[2] == episode.id
