"""Regression tests for per-operation feedback writes and project ownership."""

from unittest.mock import Mock

import pytest

from memos.mem_feedback.simple_feedback import SimpleMemFeedback
from memos.mem_feedback.utils import make_mem_item


def memory(text, project_id="p1"):
    item = make_mem_item(text, info={"user_id": "user", "session_id": "s"}, type="fine")
    item.metadata.project_id = project_id
    return item


@pytest.fixture
def server():
    feedback = SimpleMemFeedback.__new__(SimpleMemFeedback)
    feedback._batch_embed = Mock(side_effect=lambda texts: [[float(len(t))] for t in texts])
    feedback.mem_reader = Mock(memory_version_switch="off")
    feedback.graph_store = Mock()
    feedback.graph_store.get_node.return_value = None
    feedback.memory_manager = Mock()
    feedback.memory_manager.add.side_effect = lambda items, **kw: [m.id for m in items]
    feedback._keyword_replace_judgement = Mock(return_value=None)
    feedback._retrieve = Mock(return_value=[])
    return feedback


def written(server):
    return [m for call in server.memory_manager.add.call_args_list for m in call.args[0]]


def test_multiple_adds_use_their_own_text_and_embedding(server):
    first, second = "I prefer tea.", "I cycle to work."
    source = memory("Two separate corrections.")
    server._get_llm_response = Mock(
        return_value={
            "operations": [
                {"operation": "ADD", "text": t} for t in (first, second, first, f" {second} ")
            ]
        }
    )
    record = server.semantics_feedback("user", "cube", source, [memory("Old fact.")], "", [], {})[
        "record"
    ]
    items = written(server)
    assert len(items) == len(record["add"]) == 2
    assert {m.memory for m in items} == {first, second}
    assert all(m.metadata.embedding == [float(len(m.memory))] for m in items)
    assert {m.id: m.memory for m in items} == {r["id"]: r["text"] for r in record["add"]}
    assert source.memory == "Two separate corrections."


def test_two_role_updates_do_not_mutate_the_shared_correction(server):
    source = memory("角色互换")
    pairs = [
        ("小林是小周的老师。", "小周是小林的老师。"),
        ("小周向小林学习绘画。", "小林向小周学习绘画。"),
    ]
    originals = [memory(old) for old, _ in pairs]
    originals[1].metadata.memory_type = "PreferenceMemory"
    originals[1].metadata.preference = pairs[1][0]
    server._get_llm_response = Mock(
        return_value={
            "operations": [
                {"operation": "UPDATE", "id": item.id, "old_memory": old, "text": new}
                for item, (old, new) in zip(originals, pairs, strict=True)
            ]
        }
    )
    record = server.semantics_feedback("user", "cube", source, originals, "", [], {})["record"]
    assert not record["add"]
    assert {r["archived_id"]: r["text"] for r in record["update"]} == {
        m.id: new for m, (_, new) in zip(originals, pairs, strict=True)
    }
    items = written(server)
    assert {m.memory for m in items} == {new for _, new in pairs}
    assert all(m.metadata.project_id == "p1" for m in items)
    preference = next(m for m in items if m.metadata.memory_type == "PreferenceMemory")
    assert preference.metadata.preference == pairs[1][1]
    assert source.memory == "角色互换"
    assert source.metadata.embedding == []


def test_duplicate_judgements_create_one_memory(server):
    judgement = {"validity": "true", "corrected_info": "I prefer tea.", "key": "Drink", "tags": []}
    server._feedback_judgement = Mock(return_value=[judgement, dict(judgement)])
    result = server.process_feedback_core(
        "user",
        "cube",
        [{"role": "user", "content": "Coffee?"}],
        "Tea.",
        session_id="s",
        project_id="p1",
    )
    assert len(written(server)) == len(result["record"]["add"]) == 1
    assert written(server)[0].metadata.project_id == "p1"


@pytest.mark.parametrize("owner", [None, "p2"])
def test_scoped_keyword_replace_does_not_archive_other_projects(server, owner):
    other = memory("I prefer tea.", owner)
    server.DB_IDX_READY = False
    server.graph_store.search_by_keywords_like.return_value = [{"id": other.id}]
    server.graph_store.get_node.return_value = other.model_dump()
    server._keyword_replace_judgement.return_value = {
        "if_keyword_replace": "true",
        "original": "tea",
        "target": "coffee",
    }
    result = server.process_feedback_core("user", "cube", [], "Replace tea.", project_id="p1")
    assert result["record"]["update"] == []
    server.graph_store.update_node.assert_not_called()
    server.memory_manager.add.assert_not_called()


def test_no_change_update_is_not_converted_to_an_add(server):
    item = memory("I prefer tea.")
    op = {"operation": "UPDATE", "id": item.id, "old_memory": item.memory, "text": item.memory}
    assert server.standard_operations([op], [item]) == []


def test_foreign_memory_is_not_sent_to_the_comparison_model(server):
    server._retrieve.return_value = [memory("Outside the project.", "p2")]
    server._get_llm_response = Mock(return_value={"operations": []})
    server._feedback_judgement = Mock(
        return_value=[
            {"validity": "true", "corrected_info": "I prefer tea.", "key": "Drink", "tags": []}
        ]
    )
    server.process_feedback_core(
        "user",
        "cube",
        [{"role": "user", "content": "Coffee?"}],
        "Tea.",
        session_id="s",
        project_id="p1",
    )
    server._get_llm_response.assert_not_called()
    (item,) = written(server)
    assert item.metadata.project_id == "p1"


def test_distinct_judgements_converging_on_one_add_write_once(server):
    server._feedback_judgement = Mock(
        return_value=[
            {"validity": "true", "corrected_info": text, "key": "Drink", "tags": []}
            for text in ("I prefer tea.", "Tea is my favourite.")
        ]
    )
    server._retrieve.return_value = [memory("I enjoy walks.")]
    server._get_llm_response = Mock(
        return_value={"operations": [{"operation": "ADD", "text": "I prefer tea."}]}
    )
    result = server.process_feedback_core(
        "user",
        "cube",
        [{"role": "user", "content": "Coffee?"}],
        "Tea.",
        session_id="s",
        project_id="p1",
    )
    assert len(written(server)) == len(result["record"]["add"]) == 1


def test_repeated_update_is_applied_once_per_target(server):
    first, second = memory("I prefer tea."), memory("I prefer tea.")
    server._get_llm_response = Mock(
        return_value={
            "operations": [
                {
                    "operation": "UPDATE",
                    "id": old.id,
                    "old_memory": old.memory,
                    "text": "I prefer green tea.",
                }
                for old in (first, first, second)
            ]
        }
    )
    result = server.semantics_feedback(
        "user", "cube", memory("Green tea."), [first, second], "", [], {}
    )
    assert len(result["record"]["update"]) == len(written(server)) == 2
    assert {r["archived_id"] for r in result["record"]["update"]} == {first.id, second.id}


def test_version_fallback_updates_preference_with_the_corrected_text(server, monkeypatch):
    old = memory("小林是小周的老师。")
    old.metadata.memory_type = "PreferenceMemory"
    old.metadata.preference = old.memory
    new = memory("小周是小林的老师。")
    server.mem_reader.memory_version_switch = "on"
    monkeypatch.setattr(
        "memos.mem_feedback.feedback.trigger_single_hook",
        Mock(side_effect=LookupError("No provider")),
    )
    server._single_update_operation(old, new, "user", "cube")
    patch = server.graph_store.update_node.call_args.kwargs["fields"]
    assert patch["memory"] == patch["preference"] == new.memory
    assert old.metadata.preference == old.memory
