"""Project read adapter for the existing product endpoints."""

import asyncio
import json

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
)
from memos.exceptions import ConfigurationError
from memos.log import get_logger
from memos.project_dbs.lookup import lookup_budget, lookup_stage
from memos.project_dbs.pool import remaining_seconds
from memos.project_memory.index import Vector
from memos.project_memory.retrieval import PERSONAL_GROUPS, ProjectRetrieval, RetrievalTimeoutError
from memos.project_memory.store import (
    Hit,
    MissingSpaceError,
    RetrievalStore,
    Scope,
)
from memos.project_memory.views import budget, lookup_timeout, parse_time_filter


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
                        "memory": h.data["content"],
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

    project_db = components.get("project_db")
    if project_db is None:
        if components.get("project_add_store") is not None:
            # Retrieval reads through project_db; a pool alone cannot serve it. Fail at startup.
            raise ConfigurationError("Project retrieval requires project_db")
        yield
        return
    with ExitStack() as cleanup:
        embedder = components.get("project_embedder") or components.get("embedder")
        service = ProjectRetrieval(
            RetrievalStore(project_db),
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
    limit = req.memory_limit_number
    scope = Scope(None, tuple(spaces))
    service = _service(request)
    personal_views = [v for v in views if v in PERSONAL_GROUPS]
    condition = req.filter or {}
    if "project" in condition:
        condition = condition["project"]
    try:
        filters = [parse_time_filter(condition)] if condition != {} else None
    except ValueError as exc:
        raise ProjectReadError(400, "INVALID_FILTER", str(exc)) from exc
    try:
        data = await service.search(
            scope,
            req.query.strip(),
            req.session_id,
            views,
            limit,
            partial(_personal_search, personal_handler, req, personal_views, limit),
            threshold=req.relativity,
            filters=filters,
        )
    except MissingSpaceError as exc:
        raise ProjectReadError(404, "SPACE_NOT_FOUND", "Space not found") from exc
    except (RetrievalTimeoutError, TimeoutError, asyncio.TimeoutError) as exc:
        raise HTTPException(500, "Project retrieval timed out") from exc
    except Exception as exc:
        logger.warning("Project retrieval failed (%s)", type(exc).__name__)
        raise HTTPException(500, "Project retrieval unavailable") from exc
    if degraded := data.pop("degraded", None):
        return {"code": 200, "message": "Partial results", "data": data, "degraded": degraded}
    return {"code": 200, "message": "ok", "data": data}


async def get_project(
    request: Request, memory_id: str, raw_filter: str | None = None
) -> dict | None:
    time_filter = None
    if raw_filter is not None:
        try:
            condition = json.loads(raw_filter)
            if condition != {}:
                time_filter = parse_time_filter(condition)
        except ValueError as exc:
            raise ProjectReadError(400, "INVALID_FILTER", str(exc)) from exc
    service = _service(request)

    def read() -> dict | None:
        lookup_stage("checkout")
        data = service.store.get(Scope(None, None), memory_id, time_filter)
        lookup_stage("resume")
        return data

    with lookup_budget(lookup_timeout()) as timing:
        try:
            timeout = remaining_seconds()
            data = await asyncio.wait_for(asyncio.to_thread(read), timeout)
        except Exception as exc:
            logger.warning("Project lookup failed (%s) %s", type(exc).__name__, timing.summary())
            raise HTTPException(500, "Project retrieval unavailable") from exc
        logger.info("Project lookup completed %s", timing.summary())
    if data is None:
        if raw_filter is not None:
            raise ProjectReadError(404, "MEMORY_NOT_FOUND", "Memory not found")
        return None
    data = {key: value for key, value in data.items() if key != "kind"}
    return {"code": 200, "message": "Memory retrieved successfully", "data": data}


async def list_project_entries(request: Request, req: ProjectEntryListRequest) -> dict:
    if any(value is not None for value in (req.mem_cube_id, req.user_id, req.agent_id)):
        raise ProjectReadError(400, "INVALID_PARAM", "Conflicting query parameters")
    try:
        data = await asyncio.to_thread(
            _service(request).store.list_entries,
            Scope(None, None),
            req.topic_id,
            req.type,
            req.page,
            req.page_size,
            req.filter,
        )
    except ValueError as exc:
        raise ProjectReadError(400, "INVALID_FILTER", str(exc)) from exc
    if data is None:
        raise ProjectReadError(404, "MEMORY_NOT_FOUND", "Topic not found")
    return {"code": 200, "message": "ok", "data": data}


async def list_project(request: Request, req: ProjectListRequest) -> dict:
    if req.mem_cube_id is not None or req.user_id is not None or req.agent_id is not None:
        raise ProjectReadError(400, "INVALID_PARAM", "Conflicting query parameters")
    scope = Scope(None, tuple(_names(req.space_id, "space_ids")))
    try:
        data = await asyncio.to_thread(
            _service(request).store.list_topics,
            scope,
            req.page,
            req.page_size,
            req.filter or {},
        )
    except MissingSpaceError as exc:
        raise ProjectReadError(404, "SPACE_NOT_FOUND", "Space not found") from exc
    except ValueError as exc:
        raise ProjectReadError(400, "INVALID_FILTER", str(exc)) from exc
    return {"code": 200, "message": "Memories retrieved successfully", "data": data}
