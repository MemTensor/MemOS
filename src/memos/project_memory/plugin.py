"""Assemble the project-memory service, its storage and the Add pipeline (acceptance and the
Add queue's workers)."""

from __future__ import annotations

import os
import threading

from typing import Any

from memos.log import get_logger
from memos.plugins.base import MemOSPlugin
from memos.plugins.hook_defs import H
from memos.plugins.result_kinds import register_result_kind

from . import config as pm_config
from .add_acceptance import AddRequestError
from .add_attachments import markdown_file_parser, vision_image_parser
from .add_queue import QueueSettings
from .add_runtime import EpisodeAddRuntime
from .add_store import PostgresAddStore
from .add_view import RelationalProjectView
from .errors import http_error, reason_of
from .judge import ModelHub
from .service import ProjectMemoryService


logger = get_logger(__name__)

PROJECT_RESULT_KIND = "project_mem"  # 项目记忆在核心检索结果里的类别名


class CommunityProjectMemoryPlugin(MemOSPlugin):
    name = "project_memory"
    version = "0.2.0"
    description = "Project memory view: spaces, topics, decisions and experiences"

    @property
    def enabled_by_default(self) -> bool:
        return (
            bool(os.getenv("PROJECT_DB_HOST"))
            and os.getenv("PROJECT_DB_BACKEND", "postgres").lower() == "postgres"
        )

    def on_load(self) -> None:
        self.context: dict[str, Any] = {"shared": {}, "configs": {}}
        self._service: ProjectMemoryService | None = None
        self._runtime: EpisodeAddRuntime | None = None
        self._init_lock = threading.RLock()
        self.register_hook(H.PROJECT_MEMORY_ACCEPT, _tagged(self._accept))
        self.register_hook(
            H.PROJECT_MEMORY_DELETE, _tagged(lambda request, **kw: self.service.delete(request))
        )
        self.register_hook(
            H.PROJECT_MEMORY_TASK_STATUS,
            self._task_status,
        )
        register_result_kind(PROJECT_RESULT_KIND)
        logger.info("[ProjectMemory] plugin loaded")

    def init_components(self, context: dict) -> None:
        # 保留同一个 dict 引用：调度器的 submit 句柄在核心启动后期才写进来（Dream 同样做法）
        self.context = context
        shared = context["shared"]
        shared["project_embedder"] = (
            shared.get("project_embedder") or pm_config.build_embedder() or shared.get("embedder")
        )
        self._service = None

    def init_app(self) -> None:
        from fastapi.responses import JSONResponse

        from memos.api.handlers.project_view import ProjectHTTPError

        from .routes import create_router

        async def _project_error(_request, exc: ProjectHTTPError):
            body = {"code": exc.status_code, "message": str(exc.detail), "data": None}
            if exc.reason:
                body["reason"] = exc.reason
            return JSONResponse(status_code=exc.status_code, content=body)

        # 只接管项目记忆自己的报错类，核心的异常处理不动
        self._app.add_exception_handler(ProjectHTTPError, _project_error)
        self.register_router(create_router(self))
        _ = self.service
        logger.info("[ProjectMemory] routes registered")

    @property
    def service(self) -> ProjectMemoryService:
        shared = self.context.get("shared") or {}
        with self._init_lock:
            if self._service is None:
                self._service = self._build_service(shared)
            return self._service

    def _build_service(self, shared: dict[str, Any]) -> ProjectMemoryService:
        if self._runtime is not None:  # rebuilt, e.g. after init_components
            self._runtime.stop()
            self._runtime = None
        embedder = shared.get("project_embedder")
        project_embed = embedder.embed if embedder is not None else None
        llm = shared.get("project_llm") or pm_config.build_llm() or shared.get("llm")
        judge_llm = shared.get("project_judge_llm") or pm_config.build_llm(
            "PROJECT_MEMORY_JUDGE_LLM"
        )
        project_db = shared.get("project_db")
        if project_db is None:
            raise RuntimeError(
                "Project memory on PostgreSQL requires the shared project_db "
                "(plugin context shared['project_db'])"
            )
        # Bad PROJECT_MEMORY_ADD_* settings fail here, before anything starts. Add runs on the
        # Add queue (add_jobs in PostgreSQL); it needs neither Redis nor the scheduler.
        queue_settings = QueueSettings.from_env()
        postgres = shared.get("project_add_store")
        if postgres is None:
            postgres = PostgresAddStore(pm_config.postgres_config(), pool=project_db.pool)
        try:
            view = RelationalProjectView(postgres)
            service = ProjectMemoryService(view, project_db)
            hub = ModelHub(llm=llm, judge_llm=judge_llm)
            self._runtime = EpisodeAddRuntime(
                postgres,
                hub,
                project_db,
                embedder=project_embed,
                embedding_model_id=getattr(
                    getattr(embedder, "config", None), "model_name_or_path", None
                )
                or os.getenv("PROJECT_MEMORY_EMBEDDER_MODEL")
                or os.getenv("MOS_EMBEDDER_MODEL"),
                queue_settings=queue_settings,
                image_parser=vision_image_parser(self._vision_llm(llm)),
                file_parser=markdown_file_parser(),
            )
            # Last: the queue's workers, the timer and the metadata worker, unless
            # PROJECT_MEMORY_ADD_WORKER is off in this process.
            self._runtime.start()
            shared["project_add_store"] = postgres
            return service
        except Exception:
            if self._runtime is not None:
                self._runtime.stop()
                self._runtime = None
            raise

    def _vision_llm(self, fallback: Any) -> Any:
        """The vision model for image attachments, as main's reader picks it: the reader's
        image_parser_llm (IMAGE_PARSER_MODEL, else its general model), else the project LLM."""
        shared = self.context.get("shared") or {}
        if shared.get("project_vision_llm") is not None:
            return shared["project_vision_llm"]
        reader = (self.context.get("configs") or {}).get("mem_reader_config")
        image_config = getattr(getattr(reader, "config", None), "image_parser_llm", None)
        if image_config is None:
            return fallback
        try:
            from memos.llms.factory import LLMFactory

            return LLMFactory.from_config(image_config)
        except Exception as exc:
            logger.warning("Project image parsing uses the project LLM (%s)", type(exc).__name__)
            return fallback

    def _accept(self, request: Any) -> dict[str, Any]:
        from memos.api.handlers.project_view import ProjectHTTPError

        _require_scope(request)
        runtime = self._require_runtime()
        try:
            return runtime.accept(request)
        except AddRequestError as exc:
            raise ProjectHTTPError(exc.status_code, str(exc), exc.reason) from exc
        except Exception as exc:
            logger.warning("Project Add acceptance failed (%s)", type(exc).__name__)
            raise ProjectHTTPError(
                503, "Project memory temporarily unavailable", "STORE_UNAVAILABLE"
            ) from exc

    def flush_episodes(
        self, space_id: str, conversation_id: str | None = None, wait_seconds: float = 0.0
    ) -> dict[str, Any]:
        """Settle a Space's Add pipeline now; see EpisodeAddRuntime.flush."""
        from memos.api.handlers.project_view import ProjectHTTPError

        runtime = self._require_runtime()
        try:
            return runtime.flush(space_id, conversation_id, wait_seconds=wait_seconds)
        except Exception as exc:
            logger.warning("Project Add flush failed (%s)", type(exc).__name__)
            raise ProjectHTTPError(
                503, "Project memory temporarily unavailable", "STORE_UNAVAILABLE"
            ) from exc

    def _require_runtime(self) -> EpisodeAddRuntime:
        from memos.api.handlers.project_view import ProjectHTTPError, disabled_error

        try:
            _ = self.service
        except Exception as exc:
            logger.warning("Project memory runtime is not ready (%s)", type(exc).__name__)
            raise ProjectHTTPError(
                503, "Project memory temporarily unavailable", "STORE_UNAVAILABLE"
            ) from exc

        if self._runtime is None:
            raise disabled_error()
        return self._runtime

    def _task_status(self, task_id: str) -> dict[str, Any] | None:
        from memos.api.handlers.project_view import ProjectHTTPError

        try:
            service = self.service
        except Exception as exc:
            logger.warning("Project memory service is not ready (%s)", type(exc).__name__)
            raise ProjectHTTPError(
                503, "Project memory temporarily unavailable", "STORE_UNAVAILABLE"
            ) from exc
        return service.task_status(task_id)

    def on_shutdown(self) -> None:
        if self._runtime is not None:
            # Waits for the queue's jobs in hand; the pool belongs to project_db.
            self._runtime.stop()
            self._runtime = None
        self._service = None
        logger.info("[ProjectMemory] plugin stopped")


def _tagged(fn):
    """单实现钩子的回调：服务层的 LookupError / ValueError 带上 reason 再抛，核心的
    project_view 转成 HTTP 报错时一并带出（报错体的 `reason` 字段）。"""

    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (LookupError, ValueError) as e:
            e.reason = reason_of(e)  # type: ignore[attr-defined]
            raise

    return wrapper


def _require_scope(request: Any) -> None:
    """带 project 的写入：user_id、space_ids 必填，space_ids 最多 20 个（PRD 规则）。
    检索的同样校验在检索服务里。

    在插件里校验而不是放进共享的请求模型：企业版的请求模型自己有一套校验，两边叠加会互相干扰。
    """

    from memos.api.project_fields import PROJECT_MAX_SPACES, normalize_str_list

    raw_uid = request.user_id
    user_id = (raw_uid[0] if isinstance(raw_uid, list) and raw_uid else raw_uid) or ""
    try:
        spaces = normalize_str_list(getattr(request, "space_ids", None), "space_ids")
    except ValueError as e:
        raise http_error(422, e) from e
    if not user_id or not spaces:
        raise http_error(422, "user_id and space_ids are required when using project memory")
    if len(spaces) > PROJECT_MAX_SPACES:
        raise http_error(422, f"space_ids accepts at most {PROJECT_MAX_SPACES} spaces")
