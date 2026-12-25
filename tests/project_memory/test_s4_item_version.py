"""The S4 snapshot uses the item revision, independent of the storage row revision."""

from memos.project_dbs import sql
from tests.project_memory import test_committed_retrieval as db
from tests.project_memory.test_decision_status import active, commit, prepare, stage


setup = db.setup


def test_decision_version_only_changes_for_edited_content(setup):
    store, _, _, _, space, _ = setup
    commit(store, prepare(store, stage(store, space, "first", 1, "Size 1"), active))
    with store.transaction() as cur:
        cur.execute(
            """UPDATE project_entries SET version=7,
            extra=extra || '{"message_seq":3,"conversation_id":"chat","successor_kind":"overwrite","successor_id":"next"}'::jsonb
            WHERE space_id=%s RETURNING id,update_time""",
            (space,),
        )
        item = cur.fetchone()
        cur.execute(sql.decision_statements(lock=False), (space, True, []))
        snap = cur.fetchone()
        assert snap["version"] == 1
        assert (snap["message_seq"], snap["conversation_id"]) == (3, "chat")
        assert (snap["successor_id"], snap["successor_kind"]) == ("next", "overwrite")
        cur.execute(
            sql.update_decision(store.schema_name),
            ("Size 2", None, item["id"], 0, item["update_time"], 2),
        )
        cur.execute(sql.decision_statements(lock=True), (space, True, []))
        assert cur.fetchone()["version"] == 2
