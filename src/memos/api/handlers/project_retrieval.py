"""Project read adapter for the existing product endpoints."""

import asyncio
import os

from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from functools import partial
from typing import TYPE_CHECKING

from fastapi import FastAPI, HTTPException, Request

from memos.api.product_models import (
    APISearchRequest,
    ProjectEntryListRequest,
    ProjectListRequest,
    ProjectMessagesRequest,
)
from memos.log import get_logger
from memos.project_memory.index import Vector
from memos.project_memory.retrieval import PERSONAL_GROUPS, ProjectRetrieval
from memos.project_memory.store import (
    AmbiguousMemoryError,
    EvidenceUnavailableError,
    Hit,
    MissingSpaceError,
    RetrievalStore,
    Scope,
    UnknownDomainError,
)
from memos.project_memory.views import budget, project_selection


logger = get_logger(__name__)


if TYPE_CHECKING:
    from memos.embedders.base import BaseEmbedder


class ProjectReadError(HTTPException):
    def __init__(self, status: int, reason: str, message: str):
        super().__init__(status, message)
        self.reason = reason


# The producer runs concurrently with personal recall. The core memory-results
# hook sees only the candidates attached to this specific HTTP request.
_project_candidates: ContextVar[Future | None] = ContextVar("project_candidates", default=None)


def add_project_candidates(results: dict) -> dict:
    ready = _project_candidates.get()
    if ready is not None:
        hits = ready.result(timeout=budget(0.30))
        results["project_mem"] = [
            {
                "cube_id": "project",
                "memories": [
                    {
                        "id": h.data["id"],
                        "memory": h.data.get("content") or h.data.get("topic_summary", ""),
                        "metadata": {"relativity": h.data["relativity"]},
                        "project_key": h.key,
                    }
                    for h in hits
                ],
            }
        ]
    return results


@contextmanager
def project_retrieval_lifespan(app: FastAPI, components: dict) -> Iterator[None]:
    if getattr(app.state, "project_retrieval", None) is not None:
        yield
        return

    project_db = components.get("project_db") or components.get("project_add_store")
    with ExitStack() as cleanup:
        if project_db is not None:
            pool = project_db.pool
        elif dsn := os.getenv("MEMOS_PROJECT_MEMORY_DSN"):
            # Standalone read services may supply a DSN without initializing server components.
            try:
                from psycopg2.pool import ThreadedConnectionPool
            except ImportError as exc:
                raise ImportError("Project retrieval requires psycopg2-binary") from exc

            pool = ThreadedConnectionPool(1, 16, dsn, connect_timeout=3)
            cleanup.callback(pool.closeall)
        else:
            yield
            return

        embedder = components.get("project_embedder") or components.get("embedder")
        service = ProjectRetrieval(
            RetrievalStore(
                pool,
                getattr(project_db, "schema_name", None)
                or os.getenv("PROJECT_MEMORY_POSTGRES_SCHEMA")
                or "project_memory",
            ),
            _query_embedder(embedder),
        )
        cleanup.callback(service.close)
        app.state.project_retrieval = service
        try:
            yield
        finally:
            del app.state.project_retrieval


def _query_embedder(embedder: "BaseEmbedder | None") -> Callable[[str], Vector] | None:
    model = getattr(getattr(embedder, "config", None), "model_name_or_path", None)

    # The stock provider can silently switch models. Only compare vectors whose
    # model identity is known, including when the backup endpoint is used.
    if (
        getattr(embedder, "use_backup_client", False)
        and getattr(embedder.config, "backup_model_name_or_path", None) != model
    ):
        model = None

    def embed(text: str) -> Vector:
        return Vector(model=model, values=embedder.embed([text])[0])

    return embed if model else None


def _service(request: Request) -> ProjectRetrieval:
    service = getattr(request.app.state, "project_retrieval", None)
    if service is None:
        raise HTTPException(500, "Project retrieval is not configured")
    return service


def _names(value: str | list[str] | None, name: str) -> list[str]:
    values = [value] if isinstance(value, str) else value
    if not values or any(not v.strip() for v in values):
        raise ProjectReadError(
            422,
            "SCOPE_REQUIRED" if name == "space_ids" else "INVALID_PARAM",
            f"{name} must contain non-empty strings",
        )
    if name == "space_ids" and len(values) > 20:
        raise ProjectReadError(422, "TOO_MANY_SPACES", "At most 20 spaces can be searched")
    return list(dict.fromkeys(values))


def _personal_search(
    handler: Callable, req: APISearchRequest, views: list[str], limit: int, ready: Future | None
) -> tuple[list[Hit], set | None]:
    req = req.model_copy(
        update={
            "top_k": 2 * limit,
            "session_id": req.conversation_id or req.session_id,
            "include_preference": "preference" in views,
            "include_skill_memory": "skill" in views,
            "search_tool_memory": "tool_memory" in views,
            "pref_top_k": 2 * limit,
            "skill_mem_top_k": 2 * limit,
            "tool_mem_top_k": 2 * limit,
        }
    )
    token = _project_candidates.set(ready)
    try:
        result = handler(req).data or {}
    finally:
        _project_candidates.reset(token)
    hits = []
    for view in views:
        group = PERSONAL_GROUPS[view]
        ranked = ((cube, row) for cube in result.get(group, []) for row in cube.get("memories", []))
        for rank, (cube, item) in enumerate(ranked, 1):
            if item.get("id"):
                hits.append(Hit(group, item, 1 / (60 + rank), bucket=cube))
    hits.sort(key=lambda h: (-h.score, h.key))
    accepted = (
        {tuple(m["project_key"]) for b in result["project_mem"] for m in b["memories"]}
        if "project_mem" in result
        else None
    )
    return hits, accepted


async def search_project(
    request: Request, req: APISearchRequest, personal_handler: Callable
) -> dict:
    views = list(dict.fromkeys(req.include_memory_view or []))
    if set(views) - {"project"} - PERSONAL_GROUPS.keys():
        raise ProjectReadError(400, "INVALID_PARAM", "Unsupported memory view")
    if not req.query.strip() or not req.user_id.strip():
        raise ProjectReadError(422, "SCOPE_REQUIRED", "query and user_id must be non-empty")
    spaces = _names(req.space_ids, "space_ids")
    domains = _names(req.domains, "domains") if "domains" in req.model_fields_set else []
    limit = min(25, max(1, req.memory_limit_number or 9))
    if req.conversation_id and req.session_id and req.conversation_id != req.session_id:
        raise ProjectReadError(422, "INVALID_PARAM", "Conflicting session identifiers")
    try:
        result_format, item_types = project_selection(
            req.project_result_format, req.project_item_types
        )
    except ValueError as exc:
        raise ProjectReadError(400, "INVALID_PARAM", str(exc)) from exc
    scope = Scope(None, tuple(spaces), tuple(domains))
    service = _service(request)
    personal_views = [v for v in views if v in PERSONAL_GROUPS]
    try:
        data = await service.search(
            scope,
            req.query.strip(),
            req.conversation_id or req.session_id,
            views,
            limit,
            partial(_personal_search, personal_handler, req, personal_views, limit),
            threshold=req.relativity,
            result_format=result_format,
            item_types=item_types,
        )
    except MissingSpaceError as exc:
        raise ProjectReadError(404, "SPACE_NOT_FOUND", "Space not found") from exc
    except UnknownDomainError as exc:
        raise ProjectReadError(400, "DOMAIN_NOT_REGISTERED", "Unregistered domain") from exc
    except Exception as exc:
        logger.warning("Project retrieval failed (%s)", type(exc).__name__)
        raise HTTPException(500, "Project retrieval unavailable") from exc
    return {"code": 200, "message": "ok", "data": data}


async def get_project(request: Request, memory_id: str) -> dict | None:
    service = _service(request)
    try:
        data = await asyncio.wait_for(
            asyncio.to_thread(service.store.get, Scope(None, None), memory_id),
            budget(0.45),
        )
    except Exception as exc:
        logger.warning("Project lookup failed (%s)", type(exc).__name__)
        raise HTTPException(500, "Project retrieval unavailable") from exc
    if data is None:
        return None
    group = "topic_detail_list" if data.pop("kind") == "topic" else "project_item_list"
    data = {group: [data]}
    return {"code": 200, "message": "Memory retrieved successfully", "data": data}


async def list_project_entries(request: Request, req: ProjectEntryListRequest) -> dict:
    if any(value is not None for value in (req.mem_cube_id, req.user_id, req.agent_id)):
        raise ProjectReadError(400, "INVALID_PARAM", "Conflicting query parameters")
    data = await asyncio.to_thread(
        _service(request).store.list_entries,
        Scope(None, None),
        req.topic_id,
        req.type,
        req.page,
        req.size,
    )
    if data is None:
        raise ProjectReadError(404, "MEMORY_NOT_FOUND", "Topic not found")
    return {"code": 200, "message": "ok", "data": data}


async def list_project(request: Request, req: ProjectListRequest) -> dict:
    if (
        req.mem_cube_id is not None
        or req.user_id is not None
        or req.agent_id is not None
        or (req.size is not None and req.page_size is not None and req.size != req.page_size)
    ):
        raise ProjectReadError(400, "INVALID_PARAM", "Conflicting query parameters")
    scope = Scope(None, tuple(_names(req.space_id, "space_ids")))
    try:
        data = await asyncio.to_thread(
            _service(request).store.list_topics,
            scope,
            req.page,
            req.page_size or req.size,
            req.filter or {},
        )
    except MissingSpaceError as exc:
        raise ProjectReadError(404, "SPACE_NOT_FOUND", "Space not found") from exc
    except ValueError as exc:
        raise ProjectReadError(400, "INVALID_FILTER", str(exc)) from exc
    return {"code": 200, "message": "Memories retrieved successfully", "data": data}


async def project_messages(request: Request, req: ProjectMessagesRequest) -> dict:
    spaces = tuple(_names(req.space_id, "space_ids")) if req.space_id is not None else None
    scope = Scope(None, spaces)
    service = _service(request)
    try:
        msgs = await asyncio.to_thread(
            service.store.messages,
            scope,
            req.conversation_id,
            req.message_limit_number,
            req.space_id is None,
        )
    except MissingSpaceError as exc:
        raise ProjectReadError(404, "SPACE_NOT_FOUND", "Space not found") from exc
    except EvidenceUnavailableError as exc:
        raise HTTPException(500, "Project source data is unavailable") from exc
    except AmbiguousMemoryError as exc:
        raise ProjectReadError(
            400, "INVALID_PARAM", "Conversation ID exists in multiple tenants; supply space_id"
        ) from exc
    return {"code": 200, "message": "ok", "data": {"message_detail_list": msgs}}
