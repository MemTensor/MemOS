"""Project Space routes and optional development and evaluation endpoints."""

from __future__ import annotations

import os

from typing import Any

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from memos.api.product_models import BaseResponse

from .errors import from_service
from .types import EvalTaskStatus


class CreateSpaceRequest(BaseModel):
    project_id: str = Field(
        ..., description="Owning project. In the cloud, the gateway sets this after authentication."
    )
    space_name: str
    instructions: str = ""


class UpdateSpaceRequest(BaseModel):
    space_id: str
    space_name: str | None = None
    instructions: str | None = None


class SpaceIdRequest(BaseModel):
    space_id: str


class EpisodeFlushRequest(BaseModel):
    space_id: str
    conversation_id: str | None = Field(
        None,
        description="Close Episodes only for this conversation. Omit to close them across the Space.",
    )
    wait_seconds: float = Field(
        0.0,
        ge=0,
        le=300,
        description="Maximum seconds to wait for the first batch of Episodes if none are ready. Call again when the remaining Episodes finish.",
    )


def _ok(data: Any, message: str = "ok") -> dict[str, Any]:
    return {"code": 200, "message": message, "data": data}


def create_router(plugin) -> APIRouter:
    router = APIRouter(prefix="/product", tags=["Project Memory"])

    def svc():
        return plugin.service

    def guarded(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except (LookupError, ValueError) as e:
            raise from_service(e) from e

    @router.post("/create_space", summary="Create a project space (memory view `project`)")
    def create_space(req: CreateSpaceRequest):
        sp = guarded(
            svc().create_space,
            req.project_id,
            req.space_name,
            req.instructions,
        )
        return _ok(sp.to_api(), "Space created")

    @router.post("/update_space", summary="Update space name / instructions")
    def update_space(req: UpdateSpaceRequest):
        guarded(svc().update_space, req.space_id, req.space_name, req.instructions)
        return _ok(None)

    @router.post("/get_space", summary="Get a project space")
    def get_space(req: SpaceIdRequest):
        return _ok(guarded(svc().get_space, req.space_id).to_api())

    @router.post("/delete_space", summary="Delete a space with all its topics and instructions")
    def delete_space(req: SpaceIdRequest):
        guarded(svc().delete_space, req.space_id)
        return _ok(None, "Space deleted")

    if os.getenv("PROJECT_MEMORY_ENABLE_EVAL_STATUS", "false").lower() == "true":

        @router.get(
            "/scheduler/eval_status",
            summary="Eval: poll project memory Add stages by task ID",
            response_model=BaseResponse[list[EvalTaskStatus]],
        )
        def eval_status(task_id: str = Query(..., pattern=r"\S")) -> dict[str, Any]:
            """Poll while running or episode_open. Only all-DONE tasks are completed.

            Project ownership is checked by the gateway, as for /scheduler/status.
            """
            return _ok([guarded(svc().eval_task_status, task_id)])

    if os.getenv("PROJECT_MEMORY_ENABLE_FLUSH", "false").lower() == "true":
        # Development and evaluation only: closes every open Episode and forces LLM Formation.

        @router.post(
            "/flush_project_memory",
            summary="Dev/eval: close open Episodes and force Formation on ready work",
        )
        def flush_episodes(req: EpisodeFlushRequest):
            return _ok(plugin.flush_episodes(req.space_id, req.conversation_id, req.wait_seconds))

    return router
