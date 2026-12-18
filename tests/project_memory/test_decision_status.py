"""Full-space status judge: no external providers, optional real PostgreSQL."""

import asyncio

from unittest.mock import Mock

import pytest

from memos.project_memory.add_commit import commit_changeset
from memos.project_memory.add_index import index_changeset
from memos.project_memory.add_merge import VersionConflictError, prepare_merge
from memos.project_memory.decision_status import judge_batch
from memos.project_memory.judge import Answer, ModelError
from memos.project_memory.retrieval import ProjectRetrieval
from memos.project_memory.store import Scope
from tests.project_memory import test_committed_retrieval as db


setup = db.setup


@pytest.fixture(autouse=True)
def enable(monkeypatch):
    # These tests exercise the full-history contract unless a case opts into filtering.
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_MODE", "all")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", "false")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_PARTIAL", "false")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_STATUS_TOP_K", "0")


def event(i, day, status=0):
    return {
        "id": i,
        "chat_time": f"2026-01-{day:02d}T12:00:00+00:00",
        "status": status,
        "content": "pool",
        "user_ids": ["Alice"],
        "quote": "pool",
        "parent_decision_id": None,
    }


def change(i, action, target=None):
    return {"id": i, "action": action, "target_id": target, "reason": "confirmed"}


def test_one_call_all_old_and_multiple_new():
    hub = Mock()
    old = [event(str(i), 1) for i in range(60)]
    new = [event("b", 2), event("c", 3)]
    hub.write.return_value = {"actions": [change("b", "active"), change("c", "conflict", "b")]}
    changes = judge_batch(hub, old, new)
    assert changes["c"]["target_id"] == "b"
    hub.write.assert_called_once()
    scope, _, inputs = hub.write.call_args.args
    assert scope == "dec.status" and len(inputs["existing_decisions"]) == 60
    assert [x["id"] for x in inputs["new_decisions"]] == ["b", "c"]


@pytest.mark.parametrize(
    "updates",
    [
        [],
        [change("n", True)],
        [change("n", 9)],
        [change("n", "active")] * 2,
        [change("n", "conflict")],
        [change("n", "conflict", "ghost")],
        [change("n", "active"), change("ghost", "archived", "n")],
        [change("n", "active"), change("old", "archived", "n")],
        [change("n", "archived", "old"), change("old", "archived", "n")],
    ],
)
def test_reject_invalid_or_backdated_changes(updates):
    hub = Mock()
    hub.write.return_value = {"actions": updates}
    with pytest.raises(ModelError):
        judge_batch(hub, [event("old", 5)], [event("n", 3)])


def stage(store, space, eid, day, text):
    draft = {
        "kind": "decision",
        "draft_id": eid,
        "episode_id": eid,
        "origin_task_id": "task",
        "authors": ["user"],
        "origin": "member",
        "content": text,
        "quote": text,
        "chat_time": event(eid, day)["chat_time"],
        "source_refs": [
            {"message_id": eid, "source_path": "/content", "start": 0, "end": len(text)}
        ],
    }
    db._staged_episode(store, space, eid, text, draft)
    ep = store.load_episode(eid)
    return {
        "space_id": space,
        "episode_id": eid,
        "assignments": [],
        "staging_episode": ep,
        "staging": {"reason": "unfiled"},
        "staged_updates": [],
        "formation": None,
        "warnings": [],
    }


def commit(store, changes):
    with store.transaction() as cur:
        eid = changes["episode_id"]
        cur.execute("UPDATE add_jobs SET stage=5 WHERE episode_id=%s", (eid,))
        return commit_changeset(cur, eid, changes, key=eid + ":1")


def prepare(store, plan, answer, *, screen=None):
    hub = Mock()
    hub.judge.side_effect = screen
    hub.write.side_effect = lambda scope, prompt, x: {
        "actions": answer(x["existing_decisions"], x["new_decisions"][0]["id"]),
        "partial_replacements": [],
    }
    changes = prepare_merge(hub, plan, store=store)
    hub.write.assert_called_once()
    return index_changeset(changes, lambda texts: [[0.1, 0.2, 0.3] for _ in texts], 3)


def active(old, new):
    return [change(new, "active")]


@pytest.mark.parametrize("select", [False, True])
def test_staged_conflict_resolution_and_retrieval(setup, monkeypatch, select):
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", str(select))
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_PARTIAL", "true")
    store, _, retrieval, tenant, space, _ = setup
    screens = []

    def screen(scope, state, questions):
        assert scope == "dec.select"
        (draft,) = state["incoming"]
        (root,) = draft["candidates"]
        key = draft["id"]
        pair = f"{key}:{root}"
        assert set(questions) == {key, pair}
        screens.append(len(state["objections"]))
        code = "resolve" if state["objections"] else "conflict"
        return {key: Answer(key, "matched"), pair: Answer(pair, f"{code}:{root}.c1")}

    def conflict(old, new):
        assert [x["status"] for x in old] == [0]
        return [change(new, "conflict", old[0]["id"])]

    def resolve(old, new):
        assert [x["status"] for x in old] == [0, 2]
        return [change(new, "active"), *(change(x["id"], "archived", new) for x in old)]

    for day, answer in enumerate([active, conflict, resolve], 1):
        plan = stage(store, space, str(day), day, f"pool size {day}")
        changes = prepare(store, plan, answer, screen=screen)
        commit(store, changes)
        commit(store, changes)
    assert screens == ([0, 1] if select else [])
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT * FROM project_entries WHERE space_id=%s ORDER BY chat_time", (space,))
        rows = cur.fetchall()
    assert [r["status"] for r in rows] == [1, 1, 0]
    assert [r["content"] for r in rows] == ["pool size 1", "pool size 2", "pool size 3"]
    assert rows[0]["extra"]["status_updated_by"] == rows[2]["id"]
    assert all(r["embedding"] is not None for r in rows)
    reader = ProjectRetrieval(retrieval)
    try:
        result = asyncio.run(
            reader.search(Scope(tenant, (space,)), "pool", None, ["project"], 10, threshold=0)
        )
    finally:
        reader.close()
    decisions = result["project_mem"]["decisions"]
    assert [r["status"] for r in decisions] == [1, 1, 0]
    assert [r["id"] for r in decisions] == [r["id"] for r in rows]


def test_concurrent_snapshot_must_retry(setup):
    store, _, _, _, space, _ = setup
    a, b = [
        prepare(store, stage(store, space, e, e_num, "pool"), active)
        for e_num, e in enumerate(("a", "b"), 1)
    ]
    commit(store, a)
    with pytest.raises(VersionConflictError):
        commit(store, b)


def test_compact_retrieval_survives_http_schema():
    from memos.api.product_models import SearchResponse
    from memos.project_memory.retrieval import chronological_decisions

    def hit(key, when):
        return {
            "id": key,
            "space_id": "s",
            "topic_ids": ["t"],
            "chat_time": when,
            "create_time": "2026-01-31",
            "user_ids": ["alice"],
            "sources": [],
            "content": "rule",
            "relativity": 0.9,
        }

    a = hit("a", "2026-01-02T10:00:00+08:00")
    b = hit("b", "2026-01-02T03:00:00+00:00")
    conflict = hit("c", "2026-01-02T04:00:00+00:00")
    a["conflicts"] = [conflict]
    items = chronological_decisions([b, a, a])
    data = {
        "topics": [],
        "decisions": items,
        "experiences": [],
        "timelines": [],
        "episodes": [],
        "messages": [],
    }
    response = SearchResponse.model_validate(
        {"code": 200, "message": "ok", "data": {"project_mem": data}}
    )
    rows = response.model_dump()["data"]["project_mem"]["decisions"]
    assert [r["id"] for r in rows] == ["a", "b", "c"]
    assert "| alice | conflict]" in rows[2]["content"]
    assert "2026-01-02T10:00:00+08:00" in rows[0]["content"]


def test_other_space_and_replay_are_excluded(setup):
    store, _, _, tenant, space, project_db = setup
    other = project_db.create_space(tenant, "other").id
    seed = stage(store, space, "seed", 2, "pool 16")
    commit(store, prepare(store, seed, active))

    def isolated(old, new):
        assert old == []
        return active(old, new)

    commit(store, prepare(store, stage(store, other, "other", 3, "pool 64"), isolated))
    hub = Mock()
    replay = prepare_merge(hub, seed, store=store)
    hub.write.assert_not_called()
    assert replay["decision_batch"]["updates"] == {}


def test_invalid_judgment_cannot_publish_default_active(setup):
    store, _, _, _, space, _ = setup
    with pytest.raises(ModelError):
        prepare(store, stage(store, space, "bad", 2, "pool"), lambda *_: [])
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT count(*) AS n FROM project_entries")
        assert cur.fetchone()["n"] == 0


def test_attached_and_staged_workers_preserve_ids(setup):
    from types import SimpleNamespace

    from tests.project_memory import test_add_runtime as queue

    store, _, _, _, space, project_db = setup
    hub = queue._staging_hub()
    base = hub.write.side_effect
    seen = []

    def write(scope, prompt, inputs):
        if scope != "dec.status":
            return base(scope, prompt, inputs)
        seen.append(inputs)
        return {"actions": [change(row["id"], "active") for row in inputs["new_decisions"]]}

    hub.write.side_effect = write
    runtime = queue._runtime(store, project_db, hub, formation_count=2)

    def add(user, text):
        task = runtime.accept(
            SimpleNamespace(
                user_id=user,
                space_ids=[space],
                messages=[{"message_id": user, "role": "user", "content": text}],
            )
        )["task_id"]
        queue._drain(runtime)
        assert runtime.status(task, user)["status"] == "completed"

    add("alice", "We set the connection pool size to 8.")
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT id,topic_ids FROM project_entries WHERE entry_type='decision'")
        (staged,) = cur.fetchall()
        assert not staged["topic_ids"]
    add("bob", "Use a 30 second pool timeout.")
    assert runtime.form_due_spaces()
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT id,topic_ids FROM project_entries WHERE entry_type='decision'")
        stored = cur.fetchall()
    assert len(stored) == 2 and all(r["topic_ids"] for r in stored)
    assert staged["id"] in {r["id"] for r in stored}
    assert [len(x["existing_decisions"]) for x in seen] == [0, 1]
    assert [len(x["new_decisions"]) for x in seen] == [1, 1]
    assert all(not c.args[0].startswith("dec.") for c in hub.judge.call_args_list)
    assert not any(c.args[0] == "dec.update" for c in hub.write.call_args_list)


def test_superseding_a_disputed_rule_requires_explicit_resolution():
    hub = Mock()
    old = [event("a", 1), {**event("b", 2, 2), "parent_decision_id": "a"}]
    new = [event("c", 3)]
    updates = [change("a", "archived", "c"), change("c", "active")]
    hub.write.return_value = {"actions": updates}
    with pytest.raises(ModelError):
        judge_batch(hub, old, new)
    updates.append(change("b", "conflict", "c"))
    assert judge_batch(hub, old, new)["b"]["status"] == 2


def test_conflict_survives_replace_then_resolves_without_losing_sources(setup):
    store, _, _, _, space, _ = setup

    def conflict(old, new):
        return [change(new, "conflict", old[0]["id"])]

    def replace(old, new):
        return [
            change(new, "active"),
            change(old[0]["id"], "archived", new),
            change(old[1]["id"], "conflict", new),
        ]

    def resolve(old, new):
        assert [x["content"] for x in old] == ["pool 32", "pool 24"]
        assert old[0]["parent_decision_id"] == old[1]["id"]
        return [change(new, "active"), *(change(x["id"], "archived", new) for x in old)]

    for day, (answer, n) in enumerate(
        [(active, 16), (conflict, 32), (replace, 24), (resolve, 32)], 1
    ):
        commit(store, prepare(store, stage(store, space, str(day), day, f"pool {n}"), answer))
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT * FROM project_entries WHERE space_id=%s ORDER BY chat_time", (space,))
        rows = cur.fetchall()
    assert [r["status"] for r in rows] == [1, 1, 1, 0]
    assert {r["parent_decision_id"] for r in rows[:-1]} == {rows[-1]["id"]}
    assert rows[0]["extra"]["status_updated_by"] == rows[2]["id"]
    assert [r["extra"]["sources"][0]["quote"] for r in rows] == [r["content"] for r in rows]


@pytest.mark.parametrize("mode", ["all", "legacy"])
def test_decision_gate_uses_local_ids_without_renaming_drafts(monkeypatch, mode):
    from copy import deepcopy

    from memos.project_memory.extract.episode import _gate_decisions
    from memos.project_memory.judge import to_answers

    monkeypatch.setenv("PROJECT_MEMORY_DECISION_MODE", mode)
    drafts = [
        {
            "kind": "decision",
            "draft_id": "33eea730-9439-5678-a6b8-a99c01f46192",
            "quote": "改主意了，确定用 B 方案，异步写入",
            "content": "确定使用 B 方案，并采用异步写入。",
            "source_refs": [{"message_id": "m1"}],
        },
        {"kind": "timeline", "draft_id": "timeline"},
        {
            "kind": "decision",
            "draft_id": "919a9bb0-df0e-40ac-93eb-4b72d2fbcbe4",
            "quote": "要不要改成 90 秒？",
            "content": "要不要改成 90 秒？",
            "source_refs": [{"message_id": "m2"}],
        },
        {"kind": "experience", "draft_id": "experience"},
    ]
    original = deepcopy(drafts)

    def judge(scope, state, questions):
        assert scope == "episode.gate.decision"
        assert [d["id"] for d in state["drafts"]] == ["d0", "d1"]
        assert all(d["draft_id"] not in str(questions) for d in drafts if d["kind"] == "decision")
        kinds = ("statement", "preference", "temporary" if mode == "all" else "authorize")
        assert set(questions) == {f"{kind}:d{i}" for kind in kinds for i in range(2)}
        yes = {"statement:d0", "authorize:d0", "authorize:d1"}
        return to_answers({k: "yes" if k in yes else "no" for k in reversed(questions)}, questions)

    hub = Mock()
    hub.judge.side_effect = judge
    notes = []
    kept, dropped = _gate_decisions(hub, drafts, notes)
    hub.judge.assert_called_once()
    assert drafts == original
    assert kept == [original[0], original[1], original[3]]
    assert dropped == 1
    assert notes[0]["message_id"] == "m2"
    assert notes[0]["reason"] == "not_a_decision_statement"


def test_a_gate_rejects_temporary_implementation_even_with_explicit_instruction(monkeypatch):
    from memos.project_memory.extract import decision, gates
    from memos.project_memory.extract.episode import _gate_decisions
    from memos.project_memory.judge import to_answers

    text = "Sam (maintainer): Only for this patch, group its tests in a class."
    drafts = [
        {
            "kind": "decision",
            "draft_id": "one",
            "content": "Group tests in a class.",
            "quote": "group its tests in a class",
            "message_text": text,
            "source_refs": [{"message_id": "m"}],
        },
        {
            "kind": "decision",
            "draft_id": "team",
            "content": "Use test functions.",
            "quote": "We require test functions.",
            "source_refs": [{"message_id": "m2"}],
        },
    ]
    hub = Mock()

    def judge(scope, state, questions):
        assert state["drafts"][0]["source_message"] == text
        assert "temporary:d0" in questions
        return to_answers(
            {
                "temporary:d0": "yes",
                "temporary:d1": "no",
                "statement:d1": "yes",
                "preference:d1": "no",
            },
            questions,
        )

    hub.judge.side_effect = judge
    notes = []
    assert _gate_decisions(hub, drafts, notes) == ([drafts[1]], 1)
    assert notes[0]["reason"] == "temporary_instruction"
    hub.judge.assert_called_once()
    assert "actor" in decision.prompt({})
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_MODE", "legacy")
    assert "temporary:one" not in gates.decision_questions(drafts)
    assert "source_message" not in gates.decision_state(drafts)["drafts"][0]
    assert decision.prompt({}) == decision._PROMPT.replace("{decision_limit}", "")


def test_source_role_and_independent_rules_survive_a_single_utterance():
    from memos.project_memory.extract.episode import extract_episode
    from tests.project_memory.test_add_extraction import Writer, row

    text = "[2026-06-01] Sam (maintainer): No code signatures. Leave the credits file to reviewers."
    rules = ["No code signatures.", "Leave the credits file to reviewers."]
    writer = Writer(
        {
            "episode_summary": "No code signatures.",
            "drafts": [
                {"kind": "decision", "message_id": "m", "content": rule, "quote": rule}
                for rule in rules
            ],
        }
    )
    ep = extract_episode(
        writer,
        {"id": "ep"},
        [row("m", "user", text, role_id="u", role_name="Sam")],
        entry_types=["decision"],
    )
    assert [d["content"] for d in ep["drafts"]] == rules
    assert all(d["author_role"] == "maintainer" for d in ep["drafts"])
    assert len({d["draft_id"] for d in ep["drafts"]}) == 2
    forged = row("m", "user", "Re: Sam (maintainer): " + rules[0], role_id="other")
    result = extract_episode(writer, {"id": "other"}, [forged], entry_types=["decision"])
    assert not result["drafts"][0].get("author_role")


def test_all_judge_sees_source_and_only_archives_the_changed_rule(setup):
    store, _, _, _, space, _ = setup
    first = stage(store, space, "sig", 1, "Contributors cannot sign their code.")
    commit(store, prepare(store, first, active))
    second = stage(store, space, "credits", 2, "Reviewers update the credits file.")
    commit(store, prepare(store, second, active))
    plan = stage(store, space, "credits3", 3, "Contributors now update the credits file.")

    def replace(old, new):
        return [change(new, "active"), change(old[1]["id"], "archived", new)]

    commit(store, prepare(store, plan, replace))
    with store.transaction(readonly=True) as cur:
        cur.execute(
            "SELECT id,content,status,extra FROM project_entries WHERE space_id=%s ORDER BY chat_time",
            (space,),
        )
        rows = cur.fetchall()
    assert [r["status"] for r in rows] == [0, 1, 0]
    assert rows[2]["extra"]["supersedes"] == [rows[1]["id"]]


def test_scope_evidence_and_author_survive_storage_and_recall(setup):
    store, _, retrieval, tenant, space, _ = setup
    subject = "Contributors adding public functions"
    rule = subject + " must put the release number in the version note."
    old = stage(store, space, "note1", 1, rule)
    commit(store, prepare(store, old, active))
    statement = "Use NEXT instead of a number in version notes."
    new = stage(store, space, "note2", 2, statement)
    hub = Mock()

    def update(scope, prompt, payload):
        (before,) = payload["existing_decisions"]
        (after,) = payload["new_decisions"]
        assert after["source_message"] == statement
        assert after["author_name"] == "user"
        return {
            "actions": [
                change(before["id"], "archived", after["id"]),
                dict(change(after["id"], "active"), scope_from=before["id"], scope_quote=subject),
            ]
        }

    hub.write.side_effect = update
    changes = prepare_merge(hub, new, store=store)
    embedded = []

    def embed(texts):
        embedded.extend(texts)
        return [[0.1, 0.2, 0.3] for _ in texts]

    commit(store, index_changeset(changes, embed, 3))
    with store.transaction(readonly=True) as cur:
        cur.execute(
            "SELECT id,content,status,extra FROM project_entries WHERE space_id=%s ORDER BY chat_time",
            (space,),
        )
        first, second = cur.fetchall()
    assert first["content"] == rule and first["status"] == 1
    assert subject in second["content"] and statement in second["content"]
    assert second["content"] in embedded
    assert second["extra"]["scope_from"] == first["id"]
    assert second["extra"]["scope_quote"] == subject
    assert second["extra"]["sources"][0]["quote"] == statement
    assert "source_message" not in second["extra"]
    reader = ProjectRetrieval(retrieval)
    try:
        result = asyncio.run(
            reader.search(Scope(tenant, (space,)), "version", None, ["project"], 10, threshold=0)
        )
    finally:
        reader.close()
    history, current = result["project_mem"]["decisions"]
    assert "| archived]" in history["content"] and "| active]" in current["content"]
    assert subject in current["content"] and statement in current["content"]


@pytest.mark.parametrize(
    "source,quote",
    [
        ("a", "invented"),
        ("b", "pool"),
        ("missing", "pool"),
        ("a", ""),
        ("n", "pool"),
        (None, "pool"),
        ("a", None),
    ],
)
def test_no_unrelated_or_invented_scope(source, quote):
    old = [event("a", 1), event("b", 1)]
    hub = Mock()
    hub.write.return_value = {
        "actions": [
            change("a", "archived", "n"),
            dict(change("n", "active"), scope_from=source, scope_quote=quote),
        ]
    }
    changes = judge_batch(hub, old, [event("n", 2)])
    assert changes["n"]["status"] == 0 and changes["a"]["status"] == 1
    assert "scope_quote" not in changes["n"] and "scope_from" not in changes["n"]
    assert changes["n"]["scope_omitted"] is True


def test_a_expands_one_members_parallel_rules_with_independent_evidence():
    from memos.project_memory.extract.episode import extract_episode
    from tests.project_memory.test_add_extraction import Writer, row

    rules = ["Omit signatures in source code", "editors maintain the contributor file"]
    writer = Writer(
        {
            "episode_summary": rules[0],
            "drafts": [
                {
                    "kind": "decision",
                    "message_id": "m",
                    "rules": [
                        {"content": text, "quote": text} for text in [*rules, "Missing claim"]
                    ],
                }
            ],
        }
    )
    result = extract_episode(
        writer, {"id": "ep"}, [row("m", "user", ", and ".join(rules))], entry_types=["decision"]
    )
    assert [d["content"] for d in result["drafts"]] == rules
    assert [d["quote"] for d in result["drafts"]] == rules
    assert result["drafts"][1]["source_refs"][0]["start"] == len(rules[0]) + 6
    assert any(n["reason"] == "quote_not_found" for n in result["draft_notes"])
    assert writer.served["episode.extract.decision"] == 1


def test_recalled_statements_display_their_own_speakers():
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from memos.project_dbs.item import Decision
    from memos.project_memory.retrieval import chronological_decisions
    from memos.project_memory.store import _search_entry

    early = datetime(2026, 1, 1, tzinfo=UTC)
    late = datetime(2026, 1, 2, tzinfo=UTC)
    current = Decision(
        id="new",
        user_ids=["s"],
        chat_time=late,
        create_time=late,
        content="Rule 2",
        extra={"sources": [{"author_name": "Sam", "author_role": "reviewer"}]},
        history=[
            {
                "id": "old",
                "user_ids": ["j"],
                "chat_time": early,
                "create_time": early,
                "content": "Rule 1",
                "source": {"author_name": "Jo", "author_role": "editor"},
            }
        ],
    )
    hit = _search_entry(current, SimpleNamespace(space_id="x"), 1)
    old, new = chronological_decisions([hit])
    assert "| Jo (editor) | archived]" in old["content"]
    assert "| Sam (reviewer) | active]" in new["content"]
    assert old["user_ids"] == ["j"] and new["user_ids"] == ["s"]


def test_unfiled_decisions_can_fill_the_requested_recall_limit(setup, monkeypatch):
    store, _, retrieval, tenant, space, project = setup
    for i in range(1, 9):
        plan = stage(store, space, f"policy{i}", i, f"Contributors apply policy {i} to module {i}.")
        commit(store, prepare(store, plan, active))
    reader = ProjectRetrieval(retrieval)

    def count(limit):
        result = asyncio.run(
            reader.search(Scope(tenant, (space,)), "policy", None, ["project"], limit, threshold=0)
        )
        return len(result["project_mem"]["decisions"])

    try:
        search = Mock(wraps=project.search_entries_by_fulltext)
        monkeypatch.setattr(project, "search_entries_by_fulltext", search)
        assert count(3) == 3
        search.assert_called_once()
        assert count(8) == 8
        monkeypatch.setenv("PROJECT_MEMORY_DECISION_MODE", "legacy")
        search.reset_mock()
        assert count(8) == 6
        search.assert_called_once()
    finally:
        reader.close()


@pytest.mark.parametrize("semantic", [False, True])
def test_only_unfiled_decisions_can_exceed_the_topic_cap(setup, monkeypatch, semantic):
    from memos.project_memory.index import Vector

    store, _, retrieval, tenant, space, project = setup
    topic = db._commit(
        store,
        space,
        "filed",
        "Project overview",
        {
            "id": "topic",
            "space_id": space,
            "version": None,
            "topic_name": "Shipping",
            "topic_summary": "",
            "topic_description": "",
        },
    )
    method = "search_entries_by_embedding" if semantic else "search_entries_by_fulltext"
    search = Mock(wraps=getattr(project, method))
    monkeypatch.setattr(project, method, search)
    vector = Vector(model="fixture", values=[1.0, 0.0, 0.0]) if semantic else None

    def insert(prefix, kind, topics):
        with store.transaction() as cur:
            cur.execute(
                """INSERT INTO project_entries
                   (id, space_id, topic_ids, entry_type, content, chat_time, embedding)
                   SELECT %s || n, %s, %s, %s, 'policy', now(), '[1,0,0]'::vector
                   FROM generate_series(1, 8) n""",
                (prefix, space, topics, kind),
            )

    def recall():
        return db._recall(retrieval, tenant, space, "unmatched" if semantic else "policy", vector)

    insert("filed", "decision", [topic])
    (hit,) = recall()
    assert len(hit.entries) == 6
    search.assert_called_once()
    assert search.call_args.kwargs["per_topic"] == 6

    # Equal-scoring Timelines take all six original unfiled slots.
    insert("a", "timeline", [])
    insert("b", "decision", [])
    search.reset_mock()
    hits = recall()
    assert [h.data["id"] for h in hits if h.group == "timelines"] == [f"a{i}" for i in range(1, 7)]
    assert {h.data["id"] for h in hits if h.group == "decisions"} == {f"b{i}" for i in range(1, 9)}
    assert [len(h.entries) for h in hits if h.group == "topics"] == [6]
    assert search.call_count == 2
    assert search.call_args.kwargs["entry_types"] == ["decision"]

    # In legacy mode, the matching rule replaces a report in that same Space.
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_MODE", "legacy")
    hits = recall()
    assert sum(h.group == "timelines" for h in hits) == 5
    assert sum(h.group == "decisions" for h in hits) == 1


def test_new_objection_invalidates_stale_parent_edit(setup):
    from memos.project_dbs.exceptions import UpdateConflictError

    store, _, _, _, space, db = setup
    plan = stage(store, space, "rule", 1, "Use a 30 second timeout.")
    changes = prepare(store, plan, active)
    commit(store, changes)
    key = next(iter(changes["decision_batch"]["rows"]))
    before = db.get_entry(key)
    objection = stage(store, space, "objection", 2, "I object to the 30 second timeout.")
    changes = prepare(store, objection, lambda old, n: [change(n, "conflict", old[0]["id"])])
    commit(store, changes)
    commit(store, changes)
    with pytest.raises(UpdateConflictError):
        db.update_decision(key, before.update_time, "Use a 45 second timeout.")
    current = db.get_entry(key)
    assert len(current.conflicts) == 1
    assert current.version == before.version + 1
    assert current.update_time > before.update_time
    db.update_decision(key, current.update_time, "Use a 45 second timeout.")
    assert not db.get_entry(key).conflicts


def test_formation_files_retained_descendants_and_preserves_detail(setup, monkeypatch):
    from types import SimpleNamespace

    from tests.project_memory import test_add_runtime as queue

    monkeypatch.setenv("PROJECT_MEMORY_DECISION_PARTIAL", "true")
    store, _, retrieval, tenant, space, project_db = setup
    hub = queue._staging_hub()
    base = hub.write.side_effect
    first = "All APIs have a 30 second timeout."
    payment = "Payment APIs have a 60 second timeout."
    search = "Search APIs have a 15 second timeout."
    rest = "Non-payment APIs have a 30 second timeout."
    final = "APIs except payment and search have a 30 second timeout."
    splits = {payment: (first, rest), search: (rest, final)}

    def write(scope, prompt, inputs):
        if scope != "dec.status":
            return base(scope, prompt, inputs)
        (new,) = inputs["new_decisions"]
        key = new["id"]
        if new["content"] not in splits:
            return {"actions": [change(key, "active")], "partial_replacements": []}
        parent, remaining = splits[new["content"]]
        prior = next(r["id"] for r in inputs["existing_decisions"] if r["content"] == parent)
        return {
            "actions": [change(key, "active"), change(prior, "archived", key)],
            "partial_replacements": [
                {
                    "old_id": prior,
                    "replaced_by": [key],
                    "retained": [
                        {
                            "ref": "R1",
                            "content": remaining,
                            "old_quote": first,
                            "change_quotes": [{"id": key, "quote": new["quote"]}],
                        }
                    ],
                }
            ],
        }

    hub.write.side_effect = write

    def review(scope, state, questions):
        return {k: Answer(k, "yes") for k in questions} if scope == "dec.retained" else {}

    hub.judge.side_effect = review
    runtime = queue._runtime(store, project_db, hub, formation_count=4)
    for i, text in enumerate([first, payment, search, "Set the connection pool size to 8."]):
        user = f"member-{i}"
        task = runtime.accept(
            SimpleNamespace(
                user_id=user,
                space_ids=[space],
                messages=[{"message_id": user, "role": "user", "content": text}],
            )
        )["task_id"]
        queue._drain(runtime)
        assert runtime.status(task, user)["status"] == "completed"
    assert runtime.form_due_spaces()
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT id,content,topic_ids FROM project_entries WHERE entry_type='decision'")
        rows = {r["content"]: r for r in cur.fetchall()}
    assert len(rows[first]["topic_ids"]) == 1
    assert rows[final]["topic_ids"] == rows[rest]["topic_ids"] == rows[first]["topic_ids"]
    detail = retrieval.get(Scope(tenant, (space,)), rows[final]["id"])
    assert detail["content"] == final
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT extra->'rank' AS rank FROM topics")
        assert cur.fetchone()["rank"]["active_decisions"] == 16


def test_status_refreshes_both_new_and_previous_topic_ranks(setup):
    store, _, _, _, space, _ = setup

    def publish(eid, day, text, answer):
        plan = stage(store, space, eid, day, text)
        topic = {
            "id": eid,
            "space_id": space,
            "version": None,
            "topic_name": eid,
            "topic_summary": text,
            "topic_description": "",
        }
        plan["staging"] = None
        plan["assignments"] = [{"topic": topic, "episodes": [plan.pop("staging_episode")]}]
        return commit(store, prepare(store, plan, answer))["topic_ids"][0]

    def ranks():
        with store.transaction(readonly=True) as cur:
            cur.execute("SELECT id, extra->'rank' AS rank FROM topics")
            return {r["id"]: r["rank"]["active_decisions"] for r in cur.fetchall()}

    original = publish("old", 1, "Set pool size to 8.", active)
    assert ranks() == {original: 4}
    revised = publish(
        "new",
        2,
        "Increase pool size to 16.",
        lambda old, n: [change(n, "active"), change(old[0]["id"], "archived", n)],
    )
    assert ranks() == {original: 0, revised: 4}


def test_grouped_commit_rejects_concurrent_add_and_preserves_unrelated_rows(setup):
    from memos.project_memory.entry_groups import refresh_candidates

    store, _, _, _, space, _ = setup
    a, b = [
        prepare(store, stage(store, space, e, day, "pool"), active)
        for day, e in enumerate(("a", "b"), 1)
    ]
    refresh_candidates(store, b)
    commit(store, a)
    failed = commit(store, b)["entries_failed"]
    assert failed[0]["entry_ids"] == list(b["decision_batch"]["rows"])
    assert failed[0]["roots"] == list(a["decision_batch"]["rows"])


def test_twenty_hot_claims_use_accept_order_and_release(setup):
    from concurrent.futures import ThreadPoolExecutor

    from memos.project_memory.add_store import json_value
    from memos.project_memory.entry_hot import acquire

    store, _, _, _, space, _ = setup
    jobs = [f"job-{i:02}" for i in range(20)]
    for i, eid in enumerate(jobs):
        stage(store, space, eid, i + 1, "pool")
    with store.transaction() as cur:
        cur.execute(
            """UPDATE add_jobs SET lease_token=episode_id,lease_until=now()+interval '600 seconds',
            organize_result=organize_result || %s WHERE episode_id=ANY(%s)""",
            (json_value({"s4_hot": {"keys": ["decision:pool"]}}), jobs),
        )

    def take(eid):
        return acquire(store, space, eid, eid, ["decision:pool"])

    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = list(pool.map(take, reversed(jobs)))
    assert claims == [False] * 19 + [True]
    for eid in jobs:
        if eid != jobs[0]:
            assert take(eid)
        with store.transaction() as cur:
            cur.execute(
                "UPDATE add_jobs SET stage=5,organize_result='{}' WHERE episode_id=%s", (eid,)
            )


def test_twenty_concurrent_replacements_commit_with_one_active_parent(setup, record_property):
    import os
    import threading
    import time

    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta

    from memos.project_dbs.item import AddStage
    from memos.project_memory.add_extraction import jsonable
    from memos.project_memory.add_queue import Worker
    from memos.project_memory.add_store import PostgresAddStore, json_value
    from tests.project_memory import test_add_runtime as queue
    from tests.project_memory.helpers import drain, project_db_on

    base, _, _, _, space, _ = setup
    dsn = os.environ["PG_TEST_DSN"]
    project = project_db_on(dsn, base.schema_name, maxconn=32)
    try:
        store = PostgresAddStore(
            {"dsn": dsn, "schema_name": base.schema_name, "embedding_dimension": 3},
            pool=project.pool,
        )
        commit(store, prepare(store, stage(store, space, "seed", 1, "pool"), active))
        for n in range(20):
            eid = f"e{n:02}"
            plan = stage(store, space, eid, 2, f"pool size {n}")
            with store.transaction() as cur:
                cur.execute(
                    "UPDATE add_jobs SET organize_result=organize_result || %s WHERE episode_id=%s",
                    (json_value({"topic_plan": jsonable(plan)}), eid),
                )
        barrier = threading.Barrier(20)
        hub = Mock()

        def answer(scope, prompt, inputs):
            assert scope == "dec.status"
            (old,) = inputs["existing_decisions"]
            (new,) = inputs["new_decisions"]
            if old["content"] == "pool":
                barrier.wait(timeout=15)
            return {
                "actions": [change(old["id"], "archived", new["id"]), change(new["id"], "active")]
            }

        hub.write.side_effect = answer
        runtime = queue._runtime(store, project, hub)
        stage4 = next(step for step in runtime.steps if step.stage == AddStage.ORGANIZE_ENTRIES)
        lease = timedelta(seconds=600)
        workers = [Worker(project, stage4, 1, lease) for _ in range(20)]
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=20) as pool:
            futures = [
                pool.submit(worker.run_job, project.claim_job(stage4.stage, lease))
                for worker in workers
            ]
            for future in futures:
                future.result()
        runs = drain(project, [stage4])
        record_property("seconds", time.monotonic() - started)
        record_property("calls", hub.write.call_count)
        record_property("retry_runs", runs)
        with store.transaction() as cur:
            cur.execute("SELECT stage, error FROM add_jobs WHERE stage<>5")
            assert not cur.fetchall()
            cur.execute("SELECT status,count(*) AS n FROM project_entries GROUP BY status")
            assert {r["status"]: r["n"] for r in cur.fetchall()} == {0: 1, 1: 20}
        assert hub.write.call_count == 39 and runs == 19
    finally:
        project.close()


@pytest.mark.parametrize("recover", [True, False])
def test_s4_reclaim_after_bad_json_keeps_validated_window(setup, recover):
    from datetime import timedelta

    from memos.project_dbs.item import AddStage
    from memos.project_memory.add_extraction import jsonable
    from memos.project_memory.add_queue import Worker
    from memos.project_memory.add_store import json_value
    from tests.project_memory import test_add_runtime as queue

    store, _, _, _, space, project = setup
    plan = stage(store, space, "batch", 1, "pool")
    ep = plan["staging_episode"]
    ep["drafts"] = [{**ep["drafts"][0], "draft_id": str(i)} for i in range(19)]
    with store.transaction() as cur:
        cur.execute(
            "UPDATE add_jobs SET drafts=%s,organize_result=organize_result || %s WHERE episode_id='batch'",
            (json_value(ep["drafts"]), json_value({"topic_plan": jsonable(plan)})),
        )
    calls = []

    def write(scope, prompt, inputs):
        assert scope == "dec.status"
        rows = inputs["new_decisions"]
        calls.append(len(rows))
        if len(calls) > 1 and (not recover or len(calls) == 2):
            raise ModelError("private-model-payload")
        return {"actions": [change(row["id"], "active") for row in rows]}

    for i in range(2 if recover else 3):
        hub = Mock()
        hub.write.side_effect = write
        runtime = queue._runtime(store, project, hub)
        step = next(s for s in runtime.steps if s.stage == AddStage.ORGANIZE_ENTRIES)
        lease = timedelta(seconds=600)
        with store.transaction() as cur:
            cur.execute("UPDATE add_jobs SET next_retry_time=NULL WHERE episode_id='batch'")
        job = project.claim_job(step.stage, lease)
        Worker(project, step, 1, lease).run_job(job)
        if i == 0:
            saved = store.load_episode("batch")
            assert saved["stage"] == 4 and saved["organize_result"]["s4_checkpoint"]["records"]
            assert saved["organize_result"]["retry"]["reason"] == "MODEL_CALL_FAILED"
            events = project.get_task_jobs("task")[0].stage_events
            assert (
                events[-1].detail["reason"] == "MODEL_CALL_FAILED" and events[-1].detail["applied"]
            )
    result = store.load_episode("batch")
    assert result["stage"] == (5 if recover else 6)
    assert "private-model-payload" not in str(result)
    if recover:
        assert "s4_checkpoint" not in result["organize_result"]
    else:
        assert result["error"]["reason"] == "MODEL_CALL_FAILED"
    assert calls == ([12, 7, 7] if recover else [12, 7, 7, 7])
    with store.transaction() as cur:
        cur.execute("SELECT count(*) AS n FROM project_entries")
        assert cur.fetchone()["n"] == (19 if recover else 0)


def test_full_mixed_topic_reranks_without_adding_slots(setup, monkeypatch):
    store, _, retrieval, tenant, space, project = setup
    topic = db._commit(
        store,
        space,
        "filed",
        "Deployment",
        {
            "id": "topic",
            "space_id": space,
            "version": None,
            "topic_name": "Deployment",
            "topic_summary": "",
            "topic_description": "",
        },
    )
    # Equal text scores. Six similar events win by ID unless the Decision
    # is pulled into the pool and the old events compete for the same slots.
    with store.transaction() as cur:
        cur.execute(
            """INSERT INTO project_entries
                (id, space_id, topic_ids, entry_type, content, chat_time, embedding)
                SELECT 'event' || n, %s, %s, 'timeline','release complete',now(),'[1,0,0]'::vector
                FROM generate_series(1,6) n""",
            (space, [topic]),
        )
        cur.execute(
            """INSERT INTO project_entries
                (id, space_id, topic_ids, entry_type, content, chat_time, embedding)
                VALUES ('rule', %s, %s, 'decision','release signoff',now(),'[0,1,0]'::vector)""",
            (space, [topic]),
        )

    def selected():
        (hit,) = db._recall(retrieval, tenant, space, "release")
        assert len(hit.entries) == 6
        return {h.data["id"] for h in hit.entries}

    assert "rule" in selected()
    from memos.project_dbs.exceptions import QueryAbortedError

    original = project.search_entries_by_fulltext

    def timeout(*args, **kwargs):
        if kwargs.get("topic_ids"):
            raise QueryAbortedError("busy")
        return original(*args, **kwargs)

    monkeypatch.setattr(project, "search_entries_by_fulltext", timeout)
    assert "rule" not in selected()
    monkeypatch.setattr(project, "search_entries_by_fulltext", original)
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_MODE", "legacy")
    # Legacy uses the same active-rule reservation, without the all-mode MMR pass.
    assert "rule" in selected()


def revised(older, newer, content, refs):
    return [
        change(older, "archived", newer),
        dict(change(newer, "active"), updated_content=content, inherit_from=refs),
    ]


@pytest.mark.parametrize("select", [False, True])
def test_updates_inherit_only_the_cited_sources_and_keep_latest_first(setup, monkeypatch, select):
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", str(select))
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_PARTIAL", "true")
    store, _, retrieval, tenant, space, _ = setup

    def screen(scope, state, questions):
        assert scope == "dec.select"
        return {"d1": Answer("", "matched"), "d1:d0": Answer("", "update:d0.c1")}

    initial = "Only staff can export. Links last 2 hours. Guests excluded."
    expanded = "Only staff and editors can export. Links last 2 hours. Guests excluded."
    latest = "Only staff and editors can export. Links last 4 hours. Guests excluded."
    first = stage(store, space, "msg1", 1, initial)
    commit(store, prepare(store, first, active))
    for i, (message, text, refs) in enumerate(
        [
            ("Also allow editors.", expanded, ["d0"]),
            ("Change link validity to 4 hours.", latest, ["d0", "d0.s1"]),
            ("All exports are disabled.", "All exports are disabled.", []),
        ],
        2,
    ):
        plan = stage(store, space, f"msg{i}", i, message)

        def answer(old, new, i=i, text=text, refs=refs):
            if i == 3:
                assert old[0]["supporting_sources"][0]["quote"] == initial
                assert old[0]["supporting_sources"][0]["ref"] == "d0.s1"
            return revised(old[0]["id"], new, text, refs)

        changes = prepare(store, plan, answer, screen=screen)
        row = next(iter(changes["decision_batch"]["rows"].values()))
        assert row["content"] == text
        if i == 2:
            row["content"] = "tampered"
            with pytest.raises(VersionConflictError):
                commit(store, changes)
            row["content"] = text
        commit(store, changes)
        commit(store, changes)
        with store.transaction(readonly=True) as cur:
            cur.execute(
                "SELECT * FROM project_entries WHERE space_id=%s ORDER BY chat_time", (space,)
            )
            rows = cur.fetchall()
        assert len(rows) == i and [r["status"] for r in rows] == [1] * (i - 1) + [0]
        assert rows[-1]["content"] == text and rows[-1]["embedding"] is not None
        sources = rows[-1]["extra"]["sources"]
        expected = [f"msg{i}"] if i == 4 else [f"msg{j}" for j in range(i, 0, -1)]
        assert [s["message_id"] for s in sources] == expected
        assert sources[0]["quote"] == message
        assert all(s["type"] == "supporting" for s in sources[1:])
        detail = retrieval.get(Scope(tenant, (space,)), rows[-1]["id"])
        assert [s["quote"] for s in detail["sources"]] == [s["quote"] for s in sources]
        if refs:
            assert sources[-1]["quote"] == initial
            assert sources[-1]["episode_id"] == "msg1"


@pytest.mark.parametrize("refs", [["other"], ["a.s1"], ["a", "a"], ["b"], [None], "a"])
def test_rewrite_rejects_unverified_sources(refs):
    hub = Mock()
    hub.write.return_value = {"actions": revised("a", "b", "Use the pool.", refs)}
    with pytest.raises(ModelError, match="inherit_from"):
        judge_batch(hub, [event("a", 1), event("other", 1)], [event("b", 2)])


def test_same_batch_rewrite_requires_verified_replacement():
    hub = Mock()
    actions = revised("a", "b", "Use the pool.", ["a"])
    hub.write.return_value = {"actions": actions}
    assert (
        judge_batch(hub, [], [event("a", 1), event("b", 2)])["b"]["updated_content"]
        == "Use the pool."
    )
    with pytest.raises(ModelError):
        judge_batch(hub, [event("a", 1, 2)], [event("b", 2)])
    hub.write.return_value = {"actions": [actions[1]]}
    with pytest.raises(ModelError):
        judge_batch(hub, [event("a", 1)], [event("b", 2)])
    hub.write.return_value = {"actions": [dict(actions[1], action="join", target_id="a")]}
    with pytest.raises(ModelError):
        judge_batch(hub, [event("a", 1)], [event("b", 2)])


def test_screened_update_retries_omitted_body_without_another_selector_call():
    hub = Mock()
    hub.write.side_effect = [
        {"actions": [change("a", "archived", "b"), change("b", "active")]},
        {"actions": revised("a", "b", "Use the pool.", ["a"])},
    ]
    changes = judge_batch(
        hub,
        [event("a", 1)],
        [event("b", 2)],
        history_matches={"b": [{"id": "a", "relation": "possible_update"}]},
    )
    assert changes["b"]["updated_content"] == "Use the pool."
    assert "updated_content" in hub.write.call_args.args[2]["validation_error"]
    hub.judge.assert_not_called()


def test_inheritance_keeps_direct_evidence_once_and_excludes_old_confirmations():
    from memos.project_memory.decision_update import attach_sources

    def source(message, kind="primary"):
        return {"type": kind, "message_id": message, "conversation_id": "c", "quote": message}

    older = [source("m1"), source("m2", "confirmation"), source("m0", "supporting")]
    current = [source("m3"), source("m1", "supporting")]
    pending = {"a": {"extra": {"sources": older}}, "b": {"extra": {"sources": current}}}
    changes = {
        "a": {"status": 1, "target_id": "b"},
        "b": {"status": 0, "inherit_from": [["a", 0], ["a", 1]]},
    }
    attach_sources(None, "space", pending, changes, set())
    assert pending["b"]["extra"]["sources"] == [*current, older[-1]]
    assert len(current) == 2 and older[0]["type"] == "primary"
    changes["a"]["target_id"] = "other"
    with pytest.raises(VersionConflictError):
        attach_sources(None, "space", pending, changes, set())


def test_inheritance_coalesces_only_contained_spans_in_the_same_message():
    from memos.project_memory.decision_update import attach_sources

    def evidence(msg, quote, kind="supporting", conversation="a"):
        return {"message_id": msg, "quote": quote, "type": kind, "conversation_id": conversation}

    full = "Staff only. Links last one day."
    before = [evidence("m1", full, "primary"), evidence("m1", "one day")]
    primary = evidence("m2", "Include editors.", "primary")
    other = evidence("m1", "Staff only.", conversation="b")
    separate = evidence("m1", "Audit regularly.")
    new = [primary, evidence("m1", "Staff only."), other, separate]
    pending = {"a": {"extra": {"sources": before}}, "b": {"extra": {"sources": new}}}
    changes = {
        "a": {"status": 1, "target_id": "b"},
        "b": {"status": 0, "inherit_from": [["a", 0], ["a", 1]]},
    }
    attach_sources(None, "space", pending, changes, set())
    result = pending["b"]["extra"]["sources"]
    assert result[0] == primary and other in result and separate in result
    assert len(result) == 4 and evidence("m1", full) in result
    assert new[1]["quote"] == "Staff only."


def test_supporting_quote_keeps_the_statement_it_qualifies():
    hub = Mock()
    old = dict(
        event("a", 1),
        quote="Also allow editors.",
        supporting_sources=[{"quote": "Only staff can publish."}],
    )
    hub.write.return_value = {
        "actions": revised("a", "b", "Only staff and editors can publish.", ["a.s1"])
    }
    result = judge_batch(hub, [old], [event("b", 2)])
    assert result["b"]["inherit_from"] == [("a", 0), ("a", 1)]
