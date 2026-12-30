"""Unit tests for the HydraDB graph backend.

The Bolt driver and the vector DB are mocked. An optional live test lives in
``test_hydradb_integration.py`` and skips when HydraDB is not reachable.
"""

import json
import re
import uuid

from typing import Any

import pytest

from memos.configs.graph_db import GraphDBConfigFactory, HydraDBGraphDBConfig
from memos.exceptions import MemoryError
from memos.graph_dbs.factory import GraphStoreFactory
from memos.graph_dbs.hydradb import (
    BATCH_SIZE,
    NODE_UPSERT_QUERY,
    HydraDBGraphDB,
    matches_filter_tree,
    matches_metadata_filters,
    memos_id_to_vertex_id,
)
from memos.vec_dbs.item import VecDBItem


def _vec_config() -> dict[str, Any]:
    return {
        "backend": "qdrant",
        "config": {
            "collection_name": "hydradb_unit",
            "vector_dimension": 3,
            "distance_metric": "cosine",
            "host": "localhost",
            "port": 6333,
        },
    }


def _config(**overrides: Any) -> HydraDBGraphDBConfig:
    raw = {
        "uri": "bolt://127.0.0.1:7687",
        "user": "neo4j",
        "password": "local-development-token-32-bytes",
        "db_name": "default",
        "user_name": "alice",
        "use_multi_db": False,
        "auto_create": False,
        "embedding_dimension": 3,
        "vec_config": _vec_config(),
    }
    raw.update(overrides)
    return HydraDBGraphDBConfig(**raw)


class FakeVec:
    def __init__(self) -> None:
        self.added: list[Any] = []
        self.deleted: list[str] = []
        self.search_result: list[VecDBItem] = []
        self.by_id: dict[str, VecDBItem] = {}

    def add(self, data: list[Any]) -> None:
        self.added.extend(data)
        for item in data:
            self.by_id[item.id] = item

    def upsert(self, data: list[Any]) -> None:
        self.add(data)

    def search(self, query_vector: list[float], top_k: int, filter: dict | None = None) -> list:
        del query_vector, filter
        return list(self.search_result[:top_k])

    def delete(self, ids: list[str]) -> None:
        self.deleted.extend(ids)
        for item_id in ids:
            self.by_id.pop(item_id, None)

    def get_by_id(self, item_id: str) -> VecDBItem | None:
        return self.by_id.get(item_id)

    def get_by_ids(self, ids: list[str]) -> list[VecDBItem]:
        return [self.by_id[item_id] for item_id in ids if item_id in self.by_id]

    def get_by_filter(self, filter: dict[str, Any]) -> list[VecDBItem]:
        del filter
        return list(self.by_id.values())

    def ensure_payload_indexes(self, fields: list[str]) -> None:
        del fields

    def update(self, item_id: str, data: VecDBItem | dict[str, Any]) -> None:
        if isinstance(data, dict):
            self.by_id[item_id] = VecDBItem(**data)
        else:
            self.by_id[item_id] = data


class FakeResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def __iter__(self):
        return iter(self._rows)

    def single(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None


class FakeSession:
    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __enter__(self) -> "FakeSession":
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def begin_transaction(self):
        raise AssertionError("HydraDB rejects Bolt BEGIN/COMMIT/ROLLBACK")

    def run(self, query: str, params: dict[str, Any] | None = None, **kwargs: Any) -> FakeResult:
        parameters = dict(params or {})
        parameters.update(kwargs)
        self.calls.append((query, parameters))
        return FakeResult(self.handler(query, parameters))


class FakeDriver:
    def __init__(self, session: FakeSession) -> None:
        self._session = session
        self.session_kwargs: list[dict[str, Any]] = []

    def session(self, **kwargs: Any) -> FakeSession:
        self.session_kwargs.append(kwargs)
        return self._session


class MemoryScript:
    """Tiny stand-in that understands the queries HydraDBGraphDB sends."""

    def __init__(self) -> None:
        self.nodes: dict[int, dict[str, Any]] = {}
        self.edges: list[tuple[str, str, str]] = []

    def __call__(self, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        compact = " ".join(query.split())
        if compact.startswith("UNWIND $rows AS row MERGE (n {id: row.id})"):
            for row in params["rows"]:
                self.nodes[row["id"]] = row
            return []
        if compact.startswith("MATCH (n {id: $id}) RETURN n.memos_id AS memos_id"):
            row = self.nodes.get(params["id"])
            if row is None:
                return []
            return [{"memos_id": row["memos_id"], "payload": row["payload"]}]
        if compact.startswith("MERGE (a:Memory"):
            rel = compact.split("[:", 1)[1].split("]", 1)[0]
            src = self.nodes[params["src"]]["memos_id"]
            dst = self.nodes[params["dst"]]["memos_id"]
            edge = (src, dst, rel)
            if edge not in self.edges:
                self.edges.append(edge)
            return []
        if "DETACH DELETE n" in compact and compact.startswith("UNWIND $rows"):
            for row in params["rows"]:
                gone = self.nodes.pop(row["id"], None)
                if gone is not None:
                    self.edges = [
                        edge
                        for edge in self.edges
                        if edge[0] != gone["memos_id"] and edge[1] != gone["memos_id"]
                    ]
            return []
        if "RETURN a.memos_id AS src_id" in compact:
            rel = compact.split("[:", 1)[1].split("]", 1)[0]
            edge = (params["src_memos"], params["dst_memos"], rel)
            return [{"src_id": params["src_memos"]}] if edge in self.edges else []
        if "RETURN b.memos_id AS memos_id" in compact:
            rel = compact.split("[:", 1)[1].split("]", 1)[0]
            src = params["memos_id"]
            return [{"memos_id": dst} for s, dst, r in self.edges if s == src and r == rel]
        if "RETURN a.memos_id AS memos_id" in compact and "]->(b:Memory" in compact:
            rel = compact.split("[:", 1)[1].split("]", 1)[0]
            dst = params["memos_id"]
            return [{"memos_id": src} for src, d, r in self.edges if d == dst and r == rel]
        if "RETURN a.memos_id AS source" in compact:
            rel = compact.split("[:", 1)[1].split("]", 1)[0]
            user = params.get("user_name")
            rows = []
            for src, dst, edge_rel in self.edges:
                if edge_rel != rel:
                    continue
                src_row = next(row for row in self.nodes.values() if row["memos_id"] == src)
                dst_row = next(row for row in self.nodes.values() if row["memos_id"] == dst)
                if user and (src_row["user_name"] != user or dst_row["user_name"] != user):
                    continue
                rows.append({"source": src, "target": dst})
            return rows
        if "RETURN count(*) AS count" in compact and "AS memory_type" not in compact:
            matched = self._filter_nodes(compact, params)
            return [{"count": len(matched)}]
        if "count(*) AS count" in compact and "AS memory_type" in compact:
            matched = self._filter_nodes(compact, params)
            counts: dict[str, int] = {}
            for row in matched:
                counts[row["memory_type"]] = counts.get(row["memory_type"], 0) + 1
            return [{"memory_type": key, "count": value} for key, value in counts.items()]
        if "RETURN n.memos_id AS memos_id" in compact:
            matched = self._filter_nodes(compact, params)
            if re.search(r"LIMIT 1\b", compact) and "SKIP" not in compact:
                matched = matched[:1]
            return [self._public(row) for row in matched]
        return []

    def _filter_nodes(self, compact: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        rows = list(self.nodes.values())
        if "n.user_name = $user_name" in compact or "n.user_name = $user_name_0" in compact:
            allowed = {
                value
                for key, value in params.items()
                if key == "user_name" or key.startswith("user_name_")
            }
            rows = [row for row in rows if row["user_name"] in allowed]
        if "{id: $id}" in compact:
            row = self.nodes.get(params.get("id"))
            rows = [row] if row is not None else []
            if params.get("memos_id"):
                rows = [item for item in rows if item["memos_id"] == params["memos_id"]]
            if params.get("user_name"):
                rows = [item for item in rows if item["user_name"] == params["user_name"]]
        for key, value in params.items():
            if key.startswith("eq_"):
                field = None
                needle = f"= ${key}"
                # Field name sits immediately before the parameter placeholder.
                before = compact.split(needle, 1)[0]
                field = before.split("n.")[-1].split()[-1]
                rows = [row for row in rows if row.get(field) == value]
        if "n.memory_type = $memory_type" in compact:
            rows = [row for row in rows if row["memory_type"] == params.get("memory_type")]
        if "n.memory_type = $scope" in compact:
            rows = [row for row in rows if row["memory_type"] == params.get("scope")]
        if "n.status = $status_eq" in compact or "n.status = 'activated'" in compact:
            expected = params.get("status_eq", "activated")
            rows = [row for row in rows if row["status"] == expected]
        if "n.memory_type <> 'WorkingMemory'" in compact:
            rows = [row for row in rows if row["memory_type"] != "WorkingMemory"]
        rows.sort(key=lambda row: row["memos_id"])
        return rows

    @staticmethod
    def _public(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "memos_id": row["memos_id"],
            "memory": row["memory"],
            "user_name": row["user_name"],
            "memory_type": row["memory_type"],
            "status": row["status"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "delete_record_id": row["delete_record_id"],
            "payload": row["payload"],
        }


@pytest.fixture
def script() -> MemoryScript:
    return MemoryScript()


@pytest.fixture
def graph(monkeypatch: pytest.MonkeyPatch, script: MemoryScript):
    session = FakeSession(script)
    driver = FakeDriver(session)
    vec = FakeVec()
    monkeypatch.setattr(
        "neo4j.GraphDatabase.driver",
        lambda *args, **kwargs: driver,
    )
    monkeypatch.setattr(
        "memos.graph_dbs.hydradb.VecDBFactory.from_config",
        lambda config: vec,
    )
    store = HydraDBGraphDB(_config())
    store._vec = vec  # type: ignore[attr-defined]
    store._session = session  # type: ignore[attr-defined]
    store._driver_fake = driver  # type: ignore[attr-defined]
    return store


def test_vertex_id_is_stable_non_negative_63_bit() -> None:
    first = memos_id_to_vertex_id("11111111-1111-4111-8111-111111111111")
    assert first == memos_id_to_vertex_id("11111111-1111-4111-8111-111111111111")
    assert first != memos_id_to_vertex_id("22222222-2222-4222-8222-222222222222")
    assert 0 <= first < 2**63


def test_config_requires_user_name_and_rejects_multi_db() -> None:
    with pytest.raises(ValueError, match="user_name"):
        _config(user_name="")
    with pytest.raises(ValueError, match="use_multi_db"):
        _config(use_multi_db=True)
    with pytest.raises(ValueError, match="auto_create"):
        _config(auto_create=True)


def test_factory_registers_hydradb(monkeypatch: pytest.MonkeyPatch, script: MemoryScript) -> None:
    session = FakeSession(script)
    driver = FakeDriver(session)
    monkeypatch.setattr("neo4j.GraphDatabase.driver", lambda *args, **kwargs: driver)
    monkeypatch.setattr(
        "memos.graph_dbs.hydradb.VecDBFactory.from_config",
        lambda config: FakeVec(),
    )
    assert "hydradb" in GraphStoreFactory.backend_to_class
    config = GraphDBConfigFactory(
        backend="hydradb",
        config={
            "uri": "bolt://127.0.0.1:7687",
            "user": "neo4j",
            "password": "token",
            "db_name": "default",
            "user_name": "alice",
            "vec_config": _vec_config(),
        },
    )
    store = GraphStoreFactory.from_config(config)
    assert isinstance(store, HydraDBGraphDB)
    assert store.get_memory_count("WorkingMemory") == 0
    assert driver.session_kwargs[0]["database"] == "default"


def test_add_node_maps_uuid_and_uses_unwind_merge(graph: HydraDBGraphDB) -> None:
    memos_id = str(uuid.uuid4())
    graph.add_node(
        memos_id,
        "hello hydra",
        {
            "memory_type": "WorkingMemory",
            "status": "activated",
            "embedding": [0.1, 0.2, 0.3],
            "tags": ["graph", "memory"],
            "info": {"topic": "db"},
        },
    )

    upserts = [call for call in graph._session.calls if call[0] == NODE_UPSERT_QUERY]  # type: ignore[attr-defined]
    assert len(upserts) == 1
    row = upserts[0][1]["rows"][0]
    assert row["id"] == memos_id_to_vertex_id(memos_id)
    assert isinstance(row["id"], int)
    assert row["memos_id"] == memos_id
    assert row["user_name"] == "alice"
    assert row["memory"] == "hello hydra"
    payload = json.loads(row["payload"])
    assert payload["tags"] == ["graph", "memory"]
    assert payload["topic"] == "db"
    assert "embedding" not in payload
    assert graph._vec.added[0].id == memos_id  # type: ignore[attr-defined]
    assert graph._vec.added[0].payload["vector_sync"] == "success"  # type: ignore[attr-defined]
    assert graph._driver_fake.session_kwargs[0]["database"] == "default"  # type: ignore[attr-defined]
    assert all("BEGIN" not in query for query, _params in graph._session.calls)  # type: ignore[attr-defined]


def test_add_node_rejects_integer_id_collision(
    graph: HydraDBGraphDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = str(uuid.uuid4())
    second = str(uuid.uuid4())
    graph.add_node(first, "one", {"memory_type": "WorkingMemory", "embedding": [0.1, 0.2, 0.3]})

    def collided(memos_id: str) -> int:
        del memos_id
        return memos_id_to_vertex_id(first)

    monkeypatch.setattr("memos.graph_dbs.hydradb.memos_id_to_vertex_id", collided)
    with pytest.raises(MemoryError, match="collision"):
        graph.add_node(second, "two", {"memory_type": "WorkingMemory"})


def test_get_node_round_trip_and_user_scope(graph: HydraDBGraphDB) -> None:
    memos_id = str(uuid.uuid4())
    graph.add_node(
        memos_id,
        "scoped",
        {"memory_type": "LongTermMemory", "status": "activated", "key": "coverage"},
        user_name="alice",
    )
    found = graph.get_node(memos_id, user_name="alice")
    assert found is not None
    assert found["id"] == memos_id
    assert found["memory"] == "scoped"
    assert found["metadata"]["key"] == "coverage"
    assert found["metadata"]["memory_type"] == "LongTermMemory"
    assert "user_name" not in found["metadata"]
    assert graph.get_node(memos_id, user_name="bob") is None


def test_metadata_filters_that_hydradb_cannot_express() -> None:
    node = {
        "id": "n1",
        "memory": "alpha beta",
        "metadata": {"key": "coverage", "tags": ["uav", "energy"], "confidence": 90},
    }
    assert matches_metadata_filters(
        node,
        [
            {"field": "key", "op": "in", "value": ["coverage", "other"]},
            {"field": "tags", "op": "contains", "value": ["energy"]},
            {"field": "confidence", "op": ">=", "value": 80},
        ],
    )
    assert not matches_metadata_filters(
        node, [{"field": "tags", "op": "contains", "value": ["reward"]}]
    )
    assert matches_filter_tree(
        node,
        {"or": [{"key": "missing"}, {"memory": {"like": "beta"}}]},
    )


def test_get_by_metadata_applies_in_and_contains_client_side(graph: HydraDBGraphDB) -> None:
    first = str(uuid.uuid4())
    second = str(uuid.uuid4())
    graph.add_node(
        first,
        "one",
        {
            "memory_type": "LongTermMemory",
            "status": "activated",
            "key": "coverage",
            "tags": ["uav"],
        },
    )
    graph.add_node(
        second,
        "two",
        {
            "memory_type": "LongTermMemory",
            "status": "activated",
            "key": "energy",
            "tags": ["power"],
        },
    )
    ids = graph.get_by_metadata(
        [
            {"field": "key", "op": "in", "value": ["coverage"]},
            {"field": "memory_type", "op": "=", "value": "LongTermMemory"},
            {"field": "tags", "op": "contains", "value": ["uav"]},
        ],
        user_name="alice",
    )
    assert ids == [first]
    queries = " ".join(query for query, _params in graph._session.calls)  # type: ignore[attr-defined]
    assert " IN " not in queries
    assert "CONTAINS" not in queries


def test_search_by_embedding_uses_vec_db(graph: HydraDBGraphDB) -> None:
    memos_id = str(uuid.uuid4())
    graph._vec.search_result = [VecDBItem(id=memos_id, vector=[0.1, 0.2, 0.3], score=0.9)]  # type: ignore[attr-defined]
    hits = graph.search_by_embedding([0.1, 0.2, 0.3], top_k=3, user_name="alice")
    assert hits == [{"id": memos_id, "score": 0.9}]


def test_search_by_fulltext_is_a_bounded_substring_scan(graph: HydraDBGraphDB) -> None:
    matched = str(uuid.uuid4())
    other = str(uuid.uuid4())
    graph.add_node(
        matched,
        "HydraDB keeps the graph in object storage",
        {"memory_type": "LongTermMemory", "status": "activated"},
    )
    graph.add_node(
        other,
        "unrelated note",
        {"memory_type": "LongTermMemory", "status": "activated"},
    )
    hits = graph.search_by_fulltext(
        ["object", "storage"],
        top_k=5,
        scope="LongTermMemory",
        status="activated",
        user_name="alice",
    )
    assert [hit["id"] for hit in hits] == [matched]
    assert hits[0]["score"] == 1.0


def test_add_edge_is_idempotent_merge_of_a_real_type(
    graph: HydraDBGraphDB, script: MemoryScript
) -> None:
    source = str(uuid.uuid4())
    target = str(uuid.uuid4())
    graph.add_node(source, "parent", {"memory_type": "LongTermMemory"})
    graph.add_node(target, "child", {"memory_type": "LongTermMemory"})
    graph.add_edge(source, target, "PARENT", user_name="alice")
    graph.add_edge(source, target, "PARENT", user_name="alice")
    assert script.edges == [(source, target, "PARENT")]
    assert graph.edge_exists(source, target, "PARENT", user_name="alice") is True
    assert graph.get_neighbors(source, "PARENT", direction="out", user_name="alice") == [target]
    missing = str(uuid.uuid4())
    before = len(script.edges)
    graph.add_edge(source, missing, "FOLLOWS", user_name="alice")
    assert len(script.edges) == before


def test_batch_upsert_chunks_at_the_admission_limit(graph: HydraDBGraphDB) -> None:
    nodes = [
        {
            "id": str(uuid.uuid4()),
            "memory": f"m-{index}",
            "metadata": {"memory_type": "WorkingMemory", "status": "activated"},
        }
        for index in range(BATCH_SIZE + 1)
    ]
    graph.add_nodes_batch(nodes, user_name="alice")
    upserts = [
        params["rows"] for query, params in graph._session.calls if query == NODE_UPSERT_QUERY
    ]  # type: ignore[attr-defined]
    assert [len(chunk) for chunk in upserts] == [BATCH_SIZE, 1]


def test_grouped_counts_and_remove_oldest(graph: HydraDBGraphDB) -> None:
    older = str(uuid.uuid4())
    newer = str(uuid.uuid4())
    graph.add_node(
        older,
        "old",
        {
            "memory_type": "WorkingMemory",
            "status": "activated",
            "updated_at": "2020-01-01T00:00:00",
        },
    )
    graph.add_node(
        newer,
        "new",
        {
            "memory_type": "WorkingMemory",
            "status": "activated",
            "updated_at": "2024-01-01T00:00:00",
        },
    )
    counts = graph.get_grouped_counts(["memory_type"], user_name="alice")
    assert counts == [{"memory_type": "WorkingMemory", "count": 2}]
    graph.remove_oldest_memory("WorkingMemory", keep_latest=1, user_name="alice")
    remaining = graph.get_all_memory_items("WorkingMemory", user_name="alice")
    assert [item["id"] for item in remaining] == [newer]


def test_update_preserves_managed_lifecycle(graph: HydraDBGraphDB) -> None:
    memos_id = str(uuid.uuid4())
    graph.add_node(
        memos_id,
        "status",
        {
            "memory_type": "LongTermMemory",
            "status": "activated",
            "_memos_dream_lifecycle_v1": {"version": 1, "protect_archived_status": True},
        },
    )
    graph.update_node(memos_id, {"status": "archived"}, user_name="alice")
    found = graph.get_node(memos_id, user_name="alice")
    assert found is not None
    assert found["metadata"]["status"] == "activated"
    assert found["metadata"]["_memos_dream_lifecycle_v1"]["protect_archived_status"] is True


def test_explicit_transaction_api_is_not_used(graph: HydraDBGraphDB) -> None:
    graph.get_memory_count("WorkingMemory", user_name="alice")
    session = graph._session  # type: ignore[attr-defined]
    session.begin_transaction = lambda: (_ for _ in ()).throw(  # type: ignore[method-assign]
        AssertionError("begin_transaction")
    )
    assert graph.node_not_exist("WorkingMemory", user_name="alice") is True
