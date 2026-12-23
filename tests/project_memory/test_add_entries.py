"""S4 (EntryStep) on PostgreSQL, and the four steps end to end."""

from __future__ import annotations

from unittest.mock import Mock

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
    decision_gate,
    drain,
    extract_reply,
    model_hub,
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
    assert acceptance.status("t1", "member")["status"] == "completed"  # staged for now
    second = _add(acceptance, "t2", "Keep the pool at 8 per worker.", conversation="b")
    drain(project_db, steps)

    assert acceptance.status("t2", "member")["memory_views"]["project"]["memory_ids"] == []
    runtime = _runtime(add_store, project_db, hub, formation_count=2)
    runtime.embedder = embed
    runtime.embedding_model_id = "m"
    assert runtime.form_space("s")["ran"]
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
            return {"summary": "Connection pool", "description": "Connection pool sizing"}
        raise AssertionError(f"Unexpected model operation {scope}")

    hub.write.side_effect = write
    # Continuation is answered "yes": every Episode here follows the one before it. The
    # decision gate keeps these statements (none is a personal preference), the staged seed is
    # new work Formation forms, the timeline/experience the lanes record are real changes
    # backed by this Episode, and a recalled entry is about the same matter; every other
    # question stays "no".
    keep = {
        "episode.boundary",
        "episode.gate.timeline",
        "episode.gate.experience",
        "exp.relevant",
        "exp.gate",
    }
    hub.judge.side_effect = lambda scope, state, questions: (
        decision_gate(questions)
        if scope == "episode.gate.decision"
        else {q: Answer(q, "yes" if scope in keep else "no") for q in questions}
    )
    return hub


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
    work = entries_module.EntryStep.work
    runs = []

    def racing_work(self, job):
        result = work(self, job)
        runs.append((job.episode_id, job.attempt))
        if len(runs) == 1:
            drain(project_db, [EntryStep(project_db, ctx)])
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
