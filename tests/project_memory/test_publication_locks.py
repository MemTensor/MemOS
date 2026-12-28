"""Exercise real transaction boundaries with the first writer still uncommitted."""

import pytest

from memos.project_memory.add_attachment import attach_plan
from tests.project_memory import test_add_commit
from tests.project_memory.test_add_attachment import attach, make_plan


store = test_add_commit.store


def _assigned(store, eid, topic):
    plan = make_plan(store, eid)
    plan["assignments"][0]["topic"] = topic
    return plan


def test_s3_only_serializes_registration_for_the_same_topic(store):
    from psycopg2.errors import LockNotAvailable

    for eid in ("a", "b"):
        attach(store, make_plan(store, eid), eid)
    a, b = store.read_topics("space")
    first, unrelated, same = (
        _assigned(store, eid, topic) for eid, topic in [("1", a), ("2", b), ("3", a)]
    )
    with store.transaction() as holder:
        attach_plan(holder, first, carrier_id="1")
        with store.transaction() as other:
            other.execute("SET LOCAL lock_timeout = '300ms'")
            attach_plan(other, unrelated, carrier_id="2")
        with pytest.raises(LockNotAvailable), store.transaction() as other:
            other.execute("SET LOCAL lock_timeout = '150ms'")
            attach_plan(other, same, carrier_id="3")
    assert store.load_episode("2")["topic_ids"] == [b["id"]]
    assert not store.load_episode("3")["topic_ids"]


@pytest.mark.parametrize("operation", ["attach", "resume", "claim", "plan", "defer"])
def test_formation_coordination_can_overlap_an_unrelated_s3(store, operation, monkeypatch):
    from contextlib import contextmanager

    from memos.project_memory.add_attachment import attach_formation, pending_formation_plans
    from memos.project_memory.formation_run import FormationPlanning, FormationRun

    plan = make_plan(store, "detached", standalone=True)
    ordinary = make_plan(store, "live")
    staged = store.read_staged("space")
    planner = FormationPlanning(store, "space", staged)
    if operation in {"resume", "claim"}:
        attached = attach_formation(store, plan)
    if operation in {"attach", "defer"}:
        assert planner.claim() is None
    transaction = store.transaction

    @contextmanager
    def limited():
        with transaction() as cur:
            cur.execute("SET LOCAL lock_timeout = '300ms'")
            yield cur

    with transaction() as holder:
        attach_plan(holder, ordinary, carrier_id="live")
        monkeypatch.setattr(store, "transaction", limited)
        if operation == "plan":
            assert planner.claim() is None
        elif operation == "attach":
            assert planner.attach(plan)["attachment"]["owner"] == "detached"
        elif operation == "defer":
            planner.defer(staged, "RETRY")
        elif operation == "resume":
            assert pending_formation_plans(store, "space") == [attached]
        else:
            assert FormationRun(store, attached).claim(False) == (attached, None)


def test_delayed_formation_cannot_rewind_last_formation_time(store):
    from datetime import timedelta

    from memos.project_memory.add_commit import _advance_formation

    now = store.read_space("space")["commit_clock"]
    with store.transaction() as cur:
        _advance_formation(cur, "space", now)
        _advance_formation(cur, "space", now - timedelta(seconds=1))
    assert store.read_space("space")["last_formation_time"] == now


@pytest.mark.parametrize("formation", [False, True])
@pytest.mark.parametrize("intermediate", [False, True])
def test_unrelated_publications_finish_before_s4_commit(store, formation, intermediate):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from memos.project_memory.add_attachment import attach_formation
    from memos.project_memory.add_commit import commit_changeset, commit_formation
    from memos.project_memory.add_merge import prepare_merge
    from memos.project_memory.add_queue.steps import StepContext
    from memos.project_memory.entry_publish import _publish
    from memos.project_memory.formation_run import FormationRun

    first = attach(store, make_plan(store, "first"), "first")
    plan = make_plan(store, "second", standalone=formation)
    second = attach_formation(store, plan) if formation else attach(store, plan, "second")
    changes = prepare_merge(None, second)
    job = run = None
    if formation and intermediate:
        run = FormationRun(store, second)
        assert run.claim(False) == (second, None)
    elif not formation:
        job = SimpleNamespace(episode_id="second", lease_token="live")
        with store.transaction() as cur:
            cur.execute("""UPDATE add_jobs SET stage=4, lease_token='live',
                lease_until=now()+interval '1 minute' WHERE episode_id='second'""")
    with store.transaction() as holder:
        holder.execute("UPDATE add_jobs SET stage=5 WHERE episode_id='first'")
        commit_changeset(holder, "first", prepare_merge(None, first), key="first")
        with store.transaction() as other:
            other.execute("SET LOCAL lock_timeout='300ms'")
            client = SimpleNamespace(transaction=lambda: nullcontext(other))
            if intermediate:
                assert not _publish(StepContext(client, None), changes, job, run)
            elif formation:
                commit_formation(client, changes)
            else:
                other.execute("UPDATE add_jobs SET stage=5 WHERE episode_id='second'")
                commit_changeset(other, "second", changes, key="second")
        with store.transaction(readonly=True) as reader:
            reader.execute("SELECT topic_ids FROM project_entries")
            assert [r["topic_ids"] for r in reader.fetchall()] == [
                second["attachment"]["created_topic_ids"]
            ]


def test_publication_locks_shared_decision_rank_topics_before_entries(store):
    from psycopg2.errors import LockNotAvailable

    from memos.project_memory.publication_locks import lock_publication

    for eid in ("x", "y", "z"):
        attach(store, make_plan(store, eid), eid)
    a, b, unrelated = [t["id"] for t in store.read_topics("space")]
    with store.transaction() as cur:
        cur.execute(
            """INSERT INTO project_entries
          (id, topic_ids, space_id, entry_type, content, chat_time)
          VALUES ('d',%s,'space','decision','pool',now())""",
            ([a, b],),
        )
    batch = {
        "rows": {"incoming": {"extra": {}}},
        "snapshot": {"d": (0, None, 1)},
        "joins": {"incoming": "d"},
        "updates": {},
        "grouped": True,
    }
    changes = {"space_id": "space", "topics": [], "decision_batch": batch}
    with store.transaction() as holder:
        lock_publication(holder, changes, {a})
        with store.transaction() as other:
            other.execute("SELECT id FROM topics WHERE id=%s FOR UPDATE NOWAIT", (unrelated,))
        with pytest.raises(LockNotAvailable), store.transaction() as other:
            other.execute("SELECT id FROM topics WHERE id=%s FOR UPDATE NOWAIT", (b,))
