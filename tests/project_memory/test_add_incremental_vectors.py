"""S4 projection work and publication against real PostgreSQL rows."""

from copy import deepcopy
from unittest.mock import Mock

import pytest

from memos.project_memory import add_index
from memos.project_memory.add_index import index_changeset
from memos.project_memory.add_merge import VersionConflictError
from tests.project_memory import test_add_commit as db
from tests.project_memory.test_committed_retrieval import _changeset, _episode


store = db.store


def _proposal(store, eid, basis):
    text = f"progress {eid}"
    _episode(store, "space", eid, text)
    change = _changeset("space", eid, text, basis)
    change["topics"][0]["topic"]["topic_summary"] = "Deployment"
    return change


def _backend(vector=(1, 0, 0)):
    return Mock(side_effect=lambda texts: [list(vector) for _ in texts])


def _seed(store, count=1):
    change = _proposal(
        store,
        "seed",
        {
            "id": "topic",
            "space_id": "space",
            "topic_name": "Release",
            "topic_description": "",
            "version": None,
        },
    )
    rows = change["topics"][0]["topic"]["timeline"]
    first = rows.pop()
    rows.extend(dict(first, id=f"old{i}", content=f"history {i}") for i in range(count))
    db.commit(store, "seed", index_changeset(change, _backend(), 3, model_id="model"))
    return store.read_topics("space")[0]


def _rows(store):
    with store.transaction(readonly=True) as cur:
        cur.execute("""SELECT id, content, xmin::text AS revision, embedding::text AS vector,
                       version FROM project_entries ORDER BY content""")
        return {r["content"]: dict(r) for r in cur.fetchall()}


def test_append_skips_one_hundred_valid_projections(store):
    basis = _seed(store, 100)
    before = _rows(store)
    embed = _backend()
    original = _proposal(store, "new", basis)
    edit = index_changeset(original, embed, 3, model_id="model")
    embed.assert_called_once_with(["progress new"])
    assert "item_embeddings" not in original["topics"][0]
    receipt = db.commit(store, "new", edit)
    assert db.commit(store, "new", edit) == receipt
    after = _rows(store)
    assert len(after) == 101 and after["progress new"]["vector"] == "[1,0,0]"
    assert all(after[k] == row for k, row in before.items())


@pytest.mark.parametrize("invalid", ["missing", "zero", "legacy", "version", "model"])
def test_rebuild_only_invalid_rows_and_reuse_after_commit(store, invalid, monkeypatch):
    basis = _seed(store, 2)
    model = "v2" if invalid == "model" else "model"
    if invalid == "version":
        monkeypatch.setattr(add_index, "PROJECTION_VERSION", 2)
    if invalid in {"missing", "zero", "legacy"}:
        with store.transaction() as cur:
            if invalid == "legacy":
                cur.execute("UPDATE project_entries SET extra='{}' WHERE content='history 0'")
            else:
                cur.execute(
                    "UPDATE project_entries SET embedding=%s WHERE content='history 0'",
                    (None if invalid == "missing" else "[0,0,0]",),
                )
        basis = store.read_topics("space")[0]
    embed = _backend((0, 1, 0))
    change = index_changeset(_proposal(store, "next", basis), embed, 3, model_id=model)
    texts = embed.call_args.args[0]
    assert "history 0" in texts and "progress next" in texts
    assert ("history 1" in texts) == (invalid in {"version", "model"})
    db.commit(store, "next", change)
    assert _rows(store)["history 0"]["vector"] == "[0,1,0]"
    embed.reset_mock()
    index_changeset(
        _proposal(store, "again", store.read_topics("space")[0]), embed, 3, model_id=model
    )
    embed.assert_called_once_with(["progress again"])


def test_batch_deduplicates_equal_text_but_keeps_each_destination(store):
    basis = _seed(store)
    change = _proposal(store, "new", basis)
    other = deepcopy(change["topics"][0])
    other["topic"]["id"] = "another"
    other["topic"]["timeline"] = [dict(other["topic"]["timeline"][-1], id="another_item")]
    other.pop("basis")
    change["topics"].append(other)
    embed = _backend()
    indexed = index_changeset(change, embed, 3, model_id="model")
    assert embed.call_args.args[0].count("progress new") == 1
    for edit in indexed["topics"]:
        key = edit["topic"]["timeline"][-1]["id"]
        assert edit["item_embeddings"][key] == "[1.0,0.0,0.0]"


def test_concurrent_repair_cannot_replace_new_text_vector(store):
    basis = _seed(store)
    change = index_changeset(_proposal(store, "new", basis), _backend((0, 1, 0)), 3, model_id="v2")
    with store.transaction() as cur:
        cur.execute("""UPDATE project_entries SET version=version+1, content='concurrent',
                       embedding='[0,0,1]'""")
    with pytest.raises(VersionConflictError):
        db.commit(store, "new", change)
    assert _rows(store)["concurrent"]["vector"] == "[0,0,1]"
    assert "progress new" not in _rows(store)
