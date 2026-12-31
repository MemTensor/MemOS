"""S3 (TopicStep) on PostgreSQL: assign an Episode to Topics, or stage it."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from memos.project_memory.add_acceptance import AddAcceptance
from memos.project_memory.add_queue.steps import (
    EntryStep,
    ExtractStep,
    SegmentStep,
    StepContext,
    TopicStep,
)
from memos.project_memory.judge import Answer
from tests.project_memory import test_add_store
from tests.project_memory.helpers import (
    drain,
    extract_reply,
    model_hub,
    status_reply,
)


add_store = test_add_store.add_store


@pytest.fixture
def space(add_store):
    with add_store.transaction() as cursor:
        cursor.execute("INSERT INTO spaces (id, project_id, space_name) VALUES ('s', 'p', 'S')")
    return "s"


def hub_for(*, cluster=True, assign=None, continues="yes"):
    """Extract one decision per Turn; stage on assignment unless `assign` names a Topic;
    Formation clusters every Episode it sees into one new Topic."""
    hub = model_hub()
    calls = []

    def write(scope, _prompt, inputs):
        calls.append((scope, inputs))
        if scope == "episode.summary" or scope.startswith("episode.extract."):
            message = inputs["episode"][0]
            return extract_reply(
                scope,
                {
                    "episode_summary": "connection pool sizing " + message["content"],
                    "drafts": [
                        {
                            "kind": "decision",
                            "message_id": message["id"],
                            "quote": message["content"],
                            "content": message["content"],
                        }
                    ],
                },
            )
        if scope == "dec.status":
            return status_reply(inputs)
        if scope == "episode.assign":
            if assign is None:
                return {"attachments": []}
            return {"attachments": [{
                "topic_id": assign, "relationship": "same_work",
                "same_deliverable": True, "positive_basis": "same_goal",
                "independently_deliverable": False,
                "affects_existing_decisions": True}]}  # fmt: skip
        if scope == "episode.formation":
            ids = [ep["id"] for ep in inputs["episodes"]] if cluster else []
            clusters = [{"episode_ids": ids, "name": "Connection pool sizing",
                         "deliverable": "connection pool sizing",
                         "independently_deliverable": True,
                         "affects_existing_decisions": False}]  # fmt: skip
            return {"clusters": clusters if cluster else []}
        if scope == "episode.metadata":
            return {
                "summary": "Connection pool",
                "description": "当前做法：Use a shared pool.\n\n当前进展：Connection pool sizing",
            }
        raise AssertionError(f"Unexpected model operation {scope}")

    hub.write.side_effect = write

    def judge(scope, _state, questions):
        if scope == "episode.boundary":
            return {q: Answer(q, continues) for q in questions}
        if scope == "exp.relevant":
            return {q: Answer(q, "yes") for q in questions}
        return {q: Answer(q, "no") for q in questions}

    hub.judge.side_effect = judge
    hub.calls = calls
    return hub


def _steps(project_db, store, hub, **settings):
    ctx = StepContext(store, hub, **settings)
    return [SegmentStep(project_db, ctx), ExtractStep(project_db, ctx), TopicStep(project_db, ctx)]


def _add(acceptance, task, text, conversation="chat"):
    acceptance.accept(
        SimpleNamespace(task_id=task, user_id="member", space_ids=["s"],
                        session_id=conversation,
                        messages=[{"message_id": task, "role": "user", "content": text}])
    )  # fmt: skip
    (episode_id,) = acceptance.close_open("s")
    return episode_id


def test_an_unassigned_episode_is_staged(add_store, project_db, space):
    hub = hub_for()
    acceptance = AddAcceptance(add_store, db=project_db)
    episode_id = _add(acceptance, "t1", "Pool size is 8 connections.")
    steps = _steps(project_db, add_store, hub)
    drain(project_db, steps)
    pending = add_store.load_episode(episode_id)
    assert (pending["stage"], pending["outcome"]) == (4, "pending")
    plan = pending["topic_plan"]
    assert plan["assignments"] == []
    assert plan["staging_episode"]["id"] == episode_id
    assert "messages" not in plan["staging_episode"]
    assert not add_store.read_staged("s")
    with add_store.transaction(readonly=True) as cur:
        cur.execute("SELECT count(*) AS n FROM project_entries")
        assert cur.fetchone()["n"] == 0
    assert acceptance.status("t1", "member")["status"] == "running"
    drain(project_db, [EntryStep(project_db, steps[-1].ctx)])
    episode = add_store.load_episode(episode_id)
    assert (episode["stage"], episode["outcome"], episode["topic_ids"]) == (5, "staged", [])
    assert episode["staged_status"] == "active" and episode["staged_reason"]
    assert episode["result"]["outcome"] == "staged"
    assert [row["id"] for row in add_store.read_staged("s")] == [episode_id]
    assert not add_store.read_topics("s")
    assert acceptance.status("t1", "member")["status"] == "running"


def test_s3_does_not_wait_for_prior_entries_or_form_pending_episodes(add_store, project_db, space):
    from tests.project_memory.test_add_runtime import _runtime

    hub = hub_for()
    runtime = _runtime(add_store, project_db, hub, formation_count=2)
    acceptance = runtime.acceptance
    first = _add(acceptance, "t1", "Pool size is 8 connections.")
    second = _add(acceptance, "t2", "Keep the pool at 8 per worker.")
    drain(project_db, runtime.steps[:3])
    assert [add_store.load_episode(e)["stage"] for e in (first, second)] == [4, 4]
    assert runtime.form_due_spaces() == []
    assert not any(
        c.args[0].startswith(("episode.formation", "dec.")) for c in hub.write.call_args_list
    )
    drain(project_db, runtime.steps[3:])
    assert add_store.staged_count(space) == 2
    assert not add_store.read_topics(space)
    assert len(runtime.form_due_spaces()) == 1
    (topic,) = add_store.read_topics(space)
    assert topic["topic_summary"] == "Connection pool"
    calls = {call.args[0]: call.args[2] for call in hub.write.call_args_list}
    samples = {
        ep["id"]: ep["user_language_sample"] for ep in calls["episode.formation"]["episodes"]
    }
    assert samples == {
        first: "Pool size is 8 connections.",
        second: "Keep the pool at 8 per worker.",
    }
    assert calls["episode.metadata"]["user_language_sample"] == samples[second]
    assert add_store.read_space(space)["formation_version"] == 0
    assert all(add_store.load_episode(e)["topic_ids"] == [topic["id"]] for e in (first, second))


def test_a_switch_drops_the_previous_topic_from_recall(add_store, project_db, space, monkeypatch):
    from memos.project_memory.add_queue.steps import topics

    seen = []

    def recall(episode, topics, ranked=None, **kwargs):
        seen.append(episode.get("previous"))
        return []

    monkeypatch.setattr(topics, "recall_candidates", recall)
    hub = hub_for(continues="no")
    acceptance = AddAcceptance(add_store, db=project_db)
    steps = _steps(project_db, add_store, hub)
    steps.append(EntryStep(project_db, steps[-1].ctx))
    _add(acceptance, "one", "We use the old API.")
    drain(project_db, steps)
    _add(acceptance, "two", "We ship on Friday.")
    drain(project_db, steps)
    # The third Episode continues the second.
    hub.judge.side_effect = lambda scope, state, questions: {
        q: Answer(q, "yes" if scope == "episode.boundary" else "no") for q in questions
    }
    _add(acceptance, "three", "We keep shipping on Friday.")
    drain(project_db, steps)
    # First Episode: nothing before it; second: does not continue; third: continues.
    assert seen[0] is None and seen[1] is None
    assert seen[2]["outcome"] == "staged"


def test_formation_duplicate_ids_preserve_staged_rows_without_repair():
    from datetime import datetime, timezone
    from unittest.mock import Mock

    from memos.project_memory.add_algorithm import organize_staged

    hub = Mock()
    duplicate = {"episode_ids": ["episode"]}
    hub.write.return_value = {"clusters": [duplicate, duplicate]}
    plan = organize_staged(
        hub,
        [{"id": "episode", "space_id": "space", "episode_summary": "Cache release notes"}],
        {"id": "space"},
        [],
        now=datetime.now(timezone.utc),
    )
    assert plan["formation"] is None and not plan["staged_updates"]
    hub.write.assert_called_once()
    hub.judge.assert_not_called()


@pytest.mark.parametrize("failures", [0, 1, 2, 3, 4])
def test_summary_embedding_across_s2_and_s3(add_store, project_db, space, failures):
    from unittest.mock import Mock

    hub = hub_for()
    embed = Mock(side_effect=[ConnectionError()] * failures + [[[1, 0, 0]]])
    eid = _add(AddAcceptance(add_store, db=project_db), "t1", "Pool size is 8.")
    steps = _steps(project_db, add_store, hub, embedder=embed, embedding_model_id="model")
    assert drain(project_db, steps) == 3 + min(2, failures)
    assert (
        len([s for s, _ in hub.calls if s.startswith(("episode.summary", "episode.extract."))]) == 4
    )
    episode = add_store.load_episode(eid)
    assert episode["stage"] == 4
    assert embed.call_count == min(4, 1 + failures)
    assert all(c.args == ([episode["episode_summary"]],) for c in embed.call_args_list)
    assert ("EVIDENCE_EMBEDDING_UNAVAILABLE" in episode["warnings"]) == (failures >= 3)
    with add_store.transaction(readonly=True) as cur:
        cur.execute("SELECT embedding::text FROM episodes")
        assert cur.fetchone()["embedding"] == (None if failures == 4 else "[1,0,0]")
    (job,) = project_db.get_task_jobs("t1")
    status = job.organize_result.extract["embedding"]["status"]
    assert status == ("failed" if failures == 4 else "ready")


@pytest.mark.parametrize(
    "change", ["summary", "model", "unknown", "version", "dim", "zero", "missing", "legacy"]
)
def test_s3_recomputes_an_untrusted_vector(add_store, project_db, space, monkeypatch, change):
    from unittest.mock import Mock

    from memos.project_memory import add_index

    hub = hub_for()
    eid = _add(AddAcceptance(add_store, db=project_db), "t1", "Pool size is 8.")
    steps = _steps(
        project_db, add_store, hub, embedder=Mock(return_value=[[1, 0, 0]]), embedding_model_id="v1"
    )
    drain(project_db, steps[:2])
    episode = add_store.load_episode(eid)
    model = {"model": "v2", "unknown": None}.get(change, "v1")
    if change == "summary":
        episode["episode_summary"] += "!"
    if change == "version":
        monkeypatch.setattr(add_index, "SUMMARY_PROJECTION_VERSION", 2)
    if change == "dim":
        monkeypatch.setattr(add_store, "dim", 4)
    if change in {"zero", "missing", "legacy"}:
        with add_store.transaction() as cur:
            if change == "legacy":
                cur.execute(
                    "UPDATE add_jobs SET organize_result = organize_result #- '{extract,embedding}'"
                )
            else:
                cur.execute(
                    "UPDATE episodes SET embedding = %s::vector",
                    ("[0,0,0]" if change == "zero" else None,),
                )
    embed = Mock(side_effect=ConnectionError())
    assert add_index.ranked_topics(add_store, episode, embed, model_id=model) == ([], True)
    embed.assert_called_once_with([episode["episode_summary"]])


def test_summary_reuse_preserves_ranking_and_assignment(add_store, project_db, space):
    from unittest.mock import Mock

    from memos.project_memory.add_index import ranked_topics

    with add_store.transaction() as cur:
        cur.execute("""INSERT INTO topics (id, space_id, topic_name, topic_summary, topic_description,
                     first_chat_time, last_chat_time, embedding) VALUES
                     ('topic_pool','s','Connection pool','Pool sizing','Pool sizing',now(),now(),'[1,0,0]'),
                     ('topic_log','s','Logging','Output','Log files',now(),now(),'[0,1,0]')""")
    hub = hub_for(assign="topic_pool")
    embed = Mock(return_value=[[1, 0, 0]])
    eid = _add(AddAcceptance(add_store, db=project_db), "t1", "Pool size is 8.")
    steps = _steps(project_db, add_store, hub, embedder=embed, embedding_model_id="v1")
    drain(project_db, steps[:2])
    episode = add_store.load_episode(eid)
    expected = ranked_topics(add_store, episode, embed)
    assert embed.call_count == 2
    assert ranked_topics(add_store, episode, embed, model_id="v1") == expected
    assert [topic["id"] for _, topic in expected[0]] == ["topic_pool", "topic_log"]
    assert drain(project_db, steps[2:]) == 1
    assert embed.call_count == 2
    assert add_store.load_episode(eid)["topic_ids"] == ["topic_pool"]


def test_recover_embedding_after_lexical_only_assignment(add_store, project_db, space):
    from unittest.mock import Mock

    from memos.project_memory.add_queue import QueueSettings
    from memos.project_memory.add_runtime import EpisodeAddRuntime

    def unavailable_summary(texts):
        if any(t.startswith("connection pool sizing ") for t in texts):
            raise ConnectionError()
        return [[0, 1, 0] for _ in texts]

    embed = Mock(side_effect=unavailable_summary)
    runtime = EpisodeAddRuntime(
        add_store,
        hub_for(),
        project_db,
        embedder=embed,
        embedding_model_id="m",
        queue_settings=QueueSettings(worker=False),
    )
    eid = _add(runtime.acceptance, "t1", "Pool size is 8.")
    drain(project_db, runtime.steps)
    original = add_store.load_episode(eid)
    assert original["stage"] == 5 and "EVIDENCE_EMBEDDING_UNAVAILABLE" in original["warnings"]
    embed.reset_mock()
    assert not runtime.recovery.backfill_summary("another", eid)
    assert not embed.called
    assert not runtime.recovery.backfill_summary(space, eid)
    embed.side_effect = None
    embed.return_value = [[1, 0, 0]]
    assert runtime.recovery.backfill_summary(space, eid)
    assert not runtime.recovery.backfill_summary(space, eid)
    assert embed.call_count == 2
    with add_store.transaction(readonly=True) as cur:
        cur.execute("SELECT embedding::text FROM episodes")
        assert cur.fetchone()["embedding"] == "[1,0,0]"
    recovered = add_store.load_episode(eid)
    for field in ("warnings", "stage", "topic_ids", "drafts", "outcome", "commit_key"):
        assert recovered[field] == original[field]


@pytest.mark.parametrize("result", ["match", "create", "unassigned"])
@pytest.mark.parametrize("select_existing", [False, True])
def test_s3_commits_once_across_concurrent_formation(
    add_store, project_db, space, result, select_existing
):
    """A Space scan must not invalidate another Episode's assignment or staging."""
    from tests.project_memory.test_add_runtime import _runtime

    hub = hub_for()
    runtime = _runtime(add_store, project_db, hub)
    _add(runtime.acceptance, "initial", "Pool size is 8.", "initial")
    drain(project_db, runtime.steps)
    runtime.form_space(space, force=True)
    (target,) = add_store.read_topics(space)
    staged = _add(runtime.acceptance, "waiting", "Pool size is 12.", "waiting")
    drain(project_db, runtime.steps)
    current = _add(runtime.acceptance, "new", "Pool size is 16.", "current")
    drain(project_db, runtime.steps[:2])
    answer = hub_for(assign=target["id"] if select_existing else None).write.side_effect
    calls = []
    completed = []

    def interleave(scope, prompt, inputs):
        if scope == "episode.assign":
            if "12." in inputs["episode_summary"]:
                return hub_for(assign=target["id"]).write.side_effect(scope, prompt, inputs)
            calls.append(inputs)
            if len(calls) == 1:
                completed.append(runtime.form_space(space, force=True))
        if scope == "episode.formation":
            if result != "create":
                reason = "existing_work" if result == "match" else "ambiguous"
                return {
                    "clusters": [],
                    "remain_staged": [{"episode_id": staged, "reason": reason}],
                }
            return {
                "clusters": [
                    {
                        "episode_ids": [staged],
                        "name": "Second pool",
                        "deliverable": "second pool",
                        "independently_deliverable": True,
                        "affects_existing_decisions": False,
                        "confidence": 0.98,
                    }
                ]
            }
        return answer(scope, prompt, inputs)

    hub.write.side_effect = interleave
    drain(project_db, runtime.steps[2:3])
    assert completed[0]["ran"]
    assert bool(completed[0]["created_topic_ids"]) == (result == "create")
    assert bool(completed[0]["moved"]) == (result != "unassigned")
    assert len(calls) == 1
    ep = add_store.load_episode(current)
    assert ep["stage"] == 4
    assert ep["topic_ids"] == ([target["id"]] if select_existing else [])
    assert "snapshot" not in ep["topic_plan"]
    assert add_store.read_space(space)["formation_version"] == 0


def test_formation_and_assignment_agree_on_an_omitted_summary():
    from datetime import datetime, timezone

    from memos.project_memory.add_algorithm import _assignment_input, organize_staged

    episode = {"id": "episode", "space_id": "space", "episode_summary": None}
    hub = hub_for()
    organize_staged(hub, [episode], {"id": "space"}, [], now=datetime.now(timezone.utc))
    formation = next(data for scope, data in hub.calls if scope == "episode.formation")
    assert (
        formation["episodes"][0]["summary"]
        == _assignment_input(episode, [])["episode_summary"]
        == ""
    )
    assert episode["episode_summary"] is None
