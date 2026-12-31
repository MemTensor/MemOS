"""S4 rejects non-decisions without changing history or losing valid siblings."""

from unittest.mock import Mock

import pytest

from memos.project_memory.decision_status import judge_batch
from memos.project_memory.entry_checkpoint import checkpoints
from memos.project_memory.judge import ModelError
from tests.project_memory import test_add_store, test_add_topics
from tests.project_memory.helpers import drain
from tests.project_memory.test_add_runtime import _runtime
from tests.project_memory.test_add_topics import _add, hub_for
from tests.project_memory.test_decision_status import change, event


add_store = test_add_store.add_store
space = test_add_topics.space
QUESTION = "跨组排班的理想状态是什么"
RULE = "夜班排班表每周五发布。"
PROGRESS = "本周排班表已发到工作群。"


def reject(key):
    return {"id": key, "action": "reject", "target_id": None, "reason": "Only a question."}


def test_rejected_drafts_do_not_become_history_or_repeat_on_resume():
    hub = Mock()
    new = [event(f"d{i}", 1) for i in range(13)]
    hub.write.side_effect = [
        {"actions": [reject(r["id"]) for r in new[:12]]},
        {"actions": [change("d12", "active")]},
    ]
    saved = {}
    for _ in range(2):
        with checkpoints(saved, saved.update):
            result = judge_batch(hub, [], new, history_matches={}, retained={})
        assert result["d12"]["status"] == 0
        assert result["d0"] == {"reject": "Only a question."}
    assert hub.write.call_count == 2
    assert hub.write.call_args.args[2]["existing_decisions"] == []


@pytest.mark.parametrize(
    "actions",
    [
        [reject("old"), change("x", "active")],
        [dict(reject("x"), target_id="old")],
        [dict(reject("x"), reason=" ")],
        [{"id": "x", "action": "reject"}],
        [dict(reject("x"), target_ids=["old"])],
        [dict(reject("x"), target_topic_ids=["t"])],
        [dict(reject("x"), target_mode="fixed")],
        [dict(reject("x"), write_type="create")],
        [dict(reject("x"), scope_from="old", scope_quote="pool")],
        [dict(reject("x"), updated_content="new")],
        [reject("x"), change("old", "archived", "x")],
        [reject("x"), change("old", "conflict", "x")],
        [reject("x"), change("x", "active")],
    ],
)
def test_invalid_rejection_cannot_change_history(actions):
    hub = Mock()
    hub.write.return_value = {"actions": actions}
    with pytest.raises(ModelError):
        judge_batch(hub, [event("old", 1)], [event("x", 2)])


@pytest.mark.parametrize("pinned", [False, True])
def test_rejection_cannot_replace_a_required_edit_or_a_write_correction(pinned, monkeypatch):
    monkeypatch.setenv("PROJECT_MEMORY_ADD_S4_INVALID_ACTION_RETRIES", "1")
    previous = dict(event("old", 1), content=RULE, quote=RULE)
    revised = "夜班排班表改为每周三发布。"
    edit = dict(event("edit", 2), content=revised, quote=revised)
    if pinned:
        edit.update(required_target="old", required_mode="latest")
    first = (
        reject("edit")
        if pinned
        else {"id": "edit", "action": "modify", "target_id": "old"}  # Missing body and evidence.
    )
    question = dict(event("q", 3), content=QUESTION, quote=QUESTION)
    hub = Mock()
    hub.write.side_effect = [
        {"actions": [first, reject("q")]},
        {"actions": [reject("edit")]},
    ]
    changes = judge_batch(hub, [previous], [edit, question], retained={}, isolate_actions=True)
    assert hub.write.call_count == 2
    assert hub.write.call_args.args[2]["new_decisions"] == [edit]
    assert changes["q"] == {"reject": "Only a question."}
    assert changes["edit"]["failure_code"] == "DECISION_VALIDATION_FAILED"
    assert "old" not in changes


def test_failed_write_cannot_be_reclassified_after_another_invalid_response(monkeypatch):
    monkeypatch.setenv("PROJECT_MEMORY_ADD_S4_INVALID_ACTION_RETRIES", "2")
    hub = Mock()
    hub.write.side_effect = [
        {"actions": [{"id": "x", "action": "overwrite", "target_id": "missing"}]},
        {"actions": []},
        {"actions": [reject("x")]},
    ]
    changes = judge_batch(hub, [event("old", 1)], [event("x", 2)], isolate_actions=True)
    assert hub.write.call_count == 3
    assert changes["x"]["failure_code"] == "DECISION_VALIDATION_FAILED"


def test_rejected_question_cannot_be_a_confirmation_target():
    hub = Mock()
    hub.write.return_value = {"actions": [reject("x"), change("y", "join", "x")]}
    with pytest.raises(ModelError):
        judge_batch(hub, [], [event("x", 1), event("y", 2)])


def test_inline_selection_rejects_question_and_keeps_confirmation_in_one_call():
    hub = Mock()
    hub.write.return_value = {
        "selection": {"q": "none"},
        "actions": [reject("q"), change("yes", "join", "old")],
        "partial_replacements": [],
    }
    matches = {"q": [{"id": "old", "pending": True}], "yes": [{"id": "old"}]}
    new = [dict(event("q", 2), content=QUESTION, quote=QUESTION), event("yes", 2)]
    changes = judge_batch(hub, [event("old", 1)], new, history_matches=matches, retained={})
    assert changes == {"q": {"reject": "Only a question."}, "yes": {"join": "old"}}
    hub.write.assert_called_once()


@pytest.mark.parametrize("inline", [True, False])
def test_execution_rejection_and_project_choice_share_one_status_call(inline):
    hub = Mock()
    steps = [
        ("push", "把修复提交评审，然后关联工单。", "需提交改动并关联工作项。"),
        ("port", "补丁已经合并，再给维护分支提个 PR。", "向维护分支提 PR。"),
    ]
    new = [dict(event(k, 2), quote=q, content=c, subject="代码交付策略") for k, q, c in steps]
    new.append(dict(event("rule", 2), quote=RULE, content=RULE))
    hub.write.return_value = {
        "actions": [
            *[{"id": k, "action": "reject", "reason": "一次性执行步骤"} for k, _, _ in steps],
            {"id": "rule", "action": "create"},
        ]
    }
    matches = {r["id"]: [{"id": "old", "pending": True}] for r in new} if inline else None
    result = judge_batch(
        hub, [event("old", 1)], new, history_matches=matches, retained={}, isolate_actions=True
    )
    for k, _, _ in steps:
        assert result[k] == {"reject": "一次性执行步骤"}
    assert result["rule"]["write_type"] == "create"
    hub.write.assert_called_once()


def test_history_hint_cannot_promote_a_question_to_a_ruling():
    hub = Mock()
    hub.write.return_value = {"actions": [{"id": "q", "action": "reject", "reason": "提问"}]}
    old = [event("old", 1), dict(event("vote", 2, 2), parent_decision_id="old")]
    question = dict(event("q", 3), quote="最后选哪个", content="用户问最终方案。")
    result = judge_batch(
        hub,
        old,
        [question],
        history_matches={"q": [{"id": "old", "relation": "possible_resolution"}]},
        isolate_actions=True,
    )
    assert result == {"q": {"reject": "提问"}}
    hub.write.assert_called_once()


def _question_hub(*, mixed=False, assign=None, progress=False):
    hub = hub_for(assign=assign)
    original = hub.write.side_effect

    def write(scope, prompt, inputs):
        if scope == "episode.extract.timeline" and progress:
            message = inputs["episode"][0]
            return {
                "drafts": [
                    {
                        "kind": "timeline",
                        "message_id": message["id"],
                        "quote": PROGRESS,
                        "content": PROGRESS,
                    }
                ]
            }
        if scope == "episode.extract.decision":
            message = inputs["episode"][0]
            rules = [
                {"quote": QUESTION, "content": "用户询问跨组排班的理想状态。"},
                {"quote": QUESTION, "content": QUESTION},
            ]
            if mixed:
                rules.append({"quote": RULE, "content": RULE})
            return {"drafts": [{"kind": "decision", "message_id": message["id"], "rules": rules}]}
        if scope == "dec.status":
            response = {
                "actions": [
                    dict(change(r["id"], "active"), write_type="create")
                    if r["content"] == RULE
                    else reject(r["id"])
                    for r in inputs["new_decisions"]
                ],
                "partial_replacements": [],
            }
            if "history_candidates" in inputs:
                response["selection"] = dict.fromkeys(inputs["history_candidates"], "none")
            return response
        return original(scope, prompt, inputs)

    hub.write.side_effect = write
    return hub


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("screened", [False, True])
def test_unfiled_rejections_never_return_in_formation(
    add_store, project_db, space, mixed, screened, monkeypatch
):
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", str(screened))
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_PARTIAL", str(screened))
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_STATUS_TOP_K", "16" if screened else "0")
    hub = _question_hub(mixed=mixed)
    runtime = _runtime(add_store, project_db, hub, formation_count=1)
    eid = _add(runtime.acceptance, "q", (RULE if mixed else "") + QUESTION)
    drain(project_db, runtime.steps)
    episode = add_store.load_episode(eid)
    assert episode["outcome"] == ("staged" if mixed else "skipped")
    expected = {RULE} if mixed else set()
    assert list(episode["result"]["rejected_decisions"].values()) == ["Only a question."] * 2
    assert {d["content"] for d in episode["drafts"]} == expected
    assert not episode["result"].get("failed_decisions")
    assert "DECISION_VALIDATION_FAILED" not in episode["result"]["warnings"]
    assert add_store.staged_count(space) == int(mixed)
    if mixed:
        assert runtime.form_space(space)["ran"]
        (topic,) = add_store.read_topics(space)
        assert [d["content"] for d in topic["decisions"]] == [RULE]
    with add_store.transaction(readonly=True) as cur:
        cur.execute("SELECT content FROM project_entries WHERE entry_type='decision'")
        assert {r["content"] for r in cur.fetchall()} == expected
        cur.execute("SELECT stage_events FROM add_jobs WHERE episode_id=%s", (eid,))
        events = cur.fetchone()["stage_events"]
        assert events[-1]["detail"]["outcome"] == episode["outcome"]
    calls = [c.args[0] for c in hub.write.call_args_list]
    assert calls.count("episode.extract.decision") == calls.count("dec.status") == 1
    assert all(c.args[0] != "episode.gate.decision" for c in hub.judge.call_args_list)


def test_staged_rejection_survives_another_entry_retry(add_store, project_db, space, monkeypatch):
    from memos.project_memory import add_merge
    from tests.project_memory.test_add_entries import _lane_hub

    hub = _question_hub(mixed=True)
    write, other = hub.write.side_effect, _lane_hub().write.side_effect

    def dispatch(scope, prompt, inputs):
        if scope in {"episode.extract.experience", "episode.review.experience", "exp.merge"}:
            return other(scope, prompt, inputs)
        return write(scope, prompt, inputs)

    hub.write.side_effect = dispatch
    original = add_merge.prepare_experiences
    attempts = 0

    def retry_once(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ModelError("unavailable")
        return original(*args, **kwargs)

    monkeypatch.setattr(add_merge, "prepare_experiences", retry_once)
    runtime = _runtime(add_store, project_db, hub, formation_count=1)
    eid = _add(runtime.acceptance, "retry", RULE + PROGRESS + QUESTION + "？")
    drain(project_db, runtime.steps)
    assert attempts == 2
    episode = add_store.load_episode(eid)
    assert episode["outcome"] == "staged"
    assert sorted(d["kind"] for d in episode["drafts"]) == ["decision", "experience"]
    assert list(episode["result"]["rejected_decisions"].values()) == ["Only a question."] * 2
    assert runtime.form_space(space)["ran"]
    (topic,) = add_store.read_topics(space)
    assert [d["content"] for d in topic["decisions"]] == [RULE]
    assert len(topic["experiences"]) == 1
    assert [c.args[0] for c in hub.write.call_args_list].count("dec.status") == 1


@pytest.mark.parametrize("progress", [False, True])
def test_reject_on_attached_topic_preserves_active_decision(add_store, project_db, space, progress):
    seed = _runtime(add_store, project_db, hub_for(), formation_count=1)
    _add(seed.acceptance, "seed", RULE)
    drain(project_db, seed.steps)
    assert seed.form_space(space)["ran"]
    (topic,) = add_store.read_topics(space)
    hub = _question_hub(assign=topic["id"], progress=progress)
    runtime = _runtime(add_store, project_db, hub)
    eid = _add(runtime.acceptance, "q", (PROGRESS if progress else "") + QUESTION)
    drain(project_db, runtime.steps)
    episode = add_store.load_episode(eid)
    assert episode["topic_ids"] == [topic["id"]]
    assert episode["outcome"] == "committed"
    assert list(episode["result"]["rejected_decisions"].values()) == ["Only a question."] * 2
    (after,) = add_store.read_topics(space)
    assert after["decisions"] == topic["decisions"]
    assert [item["content"] for item in after["timeline"]] == ([PROGRESS] if progress else [])
    assert [c.args[0] for c in hub.write.call_args_list].count("dec.status") == 1


@pytest.mark.parametrize("attached", [False, True])
def test_exhausted_actions_are_skipped_across_retries(
    add_store, project_db, space, attached, caplog, monkeypatch
):
    from memos.project_memory import add_merge
    from tests.project_memory.test_add_entries import _lane_hub

    tid = None
    if attached:
        seed = _runtime(add_store, project_db, hub_for(), formation_count=1)
        _add(seed.acceptance, "seed", "排班表由运营部发布。")
        drain(project_db, seed.steps)
        assert seed.form_space(space)["ran"]
        tid = add_store.read_topics(space)[0]["id"]
    hub = _question_hub(mixed=True, assign=tid, progress=attached)
    write = hub.write.side_effect
    other = _lane_hub().write.side_effect
    original = add_merge.prepare_experiences
    attempts = 0

    def retry_once(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ModelError("unavailable")
        return original(*args, **kwargs)

    def dispatch(scope, prompt, inputs):
        if attached and scope in {
            "episode.extract.experience",
            "episode.review.experience",
            "exp.merge",
        }:
            return other(scope, prompt, inputs)
        response = write(scope, prompt, inputs)
        if scope == "dec.status":
            for action in response["actions"]:
                if action["action"] == "active":
                    action["action"] = "broken"
        return response

    monkeypatch.setattr(add_merge, "prepare_experiences", retry_once)
    hub.write.side_effect = dispatch
    runtime = _runtime(add_store, project_db, hub, formation_count=1)
    caplog.clear()
    eid = _add(runtime.acceptance, "bad", RULE + (PROGRESS if attached else "") + QUESTION + "？")
    drain(project_db, runtime.steps)
    episode = add_store.load_episode(eid)
    receipt = episode["result"]
    assert episode["stage"] == 5 and not episode.get("error")
    assert [c.args[0] for c in hub.write.call_args_list].count("dec.status") == 2
    assert len(receipt["rejected_decisions"]) == 2
    assert receipt["rejected_decisions"].keys().isdisjoint(receipt["failed_decisions"])
    assert list(receipt["failed_decisions"].values()) == ["DECISION_VALIDATION_FAILED"]
    assert "DECISION_VALIDATION_FAILED" in receipt["warnings"]
    with add_store.transaction(readonly=True) as cur:
        cur.execute(
            "SELECT count(*) AS n FROM project_entries WHERE entry_type='decision' AND content=%s",
            (RULE,),
        )
        assert cur.fetchone()["n"] == 0
    assert "DECISION_VALIDATION_FAILED" in caplog.text
    assert not receipt.get("entries_failed")
    if attached:
        assert attempts == 2
        assert episode["outcome"] == "committed"
        (topic,) = add_store.read_topics(space)
        assert [e["content"] for e in topic["timeline"]] == [PROGRESS]
        assert len(topic["experiences"]) == 1
    else:
        assert episode["outcome"] == "skipped" and not episode["drafts"]
        assert add_store.staged_count(space) == 0
