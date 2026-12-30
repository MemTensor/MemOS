"""Optional checks against a real HydraDB node.

Skipped unless Bolt is reachable. Vectors use embedded Qdrant and a fixed
8-float embedder, so no model key is required.

    docker run ... ghcr.io/hydra-db/hydradb:latest
    pytest tests/graph_dbs/test_hydradb_integration.py -q
"""

import os
import socket
import uuid

import pytest

from memos.configs.graph_db import GraphDBConfigFactory
from memos.graph_dbs.factory import GraphStoreFactory


def _bolt_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=2):
            return True
    except OSError:
        return False


HOST = os.getenv("HYDRADB_HOST", "127.0.0.1")
PORT = int(os.getenv("HYDRADB_PORT", "7687"))
pytestmark = pytest.mark.skipif(
    not _bolt_open(HOST, PORT),
    reason=f"HydraDB Bolt is not reachable at {HOST}:{PORT}",
)


def _embed(text: str, dim: int = 8) -> list[float]:
    values = [((ord(char) % 97) / 48.0) - 1.0 for char in text]
    if len(values) < dim:
        values.extend([0.0] * (dim - len(values)))
    return values[:dim]


@pytest.fixture
def graph(tmp_path):
    user_name = f"it-{uuid.uuid4().hex[:8]}"
    config = GraphDBConfigFactory(
        backend="hydradb",
        config={
            "uri": os.getenv("HYDRADB_URI", f"bolt://{HOST}:{PORT}"),
            "user": os.getenv("HYDRADB_USER", "neo4j"),
            "password": os.getenv("HYDRADB_TOKEN", "local-development-token-32-bytes"),
            "db_name": os.getenv("HYDRADB_GRAPH_ID", "default"),
            "user_name": user_name,
            "use_multi_db": False,
            "auto_create": False,
            "embedding_dimension": 8,
            "vec_config": {
                "backend": "qdrant",
                "config": {
                    "path": str(tmp_path / "qdrant"),
                    "collection_name": "hydradb_it",
                    "vector_dimension": 8,
                    "distance_metric": "cosine",
                },
            },
        },
    )
    store = GraphStoreFactory.from_config(config)
    store.clear()
    yield store
    store.clear()


def test_write_link_and_recall(graph) -> None:
    parent = str(uuid.uuid4())
    child = str(uuid.uuid4())
    graph.add_node(
        parent,
        "object storage graph",
        {
            "memory_type": "LongTermMemory",
            "status": "activated",
            "key": "storage",
            "tags": ["s3"],
            "embedding": _embed("object storage graph"),
        },
    )
    graph.add_node(
        child,
        "external vectors",
        {
            "memory_type": "LongTermMemory",
            "status": "activated",
            "key": "vectors",
            "tags": ["qdrant"],
            "embedding": _embed("external vectors"),
        },
    )
    graph.add_edge(parent, child, "PARENT")
    graph.add_edge(parent, child, "PARENT")

    loaded = graph.get_node(parent)
    assert loaded is not None
    assert loaded["memory"] == "object storage graph"
    assert loaded["metadata"]["key"] == "storage"
    assert graph.get_neighbors(parent, "PARENT") == [child]
    assert graph.edge_exists(parent, child, "PARENT") is True

    ids = graph.get_by_metadata(
        [
            {"field": "key", "op": "in", "value": ["storage"]},
            {"field": "memory_type", "op": "=", "value": "LongTermMemory"},
        ]
    )
    assert ids == [parent]

    hits = graph.search_by_embedding(_embed("object storage graph"), top_k=2)
    assert hits and hits[0]["id"] == parent

    keyword = graph.search_by_fulltext(["object"], top_k=2, scope="LongTermMemory")
    assert [hit["id"] for hit in keyword] == [parent]

    graph.delete_node(child)
    assert graph.get_node(child) is None
    assert graph.edge_exists(parent, child, "PARENT") is False
