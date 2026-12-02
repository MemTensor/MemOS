"""项目记忆服务：Space 与领域的 8 个接口，以及按 Space 清空、按 ID 删除主题。

Space 与领域读写 memos.project_dbs（project_db）；删除主题走 Add 的关系表（RelationalProjectView）。
读取由检索服务承担，写入由 Add 流水线（add_runtime）承担。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from memos.project_dbs.exceptions import (
    DomainInUseError,
    DomainLimitExceededError,
    DomainNotFoundError,
    DomainRenameConflictError,
    SpaceNotFoundError,
)
from memos.project_dbs.item import AddOutcome, AddStage, DomainUpdate
from memos.project_dbs.item import Domain as DomainRow

from .types import (
    Domain,
    ProjectMemoryViews,
    ProjectTaskStatus,
    ProjectTaskView,
    Space,
)


if TYPE_CHECKING:
    from memos.project_dbs.base import BaseProjectDB
    from memos.project_dbs.item import AddJob
    from memos.project_dbs.item import Space as SpaceRow

    from .add_view import RelationalProjectView


MAX_DOMAINS = 20


class ProjectMemoryService:
    """不依赖数据的校验先做；存储层不预先确认 Space 存在：get_space 读到才知道（404），
    create_domains 由插入发现（404），其余写入对不存在的 Space 什么也不做。
    存储层的异常换成对应的中文报错。"""

    def __init__(self, store: RelationalProjectView, project_db: BaseProjectDB):
        self.store = store
        self.project_db = project_db

    # ═════════════════════════════════ Space ═════════════════════════════════

    def create_space(
        self,
        project_id: str,
        space_name: str,
        instructions: str = "",
        domains: list[dict] | None = None,
    ) -> Space:
        """建空间，记在请求给的项目下；项目由网关鉴权后传入，建好之后不变。"""
        if not project_id or not project_id.strip():
            raise ValueError("project_id 不能为空")
        if not space_name or not space_name.strip():
            raise ValueError("space_name 不能为空")
        domains = domains or []
        names = _new_domain_names(domains)
        try:
            row, created = self.project_db.create_space(
                project_id.strip(),
                space_name.strip(),
                instructions or None,
                [
                    DomainRow(domain=name, description=_description(d))
                    for d, name in zip(domains, names, strict=True)
                ],
            )
        except DomainLimitExceededError as e:
            raise ValueError(f"每个 Space 最多 {MAX_DOMAINS} 个领域") from e
        return self._space_of(row, _in_request_order(created, names))

    def get_space(self, space_id: str) -> Space:
        try:
            (row,) = self.project_db.assert_spaces([space_id])
        except SpaceNotFoundError as e:
            raise _space_missing(space_id) from e
        return self._space_of(row, self.project_db.list_domains(space_id))

    def update_space(
        self, space_id: str, space_name: str | None = None, instructions: str | None = None
    ) -> None:
        name = None if space_name is None else _space_name(space_name)
        self.project_db.update_space(space_id, name, instructions)

    def delete_space(self, space_id: str) -> None:
        self.project_db.delete_space(space_id)  # 不存在的 Space 什么也不做

    @staticmethod
    def _space_of(row: SpaceRow, domains: list[DomainRow]) -> Space:
        return Space(
            space_id=row.id,
            space_name=row.space_name,
            instructions=row.instructions or "",
            project_id=row.project_id,
            domains=[_api_domain(d) for d in domains],
            create_time=row.create_time.isoformat(),
            update_time=row.update_time.isoformat(),
        )

    # ═════════════════════════════════ 领域 ══════════════════════════════════

    def create_domains(self, space_id: str, domains: list[dict]) -> list[dict]:
        """登记领域，只返回这次新登记的（按请求里的顺序；已登记的同名领域跳过）。"""
        names = _new_domain_names(domains)
        try:
            added = self.project_db.create_domains(
                space_id,
                [
                    DomainRow(domain=name, description=_description(d))
                    for d, name in zip(domains, names, strict=True)
                ],
            )
        except SpaceNotFoundError as e:
            raise _space_missing(space_id) from e
        except DomainLimitExceededError as e:
            raise ValueError(f"每个 Space 最多 {MAX_DOMAINS} 个领域") from e
        return [_api_domain(d).to_api() for d in _in_request_order(added, names)]

    def update_domains(self, space_id: str, domains: list[dict]) -> None:
        """每项 {domain_id, new_name?, description?}。改名同步到已有主题。"""
        ids = _update_ids(domains)
        blank = next((i for d, i in zip(domains, ids, strict=True) if _new_name(d) == ""), None)
        if blank is not None:
            # 改成空白名称是改名冲突；报错里的原名称只在这条路径上读
            old = {d.id: d.domain for d in self.project_db.list_domains(space_id)}.get(blank)
            if old is None:
                raise ValueError(f"领域未登记：{blank}")
            raise ValueError(f"领域改名冲突：{old} → ")
        updates = [
            DomainUpdate(
                domain_id=domain_id, new_domain=_new_name(d), description=d.get("description")
            )
            for d, domain_id in zip(domains, ids, strict=True)
        ]
        try:
            self.project_db.update_domains(space_id, updates)
        except DomainNotFoundError as e:
            raise ValueError(f"领域未登记：{e.domain_id}") from e
        except DomainRenameConflictError as e:
            raise ValueError(f"领域改名冲突：{e.old} → {e.new}") from e

    def delete_domains(self, space_id: str, domain_ids: list[str]) -> None:
        ids = _delete_ids(domain_ids)
        try:
            self.project_db.delete_domains(space_id, ids)
        except DomainInUseError as e:
            raise ValueError(f"领域仍被主题引用，不能删除：{e.names}") from e

    def list_domains(self, space_id: str) -> list[dict]:
        return [_api_domain(d).to_api() for d in self.project_db.list_domains(space_id)]

    # ═════════════════════════════════ 删除 ══════════════════════════════════

    def delete(self, req: Any) -> dict[str, Any] | None:
        if not getattr(req, "space_id", None):
            # Topic IDs only: the topics may be in different spaces; unknown IDs are ignored.
            self.project_db.delete_topics(list(getattr(req, "memory_ids", None) or []))
            return None
        # space_id: clear the space's memory (topics and Episodes); the space and its domains stay.
        try:
            self.project_db.clear_space(req.space_id)
        except SpaceNotFoundError as e:
            raise LookupError("Space 不存在") from e
        return None

    # ═════════════════════════════════ 任务状态 ════════════════════════════════

    def task_status(self, task_id: str, project_id: str | None = None) -> dict[str, Any] | None:
        """get/status: the project-memory status of a Task; None when it is unknown.

        With project_id every Episode holding the Task's messages must belong to that project,
        otherwise the Task is unknown here. Without it the project is not checked."""
        jobs = self.project_db.get_task_jobs(task_id)
        if not jobs or (
            project_id is not None and any(job.project_id != project_id for job in jobs)
        ):
            return None
        status = min((_job_status(job) for job in jobs), key=_STATUS_PRIORITY.index)
        memory_ids = sorted({topic for job in jobs for topic in job.topic_ids or []})
        # A message accepted into several Spaces counts once.
        open_messages: set[tuple[str, int]] = set()
        for job in jobs:
            task_range = _task_range(job, task_id)
            if job.stage == AddStage.EPISODE_OPEN and task_range:
                open_messages.update(
                    (job.conversation_key, seq) for seq in range(task_range[0], task_range[1] + 1)
                )
        error = None
        if status == "failed":
            # The first non-empty error, as before.
            error = next(
                (
                    dumped
                    for job in jobs
                    if job.error and (dumped := job.error.model_dump(mode="json"))
                ),
                None,
            )
        return ProjectTaskStatus(
            task_id=task_id,
            status=status,
            memory_views=ProjectMemoryViews(
                updated=len(memory_ids),
                project=ProjectTaskView(
                    memory_ids=memory_ids,
                    open_episode_messages=len(open_messages),
                    error=error,
                ),
            ),
        ).model_dump(exclude_none=True)


# ═════════════════════════════════ 参数整理 ══════════════════════════════════


def _reject_batch_duplicates(names: list[Any], what: str = "领域重名") -> None:
    """领域批量操作：同一批里出现两次的名称或 domain_id 整批失败（PRD 领域管理共同规则）。"""
    seen: set[str] = set()
    dup: list[str] = []
    for n in names:
        key = str(n).strip() if n is not None else ""
        if key in seen and key not in dup:
            dup.append(key)
        seen.add(key)
    if dup:
        raise ValueError(f"同一批里{what}：{dup}")


def _space_missing(space_id: str) -> LookupError:
    return LookupError(f"Space 不存在：{space_id}")


def _space_name(space_name: str) -> str:
    if not space_name.strip():
        raise ValueError("space_name 不能为空")
    return space_name.strip()


def _new_domain_names(domains: list[Any]) -> list[str]:
    """create 一批领域的名称：去掉首尾空白；有空的、同一批里重名的整批失败。"""
    names: list[str] = []
    for d in domains:
        name = (d.get("name") if isinstance(d, dict) else d) or ""
        if not str(name).strip():
            raise ValueError("领域名称不能为空")
        names.append(str(name).strip())
    _reject_batch_duplicates(names)
    return names


def _description(d: Any) -> str:
    return (d.get("description") or "") if isinstance(d, dict) else ""


def _update_ids(domains: list[dict]) -> list[str]:
    """update_domains 每项的 domain_id：去掉首尾空白；有空的、同一批里重复的整批失败。"""
    ids = [str(d.get("domain_id") or "").strip() for d in domains]
    if not all(ids):
        raise ValueError("domain_id 不能为空")
    _reject_batch_duplicates(ids, " domain_id 重复")
    return ids


def _delete_ids(domain_ids: list[Any]) -> list[str]:
    """与 update_domains 一样先去掉首尾空白；空的忽略（PRD），同一批里重复的整批失败。"""
    ids = [i for i in (str(x or "").strip() for x in domain_ids) if i]
    _reject_batch_duplicates(ids, " domain_id 重复")
    return ids


def _new_name(d: dict) -> str | None:
    """update_domains 一项的新名称，去掉首尾空白；没传或传空串不改名（None）。"""
    return d["new_name"].strip() if d.get("new_name") else None


def _in_request_order(rows: list[DomainRow], names: list[str]) -> list[DomainRow]:
    """存储返回的新领域按请求里的顺序排（同一批名称不重复）。"""
    order = {name: i for i, name in enumerate(names)}
    return sorted(rows, key=lambda d: order[d.domain])


def _api_domain(row: DomainRow) -> Domain:
    return Domain(name=row.domain, description=row.description, domain_id=row.id or "")


# ═════════════════════════════════ 任务状态读取 ══════════════════════════════

# 一个 Episode 自己的状态；还在积累（EPISODE_OPEN）的算完成，其中未处理的消息另计。
_OUTCOME_STATUS = {
    AddOutcome.PENDING: "in_progress",
    AddOutcome.COMMITTED: "completed",
    AddOutcome.STAGED: "completed",
    AddOutcome.SKIPPED: "completed",
    AddOutcome.FAILED: "failed",
}
# 整个任务取最急的一个：还在跑优先于失败，两者都优先于完成。
_STATUS_PRIORITY = ("in_progress", "failed", "completed")


def _job_status(job: AddJob) -> str:
    # failed 先判：任何阶段的失败都算失败。
    if job.outcome == AddOutcome.FAILED:
        return "failed"
    if job.stage == AddStage.EPISODE_OPEN:
        return "completed"
    return _OUTCOME_STATUS[job.outcome]  # AddJob 已校验 outcome，不在表里的值进不来


def _organize(job: AddJob) -> dict[str, Any]:
    """The Add-maintained organize_result keys (task_ranges, task_owners, ...)."""
    return (job.organize_result.model_extra or {}) if job.organize_result is not None else {}


def _task_range(job: AddJob, task_id: str) -> list[int] | None:
    return (_organize(job).get("task_ranges") or {}).get(task_id)
