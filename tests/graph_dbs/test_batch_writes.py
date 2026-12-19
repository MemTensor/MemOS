"""Batch writes must signal failures before callers acknowledge memory IDs."""

import json
import uuid

from copy import deepcopy
from unittest.mock import MagicMock, Mock

import pytest

from memos.exceptions import MemoryError as MemOSMemoryError
from memos.exceptions import VectorDBError
from memos.graph_dbs.neo4j import Neo4jGraphDB
from memos.graph_dbs.neo4j_community import Neo4jCommunityGraphDB
from memos.graph_dbs.polardb import PolarDBGraphDB
from memos.graph_dbs.postgres import PostgresGraphDB


def _store(backend):
    db = backend.__new__(backend)
    db.config = MagicMock(use_multi_db=False, user_name="demo")
    db.db_name = "demo"
    db.driver = MagicMock()
    db.vec_db = MagicMock()
    db._get_conn = MagicMock()
    db._get_connection = MagicMock()
    return db


def _node():
    return {"id": str(uuid.uuid4()), "memory": "test", "metadata": {"embedding": [0.1, 0.2]}}


@pytest.mark.parametrize(
    "backend", [Neo4jGraphDB, Neo4jCommunityGraphDB, PolarDBGraphDB, PostgresGraphDB]
)
def test_preparation_error_aborts_entire_batch_before_io(backend):
    db = _store(backend)
    good = _node()
    good["metadata"].update(sources=[{"type": "text"}], usage=[{"count": 1}])
    original = deepcopy(good)
    bad = _node()
    bad["metadata"]["embedding"] = ["not-a-number"]
    with pytest.raises(MemOSMemoryError, match=bad["id"]) as caught:
        db.add_nodes_batch([good, bad], user_name="demo")

    assert good == original
    assert isinstance(caught.value.__cause__, ValueError)
    db.driver.session.assert_not_called()
    db.vec_db.add.assert_not_called()
    db._get_connection.assert_not_called()
    db._get_conn.assert_not_called()


@pytest.mark.parametrize(
    "backend", [Neo4jGraphDB, Neo4jCommunityGraphDB, PolarDBGraphDB, PostgresGraphDB]
)
def test_missing_id_does_not_mask_preparation_error(backend):
    db = _store(backend)
    with pytest.raises(MemOSMemoryError, match="unknown") as caught:
        db.add_nodes_batch([_node(), {"memory": "missing id"}], user_name="demo")
    assert isinstance(caught.value.__cause__, KeyError | ValueError)
    db.driver.session.assert_not_called()
    db.vec_db.add.assert_not_called()


def test_community_missing_memory_reports_the_node_id():
    db = _store(Neo4jCommunityGraphDB)
    with pytest.raises(MemOSMemoryError, match="missing-memory"):
        db.add_nodes_batch([_node(), {"id": "missing-memory"}])
    db.driver.session.assert_not_called()
    db.vec_db.add.assert_not_called()


@pytest.mark.parametrize("multi_db, user", [(True, "demo"), (False, None)])
def test_community_rejects_invalid_tenant_configuration_before_writes(multi_db, user):
    db = _store(Neo4jCommunityGraphDB)
    db.config.use_multi_db = multi_db
    db.config.user_name = user
    with pytest.raises(MemOSMemoryError, match="Neo4j Community"):
        db.add_nodes_batch([_node()])
    db.driver.session.assert_not_called()
    db.vec_db.add.assert_not_called()


@pytest.mark.parametrize("backend", [Neo4jGraphDB, Neo4jCommunityGraphDB])
def test_single_node_sources_round_trip_without_double_encoding(backend):
    db = _store(backend)
    source = {"type": "text", "content": "example"}
    metadata = {"sources": [source, json.dumps(source)]}
    original = deepcopy(metadata)
    db.add_node(id="node", memory="example", metadata=metadata)
    session = db.driver.session.return_value.__enter__.return_value
    stored = session.run.call_args.kwargs["metadata"]
    parsed = db._parse_node({"id": "node", "memory": "example", **stored})
    assert parsed["metadata"]["sources"] == [source, source]
    assert metadata == original


@pytest.mark.parametrize("backend", [Neo4jGraphDB, Neo4jCommunityGraphDB])
def test_neo4j_surfaces_deferred_write_failure(backend):
    db = _store(backend)
    session = db.driver.session.return_value.__enter__.return_value
    session.run.return_value.consume.side_effect = TimeoutError("deferred failure")
    with pytest.raises(TimeoutError, match="deferred failure"):
        db.add_nodes_batch([_node()])
    db.vec_db.add.assert_not_called()
    db.vec_db.delete.assert_not_called()


@pytest.mark.parametrize("status_fails", [False, True])
def test_community_vector_failure_is_reported_even_if_status_write_fails(status_fails):
    db = _store(Neo4jCommunityGraphDB)
    db.vec_db.add.side_effect = TimeoutError("vector write")
    session = db.driver.session.return_value.__enter__.return_value
    result = Mock()
    result.counters.properties_set = 1
    session.run.return_value.consume.side_effect = [
        Mock(),
        TimeoutError("status write") if status_fails else result,
    ]
    node = _node()
    with pytest.raises(VectorDBError) as caught:
        db.add_nodes_batch([node])
    assert caught.value.__cause__ is db.vec_db.add.side_effect
    assert session.run.call_args_list[0].kwargs["nodes"][0]["metadata"]["vector_sync"] == "pending"
    assert session.run.call_args.kwargs["status"] == "failed"
    db.vec_db.delete.assert_not_called()


def test_community_commits_graph_before_vectors_and_only_confirms_embedded_nodes():
    db = _store(Neo4jCommunityGraphDB)
    session = db.driver.session.return_value.__enter__.return_value
    node = _node()
    node["metadata"]["info"] = {"id": "other", "memory": "stale", "vector_sync": "failed"}
    other = _node()
    other["metadata"].clear()
    events = []
    result = Mock()
    result.counters.properties_set = 1

    def consume():
        events.append("graph")
        return result

    session.run.return_value.consume.side_effect = consume
    db.vec_db.add.side_effect = lambda items: events.append("vectors")
    db.add_nodes_batch([node, other], user_name="tenant")

    assert events == ["graph", "vectors", "graph"]
    first, last = session.run.call_args_list
    embedded, skipped = first.kwargs["nodes"]
    assert embedded["metadata"]["user_name"] == last.kwargs["user_name"] == "tenant"
    assert "id" not in embedded["metadata"]
    assert "memory" not in embedded["metadata"]
    assert embedded["metadata"]["vector_sync"] == "pending"
    assert skipped["metadata"]["vector_sync"] == "skipped"
    (item,) = db.vec_db.add.call_args.args[0]
    assert item.id == node["id"]
    assert item.payload["memory"] == node["memory"]
    assert item.payload["vector_sync"] == "success"
    assert last.kwargs["status"] == "success"
    assert last.kwargs["updates"] == [{"id": node["id"], "updated_at": embedded["updated_at"]}]


def test_community_without_embeddings_only_writes_graph():
    db = _store(Neo4jCommunityGraphDB)
    session = db.driver.session.return_value.__enter__.return_value
    node = _node()
    node["metadata"].clear()
    db.add_nodes_batch([node])
    session.run.return_value.consume.assert_called_once()
    db.vec_db.add.assert_not_called()


@pytest.mark.parametrize("backend", [Neo4jGraphDB, Neo4jCommunityGraphDB])
def test_malformed_sources_do_not_turn_into_individual_characters(backend):
    db = _store(backend)
    node = _node()
    node["metadata"]["sources"] = "not a list"
    with pytest.raises(MemOSMemoryError, match=node["id"]):
        db.add_nodes_batch([node])
    db.driver.session.assert_not_called()


@pytest.mark.parametrize("backend", [Neo4jGraphDB, Neo4jCommunityGraphDB])
def test_retry_encodes_sources_once_without_changing_input(backend):
    db = _store(backend)
    session = db.driver.session.return_value.__enter__.return_value
    summary = Mock()
    summary.counters.properties_set = 1
    session.run.return_value.consume.side_effect = [TimeoutError(), summary, summary]
    node = _node()
    source = {"type": "text", "content": "example"}
    node["metadata"]["sources"] = [source]
    original = deepcopy(node)
    with pytest.raises(TimeoutError):
        db.add_nodes_batch([node])
    db.add_nodes_batch([node])
    assert node == original
    for write in session.run.call_args_list[:2]:
        (encoded,) = write.kwargs["nodes"][0]["metadata"]["sources"]
        assert json.loads(encoded) == source


@pytest.mark.parametrize("last_has_embedding", [True, False])
def test_community_duplicate_ids_use_last_row_for_graph_and_vector(last_has_embedding):
    db = _store(Neo4jCommunityGraphDB)
    session = db.driver.session.return_value.__enter__.return_value
    session.run.return_value.consume.return_value.counters.properties_set = 1
    first, last = _node(), _node()
    last.update(id=first["id"], memory="replacement")
    last["metadata"] = {"embedding": [0.7, 0.8]} if last_has_embedding else {}
    db.add_nodes_batch([first, last])

    (stored,) = session.run.call_args_list[0].kwargs["nodes"]
    assert stored["memory"] == "replacement"
    if last_has_embedding:
        (vector,) = db.vec_db.add.call_args.args[0]
        assert vector.vector == [0.7, 0.8]
        assert vector.payload["memory"] == "replacement"
        assert len(session.run.call_args.kwargs["updates"]) == 1
    else:
        assert stored["metadata"]["vector_sync"] == "skipped"
        db.vec_db.add.assert_not_called()


@pytest.mark.parametrize("conflict", [False, True])
def test_community_does_not_acknowledge_unconfirmed_vector_status(conflict):
    db = _store(Neo4jCommunityGraphDB)
    session = db.driver.session.return_value.__enter__.return_value
    result = Mock()
    result.counters.properties_set = 0
    session.run.return_value.consume.side_effect = [
        Mock(),
        result if conflict else TimeoutError("status write"),
    ]
    with pytest.raises(MemOSMemoryError if conflict else TimeoutError):
        db.add_nodes_batch([_node()])
    db.vec_db.add.assert_called_once()
    db.vec_db.delete.assert_not_called()
