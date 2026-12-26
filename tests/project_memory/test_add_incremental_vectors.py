"""S4 projection work and publication against real PostgreSQL rows."""

from copy import deepcopy
from unittest.mock import Mock

import pytest

from memos.project_memory import add_index
from memos.project_memory.add_index import index_changeset
from memos.project_memory.add_merge import StaleSnapshot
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
    with pytest.raises(StaleSnapshot):
        db.commit(store, "new", change)
    assert _rows(store)["concurrent"]["vector"] == "[0,0,1]"
    assert "progress new" not in _rows(store)


def test_interrupted_rebuild_resumes_only_matching_inputs(store, monkeypatch):
    change = _proposal(store, "retry", _seed(store, 3))
    cache = add_index.ProjectionCache()
    monkeypatch.setattr(add_index, "PROJECTION_BATCH_SIZE", 2)
    interrupted = Mock(side_effect=[[[1, 0, 0]] * 2, ConnectionError()])
    failed = index_changeset(change, interrupted, 3, model_id="next", cache=cache)
    assert failed["warnings"] == ["EMBEDDING_UNAVAILABLE"]
    assert not failed["topics"][0]["item_embeddings"]
    assert "embedding" not in failed["topics"][0]

    texts = interrupted.call_args_list[0].args[0]
    assert texts[0].startswith("Release")
    change["topics"][0]["topic"]["topic_description"] = "new description"
    embed = _backend((0, 1, 0))
    retried = index_changeset(change, embed, 3, model_id="next", cache=cache)
    sent = [text for call in embed.call_args_list for text in call.args[0]]
    assert len(sent) == 4 and texts[1] not in sent
    assert any(text.endswith("new description") for text in sent)
    db.commit(store, "retry", retried)
    assert _rows(store)[texts[1]]["vector"] == "[1,0,0]"
    for field in ("space_id", "episode_id"):
        other = {**change, field: "other"}
        embed.reset_mock()
        index_changeset(other, embed, 3, model_id="next", cache=cache)
        assert sum(len(call.args[0]) for call in embed.call_args_list) == 5
    for model in (None, "different"):
        embed.reset_mock()
        index_changeset(change, embed, 3, model_id=model, cache=cache)
        assert sum(len(call.args[0]) for call in embed.call_args_list) == 5


def test_source_only_update_preserves_vector_and_archive_clears_it(store):
    from tests.project_memory.test_add_layout import TOPIC

    change = _proposal(store, "first", _seed(store))
    change["topics"][0]["topic"]["experiences"] = deepcopy(TOPIC["experiences"])
    db.commit(store, "first", index_changeset(change, _backend(), 3, model_id="model"))
    basis = store.read_topics("space")[0]
    (item,) = basis["experiences"]
    text = add_index.topic_item_content("experience", item)
    embed = _backend((0, 1, 0))
    change = _proposal(store, "more", basis)
    change["topics"][0]["topic"]["experiences"][0]["user_ids"].append("bob")
    db.commit(store, "more", index_changeset(change, embed, 3, model_id="model"))
    embed.assert_called_once_with(["progress more"])
    assert _rows(store)[text]["vector"] == "[1,0,0]"
    basis = store.read_topics("space")[0]
    assert "bob" in basis["experiences"][0]["user_ids"]
    change = _proposal(store, "archive", basis)
    change["topics"][0]["topic"]["experiences"][0]["archived"] = True
    db.commit(store, "archive", index_changeset(change, embed, 3, model_id="model"))
    assert _rows(store)[text]["vector"] is None


def test_removing_one_topic_preserves_other_searchable_memberships(store):
    basis = _seed(store, 2)
    with store.transaction() as cur:
        cur.execute("""INSERT INTO topics(id,space_id,topic_name,topic_summary,topic_description,
                     first_chat_time,last_chat_time) VALUES ('other','space','other','','',now(),now())""")
        cur.execute("""UPDATE project_entries SET topic_ids=array_append(topic_ids,'other')
                       WHERE content='history 0'""")
    change = _proposal(store, "remove", basis)
    edit = change["topics"][0]
    edit["topic"]["timeline"] = [
        r for r in edit["topic"]["timeline"] if r["content"] == "progress remove"
    ]
    embed = _backend()
    db.commit(store, "remove", index_changeset(change, embed, 3, model_id="model"))
    embed.assert_called_once_with(["progress remove"])
    result = {t["id"]: [r["content"] for r in t["timeline"]] for t in store.read_topics("space")}
    assert result == {basis["id"]: ["progress remove"], "other": ["history 0"]}
    assert _rows(store)["history 0"]["vector"] == "[1,0,0]"
    assert "history 1" not in _rows(store)


def _attached(store, basis):
    from memos.project_memory.add_attachment import refresh_topic_plan
    from memos.project_memory.add_extraction import jsonable
    from memos.project_memory.add_merge import prepare_merge
    from tests.project_memory.test_add_attachment import attach, make_plan

    plan = make_plan(store, "attached")
    plan["assignments"][0]["topic"] = jsonable(basis)
    attached = attach(store, plan, "attached")
    with store.transaction() as cur:
        cur.execute("UPDATE add_jobs SET stage=4 WHERE episode_id='attached'")
    return prepare_merge(None, refresh_topic_plan(store, attached))


def _legacy_experience(store):
    from tests.project_memory.test_add_layout import TOPIC

    change = _proposal(store, "first", _seed(store))
    change["topics"][0]["topic"]["experiences"] = deepcopy(TOPIC["experiences"])
    db.commit(store, "first", index_changeset(change, _backend(), 3, model_id="model"))
    # Older writers stored and embedded only the summary, even with conditions on the card.
    with store.transaction() as cur:
        cur.execute("""UPDATE project_entries
                       SET extra=jsonb_set(extra, '{card,apply_conditions}', '"CSV only"')
                       WHERE entry_type='experience'
                       RETURNING content, version, update_time, extra""")
        return cur.fetchone()


def test_attached_append_upgrades_legacy_experience_projection_once(store):
    before = _legacy_experience(store)
    text = before["content"] + "\nCSV only"
    embed = _backend((0, 1, 0))
    change = index_changeset(
        _attached(store, store.read_topics("space")[0]), embed, 3, model_id="model"
    )
    assert text in embed.call_args.args[0]
    db.commit(store, "attached", change)
    with store.transaction(readonly=True) as cur:
        cur.execute("""SELECT content, version, update_time, extra FROM project_entries
                       WHERE entry_type='experience'""")
        after = cur.fetchone()
    assert after["content"] == text
    assert after["extra"].pop("_projection_key") == add_index.projection_key(text, "model", 3)
    before["extra"].pop("_projection_key")
    assert after["extra"] == before["extra"]
    assert (after["version"], after["update_time"]) == (before["version"], before["update_time"])
    rows = _rows(store)
    assert rows[text]["vector"] == rows["池大小设为 16"]["vector"]
    embed.reset_mock()
    index_changeset(
        _proposal(store, "again", store.read_topics("space")[0]), embed, 3, model_id="model"
    )
    embed.assert_called_once_with(["progress again"])


@pytest.mark.parametrize("matching_key", [False, True])
def test_repair_checks_original_content_even_if_concurrent_text_matches_target(store, matching_key):
    before = _legacy_experience(store)
    change = index_changeset(
        _attached(store, store.read_topics("space")[0]), _backend((0, 1, 0)), 3, model_id="model"
    )
    # Neither the target text alone nor a matching key with a different vector is a replay.
    text = before["content"] + "\nCSV only"
    with store.transaction() as cur:
        cur.execute("UPDATE project_entries SET content=%s WHERE entry_type='experience'", (text,))
        if matching_key:
            cur.execute(
                """UPDATE project_entries SET extra=extra || jsonb_build_object(
                       '_projection_key', %s::text) WHERE entry_type='experience'""",
                (add_index.projection_key(text, "model", 3),),
            )
    concurrent = _rows(store)
    with pytest.raises(StaleSnapshot, match="Entry changed before vector repair"):
        db.commit(store, "attached", change)
    assert _rows(store) == concurrent


def test_shared_legacy_experience_is_repaired_once_per_commit(store):
    before = _legacy_experience(store)
    with store.transaction() as cur:
        cur.execute("""INSERT INTO topics(id,space_id,topic_name,topic_summary,topic_description,
                       first_chat_time,last_chat_time)
                       VALUES ('other','space','other','','',now(),now())""")
        cur.execute("""UPDATE project_entries SET topic_ids=array_append(topic_ids,'other')
                       WHERE entry_type='experience'""")
    topics = {topic["id"]: topic for topic in store.read_topics("space")}
    other = topics.pop("other")
    change = _proposal(store, "shared", next(iter(topics.values())))
    change["topics"].append(
        {
            "topic": deepcopy(other),
            "basis": other,
            "episode_ids": ["shared"],
            "expected_version": other["version"],
        }
    )
    db.commit(store, "shared", index_changeset(change, _backend(), 3, model_id="model"))
    assert _rows(store)[before["content"] + "\nCSV only"]["version"] == before["version"]


def test_repair_preserves_explicit_manual_experience_text(store):
    _legacy_experience(store)
    with store.transaction() as cur:
        cur.execute("""UPDATE project_entries SET content='Edited summary',
                       extra=extra || '{"manual_content":"Edited summary"}'
                       WHERE entry_type='experience'""")
    embed = _backend()
    change = index_changeset(
        _attached(store, store.read_topics("space")[0]), embed, 3, model_id="model"
    )
    assert "Edited summary" in embed.call_args.args[0]
    db.commit(store, "attached", change)
    repaired = _rows(store)["Edited summary"]
    # A later evidence-only update must reuse the same text and vector as the repair.
    embed.reset_mock()
    change = _proposal(store, "more", store.read_topics("space")[0])
    change["topics"][0]["topic"]["experiences"][0]["user_ids"].append("bob")
    db.commit(store, "more", index_changeset(change, embed, 3, model_id="model"))
    embed.assert_called_once_with(["progress more"])
    assert _rows(store)["Edited summary"]["vector"] == repaired["vector"]


@pytest.mark.parametrize("race", [False, True])
def test_attached_append_rechecks_reused_model_at_commit(store, race):
    basis = _seed(store, 3)
    change = _attached(store, basis)
    embed = _backend()
    edit = index_changeset(change, embed, 3, model_id="model")
    embed.assert_called_once_with(["池大小设为 16"])
    if race:
        with store.transaction() as cur:
            cur.execute("""UPDATE topics SET extra=extra || '{"embedding_model_id":"other"}'""")
            cur.execute("""UPDATE project_entries SET embedding='[0,1,0]',
                           extra=extra || '{"_projection_key":"different"}'""")
        with pytest.raises(StaleSnapshot):
            db.commit(store, "attached", edit)
        assert _rows(store)["history 0"]["vector"] == "[0,1,0]"
        assert "池大小设为 16" not in _rows(store)
    else:
        db.commit(store, "attached", edit)
        assert _rows(store)["池大小设为 16"]["vector"] == "[1,0,0]"


@pytest.mark.parametrize("repair", [False, True])
def test_unrelated_projection_changes_do_not_rollback_an_attached_append(store, repair):
    basis = _seed(store, 2)
    if repair:
        with store.transaction() as cur:
            cur.execute("""UPDATE project_entries SET embedding=NULL,extra=extra-'_projection_key'
                           WHERE content='history 0'""")
        basis = store.read_topics("space")[0]
    edit = index_changeset(_attached(store, basis), _backend(), 3, model_id="model")
    with store.transaction() as cur:
        cur.execute("""UPDATE project_entries SET version=version+1, content='concurrent',
                       embedding='[0,1,0]',extra=extra||'{"_projection_key":"new"}'
                       WHERE content='history 0'""")
    db.commit(store, "attached", edit)
    rows = _rows(store)
    assert rows["concurrent"]["vector"] == "[0,1,0]"
    assert rows["池大小设为 16"]["vector"] == "[1,0,0]"
    assert "history 0" not in rows


def _old_experience(store, manual=False):
    from memos.project_memory.add_layout import experience_card
    from tests.project_memory.test_add_layout import TOPIC

    change = _proposal(store, "first", _seed(store))
    item = deepcopy(TOPIC["experiences"][0])
    item["card"].update(apply_conditions="When paginated", why="Avoid truncation", anchors=["a.py"])
    change["topics"][0]["topic"]["experiences"] = [item]
    db.commit(store, "first", index_changeset(change, _backend(), 3, model_id="model"))
    old = "Manual text" if manual else experience_card(item).summary()
    target = add_index.topic_item_content("experience", item)
    assert old != target
    with store.transaction() as cur:
        cur.execute(
            """UPDATE project_entries SET content=%s,
               extra=extra || jsonb_build_object('_projection_key', %s::text)
               WHERE entry_type='experience' RETURNING version""",
            (old, add_index.projection_key(old, "model", 3)),
        )
        version = cur.fetchone()["version"]
    return old, target, version


@pytest.mark.parametrize("manual", [False, True])
def test_repair_legacy_experience_once_preserving_manual_text(store, manual):
    old, target, version = _old_experience(store, manual)
    expected = old if manual else target
    embed = _backend((0, 1, 0))
    change = index_changeset(
        _attached(store, store.read_topics("space")[0]), embed, 3, model_id="model"
    )
    db.commit(store, "attached", change)
    with store.transaction(readonly=True) as cur:
        cur.execute("""SELECT content, version, embedding::text AS vector,
            extra->>'_projection_key' AS key FROM project_entries WHERE entry_type='experience'""")
        (row,) = cur.fetchall()
    assert row["version"] == version
    assert row["content"] == expected
    assert row["vector"] == ("[1,0,0]" if manual else "[0,1,0]")
    assert row["key"] == add_index.projection_key(expected, "model", 3)
    assert (target in embed.call_args.args[0]) is not manual
    embed.reset_mock()
    index_changeset(
        _proposal(store, "again", store.read_topics("space")[0]), embed, 3, model_id="model"
    )
    embed.assert_called_once_with(["progress again"])


def test_legacy_repair_rechecks_original_body_even_without_version_bump(store):
    _old_experience(store)
    change = index_changeset(
        _attached(store, store.read_topics("space")[0]), _backend(), 3, model_id="model"
    )
    with store.transaction() as cur:
        cur.execute("""UPDATE project_entries SET content='manual rewrite', embedding='[0,0,1]'
            WHERE entry_type='experience'""")
    with pytest.raises(StaleSnapshot, match="Entry changed before vector repair"):
        db.commit(store, "attached", change)
    assert _rows(store)["manual rewrite"]["vector"] == "[0,0,1]"


def test_model_switch_reembeds_unmarked_manual_text_without_replacing_it(store):
    old, target, version = _old_experience(store, manual=True)
    embed = _backend((0, 1, 0))
    change = index_changeset(
        _attached(store, store.read_topics("space")[0]), embed, 3, model_id="v2"
    )
    texts = embed.call_args.args[0]
    assert old in texts and target not in texts
    db.commit(store, "attached", change)
    row = _rows(store)[old]
    assert row["version"] == version and row["vector"] == "[0,1,0]"
    embed.reset_mock()
    index_changeset(
        _proposal(store, "again", store.read_topics("space")[0]), embed, 3, model_id="v2"
    )
    embed.assert_called_once_with(["progress again"])


def test_two_legacy_repairs_of_the_same_row_are_idempotent(store):
    old, target, version = _old_experience(store)
    basis = store.read_topics("space")[0]
    changes = [
        index_changeset(_proposal(store, eid, basis), _backend(), 3, model_id="model")
        for eid in ("a", "b")
    ]
    from memos.project_memory.add_commit import _repair_vectors, _update

    for change in changes:
        edit = change["topics"][0]
        with store.transaction() as cur:
            latest = store.read_topics("space")[0]
            update = _update(cur, {latest["id"]: latest}, edit, lanes=True)
            skip = {entry.id for entry in update.upsert_entries}
            _repair_vectors(cur, edit, latest, skip, lanes=True)
        rows = _rows(store)
        assert old not in rows
        assert rows[target]["version"] == version
        assert rows[target]["vector"] == "[1,0,0]"
