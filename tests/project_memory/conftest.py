"""项目记忆用例的公共夹具。"""

import json
import os

from types import SimpleNamespace

import pytest

from tests.project_memory.helpers import project_db_on


@pytest.fixture
def project_db(add_store):
    """与生产一样的 project_dbs 存储，建在 `add_store`（用例模块提供）装好的 schema 上。"""
    db = project_db_on(os.environ["PG_TEST_DSN"], add_store.schema_name)
    yield db
    db.close()


@pytest.fixture
def mock_add_json(monkeypatch):
    """Keep mock-cursor tests independent of the optional PostgreSQL driver."""
    from memos.project_memory import add_acceptance, add_store
    from memos.project_memory.add_queue.steps import common, entries

    def bind(value):
        # Model Json.adapted and catch non-serializable payloads before the mock write.
        return SimpleNamespace(adapted=json.loads(json.dumps(value)))

    for module in (add_acceptance, add_store, common, entries):
        monkeypatch.setattr(module, "json_value", bind)
