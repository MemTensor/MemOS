"""项目记忆用例的公共工具：清掉插件钩子、建表、连到已装好的 schema。"""

from __future__ import annotations


def reset_project_hooks() -> None:
    """单实现钩子全局只能有一个回调：重复装配前先清掉。"""
    from memos.plugins.hook_defs import H
    from memos.plugins.hooks import _hooks

    for name in [v for k, v in vars(H).items() if k.startswith("PROJECT_MEMORY_")]:
        _hooks.pop(name, None)


def project_db_on(dsn: str, schema: str, *, maxconn: int = 4):
    """连到 `dsn` 所指数据库里 Add 存储已装好的 `schema` 的 PostgresProjectDB，与生产同一套表
    （调用方负责 close）。"""
    from psycopg2.extensions import parse_dsn

    from memos.configs.project_db import PostgresProjectDBConfig
    from memos.project_dbs.postgres import PostgresProjectDB

    params = parse_dsn(dsn)
    return PostgresProjectDB(
        PostgresProjectDBConfig(
            schema_name=schema,
            embedding_dimension=3,
            text_search_parser="simple",
            host=params.get("host", "localhost"),
            port=int(params.get("port", 5432)),
            user=params.get("user", "postgres"),
            password=params.get("password", ""),
            db_name=params.get("dbname", "postgres"),
            minconn=1,
            maxconn=maxconn,
        )
    )


def install_project_schema(config: dict) -> None:
    """按 PostgresAddStore 的配置建好 project_dbs 的表（Add 存储自己不再建这些表）。"""
    import psycopg2

    from psycopg2 import sql

    from memos.project_dbs.postgres import install_schema, render_ddl

    schema = config["schema_name"]
    ddl = render_ddl(
        int(config.get("embedding_dimension", 1024)),
        config.get("text_search_parser") or "simple",
        schema=schema,
    )
    conn = psycopg2.connect(config["dsn"])
    try:
        with conn, conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
            install_schema(cur, ddl, schema)
    finally:
        conn.close()


def add_store_on(config: dict):
    """建好表后返回 PostgresAddStore，连接池与生产一样取自 PostgresProjectDB（用完 store.pool.closeall()）。"""
    from memos.project_memory.add_store import PostgresAddStore

    install_project_schema(config)
    pool = project_db_on(config["dsn"], config["schema_name"]).pool
    return PostgresAddStore(config, pool=pool)


def model_hub():
    """A ModelHub double: the test configures `write`, and `judge` answers no question (so no
    draft is filtered as a preference unless the test asks for it)."""
    from unittest.mock import Mock

    hub = Mock()
    hub.judge.return_value = {}
    return hub


def drain(db, steps, *, lease_seconds: int = 600, limit: int = 200) -> int:
    """Run claimable Add jobs as the queue's Workers do, earliest stage first, until none is
    left; returns how many stage runs happened (failed ones included)."""
    from datetime import timedelta

    from memos.project_memory.add_queue import Worker

    lease = timedelta(seconds=lease_seconds)
    workers = sorted((Worker(db, step, 1, lease) for step in steps), key=lambda w: w.step.stage)
    runs = 0
    while runs < limit:
        # The helper plays the clock forward: a retry that waits for next_retry_time is due
        # on the next loop, as it would be once the delay passed.
        with db._tx() as cur:
            cur.execute(
                f"UPDATE {db.schema}.add_jobs SET next_retry_time = NULL "
                "WHERE next_retry_time IS NOT NULL"
            )
        for worker in workers:
            job = db.claim_job(worker.step.stage, lease)
            if job is not None:
                worker.run_job(job)
                runs += 1
                break
        else:
            return runs
    raise AssertionError("Add jobs kept running")


def task_status(add_store, project_db, task_id):
    """一个任务的状态，和服务的读法一样：按 task_id 读 project_dbs 里的 jobs。"""
    from memos.project_memory.add_view import RelationalProjectView
    from memos.project_memory.service import ProjectMemoryService

    service = ProjectMemoryService(RelationalProjectView(add_store), project_db)
    return service.task_status(task_id)


def insert_message(
    cursor,
    project_id: str,
    conversation_key: str,
    message_id: str,
    message_seq: int,
    role: str,
    content: str,
    *,
    turn_seq: int | None = None,
    chat_time=None,
    accept_time=None,
    task_id: str = "task",
    agent_id: str | None = None,
    tool_calls: list | None = None,
    tool_call_id: str | None = None,
    attachments: list | None = None,
    schema: str = "",
) -> None:
    """Store one message the way acceptance does: as the rows of its fields (Add 04).

    Times default to the database clock; turn_seq defaults to message_seq.
    """
    from datetime import datetime, timezone

    from memos.project_dbs.postgres import insert_message_rows
    from memos.project_memory.add_rows import message_rows

    if chat_time is None or accept_time is None:
        cursor.execute("SELECT now() AS now")
        row = cursor.fetchone()
        now = row["now"] if isinstance(row, dict) else row[0]
        chat_time = chat_time or now
        accept_time = accept_time or now
    message = {
        "project_id": project_id,
        "conversation_key": conversation_key,
        "message_id": message_id,
        "message_seq": message_seq,
        "turn_seq": message_seq if turn_seq is None else turn_seq,
        "role": role,
        "agent_id": agent_id,
        "content": content,
        "tool_calls": tool_calls,
        "tool_call_id": tool_call_id,
        "attachments": attachments or [],
        "chat_time": chat_time if chat_time.tzinfo else chat_time.replace(tzinfo=timezone.utc),
        "accept_time": accept_time,
        "task_id": task_id,
    }
    assert isinstance(message["chat_time"], datetime)
    insert_message_rows(cursor, message_rows(message), schema)


def review_reply(inputs):
    """Approve synthetic experiences for tests of other stages."""
    reviews = []
    for draft in inputs["drafts"]:
        reviews.append(
            {
                "draft_id": draft["draft_id"],
                "has_reuse_value": "yes",
                "facts_supported": "yes",
                "independently_executable": "yes",
                "scope_consistent": "yes",
                **({"why_check": "yes"} if draft["card"].get("why") else {}),
                "step_checks": [
                    {"step": index, "status": "supported"}
                    for index, _ in enumerate(draft["steps"], 1)
                ],
            }
        )
    return {"reviews": reviews}


def extract_reply(scope, reply):
    """Split one legacy `episode.extract` reply into the per-kind calls.

    Extraction is one call per kind now (and the summary on its own); a hub written for the
    single call answers `episode.summary` with the summary and each kind with its own drafts."""
    if scope == "episode.summary":
        return {"episode_summary": reply.get("episode_summary") or ""}
    kind = scope.rsplit(".", 1)[-1]
    return {"drafts": [d for d in reply.get("drafts") or [] if d.get("kind") == kind]}


def status_reply(inputs, action="active"):
    """Model double for independent Decisions or confirmations of an existing Decision."""
    old = inputs["existing_decisions"]
    target = old[0]["id"] if old and action != "active" else None
    return {
        "actions": [
            {
                "id": row["id"],
                "action": action if target else "active",
                "target_id": target,
                "reason": "confirmed",
            }
            for row in inputs["new_decisions"]
        ]
    }


def active_hub():
    hub = model_hub()
    hub.write.side_effect = lambda scope, prompt, inputs: status_reply(inputs)
    return hub


def plan_new_entries(plan, hub=None, *, history=(), **kwargs):
    """Exercise merge planning against a Space snapshot, without a database fixture."""
    from unittest.mock import MagicMock

    from memos.project_dbs import sql
    from memos.project_memory.add_merge import prepare_merge

    store = MagicMock()
    cur = store.transaction.return_value.__enter__.return_value
    cur.fetchall.side_effect = (
        lambda: list(history)
        if cur.execute.call_args.args[0] == sql.decision_statements(lock=False)
        else []
    )
    return prepare_merge(hub or active_hub(), plan, store=store, **kwargs)
