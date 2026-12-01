"""项目记忆新增的 Space 与领域接口（PRD「接口」一章里关系为「新增」的 8 个）。

路径沿用 `/product` 的下划线写法，工程封装层（openmem v1）做 `create/space` → `/product/create_space` 的映射：

| PRD 接口 | 本服务 |
| --- | --- |
| create/space、update/space、get/space、delete/space | /product/create_space、update_space、get_space、delete_space |
| create/domains、update/domains、delete/domains、list/domains | /product/create_domains、update_domains、delete_domains、list_domains |

`PROJECT_MEMORY_ENABLE_FLUSH=true` 时另有 `/product/flush_project_memory`（不在 PRD 里，仅供开发与评测）：
关掉还开着的 Episode、等在途阶段处理完并强制整理。

领域用 `domain_id` 标识：create_domains、list_domains（以及 Space 对象）返回每个领域的 `domain_id`，
update_domains、delete_domains 按它定位，改名不改变它。create_domains 只返回这次新登记的领域（按请求里的
顺序）；update_space、delete_space、update_domains、delete_domains 成功时 data 为空。

错误：参数 / 配置错误（领域未登记、改名冲突、仍被引用）→ 400。Space 不存在：get_space、
create_domains → 404；update_space、delete_space、delete_domains 什么也不做，list_domains 返回空清单，
update_domains 报领域未登记（400）。
"""

from __future__ import annotations

import os

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from .errors import from_service


class DomainItem(BaseModel):
    name: str
    description: str = ""


class DomainUpdateItem(BaseModel):
    domain_id: str = Field(..., description="领域 ID（create_domains / list_domains 返回）")
    new_name: str | None = Field(None, description="改成的名称；不改名不传")
    description: str | None = None


class CreateSpaceRequest(BaseModel):
    project_id: str = Field(..., description="所属项目；云端由网关鉴权后填入")
    space_name: str
    instructions: str = ""
    domains: list[DomainItem] | None = None


class UpdateSpaceRequest(BaseModel):
    space_id: str
    space_name: str | None = None
    instructions: str | None = None


class SpaceIdRequest(BaseModel):
    space_id: str


class CreateDomainsRequest(BaseModel):
    space_id: str
    domains: list[DomainItem]


class UpdateDomainsRequest(BaseModel):
    space_id: str
    domains: list[DomainUpdateItem]


class DeleteDomainsRequest(BaseModel):
    space_id: str
    domain_ids: list[str] = Field(..., description="待删除的领域 ID；已不存在的忽略")


class EpisodeFlushRequest(BaseModel):
    space_id: str
    conversation_id: str | None = Field(None, description="只关这个会话的段；不传关整个 Space 的")
    wait_seconds: float = Field(
        0.0, ge=0, le=300, description="等待在途 Episode 处理完的秒数；仍有在途时不整理，稍后再调"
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
            [d.model_dump() for d in req.domains or []],
        )
        return _ok(sp.to_api(), "Space created")

    @router.post("/update_space", summary="Update space name / instructions")
    def update_space(req: UpdateSpaceRequest):
        guarded(svc().update_space, req.space_id, req.space_name, req.instructions)
        return _ok(None)

    @router.post("/get_space", summary="Get a project space")
    def get_space(req: SpaceIdRequest):
        return _ok(guarded(svc().get_space, req.space_id).to_api())

    @router.post(
        "/delete_space", summary="Delete a space with all its topics, instructions and domains"
    )
    def delete_space(req: SpaceIdRequest):
        guarded(svc().delete_space, req.space_id)
        return _ok(None, "Space deleted")

    @router.post(
        "/create_domains", summary="Register domains (whole batch validated); returns the new ones"
    )
    def create_domains(req: CreateDomainsRequest):
        return _ok(
            {
                "domains": guarded(
                    svc().create_domains, req.space_id, [d.model_dump() for d in req.domains]
                )
            }
        )

    @router.post("/update_domains", summary="Rename / re-describe domains; renames sync to topics")
    def update_domains(req: UpdateDomainsRequest):
        guarded(svc().update_domains, req.space_id, [d.model_dump() for d in req.domains])
        return _ok(None)

    @router.post("/delete_domains", summary="Delete domains not referenced by any topic")
    def delete_domains(req: DeleteDomainsRequest):
        guarded(svc().delete_domains, req.space_id, req.domain_ids)
        return _ok(None)

    @router.post("/list_domains", summary="Full domain list of a space")
    def list_domains(req: SpaceIdRequest):
        return _ok({"domains": guarded(svc().list_domains, req.space_id)})

    if os.getenv("PROJECT_MEMORY_ENABLE_FLUSH", "false").lower() == "true":
        # Development and evaluation only: closes every open Episode and forces LLM Formation.

        @router.post(
            "/flush_project_memory",
            summary="Dev/eval: close open Episodes, settle in-flight stages, force Formation",
        )
        def flush_episodes(req: EpisodeFlushRequest):
            return _ok(plugin.flush_episodes(req.space_id, req.conversation_id, req.wait_seconds))

    return router
