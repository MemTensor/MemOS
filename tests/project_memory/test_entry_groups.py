from memos.project_memory.entry_groups import components, decision_groups


def test_independent_decisions_and_transitive_split():
    batch = {
        "rows": {key: {"extra": {}} for key in ("a", "b", "c", "d")},
        "snapshot": {"parent": (0, None, 1), "child": (2, "parent", 1)},
        "updates": {"parent": {"target_id": "a"}, "child": {"target_id": "b"}},
        "retained": {"split": {"old_id": "parent", "replaced_by": ["a", "b"]}},
        "matches": {"d": [], "c": []},
    }
    assert list(decision_groups(batch)) == [{"a", "b", "parent", "child", "split"}, {"c"}, {"d"}]


def test_overlapping_operations_have_one_owner():
    assert list(components([["a", "b"], ["x"], ["b", "c"], ["c", "d"]])) == [
        {"a", "b", "c", "d"},
        {"x"},
    ]


def test_only_changed_family_is_retried(monkeypatch):
    from unittest.mock import Mock

    from memos.project_memory import decision_status, entry_groups

    prior = [
        {"id": k, "status": 0, "parent_decision_id": None, "version": int(k == "y") + 1}
        for k in "xyz"
    ]
    monkeypatch.setattr(decision_status, "_read", lambda *a, **kw: prior)
    applied = []

    def write(cur, space, batch, *args, **kw):
        applied.extend(batch["rows"])
        return set()

    monkeypatch.setattr(decision_status, "apply_status", write)
    batch = {
        "rows": {
            k: {
                "draft_id": k,
                "content": k,
                "chat_time": "2026-01-01",
                "extra": {"supersedes": [v]},
            }
            for k, v in zip("abc", "xyz", strict=True)
        },
        "snapshot": dict.fromkeys("xyz", (0, None, 1)),
        "screened": True,
        "matches": {"a": ["x"], "b": ["y"], "c": ["z"]},
        "updates": {k: {"target_id": v} for k, v in zip("xyz", "abc", strict=True)},
    }
    batch["updates"].update({k: {"status": 0, "write_type": "modify"} for k in "abc"})
    failed = []
    cur = Mock()
    cur.fetchall.return_value = []
    entry_groups.apply_groups(cur, "s", batch, {}, {}, failed)
    assert applied == ["a", "c"]
    assert failed[0]["entry_ids"] == ["b"]


def test_stale_deletion_and_opposition_do_not_split_or_revive():
    from types import SimpleNamespace
    from unittest.mock import Mock

    from memos.project_memory.entry_groups import fence_lanes

    cur = Mock()
    cur.fetchall.return_value = [
        {
            "id": k,
            "topic_ids": ["t"],
            "space_id": "s",
            "version": 2,
            "status": 0,
            "entry_type": "experience",
        }
        for k in ["obsolete", "remove"]
    ]
    update = SimpleNamespace(
        topic_id="t",
        delete_entry_ids=["remove"],
        upsert_entries=[
            SimpleNamespace(id=k, entry_type="experience")
            for k in ("gone", "obsolete", "opposed", "independent")
        ],
    )
    edits = [
        {
            "topic": {"id": "t"},
            "basis": {
                "experiences": [{"id": k, "row_version": 1} for k in ["gone", "obsolete", "remove"]]
            },
        }
    ]
    changes = {
        "space_id": "s",
        "draft_entries": {"d": {"kind": "experience", "entries": ["obsolete", "opposed"]}},
    }
    failures = fence_lanes(cur, changes, edits, [update])
    assert [e.id for e in update.upsert_entries] == ["independent"]
    assert not update.delete_entry_ids
    assert {frozenset(f["entry_ids"]) for f in failures} == {
        frozenset(["gone"]),
        frozenset(["obsolete", "opposed"]),
        frozenset(["remove"]),
    }


def test_contended_family_does_not_delay_independent_retry():
    from memos.project_memory.entry_hot import carry_deferred, counts, defer_groups, registration

    changes = {
        "draft_entries": {
            k: {"kind": "decision", "episode_id": "ep", "entries": [k]} for k in "abc"
        }
    }
    failures = [
        {"entry_type": "decision", "entry_ids": ids, "roots": [root], "reason": "version_conflict"}
        for ids, root in [(["a", "b"], "one"), (["c"], "two")]
    ]
    hot = registration(changes, failures, 1000)
    plan = {"staging_episode": {"drafts": [{"draft_id": k} for k in "abc"]}}
    deferred = defer_groups(plan, hot, {"decision:one"})
    assert [d.get("committed", False) for d in plan["staging_episode"]["drafts"]] == [
        True,
        True,
        False,
    ]
    retry = {"draft_entries": {}}
    carry_deferred(retry, deferred)
    assert set(retry["draft_entries"]) == {"a", "b"}
    later = retry["deferred_failures"]
    assert counts({"counts": {"a": 2, "b": 2}}, later, [], 0) == {"a": 2, "b": 2}
    assert registration(retry, later, 1100)["keys"] == ["decision:one"]
