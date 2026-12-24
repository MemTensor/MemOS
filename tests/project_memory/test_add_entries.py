"""S4 (EntryStep) on PostgreSQL, and the four steps end to end."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from memos.project_memory.add_acceptance import AddAcceptance
from memos.project_memory.add_queue.steps import (
    EntryStep,
    ExtractStep,
    SegmentStep,
    StepContext,
    TopicStep,
)
from memos.project_memory.add_queue.steps import entries as entries_module
from memos.project_memory.judge import Answer
from tests.project_memory import test_add_store, test_add_topics
from tests.project_memory.helpers import (
    drain,
    extract_reply,
    model_hub,
    review_reply,
    status_reply,
)
from tests.project_memory.test_add_runtime import _runtime
from tests.project_memory.test_add_topics import _add, hub_for


add_store = test_add_store.add_store
space = test_add_topics.space


def _all_steps(project_db, store, hub, **settings):
    ctx = StepContext(store, hub, **settings)
    return [SegmentStep(project_db, ctx), ExtractStep(project_db, ctx),
            TopicStep(project_db, ctx), EntryStep(project_db, ctx)]  # fmt: skip


def test_formation_episodes_commit_their_entries_and_receipts(add_store, project_db, space):
    hub = hub_for()
    embed = Mock(side_effect=lambda texts: [[1, 0, 0] for _ in texts])
    acceptance = AddAcceptance(add_store, db=project_db)
    steps = _all_steps(project_db, add_store, hub, embedder=embed,
                       embedding_model_id="m")  # fmt: skip
    first = _add(acceptance, "t1", "Pool size is 8 connections.", conversation="a")
    drain(project_db, steps)
    assert acceptance.status("t1", "member")["status"] == "running"  # staged for now
    second = _add(acceptance, "t2", "Keep the pool at 8 per worker.", conversation="b")
    drain(project_db, steps)

    assert acceptance.status("t2", "member")["memory_views"]["project"]["memory_ids"] == []
    runtime = _runtime(add_store, project_db, hub, formation_count=2)
    runtime.embedder = embed
    runtime.embedding_model_id = "m"
    assert runtime.form_space("s")["ran"]
    # The reserved Topic's end time comes from this batch, not a previous overview.
    (overview,) = [inputs for scope, inputs in hub.calls if scope == "episode.metadata"]
    assert overview["episode_summaries"] == [
        "connection pool sizing Pool size is 8 connections.",
        "[latest] connection pool sizing Keep the pool at 8 per worker.",
    ]
    (topic,) = add_store.read_topics("s")
    assert sorted(d["content"] for d in topic["decisions"]) == [
        "Keep the pool at 8 per worker.",
        "Pool size is 8 connections.",
    ]
    assert topic["embedding_model_id"] == "m"
    carrier = add_store.load_episode(second)
    assert (carrier["stage"], carrier["outcome"], carrier["topic_ids"]) == (
        5, "committed", [topic["id"]]
    )  # fmt: skip
    assert carrier["topic_plan"] is None and carrier["commit_key"].startswith(f"{second}:")
    # The Episode Formation moved gets the Topic as its receipt with the entries.
    moved = add_store.load_episode(first)
    assert (moved["stage"], moved["outcome"], moved["topic_ids"]) == (5, "committed", [topic["id"]])
    for task in ("t1", "t2"):
        status = acceptance.status(task, "member")
        assert status["status"] == "completed"
        assert status["memory_views"]["project"]["memory_ids"] == [topic["id"]]
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute(
            """SELECT value->>'event' AS event, value->>'stage' AS stage,
                      value->'detail'->>'outcome' AS outcome
               FROM add_jobs CROSS JOIN LATERAL jsonb_array_elements(stage_events) WITH ORDINALITY
               WHERE episode_id = %s AND value->>'event' IN ('claimed', 'finished')
               ORDER BY ordinality""",
            (second,),
        )
        assert [(r["event"], r["stage"], r["outcome"]) for r in cursor.fetchall()] == [
            ("claimed", "segment", None),
            ("claimed", "extract", None),
            ("claimed", "organize_topics", None),
            ("claimed", "organize_entries", None),
            ("finished", "done", "staged"),
        ]


def _lane_hub():
    """The seed message is a decision that Formation makes a Topic of; later Episodes attach to
    the first recalled Topic. "Pool size ..." restates the decision (reaffirm); anything else is
    a timeline record and an experience."""
    hub = model_hub()

    def write(scope, _prompt, inputs):
        if scope == "episode.review.experience":
            return review_reply(inputs)
        if scope == "episode.summary" or scope.startswith("episode.extract."):
            message = inputs["episode"][-1]
            text = message["content"]
            draft = {"message_id": message["id"], "quote": text, "content": text}
            drafts = (
                [{**draft, "kind": "decision"}]
                if text.startswith("Pool size")
                else [{**draft, "kind": "timeline"},
                      {**draft, "kind": "experience",
                       "admission_basis": (f"type:feedback｜feedback_id:{inputs['episode'][0]['id']}｜"
                                           f"action_id:{message['id']}｜success_id:{message['id']}｜"
                                           "reason:Pool tuning confirmed"),
                       "card": {"task": "pool", "problem": text, "apply_steps": text,
                                "validation": text, "signal": "test", "status": "verified"}}]
            )  # fmt: skip
            return extract_reply(
                scope, {"episode_summary": "connection pool sizing " + text, "drafts": drafts}
            )
        if scope == "episode.assign":
            if not inputs["candidates"]:
                return {"attachments": []}
            return {"attachments": [{
                "topic_id": inputs["candidates"][0]["id"], "relationship": "same_work",
                "same_deliverable": True, "positive_basis": "same_goal",
                "independently_deliverable": False,
                "affects_existing_decisions": True}]}  # fmt: skip
        if scope == "episode.formation":
            ids = [ep["id"] for ep in inputs["episodes"]]
            return {"clusters": [{"episode_ids": ids, "name": "Connection pool sizing",
                                  "deliverable": "connection pool sizing",
                                  "independently_deliverable": True,
                                  "affects_existing_decisions": False}]}  # fmt: skip
        if scope == "dec.status":
            return status_reply(inputs, "join")
        if scope == "exp.merge":
            return [{"action": "add", "target_id": None, "card": None, "reason": "new"}]
        if scope == "draft.repair":
            return {"draft": inputs["draft"]}
        if scope == "episode.metadata":
            return {
                "summary": "Connection pool",
                "description": "当前做法：Use a shared pool.\n\n当前进展：Connection pool sizing",
            }
        raise AssertionError(f"Unexpected model operation {scope}")

    hub.write.side_effect = write
    # Each Episode continues the previous one, and a recalled card is relevant.
    keep = {"episode.boundary", "exp.relevant", "exp.gate"}
    hub.judge.side_effect = lambda scope, state, questions: {
        q: Answer(q, "yes" if scope in keep else "no") for q in questions
    }
    return hub


@pytest.mark.parametrize(
    "status,with_timeline",
    [("failed_attempt", False), ("failed_attempt", True), ("candidate", True), ("verified", True)],
)
def test_experience_storage_requires_verified_success(
    add_store, project_db, space, status, with_timeline
):
    hub = _lane_hub()
    original = hub.write.side_effect
    failure = "A single export timed out."
    text = failure if status == "failed_attempt" else failure + " Export in batches."
    if status == "verified":
        text += " The batched export passed."

    def write(scope, prompt, inputs):
        if scope == "episode.extract.timeline" and not with_timeline:
            return {"drafts": []}
        result = original(scope, prompt, inputs)
        if scope == "episode.extract.experience":
            (draft,) = result["drafts"]
            draft["card"].update(
                status=status,
                failed_attempt=failure,
                signal="none" if status == "candidate" else "test",
                validation=None if status == "candidate" else text,
            )
        return result

    hub.write.side_effect = write
    eid = _add(AddAcceptance(add_store, db=project_db), "export", "Retry export.", reply=text)
    drain(project_db, _all_steps(project_db, add_store, hub))
    episode = add_store.load_episode(eid)
    assert episode["stage"] == 5
    with add_store.transaction(readonly=True) as cur:
        cur.execute("SELECT entry_type, extra FROM project_entries")
        rows = cur.fetchall()
    assert any(row["entry_type"] == "timeline" for row in rows) == with_timeline
    if not with_timeline:
        assert episode["outcome"] == "skipped"
        assert not episode["drafts"] and not rows
    cards = [row["extra"] for row in rows if row["entry_type"] == "experience"]
    if status != "verified":
        assert not cards
        assert not any(
            call.args[0] == "episode.review.experience" for call in hub.write.call_args_list
        )
    else:
        (card,) = cards
        assert card["exp_status"] == status
        assert card["card"]["failed_attempt"] == failure


def _two_attached(add_store, project_db, hub, first, second):
    """A Topic from a seed Episode, then two Episodes of other conversations attached to it and
    waiting for S4; returns the step context, their ids and the Topic as it is now."""
    acceptance = AddAcceptance(add_store, db=project_db)
    ctx = StepContext(add_store, hub)
    steps = [SegmentStep(project_db, ctx), ExtractStep(project_db, ctx),
             TopicStep(project_db, ctx), EntryStep(project_db, ctx)]  # fmt: skip
    _add(acceptance, "t0", "Pool size is 8 connections.", conversation="seed")
    drain(project_db, steps)
    assert _runtime(add_store, project_db, hub, formation_count=1).form_space("s")["ran"]
    ids = []
    for task, text, chat in (("t1", first, "a"), ("t2", second, "b")):
        if text.startswith("Pool size"):
            ids.append(_add(acceptance, task, text, conversation=chat))
        else:
            ids.append(
                _add(
                    acceptance,
                    task,
                    "The pool settings still cause timeouts. Adjust them and retest.",
                    conversation=chat,
                    reply=text,
                )
            )
    drain(project_db, steps[:3])
    assert [add_store.load_episode(eid)["stage"] for eid in ids] == [4, 4]
    (topic,) = add_store.read_topics("s")
    return ctx, ids, topic


def _race(monkeypatch, project_db, ctx):
    """The first S4 run reads its Topic, then the other Episode's S4 commits before it writes."""
    from memos.project_memory import entry_publish

    work = entries_module.EntryStep.work
    publish = entry_publish._publish
    runs = []

    def race(job):
        runs.append((job.episode_id, job.attempt))
        if len(runs) == 1:
            drain(project_db, [EntryStep(project_db, ctx)])

    def racing_publish(context, changes, job, run):
        # Attached jobs publish each type before work() returns.
        if job and any(
            item["kind"] in ("experience", "decision") for item in changes["draft_entries"].values()
        ):
            race(job)
        return publish(context, changes, job, run)

    monkeypatch.setattr(entry_publish, "_publish", racing_publish)

    def racing_work(self, job):
        result = work(self, job)
        if not any(eid == job.episode_id for eid, _ in runs):
            race(job)
        return result

    monkeypatch.setattr(entries_module.EntryStep, "work", racing_work)
    from datetime import timedelta

    from memos.project_dbs.item import AddStage
    from memos.project_memory.add_queue import Worker

    step = EntryStep(project_db, ctx)
    lease = timedelta(minutes=5)
    Worker(project_db, step, 1, lease).run_job(
        project_db.claim_job(AddStage.ORGANIZE_ENTRIES, lease)
    )
    return runs


def _lanes(add_store, episode_id):
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT organize_result FROM add_jobs WHERE episode_id = %s", (episode_id,))
        return cursor.fetchone()["organize_result"].get("lanes")


def test_entry_commits_on_one_topic_do_not_conflict(add_store, project_db, space, monkeypatch):
    first, second = (
        "Raised the pool after timeouts. Pool tests passed.",
        "Lowered the idle timeout. Pool tests passed.",
    )
    ctx, ids, before = _two_attached(add_store, project_db, _lane_hub(), first, second)
    runs = _race(monkeypatch, project_db, ctx)
    assert sorted(runs) == sorted((eid, 0) for eid in ids)  # no retry: no version failure
    for eid in ids:
        episode = add_store.load_episode(eid)
        assert (episode["stage"], episode["outcome"]) == (5, "committed")
        assert _lanes(add_store, eid) == dict.fromkeys(
            ("decision", "experience", "timeline"), "committed"
        )
    (topic,) = add_store.read_topics("s")
    assert sorted(t["content"] for t in topic["timeline"]) == sorted([first, second])
    assert sorted(e["card"]["apply_steps"] for e in topic["experiences"]) == sorted([first, second])
    assert topic["version"] == before["version"]  # entries never move the Topic version
    assert {row["conversation_id"] for row in topic["sources"]} >= {"a", "b"}  # merged


def test_a_changed_entry_row_is_merged_again(add_store, project_db, space, monkeypatch):
    statement = "Pool size is 8 connections."
    ctx, ids, before = _two_attached(add_store, project_db, _lane_hub(), statement, statement)
    (decision,) = before["decisions"]
    runs = _race(monkeypatch, project_db, ctx)
    late = runs[0][0]  # read first, wrote last: the decision row it reaffirmed had moved on
    # Only the changed entry returns to the S4 merge.
    episode = add_store.load_episode(late)
    assert (episode["stage"], episode["outcome"], episode["attempt"]) == (4, "pending", 0)
    retry = episode["organize_result"]["retry"]
    assert retry["round"] == 1
    assert [(row["kind"], row["reason"]) for row in retry["drafts"]] == [
        ("decision", "version_conflict")
    ]
    # The repair round fixes that draft and S4 merges it again.
    drain(project_db, [SegmentStep(project_db, ctx), ExtractStep(project_db, ctx),
                       TopicStep(project_db, ctx), EntryStep(project_db, ctx)])  # fmt: skip
    for eid in ids:
        episode = add_store.load_episode(eid)
        assert (episode["stage"], episode["outcome"], episode["attempt"]) == (5, "committed", 0)
    (topic,) = add_store.read_topics("s")
    (merged,) = topic["decisions"]
    assert merged["id"] == decision["id"] and merged["row_version"] == decision["row_version"] + 2
    # Both reaffirmations landed: the seed statement first, then each Episode's once.
    assert merged["sources"][0]["message_id"] == "t0"
    assert sorted(s["message_id"] for s in merged["sources"]) == ["t0", "t1", "t2"]


def test_a_disabled_type_is_a_skipped_lane(add_store, project_db, space, monkeypatch):
    from memos.project_memory import config

    monkeypatch.setattr(config, "ENTRY_TYPES", frozenset({"decision", "timeline"}))
    acceptance = AddAcceptance(add_store, db=project_db)
    episode_id = _add(acceptance, "t0", "Pool size is 8 connections.")
    drain(project_db, _all_steps(project_db, add_store, _lane_hub()))
    assert add_store.load_episode(episode_id)["outcome"] == "staged"
    assert _lanes(add_store, episode_id) == {
        "decision": "committed",
        "experience": "skipped",
        "timeline": "committed",
    }


def test_a_deleted_topic_ends_the_job_failed_at_once(add_store, project_db, space):
    hub = _lane_hub()
    acceptance = AddAcceptance(add_store, db=project_db)
    _add(acceptance, "seed", "Pool size is 8 connections.", conversation="seed")
    drain(project_db, _all_steps(project_db, add_store, hub))
    assert _runtime(add_store, project_db, hub, formation_count=1).form_space("s")["ran"]
    ctx = StepContext(add_store, hub)
    episode_id = _add(acceptance, "t1", "Pool size is 8 connections.")
    drain(project_db, [SegmentStep(project_db, ctx), ExtractStep(project_db, ctx),
                       TopicStep(project_db, ctx)])  # fmt: skip
    assert add_store.load_episode(episode_id)["stage"] == 4
    with add_store.transaction() as cursor:
        cursor.execute("DELETE FROM topics")
    assert drain(project_db, [EntryStep(project_db, ctx)]) == 1
    episode = add_store.load_episode(episode_id)
    assert (episode["stage"], episode["outcome"]) == (6, "failed")
    assert episode["error"]["reason"] == "SPACE_CLEARED"
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT failed_stage FROM add_jobs WHERE episode_id = %s", (episode_id,))
        assert cursor.fetchone()["failed_stage"] == 4  # the stage it failed at, for the gates
    status = acceptance.status("t1", "member")
    assert status["status"] == "failed"
    assert status["memory_views"]["project"]["error"]["reason"] == "SPACE_CLEARED"


def test_shared_experience_insert_and_repeated_updates(add_store, space):
    from memos.project_memory.add_attachment import refresh_topic_plan
    from memos.project_memory.add_commit import _write_topics
    from memos.project_memory.add_merge import prepare_merge
    from tests.project_memory.test_experience_batches import Hub, action, plan_with

    plan = plan_with()
    plan.update(space_id=space, attachment={"created_topic_ids": []})
    with add_store.transaction() as cur:
        for a in plan["assignments"]:
            cur.execute(
                """INSERT INTO topics (id,space_id,topic_name,topic_summary,topic_description,first_chat_time,last_chat_time)
              VALUES (%s,%s,'test','','',now(),now())""",
                (a["topic"]["id"], space),
            )
    hub = Hub(lambda ids: [action(ids[0])])
    for n in range(3):
        plan["entry_routes"] = {f"d{n}": ["A", "B"]}
        for a in plan["assignments"]:
            ep = a["episodes"][0]
            ep["space_id"] = space
            ep["drafts"][0].update(
                draft_id=f"d{n}",
                card={"task": "pool", "problem": "timeout", "apply_steps": "inspect"},
                content="pool",
            )
        changes = prepare_merge(hub, refresh_topic_plan(add_store, plan), store=add_store)
        with add_store.transaction() as cur:
            _, _, failures = _write_topics(cur, changes, {}, "2026-12-10T00:00:00Z", f"commit-{n}")
            assert not failures
            cur.execute(
                "SELECT topic_ids,version,extra FROM project_entries WHERE entry_type='experience'"
            )
            (row,) = cur.fetchall()
            assert set(row["topic_ids"]) == {"A", "B"}
            assert row["version"] == n + 1
            assert len(row["extra"]["sources"]) == n + 1

    # Unfiled S4 can revise the shared card without claiming either of its Topics.
    plan.pop("attachment")
    ep["drafts"][0].update(draft_id="unfiled", quote="pool")
    plan.update(assignments=[], staging_episode=ep, episode_id=ep["id"])
    changes = prepare_merge(hub, refresh_topic_plan(add_store, plan), store=add_store)
    assert changes["merged_draft_ids"] == ["unfiled"]
    assert not changes["linked_topic_ids"]
    with add_store.transaction() as cur:
        _, _, failures = _write_topics(cur, changes, {}, "2026-12-10T00:00:00Z", "unfiled")
        assert not failures
        cur.execute("SELECT topic_ids,version FROM project_entries WHERE entry_type='experience'")
        (shared,) = cur.fetchall()
        assert set(shared["topic_ids"]) == {"A", "B"}
        assert shared["version"] == 4


def test_experience_recall_filters_each_pool_before_top_12(add_store, space):
    from memos.project_memory.entry_recall import recall_entries

    with add_store.transaction() as cur:
        for prefix, topics in [("own", ["A", "C"]), ("other", ["C"]), ("staged", [])]:
            for index in range(14):
                cur.execute(
                    """INSERT INTO project_entries
                    (id, topic_ids, space_id, entry_type, content, chat_time)
                    VALUES (%s,%s,%s,'experience','pool',now())""",
                    (f"{prefix}-{index}", topics, space),
                )
        for group, prefix in [("assigned", "own"), ("other", "other")]:
            rows = recall_entries(
                cur,
                schema=add_store.schema_name,
                space_id=space,
                draft={"kind": "experience", "content": "pool"},
                topic_ids=["A", "B"],
                experience_scope=group,
            )
            assert len(rows) == 12 and all(row["id"].startswith(prefix) for row in rows)


def test_staged_decision_recalls_other_topics_and_retries_only_the_conflict(
    add_store, project_db, space, monkeypatch
):
    hub = _lane_hub()
    write = hub.write.side_effect

    def unassigned(scope, prompt, inputs):
        if scope == "episode.assign":
            return {"attachments": []}
        return write(scope, prompt, inputs)

    hub.write.side_effect = unassigned
    text = "Pool size is 8 connections."
    ctx, ids, before = _two_attached(add_store, project_db, hub, text, text)
    assert all(add_store.load_episode(eid)["topic_plan"]["staging_episode"] for eid in ids)
    runs = _race(monkeypatch, project_db, ctx)
    late = add_store.load_episode(runs[0][0])
    assert late["stage"] == 4
    assert late["organize_result"]["retry"]["drafts"][0]["kind"] == "decision"
    drain(project_db, _all_steps(project_db, add_store, hub))
    assert all(add_store.load_episode(eid)["outcome"] == "staged" for eid in ids)
    assert len([c for c in hub.write.call_args_list if c.args[0] == "draft.repair"]) == 0
    (topic,) = add_store.read_topics(space)
    (decision,) = topic["decisions"]
    assert decision["id"] == before["decisions"][0]["id"]
    assert sorted(s["message_id"] for s in decision["sources"]) == ["t0", "t1", "t2"]
    with add_store.transaction(readonly=True) as cur:
        cur.execute("SELECT count(*) AS n FROM project_entries WHERE entry_type='decision'")
        assert cur.fetchone()["n"] == 1
    calls = sum(c.args[0] == "dec.status" for c in hub.write.call_args_list)
    assert _runtime(add_store, project_db, hub, formation_count=2).form_space(space)["ran"]
    assert sum(c.args[0] == "dec.status" for c in hub.write.call_args_list) == calls


def test_partial_staging_repair_preserves_completed_drafts():
    plan = {
        "assignments": [],
        "staging_episode": {"drafts": [{"draft_id": "ok"}, {"draft_id": "partial"}]},
    }
    entries_module._mark_committed(
        plan, {"partial"}, {"partial": {"kind": "experience", "entries": ["a", "b"]}}, {"b"}
    )
    ok, partial = plan["staging_episode"]["drafts"]
    assert ok["committed"] and not partial["committed"]
    assert partial["committed_entry_ids"] == ["a"]
    assert partial["retry_entry_ids"] == ["b"]


def test_concurrent_same_experience_refreshes_only_new_candidate(
    add_store, project_db, space, monkeypatch
):
    text = "Raised the pool after timeouts. Pool tests passed."
    ctx, _, _ = _two_attached(add_store, project_db, _lane_hub(), text, text)
    runs = _race(monkeypatch, project_db, ctx)
    late = add_store.load_episode(runs[0][0])
    assert late["stage"] == 4
    assert [item["kind"] for item in late["organize_result"]["retry"]["drafts"]] == ["experience"]
    plan = late["topic_plan"]
    drafts = plan["assignments"][0]["episodes"][0]["drafts"]
    exp = next(d for d in drafts if d["kind"] == "experience")
    assert not exp["committed"] and "retry_entry_ids" not in exp
    assert all(d["committed"] for d in drafts if d["kind"] == "timeline")
    assert len(add_store.read_topics(space)[0]["experiences"]) == 1
    from tests.project_memory.test_experience_batches import Hub, action

    hub = Hub(lambda ids: [action(ids[0])])
    drain(project_db, [EntryStep(project_db, StepContext(add_store, hub))])
    assert add_store.load_episode(runs[0][0])["stage"] == 5
    (card,) = add_store.read_topics(space)[0]["experiences"]
    assert len(card["sources"]) == 2 and hub.batches == [[card["id"]]]


@pytest.mark.parametrize(
    "detached,slow,ready",
    [
        (False, "prepare_experiences", ("timeline",)),
        (False, "prepare_timeline", ("experiences",)),
        (True, "prepare_experiences", ("timeline", "decisions")),
        (True, "plan_status", ("timeline", "experiences")),
    ],
)
def test_s4_publishes_ready_entries_before_slow_kind(
    add_store, project_db, space, monkeypatch, detached, slow, ready
):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta
    from threading import Event
    from time import monotonic, sleep

    from memos.project_dbs.item import AddStage
    from memos.project_memory import add_merge
    from memos.project_memory.add_queue import Worker
    from memos.project_memory.store import RetrievalStore, Scope

    hub = _lane_hub()
    text = "Raised the pool after timeouts."
    if detached:
        acceptance = AddAcceptance(add_store, db=project_db)
        _add(acceptance, "t0", "Pool size is 8 connections.", conversation="seed")
        eid = _add(
            acceptance,
            "t1",
            "The pool settings still cause timeouts. Adjust them and retest.",
            conversation="a",
            reply=text,
        )
        drain(project_db, _all_steps(project_db, add_store, hub))
        runtime = _runtime(add_store, project_db, hub, formation_count=2)
        if slow == "plan_status":
            from dataclasses import replace

            runtime.embedder = Mock(side_effect=lambda texts: [[1, 0, 0] for _ in texts])
            runtime.embedding_model_id = "m"
            runtime.context = replace(
                runtime.context, embedder=runtime.embedder, embedding_model_id="m"
            )
    else:
        ctx, _, _ = _two_attached(add_store, project_db, hub, text, text)
        lease = timedelta(minutes=5)
        job = project_db.claim_job(AddStage.ORGANIZE_ENTRIES, lease)
        eid = job.episode_id
        worker = Worker(project_db, EntryStep(project_db, ctx), 1, lease)

    if not detached:
        write = hub.write.side_effect

        def update(scope, prompt, inputs):
            if scope == "episode.metadata":
                return {
                    "summary": "Updated pool",
                    "description": "当前做法：Use a shared pool.\n\n当前进展：Updated pool sizing",
                }
            return write(scope, prompt, inputs)

        hub.write.side_effect = update
    summary = "Connection pool" if detached else "Updated pool"
    entered, release = Event(), Event()
    original = getattr(add_merge, slow)

    def wait(*args, **kwargs):
        entered.set()
        assert release.wait(15)
        return original(*args, **kwargs)

    monkeypatch.setattr(add_merge, slow, wait)
    reader = RetrievalStore(project_db)
    scope = Scope(None, ("s",))
    with ThreadPoolExecutor(1) as pool:
        future = (
            pool.submit(runtime.form_space, "s") if detached else pool.submit(worker.run_job, job)
        )
        try:
            assert entered.wait(5)
            deadline = monotonic() + 3
            while monotonic() < deadline:
                topics = add_store.read_topics("s")
                if (
                    topics
                    and topics[0]["topic_summary"] == summary
                    and all(topics[0][field] for field in ready)
                ):
                    break
                sleep(0.03)
            assert topics and all(topics[0][field] for field in ready)
            topic = topics[0]
            pending = {
                "prepare_experiences": "experiences",
                "prepare_timeline": "timeline",
                "plan_status": "decisions",
            }
            assert not topic[pending[slow]]
            assert topic["committed_at"]
            assert topic["topic_summary"] == summary
            assert (
                topic["topic_description"]
                == f"当前做法：Use a shared pool.\n\n当前进展：{summary} sizing"
            )
            assert reader.get(scope, topic["id"])
            hits, _ = reader.recall(scope, "pool", None, None, 10, 0)
            found = {h.data["id"] for hit in hits for h in (hit, *hit.entries)}
            for field in ready:
                assert topic[field][0]["id"] in found
            episode = add_store.load_episode(eid)
            if detached:
                assert not episode["organize_result"].get("formation_entry_receipt")
            else:
                assert episode["stage"] == 4
        finally:
            release.set()
        result = future.result(timeout=10)
        if detached:
            assert result["ran"]
    assert add_store.load_episode(eid)["outcome"] == "committed"
    (topic,) = add_store.read_topics("s")
    assert [len(topic[k]) for k in ("timeline", "experiences", "decisions")] == [1, 1, 1]


def test_interrupted_s4_reuses_published_timeline(add_store, project_db, space, monkeypatch):
    from datetime import timedelta

    from memos.project_dbs.item import AddStage
    from memos.project_memory import add_merge
    from memos.project_memory.add_queue import Worker

    text = "Raised the pool after timeouts."
    ctx, _, _ = _two_attached(add_store, project_db, _lane_hub(), text, text)
    lease = timedelta(minutes=5)
    job = project_db.claim_job(AddStage.ORGANIZE_ENTRIES, lease)
    step = EntryStep(project_db, ctx)
    timeline = Mock(wraps=add_merge.prepare_timeline)
    monkeypatch.setattr(add_merge, "prepare_timeline", timeline)
    with monkeypatch.context() as patch:
        patch.setattr(add_merge, "prepare_experiences", Mock(side_effect=TimeoutError))
        with pytest.raises(TimeoutError):
            step.work(job)
    ep = add_store.load_episode(job.episode_id)
    assert ep["stage"] == 4 and not ep["commit_key"]
    assert ep["topic_plan"]["assignments"][0]["overview_done"]
    drafts = ep["topic_plan"]["assignments"][0]["episodes"][0]["drafts"]
    assert [d["kind"] for d in drafts if d.get("committed")] == ["timeline"]
    (before,) = add_store.read_topics("s")[0]["timeline"]
    Worker(project_db, step, 1, lease).run_job(job)
    assert add_store.load_episode(job.episode_id)["stage"] == 5
    (topic,) = add_store.read_topics("s")
    assert [t["id"] for t in topic["timeline"]] == [before["id"]]
    assert len(topic["experiences"]) == timeline.call_count == 1


def test_s4_lost_lease_rolls_back_publication_and_progress(add_store, project_db, space):
    from datetime import timedelta

    from memos.project_dbs.exceptions import LeaseLostError
    from memos.project_dbs.item import AddStage

    text = "Raised the pool after timeouts."
    ctx, _, _ = _two_attached(add_store, project_db, _lane_hub(), text, text)
    job = project_db.claim_job(AddStage.ORGANIZE_ENTRIES, timedelta(minutes=5))
    with add_store.transaction() as cur:
        cur.execute(
            "UPDATE add_jobs SET lease_until = clock_timestamp() WHERE episode_id = %s",
            (job.episode_id,),
        )
    with pytest.raises(LeaseLostError):
        EntryStep(project_db, ctx).work(job)
    (topic,) = add_store.read_topics("s")
    assert not topic["timeline"] and not topic["experiences"]
    ep = add_store.load_episode(job.episode_id)
    assert not ep["topic_plan"]["assignments"][0].get("overview_done")
    assert not any(
        d.get("committed") for d in ep["topic_plan"]["assignments"][0]["episodes"][0]["drafts"]
    )


def test_s4_model_failure_retries_only_unpublished_kind(add_store, project_db, space, monkeypatch):
    from datetime import timedelta

    from memos.project_dbs.item import AddStage
    from memos.project_memory import add_merge
    from memos.project_memory.add_queue import Worker
    from memos.project_memory.judge import ModelError

    text = "Raised the pool after timeouts."
    ctx, _, _ = _two_attached(add_store, project_db, _lane_hub(), text, text)
    lease = timedelta(minutes=5)
    job = project_db.claim_job(AddStage.ORGANIZE_ENTRIES, lease)
    write = ctx.hub.write.side_effect

    def update(scope, prompt, inputs):
        if scope == "episode.metadata":
            return {
                "summary": "Updated pool",
                "description": "当前做法：Use a shared pool.\n\n当前进展：Updated pool sizing",
            }
        return write(scope, prompt, inputs)

    ctx.hub.write.side_effect = update
    failed = Mock(side_effect=ModelError("unavailable"))
    monkeypatch.setattr(add_merge, "prepare_experiences", failed)
    Worker(project_db, EntryStep(project_db, ctx), 1, lease).run_job(job)
    assert failed.call_count == 1
    ep = add_store.load_episode(job.episode_id)
    assert ep["stage"] == 4
    retry = ep["organize_result"]["retry"]
    assert not ep["receipt_topic_ids"]
    assert ep["topic_plan"]["assignments"][0]["overview_done"]
    assert add_store.read_topics(space)[0]["topic_summary"] == "Updated pool"
    assert retry["reason"] == "MODEL_CALL_FAILED"
    assert [d["kind"] for d in retry["drafts"]] == ["experience"]
    (topic,) = add_store.read_topics("s")
    assert len(topic["timeline"]) == 1 and not topic["experiences"]


def _restart_after_publications(add_store, project_db, hub):
    """Interrupt the final pass after publication, then resume with a fresh step."""
    from datetime import timedelta

    from memos.project_dbs.item import AddStage
    from memos.project_memory.add_queue import Worker

    job = project_db.claim_job(AddStage.ORGANIZE_ENTRIES, timedelta(minutes=5))
    step = _all_steps(project_db, add_store, hub)[-1]
    step._prepare = Mock(side_effect=TimeoutError)
    with pytest.raises(TimeoutError):
        step.work(job)
    stored = add_store.load_episode(job.episode_id)
    assert not stored["receipt_topic_ids"]

    Worker(project_db, _all_steps(project_db, add_store, hub)[-1], 1, timedelta(minutes=5)).run_job(
        job
    )
    return stored


def test_unexecuted_member_correction_stores_candidate_alone(add_store, project_db, space):
    hub = _lane_hub()
    original = hub.write.side_effect
    correction = "Comparing totals misses duplicates. Compare counts per ID instead."

    def write(scope, prompt, inputs):
        if scope == "episode.extract.timeline":
            return {"drafts": []}
        result = original(scope, prompt, inputs)
        if scope == "episode.extract.experience":
            member, reply = inputs["episode"]
            (draft,) = result["drafts"]
            draft.update(
                message_id=member["id"],
                quote=correction,
                origin="member",
                content=correction,
                admission_basis=f"type:feedback｜feedback_id:{member['id']}｜reply_id:{reply['id']}｜reason:Correction acknowledged",
            )
            draft["card"].update(
                task="Check import",
                problem="Totals miss duplicates",
                apply_steps="Compare counts per ID.",
                status="candidate",
                signal="none",
                validation=None,
            )
        return result

    hub.write.side_effect = write
    _add(AddAcceptance(add_store, db=project_db), "import", correction, reply="Understood.")
    drain(project_db, _all_steps(project_db, add_store, hub))
    with add_store.transaction(readonly=True) as cur:
        cur.execute("SELECT entry_type, extra FROM project_entries")
        (entry,) = cur.fetchall()
    assert entry["entry_type"] == "experience"
    extra = entry["extra"]
    assert extra["exp_status"] == "candidate"
    assert extra["signal"] == "none" and extra["card"]["validation"] is None
