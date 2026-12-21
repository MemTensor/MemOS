"""Differential and query-plan checks for Add's Topic snapshots."""

import pytest

from memos.project_dbs import sql
from tests.project_memory import test_add_commit


store = test_add_commit.store


def _seed(store, count, size):
    with store.transaction() as cur:
        cur.execute(
            """INSERT INTO topics (id,space_id,topic_name,topic_summary,topic_description,
                         first_chat_time,last_chat_time)
                       SELECT 'topic_'||i,'space','Feature '||i,'Delivery '||i,'Description '||i,now(),now()
                       FROM generate_series(1,%s) i""",
            (count,),
        )
        cur.execute(
            """INSERT INTO project_entries(id,topic_ids,space_id,entry_type,content,chat_time)
                       SELECT 'timeline_'||i||'_'||j, ARRAY['topic_'||i], 'space','timeline',
                         'Progress feature '||i||' change '||j,now()+j*interval '1s'
                       FROM generate_series(1,%s) i,generate_series(1,%s) j""",
            (count, size),
        )
        cur.execute("ANALYZE project_entries; ANALYZE topics")


def _plans(node):
    yield node
    for child in node.get("Plans", []):
        yield from _plans(child)


def test_selected_progress_avoids_pairwise_space_scan(store):
    _seed(store, 1000, 10)
    with store.transaction(readonly=True) as cur:
        cur.execute(
            "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql.add_entries(False),
            ([f"topic_{i + 1}" for i in range(20)], 0, 1),
        )
        plan = cur.fetchone()["QUERY PLAN"][0]["Plan"]
    assert plan["Actual Rows"] == 200
    pairs = sum(n.get("Rows Removed by Join Filter", 0) * n["Actual Loops"] for n in _plans(plan))
    assert pairs < 200 * 10000 // 10


@pytest.mark.parametrize("ids", [None, ["repeat", "shared", "different", "earlier", "archived"]])
def test_add_visibility_matches_reference_even_outside_selected_topics(store, ids):
    _seed(store, 3, 0)
    with store.transaction() as cur:
        cur.execute(
            "INSERT INTO spaces(id,project_id,space_name) VALUES ('foreign','project','Other')"
        )
        cur.execute("""INSERT INTO project_entries(id,topic_ids,space_id,entry_type,status,content,chat_time,extra)
          SELECT id,topics,space,kind,status,body,now()+n*interval '1s',data::jsonb FROM (VALUES
           ('shared','{topic_1,topic_2}'::text[],'space','timeline',0,'do A!',2,'{}'),
           ('decision','{topic_2}','space','decision',0,'doA。',9,'{}'),
           ('mirror','{topic_1}','space','timeline',0,'mirror',3,'{"derived_from":"d"}'),
           ('earlier','{topic_1}','space','timeline',0,'step.',1,'{"episode_id":"e","source_refs":[{"start":1}]}'),
           ('repeat','{topic_1}','space','timeline',0,'s tep',2,'{"episode_id":"e","source_refs":[{"start":1}]}'),
           ('different','{topic_1}','space','timeline',0,'step',2,'{"episode_id":"e","source_refs":[{"start":2}]}'),
           ('again','{topic_1}','space','timeline',0,'step',3,'{"episode_id":"new","source_refs":[{"start":1}]}'),
           ('absent','{topic_1}','space','timeline',0,'step',1,'{"episode_id":"e"}'),
           ('absent2','{topic_1}','space','timeline',0,'step',2,'{"episode_id":"e"}'),
           ('unknown','{topic_1}','space','timeline',0,'step',3,'{}'),
           ('unknown2','{topic_1}','space','timeline',0,'step',3,'{}'),
           ('tie_a','{topic_1}','space','timeline',0,'tie',4,'{"episode_id":"t"}'),
           ('tie_b','{topic_1}','space','timeline',0,'tie',4,'{"episode_id":"t"}'),
           ('archived','{topic_1}','space','experience',1,'step',4,'{}'),
           ('staged','{}','space','decision',0,'step',4,'{}'),
           ('other','{topic_3}','space','decision',0,'step',4,'{}'),
           ('foreign','{topic_1}','foreign','decision',0,'step',4,'{}')
          ) rows(id,topics,space,kind,status,body,n,data)""")
        args = (["topic_1"], 0, 1) + ((ids,) if ids else ())
        reference = f"""SELECT e.id,e.content,e.topic_ids,e.extra,e.status FROM project_entries e
            WHERE e.topic_ids && %s AND e.parent_decision_id IS NULL
            AND (e.status=%s OR (e.entry_type='experience' AND e.status=%s))
            AND {sql._visible_progress("")} {"AND e.id=ANY(%s)" if ids else ""}
            ORDER BY {sql.CHRONOLOGICAL_ORDER} COLLATE "C" """
        cur.execute(reference, args)
        expected = cur.fetchall()
        cur.execute(sql.add_entries(bool(ids)), args)
        actual = [
            {key: r[key] for key in ("id", "content", "topic_ids", "extra", "status")}
            for r in cur.fetchall()
        ]
    assert actual == expected
    assert {"repeat", "shared", "absent2", "tie_b", "mirror", "staged"}.isdisjoint(
        r["id"] for r in actual
    )
