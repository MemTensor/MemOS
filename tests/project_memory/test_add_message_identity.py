"""Add keeps original message IDs while resolving the occurrence behind each quote."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from memos.project_memory.add_acceptance import AddAcceptance
from memos.project_memory.add_commit import DraftWitnessError, _assert_witnesses
from memos.project_memory.add_extraction import extract_episode
from memos.project_memory.extract.common import _verify_drafts
from tests.project_memory import test_add_commit


store = test_add_commit.store
add_store = test_add_commit.add_store


@pytest.fixture
def acceptance(store, project_db):
    # These tests intentionally preserve user-only and tool-only source messages.
    # Flush explicitly when the last message leaves a Turn open.
    return AddAcceptance(store, db=project_db)


def _submit(acceptance, number, text, *, mid="same", role="user"):
    return acceptance.accept(
        SimpleNamespace(
            task_id=f"task-{number}",
            user_id=f"user-{number}",
            session_id="chat",
            space_ids=["space"],
            messages=[{"role": role, "message_id": mid, "content": text}],
        )
    )


def _progress(mid, text):
    return {"kind": "timeline", "message_id": mid, "quote": text, "content": text}


def _writer(scope, prompt, inputs):
    if scope == "episode.summary":
        return {"episode_summary": "Release progress"}
    return {"drafts": [_progress(m["id"], m["content"]) for m in inputs["episode"]]}


def test_reused_id_preserves_authorship_and_source_refs(store, acceptance):
    # Same ID, same offsets, different authors and different statements.
    texts = ["CSV export shipped.", "PDF export shipped."]
    _submit(acceptance, 1, texts[0])
    _submit(acceptance, 2, texts[1])
    (eid,) = acceptance.close_open("space")
    episode = store.load_episode(eid)
    result = extract_episode(
        SimpleNamespace(write=_writer), episode, episode["messages"], entry_types=["timeline"]
    )
    drafts = result["drafts"]
    assert [d["quote"] for d in drafts] == texts
    for seq, draft in enumerate(drafts, 1):
        assert draft["origin_task_id"] == f"task-{seq}"
        assert draft["authors"] == [f"user-{seq}"]
        assert draft["sources"][0]["message_ids"] == ["same"]
        ref = draft["source_refs"][0]
        assert (ref["message_id"], ref["message_seq"]) == ("same", seq)
        assert draft["evidence"][0]["ref"] == ref
    assert [m["message_id"] for m in episode["messages"]] == ["same", "same"]
    _assert_witnesses(None, {**episode, "drafts": drafts})


def test_legacy_quote_must_identify_one_occurrence(store, acceptance):
    _submit(acceptance, 1, "Released CSV.")
    _submit(acceptance, 2, "Released PDF.")
    (eid,) = acceptance.close_open("space")
    ep = store.load_episode(eid)
    drafts, notes = _verify_drafts(
        [_progress("same", text) for text in ("Released CSV.", "Released", "Made up.")],
        ep,
        ep["messages"],
        [],
        [],
    )
    assert [d["quote"] for d in drafts] == ["Released CSV."]
    assert [note["reason"] for note in notes] == ["ambiguous_message_id", "quote_not_found"]
    original = drafts[0]
    legacy = deepcopy(original)
    legacy["source_refs"][0].pop("message_seq", None)
    legacy.pop("message_seq", None)
    _assert_witnesses(None, {**ep, "drafts": [legacy]})
    forged = deepcopy(original)
    forged["source_refs"][0]["message_seq"] = 2
    with pytest.raises(DraftWitnessError):
        _assert_witnesses(None, {**ep, "drafts": [forged]})


def test_cross_episode_adoption_with_reused_id(store, acceptance):
    proposal, approval = "Use PostgreSQL.", "Agreed, use PostgreSQL."
    _submit(acceptance, 1, proposal, role="assistant")
    acceptance.close_open("space")
    _submit(acceptance, 2, approval)
    (eid,) = acceptance.close_open("space")
    ep = store.load_episode(eid)

    def write(scope, prompt, inputs):
        if scope == "episode.summary":
            return {"episode_summary": approval}
        previous = inputs["prior"][0]["id"]
        current = inputs["episode"][0]["id"]
        return {
            "drafts": [
                {
                    "kind": "decision",
                    "origin": "adopted",
                    "message_id": current,
                    "content": proposal,
                    "quote": approval,
                    "context": [{"message_id": previous, "quote": proposal}],
                }
            ]
        }

    result = extract_episode(
        SimpleNamespace(write=write),
        ep,
        ep["messages"],
        ep["previous"]["messages"],
        entry_types=["decision"],
    )
    (draft,) = result["drafts"]
    assert draft["origin"] == "adopted"
    assert draft["context_refs"][0]["message_seq"] == 1
    assert draft["source_refs"][0]["message_seq"] == 2
    with store.transaction(readonly=True) as cur:
        _assert_witnesses(cur, {**ep, "drafts": [draft]})


def test_window_resume_preserves_occurrences_and_avoids_alias_collision(store, acceptance):
    texts = ["Released " + c * 180 + "." for c in "ABC"]
    _submit(acceptance, 1, texts[0])
    _submit(acceptance, 2, texts[1], mid="m1")
    _submit(acceptance, 3, texts[2])
    (eid,) = acceptance.close_open("space")
    ep = store.load_episode(eid)
    seen = []

    def write(scope, prompt, inputs):
        if scope == "episode.extract.timeline":
            seen.extend(m["id"] for m in inputs["episode"])
        return _writer(scope, prompt, inputs)

    def run(**kwargs):
        return extract_episode(
            SimpleNamespace(write=write),
            ep,
            ep["messages"],
            input_budget=300,
            entry_types=["timeline"],
            **kwargs,
        )

    saved = []
    full = run(on_window=saved.append)
    assert len(set(seen)) == 3 and seen[1] == "m1"
    original_ids = seen.copy()
    checkpoint = next(s for s in saved if s["windows_done"] == 1)
    seen.clear()
    resumed = run(checkpoint=checkpoint)
    assert seen == original_ids[-1:]
    assert resumed["drafts"] == full["drafts"]
    # An old checkpoint without the alias mapping must replay all affected windows.
    checkpoint["reading"].pop("message_aliases")
    seen.clear()
    assert run(checkpoint=checkpoint)["drafts"] == full["drafts"]
    assert seen == original_ids
    assert [d["message_seq"] for d in full["drafts"]] == [1, 2, 3]
    assert [d["source_refs"][0]["message_id"] for d in full["drafts"]] == ["same", "m1", "same"]


def test_identical_reports_keep_distinct_witnesses_and_reject_ambiguous_legacy_refs(
    store, acceptance
):
    text = "Released CSV."
    _submit(acceptance, 1, text)
    _submit(acceptance, 2, text)
    (eid,) = acceptance.close_open("space")
    ep = store.load_episode(eid)
    result = extract_episode(
        SimpleNamespace(write=_writer), ep, ep["messages"], entry_types=["timeline"]
    )
    draft, other = result["drafts"]
    assert draft["draft_id"] != other["draft_id"]
    assert [
        (d["origin_task_id"], d["source_refs"][0]["message_seq"]) for d in result["drafts"]
    ] == [("task-1", 1), ("task-2", 2)]
    _assert_witnesses(None, {**ep, "drafts": result["drafts"]})
    forged = deepcopy(draft)
    forged["source_refs"][0]["message_seq"] = 2
    forged["origin_task_id"] = "task-2"
    with pytest.raises(DraftWitnessError):
        _assert_witnesses(None, {**ep, "drafts": [forged]})
    draft["source_refs"][0].pop("message_seq")
    _assert_witnesses(None, {**ep, "drafts": [draft]})
    draft.pop("message_seq")
    with pytest.raises(DraftWitnessError, match="Draft source"):
        _assert_witnesses(None, {**ep, "drafts": [draft]})


def test_tool_id_reuse_is_local_to_each_conversation_and_space(store, acceptance):
    with store.transaction() as cur:
        cur.execute(
            "INSERT INTO spaces(id, project_id, space_name) VALUES ('other','project','Other')"
        )
    for session in ("chat", "another"):
        for num in (1, 2):
            acceptance.accept(
                SimpleNamespace(
                    task_id=f"{session}-{num}",
                    user_id=f"user-{num}",
                    session_id=session,
                    space_ids=["space", "other"],
                    messages=[
                        {"role": "user", "message_id": f"u{num}", "content": "Check export."},
                        {
                            "role": "tool",
                            "message_id": "result",
                            "tool_call_id": f"cmd{num}",
                            "content": f"Export {num} passed.",
                        },
                    ],
                )
            )
        closed = acceptance.close_open("space", session) + acceptance.close_open("other", session)
        assert len(closed) == 2
        for eid in closed:
            ep = store.load_episode(eid)
            drafts, notes = _verify_drafts(
                [_progress("result", f"Export {num} passed.") for num in (1, 2)],
                ep,
                ep["messages"],
                [],
                [],
            )
            assert notes == []
            assert [d["origin_task_id"] for d in drafts] == [f"{session}-1", f"{session}-2"]
            assert [d["source_refs"][0]["message_seq"] for d in drafts] == [2, 4]
            _assert_witnesses(None, {**ep, "drafts": drafts})
