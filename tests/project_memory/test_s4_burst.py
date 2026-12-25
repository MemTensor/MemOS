"""Simultaneous S4 writes using a real claim, transaction, retry and readback."""

import json
import os

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Lock
from unittest.mock import Mock

import pytest

from memos.project_memory.add_commit import _bind_episode_topics
from memos.project_memory.add_extraction import jsonable
from memos.project_memory.add_queue import Worker
from memos.project_memory.add_store import PostgresAddStore, json_value
from memos.project_memory.entry_hot import queues
from tests.project_memory import test_committed_retrieval as fixture
from tests.project_memory.helpers import drain, project_db_on
from tests.project_memory.test_add_runtime import _runtime
from tests.project_memory.test_decision_s4_targets import create, modify
from tests.project_memory.test_decision_status import stage
from tests.project_memory.test_experience_revisions import change


setup = fixture.setup


def enqueue(store, space, kind, n, *, text=None, card=None):
    key = f"e{n:03}"
    text = text or f"连接池容量调整为 {n + 8} 个连接。"
    plan = stage(store, space, key, 1 if not n else 2, text)
    ep = plan["staging_episode"]
    ep["episode_summary"] = "导出超时，调整数据库连接池容量"
    draft = ep["drafts"][0]
    if kind == "experience":
        draft.update(kind=kind, card=card or change(apply_steps=text)["card"])
        with store.transaction() as cur:
            if not n:
                cur.execute(
                    """INSERT INTO topics (id,space_id,topic_name,topic_summary,topic_description,
                    first_chat_time,last_chat_time) VALUES ('A',%s,'导出超时','连接池配置','',now(),now())""",
                    (space,),
                )
            _bind_episode_topics(cur, [key], "A")
        plan.pop("staging_episode")
        ep["topic_ids"] = ["A"]
        plan.update(
            attachment={"key": f"episode:{key}", "owner": key, "created_topic_ids": []},
            assignments=[{"topic": {"id": "A"}, "episodes": [ep], "overview_done": True}],
            staging=None,
            entry_routes={key: ["A"]},
        )
    with store.transaction() as cur:
        cur.execute(
            "UPDATE add_jobs SET drafts=%s,organize_result=organize_result||%s WHERE episode_id=%s",
            (json_value(jsonable([draft])), json_value({"topic_plan": jsonable(plan)}), key),
        )


def burst(store, db, space, kind, count):
    hub = Mock()
    hub.judge.return_value = {}
    lock = Lock()
    gate = Barrier(count, timeout=30)
    started = 0

    def respond(scope, prompt, inputs, placeholders=None):
        nonlocal started
        if scope == "dec.status":
            old = inputs["existing_decisions"]
            key = inputs["new_decisions"][0]["id"]
            if not old:
                return {"actions": create(old, key)}
            result = {"actions": modify(old, key)}
        else:
            assert scope == "exp.merge"
            item = json.loads(placeholders["{{new_card}}"])
            target = json.loads(placeholders["{{candidates}}"])[0]
            result = [change(target["id"], apply_steps=item["apply_steps"])]
        with lock:
            started += 1
            wave = started <= count
        if wave:
            gate.wait()
        return result

    hub.write.side_effect = respond
    step = _runtime(store, db, hub).steps[-1]
    enqueue(store, space, kind, 0)
    assert drain(db, [step]) == 1
    for n in range(1, count + 1):
        enqueue(store, space, kind, n)
    lease = timedelta(minutes=10)
    with ThreadPoolExecutor(max_workers=count) as pool:
        futures = []
        for _ in range(count):
            job = db.claim_job(step.stage, lease)
            futures.append(pool.submit(Worker(db, step, 1, lease).run_job, job))
        for f in futures:
            f.result()
    reclaims = drain(db, [step], limit=count * 3)
    with store.transaction() as cur:
        cur.execute("SELECT stage, error, organize_result ? 's4_hot' AS pending FROM add_jobs")
        jobs = cur.fetchall()
        cur.execute(
            "SELECT id,status,extra,content FROM project_entries WHERE entry_type=%s", (kind,)
        )
        rows = cur.fetchall()
    assert all(j["stage"] == 5 and not j["pending"] for j in jobs), jobs[:3]
    (active,) = [r for r in rows if r["status"] == 0]
    assert active["extra"]["item_version"] == count + 1
    if kind == "decision":
        assert len(rows) == count + 1 and len({r["content"] for r in rows}) == count + 1
    else:
        assert len(rows) == 1 and len(active["extra"]["history"]) == count
        assert len(active["extra"]["sources"]) == count + 1
    assert not any(s == space for s, _ in queues.holders)
    assert reclaims == started - count == count - 1
    return {
        "writes": count,
        "reclaims": reclaims,
        "model_retries": started - count,
        "version": active["extra"]["item_version"],
    }


@pytest.mark.parametrize("kind", ["decision", "experience"])
def test_contended_edit_has_one_model_retry_per_deferred_operation(setup, kind, monkeypatch):
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", "false")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_PARTIAL", "false")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_STATUS_TOP_K", "0")
    base, _, _, _, space, _ = setup
    dsn = os.environ["PG_TEST_DSN"]
    db = project_db_on(dsn, base.schema_name, maxconn=24)
    try:
        store = PostgresAddStore(
            {"dsn": dsn, "schema_name": base.schema_name, "embedding_dimension": 3}, pool=db.pool
        )
        burst(store, db, space, kind, 8)
    finally:
        db.close()
