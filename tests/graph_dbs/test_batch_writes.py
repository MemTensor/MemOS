"""Batch writes must signal failures before callers acknowledge memory IDs."""

import uuid

from unittest.mock import MagicMock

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
    bad = _node()
    bad["metadata"]["embedding"] = ["not-a-number"]
    with pytest.raises(MemOSMemoryError) as caught:
        db.add_nodes_batch([_node(), bad], user_name="demo")

    assert isinstance(caught.value.__cause__, ValueError)
    db.driver.session.assert_not_called()
    db.vec_db.add.assert_not_called()
    db._get_connection.assert_not_called()
    db._get_conn.assert_not_called()


def test_community_missing_field_does_not_silently_drop_a_node():
    db = _store(Neo4jCommunityGraphDB)
    with pytest.raises(MemOSMemoryError):
        db.add_nodes_batch([_node(), {"id": "missing-memory"}])
    db.driver.session.assert_not_called()
    db.vec_db.add.assert_not_called()


@pytest.mark.parametrize("backend", [Neo4jGraphDB, Neo4jCommunityGraphDB])
def test_neo4j_surfaces_deferred_write_failure(backend):
    db = _store(backend)
    session = db.driver.session.return_value.__enter__.return_value
    tx = session.begin_transaction.return_value.__enter__.return_value
    writer = tx if backend is Neo4jCommunityGraphDB else session
    writer.run.return_value.consume.side_effect = TimeoutError("deferred failure")
    with pytest.raises(TimeoutError, match="deferred failure"):
        db.add_nodes_batch([_node()])
    db.vec_db.add.assert_not_called()
    tx.commit.assert_not_called()


def test_community_vector_failure_prevents_graph_commit():
    db = _store(Neo4jCommunityGraphDB)
    db.vec_db.add.side_effect = TimeoutError("vector write")
    session = db.driver.session.return_value.__enter__.return_value
    transaction = session.begin_transaction.return_value
    with pytest.raises(VectorDBError) as caught:
        db.add_nodes_batch([_node()])
    assert isinstance(caught.value.__cause__, TimeoutError)
    transaction.__enter__.return_value.commit.assert_not_called()
    assert transaction.__exit__.call_args.args[0] is VectorDBError


@pytest.mark.parametrize("embedded", [False, True])
def test_community_commits_graph_and_only_writes_present_vectors(embedded):
    db = _store(Neo4jCommunityGraphDB)
    session = db.driver.session.return_value.__enter__.return_value
    tx = session.begin_transaction.return_value.__enter__.return_value
    node = _node()
    if not embedded:
        node["metadata"].clear()
    db.add_nodes_batch([node])

    tx.run.return_value.consume.assert_called_once()
    tx.commit.assert_called_once()
    metadata = tx.run.call_args.kwargs["nodes"][0]["metadata"]
    if embedded:
        db.vec_db.add.assert_called_once()
        assert db.vec_db.add.call_args.args[0][0].id == node["id"]
        assert metadata["vector_sync"] == "success"
    else:
        db.vec_db.add.assert_not_called()
        assert metadata["vector_sync"] == "skipped"
