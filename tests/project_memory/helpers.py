"""项目记忆用例的公共工具：清掉插件钩子、连到 Add 存储已装好的 schema。"""

from __future__ import annotations


def reset_project_hooks() -> None:
    """单实现钩子全局只能有一个回调：重复装配前先清掉。"""
    from memos.plugins.hook_defs import H
    from memos.plugins.hooks import _hooks

    for name in [v for k, v in vars(H).items() if k.startswith("PROJECT_MEMORY_")]:
        _hooks.pop(name, None)


def project_db_on(dsn: str, schema: str):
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
            maxconn=4,
        )
    )
