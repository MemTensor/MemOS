"""项目记忆用例的公共夹具。"""

import os

import pytest

from tests.project_memory.helpers import project_db_on


@pytest.fixture
def project_db(add_store):
    """与生产一样的 project_dbs 存储，建在 `add_store`（用例模块提供）装好的 schema 上。"""
    db = project_db_on(os.environ["PG_TEST_DSN"], add_store.schema_name)
    yield db
    db.close()
