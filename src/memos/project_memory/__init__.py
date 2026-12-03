"""项目记忆（Project Memory）：MemOS 新增的一种记忆 view（`project`）。

存储是 PostgreSQL 的关系表（memos.project_dbs 与 Add 流水线共用一套 schema）。

模块：
- `plugin`      插件入口：Add 运行时、Space 与领域接口、删除
- `service`     Space 与领域的 8 个接口、清空与删除主题
- `add_*`       Add 流水线：受理 → Episode → 抽取 → 归主题 → 合并 → 提交
- `decision` / `experience`  决策与经验的合并规则（Add 的 merge 阶段用）
- `retrieval` / `store` / `views`  检索服务（search、get_memory、get_message 的项目部分）
- `judge`       判定与生成的统一接口 judge() / write()
- `types`       数据结构（决策、经验、主题、动作）

延迟导入插件，是为了让算法与存储这几层能脱离完整 MemOS 依赖单独跑。
"""

from typing import Any


__all__ = ["CommunityProjectMemoryPlugin"]


def __getattr__(name: str) -> Any:
    if name == "CommunityProjectMemoryPlugin":
        from memos.project_memory.plugin import CommunityProjectMemoryPlugin

        return CommunityProjectMemoryPlugin
    raise AttributeError(name)
