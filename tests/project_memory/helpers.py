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


def drain(db, steps, *, lease_seconds: int = 600, limit: int = 200) -> int:
    """Run claimable Add jobs as the queue's Workers do, earliest stage first, until none is
    left; returns how many stage runs happened (failed ones included)."""
    from datetime import timedelta

    from memos.project_memory.add_queue import Worker

    lease = timedelta(seconds=lease_seconds)
    workers = sorted((Worker(db, step, 1, lease) for step in steps), key=lambda w: w.step.stage)
    runs = 0
    while runs < limit:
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
