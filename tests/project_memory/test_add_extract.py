"""S2 (ExtractStep) on PostgreSQL: Drafts, the summary and its vector of an Episode."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from memos.project_memory.add_acceptance import AddAcceptance
from memos.project_memory.add_queue.steps import ExtractStep, SegmentStep, StepContext
from tests.project_memory import test_add_store
from tests.project_memory.helpers import drain, extract_reply, model_hub, review_reply


add_store = test_add_store.add_store


@pytest.fixture
def space(add_store):
    with add_store.transaction() as cursor:
        cursor.execute("INSERT INTO spaces (id, project_id, space_name) VALUES ('s', 'p', 'S')")
    return "s"


def _steps(project_db, store, hub, embedder=None):
    ctx = StepContext(store, hub, embedder=embedder)
    return [SegmentStep(project_db, ctx), ExtractStep(project_db, ctx)]


def _draft_writer(summary, message_id, quote):
    """An extraction that keeps one decision, so the Episode keeps its summary."""
    hub = model_hub()
    reply = {
        "episode_summary": summary,
        "drafts": [
            {"kind": "decision", "message_id": message_id, "quote": quote, "content": quote}
        ],
    }
    hub.write.side_effect = lambda scope, _prompt, _inputs: extract_reply(scope, reply)
    return hub


def _accept(store, project_db, *messages, task="task"):
    # Without a conversation id the Episode closes with the request (no_conversation).
    (episode_id,) = (
        AddAcceptance(store, db=project_db)
        .accept(SimpleNamespace(task_id=task, user_id="member", space_ids=["s"],
                                messages=list(messages)))
        .closed_episode_ids
    )  # fmt: skip
    return episode_id


def test_extraction_writes_drafts_and_the_summary_vector(add_store, project_db, space):
    hub = _draft_writer("run checks, all green", "q", "run checks")
    embed = Mock(side_effect=lambda texts: [[1, 0, 0] for _ in texts])
    episode_id = _accept(
        add_store,
        project_db,
        {"role": "user", "message_id": "q", "content": "run checks"},
        {
            "role": "assistant",
            "message_id": "c",
            "content": "checking",
            "tool_calls": [
                {"type": "function", "id": "call", "function": {"name": "check", "arguments": "{}"}}
            ],
        },
        {"role": "tool", "message_id": "t", "tool_call_id": "call", "content": "verbose"},
        {"role": "assistant", "message_id": "a", "content": "all green"},
    )
    assert drain(project_db, _steps(project_db, add_store, hub, embed)) == 2
    with add_store.transaction(readonly=True) as cur:
        # One turn: every row of the request carries turn_seq 1 (S1 writes no turn rows; the
        # turn vector comes from the acceptance fast path, not run here).
        cur.execute("SELECT DISTINCT message_id, turn_seq FROM messages ORDER BY message_id")
        assert [(r["message_id"], r["turn_seq"]) for r in cur.fetchall()] == [
            ("a", 1), ("c", 1), ("q", 1), ("t", 1)]  # fmt: skip
        cur.execute("SELECT episode_summary, embedding::text FROM episodes")
        assert cur.fetchall() == [
            {"episode_summary": "run checks, all green", "embedding": "[1,0,0]"}
        ]
    episode = add_store.load_episode(episode_id)
    assert (episode["stage"], episode["outcome"]) == (3, "pending")
    assert [draft["quote"] for draft in episode["drafts"]] == ["run checks"]
    assert episode["extract_status"] == "drafted" and episode["extracted_at"] is not None
    with add_store.transaction(readonly=True) as cur:
        cur.execute("SELECT organize_result FROM add_jobs WHERE episode_id = %s", (episode_id,))
        organize = cur.fetchone()["organize_result"]
    assert "extraction" not in organize
    assert organize["anchors"] == []
    assert organize["extract"]["status"] == "drafted"
    assert organize["extract"]["windows_done"] == 1


def test_reviewed_out_experience_does_not_survive_the_s2_checkpoint(add_store, project_db, space):
    hub = model_hub()
    text = "The report code lives in the export module."
    candidate = {
        "kind": "experience",
        "message_id": "a",
        "quote": text,
        "content": text,
        "card": {"task": "report", "problem": "location", "apply_steps": "Look in export."},
    }

    def write(scope, _prompt, inputs):
        if scope == "episode.review.experience":
            result = review_reply(inputs)
            result["reviews"][0]["has_reuse_value"] = False
            return result
        return extract_reply(scope, {"episode_summary": text, "drafts": [candidate]})

    hub.write.side_effect = write
    eid = _accept(
        add_store,
        project_db,
        {"role": "user", "message_id": "q", "content": "Where is the report code?"},
        {"role": "assistant", "message_id": "a", "content": text},
    )
    assert drain(project_db, _steps(project_db, add_store, hub)) == 2
    episode = add_store.load_episode(eid)
    assert episode["outcome"] == "skipped" and not episode["drafts"]
    with add_store.transaction(readonly=True) as cur:
        cur.execute("SELECT organize_result FROM add_jobs WHERE episode_id = %s", (eid,))
        (note,) = cur.fetchone()["organize_result"]["extract"]["draft_notes"]
    assert note["reason"] == "experience_review_has_reuse_value"


def test_language_sample_survives_queryless_episodes_without_requiring_drafts(
    add_store, project_db, space
):
    hub = model_hub()
    hub.write.return_value = {"episode_summary": "", "drafts": []}
    acceptance = AddAcceptance(add_store, db=project_db)
    query = "请检查导出。"
    for i, (role, text) in enumerate(
        [
            ("user", query),
            ("assistant", "Checking the export."),
            ("assistant", "The export succeeded."),
        ]
    ):
        acceptance.accept(
            SimpleNamespace(
                task_id=f"t{i}",
                user_id="member",
                space_ids=[space],
                session_id="same-conversation",
                messages=[{"role": role, "message_id": f"m{i}", "content": text}],
            )
        )
        (episode_id,) = acceptance.close_open(space)
        drain(project_db, _steps(project_db, add_store, hub))
        assert add_store.load_episode(episode_id)["user_language_sample"] == query
    calls = [
        call.args[2]
        for call in hub.write.call_args_list
        if call.args[0] == "episode.extract.experience"
    ]
    assert [item["user_language_sample"] for item in calls] == [query] * 3


def test_nothing_drafted_ends_skipped_with_stage_usage(add_store, project_db, space):
    from memos.llms.usage import CHAT, record_usage

    hub = model_hub()

    def write(scope, _prompt, _inputs):
        record_usage(CHAT, "chat-m", {"prompt_tokens": 40, "completion_tokens": 2})
        return {"episode_summary": "", "drafts": []}

    hub.write.side_effect = write
    episode_id = _accept(
        add_store, project_db, {"role": "user", "content": "We decided to keep weekly reviews."}
    )
    drain(project_db, _steps(project_db, add_store, hub))
    episode = add_store.load_episode(episode_id)
    assert (episode["stage"], episode["outcome"]) == (5, "skipped")
    status = AddAcceptance(add_store, db=project_db).status("task", "member")
    assert status["status"] == "completed"
    with add_store.transaction(readonly=True) as cur:
        cur.execute("SELECT stage_events FROM add_jobs WHERE episode_id = %s", (episode_id,))
        events = cur.fetchone()["stage_events"]
    assert [(row["event"], row["stage"]) for row in events] == [
        ("opened", "episode_open"),
        ("turn", "episode_open"),
        ("closed", "segment"),
        ("claimed", "segment"),
        ("stage_done", "segment"),
        ("claimed", "extract"),
        ("stage_done", "extract"),
        ("finished", "done"),
    ]
    assert events[1]["detail"]["chars"] == len("We decided to keep weekly reviews.")
    assert events[2]["detail"] == {"reason": "no_conversation"}
    done = events[-2]["detail"]
    assert done["next_stage"] == "done" and done["outcome"] == "skipped"
    assert done["usage"][0]["total_tokens"] == 168 and done["run_ms"] >= 0
    assert events[-2]["detail"]["outcome"] == "skipped"
    metrics = status["memory_views"]["project"]["metrics"]
    assert metrics["completed_at"] is not None and metrics["usage"]["total_tokens"] == 168


def test_dropped_drafts_are_kept_with_the_episode(add_store, project_db, space):
    hub = model_hub()
    # The quote is not in the message, so this draft cannot be kept.
    hub.write.return_value = {
        "episode_summary": "导出",
        "drafts": [{"kind": "decision", "content": "导出 csv", "message_id": "x", "quote": "?"}],
    }
    episode_id = _accept(add_store, project_db, {"role": "user", "content": "Export prices."})
    drain(project_db, _steps(project_db, add_store, hub))
    episode = add_store.load_episode(episode_id)
    assert episode["outcome"] == "skipped"
    assert "DRAFT_MESSAGE_NOT_IN_EPISODE" in episode["warnings"]
    assert episode["draft_notes"][0]["reason"] == "message_not_in_episode"


@pytest.mark.parametrize("failures", [0, 1, 2])
def test_only_the_summary_vector_is_retried(add_store, project_db, space, failures):
    hub = _draft_writer("verify release", "v", "verify release")
    down = ConnectionError("provider unavailable")
    embed = Mock(side_effect=[down] * failures + [[[0, 1, 0]]])
    episode_id = _accept(
        add_store,
        project_db,
        {"role": "user", "message_id": "v", "content": "verify release"},
        {"role": "assistant", "message_id": "r", "content": "release verified"},
    )
    assert drain(project_db, _steps(project_db, add_store, hub, embed)) == 2 + failures
    with add_store.transaction(readonly=True) as cur:
        cur.execute("SELECT DISTINCT turn_embed_status FROM messages")
        assert cur.fetchall() == [{"turn_embed_status": "pending"}]  # S1 embeds nothing
        cur.execute("SELECT episode_summary, embedding::text FROM episodes")
        assert cur.fetchone() == {"episode_summary": "verify release", "embedding": "[0,1,0]"}
    assert hub.write.call_count == 4
    assert embed.call_count == 1 + failures
    episode = add_store.load_episode(episode_id)
    assert (episode["stage"], episode["attempt"], episode["warnings"]) == (3, 0, [])


def test_the_last_try_keeps_the_summary_without_a_vector(add_store, project_db, space):
    hub = _draft_writer("verify release", "v", "verify release")
    embed = Mock(side_effect=ConnectionError("provider unavailable"))
    episode_id = _accept(
        add_store, project_db, {"role": "user", "message_id": "v", "content": "verify release"}
    )
    assert drain(project_db, _steps(project_db, add_store, hub, embed)) == 4
    assert hub.write.call_count == 4 and embed.call_count == 3
    episode = add_store.load_episode(episode_id)
    assert (episode["stage"], episode["outcome"]) == (3, "pending")
    assert episode["warnings"] == ["EVIDENCE_EMBEDDING_UNAVAILABLE"]
    assert episode["episode_summary"] == "verify release"


def test_retry_keeps_successful_kinds_and_summary_in_job(add_store, project_db, space):
    from collections import Counter

    from memos.project_memory.judge import ModelError

    hub = model_hub()
    calls = Counter()

    def write(scope, _prompt, _inputs):
        calls[scope] += 1
        if scope == "episode.extract.timeline" and calls[scope] == 1:
            raise ModelError("retry timeline")
        return extract_reply(
            scope,
            {
                "episode_summary": "use CSV",
                "drafts": [
                    {
                        "kind": "decision",
                        "message_id": "q",
                        "quote": "use CSV",
                        "content": "use CSV",
                    }
                ],
            },
        )

    hub.write.side_effect = write
    episode_id = _accept(
        add_store, project_db, {"role": "user", "message_id": "q", "content": "use CSV"}
    )
    assert drain(project_db, _steps(project_db, add_store, hub)) == 3
    assert calls == {
        "episode.summary": 1,
        "episode.extract.decision": 1,
        "episode.extract.experience": 1,
        "episode.extract.timeline": 2,
    }
    assert [d["quote"] for d in add_store.load_episode(episode_id)["drafts"]] == ["use CSV"]


@pytest.mark.parametrize("failure", ["invalid", "parse", "unavailable"])
def test_summary_recovery_is_embedded_and_observable_without_redrafting(
    add_store, project_db, space, failure, caplog
):
    from collections import Counter

    from memos.project_memory.judge import ModelOutputError, ModelRequestError

    text = "Use CSV for exports."
    hub = _draft_writer("Export 888 files.", "q", text)
    write = hub.write.side_effect

    def respond(scope, prompt, inputs):
        if scope == "episode.summary" and failure != "invalid":
            error = ModelOutputError if failure == "parse" else ModelRequestError
            raise error("private-response")
        return write(scope, prompt, inputs)

    hub.write.side_effect = respond
    embed = Mock(
        side_effect=[ConnectionError(), [[1, 0, 0]]] if failure == "invalid" else None,
        return_value=[[1, 0, 0]],
    )
    eid = _accept(add_store, project_db, {"role": "user", "message_id": "q", "content": text})
    drain(project_db, _steps(project_db, add_store, hub, embed))
    episode = add_store.load_episode(eid)
    assert episode["stage"] == 3
    assert episode["episode_summary"] == text
    counts = Counter(c.args[0] for c in hub.write.call_args_list)
    assert counts["episode.extract.decision"] == 1
    assert counts["episode.summary"] == 3
    assert all(c.args == ([text],) for c in embed.call_args_list)
    with add_store.transaction(readonly=True) as cur:
        cur.execute(
            "SELECT organize_result->'extract' AS extraction FROM add_jobs WHERE episode_id=%s",
            (eid,),
        )
        extract = cur.fetchone()["extraction"]
        cur.execute("SELECT embedding IS NOT NULL AS embedded FROM episodes WHERE id=%s", (eid,))
        assert cur.fetchone()["embedded"]
    reason = {
        "invalid": "summary_unwitnessed_tokens",
        "parse": "summary_invalid_json",
        "unavailable": "summary_request_failed",
    }[failure]
    assert extract["embedding"]["status"] == "ready"
    assert extract["draft_notes"][-1]["reason"] == reason
    assert extract["draft_notes"][-1]["fallback"] == "quote"
    assert "DRAFT_" + reason.upper() in episode["warnings"]
    assert "fallback=quote" in caplog.text and reason in caplog.text and eid in caplog.text
    assert "private-response" not in caplog.text and text not in caplog.text
