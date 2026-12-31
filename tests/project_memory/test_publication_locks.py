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


@pytest.mark.parametrize("intermediate", [False, True])
def test_formation_restarts_only_aborted_publication_under_exclusive_guard(
    store, monkeypatch, intermediate
):
    from psycopg2.errors import LockNotAvailable

    from memos.project_memory import add_commit, entry_publish
    from memos.project_memory.add_attachment import attach_formation
    from memos.project_memory.add_merge import prepare_merge
    from memos.project_memory.add_queue.steps import StepContext
    from memos.project_memory.formation_run import FormationRun

    plan = attach_formation(store, make_plan(store, "one", standalone=True))
    run = FormationRun(store, plan)
    assert run.claim(False) == (plan, None)
    changes = prepare_merge(None, plan)
    changes["formation_token"] = run.token
    module = entry_publish if intermediate else add_commit
    write = module._write_topics
    attempts = []

    def intercept(cur, candidate, *args):
        attempts.append(candidate["space_id"])
        result = write(cur, candidate, *args)
        if len(attempts) == 1:
            candidate["topics"].clear()
            cur.execute("DO $$BEGIN RAISE SQLSTATE '40P01'; END$$")
        with pytest.raises(LockNotAvailable), store.transaction() as other:
            other.execute("SELECT id FROM spaces FOR KEY SHARE NOWAIT")
        return result

    monkeypatch.setattr(module, "_write_topics", intercept)
    if intermediate:
        assert entry_publish._publish(StepContext(store, None), changes, None, run) == []
    else:
        assert add_commit.commit_formation(store, changes)["moved"]["one"]
    assert attempts == ["space", "space"]
    assert len(store.read_topics("space")[0]["timeline"]) == 1


def test_final_formation_rechecks_lease_after_topic_wait(store, monkeypatch):
    from memos.project_memory import add_commit
    from memos.project_memory.add_attachment import attach_formation
    from memos.project_memory.add_merge import StaleSnapshot, prepare_merge
    from memos.project_memory.formation_run import FormationRun

    plan = attach_formation(store, make_plan(store, "one", standalone=True))
    run = FormationRun(store, plan)
    assert run.claim(False) == (plan, None)
    changes = prepare_merge(None, plan)
    changes["formation_token"] = run.token
    original = add_commit._bound_episodes

    def expire(cur, *args):
        scoped = original(cur, *args)
        cur.execute("""UPDATE add_jobs SET organize_result=jsonb_set(
          organize_result,'{formation_run,until}','0') WHERE episode_id='one'""")
        return scoped

    monkeypatch.setattr(add_commit, "_bound_episodes", expire)
    with pytest.raises(StaleSnapshot, match="ownership"):
        add_commit.commit_formation(store, changes)
    assert not store.read_topics("space")[0]["timeline"]


def test_split_locks_the_logical_destination_even_before_insert(store):
    from psycopg2.errors import LockNotAvailable

    from memos.project_memory.entry_hot import lock_targets
    from memos.project_memory.publication_locks import lock_publication

    draft = {
        "kind": "experience",
        "entries": ["source"],
        "experience_actions": {"source": {"target_id": "source", "destination_id": "split"}},
    }
    changes = {"space_id": "space", "topics": [], "draft_entries": {"draft": draft}}
    with store.transaction() as first:
        lock_publication(first, changes, set())
        with pytest.raises(LockNotAvailable), store.transaction() as second:
            second.execute("SET LOCAL lock_timeout='150ms'")
            lock_targets(second, "space", ["experience:split"])


def test_moved_decision_drops_the_transaction_before_extending_the_topic_set(store, monkeypatch):
    from memos.project_memory import publication_locks
    from memos.project_memory.add_merge import StaleSnapshot

    with store.transaction() as cur:
        cur.execute("""INSERT INTO project_entries
          (id, topic_ids, space_id, entry_type, content, chat_time)
          VALUES ('d','{}','space','decision','pool',now())""")
    batch = {
        "rows": {"incoming": {"extra": {}}},
        "snapshot": {"d": (0, None, 1)},
        "joins": {"incoming": "d"},
        "updates": {},
        "grouped": True,
    }
    changes = {"space_id": "space", "topics": [], "decision_batch": batch}

    def move(*args):
        with store.transaction() as other:
            other.execute("UPDATE project_entries SET topic_ids='{elsewhere}' WHERE id='d'")

    monkeypatch.setattr(publication_locks, "lock_targets", move)
    with pytest.raises(StaleSnapshot), store.transaction() as cur:
        publication_locks.lock_publication(cur, changes, set())


def test_decision_replacement_while_waiting_restarts_before_rank_lock(store, monkeypatch):
    from memos.project_memory import publication_locks
    from memos.project_memory.add_merge import StaleSnapshot

    changes = {
        "space_id": "space",
        "topics": [],
        "decision_batch": {
            "rows": {"incoming": {"extra": {}}},
            "snapshot": {"old": (0, None, 1)},
            "joins": {"incoming": "old"},
            "updates": {},
            "grouped": True,
        },
    }
    with store.transaction() as cur:
        cur.execute("""INSERT INTO project_entries
          (id, topic_ids, space_id, entry_type, content, chat_time)
          VALUES ('old','{}','space','decision','old',now()),
                 ('new','{}','space','decision','new',now())""")

    def replace(*args):
        with store.transaction() as other:
            other.execute("""UPDATE project_entries SET status=1,parent_decision_id='new'
                WHERE id='old'""")

    monkeypatch.setattr(publication_locks, "lock_targets", replace)
    with pytest.raises(StaleSnapshot), store.transaction() as cur:
        publication_locks.lock_publication(cur, changes, set())


@pytest.mark.parametrize("branch_exists", [False, True])
def test_split_cannot_restore_deleted_membership(store, branch_exists):
    from memos.project_memory.add_merge import StaleSnapshot
    from memos.project_memory.publication_locks import lock_publication

    with store.transaction() as cur:
        cur.execute("""INSERT INTO project_entries
          (id, topic_ids, space_id, entry_type, content, chat_time)
          VALUES ('e','{a,c}','space','experience','pool',now())""")
        if branch_exists:
            cur.execute("""INSERT INTO project_entries
              (id, topic_ids, space_id, entry_type, content, chat_time)
              VALUES ('split','{a}','space','experience','existing branch',now())""")
    draft = {
        "kind": "experience",
        "entries": ["e"],
        "experience_actions": {
            "e": {
                "target_id": "e",
                "destination_id": "split",
                "split_topics": ["a", "b"],
            }
        },
    }
    changes = {"space_id": "space", "topics": [], "draft_entries": {"draft": draft}}
    with pytest.raises(StaleSnapshot), store.transaction() as cur:
        lock_publication(cur, changes, set())


def test_same_topic_successor_is_locked_without_restarting_the_publication(store, monkeypatch):
    from unittest.mock import Mock

    from memos.project_dbs import sql
    from memos.project_memory import publication_locks

    attach(store, make_plan(store, "one"), "one")
    topic = store.read_topics("space")[0]["id"]
    changes = {
        "space_id": "space",
        "topics": [],
        "decision_batch": {
            "rows": {"incoming": {"extra": {}}},
            "snapshot": {"old": (0, None, 1)},
            "joins": {"incoming": "old"},
            "updates": {},
            "grouped": True,
        },
    }
    with store.transaction() as cur:
        cur.execute(
            """INSERT INTO project_entries
          (id, topic_ids, space_id, entry_type, content, chat_time)
          VALUES ('old',%s,'space','decision','old',now()),
                 ('new',%s,'space','decision','new',now())""",
            ([topic], [topic]),
        )

    locks = Mock(wraps=publication_locks.lock_targets)
    monkeypatch.setattr(publication_locks, "lock_targets", locks)
    with store.transaction() as cur:

        def execute(query, params):
            if query == sql.BOUND_TOPICS:
                with store.transaction() as other:
                    other.execute("""UPDATE project_entries SET status=1,parent_decision_id='new'
                        WHERE id='old'""")
            return cur.execute(query, params)

        cursor = Mock(wraps=cur)
        cursor.execute.side_effect = execute
        assert publication_locks.lock_publication(cursor, changes, {topic}) == {topic}
        locks.assert_called_once()
        assert {"decision:old", "decision:new"} <= set(locks.call_args.args[2])
