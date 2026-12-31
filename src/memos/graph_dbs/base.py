import re

from abc import ABC, abstractmethod
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Literal

from memos.exceptions import MemoryError as MemOSMemoryError


MANAGED_LIFECYCLE_KEY = "_memos_dream_lifecycle_v1"
MANAGED_LIFECYCLE_VERSION = 1


@dataclass(frozen=True)
class NodeMetadataUpdate:
    """Pure metadata patch and caller result; None requests a read-only operation."""

    fields: dict[str, Any] | None
    result: Any = None


@dataclass(frozen=True)
class NodeMetadataResult:
    """Outcome of one scoped, transactionally committed metadata reduction."""

    memory_id: str
    found: bool
    changed: bool = False
    result: Any = None


def preserve_managed_metadata(current: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """Keep server-owned lifecycle evidence across ordinary graph writes.

    The storage layer deliberately knows only the reserved envelope and its
    archive guard, avoiding a dependency on Dream policy. Unknown/malformed
    envelopes retain their current status until an explicit lifecycle repair.
    """
    merged = deepcopy(incoming)
    if MANAGED_LIFECYCLE_KEY in current:
        state = current[MANAGED_LIFECYCLE_KEY]
        merged[MANAGED_LIFECYCLE_KEY] = deepcopy(state)
        recognized_unprotected = (
            isinstance(state, dict)
            and type(state.get("version")) is int
            and state["version"] == MANAGED_LIFECYCLE_VERSION
            and state.get("protect_archived_status") is False
        )
        if not recognized_unprotected:
            if "status" in current:
                merged["status"] = current["status"]
            else:
                merged.pop("status", None)
    return merged


# Pattern for valid field names: alphanumeric and underscores, must start with letter or underscore
_VALID_FIELD_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


class ConcurrentUpdateError(RuntimeError):
    """A conditional write found the row changed since it was read (optimistic concurrency).

    Raised by backends that support `add_node(..., expected_rev=n)` (`supports_cas = True`).
    """


class BaseGraphDB(ABC):
    """Graph storage interface for memory-augmented retrieval."""

    supports_atomic_lifecycle = False

    def mutate_nodes_metadata(
        self,
        ids: list[str],
        reducer: Callable[[str, dict[str, Any]], NodeMetadataUpdate],
        *,
        user_name: str,
    ) -> list[NodeMetadataResult]:
        """Reduce current scoped metadata under locks, or reject unsupported backends.

        Reducers must be pure and bounded: no network calls, recursive database
        access or external side effects. A reducer failure rolls back the batch.
        """
        raise MemOSMemoryError("This graph backend lacks atomic lifecycle metadata mutation")

    def list_lifecycle_nodes(
        self, *, user_name: str, after: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Read one scoped, bounded keyset page without memory content/embeddings."""
        raise MemOSMemoryError("This graph backend lacks lifecycle keyset pagination")

    @staticmethod
    def _validate_return_fields(return_fields: list[str] | None) -> list[str]:
        """Validate and sanitize return_fields to prevent query injection.

        Only allows alphanumeric characters and underscores in field names.
        Silently drops invalid field names.

        Args:
            return_fields: List of field names to validate.

        Returns:
            List of valid field names.
        """
        if not return_fields:
            return []
        return [f for f in return_fields if _VALID_FIELD_NAME_RE.match(f)]

    # Node (Memory) Management
    @abstractmethod
    def add_node(self, id: str, memory: str, metadata: dict[str, Any]) -> None:
        """
        Add a memory node to the graph.
        Args:
            id: Unique identifier for the memory node.
            memory: Raw memory content (e.g., text).
            metadata: Dictionary of metadata (e.g., timestamp, tags, source).
        """

    @abstractmethod
    def update_node(self, id: str, fields: dict[str, Any], user_name: str | None = None) -> None:
        """
        Update attributes of an existing node.
        Args:
            id: Node identifier to be updated.
            fields: Dictionary of fields to update.
            user_name: given user_name
        """

    @abstractmethod
    def delete_node(self, id: str) -> None:
        """
        Delete a node from the graph.
        Args:
            id: Node identifier to delete.
        """

    # Edge (Relationship) Management
    @abstractmethod
    def add_edge(self, source_id: str, target_id: str, type: str) -> None:
        """
        Create an edge from source node to target node.
        Args:
            source_id: ID of the source node.
            target_id: ID of the target node.
            type: Relationship type (e.g., 'FOLLOWS', 'CAUSES', 'PARENT').
        """

    @abstractmethod
    def delete_edge(self, source_id: str, target_id: str, type: str) -> None:
        """
        Delete a specific edge between two nodes.
        Args:
            source_id: ID of the source node.
            target_id: ID of the target node.
            type: Relationship type to remove.
        """

    @abstractmethod
    def edge_exists(self, source_id: str, target_id: str, type: str) -> bool:
        """
        Check if an edge exists between two nodes.
        Args:
            source_id: ID of the source node.
            target_id: ID of the target node.
            type: Relationship type.
        Returns:
            True if the edge exists, otherwise False.
        """

    # Graph Query & Reasoning
    @abstractmethod
    def get_node(self, id: str, include_embedding: bool = False, **kwargs) -> dict[str, Any] | None:
        """
        Retrieve the metadata and content of a node.
        Args:
            id: Node identifier.
            include_embedding: with/without embedding
        Returns:
            Dictionary of node fields, or None if not found.
        """

    @abstractmethod
    def get_nodes(
        self, ids: list, include_embedding: bool = False, **kwargs
    ) -> dict[str, Any] | None:
        """
        Retrieve the metadata and memory of a list of nodes.
        Args:
            ids: List of Node identifier.
            include_embedding: with/without embedding
        Returns:
        list[dict]: Parsed node records containing 'id', 'memory', and 'metadata'.
        """

    @abstractmethod
    def get_neighbors(
        self, id: str, type: str, direction: Literal["in", "out", "both"] = "out"
    ) -> list[str]:
        """
        Get connected node IDs in a specific direction and relationship type.
        Args:
            id: Source node ID.
            type: Relationship type.
            direction: Edge direction to follow ('out', 'in', or 'both').
        Returns:
            List of neighboring node IDs.
        """

    @abstractmethod
    def get_path(self, source_id: str, target_id: str, max_depth: int = 3) -> list[str]:
        """
        Get the path of nodes from source to target within a limited depth.
        Args:
            source_id: Starting node ID.
            target_id: Target node ID.
            max_depth: Maximum path length to traverse.
        Returns:
            Ordered list of node IDs along the path.
        """

    @abstractmethod
    def get_subgraph(self, center_id: str, depth: int = 2) -> list[str]:
        """
        Retrieve a local subgraph centered at a given node.
        Args:
            center_id: Center node ID.
            depth: Radius to include neighboring nodes.
        Returns:
            List of node IDs in the subgraph.
        """

    @abstractmethod
    def get_context_chain(self, id: str, type: str = "FOLLOWS") -> list[str]:
        """
        Get the ordered context chain starting from a node, following a relationship type.
        Args:
            id: Starting node ID.
            type: Relationship type to follow (e.g., 'FOLLOWS').
        Returns:
            List of ordered node IDs in the chain.
        """

    # Search / recall operations
    @abstractmethod
    def search_by_embedding(
        self, vector: list[float], top_k: int = 5, return_fields: list[str] | None = None, **kwargs
    ) -> list[dict]:
        """
        Retrieve node IDs based on vector similarity.

        Args:
            vector (list[float]): The embedding vector representing query semantics.
            top_k (int): Number of top similar nodes to retrieve.
            return_fields (list[str], optional): Additional node fields to include in results
                (e.g., ["memory", "status", "tags"]). When provided, each result dict will
                contain these fields in addition to 'id' and 'score'.
                Defaults to None (only 'id' and 'score' are returned).

        Returns:
            list[dict]: A list of dicts with 'id' and 'score', ordered by similarity.
                If return_fields is specified, each dict also includes the requested fields.

        Notes:
            - This method may internally call a VecDB (e.g., Qdrant) or store embeddings in the graph DB itself.
            - Commonly used for RAG recall stage to find semantically similar memories.
        """

    @abstractmethod
    def get_by_metadata(
        self, filters: list[dict[str, Any]], status: str | None = None
    ) -> list[str]:
        """
        Retrieve node IDs that match given metadata filters.

        Args:
            filters (dict[str, Any]): A dictionary of attribute-value filters.
                Example: {"topic": "psychology", "importance": 2}
            status (str, optional): Filter by status (e.g., 'activated', 'archived').
                If None, no status filter is applied.

        Returns:
            list[str]: Node IDs whose metadata match the filter conditions.

        Notes:
            - Supports structured querying such as tag/category/importance/time filtering.
            - Can be used for faceted recall or prefiltering before embedding rerank.
        """

    @abstractmethod
    def get_structure_optimization_candidates(
        self, scope: str, include_embedding: bool = False
    ) -> list[dict]:
        """
        Find nodes that are likely candidates for structure optimization:
        - Isolated nodes, nodes with empty background, or nodes with exactly one child.
        - Plus: the child of any parent node that has exactly one child.
        """

    # Structure Maintenance
    @abstractmethod
    def deduplicate_nodes(self) -> None:
        """
        Deduplicate redundant or semantically similar nodes.
        This typically involves identifying nodes with identical or near-identical content.
        """

    @abstractmethod
    def detect_conflicts(self) -> list[tuple[str, str]]:
        """
        Detect conflicting nodes based on logical or semantic inconsistency.
        Returns:
            A list of (node_id1, node_id2) tuples that conflict.
        """

    @abstractmethod
    def merge_nodes(self, id1: str, id2: str) -> str:
        """
        Merge two similar or duplicate nodes into one.
        Args:
            id1: First node ID.
            id2: Second node ID.
        Returns:
            ID of the resulting merged node.
        """

    # Utilities
    @abstractmethod
    def clear(self) -> None:
        """
        Clear the entire graph.
        """

    @abstractmethod
    def export_graph(self, include_embedding: bool = False) -> dict[str, Any]:
        """
        Export the entire graph as a serializable dictionary.

        Returns:
            A dictionary containing all nodes and edges.
        """

    @abstractmethod
    def import_graph(self, data: dict[str, Any]) -> None:
        """
        Import the entire graph from a serialized dictionary.

        Args:
            data: A dictionary containing all nodes and edges to be loaded.
        """

    @abstractmethod
    def get_all_memory_items(
        self, scope: str, include_embedding: bool = False, status: str | None = None
    ) -> list[dict]:
        """
        Retrieve all memory items of a specific memory_type.

        Args:
            scope (str): Must be one of 'WorkingMemory', 'LongTermMemory', or 'UserMemory'.
            include_embedding: with/without embedding
            status (str, optional): Filter by status (e.g., 'activated', 'archived').
                If None, no status filter is applied.

        Returns:
            list[dict]: Full list of memory items under this scope.
        """

    @abstractmethod
    def add_nodes_batch(self, nodes: list[dict[str, Any]], user_name: str | None = None) -> None:
        """
        Batch add multiple memory nodes to the graph.

        Args:
            nodes: List of node dictionaries, each containing:
                - id: str - Node ID
                - memory: str - Memory content
                - metadata: dict[str, Any] - Node metadata
            user_name: Optional user name (will use config default if not provided)
        """

    def get_all_user_names(self) -> list[str]:
        """
        List every tenant (user_name) that currently has data in the graph store.

        Default fallback for backends that do not support tenant enumeration:
        returns only the configured default user_name (if any), preserving the
        previous single-tenant behavior. Backends with tenant isolation (e.g.
        Neo4j) override this with a real implementation.
        """
        config = getattr(self, "config", None)
        user_name = getattr(config, "user_name", None)
        return [user_name] if isinstance(user_name, str) and user_name.strip() else []
