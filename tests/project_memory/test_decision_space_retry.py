"""A failed Decision judgment must not lose a sibling Timeline or affect a second Space."""

from types import SimpleNamespace

import pytest

from memos.project_memory.judge import ModelRequestError
from tests.project_memory import test_add_runtime as queue
from tests.project_memory.helpers import drain, extract_reply, status_reply
from tests.project_memory.test_add_topics import hub_for


store = queue.store
add_store = queue.add_store


@pytest.mark.parametrize("outages", [0, 4, 11], ids=["bad-action", "over-ratio", "over-limit"])
def test_two_spaces_isolate_bad_actions_and_recover_from_outages(
    store, project_db, outages, caplog
):
    with store.transaction() as cur:
        cur.execute(
            "INSERT INTO spaces (id, space_name, project_id) VALUES ('other','T','project')"
        )
    reports = [
        "Acceptance covers the gateway only.",
        "The response deadline is 36 seconds.",
        "Gateway validation finished.",
    ]
    messages = [
        {
            "message_id": f"m{i}",
            "role": "assistant" if i % 2 else "user",
            "content": reports[i // 2] if i in (0, 2, 4) else "Acknowledged.",
        }
        for i in range(16)
    ]

    def run(space):
        hub = hub_for()
        normal = hub.write.side_effect
        calls = []

        def write(scope, prompt, inputs):
            if scope.startswith("episode.extract.") or scope == "episode.summary":
                drafts = [
                    {
                        "kind": "timeline" if i == 2 else "decision",
                        "message_id": f"m{i * 2}",
                        "content": text,
                        "quote": text,
                    }
                    for i, text in enumerate(reports)
                ]
                return extract_reply(scope, {"episode_summary": "Gateway review", "drafts": drafts})
            if scope != "dec.status":
                return normal(scope, prompt, inputs)
            calls.append(inputs)
            if space == "test" and len(calls) <= outages:
                raise ModelRequestError("synthetic outage")
            reply = status_reply(inputs)
            # This model never repairs the deadline action. Valid siblings must
            # survive, including re-filing in the later Formation pass.
            if space == "test" and not outages:
                bad = next(
                    row["id"] for row in inputs["new_decisions"] if row["content"] == reports[1]
                )
                next(a for a in reply["actions"] if a["id"] == bad)["id"] = "d9"
            return reply

        hub.write.side_effect = write
        runtime = queue._runtime(store, project_db, hub, formation_count=1)
        task = runtime.accept(
            SimpleNamespace(
                project_id="project",
                user_id="member",
                session_id=f"session-{space}",
                space_ids=[space],
                messages=messages,
            )
        )
        runtime.acceptance.close_open(space)
        drain(project_db, runtime.steps)
        runtime.form_space(space)
        result = runtime.status(task["task_id"], "member")
        assert result["status"] == "completed"
        assert len(calls) == (max(2, outages + 1) if space == "test" else 1)
        if space == "test" and outages:
            assert "event=s4_retry_ratio" not in caplog.text
            if outages == 11:
                assert "event=s4_service_retry" in caplog.text
        assert "previous_actions" not in calls[0]
        (topic,) = store.read_topics(space)
        expected = reports[:1] if space == "test" and not outages else reports[:2]
        assert sorted(d["content"] for d in topic["decisions"]) == sorted(expected)
        with store.transaction(readonly=True) as cur:
            cur.execute(
                "SELECT content,status FROM project_entries WHERE space_id=%s "
                "AND entry_type='decision' ORDER BY content",
                (space,),
            )
            assert [(r["content"], r["status"]) for r in cur.fetchall()] == [
                (t, 0) for t in sorted(expected)
            ]
        assert [e["content"] for e in topic["timeline"]] == reports[2:]

    run("test")
    run("other")


def test_worker_only_extends_real_outages_for_a_bounded_time():
    from datetime import timedelta
    from unittest.mock import Mock

    from memos.project_dbs.item import AddJob, AddStage, JsonPart
    from memos.project_memory.add_queue.worker import Worker
    from memos.project_memory.config import s4_settings
    from memos.project_memory.judge import ModelOutputError
    from tests.project_memory.test_add_logging import NOW

    db, step = Mock(), Mock()
    worker = Worker(db, step, 1, timedelta(minutes=10))
    job = AddJob(
        episode_id="ep",
        space_id="sp",
        conversation_key="conv",
        user_id="u",
        task_ids=["t"],
        stage=AddStage.ORGANIZE_ENTRIES,
        lease_token="lease",
        accept_time=NOW,
        update_time=NOW,
        attempt=s4_settings().max_retries,
    )
    for error in (ModelOutputError(), ModelRequestError(), ModelRequestError()):
        step.run.side_effect = error
        worker.run_job(job)
        call = db.retry_job.call_args
        if isinstance(error, ModelOutputError) or job.stage_events:
            assert call.args[2]["retry_exhausted"]
            continue
        assert not call.args[2].get("retry_exhausted")
        run = call.kwargs["entry_run"]
        assert run["provider_deadline"] == NOW.timestamp() + 7200
        assert 0 < call.args[1].total_seconds() <= 60
        job.stage_events = [JsonPart(event="stage_done", detail=run), JsonPart(event="claimed")]
        job.update_time += timedelta(hours=2)


def test_formation_provider_outages_do_not_split_successful_siblings(
    store, project_db, monkeypatch
):
    from unittest.mock import Mock

    from memos.project_memory import add_runtime

    runtime = queue._settled_runtime(store, project_db, queue._staging_hub())
    with monkeypatch.context() as m:
        m.setattr(
            add_runtime, "prepare_entries", Mock(side_effect=ModelRequestError("unavailable"))
        )
        for _ in range(5):
            result = runtime.form_space("test", force=True)
            assert result["reason"] == "MODEL_CALL_FAILED" and not result["exhausted"]
            (plan,) = add_runtime.pending_formation_plans(store, "test")
            assert len(plan["assignments"][0]["episodes"]) == 2
    assert runtime.form_space("test")["ran"]


def test_formation_records_request_timeout_before_force_can_reopen_it(
    store, project_db, monkeypatch
):
    from unittest.mock import Mock

    from memos.project_memory import add_runtime

    runtime = queue._settled_runtime(store, project_db, queue._staging_hub())
    with monkeypatch.context() as m:
        m.setattr(add_runtime, "prepare_entries", Mock(side_effect=ModelRequestError("outage")))
        assert not runtime.form_space("test", force=True)["exhausted"]
        with store.transaction() as cur:
            cur.execute("""UPDATE add_jobs SET organize_result=jsonb_set(organize_result,
                   '{formation_run,provider_deadline}', '0') WHERE organize_result ? 'formation_run'""")
        outcome = runtime.form_space("test", force=True)
        assert outcome["exhausted"] and outcome["reason"] == "MODEL_CALL_FAILED"
        assert runtime.form_space("test")["exhausted"]
        (plan,) = add_runtime.pending_formation_plans(store, "test")
        assert len(plan["assignments"][0]["episodes"]) == 2
    assert runtime.form_space("test", force=True)["ran"]
