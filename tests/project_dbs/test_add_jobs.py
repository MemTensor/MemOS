"""PostgreSQL-only: claiming, advancing and failing Add jobs, and closing open Episodes."""

import threading
import time
import uuid

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from queue import Queue

import pytest

from memos.project_dbs.exceptions import LeaseLostError
from memos.project_dbs.item import AddOutcome, AddStage, JsonPart, add_outcome


LEASE = timedelta(minutes=5)


@pytest.fixture(autouse=True)
def no_other_jobs(pg_db):
    """Claims are schema-wide: start every test without jobs left by others."""
    with pg_db._tx() as cur:
        cur.execute("DELETE FROM project_memory.add_jobs")


@pytest.fixture
def space(pg_db):
    space = pg_db.create_space(f"jobs-{uuid.uuid4().hex}", "s")
    yield space.id
    pg_db.delete_space(space.id)


def add_job(pg_db, space_id, stage, *, previous=None, conversation="c", accept="now()",
            close_due=None, start=None):  # fmt: skip
    """An Episode with its job; returns its id. Episodes of one conversation get distinct
    message ranges."""
    episode_id = f"ep_{uuid.uuid4().hex}"
    seq = start if start is not None else int(uuid.uuid4().int % 1_000_000) * 10
    with pg_db._tx() as cur:
        cur.execute(
            """INSERT INTO project_memory.episodes (id, space_id, conversation_key,
                   message_seq_start, message_seq_end, previous_episode_id, first_chat_time,
                   last_chat_time) VALUES (%s, %s, %s, %s, %s, %s, now(), now())""",
            (episode_id, space_id, conversation, seq, seq, previous),
        )
        cur.execute(
            f"""INSERT INTO project_memory.add_jobs (episode_id, space_id, conversation_key,
                   user_id, task_ids, stage, accept_time, close_due_time, previous_episode_id)
                VALUES (%s, %s, %s, 'u', '{{t}}', %s, {accept}, %s, %s)""",
            (episode_id, space_id, conversation, int(stage), close_due, previous),
        )
    return episode_id


def job_row(pg_db, episode_id):
    """The row's columns, with the outcome derived the way item.add_outcome does."""
    with pg_db._tx() as cur:
        cur.execute(
            """SELECT stage, attempt, lease_token, lease_until IS NOT NULL, error,
                      drafts, organize_result, topic_ids, close_due_time IS NOT NULL,
                      failed_stage
               FROM project_memory.add_jobs WHERE episode_id = %s""",
            (episode_id,),
        )
        stage, attempt, token, leased, error, drafts, organize, topic_ids, due, failed = (
            cur.fetchone()
        )
    outcome = add_outcome(stage, topic_ids, drafts).value
    return (
        stage, outcome, attempt, token, leased, error, drafts, organize, topic_ids, due, failed,
    )  # fmt: skip


def claim(pg_db, stage, lease=LEASE, *, limit=None):
    return pg_db.claim_job(stage, lease, user_inflight_limit=limit)


def test_claim_takes_the_oldest_and_sets_a_lease(pg_db, space):
    newer = add_job(pg_db, space, AddStage.EXTRACT, accept="now() - interval '1 minute'")
    older = add_job(pg_db, space, AddStage.EXTRACT, accept="now() - interval '2 minutes'")
    add_job(pg_db, space, AddStage.SEGMENT)  # another stage
    job = claim(pg_db, AddStage.EXTRACT)
    assert (job.episode_id, job.stage) == (older, AddStage.EXTRACT)
    [event] = job.stage_events
    assert event.event == "claimed"
    assert event.detail["label"] == "extract" and event.detail["token"] == job.lease_token
    timing = event.detail["timing"]
    assert timing["enqueued_at"] and not timing["has_predecessor"]
    assert timing["predecessor_at"] is timing["lease_expired_at"] is None
    assert job.lease_token and job.lease_until is not None
    assert claim(pg_db, AddStage.EXTRACT).episode_id == newer  # older is leased
    assert claim(pg_db, AddStage.EXTRACT) is None
    with pytest.raises(ValueError):
        claim(pg_db, AddStage.DONE)


def test_an_expired_lease_can_be_claimed_again(pg_db, space):
    episode = add_job(pg_db, space, AddStage.EXTRACT)
    first = claim(pg_db, AddStage.EXTRACT, timedelta(seconds=-1))  # already expired
    second = claim(pg_db, AddStage.EXTRACT)
    assert first.episode_id == second.episode_id == episode
    assert first.lease_token != second.lease_token
    with pytest.raises(LeaseLostError):  # the first worker lost it
        pg_db.advance_job(None, first, AddStage.ORGANIZE_TOPICS)
    pg_db.advance_job(None, second, AddStage.ORGANIZE_TOPICS)


@pytest.mark.parametrize("stage", [AddStage.SEGMENT, AddStage.ORGANIZE_TOPICS,
                                   AddStage.ORGANIZE_ENTRIES])  # fmt: skip
def test_gated_stages_wait_for_the_previous_episode(pg_db, space, stage):
    first = add_job(pg_db, space, stage, accept="now() - interval '1 minute'")
    second = add_job(pg_db, space, stage, previous=first)
    job = claim(pg_db, stage)
    assert job.episode_id == first
    assert claim(pg_db, stage) is None  # second waits: its previous Episode is in this stage
    pg_db.advance_job(None, job, AddStage(stage + 1))
    assert claim(pg_db, stage).episode_id == second


def test_extraction_does_not_wait_for_the_previous_episode(pg_db, space):
    first = add_job(pg_db, space, AddStage.EXTRACT, accept="now() - interval '1 minute'")
    second = add_job(pg_db, space, AddStage.EXTRACT, previous=first)
    claimed = {claim(pg_db, AddStage.EXTRACT).episode_id for _ in range(2)}
    assert claimed == {first, second}


def test_a_deleted_previous_episode_opens_the_gate(pg_db, space):
    first = add_job(pg_db, space, AddStage.EPISODE_OPEN, close_due="2099-01-01T00:00:00Z")
    second = add_job(pg_db, space, AddStage.ORGANIZE_TOPICS, previous=first)
    assert claim(pg_db, AddStage.ORGANIZE_TOPICS) is None
    with pg_db._tx() as cur:
        cur.execute("DELETE FROM project_memory.episodes WHERE id = %s", (first,))
        cur.execute(
            "SELECT previous_episode_id FROM project_memory.add_jobs WHERE episode_id = %s",
            (second,),
        )
        assert cur.fetchone() == (None,)
    assert claim(pg_db, AddStage.ORGANIZE_TOPICS).episode_id == second


def test_concurrent_claims_never_share_a_job(pg_db, space):
    episodes = {add_job(pg_db, space, AddStage.EXTRACT) for _ in range(12)}
    claimed, lock = [], threading.Lock()

    def worker():
        for _ in range(4):
            job = claim(pg_db, AddStage.EXTRACT)
            if job is not None:
                with lock:
                    claimed.append(job.episode_id)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(claimed) == sorted(episodes)


def test_advance_writes_the_job_fields_and_clears_attempt_and_lease(pg_db, space):
    episode = add_job(pg_db, space, AddStage.ORGANIZE_TOPICS)
    job = claim(pg_db, AddStage.ORGANIZE_TOPICS)
    pg_db.fail_job(job, {"reason": "MODEL_UNAVAILABLE"})
    job = claim(pg_db, AddStage.ORGANIZE_TOPICS)
    job.organize_result = JsonPart.model_validate({"plan": {"topic": "t1"}})
    job.topic_ids = ["t1"]
    job.drafts = [JsonPart.model_validate({"kind": "decision"})]
    with pytest.raises(ValueError):
        pg_db.advance_job(None, job, AddStage.EXTRACT)  # stages only move forward
    pg_db.advance_job(None, job, AddStage.ORGANIZE_ENTRIES)
    assert job_row(pg_db, episode) == (
        4, "pending", 0, None, False, None, [{"kind": "decision"}], {"plan": {"topic": "t1"}},
        ["t1"], False, None,
    )  # fmt: skip
    with pytest.raises(LeaseLostError):  # advanced already
        pg_db.advance_job(None, job, AddStage.DONE)
    job = claim(pg_db, AddStage.ORGANIZE_ENTRIES)
    job.topic_ids = ["t1"]  # the receipt makes the derived outcome committed
    pg_db.advance_job(None, job, AddStage.DONE)
    assert job_row(pg_db, episode)[:3] == (5, "committed", 0)


def test_the_third_failure_fails_the_job(pg_db, space):
    episode = add_job(pg_db, space, AddStage.EXTRACT)
    for attempt in (1, 2, 3):
        job = claim(pg_db, AddStage.EXTRACT)
        pg_db.fail_job(job, {"reason": "STORE_UNAVAILABLE", "n": attempt})
        stage, outcome, count, token, leased, error, _, _, _, _, failed = job_row(pg_db, episode)
        # The third failure moves the job to stage 6; failed_stage keeps the failed stage.
        assert (stage, count, token, leased, error["n"], failed) == (
            6 if attempt == 3 else 2,
            attempt,
            None,
            False,
            attempt,
            2 if attempt == 3 else None,
        )  # fmt: skip
        assert outcome == ("failed" if attempt == 3 else "pending")
    assert claim(pg_db, AddStage.EXTRACT) is None  # failed jobs are not claimed
    with pytest.raises(LeaseLostError):
        pg_db.fail_job(job, {"reason": "again"})


def test_a_failed_episode_records_its_failed_stage(pg_db, space):
    episode = add_job(pg_db, space, AddStage.ORGANIZE_TOPICS)
    for _ in range(3):
        pg_db.fail_job(claim(pg_db, AddStage.ORGANIZE_TOPICS), {"reason": "nope"})
    with pg_db._tx() as cur:
        cur.execute(
            "SELECT stage, failed_stage FROM project_memory.add_jobs WHERE episode_id = %s",
            (episode,),
        )
        assert cur.fetchone() == (6, 3)


def test_a_failed_episode_blocks_later_ones_from_its_failed_stage(pg_db, space):
    first = add_job(pg_db, space, AddStage.ORGANIZE_TOPICS, accept="now() - interval '3 min'")
    for _ in range(3):
        pg_db.fail_job(claim(pg_db, AddStage.ORGANIZE_TOPICS), {"reason": "nope"})
    # failed at S3: a later Episode of the conversation waits at S3 and above, not below
    add_job(pg_db, space, AddStage.ORGANIZE_TOPICS, previous=first)
    below = add_job(pg_db, space, AddStage.SEGMENT, previous=first)
    assert claim(pg_db, AddStage.ORGANIZE_TOPICS) is None
    assert claim(pg_db, AddStage.SEGMENT).episode_id == below


def test_user_inflight_limit_skips_a_saturated_user(pg_db, space):
    bulk_old = add_job(pg_db, space, AddStage.EXTRACT, accept="now() - interval '3 minutes'")
    bulk_new = add_job(pg_db, space, AddStage.EXTRACT, accept="now() - interval '2 minutes'")
    other = add_job(pg_db, space, AddStage.EXTRACT, accept="now() - interval '1 minute'")
    with pg_db._tx() as cur:
        cur.execute(
            "UPDATE project_memory.add_jobs SET user_id = 'bulk' WHERE episode_id IN (%s, %s)",
            (bulk_old, bulk_new),
        )
        cur.execute(
            "UPDATE project_memory.add_jobs SET user_id = 'solo' WHERE episode_id = %s", (other,)
        )
    first = pg_db.claim_job(AddStage.EXTRACT, LEASE, user_inflight_limit=1)
    assert first.episode_id == bulk_old
    # The bulk user is at its cap, so its older backlog is skipped for another user.
    assert pg_db.claim_job(AddStage.EXTRACT, LEASE, user_inflight_limit=1).episode_id == other
    # Without the cap the backlog is claimed in accept_time order.
    assert pg_db.claim_job(AddStage.EXTRACT, LEASE).episode_id == bulk_new


def test_a_saturated_user_leaves_the_stage_unclaimed(pg_db, space):
    # Every job belongs to one user: once the cap is reached nothing is left to hand out,
    # so the caller waits for that user's lease to end instead of taking more of its work.
    add_job(pg_db, space, AddStage.EXTRACT, accept="now() - interval '2 minutes'")
    add_job(pg_db, space, AddStage.EXTRACT, accept="now() - interval '1 minute'")
    assert claim(pg_db, AddStage.EXTRACT, limit=1) is not None
    assert claim(pg_db, AddStage.EXTRACT, limit=1) is None
    assert claim(pg_db, AddStage.EXTRACT, limit=2) is not None  # a higher cap takes the next


def test_user_inflight_limit_narrows_a_gated_stage_too(pg_db, space):
    # Stages 1, 3 and 4 join episodes for the previous-Episode gate; the cap narrows the
    # candidates after that gate, so a saturated user is skipped instead of blocking the stage.
    bulk_old = add_job(
        pg_db, space, AddStage.ORGANIZE_TOPICS, accept="now() - interval '3 minutes'"
    )
    bulk_new = add_job(
        pg_db, space, AddStage.ORGANIZE_TOPICS, accept="now() - interval '2 minutes'"
    )
    other = add_job(pg_db, space, AddStage.ORGANIZE_TOPICS, accept="now() - interval '1 minute'")
    with pg_db._tx() as cur:
        cur.execute(
            "UPDATE project_memory.add_jobs SET user_id = 'bulk' WHERE episode_id IN (%s, %s)",
            (bulk_old, bulk_new),
        )
        cur.execute(
            "UPDATE project_memory.add_jobs SET user_id = 'solo' WHERE episode_id = %s", (other,)
        )
    assert claim(pg_db, AddStage.ORGANIZE_TOPICS, limit=1).episode_id == bulk_old
    assert claim(pg_db, AddStage.ORGANIZE_TOPICS, limit=1).episode_id == other
    assert claim(pg_db, AddStage.ORGANIZE_TOPICS, limit=1) is None  # both users are at the cap


def test_user_inflight_limit_holds_when_threads_claim_at_once(pg_db, space):
    # Ten jobs each for two users; twenty threads claim at once. A soft cap cannot stop two
    # statements that both read the count before either commits, but it must not let the
    # bulk user's backlog take the whole stage either.
    bulk = [add_job(pg_db, space, AddStage.EXTRACT, accept=f"now() - interval '{200 + i} seconds'")
            for i in range(10)]  # fmt: skip
    solo = [add_job(pg_db, space, AddStage.EXTRACT, accept=f"now() - interval '{100 + i} seconds'")
            for i in range(10)]  # fmt: skip
    with pg_db._tx() as cur:
        cur.execute(
            "UPDATE project_memory.add_jobs SET user_id = 'bulk' WHERE episode_id = ANY(%s)",
            (bulk,),
        )
        cur.execute(
            "UPDATE project_memory.add_jobs SET user_id = 'solo' WHERE episode_id = ANY(%s)",
            (solo,),
        )

    claimed, lock = [], threading.Lock()

    def worker():
        job = claim(pg_db, AddStage.EXTRACT, limit=2)
        if job is not None:
            with lock:
                claimed.append(job.episode_id)

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(claimed) == len(set(claimed))  # no job went to two threads
    with pg_db._tx() as cur:
        cur.execute(
            """SELECT user_id, count(*) FROM project_memory.add_jobs
               WHERE lease_until > now() GROUP BY user_id ORDER BY user_id"""
        )
        assert cur.fetchall() == [("bulk", 2), ("solo", 2)]
    # Without the cap the same twenty jobs are all claimable, oldest first.
    with pg_db._tx() as cur:
        cur.execute("UPDATE project_memory.add_jobs SET lease_token = NULL, lease_until = NULL")
    remaining = [claim(pg_db, AddStage.EXTRACT).episode_id for _ in range(20)]
    assert set(remaining) == {*bulk, *solo}  # every job, and none twice
    assert remaining[0] == bulk[-1]  # oldest accept_time first
    assert claim(pg_db, AddStage.EXTRACT) is None


def make_claimable(pg_db, episode_id):
    """Clear the retry delay so the next claim finds the job (the clock is the server's)."""
    with pg_db._tx() as cur:
        cur.execute(
            "UPDATE project_memory.add_jobs SET next_retry_time = NULL WHERE episode_id = %s",
            (episode_id,),
        )


def next_retry(pg_db, episode_id):
    with pg_db._tx() as cur:
        cur.execute(
            "SELECT next_retry_time > now() FROM project_memory.add_jobs WHERE episode_id = %s",
            (episode_id,),
        )
        [delayed] = cur.fetchone()
    return delayed


def test_a_retry_releases_the_lease_and_delays_the_claim(pg_db, space):
    episode = add_job(pg_db, space, AddStage.EXTRACT)
    job = claim(pg_db, AddStage.EXTRACT)
    pg_db.retry_job(job, timedelta(minutes=1), {"reason": "MODEL_UNAVAILABLE"})
    stage, outcome, attempt, token, leased, error, *_ = job_row(pg_db, episode)
    assert (stage, attempt, token, leased, outcome) == (2, 1, None, False, "pending")
    assert error == {"reason": "MODEL_UNAVAILABLE"}
    assert next_retry(pg_db, episode)
    assert claim(pg_db, AddStage.EXTRACT) is None  # not claimable before next_retry_time
    make_claimable(pg_db, episode)
    assert claim(pg_db, AddStage.EXTRACT).episode_id == episode


def test_a_retry_without_counting_keeps_the_attempt(pg_db, space):
    episode = add_job(pg_db, space, AddStage.EXTRACT)
    job = claim(pg_db, AddStage.EXTRACT)
    pg_db.retry_job(job, timedelta(minutes=1), {"reason": "PENDING"}, count_attempt=False)
    stage, _, attempt, token, leased, error, *_ = job_row(pg_db, episode)
    assert (stage, attempt, token, leased) == (2, 0, None, False)
    assert error == {"reason": "PENDING"}


def test_the_third_retry_fails_the_job(pg_db, space):
    episode = add_job(pg_db, space, AddStage.EXTRACT)
    for attempt in (1, 2, 3):
        job = claim(pg_db, AddStage.EXTRACT)
        pg_db.retry_job(job, timedelta(minutes=1), {"reason": "MODEL_UNAVAILABLE"})
        stage, _, count, token, leased, error, _, _, _, _, failed = job_row(pg_db, episode)
        assert (stage, count, token, leased) == (6 if attempt == 3 else 2, attempt, None, False)
        assert failed == (2 if attempt == 3 else None)
        make_claimable(pg_db, episode)
    assert claim(pg_db, AddStage.EXTRACT) is None


def test_close_due_episodes_moves_only_due_ones_to_segmenting(pg_db, space):
    due = add_job(pg_db, space, AddStage.EPISODE_OPEN, conversation="a",
                  close_due="2000-01-01T00:00:00Z")  # fmt: skip
    later = add_job(pg_db, space, AddStage.EPISODE_OPEN, conversation="b",
                    close_due="2099-01-01T00:00:00Z")  # fmt: skip
    assert due in pg_db.close_due_episodes()
    assert job_row(pg_db, due)[0] == 1 and job_row(pg_db, due)[9] is False
    assert job_row(pg_db, later)[0] == 0 and job_row(pg_db, later)[9] is True
    assert due not in pg_db.close_due_episodes()


def test_close_open_episodes_closes_a_space_or_one_conversation(pg_db, space):
    a = add_job(pg_db, space, AddStage.EPISODE_OPEN, conversation="a",
                close_due="2099-01-01T00:00:00Z")  # fmt: skip
    b = add_job(pg_db, space, AddStage.EPISODE_OPEN, conversation="b",
                close_due="2099-01-01T00:00:00Z")  # fmt: skip
    assert pg_db.close_open_episodes(space, "a") == [a]
    assert job_row(pg_db, b)[0] == 0
    assert pg_db.close_open_episodes(space) == [b]
    assert pg_db.close_open_episodes(space) == []


def test_a_failed_previous_episode_blocks_its_successors(pg_db, space):
    first = add_job(pg_db, space, AddStage.ORGANIZE_TOPICS, accept="now() - interval '1 minute'")
    second = add_job(pg_db, space, AddStage.ORGANIZE_TOPICS, previous=first)
    for _ in range(3):
        pg_db.fail_job(claim(pg_db, AddStage.ORGANIZE_TOPICS), {"reason": "MODEL_UNAVAILABLE"})
    assert job_row(pg_db, first)[:2] == (6, "failed")
    assert job_row(pg_db, first)[10] == 3  # failed_stage: the stage it failed at
    assert claim(pg_db, AddStage.ORGANIZE_TOPICS) is None  # second waits for good (documented)
    assert job_row(pg_db, second)[0] == 3


def test_a_failed_previous_episode_blocks_only_the_stages_it_never_passed(pg_db, space):
    first = add_job(pg_db, space, AddStage.ORGANIZE_TOPICS, accept="now() - interval '2 minutes'")
    below = add_job(pg_db, space, AddStage.SEGMENT, previous=first)
    above = add_job(pg_db, space, AddStage.ORGANIZE_ENTRIES, previous=first)  # noqa: F841
    for _ in range(3):
        pg_db.fail_job(claim(pg_db, AddStage.ORGANIZE_TOPICS), {"reason": "MODEL_UNAVAILABLE"})
    assert job_row(pg_db, first)[:2] == (6, "failed")
    assert job_row(pg_db, first)[10] == 3
    # It passed stages 1 and 2 before failing in stage 3, so its successor may run stage 1...
    assert claim(pg_db, AddStage.SEGMENT).episode_id == below
    # ...but not the stages the failed one never reached.
    assert claim(pg_db, AddStage.ORGANIZE_ENTRIES) is None


def test_concurrent_claims_of_a_gated_stage_follow_the_chains(pg_db, space):
    """Four conversations, three Episodes each: every stage-3 claim takes an Episode whose
    previous one is already past stage 3, and each job is claimed once."""
    chains, previous_of = [], {}
    for conversation in "abcd":
        previous = None
        for _ in range(3):
            episode = add_job(pg_db, space, AddStage.ORGANIZE_TOPICS, previous=previous,
                              conversation=conversation)  # fmt: skip
            previous_of[episode], previous = previous, episode
            chains.append(episode)
    done, errors, lock = [], [], threading.Lock()

    deadline = time.monotonic() + 20

    def worker():
        while time.monotonic() < deadline:
            job = claim(pg_db, AddStage.ORGANIZE_TOPICS)
            if job is None:
                with lock:
                    if len(done) == len(chains):
                        return
                continue
            with lock:
                if previous_of[job.episode_id] and previous_of[job.episode_id] not in done:
                    errors.append(job.episode_id)
                done.append(job.episode_id)
            pg_db.advance_job(None, job, AddStage.ORGANIZE_ENTRIES)

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors and sorted(done) == sorted(chains)


def test_a_deleted_job_cannot_be_advanced_or_failed(pg_db, space):
    episode = add_job(pg_db, space, AddStage.EXTRACT)
    job = claim(pg_db, AddStage.EXTRACT)
    with pg_db._tx() as cur:
        cur.execute("DELETE FROM project_memory.episodes WHERE id = %s", (episode,))
    with pytest.raises(LeaseLostError):
        pg_db.advance_job(None, job, AddStage.ORGANIZE_TOPICS)
    with pytest.raises(LeaseLostError):
        pg_db.fail_job(job, {"reason": "x"})


@pytest.mark.parametrize("operation", ["clear_space", "delete_space"])
def test_space_removal_waits_for_stage_write_without_deadlocking(
    pg_db, pg_conn, space, monkeypatch, operation
):
    add_job(pg_db, space, AddStage.ORGANIZE_ENTRIES)
    job = claim(pg_db, AddStage.ORGANIZE_ENTRIES)
    remove_space = getattr(pg_db, operation)
    remove_pid = Queue()
    original_tx = pg_db._tx

    @contextmanager
    def removal_tx():
        with original_tx() as cur:
            cur.execute("SET LOCAL lock_timeout = '4s'")
            remove_pid.put(cur.connection.get_backend_pid())
            yield cur

    monkeypatch.setattr(pg_db, "_tx", removal_tx)
    with ThreadPoolExecutor(max_workers=1) as executor:
        with pg_db.transaction(snapshot=False) as writer:
            pg_db.advance_job(writer, job, AddStage.DONE)
            removal = executor.submit(remove_space, space)
            pid = remove_pid.get(timeout=4)
            with pg_conn.cursor() as admin:
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    admin.execute("SELECT pg_blocking_pids(%s)", (pid,))
                    if writer.connection.get_backend_pid() in admin.fetchone()[0]:
                        break
                    time.sleep(0.01)
                else:
                    pytest.fail("Space removal did not wait for the stage write")
            writer.execute("SET LOCAL lock_timeout = '3s'")
            writer.execute(
                "SELECT id FROM project_memory.spaces WHERE id = %s FOR UPDATE", (space,)
            )
            assert writer.fetchone() == (space,)
        removal.result(timeout=5)


def test_close_due_episodes_honours_the_limit(pg_db, space):
    for conversation in "abc":
        add_job(pg_db, space, AddStage.EPISODE_OPEN, conversation=conversation,
                close_due="2000-01-01T00:00:00Z")  # fmt: skip
    assert len(pg_db.close_due_episodes(limit=2)) == 2
    assert len(pg_db.close_due_episodes(limit=2)) == 1


def test_close_skips_rows_another_transaction_holds(pg_db, space):
    held = add_job(pg_db, space, AddStage.EPISODE_OPEN, conversation="a",
                   close_due="2000-01-01T00:00:00Z")  # fmt: skip
    conn = pg_db.pool.getconn()
    try:
        with conn.cursor() as cur:  # an acceptance appending to the Episode
            cur.execute(
                "SELECT 1 FROM project_memory.add_jobs WHERE episode_id = %s FOR UPDATE", (held,)
            )
            assert pg_db.close_due_episodes() == []
            assert pg_db.close_open_episodes(space) == []
        conn.rollback()
    finally:
        pg_db.pool.putconn(conn)
    assert pg_db.close_open_episodes(space) == [held]


def test_get_task_jobs_finds_every_episode_of_the_task(pg_db, space):
    first = add_job(pg_db, space, AddStage.DONE, accept="now() - interval '1 minute'")
    second = add_job(pg_db, space, AddStage.EXTRACT)
    with pg_db._tx() as cur:
        cur.execute(
            "UPDATE project_memory.add_jobs SET task_ids = '{t, t2}' WHERE episode_id = %s",
            (second,),
        )
    assert [j.episode_id for j in pg_db.get_task_jobs("t")] == [first, second]
    assert [j.episode_id for j in pg_db.get_task_jobs("t2")] == [second]
    assert pg_db.get_task_jobs("unknown") == []


def test_the_outcome_of_a_job_is_derived_from_its_columns(pg_db, space):
    episode = add_job(pg_db, space, AddStage.ORGANIZE_ENTRIES)
    job = claim(pg_db, AddStage.ORGANIZE_ENTRIES)
    pg_db.advance_job(None, job, AddStage.DONE)
    assert job_row(pg_db, episode)[:2] == (5, "skipped")  # finished: no Topic, no drafts
    assert [j.outcome for j in pg_db.get_task_jobs("t")] == [AddOutcome.SKIPPED]
    job = claim(pg_db, AddStage.EXTRACT)  # nothing to claim: stage 5 is not a work stage
    assert job is None


@pytest.mark.parametrize("count_attempt", [True, False])
def test_s4_normal_release_breaks_lease_loss_streak_without_losing_progress(
    pg_db, space, count_attempt
):
    stage = AddStage.ORGANIZE_ENTRIES
    eid = add_job(pg_db, space, stage)
    with pg_db._tx() as cur:
        cur.execute(
            """UPDATE project_memory.add_jobs SET organize_result='{
                "s2_expirations":1, "s4_checkpoint":{"a":"saved"},
                "s4_hot":{"keys":["experience:x"]}, "retry":{"round":8}
            }' WHERE episode_id=%s""",
            (eid,),
        )
    progress = job_row(pg_db, eid)[7]
    expired = timedelta(seconds=-1)
    claim(pg_db, stage, expired)
    claim(pg_db, stage, expired)
    replacement = claim(pg_db, stage)
    assert replacement.organize_result.s4_expirations == 2
    pg_db.retry_job(
        replacement,
        timedelta(),
        {"reason": "MODEL_CALL_FAILED"} if count_attempt else None,
        count_attempt=count_attempt,
    )
    fresh = claim(pg_db, stage, expired)
    assert fresh.organize_result.model_dump() == progress
    recovered = claim(pg_db, stage)
    assert recovered.episode_id == eid
    assert recovered.attempt == int(count_attempt)
    assert job_row(pg_db, eid)[7] == {**progress, "s4_expirations": 1}


def test_s4_lease_renewal_is_fenced_and_expiration_is_bounded(pg_db, space):
    stage = AddStage.ORGANIZE_ENTRIES
    eid = add_job(pg_db, space, stage)
    job = claim(pg_db, stage)
    pg_db.renew_entry_job(job, LEASE)
    for count in range(1, 4):
        with pg_db._tx() as cur:
            cur.execute(
                "UPDATE project_memory.add_jobs SET lease_until=now()-interval '1s' WHERE episode_id=%s",
                (eid,),
            )
        with pytest.raises(LeaseLostError):
            pg_db.renew_entry_job(job, LEASE)
        old = job
        job = claim(pg_db, stage)
        with pytest.raises(LeaseLostError):
            pg_db.renew_entry_job(old, LEASE)
        assert job_row(pg_db, eid)[7]["s4_expirations"] == count
    assert job is None
    row = job_row(pg_db, eid)
    assert (
        row[0] == 6
        and row[10] == 4
        and row[5]["reason"] == "PREPARE_FAILED"
        and row[5]["code"] == 50001
    )
    last = pg_db.get_task_jobs("t")[0].stage_events[-1]
    assert last.event == "finished" and last.detail["reason"] == "LEASE_EXPIRED"
    second = add_job(pg_db, space, stage, previous=eid)
    assert claim(pg_db, stage).episode_id == second


def test_s4_final_failure_releases_successor(pg_db, space):
    stage = AddStage.ORGANIZE_ENTRIES
    first = add_job(pg_db, space, stage)
    second = add_job(pg_db, space, stage, previous=first)
    for _ in range(3):
        pg_db.fail_job(claim(pg_db, stage), {"reason": "MODEL_CALL_FAILED"})
    assert claim(pg_db, stage).episode_id == second


def test_s4_conflicts_cannot_consume_the_provider_retry_budget(pg_db, space):
    stage = AddStage.ORGANIZE_ENTRIES
    eid = add_job(pg_db, space, stage)
    with pg_db._tx() as cur:
        cur.execute(
            """UPDATE project_memory.add_jobs SET organize_result='{"retry":{"round":2}}'
                      WHERE episode_id=%s""",
            (eid,),
        )
    for expected in [stage, stage, AddStage.FAILED]:
        job = claim(pg_db, stage)
        pg_db.retry_job(job, timedelta(), {"reason": "MODEL_CALL_FAILED"}, entry_run={})
        assert job_row(pg_db, eid)[0] == expected


@pytest.mark.parametrize(
    "stage",
    [AddStage.SEGMENT, AddStage.EXTRACT, AddStage.ORGANIZE_TOPICS, AddStage.ORGANIZE_ENTRIES],
)
def test_cannot_commit_after_waiting_past_the_lease(pg_db, space, stage):
    add_job(pg_db, space, stage)
    job = claim(pg_db, stage)
    with pg_db._tx() as cur:
        cur.execute(
            "UPDATE project_memory.add_jobs SET lease_until=now()+interval '30 milliseconds' WHERE episode_id=%s",
            (job.episode_id,),
        )
        cur.execute("SELECT pg_sleep(0.05)")
        with pytest.raises(LeaseLostError):
            pg_db.advance_job(cur, job, AddStage.DONE)


@pytest.mark.parametrize("operation", ["renew", "advance", "retry", "fail", "checkpoint", "hot"])
def test_s4_rechecks_expiry_after_a_row_lock_wait(pg_db, space, operation):
    """An unchanged row locked FOR UPDATE does not trigger PostgreSQL predicate rechecks."""
    eid = add_job(pg_db, space, AddStage.ORGANIZE_ENTRIES)
    from memos.project_memory import entry_checkpoint, entry_hot
    from memos.project_memory.add_store import PostgresAddStore

    store = PostgresAddStore({"embedding_dimension": 8}, pool=pg_db.pool)
    with pg_db._tx() as cur:
        cur.execute(
            """UPDATE project_memory.add_jobs
               SET organize_result='{"s4_hot":{"keys":["decision:x"]}}' WHERE episode_id=%s""",
            (eid,),
        )
    job = claim(pg_db, AddStage.ORGANIZE_ENTRIES, timedelta(seconds=0.6))

    def checkpoint():
        with entry_checkpoint.online(store, job, {}):
            entry_checkpoint.memo("test", {}, lambda: {"done": True})

    action = {
        "checkpoint": checkpoint,
        "hot": lambda: entry_hot.acquire(store, space, eid, job.lease_token, ["decision:x"]),
        "renew": lambda: pg_db.renew_entry_job(job, LEASE),
        "advance": lambda: pg_db.advance_job(None, job, AddStage.DONE),
        "retry": lambda: pg_db.retry_job(job, timedelta(), {"reason": "VERSION_CONFLICT"}),
        "fail": lambda: pg_db.fail_job(job, {"reason": "MODEL_CALL_FAILED"}),
    }[operation]
    _assert_fenced_after_wait(pg_db, eid, job, action)


@pytest.mark.parametrize("operation", ["renew", "advance", "retry", "fail", "checkpoint"])
def test_s2_rechecks_expiry_after_a_row_lock_wait(pg_db, space, operation):
    from memos.project_memory.add_queue.steps import ExtractStep, StepContext
    from memos.project_memory.add_store import PostgresAddStore

    store = PostgresAddStore({"embedding_dimension": 8}, pool=pg_db.pool)
    step = ExtractStep(pg_db, StepContext(store, None))
    eid = add_job(pg_db, space, AddStage.EXTRACT)
    job = claim(pg_db, AddStage.EXTRACT, timedelta(seconds=0.6))
    action = {
        "checkpoint": lambda: step._checkpoint(job, {"windows_done": 1}, []),
        "renew": lambda: pg_db.renew_extract_job(job, LEASE),
        "advance": lambda: pg_db.advance_job(None, job, AddStage.ORGANIZE_TOPICS),
        "retry": lambda: pg_db.retry_job(job, timedelta(), {"type": "ModelError"}),
        "fail": lambda: pg_db.fail_job(job, {"type": "TimeoutError"}),
    }[operation]
    _assert_fenced_after_wait(pg_db, eid, job, action)


@pytest.mark.parametrize("stage", [AddStage.SEGMENT, AddStage.ORGANIZE_TOPICS])
@pytest.mark.parametrize("operation", ["advance", "retry", "fail"])
def test_other_stages_recheck_after_waiting_on_an_unchanged_row(pg_db, space, stage, operation):
    eid = add_job(pg_db, space, stage)
    job = claim(pg_db, stage, timedelta(seconds=0.6))
    action = {
        "advance": lambda: pg_db.advance_job(None, job, AddStage.DONE),
        "retry": lambda: pg_db.retry_job(job, timedelta(), {"type": "ModelError"}),
        "fail": lambda: pg_db.fail_job(job, {"type": "TimeoutError"}),
    }[operation]
    _assert_fenced_after_wait(pg_db, eid, job, action)


def _assert_fenced_after_wait(pg_db, eid, job, action):
    with ThreadPoolExecutor(max_workers=1) as executor:
        with pg_db._tx() as cur:
            cur.execute(
                "SELECT lease_until FROM project_memory.add_jobs WHERE episode_id=%s FOR UPDATE",
                (eid,),
            )
            until = cur.fetchone()[0]
            future = executor.submit(action)
            # Confirm the other connection has reached the row before its lease expires.
            while True:
                cur.execute(
                    """SELECT clock_timestamp() < %s, EXISTS(
                        SELECT FROM pg_stat_activity WHERE pg_backend_pid()=ANY(pg_blocking_pids(pid)))""",
                    (until,),
                )
                live, blocked = cur.fetchone()
                assert live
                if blocked:
                    break
                cur.execute("SELECT pg_stat_clear_snapshot(),pg_sleep(0.005)")
            cur.execute(
                "SELECT pg_sleep(extract(epoch from %s - clock_timestamp()) + 0.02)", (until,)
            )
        with pytest.raises(LeaseLostError):
            future.result(timeout=3)
    assert job_row(pg_db, eid)[2:6] == (0, job.lease_token, True, None)
    next_job = claim(pg_db, job.stage)
    assert next_job.lease_token != job.lease_token
    if job.stage in (AddStage.EXTRACT, AddStage.ORGANIZE_ENTRIES):
        assert getattr(next_job.organize_result, f"s{int(job.stage)}_expirations") == 1


@pytest.mark.parametrize("stage", [AddStage.ORGANIZE_TOPICS, AddStage.ORGANIZE_ENTRIES])
def test_advance_can_overlap_an_unrelated_space_writer(pg_db, space, stage):
    add_job(pg_db, space, stage)
    job = claim(pg_db, stage)
    with pg_db.transaction(snapshot=False) as other:
        other.execute("SELECT id FROM project_memory.spaces WHERE id = %s FOR KEY SHARE", (space,))
        with pg_db.transaction(snapshot=False) as writer:
            writer.execute("SET LOCAL lock_timeout = '300ms'")
            pg_db.advance_job(writer, job, AddStage(stage + 1))
