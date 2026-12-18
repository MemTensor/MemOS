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
        "rows": {k: {"extra": {}} for k in "abc"},
        "snapshot": dict.fromkeys("xyz", (0, None, 1)),
        "screened": True,
        "matches": {"a": ["x"], "b": ["y"], "c": ["z"]},
        "updates": {k: {"target_id": v} for k, v in zip("xyz", "abc", strict=True)},
    }
    failed = []
    entry_groups.apply_groups(Mock(), "s", batch, {}, {}, failed)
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
