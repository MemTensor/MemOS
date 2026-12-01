"""SQLite graph backend: metadata and full-text lookups, conditional writes, vector search."""

from __future__ import annotations

import hashlib

import pytest

from memos.configs.graph_db import GraphDBConfigFactory
from memos.graph_dbs.base import ConcurrentUpdateError
from memos.graph_dbs.factory import GraphStoreFactory


DIM = 256


def _embed(text: str) -> list[float]:
    """Character bigrams hashed into DIM buckets: similar texts get similar vectors."""
    vector = [0.0] * DIM
    text = (text or "").lower()
    for gram in [text[i : i + 2] for i in range(len(text) - 1)] or [text]:
        vector[int(hashlib.md5(gram.encode()).hexdigest(), 16) % DIM] += 1.0
    return vector


@pytest.fixture
def db(tmp_path):
    return GraphStoreFactory.from_config(
        GraphDBConfigFactory.model_validate(
            {
                "backend": "sqlite",
                "config": {"db_path": str(tmp_path / "graph.db"), "embedding_dimension": DIM},
            }
        )
    )


def test_sqlite_backend_mirrors_memory_table_and_cas(db):
    assert db.supports_cas
    db.add_node(
        "a",
        "本机整理结果存入单个 SQLite 库，按 space_id 分表",
        {"memory_type": "X", "status": "activated", "tags": ["k1"]},
        user_name="s1",
    )
    db.add_node(
        "b", "向量索引存入 LanceDB", {"memory_type": "X", "status": "activated"}, user_name="s1"
    )
    db.add_node(
        "c",
        "本机整理结果存入单个 SQLite 库",
        {"memory_type": "X", "status": "activated"},
        user_name="s2",
    )

    assert db.get_by_metadata(
        [{"field": "memory_type", "op": "=", "value": "X"}], user_name="s1"
    ) == ["a", "b"]
    assert db.get_by_metadata(
        [{"field": "tags", "op": "contains", "value": "k1"}], user_name="s1"
    ) == ["a"]
    assert [
        h["id"] for h in db.search_by_fulltext(["整理结果怎么存"], scope="X", user_name="s1")
    ] == ["a"]

    node = db.get_node("a", user_name="s1")
    assert node["rev"] == 1
    assert node["memory"].startswith("本机整理结果") and node["metadata"]["memory_type"] == "X"
    assert node["metadata"]["user_name"] == "s1" and node["metadata"]["status"] == "activated"
    db.add_node(
        "a", "改", {"memory_type": "X", "status": "activated"}, user_name="s1", expected_rev=1
    )
    with pytest.raises(ConcurrentUpdateError):
        db.add_node(
            "a", "再改", {"memory_type": "X", "status": "activated"}, user_name="s1", expected_rev=1
        )

    db.delete_node("a", user_name="s1")
    assert db.get_node("a") is None
    assert db.search_by_fulltext(["整理结果"], scope="X", user_name="s1") == []


def test_sqlite_vector_search(db):
    db.add_node(
        "d",
        "决策存储方式",
        {"memory_type": "Y", "status": "activated", "embedding": _embed("决策存储方式")},
        user_name="s1",
    )
    hits = db.search_by_embedding(_embed("存储方式"), top_k=3, scope="Y", user_name="s1")
    assert hits and hits[0]["id"] == "d" and hits[0]["score"] > 0.5
