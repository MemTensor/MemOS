"""Screen historical targets only, with complete evidence for each selected pair."""

import json

from unittest.mock import Mock

import pytest

from memos.project_memory import decision_recall
from memos.project_memory.decision_select import (
    SelectionPendingError,
    inline_inputs,
    inline_matches,
    select_decisions,
)
from memos.project_memory.judge import Answer, ModelError, ModelHub


def history(key, parent=None):
    return {
        "id": key,
        "status": 2 if parent else 0,
        "content": "Use TLS. Timeout is 30 s.",
        "parent_decision_id": parent,
    }


def incoming(key):
    return {
        "id": key,
        "content": "Payment timeout is 60 s.",
        "quote": "支付接口超时改为 60 秒",
        "source_message": "Unrelated message context",
    }


def model(choices):
    engine = Mock()
    engine.generate.return_value = json.dumps({"answers": choices})
    return ModelHub(engine, jev={}), engine


def test_individual_recall_keeps_each_ranking_and_all_objections(monkeypatch):
    cur = Mock()
    cur.fetchall.return_value = [history("a"), history("b", "a"), history("c")]
    monkeypatch.setattr(decision_recall, "current_schema", lambda cur: "schema")
    channels = Mock(side_effect=[{"fts": ["c", "a"], "topic": ["a"]}, {"anchor": ["c"]}])
    monkeypatch.setattr(decision_recall, "_channels", channels)
    selected, stats, candidates = decision_recall.retrieve_candidates(
        cur,
        "simple",
        "space",
        {"x": {}, "replay": {}, "y": {}},
        1,
        {"eligible": 3, "replay": ["replay"]},
    )
    assert candidates == {"x": ["a"], "y": ["c"]}
    assert selected == ["a", "b", "c"]
    assert stats["selected"] == 3
    assert channels.call_count == 2
    assert cur.execute.call_args.args[1][0] == "space"


def test_no_candidates_or_empty_batch_needs_no_selection():
    selected, _, candidates = decision_recall.retrieve_candidates(
        Mock(), "simple", "space", {"d1": {}}, 1, {"eligible": 0, "replay": None}
    )
    assert selected == [] and candidates == {"d1": []}
    hub, engine = model({})
    assert select_decisions(hub, [], []) == ([], {})
    assert select_decisions(hub, [], [incoming("d1")], candidates) == ([], {})
    engine.generate.assert_not_called()


def test_shared_historical_targets_are_included_once_with_their_objections():
    old = [history("d0"), history("d1", "d0"), history("d2"), history("d3")]
    new = [incoming(k) for k in ["d4", "d5", "d6", "d7", "d8"]]
    hub, engine = model(
        {
            "d4": "matched",
            "d4:d0": "partial:d0.c2",
            "d5": "matched",
            "d5:d0": "partial:d0.c2",
            "d6": "none",
            "d7": "matched",
            "d7:d2": "conflict:d2.c1",
            "d8": "none",
        }
    )
    selected, pending = select_decisions(hub, old, new)
    assert selected == old
    inputs = inline_inputs(selected, pending)
    matches = inline_matches(inputs, json.loads(engine.generate.return_value)["answers"])
    assert set(matches) == {"d4", "d5", "d7"}
    assert matches["d4"] == matches["d5"]
    (target,) = matches["d4"]
    assert target["relation"] == "possible_partial_replace"
    assert target["clause"] == "d0.c2" and target["clause_text"] == "Timeout is 30 s."
    assert matches["d7"][0]["id"] == "d2"
    engine.generate.assert_not_called()
    assert set(inputs["history_clauses"]) == {"d0", "d2", "d3"}


def _combined(old, new, choices, candidates=None):
    hub, engine = model({})
    selected, pending = select_decisions(hub, old, new, candidates)
    engine.generate.assert_not_called()
    return inline_matches(inline_inputs(selected, pending), choices)


def test_selection_shows_speakers_only_for_eligible_parents():
    old = [
        {**history("d0"), "author_name": "Ann", "subject": "Write API"},
        {**history("d1"), "author_name": "Cara", "subject": "Read API"},
    ]
    new = {"id": "d2", "author_name": "Ben", "subject": "Write API", "content": "Timeout is 60 s."}
    hub = Mock()
    hub.judge.return_value = {
        "d2": Answer("d2", "matched"),
        "d2:d0": Answer("d2:d0", "conflict:d0.c2"),
    }
    _, matches = select_decisions(hub, old, [new], {"d2": ["d0"]})
    _, payload, _ = hub.judge.call_args.args
    assert payload["history_authors"] == {"d0": "Ann"}
    assert payload["history_subjects"] == {"d0": "Write API"}
    assert payload["incoming"][0]["subject"] == "Write API"
    assert payload["incoming"][0]["author_name"] == "Ben"
    assert matches["d2"][0]["relation"] == "possible_conflict"


def test_selection_rejects_incoming_pairs():
    with pytest.raises(ModelError):
        _combined(
            [history("d0")],
            [incoming("d1"), incoming("d2")],
            {"d1": "none", "d2": "none", "d1:d2": "partial:d2.c1"},
        )


@pytest.mark.parametrize(
    "choices",
    [
        {},
        {"d2": "matched"},
        {"d2": "none", "d2:d0": "update:d0.c1"},
        {"d2": "none", "d2:d1": "partial:d1.c1"},
        {"d2": "matched", "d2:d0": "partial:d0.c8"},
        {"d2": "matched", "d2:d0": ["not a choice"]},
        {"d2": "matched", "d2:d0": "made_up:d0.c1"},
        {"d2": "matched", "d2:d0": "partial:d1.c1"},
    ],
)
def test_missing_invalid_or_cross_candidate_choices_fail_closed(choices):
    with pytest.raises(ModelError):
        _combined([history("d0"), history("d1")], [incoming("d2")], choices, {"d2": ["d0"]})


def test_omitted_candidate_mapping_is_not_empty_recall():
    hub, engine = model({"d0": "none"})
    with pytest.raises(ModelError):
        select_decisions(hub, [], [incoming("d0")], {})
    engine.generate.assert_not_called()


def test_three_targets_plus_context_allowed_four_or_incomplete_pending():
    keys = ["d0", "d1", "d2", "d3"]
    old = [history(k) for k in keys] + [history("d4", "d0")]
    choices = {"d5": "matched", **{f"d5:{k}": f"update:{k}.c1" for k in keys[:3]}}
    assert len(_combined(old, [incoming("d5")], choices)["d5"]) == 3
    for answer in [
        dict(choices, **{"d5:d3": "update:d3.c1"}),
        {"d5": "incomplete"},
        {"d5": "overflow"},
    ]:
        with pytest.raises(SelectionPendingError):
            _combined(old, [incoming("d5")], answer)


def test_jev_uses_choice_questions_and_requires_complete_answers():
    jev = Mock()
    hub = ModelHub(jev={"merge.decision": jev})
    jev.answer.return_value = {"d1": Answer("d1", "none")}
    _, pending = select_decisions(hub, [history("d0")], [incoming("d1")])
    assert pending["d1"] == [{"id": "d0", "pending": True}]
    jev.answer.assert_called_once()
    scope, _, questions = jev.answer.call_args.args
    assert scope == "dec.select" and "partial:d0.c2" in questions["d1:d0"]["criteria"]
    jev.answer.return_value["d1:d0"] = Answer("d1:d0", "none")
    assert select_decisions(hub, [history("d0")], [incoming("d1")]) == ([], {})


def test_overflow_defers_to_status_without_retry():
    backend = Mock()
    backend.answer.return_value = {"d1": Answer("d1", "overflow"), "d1:d0": Answer("d1:d0", "none")}
    _, pending = select_decisions(ModelHub(jev=backend), [history("d0")], [incoming("d1")])
    backend.answer.assert_called_once()
    assert pending["d1"][0]["pending"]


@pytest.mark.parametrize(
    "broken",
    [
        '{"answers":{"d0":"none"}',
        '{"answers":{"d0":"overflow","d0":"none"}}',
        '{"answers":{"d0":"matched"},"answers":{"d0":"none"}}',
        '{"answers":{"d0":"none"},"d0:d9":"link"}',
        '{"answers":{"d0":"none"}} trailing',
    ],
)
def test_truncated_or_duplicate_selections_cannot_certify_empty_history(broken):
    hub, engine = model({})
    engine.generate.return_value = broken
    with pytest.raises(ModelError):
        parsed = hub.write("dec.status", "test")
        _combined([history("d1")], [incoming("d0")], parsed)


def test_status_always_rejects_duplicate_action_fields(monkeypatch):
    for key in ["SELECT", "PARTIAL"]:
        monkeypatch.delenv("PROJECT_MEMORY_DECISION_" + key, raising=False)
    hub, engine = model({})
    engine.generate.return_value = '{"actions":[{"id":"d1","action":"active","action":"join"}]}'
    with pytest.raises(ModelError):
        hub.write("dec.status", "test")
    assert engine.generate.call_count == 2
    assert hub.write("other.scope", "test") == {"actions": [{"id": "d1", "action": "join"}]}
    engine.generate.return_value = "```json\n" + '{"actions":[]}' + "\n```"
    assert hub.write("dec.status", "test") == {"actions": []}


@pytest.mark.parametrize("bad_choice", [["none"], {"value": "none"}])
def test_malformed_jev_selection_uses_model_fallback(monkeypatch, bad_choice):
    from memos.project_memory.judge import JevBackend

    engine = Mock()
    engine.generate.return_value = '{"answers":{"d0":"none"}}'
    jev = JevBackend("https://example.invalid/judge")
    post = Mock()
    post.return_value.json.return_value = {"answers": {"d0": {"choice": bad_choice}}}
    monkeypatch.setattr("memos.project_memory.judge.requests.post", post)
    hub = ModelHub(engine, jev={"merge.decision": jev})
    selected, pending = select_decisions(hub, [history("d1")], [incoming("d0")])
    assert selected == [history("d1")] and pending["d0"][0]["pending"]
    post.assert_called_once()
    engine.generate.assert_not_called()


def test_selector_shows_only_explicitly_cited_versions_of_the_drafts_own_candidates():
    alias = {"id": "d0.h1", "content": "Legacy retention period.", "referenced_by": ["d2"]}
    hidden = {"id": "d0.h2", "content": "Another change.", "referenced_by": ["d4"]}
    unrelated = {"id": "d1.h1", "content": "Another topic.", "referenced_by": ["d2"]}
    old = [dict(history("d0"), history=[alias, hidden]), dict(history("d1"), history=[unrelated])]
    hub = Mock()
    select_decisions(hub, old, [incoming("d2"), incoming("d3")], {"d2": ["d0"], "d3": ["d0", "d1"]})
    _, state, questions = hub.judge.call_args.args
    citing, ordinary = state["incoming"]
    assert citing["cited_versions"] == {"d0": [alias]}
    assert (
        "cited_versions" not in ordinary and "d0.h2" not in str(state) and "d1.h1" not in str(state)
    )
    assert "d2:d0" in questions and "d2:d0.h1" not in questions


def test_retry_without_the_citing_draft_stops_listing_its_archived_target():
    from memos.project_memory.decision_status import judge_batch
    from tests.project_memory.test_decision_status import change, event

    alias = dict(event("d0.h1", 1, 1), referenced_by=["d1"], parent_decision_id="d0")
    active = dict(event("d0", 2), history=[alias])
    hub = Mock()
    hub.write.side_effect = [
        {"actions": [change("d1", "join", "d0.h1"), change("d2", "broken")]},
        {"actions": [dict(change("d2", "active"), write_type="create")]},
    ]
    changes = judge_batch(hub, [active], [event("d1", 3), event("d2", 4)], isolate_actions=True)
    assert changes["d1"]["join"] == "d0.h1" and changes["d2"]["write_type"] == "create"
    assert "history" not in hub.write.call_args.args[2]["existing_decisions"][0]
    assert active["history"] == [alias]
