"""HydraDB graph backend.

HydraDB stores the graph in S3-compatible object storage and speaks Neo4j Bolt.
It does not store vectors and it does not run Neo4j fulltext indexes, so this
backend keeps embeddings in the configured ``vec_db`` (the same split as
``neo4j-community``).

Compromises, checked against HydraDB 0.5.0 (USING-HYDRADB.md, cypher-compat.md):

* Node ids are caller-supplied non-negative integers. MemOS ids are strings, so
  each id is a stable 63-bit hash stored alongside the original string
  (``memos_id``). A write that hashes onto a different ``memos_id`` raises
  ``MemoryError`` instead of overwriting that node.
* A node with no edge cannot be created with a lone ``CREATE``/``MERGE``.
  Nodes are written with the batch form
  ``UNWIND $rows AS row MERGE (n {id: row.id}) SET n:Memory, ...``.
  Batches are capped at 1000 rows (the server rejects more than 1024).
* Bolt ``BEGIN`` / ``COMMIT`` / ``ROLLBACK`` are rejected. Every ``session.run``
  is auto-commit. Updates of an existing node are read-modify-write, so two
  concurrent updates of the same node can lose a field. Writes are idempotent
  (``MERGE`` for edges, ``UNWIND MERGE`` for nodes).
* One directed relationship type per hop. MemOS types (``PARENT``, ``FOLLOWS``,
  ``MERGED_TO``, and the rest of ``KNOWN_EDGE_TYPES``) are real relationship
  types. Untyped walks (subgraph, path, ``type="ANY"``) issue one query per
  known type. A custom type is visible to those walks after this process has
  written it; HydraDB has no procedure that lists relationship types.
* Property values used here are strings and the integer id. Lists and dicts
  (tags, sources, nested metadata) live in the JSON ``payload`` property.
  ``user_name``, ``memory_type``, ``status``, timestamps, and
  ``delete_record_id`` are also real properties so equality filters can run in
  Cypher.
* ``IN``, ``CONTAINS``, ``ENDS WITH``, and ``IS NULL`` are rejected by the
  server. Those filters run in this process after a paged fetch.
  ``get_by_metadata``, ``search_by_fulltext``, and ``get_neighbors_by_tag``
  stop at ``metadata_scan_limit`` nodes per tenant and can miss later matches.
  ``get_all_memory_items``, export, clear, and delete page until the tenant is
  exhausted.
* There is no fulltext index. ``search_by_fulltext`` is a case-insensitive
  substring scan over ``memory``, not a search-engine score. The score is the
  fraction of query words found in the text.
* ``RETURN`` cannot project a whole node or a path. Reads name each column.
  Paths are walked one hop at a time in this process (depth capped at 10,
  context chains at 32) so a cycle is not reported as a path back to the start.
* No schema indexes and no ``DROP DATABASE``. ``clear(user_name)`` deletes that
  tenant. ``drop_database`` refuses.
"""

from __future__ import annotations

import hashlib
import json
import re

from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from memos.dependency import require_python_package
from memos.exceptions import MemoryError, VectorDBError
from memos.graph_dbs.base import BaseGraphDB, preserve_managed_metadata
from memos.graph_dbs.neo4j import _compose_node, _flatten_info_fields
from memos.log import get_logger
from memos.vec_dbs.factory import VecDBFactory
from memos.vec_dbs.item import VecDBItem


if TYPE_CHECKING:
    from collections.abc import Iterable

    from memos.configs.graph_db import HydraDBGraphDBConfig


logger = get_logger(__name__)

# HydraDB admission control rejects UNWIND batches above 1024 rows.
# USING-HYDRADB.md says to chunk at 1000.
BATCH_SIZE = 1000
CONTEXT_CHAIN_MAX_HOPS = 32
MAX_WALK_DEPTH = 10
_ID_MASK = (1 << 63) - 1
_REL_TYPE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Types the tree pipeline writes. Anything else must be named by the caller.
KNOWN_EDGE_TYPES = (
    "AGGREGATE_TO",
    "FOLLOWS",
    "INFERS",
    "MERGED_TO",
    "PARENT",
    "RELATED",
    "RELATE_TO",
)

# Equality on these columns is pushed into Cypher. Everything else is in payload.
_CYPHER_EQ_FIELDS = frozenset(
    {
        "created_at",
        "delete_record_id",
        "memory",
        "memory_type",
        "memos_id",
        "status",
        "updated_at",
        "user_name",
    }
)
_CYPHER_GROUP_FIELDS = frozenset({"delete_record_id", "memory_type", "status", "user_name"})

NODE_UPSERT_QUERY = (
    "UNWIND $rows AS row "
    "MERGE (n {id: row.id}) "
    "SET n:Memory, "
    "n.memos_id = row.memos_id, "
    "n.memory = row.memory, "
    "n.user_name = row.user_name, "
    "n.memory_type = row.memory_type, "
    "n.status = row.status, "
    "n.created_at = row.created_at, "
    "n.updated_at = row.updated_at, "
    "n.delete_record_id = row.delete_record_id, "
    "n.payload = row.payload"
)
COLLISION_QUERY = "MATCH (n {id: $id}) RETURN n.memos_id AS memos_id, n.payload AS payload"
NODE_RETURN = (
    "RETURN n.memos_id AS memos_id, "
    "n.memory AS memory, "
    "n.user_name AS user_name, "
    "n.memory_type AS memory_type, "
    "n.status AS status, "
    "n.created_at AS created_at, "
    "n.updated_at AS updated_at, "
    "n.delete_record_id AS delete_record_id, "
    "n.payload AS payload"
)
_WHERE_EQ_RE = re.compile(
    r"n\.([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:\$([A-Za-z_][A-Za-z0-9_]*)|'([^']*)')"
)


def memos_id_to_vertex_id(memos_id: str) -> int:
    """Map a MemOS string id onto a stable non-negative 63-bit integer.

    HydraDB's ``id`` is the upsert key and must be a non-negative integer.
    63 bits keeps the value inside a signed Bolt int64.
    """

    digest = hashlib.blake2b(memos_id.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big") & _ID_MASK


def _chunked(items: list[Any], size: int) -> Iterable[list[Any]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _value_of(node: dict[str, Any], field: str) -> Any:
    if field == "id":
        return node.get("id")
    if field == "memory":
        return node.get("memory")
    metadata = node.get("metadata") or {}
    return metadata.get(field)


def _coerce_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _coerce_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if _DATE_ONLY_RE.fullmatch(text):
        return datetime.fromisoformat(text + "T00:00:00")
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _compare(op: str, left: Any, right: Any, field: str) -> bool:
    """Client-side comparison. Missing values never match (no IS NULL)."""

    if left is None:
        return False
    if op in {">", ">=", "<", "<="} and (
        field in {"created_at", "updated_at"} or field.endswith("_at")
    ):
        left_dt = _coerce_datetime(left)
        right_dt = _coerce_datetime(right)
        if left_dt is not None and right_dt is not None:
            if isinstance(right, str) and _DATE_ONLY_RE.fullmatch(right):
                if op == "lt":
                    right_dt = right_dt + timedelta(days=1)
                    op = "<"
                elif op == "lte":
                    right_dt = right_dt + timedelta(days=1) - timedelta(microseconds=1)
                    op = "<="
            left, right = left_dt, right_dt
    if op in {">", ">=", "<", "<="}:
        left_num = _coerce_number(left)
        right_num = _coerce_number(right)
        if left_num is not None and right_num is not None:
            left, right = left_num, right_num
    try:
        if op == "=":
            return left == right
        if op == ">":
            return left > right
        if op == ">=":
            return left >= right
        if op == "<":
            return left < right
        if op == "<=":
            return left <= right
    except TypeError:
        return False
    return False


def _contains(left: Any, right: Any, *, overlap: bool) -> bool:
    if isinstance(left, list):
        if overlap and isinstance(right, list):
            return any(item in left for item in right)
        return right in left
    if isinstance(left, str) and isinstance(right, str):
        return right in left
    return False


def _op_match(left: Any, op: str, right: Any, field: str, *, list_overlap: bool) -> bool:
    if op in {"=", ">", ">=", "<", "<="}:
        return _compare(op, left, right, field)
    if op == "in":
        return isinstance(right, list) and left in right
    if op == "contains":
        return _contains(left, right, overlap=list_overlap)
    if op == "like":
        return isinstance(left, str) and isinstance(right, str) and right in left
    if op == "starts_with":
        return isinstance(left, str) and isinstance(right, str) and left.startswith(right)
    if op == "ends_with":
        return isinstance(left, str) and isinstance(right, str) and left.endswith(right)
    raise ValueError(f"Unsupported operator: {op}")


def matches_metadata_filters(node: dict[str, Any], filters: list[dict[str, Any]]) -> bool:
    """AND of MemOS ``get_by_metadata`` filters.

    ``contains`` on two lists is an overlap test, matching Neo4j's
    ``ANY(x IN $value WHERE x IN n.field)``. ``in`` / ``contains`` / ``ends_with``
    cannot be sent to HydraDB.
    """

    for item in filters:
        field = item["field"]
        op = item.get("op", "=")
        if not _op_match(_value_of(node, field), op, item["value"], field, list_overlap=True):
            return False
    return True


def _match_condition(node: dict[str, Any], condition: dict[str, Any]) -> bool:
    for field, value in condition.items():
        if isinstance(value, dict):
            for op, op_value in value.items():
                mapped = {
                    "gt": ">",
                    "lt": "<",
                    "gte": ">=",
                    "lte": "<=",
                }.get(op, op)
                if not _op_match(
                    _value_of(node, field), mapped, op_value, field, list_overlap=False
                ):
                    return False
        elif not _op_match(_value_of(node, field), "=", value, field, list_overlap=False):
            return False
    return True


def matches_filter_tree(node: dict[str, Any], filter_tree: dict[str, Any] | None) -> bool:
    """Client-side form of Neo4j's ``filter`` dict (and / or / comparisons)."""

    if not filter_tree:
        return True
    if not isinstance(filter_tree, dict):
        raise ValueError("filter must be a dict")
    if "or" in filter_tree:
        return any(
            _match_condition(node, item) for item in filter_tree["or"] if isinstance(item, dict)
        )
    if "and" in filter_tree:
        return all(
            _match_condition(node, item) for item in filter_tree["and"] if isinstance(item, dict)
        )
    return _match_condition(node, filter_tree)


def _validate_rel_type(rel_type: str) -> str:
    if not isinstance(rel_type, str) or not _REL_TYPE_RE.fullmatch(rel_type):
        raise ValueError(
            "HydraDB relationship types must be a single identifier "
            f"(letters, digits, underscore). Got {rel_type!r}."
        )
    return rel_type


def _decode_sources(metadata: dict[str, Any]) -> None:
    sources = metadata.get("sources")
    if not isinstance(sources, list):
        return
    decoded: list[Any] = []
    for item in sources:
        if isinstance(item, str) and item.startswith("{") and item.endswith("}"):
            try:
                decoded.append(json.loads(item))
                continue
            except json.JSONDecodeError:
                pass
        decoded.append(item)
    metadata["sources"] = decoded


class HydraDBGraphDB(BaseGraphDB):
    """Graph memory store backed by HydraDB Bolt plus an external vec_db."""

    @require_python_package(
        import_name="neo4j",
        install_command="pip install MemoryOS[tree-mem]",
        install_link="https://neo4j.com/docs/python-manual/current/install/",
    )
    def __init__(self, config: HydraDBGraphDBConfig) -> None:
        from neo4j import GraphDatabase

        if config.use_multi_db:
            raise ValueError("HydraDB does not support use_multi_db=True.")
        if config.auto_create:
            raise ValueError("HydraDB has no CREATE DATABASE; leave auto_create=False.")
        self.config = config
        self.db_name = config.db_name
        self.user_name = config.user_name
        # Password is the bearer token. Any non-empty username is accepted.
        self.driver = GraphDatabase.driver(config.uri, auth=(config.user, config.password))
        self.vec_db = VecDBFactory.from_config(config.vec_config)
        self._edge_types = set(KNOWN_EDGE_TYPES)
        try:
            self.vec_db.ensure_payload_indexes(["user_name", "memory_type", "status"])
        except Exception as exc:
            logger.warning("Vec payload indexes were not created: %s", exc)

    def create_index(self, *args: Any, **kwargs: Any) -> None:
        """HydraDB has no schema or vector indexes. Embeddings stay in vec_db."""

        del args, kwargs
        logger.info("HydraDB has no schema or vector indexes; embeddings stay in the vec_db")

    def _user(self, user_name: str | None) -> str:
        chosen = user_name if user_name else self.config.user_name
        if not chosen:
            raise MemoryError("HydraDB queries require user_name")
        return chosen

    def _run(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        # session.run is Bolt auto-commit. Do not call begin_transaction or
        # execute_write: HydraDB rejects BEGIN/COMMIT/ROLLBACK.
        parameters = params or {}
        with self.driver.session(database=self.db_name) as session:
            result = session.run(query, parameters)
            rows: list[dict[str, Any]] = []
            for record in result:
                if hasattr(record, "data"):
                    rows.append(record.data())
                else:
                    rows.append(dict(record))
            return rows

    def _probe(self, memos_id: str) -> dict[str, Any] | None:
        vertex_id = memos_id_to_vertex_id(memos_id)
        rows = self._run(COLLISION_QUERY, {"id": vertex_id})
        if not rows:
            return None
        existing = rows[0].get("memos_id")
        if existing != memos_id:
            raise MemoryError(
                "HydraDB id collision: memos id "
                f"{memos_id!r} hashes to {vertex_id}, already used by memos id {existing!r}"
            )
        return rows[0]

    def _read_by_memos_id(
        self, memos_id: str, user_name: str | None = None
    ) -> dict[str, Any] | None:
        params: dict[str, Any] = {
            "id": memos_id_to_vertex_id(memos_id),
            "memos_id": memos_id,
        }
        where = "n.memos_id = $memos_id"
        if user_name is not None:
            where += " AND n.user_name = $user_name"
            params["user_name"] = user_name
        query = f"MATCH (n:Memory {{id: $id}}) WHERE {where} {NODE_RETURN}"
        rows = self._run(query, params)
        return rows[0] if rows else None

    def _fetch_nodes(
        self,
        where_parts: list[str],
        params: dict[str, Any],
        cap: int | None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Page a label scan. ``cap is None`` reads every matching node."""

        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        skip = 0
        truncated = False
        where = f" WHERE {' AND '.join(where_parts)}" if where_parts else ""
        while True:
            query = (
                f"MATCH (n:Memory){where} {NODE_RETURN} "
                f"ORDER BY memos_id SKIP {skip} LIMIT {BATCH_SIZE}"
            )
            page = self._run(query, params)
            fresh: list[dict[str, Any]] = []
            for row in page:
                memos_id = row.get("memos_id")
                if not isinstance(memos_id, str) or memos_id in seen:
                    continue
                seen.add(memos_id)
                fresh.append(row)
            if not fresh:
                break
            rows.extend(fresh)
            if cap is not None and len(rows) >= cap:
                rows = rows[:cap]
                truncated = True
                break
            if len(page) < BATCH_SIZE:
                break
            skip += BATCH_SIZE
        if truncated:
            logger.warning(
                "HydraDB scan stopped at %s nodes. Later matches are not included.",
                len(rows),
            )
        return rows, truncated

    def _to_public(self, raw: dict[str, Any], include_embedding: bool = False) -> dict[str, Any]:
        payload = raw.get("payload")
        try:
            metadata = json.loads(payload) if isinstance(payload, str) and payload else {}
        except json.JSONDecodeError:
            logger.warning("HydraDB payload for %s is not JSON", raw.get("memos_id"))
            metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}
        metadata.pop("user_name", None)
        metadata.pop("id", None)
        _decode_sources(metadata)
        if not include_embedding:
            for key in ("embedding", "embedding_1024", "embedding_3072", "embedding_768"):
                metadata.pop(key, None)
        node = {
            "id": raw.get("memos_id"),
            "memory": raw.get("memory") or "",
            "metadata": metadata,
        }
        if include_embedding and isinstance(node["id"], str):
            try:
                item = self.vec_db.get_by_id(node["id"])
            except Exception as exc:
                logger.warning("Embedding fetch failed for %s: %s", node["id"], exc)
                item = None
            if item is not None and item.vector is not None:
                metadata["embedding"] = item.vector
        return node

    def _build_row(
        self, memos_id: str, memory: str, metadata: dict[str, Any], user_name: str
    ) -> dict[str, Any]:
        stored = dict(metadata)
        stored.pop("embedding", None)
        stored["user_name"] = user_name
        stored.setdefault("delete_time", "")
        stored.setdefault("delete_record_id", "")
        stored.setdefault("memory_type", "")
        stored.setdefault("status", "")
        stored.setdefault("created_at", "")
        stored.setdefault("updated_at", "")
        return {
            "id": memos_id_to_vertex_id(memos_id),
            "memos_id": memos_id,
            "memory": _as_text(memory),
            "user_name": user_name,
            "memory_type": _as_text(stored.get("memory_type")),
            "status": _as_text(stored.get("status")),
            "created_at": _as_text(stored.get("created_at")),
            "updated_at": _as_text(stored.get("updated_at")),
            "delete_record_id": _as_text(stored.get("delete_record_id")),
            "payload": json.dumps(stored, ensure_ascii=False, sort_keys=True, default=str),
        }

    def _sync_vectors(self, items: list[VecDBItem]) -> bool:
        if not items:
            return True
        try:
            self.vec_db.upsert(items)
        except Exception as exc:
            logger.warning("Vector upsert failed: %s", exc)
            return False
        return True

    def _mark_vector_sync(self, metadata: dict[str, Any], ok: bool, had_vector: bool) -> None:
        if not had_vector:
            metadata["vector_sync"] = "skipped"
        elif ok:
            metadata["vector_sync"] = "success"
        else:
            metadata["vector_sync"] = "failed"

    def _normalize_for_add(
        self, metadata: dict[str, Any] | None, user_name: str
    ) -> tuple[dict[str, Any], list[float] | None]:
        prepared = dict(metadata or {})
        prepared["user_name"] = user_name
        now = datetime.now(timezone.utc).isoformat()
        prepared.setdefault("created_at", now)
        prepared.setdefault("updated_at", now)
        raw_embedding = prepared.get("embedding")
        embedding = (
            [float(item) for item in raw_embedding] if isinstance(raw_embedding, list) else None
        )
        # One JSON payload holds nested values. Do not pre-stringify dicts the
        # way Neo4j property writes do; HydraDB would store that string and
        # lifecycle metadata would no longer be a dict.
        prepared = _flatten_info_fields(prepared)
        prepared.pop("embedding", None)
        prepared.setdefault("delete_time", "")
        prepared.setdefault("delete_record_id", "")
        return prepared, embedding

    def _apply_existing_lifecycle(self, memos_id: str, metadata: dict[str, Any]) -> dict[str, Any]:
        existing = self._probe(memos_id)
        if not existing or not existing.get("payload"):
            return metadata
        try:
            current = json.loads(existing["payload"])
        except json.JSONDecodeError:
            return metadata
        if not isinstance(current, dict):
            return metadata
        return preserve_managed_metadata(current, metadata)

    def _vec_item(
        self, memos_id: str, memory: str, metadata: dict[str, Any], embedding: list[float] | None
    ) -> VecDBItem | None:
        vector = embedding
        if vector is None:
            try:
                current = self.vec_db.get_by_id(memos_id)
            except Exception as exc:
                logger.warning("Vector read failed for %s: %s", memos_id, exc)
                current = None
            if current is None or current.vector is None:
                return None
            vector = current.vector
        payload = {key: value for key, value in metadata.items() if key != "embedding"}
        payload["memory"] = memory
        return VecDBItem(id=memos_id, vector=vector, payload=payload)

    def _write_rows(self, rows: list[dict[str, Any]]) -> None:
        for chunk in _chunked(rows, BATCH_SIZE):
            self._run(NODE_UPSERT_QUERY, {"rows": chunk})

    def _store_one(
        self,
        memos_id: str,
        memory: str,
        metadata: dict[str, Any],
        user_name: str,
        embedding: list[float] | None,
        *,
        refresh_existing_vector: bool,
    ) -> None:
        metadata = self._apply_existing_lifecycle(memos_id, metadata)
        had_vector = embedding is not None
        if not had_vector and refresh_existing_vector:
            had_vector = self._vec_item(memos_id, memory, metadata, None) is not None
        # Stamp vector_sync before building the vec payload. Search filters on it.
        self._mark_vector_sync(metadata, ok=True, had_vector=had_vector)
        item = self._vec_item(memos_id, memory, metadata, embedding) if had_vector else None
        if item is not None and not self._sync_vectors([item]):
            self._mark_vector_sync(metadata, ok=False, had_vector=True)
        self._write_rows([self._build_row(memos_id, memory, metadata, user_name)])

    def add_node(
        self,
        id: str,
        memory: str,
        metadata: dict[str, Any],
        user_name: str | None = None,
    ) -> None:
        user = self._user(user_name)
        prepared, embedding = self._normalize_for_add(metadata, user)
        self._store_one(str(id), memory, prepared, user, embedding, refresh_existing_vector=False)

    def add_nodes_batch(self, nodes: list[dict[str, Any]], user_name: str | None = None) -> None:
        if not nodes:
            logger.warning("add_nodes_batch called with an empty list")
            return
        user = self._user(user_name)
        pending: list[tuple[str, str, dict[str, Any], list[float] | None]] = []
        hashes: dict[int, str] = {}
        for node_data in nodes:
            try:
                memos_id = node_data.get("id")
                memory = node_data.get("memory")
                if memos_id is None or memory is None:
                    logger.warning("Skipping node missing id or memory")
                    continue
                memos_id = str(memos_id)
                vertex_id = memos_id_to_vertex_id(memos_id)
                previous = hashes.get(vertex_id)
                if previous is not None and previous != memos_id:
                    raise MemoryError(
                        f"HydraDB id collision inside batch: {previous!r} and {memos_id!r} "
                        f"both hash to {vertex_id}"
                    )
                hashes[vertex_id] = memos_id
                prepared, embedding = self._normalize_for_add(node_data.get("metadata") or {}, user)
                pending.append((memos_id, str(memory), prepared, embedding))
            except MemoryError:
                raise
            except Exception as exc:
                logger.error(
                    "Failed to prepare node %s: %s",
                    node_data.get("id", "unknown"),
                    exc,
                )
        if not pending:
            logger.warning("No nodes left to insert")
            return
        for memos_id, _memory, metadata, _embedding in pending:
            preserved = self._apply_existing_lifecycle(memos_id, metadata)
            if preserved is not metadata:
                metadata.clear()
                metadata.update(preserved)
        vec_items: list[VecDBItem] = []
        rows: list[dict[str, Any]] = []
        for memos_id, memory, metadata, embedding in pending:
            had_vector = embedding is not None
            self._mark_vector_sync(metadata, ok=True, had_vector=had_vector)
            if had_vector:
                item = self._vec_item(memos_id, memory, metadata, embedding)
                if item is not None:
                    vec_items.append(item)
            rows.append(self._build_row(memos_id, memory, metadata, user))
        if vec_items and not self._sync_vectors(vec_items):
            rewritten: list[dict[str, Any]] = []
            for memos_id, memory, metadata, embedding in pending:
                self._mark_vector_sync(metadata, ok=False, had_vector=embedding is not None)
                rewritten.append(self._build_row(memos_id, memory, metadata, user))
            rows = rewritten
        self._write_rows(rows)
        logger.info("Inserted %s HydraDB nodes", len(rows))

    def update_node(self, id: str, fields: dict[str, Any], user_name: str | None = None) -> None:
        user = self._user(user_name)
        current = self._read_by_memos_id(str(id), user)
        if current is None:
            logger.warning("update_node skipped missing node %s", id)
            return
        node = self._to_public(current, include_embedding=False)
        metadata = dict(node["metadata"])
        # _to_public drops user_name; put the column back before preserve/write.
        metadata["user_name"] = current.get("user_name") or user
        incoming = dict(fields)
        memory = node["memory"]
        if "memory" in incoming:
            memory = _as_text(incoming.pop("memory"))
        embedding = incoming.pop("embedding", None)
        if not isinstance(embedding, list):
            embedding = None
        incoming = _flatten_info_fields(incoming)
        metadata.update(incoming)
        if "updated_at" not in fields:
            metadata["updated_at"] = datetime.now(timezone.utc).isoformat()
        self._store_one(
            str(id),
            memory,
            metadata,
            user,
            embedding,
            refresh_existing_vector=True,
        )

    def delete_node(self, id: str, user_name: str | None = None) -> None:
        user = self._user(user_name)
        raw = self._read_by_memos_id(str(id), user)
        if raw is None:
            return
        self._delete_records([raw])

    def _delete_records(self, rows: list[dict[str, Any]]) -> int:
        unique: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in rows:
            memos_id = row.get("memos_id")
            if isinstance(memos_id, str) and memos_id not in seen:
                seen.add(memos_id)
                unique.append(row)
        if not unique:
            return 0
        memos_ids = [row["memos_id"] for row in unique]
        try:
            self.vec_db.delete(memos_ids)
        except Exception as exc:
            raise VectorDBError(
                "Failed to delete memory vectors; HydraDB nodes were left in place"
            ) from exc
        vertex_rows = [{"id": memos_id_to_vertex_id(row["memos_id"])} for row in unique]
        for chunk in _chunked(vertex_rows, BATCH_SIZE):
            self._run(
                "UNWIND $rows AS row MATCH (n {id: row.id}) DETACH DELETE n",
                {"rows": chunk},
            )
        return len(unique)

    def add_edge(
        self, source_id: str, target_id: str, type: str, user_name: str | None = None
    ) -> None:
        rel_type = _validate_rel_type(type)
        user = self._user(user_name)
        source = self._read_by_memos_id(str(source_id), user)
        target = self._read_by_memos_id(str(target_id), user)
        if source is None or target is None:
            # MERGE would create a missing endpoint. MemOS only links nodes it wrote.
            logger.warning(
                "Skipping edge %s -[%s]-> %s because an endpoint is missing for user %s",
                source_id,
                rel_type,
                target_id,
                user,
            )
            return
        query = f"MERGE (a:Memory {{id: $src}})-[:{rel_type}]->(b:Memory {{id: $dst}})"
        self._run(
            query,
            {
                "src": memos_id_to_vertex_id(str(source_id)),
                "dst": memos_id_to_vertex_id(str(target_id)),
            },
        )
        self._edge_types.add(rel_type)

    def delete_edge(
        self, source_id: str, target_id: str, type: str, user_name: str | None = None
    ) -> None:
        rel_type = _validate_rel_type(type)
        user = self._user(user_name)
        query = (
            f"MATCH (a:Memory {{id: $src}})-[r:{rel_type}]->(b:Memory {{id: $dst}}) "
            "WHERE a.user_name = $user_name AND b.user_name = $user_name "
            "AND a.memos_id = $src_memos AND b.memos_id = $dst_memos "
            "DELETE r"
        )
        self._run(
            query,
            {
                "src": memos_id_to_vertex_id(str(source_id)),
                "dst": memos_id_to_vertex_id(str(target_id)),
                "user_name": user,
                "src_memos": str(source_id),
                "dst_memos": str(target_id),
            },
        )

    def edge_exists(
        self,
        source_id: str,
        target_id: str,
        type: str = "ANY",
        direction: str = "OUTGOING",
        user_name: str | None = None,
    ) -> bool:
        user = self._user(user_name)
        directions = _direction_names(direction)
        rel_types = self._rel_types(type)
        for rel_type in rel_types:
            for arrow in directions:
                if self._edge_exists_one(str(source_id), str(target_id), rel_type, arrow, user):
                    return True
        return False

    def _edge_exists_one(
        self, source_id: str, target_id: str, rel_type: str, direction: str, user_name: str
    ) -> bool:
        if direction == "in":
            source_id, target_id = target_id, source_id
        query = (
            f"MATCH (a:Memory {{id: $src}})-[:{rel_type}]->(b:Memory {{id: $dst}}) "
            "WHERE a.user_name = $user_name AND b.user_name = $user_name "
            "AND a.memos_id = $src_memos AND b.memos_id = $dst_memos "
            "RETURN a.memos_id AS src_id LIMIT 1"
        )
        rows = self._run(
            query,
            {
                "src": memos_id_to_vertex_id(source_id),
                "dst": memos_id_to_vertex_id(target_id),
                "user_name": user_name,
                "src_memos": source_id,
                "dst_memos": target_id,
            },
        )
        return bool(rows)

    def _rel_types(self, rel_type: str) -> list[str]:
        if rel_type == "ANY":
            return sorted(self._edge_types)
        validated = _validate_rel_type(rel_type)
        return [validated]

    def _neighbor_ids(
        self, memos_id: str, rel_type: str, direction: str, user_name: str
    ) -> list[str]:
        vertex_id = memos_id_to_vertex_id(memos_id)
        params = {"id": vertex_id, "memos_id": memos_id, "user_name": user_name}
        if direction == "out":
            query = (
                f"MATCH (a:Memory {{id: $id}})-[:{rel_type}]->(b:Memory) "
                "WHERE a.user_name = $user_name AND b.user_name = $user_name "
                "AND a.memos_id = $memos_id "
                "RETURN b.memos_id AS memos_id"
            )
        else:
            query = (
                f"MATCH (a:Memory)-[:{rel_type}]->(b:Memory {{id: $id}}) "
                "WHERE a.user_name = $user_name AND b.user_name = $user_name "
                "AND b.memos_id = $memos_id "
                "RETURN a.memos_id AS memos_id"
            )
        rows = self._run(query, params)
        found: list[str] = []
        for row in rows:
            other = row.get("memos_id")
            if isinstance(other, str) and other not in found:
                found.append(other)
        return found

    def get_node(
        self, id: str, include_embedding: bool = False, **kwargs: Any
    ) -> dict[str, Any] | None:
        user = self._user(kwargs.get("user_name"))
        raw = self._read_by_memos_id(str(id), user)
        if raw is None:
            return None
        return self._to_public(raw, include_embedding=include_embedding)

    def get_nodes(self, ids: list[str], **kwargs: Any) -> list[dict[str, Any]]:
        if not ids:
            return []
        user = self._user(kwargs.get("cube_name") or kwargs.get("user_name"))
        include_embedding = bool(kwargs.get("include_embedding", False))
        nodes: list[dict[str, Any]] = []
        for memos_id in ids:
            raw = self._read_by_memos_id(str(memos_id), user)
            if raw is not None:
                nodes.append(self._to_public(raw, include_embedding=False))
        if include_embedding and nodes:
            try:
                vecs = {
                    item.id: item.vector
                    for item in self.vec_db.get_by_ids([node["id"] for node in nodes])
                }
            except Exception as exc:
                logger.warning("Embedding fetch failed: %s", exc)
                vecs = {}
            for node in nodes:
                vector = vecs.get(node["id"])
                if vector is not None:
                    node["metadata"]["embedding"] = vector
        return nodes

    def get_neighbors(
        self,
        id: str,
        type: str,
        direction: str = "out",
        user_name: str | None = None,
    ) -> list[str]:
        user = self._user(user_name)
        found: list[str] = []
        for rel_type in self._rel_types(type):
            for arrow in _direction_names(direction):
                for other in self._neighbor_ids(str(id), rel_type, arrow, user):
                    if other not in found:
                        found.append(other)
        return found

    def get_edges(
        self, id: str, type: str = "ANY", direction: str = "ANY", user_name: str | None = None
    ) -> list[dict[str, str]]:
        user = self._user(user_name)
        edges: list[dict[str, str]] = []
        seen: set[tuple[str, str, str]] = set()
        for rel_type in self._rel_types(type):
            for arrow in _direction_names(direction):
                for other in self._neighbor_ids(str(id), rel_type, arrow, user):
                    if arrow == "out":
                        item = {"from": str(id), "to": other, "type": rel_type}
                    else:
                        item = {"from": other, "to": str(id), "type": rel_type}
                    key = (item["from"], item["to"], item["type"])
                    if key not in seen:
                        seen.add(key)
                        edges.append(item)
        return edges

    def get_neighbors_by_tag(
        self,
        tags: list[str],
        exclude_ids: list[str],
        top_k: int = 5,
        min_overlap: int = 1,
        user_name: str | None = None,
    ) -> list[dict[str, Any]]:
        """Tag overlap is computed here. HydraDB rejects list ``IN`` predicates."""

        user = self._user(user_name)
        rows, _truncated = self._fetch_nodes(
            [
                "n.user_name = $user_name",
                "n.status = $status_eq",
                "n.memory_type <> 'WorkingMemory'",
            ],
            {"user_name": user, "status_eq": "activated"},
            cap=self.config.metadata_scan_limit,
        )
        exclude = set(exclude_ids)
        wanted = set(tags)
        scored: list[tuple[int, dict[str, Any]]] = []
        for raw in rows:
            node = self._to_public(raw)
            if node["id"] in exclude or node["metadata"].get("type") == "reasoning":
                continue
            node_tags = node["metadata"].get("tags") or []
            if not isinstance(node_tags, list):
                continue
            overlap = len(wanted.intersection(node_tags))
            if overlap >= min_overlap:
                scored.append((overlap, node))
        scored.sort(key=lambda item: (-item[0], item[1]["id"]))
        return [node for _overlap, node in scored[:top_k]]

    def get_children_with_embeddings(
        self, id: str, user_name: str | None = None
    ) -> list[dict[str, Any]]:
        user = self._user(user_name)
        child_ids = self.get_neighbors(str(id), "PARENT", direction="out", user_name=user)
        children = self.get_nodes(child_ids, include_embedding=True, user_name=user)
        return [
            {
                "id": child["id"],
                "memory": child["memory"],
                "embedding": child["metadata"].get("embedding"),
            }
            for child in children
        ]

    def get_path(
        self,
        source_id: str,
        target_id: str,
        max_depth: int = 3,
        user_name: str | None = None,
    ) -> list[str]:
        """Shortest directed path, one known relationship type per hop.

        HydraDB can return a path from ``algo.SPpaths``, but ``RETURN`` of a path
        binding is rejected in ordinary Cypher and untyped variable-length
        patterns are rejected. Walking hops here keeps the result a simple path
        (a cycle does not come back to the start). Depth is capped at 10.
        """

        user = self._user(user_name)
        source_id = str(source_id)
        target_id = str(target_id)
        if self.get_node(source_id, user_name=user) is None:
            return []
        if source_id == target_id:
            return [source_id]
        depth_cap = min(max(int(max_depth), 1), MAX_WALK_DEPTH)
        if int(max_depth) > MAX_WALK_DEPTH:
            logger.warning("HydraDB path depth capped at %s", MAX_WALK_DEPTH)
        queue: list[tuple[str, list[str]]] = [(source_id, [source_id])]
        seen = {source_id}
        while queue:
            current, path = queue.pop(0)
            if len(path) - 1 >= depth_cap:
                continue
            for rel_type in sorted(self._edge_types):
                for nxt in self._neighbor_ids(current, rel_type, "out", user):
                    if nxt in seen:
                        continue
                    new_path = [*path, nxt]
                    if nxt == target_id:
                        return new_path
                    seen.add(nxt)
                    queue.append((nxt, new_path))
        return []

    def get_subgraph(
        self,
        center_id: str,
        depth: int = 2,
        center_status: str = "activated",
        user_name: str | None = None,
    ) -> dict[str, Any]:
        user = self._user(user_name)
        core = self.get_node(str(center_id), user_name=user)
        if core is None:
            return {"core_node": None, "neighbors": [], "edges": []}
        if center_status and core["metadata"].get("status") != center_status:
            return {"core_node": None, "neighbors": [], "edges": []}
        if depth > MAX_WALK_DEPTH:
            logger.warning("HydraDB subgraph depth capped at %s", MAX_WALK_DEPTH)
            depth = MAX_WALK_DEPTH
        neighbors: dict[str, dict[str, Any]] = {}
        edges: list[dict[str, str]] = []
        seen_edges: set[tuple[str, str, str]] = set()
        seen_nodes = {str(center_id)}
        frontier = [str(center_id)]
        for _hop in range(max(depth, 0)):
            next_frontier: list[str] = []
            for node_id in frontier:
                for edge in self.get_edges(node_id, type="ANY", direction="ANY", user_name=user):
                    key = (edge["from"], edge["to"], edge["type"])
                    if key not in seen_edges:
                        seen_edges.add(key)
                        edges.append(
                            {"source": edge["from"], "target": edge["to"], "type": edge["type"]}
                        )
                    other = edge["to"] if edge["from"] == node_id else edge["from"]
                    if other not in seen_nodes:
                        seen_nodes.add(other)
                        next_frontier.append(other)
            frontier = next_frontier
        for node_id in seen_nodes:
            if node_id == str(center_id):
                continue
            node = self.get_node(node_id, user_name=user)
            if node is not None:
                neighbors[node_id] = node
        return {"core_node": core, "neighbors": list(neighbors.values()), "edges": edges}

    def get_context_chain(
        self, id: str, type: str = "FOLLOWS", user_name: str | None = None
    ) -> list[str]:
        """Follow one relationship type, one hop at a time, at most 32 hops.

        If several outgoing edges exist, the lowest memos id is followed so the
        chain is stable. The walk stops when the next hop repeats a node.
        """

        user = self._user(user_name)
        rel_type = _validate_rel_type(type)
        if self.get_node(str(id), user_name=user) is None:
            return []
        chain = [str(id)]
        seen = {str(id)}
        current = str(id)
        for _hop in range(CONTEXT_CHAIN_MAX_HOPS):
            nxts = [
                other
                for other in self._neighbor_ids(current, rel_type, "out", user)
                if other not in seen
            ]
            if not nxts:
                break
            nxt = sorted(nxts)[0]
            chain.append(nxt)
            seen.add(nxt)
            current = nxt
        return chain

    def search_by_embedding(
        self,
        vector: list[float],
        top_k: int = 5,
        scope: str | None = None,
        status: str | None = None,
        threshold: float | None = None,
        search_filter: dict | None = None,
        user_name: str | None = None,
        filter: dict | None = None,
        knowledgebase_ids: list[str] | None = None,
        return_fields: list[str] | None = None,
        **kwargs: Any,
    ) -> list[dict]:
        """Vector search goes to vec_db. HydraDB has no vector index."""

        user = self._user(kwargs.get("cube_name") or user_name)
        vec_filter: dict[str, Any] = {"vector_sync": "success", "user_name": user}
        if scope:
            vec_filter["memory_type"] = scope
        if status:
            vec_filter["status"] = status
        if search_filter:
            vec_filter.update(search_filter)
        try:
            vec_results = self.vec_db.search(query_vector=vector, top_k=top_k, filter=vec_filter)
        except Exception as exc:
            logger.warning("VecDB search failed: %s", exc)
            vec_results = []
        hits = [{"id": item.id, "score": item.score} for item in vec_results]
        if threshold is not None:
            hits = [hit for hit in hits if hit["score"] is None or hit["score"] >= threshold]
        allowed = {user}
        if knowledgebase_ids:
            allowed.update(kb for kb in knowledgebase_ids if isinstance(kb, str))
        if not filter and not knowledgebase_ids and not return_fields:
            return hits
        checked: list[dict[str, Any]] = []
        validated_fields = self._validate_return_fields(return_fields)
        for hit in hits:
            raw = self._read_by_memos_id(hit["id"], user_name=None)
            if raw is None or raw.get("user_name") not in allowed:
                continue
            node = self._to_public(raw, include_embedding=False)
            if filter and not matches_filter_tree(node, filter):
                continue
            if validated_fields:
                for field in validated_fields:
                    if field == "id":
                        continue
                    if field == "memory":
                        hit[field] = node["memory"]
                    else:
                        hit[field] = node["metadata"].get(field)
            checked.append(hit)
        return checked

    def search_by_fulltext(
        self,
        query_words: list[str],
        top_k: int = 10,
        scope: str | None = None,
        status: str | None = None,
        threshold: float | None = None,
        search_filter: dict | None = None,
        user_name: str | None = None,
        filter: dict | None = None,
        knowledgebase_ids: list[str] | None = None,
        tsquery_config: str | None = None,
        **kwargs: Any,
    ) -> list[dict]:
        """Substring scan. HydraDB has no fulltext index.

        ``tsquery_config`` is ignored. The scan is bounded by
        ``metadata_scan_limit`` per tenant.
        """

        del tsquery_config
        words = [word for word in query_words or [] if isinstance(word, str) and word.strip()]
        if not words:
            return []
        user = self._user(kwargs.get("cube_name") or user_name)
        tenants = [user]
        for kb in knowledgebase_ids or []:
            if isinstance(kb, str) and kb not in tenants:
                tenants.append(kb)
        hits: list[dict[str, Any]] = []
        for tenant in tenants:
            where = ["n.user_name = $user_name"]
            params: dict[str, Any] = {"user_name": tenant}
            if scope:
                where.append("n.memory_type = $scope")
                params["scope"] = scope
            if status:
                where.append("n.status = $status_eq")
                params["status_eq"] = status
            rows, _truncated = self._fetch_nodes(where, params, cap=self.config.metadata_scan_limit)
            for raw in rows:
                node = self._to_public(raw)
                if search_filter and not matches_filter_tree(node, search_filter):
                    continue
                if filter and not matches_filter_tree(node, filter):
                    continue
                text = (node["memory"] or "").casefold()
                matched = sum(1 for word in words if word.casefold() in text)
                if matched == 0:
                    continue
                score = matched / len(words)
                if threshold is not None and score < threshold:
                    continue
                hits.append({"id": node["id"], "score": score})
        hits.sort(key=lambda hit: (-hit["score"], hit["id"]))
        return hits[:top_k]

    def get_by_metadata(
        self,
        filters: list[dict[str, Any]],
        user_name: str | None = None,
        filter: dict | None = None,
        knowledgebase_ids: list[str] | None = None,
        user_name_flag: bool = True,
        status: str | None = None,
    ) -> list[str]:
        user = self._user(user_name)
        where, params, client_filters = self._split_metadata_filters(
            filters or [],
            user=user,
            knowledgebase_ids=knowledgebase_ids,
            user_name_flag=user_name_flag,
            status=status,
        )
        rows, _truncated = self._fetch_nodes(where, params, cap=self.config.metadata_scan_limit)
        matched: list[str] = []
        for raw in rows:
            node = self._to_public(raw)
            if client_filters and not matches_metadata_filters(node, client_filters):
                continue
            if filter and not matches_filter_tree(node, filter):
                continue
            if isinstance(node["id"], str):
                matched.append(node["id"])
        return matched

    def _split_metadata_filters(
        self,
        filters: list[dict[str, Any]],
        *,
        user: str,
        knowledgebase_ids: list[str] | None,
        user_name_flag: bool,
        status: str | None,
    ) -> tuple[list[str], dict[str, Any], list[dict[str, Any]]]:
        where: list[str] = []
        params: dict[str, Any] = {}
        if user_name_flag:
            names = [user]
            for kb in knowledgebase_ids or []:
                if isinstance(kb, str) and kb not in names:
                    names.append(kb)
            clauses = []
            for index, name in enumerate(names):
                key = "user_name" if index == 0 else f"user_name_{index}"
                clauses.append(f"n.user_name = ${key}")
                params[key] = name
            where.append(clauses[0] if len(clauses) == 1 else "(" + " OR ".join(clauses) + ")")
        client: list[dict[str, Any]] = []
        for index, item in enumerate(filters):
            field = item.get("field")
            op = item.get("op", "=")
            if (
                op == "="
                and isinstance(field, str)
                and field in _CYPHER_EQ_FIELDS
                and _REL_TYPE_RE.fullmatch(field)
            ):
                key = f"eq_{index}"
                where.append(f"n.{field} = ${key}")
                params[key] = item.get("value")
            else:
                client.append(item)
        if status:
            where.append("n.status = $status_eq")
            params["status_eq"] = status
        return where, params, client

    def get_grouped_counts(
        self,
        group_fields: list[str],
        where_clause: str = "",
        params: dict[str, Any] | None = None,
        user_name: str | None = None,
    ) -> list[dict[str, Any]]:
        if not group_fields:
            raise ValueError("group_fields cannot be empty")
        for field in group_fields:
            if not _REL_TYPE_RE.fullmatch(field):
                raise ValueError(f"Invalid group field: {field}")
        user = self._user(user_name)
        predicates = _parse_where_clause(where_clause, params or {})
        if predicates or any(field not in _CYPHER_GROUP_FIELDS for field in group_fields):
            return self._grouped_counts_client(group_fields, predicates, user)
        select = ", ".join(f"n.{field} AS {field}" for field in group_fields)
        query = (
            f"MATCH (n:Memory) WHERE n.user_name = $user_name RETURN {select}, count(*) AS count"
        )
        rows = self._run(query, {"user_name": user})
        return [
            {field: row.get(field) for field in group_fields}
            | {"count": int(row.get("count") or 0)}
            for row in rows
        ]

    def _grouped_counts_client(
        self,
        group_fields: list[str],
        predicates: list[tuple[str, Any]],
        user_name: str,
    ) -> list[dict[str, Any]]:
        rows, _truncated = self._fetch_nodes(
            ["n.user_name = $user_name"],
            {"user_name": user_name},
            cap=None,
        )
        counts: dict[tuple[Any, ...], int] = {}
        for raw in rows:
            node = self._to_public(raw)
            if any(
                not _op_match(_value_of(node, field), "=", value, field, list_overlap=False)
                for field, value in predicates
            ):
                continue
            key = tuple(_value_of(node, field) for field in group_fields)
            counts[key] = counts.get(key, 0) + 1
        return [
            {field: key[index] for index, field in enumerate(group_fields)} | {"count": count}
            for key, count in counts.items()
        ]

    def get_all_memory_items(
        self,
        scope: str,
        include_embedding: bool = False,
        filter: dict | None = None,
        knowledgebase_ids: list[str] | None = None,
        status: str | None = None,
        **kwargs: Any,
    ) -> list[dict]:
        if scope not in {"WorkingMemory", "LongTermMemory", "UserMemory", "OuterMemory"}:
            raise ValueError(f"Unsupported memory type scope: {scope}")
        user = self._user(kwargs.get("user_name"))
        names = [user]
        for kb in knowledgebase_ids or []:
            if isinstance(kb, str) and kb not in names:
                names.append(kb)
        nodes: list[dict[str, Any]] = []
        for name in names:
            where = ["n.memory_type = $scope", "n.user_name = $user_name"]
            params: dict[str, Any] = {"scope": scope, "user_name": name}
            if status:
                where.append("n.status = $status_eq")
                params["status_eq"] = status
            rows, _truncated = self._fetch_nodes(where, params, cap=None)
            for raw in rows:
                node = self._to_public(raw, include_embedding=False)
                if filter and not matches_filter_tree(node, filter):
                    continue
                nodes.append(node)
        if include_embedding and nodes:
            try:
                vecs = {
                    item.id: item.vector
                    for item in self.vec_db.get_by_ids([node["id"] for node in nodes])
                }
            except Exception as exc:
                logger.warning("Embedding fetch failed: %s", exc)
                vecs = {}
            for node in nodes:
                vector = vecs.get(node["id"])
                if vector is not None:
                    node["metadata"]["embedding"] = vector
        return nodes

    def get_structure_optimization_candidates(self, scope: str, **kwargs: Any) -> list[dict]:
        """Activated nodes in ``scope`` that have no PARENT edge.

        The Neo4j query is the same isolated-node check. "Empty background" and
        "exactly one child" from the docstring are not part of that query.
        """

        user = self._user(kwargs.get("user_name"))
        include_embedding = bool(kwargs.get("include_embedding", False))
        rows, _truncated = self._fetch_nodes(
            [
                "n.memory_type = $scope",
                "n.status = $status_eq",
                "n.user_name = $user_name",
            ],
            {"scope": scope, "status_eq": "activated", "user_name": user},
            cap=None,
        )
        linked = self._parent_endpoints(user)
        candidates = [
            self._to_public(raw, include_embedding=include_embedding)
            for raw in rows
            if raw.get("memos_id") not in linked
        ]
        return candidates

    def _parent_endpoints(self, user_name: str) -> set[str]:
        endpoints: set[str] = set()
        skip = 0
        while True:
            query = (
                "MATCH (a:Memory)-[:PARENT]->(b:Memory) "
                "WHERE a.user_name = $user_name AND b.user_name = $user_name "
                "RETURN a.memos_id AS source, b.memos_id AS target "
                f"ORDER BY source SKIP {skip} LIMIT {BATCH_SIZE}"
            )
            page = self._run(query, {"user_name": user_name})
            if not page:
                break
            for row in page:
                if isinstance(row.get("source"), str):
                    endpoints.add(row["source"])
                if isinstance(row.get("target"), str):
                    endpoints.add(row["target"])
            if len(page) < BATCH_SIZE:
                break
            skip += BATCH_SIZE
        return endpoints

    def deduplicate_nodes(self) -> None:
        raise NotImplementedError(
            "HydraDBGraphDB.deduplicate_nodes is not implemented. "
            "Tree reorganization deduplicates above the store."
        )

    def detect_conflicts(self) -> list[tuple[str, str]]:
        raise NotImplementedError(
            "HydraDBGraphDB.detect_conflicts is not implemented. "
            "Conflict handling lives in tree_text_memory organize."
        )

    def merge_nodes(self, id1: str, id2: str) -> str:
        raise NotImplementedError(
            "HydraDBGraphDB.merge_nodes is not implemented. "
            "The organizer writes the merged node with add_node and MERGED_TO edges."
        )

    def clear(self, user_name: str | None = None) -> None:
        user = self._user(user_name)
        seen: tuple[str, ...] | None = None
        while True:
            rows, _truncated = self._fetch_nodes(
                ["n.user_name = $user_name"],
                {"user_name": user},
                cap=BATCH_SIZE,
            )
            identity = tuple(sorted(row["memos_id"] for row in rows if row.get("memos_id")))
            if not rows or identity == seen:
                break
            seen = identity
            self._delete_records(rows)
        try:
            items = self.vec_db.get_by_filter({"user_name": user})
            if items:
                self.vec_db.delete([item.id for item in items])
        except Exception as exc:
            logger.warning("Failed to clear vectors for user %s: %s", user, exc)

    def export_graph(
        self,
        page: int | None = None,
        page_size: int | None = None,
        memory_type: list[str] | None = None,
        status: list[str] | None = None,
        filter: dict | None = None,
        include_embedding: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        user = self._user(kwargs.get("user_name"))
        rows, _truncated = self._fetch_nodes(
            ["n.user_name = $user_name"],
            {"user_name": user},
            cap=None,
        )
        nodes = []
        for raw in rows:
            node = self._to_public(raw, include_embedding=include_embedding)
            node_type = node["metadata"].get("memory_type")
            node_status = node["metadata"].get("status")
            if memory_type and node_type not in memory_type:
                continue
            if status is None:
                if node_status == "deleted":
                    continue
            elif node_status not in status:
                continue
            if filter and not matches_filter_tree(node, filter):
                continue
            nodes.append(node)
        nodes.sort(
            key=lambda node: (node["metadata"].get("created_at") or "", node["id"]), reverse=True
        )
        edges = self._export_edges(user, {node["id"] for node in nodes})
        total_nodes = len(nodes)
        total_edges = len(edges)
        if page is not None and page_size is not None:
            page_num = max(page, 1)
            size = max(page_size, 1)
            start = (page_num - 1) * size
            nodes = nodes[start : start + size]
            edges = edges[start : start + size]
        return {
            "nodes": nodes,
            "edges": edges,
            "total_nodes": total_nodes,
            "total_edges": total_edges,
        }

    def _export_edges(self, user_name: str, node_ids: set[str]) -> list[dict[str, str]]:
        edges: list[dict[str, str]] = []
        seen: set[tuple[str, str, str]] = set()
        for rel_type in sorted(self._edge_types):
            skip = 0
            while True:
                query = (
                    f"MATCH (a:Memory)-[:{rel_type}]->(b:Memory) "
                    "WHERE a.user_name = $user_name AND b.user_name = $user_name "
                    "RETURN a.memos_id AS source, b.memos_id AS target "
                    f"ORDER BY source SKIP {skip} LIMIT {BATCH_SIZE}"
                )
                page = self._run(query, {"user_name": user_name})
                if not page:
                    break
                for row in page:
                    source = row.get("source")
                    target = row.get("target")
                    if source in node_ids and target in node_ids:
                        key = (source, target, rel_type)
                        if key not in seen:
                            seen.add(key)
                            edges.append({"source": source, "target": target, "type": rel_type})
                if len(page) < BATCH_SIZE:
                    break
                skip += BATCH_SIZE
        return edges

    def import_graph(self, data: dict[str, Any], user_name: str | None = None) -> None:
        user = self._user(user_name)
        for node in data.get("nodes", []):
            node_id, memory, metadata = _compose_node(node)
            self.add_node(node_id, memory, metadata, user_name=user)
        for edge in data.get("edges", []):
            source = edge.get("source", edge.get("from"))
            target = edge.get("target", edge.get("to"))
            rel_type = edge.get("type")
            if source and target and rel_type:
                self.add_edge(str(source), str(target), str(rel_type), user_name=user)

    def get_memory_count(self, memory_type: str, user_name: str | None = None) -> int:
        user = self._user(user_name)
        rows = self._run(
            "MATCH (n:Memory) "
            "WHERE n.memory_type = $memory_type AND n.user_name = $user_name "
            "RETURN count(*) AS count",
            {"memory_type": memory_type, "user_name": user},
        )
        if not rows:
            return 0
        return int(rows[0].get("count") or 0)

    def node_not_exist(self, scope: str, user_name: str | None = None) -> bool:
        user = self._user(user_name)
        rows = self._run(
            "MATCH (n:Memory) "
            "WHERE n.memory_type = $scope AND n.user_name = $user_name "
            "RETURN n.memos_id AS memos_id LIMIT 1",
            {"scope": scope, "user_name": user},
        )
        return not rows

    def get_all_user_names(self) -> list[str]:
        fallback = [self.config.user_name] if self.config.user_name else []
        try:
            names: list[str] = []
            seen: set[str] = set()
            skip = 0
            while True:
                query = (
                    "MATCH (n:Memory) RETURN DISTINCT n.user_name AS user_name "
                    f"ORDER BY user_name SKIP {skip} LIMIT {BATCH_SIZE}"
                )
                page = self._run(query)
                if not page:
                    break
                for row in page:
                    name = row.get("user_name")
                    if isinstance(name, str) and name.strip() and name not in seen:
                        seen.add(name)
                        names.append(name)
                if len(page) < BATCH_SIZE:
                    break
                skip += BATCH_SIZE
            return sorted(names) or fallback
        except Exception as exc:
            logger.warning("Failed to list HydraDB tenants: %s", exc)
            return fallback

    def remove_oldest_memory(
        self, memory_type: str, keep_latest: int, user_name: str | None = None
    ) -> None:
        """Drop every node of ``memory_type`` except the newest ``keep_latest``.

        ``WITH ... ORDER BY ... SKIP ... DETACH DELETE`` is not expressible:
        HydraDB ``WITH`` cannot sort or page. Rows are ordered here, then deleted
        with the batched ``DETACH DELETE`` form.
        """

        user = self._user(user_name)
        keep = max(int(keep_latest), 0)
        rows, _truncated = self._fetch_nodes(
            ["n.memory_type = $memory_type", "n.user_name = $user_name"],
            {"memory_type": memory_type, "user_name": user},
            cap=None,
        )
        rows.sort(
            key=lambda row: (row.get("updated_at") or "", row.get("memos_id") or ""),
            reverse=True,
        )
        self._delete_records(rows[keep:])

    def delete_node_by_prams(
        self,
        writable_cube_ids: list[str] | None = None,
        memory_ids: list[str] | None = None,
        file_ids: list[str] | None = None,
        filter: dict | None = None,
    ) -> int:
        if not memory_ids and not file_ids and not filter:
            logger.warning("delete_node_by_prams called without memory_ids, file_ids, or filter")
            return 0
        tenants = [cube for cube in (writable_cube_ids or []) if isinstance(cube, str) and cube]
        if not tenants:
            tenants = [self.config.user_name]
        candidates: list[dict[str, Any]] = []
        if memory_ids:
            for memos_id in memory_ids:
                for tenant in tenants:
                    raw = self._read_by_memos_id(str(memos_id), tenant)
                    if raw is not None:
                        candidates.append(raw)
                        break
        else:
            for tenant in tenants:
                rows, _truncated = self._fetch_nodes(
                    ["n.user_name = $user_name"],
                    {"user_name": tenant},
                    cap=None,
                )
                candidates.extend(rows)
        if file_ids:
            wanted = set(file_ids)
            kept = []
            for raw in candidates:
                stored = self._to_public(raw)["metadata"].get("file_ids") or []
                if isinstance(stored, list) and wanted.intersection(stored):
                    kept.append(raw)
            candidates = kept
        if filter:
            candidates = [
                raw for raw in candidates if matches_filter_tree(self._to_public(raw), filter)
            ]
        return self._delete_records(candidates)

    def get_user_names_by_memory_ids(self, memory_ids: list[str]) -> dict[str, str | None]:
        """Cross-tenant lookup. The caller named the ids."""

        result = dict.fromkeys(memory_ids)
        for memos_id in memory_ids:
            raw = self._read_by_memos_id(str(memos_id), user_name=None)
            if raw is not None:
                name = raw.get("user_name")
                result[memos_id] = name if isinstance(name, str) and name else None
        return result

    def exist_user_name(self, user_name: str) -> dict[str, bool]:
        if not user_name:
            return {user_name: False}
        rows = self._run(
            "MATCH (n:Memory) WHERE n.user_name = $user_name RETURN count(*) AS count",
            {"user_name": user_name},
        )
        count = int(rows[0].get("count") or 0) if rows else 0
        return {user_name: count > 0}

    def delete_node_by_mem_cube_id(
        self,
        mem_cube_id: str | None = None,
        delete_record_id: str | None = None,
        hard_delete: bool = False,
    ) -> int:
        if not mem_cube_id or not delete_record_id:
            logger.warning("delete_node_by_mem_cube_id requires mem_cube_id and delete_record_id")
            return 0
        if hard_delete:
            rows, _truncated = self._fetch_nodes(
                [
                    "n.user_name = $user_name",
                    "n.delete_record_id = $delete_record_id",
                ],
                {"user_name": mem_cube_id, "delete_record_id": delete_record_id},
                cap=None,
            )
            return self._delete_records(rows)
        return self._rewrite_matching(
            ["n.user_name = $user_name", "n.delete_record_id = $delete_record_id"],
            {"user_name": mem_cube_id, "delete_record_id": ""},
            {
                "status": "deleted",
                "delete_record_id": delete_record_id,
                "delete_time": datetime.now(timezone.utc).isoformat(),
            },
        )

    def recover_memory_by_mem_cube_id(
        self,
        mem_cube_id: str | None = None,
        delete_record_id: str | None = None,
    ) -> int:
        if not mem_cube_id or not delete_record_id:
            logger.warning(
                "recover_memory_by_mem_cube_id requires mem_cube_id and delete_record_id"
            )
            return 0
        return self._rewrite_matching(
            ["n.user_name = $user_name", "n.delete_record_id = $delete_record_id"],
            {"user_name": mem_cube_id, "delete_record_id": delete_record_id},
            {"status": "activated", "delete_record_id": "", "delete_time": ""},
        )

    def _rewrite_matching(
        self,
        where_parts: list[str],
        params: dict[str, Any],
        changes: dict[str, Any],
    ) -> int:
        """Read-modify-write nodes. There is no multi-statement transaction."""

        updated = 0
        seen: tuple[str, ...] | None = None
        while True:
            rows, _truncated = self._fetch_nodes(where_parts, params, cap=BATCH_SIZE)
            identity = tuple(sorted(row["memos_id"] for row in rows if row.get("memos_id")))
            if not rows or identity == seen:
                break
            seen = identity
            rewritten: list[dict[str, Any]] = []
            for raw in rows:
                node = self._to_public(raw)
                metadata = dict(node["metadata"])
                metadata["user_name"] = raw.get("user_name") or params.get("user_name")
                metadata.update(changes)
                metadata = preserve_managed_metadata(dict(node["metadata"]), metadata)
                user = _as_text(metadata.get("user_name") or raw.get("user_name"))
                rewritten.append(self._build_row(node["id"], node["memory"], metadata, user))
                self._touch_vec_payload(node["id"], node["memory"], metadata)
            self._write_rows(rewritten)
            updated += len(rewritten)
            if len(rows) < BATCH_SIZE:
                break
        return updated

    def _touch_vec_payload(self, memos_id: str, memory: str, metadata: dict[str, Any]) -> None:
        try:
            current = self.vec_db.get_by_id(memos_id)
        except Exception as exc:
            logger.warning("Vector read failed during metadata rewrite for %s: %s", memos_id, exc)
            return
        if current is None or current.vector is None:
            return
        payload = {key: value for key, value in metadata.items() if key != "embedding"}
        payload["memory"] = memory
        try:
            self.vec_db.upsert([VecDBItem(id=memos_id, vector=current.vector, payload=payload)])
        except Exception as exc:
            logger.warning("Vector payload update failed for %s: %s", memos_id, exc)

    def drop_database(self) -> None:
        raise ValueError(
            f"Refusing to drop HydraDB graph '{self.db_name}'. "
            "HydraDB has no DROP DATABASE. Call clear(user_name=...) to delete one tenant."
        )


def _direction_names(direction: str) -> list[str]:
    key = (direction or "").lower()
    if key in {"out", "outgoing"}:
        return ["out"]
    if key in {"in", "incoming"}:
        return ["in"]
    if key in {"both", "any"}:
        return ["out", "in"]
    raise ValueError("Invalid direction. Use out/in/both or OUTGOING/INCOMING/ANY.")


def _parse_where_clause(where_clause: str, params: dict[str, Any]) -> list[tuple[str, Any]]:
    text = (where_clause or "").strip()
    if not text:
        return []
    if text.upper().startswith("WHERE"):
        text = text[5:].strip()
    predicates: list[tuple[str, Any]] = []
    for part in re.split(r"\s+AND\s+", text, flags=re.IGNORECASE):
        match = _WHERE_EQ_RE.fullmatch(part.strip())
        if match is None:
            raise MemoryError(
                "HydraDB get_grouped_counts only accepts equality predicates "
                "in where_clause (n.field = $param or n.field = 'literal'). "
                "IN, CONTAINS, and IS NULL are not in HydraDB's OpenCypher subset."
            )
        field, param_name, literal = match.group(1), match.group(2), match.group(3)
        value = params[param_name] if param_name else literal
        predicates.append((field, value))
    return predicates
