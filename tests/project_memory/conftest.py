"""项目记忆用例的公共清理：删掉 Postgres 用例建的临时 schema。"""

import os

import pytest

from tests.project_memory.helpers import drop_test_dbs, project_db_on


@pytest.fixture(autouse=True)
def _drop_postgres_schemas():
    yield
    drop_test_dbs()


@pytest.fixture
def project_db(add_store):
    """与生产一样的 project_dbs 存储，建在 `add_store`（用例模块提供）装好的 schema 上。"""
    db = project_db_on(os.environ["PG_TEST_DSN"], add_store.schema_name)
    yield db
    db.close()
