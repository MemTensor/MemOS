"""Small HydraDB graph example.

Mirrors the neo4j-community shape: the graph is HydraDB, embeddings live in
Qdrant. This script uses a deterministic local embedder so it does not need an
API key. Start HydraDB first (token and graph id match the local-dev defaults):

    mkdir -p .hydradb/store
    printf '%s\n' 'local-development-token-32-bytes' > .hydradb/auth-token
    chmod 600 .hydradb/auth-token
    # On Linux, the image runs as uid 10001:
    # sudo chown -R 10001:10001 .hydradb/store .hydradb/auth-token
    docker run -d --name hydradb \
      -p 127.0.0.1:7687:7687 -p 127.0.0.1:8443:8443 -p 127.0.0.1:9090:9090 \
      -v "$PWD/.hydradb/store:/data" \
      -v "$PWD/.hydradb/auth-token:/run/secrets/auth-token:ro" \
      -e CLOUD_PROVIDER=local -e LOCAL_PATH=/data \
      -e GRAPH_NAMESPACE=default -e GRAPH_ID=default \
      -e GRAPH_CELL_ID=cell-0 -e GRAPH_CELLS=cell-0 -e GRAPH_NODE_ID=node-0 \
      -e GRAPH_ADVERTISED_BOLT_ADDR=127.0.0.1:7687 \
      -e GRAPH_BOLT_NODE_ADDRESSES=node-0=127.0.0.1:7687 \
      -e GRAPH_AUTH_TOKEN_FILE=/run/secrets/auth-token -e GRAPH_ALLOW_PLAINTEXT=true \
      ghcr.io/hydra-db/hydradb:latest

Then: python examples/basic_modules/hydradb_example.py
"""

import hashlib
import os
import socket
import sys
import tempfile

from memos.configs.graph_db import GraphDBConfigFactory
from memos.graph_dbs.factory import GraphStoreFactory


def embed(text: str, dim: int = 8) -> list[float]:
    """Deterministic unit-ish vector. Not a model embedding."""

    digest = hashlib.sha256(text.encode("utf-8")).digest()
    values: list[float] = []
    while len(values) < dim:
        for byte in digest:
            values.append((byte / 127.5) - 1.0)
            if len(values) == dim:
                break
        digest = hashlib.sha256(digest).digest()
    return values


def bolt_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=2):
            return True
    except OSError:
        return False


def main() -> int:
    host = os.getenv("HYDRADB_HOST", "127.0.0.1")
    port = int(os.getenv("HYDRADB_PORT", "7687"))
    if not bolt_open(host, port):
        print(
            f"HydraDB is not accepting Bolt connections on {host}:{port}. "
            "Start the container described in this file, then run the example again."
        )
        return 2

    qdrant_path = os.getenv("QDRANT_PATH") or tempfile.mkdtemp(prefix="hydradb-qdrant-")
    dim = 8
    config = GraphDBConfigFactory(
        backend="hydradb",
        config={
            "uri": os.getenv("HYDRADB_URI", f"bolt://{host}:{port}"),
            "user": os.getenv("HYDRADB_USER", "neo4j"),
            "password": os.getenv("HYDRADB_TOKEN", "local-development-token-32-bytes"),
            "db_name": os.getenv("HYDRADB_GRAPH_ID", "default"),
            "user_name": os.getenv("HYDRADB_USER_NAME", "hydradb-example"),
            "use_multi_db": False,
            "auto_create": False,
            "embedding_dimension": dim,
            "vec_config": {
                "backend": "qdrant",
                "config": {
                    "path": qdrant_path,
                    "collection_name": "hydradb_example",
                    "vector_dimension": dim,
                    "distance_metric": "cosine",
                },
            },
        },
    )
    graph = GraphStoreFactory.from_config(config)
    graph.clear()

    parent_id = "11111111-1111-4111-8111-111111111111"
    child_id = "22222222-2222-4222-8222-222222222222"
    parent_text = "HydraDB keeps the memory graph in object storage."
    child_text = "Embeddings stay in the configured vector database."
    graph.add_node(
        parent_id,
        parent_text,
        {
            "memory_type": "LongTermMemory",
            "status": "activated",
            "key": "hydradb",
            "tags": ["graph", "storage"],
            "embedding": embed(parent_text, dim),
        },
    )
    graph.add_node(
        child_id,
        child_text,
        {
            "memory_type": "LongTermMemory",
            "status": "activated",
            "key": "vectors",
            "tags": ["qdrant"],
            "embedding": embed(child_text, dim),
        },
    )
    graph.add_edge(parent_id, child_id, "PARENT")

    loaded = graph.get_node(parent_id)
    neighbors = graph.get_neighbors(parent_id, "PARENT", direction="out")
    hits = graph.search_by_embedding(embed(parent_text, dim), top_k=2)
    keyword = graph.search_by_fulltext(["object", "storage"], top_k=2, scope="LongTermMemory")
    print("node", None if loaded is None else loaded["id"])
    print("neighbors", neighbors)
    print("embedding hits", hits)
    print("fulltext hits", keyword)
    print("qdrant path", qdrant_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
