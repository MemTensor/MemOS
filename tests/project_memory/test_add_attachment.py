"""Real PostgreSQL tests for Stage 3 ownership and independent Entry publication."""

import pytest

from memos.project_memory.add_attachment import (
    attach_formation,
    attach_plan,
    pending_formation_plans,
)
from memos.project_memory.add_commit import EpisodeFenceError
from memos.project_memory.add_extraction import jsonable
from tests.project_memory import test_add_commit, test_committed_retrieval
from tests.project_memory.helpers import model_hub
from tests.project_memory.test_add_commit import commit


store = test_add_commit.store
setup = test_committed_retrieval.setup


def attach(store, plan, carrier_id):
    """S3's write: attach_plan for the carrier in a transaction of its own."""
    with store.transaction() as cursor:
        return attach_plan(cursor, plan, carrier_id=carrier_id)


def make_plan(store, eid, *, standalone=False):
    draft = test_add_commit.draft_for(eid)
    test_add_commit.episode(store, eid, draft)
    with store.transaction() as cursor:
        cursor.execute(
            "UPDATE add_jobs SET stage = %s WHERE episode_id = %s",
            (5 if standalone else 3, eid),
        )
    ep = store.load_episode(eid)
    return jsonable(
        {
            "space_id": "space",
            "episode_id": None if standalone else eid,
            "assignments": [
                {
                    "topic": {
                        "id": "placeholder",
                        "space_id": "space",
                        "topic_name": "Connection pool",
                        "version": None,
                    },
                    "episodes": [
                        {
                            "id": eid,
                            "space_id": "space",
                            "drafts": [draft],
                            "first_chat_time": ep["first_chat_time"],
                            "last_chat_time": ep["last_chat_time"],
                        }
                    ],
                }
            ],
            "staging": None,
            "staged_updates": [
                {
                    "episode_id": eid,
                    "expected_updated_at": ep["updated_at"],
                    "status": "moved",
                    "topic_id": "placeholder",
                    "attempts": 1,
                }
            ]
            if standalone
            else [],
            "formation": {"version": 0} if standalone else None,
            "warnings": [],
        }
    )


def test_stage3_persists_real_ownership_once_before_entries(store):
    plan = make_plan(store, "one")
    with pytest.raises(EpisodeFenceError):
        attach(store, plan, "other")  # only the organizing Episode carries its plan
    assert not store.read_topics("space")
    attached = attach(store, plan, "one")
    assert attach(store, plan, "one") == attached
    (topic,) = store.read_topics("space")
    assert topic["id"] == attached["assignments"][0]["topic"]["id"] != "placeholder"
    assert attached["attachment"]["created_topic_ids"] == [topic["id"]]
    assert topic["timeline"] == []
    current = store.load_episode("one")
    assert current["topic_ids"] == [topic["id"]] and current["topic_plan"] == attached
    assert current["outcome"] == "pending"


def test_formation_creates_topic_with_member_chat_time_range(store):
    plan = make_plan(store, "later", standalone=True)
    earlier = make_plan(store, "earlier", standalone=True)
    plan["assignments"][0]["episodes"].extend(earlier["assignments"][0]["episodes"])
    plan["staged_updates"].extend(earlier["staged_updates"])
    with store.transaction() as cursor:
        cursor.executemany(
            "UPDATE episodes SET first_chat_time = %s, last_chat_time = %s WHERE id = %s",
            [
                ("2025-01-01 09:00+00", "2025-01-01 10:00+00", "earlier"),
                ("2025-01-02 09:00+00", "2025-01-02 10:00+00", "later"),
            ],
        )

    attach_formation(store, plan)
    (topic,) = store.read_topics("space")
    assert topic["first_chat_time"] == store.load_episode("earlier")["first_chat_time"]
    assert topic["last_chat_time"] == store.load_episode("later")["last_chat_time"]


def test_quiet_formation_attachment_survives_worker_loss(store):
    plan = make_plan(store, "staged", standalone=True)
    attached = attach_formation(store, plan)
    assert pending_formation_plans(store, "space") == [attached]
    assert attach_formation(store, plan) == attached
    # The Episode keeps its Drafts, and stays in the staged list, until the Formation's own
    # S4 writes its entries and its receipt.
    assert [row["id"] for row in store.read_staged("space")] == ["staged"]
    assert store.read_space("space")["formation_version"] == 0
    assert store.load_episode("staged")["topic_ids"] == [
        attached["attachment"]["created_topic_ids"][0]
    ]


@pytest.mark.parametrize("standalone", [False, True])
def test_stale_overview_reloads_before_commit_and_replays_once(store, standalone):
    """A concurrent overview rewrite invalidates the proposal, not the assignment."""
    from types import SimpleNamespace

    from memos.project_memory.add_commit import commit_formation
    from memos.project_memory.add_merge import attach_metadata, prepare_merge
    from memos.project_memory.add_queue.steps.entries import EntryStep
    from memos.project_memory.add_runtime import EpisodeAddRuntime
    from tests.project_memory.test_add_metadata import Writer

    plan = make_plan(store, "one", standalone=standalone)
    writer = Writer(
        {
            "summary": "优化连接池",
            "description": "**Current approach**\n按模块开发。\n\n**Latest progress**\n- 开发中。",
        },
        {
            "summary": "优化连接池",
            "description": "**Current approach**\n按模块开发。\n\n**Latest progress**\n- 已经通过联调。",
        },
    )
    if standalone:
        # Detached S4 asks for each field independently after the legacy joint proposal.
        writer.answers.append(writer.answers[-1].copy())
    plan = attach_metadata(writer, plan)
    attached = attach_formation(store, plan) if standalone else attach(store, plan, "one")
    assert attached["assignments"][0]["metadata"] == plan["assignments"][0]["metadata"]
    edit = prepare_merge(None, attached)
    old = attached["assignments"][0]["topic"]
    # Another Episode's S4 rewrote the header after this merge read its baseline.
    with store.transaction() as cur:
        cur.execute(
            """UPDATE topics SET topic_summary = '优化连接池', topic_description = '联调通过。',
               embedding = '[1,0,0]'::vector, version = version + 1 WHERE id = %s""",
            (old["id"],),
        )
        if not standalone:
            cur.execute("UPDATE add_jobs SET stage = 4 WHERE episode_id = 'one'")
    edit["topics"][0]["embedding"] = [0, 1, 0]

    def finish():
        if standalone:
            return commit_formation(store, edit)
        return commit(store, "one", edit)

    pending = finish()
    assert pending["pending_overviews"] == [old["id"]]
    (saved,) = store.read_topics("space")
    assert saved["embedding"] == "[1,0,0]"
    assert len(saved["timeline"]) == 1
    assert not saved["extra"].get("committed_at")
    if standalone:
        (attached,) = pending_formation_plans(store)
    else:
        attached = store.load_episode("one")["topic_plan"]
    assert attached["assignments"][0]["episodes"][0]["drafts"][0]["committed"]
    assert store.read_topics("space")[0]["topic_description"] == "联调通过。"

    runtime = EpisodeAddRuntime(
        store, writer, None, embedder=lambda texts: [[0, 1, 0] for _ in texts]
    )
    if standalone:
        result = runtime._complete_formation(attached)
        receipt = finish()
        assert result["created_topic_ids"] == receipt["created_topic_ids"]
    else:
        job = SimpleNamespace(episode_id="one")
        edit = EntryStep(None, runtime.context).work(job).data["changeset"]
        receipt = finish()
    assert len(writer.inputs) == (3 if standalone else 2)
    if standalone:
        assert {i["field"] for i in writer.inputs[1:]} == {"topic_summary", "topic_description"}
    assert all(i["previous_description"] == "联调通过。" for i in writer.inputs[1:])
    assert finish() == receipt
    assert receipt["created_topic_ids"] == [old["id"]]
    (topic,) = store.read_topics("space")
    assert (topic["topic_summary"], topic["topic_description"], topic["embedding"]) == (
        "优化连接池",
        "**Current approach**\n按模块开发。\n\n**Latest progress**\n- 已经通过联调。",
        "[0,1,0]",
    )
    assert [row["content"] for row in topic["timeline"]] == ["池大小设为 16"]
    assert pending_formation_plans(store) == []
    assert store.load_episode("one")["topic_plan"] is None


def test_entry_commit_is_not_fenced_by_the_topic_version(store):
    """Entry lanes: a Topic version bump (a header rewrite) between the merge and the commit is
    no conflict, and the entry commit itself leaves topics.version alone."""
    from memos.project_memory.add_merge import prepare_merge

    plan = make_plan(store, "one")
    attached = attach(store, plan, "one")
    with store.transaction() as cur:
        cur.execute("UPDATE topics SET version = version + 1")
        cur.execute("UPDATE add_jobs SET stage = 4")
        cur.execute("SELECT id, version FROM topics")
        before = {row["id"]: row["version"] for row in cur.fetchall()}
    edit = prepare_merge(None, attached)
    edit["attachment"] = attached["attachment"]
    assert commit(store, "one", edit)["topic_ids"] == attached["attachment"]["created_topic_ids"]
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT id, version FROM topics")
        assert {row["id"]: row["version"] for row in cur.fetchall()} == before


@pytest.mark.parametrize("mode", ["disabled", "unavailable", "new_model"])
def test_attached_entries_keep_their_vector_provenance(setup, mode):
    from unittest.mock import Mock

    from memos.project_memory.add_index import index_changeset
    from memos.project_memory.add_merge import prepare_merge
    from tests.project_memory.test_committed_retrieval import _episode

    store, _, _, tenant, space, _ = setup
    eid, text = "first", "池大小设为 16"
    event = "连接池配置已上线"
    _episode(store, space, eid, text + "。" + event)
    initial = {
        "id": "pending",
        "topic_name": "数据库连接配置",
        "space_id": space,
        "version": None,
        "topic_summary": "",
        "topic_description": "",
    }

    def plan_for(eid, basis, author):
        draft = dict(
            test_add_commit.draft_for(eid),
            kind="decision",
            authors=[author],
        )
        drafts = [draft]
        if eid == "first":
            start = len(text) + 1
            drafts.append(
                dict(
                    draft,
                    kind="timeline",
                    draft_id="unchanged",
                    content=event,
                    quote=event,
                    source_refs=[
                        dict(draft["source_refs"][0], start=start, end=start + len(event))
                    ],
                )
            )
        with store.transaction() as cur:
            cur.execute(
                """UPDATE add_jobs SET drafts=%s, organize_result=jsonb_set(
                       organize_result, '{task_owners,task,user_id}', to_jsonb(%s::text))
                   WHERE episode_id=%s""",
                (test_add_commit.json_value(drafts), author, eid),
            )
        return jsonable(
            {
                "episode_id": eid,
                "space_id": space,
                "staged_updates": [],
                "staging": None,
                "formation": None,
                "warnings": [],
                "assignments": [
                    {
                        "topic": basis,
                        "episodes": [
                            {
                                "id": eid,
                                "space_id": space,
                                "drafts": drafts,
                            }
                        ],
                    }
                ],
            }
        )

    from tests.project_memory.helpers import active_hub, status_reply

    first = prepare_merge(active_hub(), plan_for(eid, initial, "owner"), store=store)
    commit(
        store, eid, index_changeset(first, lambda xs: [[1, 0, 0]] * len(xs), 3, model_id="legacy")
    )
    (old,) = store.read_topics(space)
    did = old["decisions"][0]["id"]
    eid = "second"
    _episode(store, space, eid, text)
    with store.transaction() as cur:
        cur.execute("UPDATE add_jobs SET stage=3 WHERE episode_id=%s", (eid,))
    attached = attach(store, plan_for(eid, old, "reviewer"), eid)
    with store.transaction() as cur:
        cur.execute("UPDATE add_jobs SET stage=4 WHERE episode_id=%s", (eid,))
    hub = model_hub()
    hub.write.side_effect = lambda scope, prompt, inputs: status_reply(inputs, "join")
    edit = prepare_merge(hub, attached, store=store)
    assert list(edit["decision_batch"]["joins"].values()) == [did]
    embed = {
        "disabled": None,
        "unavailable": Mock(side_effect=ValueError("offline")),
        "new_model": lambda texts: [[0, 1, 0]] * len(texts),
    }[mode]
    commit(store, eid, index_changeset(edit, embed, 3, model_id="next"))
    with store.transaction(readonly=True) as cur:
        cur.execute(
            "SELECT id, embedding::text AS vector FROM project_entries WHERE %s = ANY(topic_ids)",
            (old["id"],),
        )
        entries = {row["id"]: row["vector"] for row in cur.fetchall()}
        cur.execute("SELECT embedding::text AS vector, extra FROM topics WHERE id=%s", (old["id"],))
        topic = cur.fetchone()
    assert set(store.read_topics(space)[0]["decisions"][0]["user_ids"]) == {"owner", "reviewer"}
    # Entries and the Topic header switch model only with their vectors, written together.
    entry_model = topic["extra"]["embedding_model_id"]
    overview_model = topic["extra"].get("topic_embedding_model_id", entry_model)
    expected = ("next", "[0,1,0]") if mode == "new_model" else ("legacy", "[1,0,0]")
    assert (overview_model, topic["vector"]) == expected
    assert (entry_model, entries[did]) == expected
    assert (entry_model, entries[old["timeline"][0]["id"]]) == expected


def test_partial_formation_hides_only_pending_topic(store):
    from memos.project_dbs import sql
    from memos.project_memory.add_commit import commit_formation
    from memos.project_memory.add_merge import prepare_merge

    plan = make_plan(store, "one", standalone=True)
    other = make_plan(store, "two", standalone=True)
    other["assignments"][0]["topic"]["id"] = "other"
    other["staged_updates"][0]["topic_id"] = "other"
    for key in ("assignments", "staged_updates"):
        plan[key].extend(other[key])
    plan = attach_formation(store, plan)
    changes = prepare_merge(None, plan)
    first, second = [a["topic"]["id"] for a in plan["assignments"]]
    changes["topics"][1]["metadata_failed"] = True
    partial = commit_formation(store, changes)
    assert partial["pending_overviews"] == [second]
    with store.transaction() as cur:
        cur.execute(sql.topics_by_id(store.schema_name), ([first, second],))
        assert [r["id"] for r in cur.fetchall()] == [first]
        cur.execute("SELECT id FROM project_entries WHERE %s=ANY(topic_ids)", (second,))
        key = cur.fetchone()["id"]
        cur.execute(sql.get_entry(store.schema_name), (key, 0))
        assert not cur.fetchall()
    assert store.load_episode("one")["receipt_topic_ids"] == [first]
    assert not store.load_episode("two")["receipt_topic_ids"]
    assert pending_formation_plans(store)
    from memos.project_memory.add_attachment import refresh_topic_plan

    (plan,) = pending_formation_plans(store)
    retry = prepare_merge(None, refresh_topic_plan(store, plan))
    assert not retry["draft_entries"]
    commit_formation(store, retry)
    assert all(len(t["timeline"]) == 1 and t["committed_at"] for t in store.read_topics("space"))
    assert not pending_formation_plans(store)


def test_vector_without_text_proposal_cannot_overwrite_concurrent_header(store):
    from memos.project_memory.add_index import index_changeset
    from memos.project_memory.add_merge import prepare_merge

    attached = attach(store, make_plan(store, "one"), "one")
    change = index_changeset(
        prepare_merge(None, attached), lambda texts: [[0, 1, 0]] * len(texts), 3, model_id="old"
    )
    with store.transaction() as cur:
        cur.execute("UPDATE add_jobs SET stage=4 WHERE episode_id='one'")
        cur.execute("""UPDATE topics SET topic_description='new',embedding='[1,0,0]'::vector,
          extra=extra || '{"topic_embedding_model_id":"current"}'""")
    commit(store, "one", change)
    (topic,) = store.read_topics("space")
    assert topic["topic_description"] == "new" and topic["embedding"] == "[1,0,0]"
    assert topic["extra"]["topic_embedding_model_id"] == "current"
    assert len(topic["timeline"]) == 1


def test_only_ambiguous_drafts_wait_for_their_candidate_scores(store):
    from concurrent.futures import ThreadPoolExecutor
    from copy import deepcopy
    from threading import Event
    from time import monotonic, sleep

    from memos.project_memory.add_queue.steps import StepContext
    from memos.project_memory.entry_publish import prepare_entries
    from memos.project_memory.formation_run import FormationRun
    from tests.project_memory.test_entry_topic_routing import match

    plan = make_plan(store, "ambiguous", standalone=True)
    group = plan["assignments"][0]
    alternative = deepcopy(group)
    alternative["topic"].update(id="alternate", topic_name="Alternate")
    plan["assignments"].append(alternative)
    for eid in ("direct", "unrelated"):
        other = make_plan(store, eid, standalone=True)
        if eid == "direct":
            group["episodes"].extend(other["assignments"][0]["episodes"])
        else:
            other["assignments"][0]["topic"].update(id=eid, topic_name="Unrelated")
            other["staged_updates"][0]["topic_id"] = eid
            plan["assignments"].extend(other["assignments"])
        plan["staged_updates"].extend(other["staged_updates"])
    plan = attach_formation(store, plan)
    run = FormationRun(store, plan)
    plan, reason = run.claim(False)
    assert not reason
    score, unrelated = Event(), Event()
    hub = model_hub()

    def write(scope, prompt, inputs):
        assert scope == "episode.metadata"
        name = inputs["name"]
        if name == "Alternate":
            assert score.wait(15)
        if name == "Unrelated":
            assert unrelated.wait(15)
        return {
            "summary": "Pool sizing",
            "description": "**Current approach**\nUse a shared pool.\n\n**Latest progress**\n- Pool limit confirmed",
            "timeline_matches": [match(1, 0.98 if name == "Alternate" else 0.1)],
        }

    hub.write.side_effect = write

    def wait_for(predicate):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            topics = {t["topic_name"]: t for t in store.read_topics("space")}
            if predicate(topics):
                return topics
            sleep(0.02)
        pytest.fail("Unrelated S4 work stalled")

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(prepare_entries, StepContext(store, hub), plan, run=run)
        try:
            topics = wait_for(
                lambda ts: ts["Connection pool"]["timeline"] and ts["Unrelated"]["timeline"]
            )
            assert not topics["Alternate"]["timeline"]
            (saved,) = pending_formation_plans(store, "space")
            assert not saved.get("timeline_routes")
            assert not topics["Unrelated"]["committed_at"]
            score.set()
            topics = wait_for(lambda ts: ts["Alternate"]["timeline"])
            (saved,) = pending_formation_plans(store, "space")
            assert saved["timeline_routes"] == {"ambiguous": [topics["Alternate"]["id"]]}
            assert not topics["Unrelated"]["committed_at"]
        finally:
            score.set()
            unrelated.set()
        future.result(timeout=10)


@pytest.mark.parametrize("standalone", [False, True])
def test_s4_loads_each_locked_episode_once_and_still_checks_every_topic(
    store, standalone, monkeypatch
):
    from copy import deepcopy

    from memos.project_memory import add_commit
    from memos.project_memory.add_merge import prepare_merge

    plan = make_plan(store, "one", standalone=standalone)
    if standalone:
        second = make_plan(store, "two", standalone=True)
        plan["assignments"][0]["episodes"].extend(second["assignments"][0]["episodes"])
        plan["staged_updates"].extend(second["staged_updates"])
    other = deepcopy(plan["assignments"][0])
    other["topic"].update(id="second", topic_name="Second pool")
    plan["assignments"].append(other)
    attached = attach_formation(store, plan) if standalone else attach(store, plan, "one")
    changes = prepare_merge(None, attached)
    first, second = [a["topic"]["id"] for a in attached["assignments"]]

    def publish():
        if standalone:
            return add_commit.commit_formation(store, changes)
        return commit(store, "one", changes)

    # Lose only the second binding. Reusing the first read must not authorize both.
    with store.transaction() as cur:
        cur.execute("UPDATE episodes SET topic_ids=%s WHERE id='one'", ([first],))
    with pytest.raises(EpisodeFenceError, match="assigned Topic"):
        publish()
    assert all(not t["committed_at"] for t in store.read_topics("space"))

    with store.transaction() as cur:
        cur.execute("UPDATE episodes SET topic_ids=%s WHERE id='one'", ([first, second],))
    original = add_commit.load_episode
    reads = []

    def counted(cur, eid, *, lock=False):
        reads.append((eid, lock))
        return original(cur, eid, lock=lock)

    monkeypatch.setattr(add_commit, "load_episode", counted)
    publish()
    assert reads == ([("one", True), ("two", True)] if standalone else [("one", True)])
    assert all(t["committed_at"] for t in store.read_topics("space"))


def test_s4_rereads_message_evidence_after_waiting_for_topic_locks(store, monkeypatch):
    from memos.project_memory import add_commit
    from memos.project_memory.add_merge import prepare_merge

    attached = attach(store, make_plan(store, "one"), "one")
    changes = prepare_merge(None, attached)
    original = add_commit._bound_episodes

    def remove_evidence(*args, **kwargs):
        # The owner SELECT locks add_jobs only. Messages can change before Topic locking.
        with store.transaction() as other:
            other.execute("DELETE FROM messages WHERE message_id='one'")
        return original(*args, **kwargs)

    monkeypatch.setattr(add_commit, "_bound_episodes", remove_evidence)
    with pytest.raises(add_commit.DraftWitnessError):
        commit(store, "one", changes)
    assert not store.read_topics("space")[0]["committed_at"]
