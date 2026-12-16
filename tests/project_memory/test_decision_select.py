"""Judge screening must be complete before bypassing the status model."""

import json

from unittest.mock import Mock

import pytest

from memos.project_memory import decision_recall
from memos.project_memory.decision_select import SelectionPendingError, select_decisions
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


def test_empty_recall_needs_a_route_but_empty_batch_needs_no_judge():
    selected, _, candidates = decision_recall.retrieve_candidates(
        Mock(), "simple", "space", {"d1": {}}, 1, {"eligible": 0, "replay": None}
    )
    assert selected == [] and candidates == {"d1": []}
    hub, engine = model({"d1": "independent"})
    assert select_decisions(hub, [], []) == ([], [])
    assert select_decisions(hub, [], [incoming("d1")], candidates) == (["d1"], [])
    engine.generate.assert_called_once()


def test_sparse_llm_output_shared_target_merges_but_unrelated_items_stay_separate():
    old = [history("d0"), history("d1", "d0"), history("d2"), history("d3")]
    new = [incoming(k) for k in ["d4", "d5", "d6", "d7", "d8"]]
    hub, engine = model(
        {
            "d4": "review",
            "d4:d0": "partial:d0.c2",
            "d5": "review",
            "d5:d0": "partial:d0.c2",
            "d5:d6": "link",
            "d6": "review",
            "d7": "review",
            "d7:d2": "conflict:d2.c1",
            "d8": "independent",
        }
    )
    direct, groups = select_decisions(hub, old, new)
    assert direct == ["d8"]
    first, second = groups
    assert first["new_ids"] == ["d4", "d5", "d6"]
    assert first["old_ids"] == ["d0", "d1"]
    assert first["matches"][2]["related_new"] == ["d5"]
    (target,) = first["matches"][0]["old"]
    assert target["relation"] == "possible_partial_replace"
    assert target["clause"] == "d0.c2" and target["clause_text"] == "Timeout is 30 s."
    assert second["new_ids"] == ["d7"] and second["old_ids"] == ["d2"]
    engine.generate.assert_called_once()
    system, user = engine.generate.call_args.args[0]
    assert system["content"].isascii()
    assert "支付接口" in user["content"] and "Unrelated message" not in user["content"]
    assert "criteria" not in user["content"] and user["content"].count("d0.c2") == 1


def test_one_way_peer_link_cannot_bypass_adjudication():
    hub, _ = model({"d0": "independent", "d1": "review", "d1:d0": "link"})
    direct, groups = select_decisions(hub, [], [incoming("d0"), incoming("d1")])
    assert direct == []
    assert groups[0]["new_ids"] == ["d0", "d1"]
    assert groups[0]["old_ids"] == []


@pytest.mark.parametrize(
    "choices",
    [
        {},
        {"d2": "review"},
        {"d2": "independent", "d2:d1": "partial:d1.c1"},
        {"d2": "review", "d2:d0": "partial:d0.c8"},
        {"d2": "review", "d2:d0": ["not a choice"]},
        {"d2": "review", "d2:d0": "made_up:d0.c1"},
        {"d2": "review", "d2:d0": "partial:d1.c1"},
    ],
)
def test_missing_invalid_or_cross_candidate_choices_never_bypass(choices):
    hub, _ = model(choices)
    with pytest.raises(ModelError):
        select_decisions(hub, [history("d0"), history("d1")], [incoming("d2")], {"d2": ["d0"]})


def test_omitted_candidate_mapping_is_not_empty_recall():
    hub, engine = model({"d0": "independent"})
    with pytest.raises(ModelError):
        select_decisions(hub, [], [incoming("d0")], {})
    engine.generate.assert_not_called()


def test_three_targets_plus_context_allowed_four_or_incomplete_pending():
    keys = ["d0", "d1", "d2", "d3"]
    old = [history(k) for k in keys] + [history("d4", "d0")]
    choices = {"d5": "review", **{f"d5:{k}": f"update:{k}.c1" for k in keys[:3]}}
    hub, _ = model(choices)
    _, groups = select_decisions(hub, old, [incoming("d5")])
    assert groups[0]["old_ids"] == ["d0", "d1", "d2", "d4"]
    for answer in [
        dict(choices, **{"d5:d3": "update:d3.c1"}),
        {"d5": "incomplete"},
        {"d5": "overflow"},
    ]:
        hub, _ = model(answer)
        with pytest.raises(SelectionPendingError):
            select_decisions(hub, old, [incoming("d5")])


def test_jev_uses_choice_questions_and_requires_complete_answers():
    jev = Mock()
    hub = ModelHub(jev={"merge.decision": jev})
    jev.answer.return_value = {"d1": Answer("d1", "independent")}
    with pytest.raises(ModelError):
        select_decisions(hub, [history("d0")], [incoming("d1")])
    scope, _, questions = jev.answer.call_args.args
    assert scope == "dec.select" and "partial:d0.c2" in questions["d1:d0"]["criteria"]
    jev.answer.return_value["d1:d0"] = Answer("d1:d0", "none")
    assert select_decisions(hub, [history("d0")], [incoming("d1")]) == (["d1"], [])


def test_missing_answer_retries_once():
    hub, engine = model({})
    engine.generate.side_effect = ['{"answers":{}}', '{"answers":{"d0":"independent"}}']
    assert select_decisions(hub, [], [incoming("d0")]) == (["d0"], [])
    assert engine.generate.call_count == 2


def test_overflow_rechecks_only_affected_history_and_preserves_peer_links():
    hub, engine = model({})
    engine.generate.side_effect = [
        '{"answers":{"d2":"overflow","d3":"review","d2:d3":"link","d3:d1":"replace:d1.c1"}}',
        '{"answers":{"d2":"review","d2:d0":"partial:d0.c2"}}',
    ]
    direct, groups = select_decisions(
        hub,
        [history("d0"), history("d1")],
        [incoming("d2"), incoming("d3")],
        {"d2": ["d0"], "d3": ["d1"]},
    )
    assert not direct
    assert groups[0]["new_ids"] == ["d2", "d3"]
    assert groups[0]["old_ids"] == ["d0", "d1"]
    assert groups[0]["matches"][0]["related_new"] == ["d3"]
    assert engine.generate.call_count == 2
    retry = json.loads(engine.generate.call_args.args[0][1]["content"])
    assert set(retry["history"]) == {"d0"}
    assert retry["focus"] == ["d2"]


@pytest.mark.parametrize(
    "broken",
    [
        '{"answers":{"d0":"independent"}',
        '{"answers":{"d0":"overflow","d0":"independent"}}',
        '{"answers":{"d0":"review"},"answers":{"d0":"independent"}}',
        '{"answers":{"d0":"independent"},"d0:d9":"link"}',
        '{"answers":{"d0":"independent"}} trailing',
    ],
)
def test_truncated_or_duplicate_selections_cannot_approve_independence(broken):
    hub, engine = model({})
    engine.generate.return_value = broken
    with pytest.raises(ModelError):
        select_decisions(hub, [], [incoming("d0")])
    assert engine.generate.call_count == 2


@pytest.mark.parametrize("flag", ["SELECT", "PARTIAL"])
def test_status_strict_only_with_new_features(monkeypatch, flag):
    for key in ["SELECT", "PARTIAL"]:
        monkeypatch.delenv("PROJECT_MEMORY_DECISION_" + key, raising=False)
    hub, engine = model({})
    engine.generate.return_value = '{"updates":[{"id":"d1","id":"d2"}]}'
    assert hub.write("dec.status", "test") == {"updates": [{"id": "d2"}]}
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_" + flag, "true")
    with pytest.raises(ModelError):
        hub.write("dec.status", "test")
    assert engine.generate.call_count == 3
    assert hub.write("other.scope", "test") == {"updates": [{"id": "d2"}]}
    engine.generate.return_value = "```json\n" + '{"updates":[]}' + "\n```"
    assert hub.write("dec.status", "test") == {"updates": []}


@pytest.mark.parametrize("bad_choice", [["independent"], {"value": "independent"}])
def test_malformed_jev_selection_uses_model_fallback(monkeypatch, bad_choice):
    from memos.project_memory.judge import JevBackend

    engine = Mock()
    engine.generate.return_value = '{"answers":{"d0":"independent"}}'
    jev = JevBackend("https://example.invalid/judge")
    post = Mock()
    post.return_value.json.return_value = {"answers": {"d0": {"choice": bad_choice}}}
    monkeypatch.setattr("memos.project_memory.judge.requests.post", post)
    hub = ModelHub(engine, jev={"merge.decision": jev})
    assert select_decisions(hub, [], [incoming("d0")]) == (["d0"], [])
    engine.generate.assert_called_once()
