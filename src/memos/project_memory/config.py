"""项目记忆自己的配置：模型、向量模型、存储。全部走 MemOS 现成的工厂（LLMFactory / EmbedderFactory）。

为什么单独配：核心的 `llm` 温度是 `MOS_CHAT_TEMPERATURE`（默认 0.8），项目记忆的提示词要求温度 0。
没配的项一律退回核心的配置。生成任务共用大模型，Jev 可按组配置。

| 环境变量 | 默认 | 说明 |
| --- | --- | --- |
| PROJECT_MEMORY_LLM_BACKEND | openai | LLMFactory 的 backend：openai / qwen / deepseek / vllm / ollama … |
| PROJECT_MEMORY_LLM_MODEL | MOS_CHAT_MODEL | 抽取、更新、合并、归主题用的模型 |
| PROJECT_MEMORY_LLM_API_BASE | OPENAI_API_BASE | |
| PROJECT_MEMORY_LLM_API_KEY | OPENAI_API_KEY | |
| PROJECT_MEMORY_LLM_TEMPERATURE | 0 | |
| PROJECT_MEMORY_LLM_MAX_TOKENS | 4096 | |
| PROJECT_MEMORY_LLM_THINKING_MODE | 提供方默认 | OpenAI 兼容 Chat Completions 的 thinking.type，可设 enabled 或 disabled |
| PROJECT_MEMORY_JEV_URL | 无 | 默认 Jev 服务的地址；默认和分组均未设置时走无 Jev 路径 |
| PROJECT_MEMORY_JEV_API_KEY | 无 | 默认 Jev 的 Bearer token |
| PROJECT_MEMORY_JEV_MODEL | 无 | 默认 Jev 侧要选的模型名 |
| PROJECT_MEMORY_GET_TIMEOUT_MS | 1500 | 按 ID 读取项目记忆的总超时（毫秒），含排队和查询，沿用 MEMOS_PROJECT_RETRIEVAL_TIME_SCALE 倍率 |
| PROJECT_MEMORY_JEV_TIMEOUT | 30 | 默认 Jev 单次请求超时（秒） |
| PROJECT_MEMORY_JEV_<GROUP>_* | 继承默认组 | 分组 Jev 的 URL / API_KEY / MODEL / TIMEOUT；缺项逐项回退默认组，默认和分组都没有 URL 时该组未启用。`<GROUP>` 取 segment / chatter / topic / merge_decision / merge_experience |
| PROJECT_MEMORY_EMBEDDER_* | 核心的 embedder（MOS_EMBEDDER_*） | BACKEND / PROVIDER / MODEL / API_BASE / API_KEY / DIMENSION / SEND_DIMENSIONS |
| PROJECT_DB_HOST / PORT / USER / PASSWORD / NAME / MAX_CONN | 见 memos.api.config | 连接存储层 memos.project_dbs；Add 共用它的连接池 |
| PROJECT_DB_TEXT_SEARCH_PARSER | zhparser | 共享表的中文全文配置；本地没有 zhparser 时设 simple |
| PROJECT_MEMORY_LIMITS_FILE | 无 | 长度上限的 YAML/JSON 文件，只写要改的键；默认值见 memos/configs/project_memory_limits.yaml |
| PROJECT_MEMORY_LIMIT_<KEY> | 见上述 YAML | 单项覆盖，如 PROJECT_MEMORY_LIMIT_TOPIC_SUMMARY=200；按「字」计（一个汉字或一个英文单词），优先级最高 |
| PROJECT_MEMORY_POSTGRES_SCHEMA | project_memory | 表建在这个 schema 下，与核心的表分开 |
| PROJECT_MEMORY_DECISION_STATUS_TOP_K | 0 | 正整数启用多路历史召回。0 使用全部有效 Decision 和未决异议 |
| PROJECT_MEMORY_DECISION_SELECT | false | 启用 dec.select 筛选，每条新 Decision 最多关联 3 条历史主项 |
| PROJECT_MEMORY_DECISION_PARTIAL | false | 允许 dec.status 生成并校验部分替代后的保留项 |
| PROJECT_MEMORY_EXPERIENCE_TOPIC_MODE | all | S4 经验所属 Topic 合并后全取（all）或共同召回 Top 12（recall） |
| PROJECT_MEMORY_EXPERIENCE_PREFILTER | true | S4 经验合并前预筛（true/1 开启，false/0 关闭）。关闭后全部去重候选直接分批，合并后复核仍执行 |
| PROJECT_MEMORY_ENTRY_TYPES | decision,experience,timeline | 启用的条目类型（逗号分隔，至少一个）；关闭的类型不抽取、不合并、不提交，也不计入 Topic 新建条件和 summary 输入，用于消融实验 |
| PROJECT_MEMORY_NAIVE_TZ | UTC | Add 的无时区 chat_time 和读取时的无时区日期筛选共用该配置，可用 `Asia/Shanghai` 等时区名或 `+08:00` 等 UTC 偏移 |
"""

from __future__ import annotations

import logging
import os

from dataclasses import dataclass, fields
from functools import lru_cache
from math import isfinite
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from collections.abc import Iterable


logger = logging.getLogger(__name__)

ENTRY_TYPE_NAMES = ("decision", "experience", "timeline")
ENTRY_TYPES_ENV = "PROJECT_MEMORY_ENTRY_TYPES"


def _env(name: str, *fallbacks: str, default: str | None = None) -> str | None:
    for key in (name, *fallbacks):
        val = os.getenv(key)
        if val not in (None, ""):
            return val
    return default


def decision_status_top_k() -> int:
    """Maximum prior decisions in one status judgment. Zero keeps full history."""
    key = "PROJECT_MEMORY_DECISION_STATUS_TOP_K"
    raw = (_env(key) or "0").strip()
    if not raw.isdecimal():
        raise ValueError(f"{key} must be a non-negative integer")
    return int(raw)


def _decision_flag(key: str) -> bool:
    value = (_env(key) or "false").strip().lower()
    if value not in {"true", "false", "1", "0"}:
        raise ValueError(f"{key} must be true or false")
    return value in {"1", "true"}


def decision_selection_enabled() -> bool:
    return _decision_flag("PROJECT_MEMORY_DECISION_SELECT")


def decision_partial_enabled() -> bool:
    return _decision_flag("PROJECT_MEMORY_DECISION_PARTIAL")


def experience_topic_mode() -> str:
    """Choose how to collect experience cards from the assigned Topics."""
    mode = (_env("PROJECT_MEMORY_EXPERIENCE_TOPIC_MODE") or "all").strip().lower()
    if mode not in ("all", "recall"):
        raise ValueError("PROJECT_MEMORY_EXPERIENCE_TOPIC_MODE must be all or recall")
    return mode


def experience_prefilter_enabled() -> bool:
    """Whether S4 should ask exp.relevant before batching experience candidates."""
    key = "PROJECT_MEMORY_EXPERIENCE_PREFILTER"
    value = (_env(key) or "true").strip().lower()
    if value not in {"true", "false", "1", "0"}:
        raise ValueError(f"{key} must be true, false, 1 or 0")
    return value in {"true", "1"}


def llm_config() -> dict[str, Any] | None:
    """返回 LLMConfigFactory 的入参；没有任何可用的模型配置时返回 None。

    生成任务共用大模型，Jev 不可用时仍由原业务请求处理所需判断。
    """
    p = "PROJECT_MEMORY_LLM"
    model = _env(f"{p}_MODEL", "MOS_CHAT_MODEL")
    api_key = _env(f"{p}_API_KEY", "OPENAI_API_KEY")
    if not model or not api_key:
        return None
    backend = _env(f"{p}_BACKEND", default="openai")
    options: dict[str, Any] = {
        "backend": backend,
        "config": {
            "model_name_or_path": model,
            "api_key": api_key,
            "api_base": _env(
                f"{p}_API_BASE", "OPENAI_API_BASE", default="https://api.openai.com/v1"
            ),
            "temperature": float(_env(f"{p}_TEMPERATURE", default="0")),
            "max_tokens": int(_env(f"{p}_MAX_TOKENS", default="4096")),
            "top_p": 1.0,
            "remove_think_prefix": True,
        },
    }
    mode_key = f"{p}_THINKING_MODE"
    if mode := _env(mode_key):
        if mode not in {"enabled", "disabled"} or backend != "openai":
            raise ValueError(
                f"{mode_key} requires enabled or disabled with the openai Chat Completions backend"
            )
        options["config"]["extra_body"] = {"thinking": {"type": mode}}
    return options


# One Jev service is enough for most deployments; a group may pick its own URL, key, model and
# timeout when one model answers a kind of question better than another.
JEV_GROUPS = (
    "segment",
    "chatter",
    "topic",
    "merge.decision",
    "merge.experience",
)


def _jev_prefix(group: str) -> str:
    return f"PROJECT_MEMORY_JEV_{group.upper().replace('.', '_')}"


def jev_config(group: str | None = None) -> dict[str, Any] | None:
    """`JevBackend` 的入参；`group` 给定时按该组的变量逐项解析，缺项回退默认的
    `PROJECT_MEMORY_JEV_*`。解析不到 URL 时返回 None（该组不启用，按业务走无 Jev 路径）。"""
    fields = ("URL", "API_KEY", "MODEL", "TIMEOUT")
    prefix = _jev_prefix(group) if group else "PROJECT_MEMORY_JEV"
    names = {field: f"{prefix}_{field}" for field in fields}
    url = _env(names["URL"], "PROJECT_MEMORY_JEV_URL")
    if not url:
        return None
    return {
        "url": url,
        "api_key": _env(names["API_KEY"], "PROJECT_MEMORY_JEV_API_KEY"),
        "model": _env(names["MODEL"], "PROJECT_MEMORY_JEV_MODEL"),
        "timeout": float(_env(names["TIMEOUT"], "PROJECT_MEMORY_JEV_TIMEOUT", default="30")),
    }


def jev_configs() -> dict[str, dict[str, Any]]:
    """Each enabled Jev group's `JevBackend` arguments, keyed by group.

    A group inherits every field it does not set from the default `PROJECT_MEMORY_JEV_*`, so a
    deployment that configures only the default URL gets the same service for every group. A
    group with its own variables but no resolvable URL is warned about and left disabled."""
    configs: dict[str, dict[str, Any]] = {}
    for group in JEV_GROUPS:
        config = jev_config(group)
        if config is None:
            prefix = _jev_prefix(group)
            if any(key.startswith(f"{prefix}_") for key in os.environ):
                logger.warning(
                    "[ProjectMemory] %s_* 已配置但没有可用 URL（%s_URL 或 PROJECT_MEMORY_JEV_URL），该组不启用",
                    prefix,
                    prefix,
                )
            continue
        configs[group] = config
    return configs


def build_llm() -> Any | None:
    cfg = llm_config()
    if cfg is None:
        return None
    from memos.configs.llm import LLMConfigFactory
    from memos.llms.factory import LLMFactory

    llm = LLMFactory.from_config(LLMConfigFactory.model_validate(cfg))
    logger.info(
        "[ProjectMemory] PROJECT_MEMORY_LLM = %s/%s",
        cfg["backend"],
        cfg["config"]["model_name_or_path"],
    )
    return llm


def embedder_config() -> dict[str, Any] | None:
    p = "PROJECT_MEMORY_EMBEDDER"
    backend = _env(f"{p}_BACKEND", "MOS_EMBEDDER_BACKEND")
    if backend != "universal_api":
        return None  # 其余后端（ollama 等）用核心的 embedder
    key = _env(f"{p}_API_KEY", "MOS_EMBEDDER_API_KEY")
    if not key:
        return None
    send_dimensions = _env(f"{p}_SEND_DIMENSIONS", default="true").lower() not in {"0", "false"}
    return {
        "backend": "universal_api",
        "config": {
            "provider": _env(f"{p}_PROVIDER", "MOS_EMBEDDER_PROVIDER", default="openai"),
            "api_key": key,
            "model_name_or_path": _env(f"{p}_MODEL", "MOS_EMBEDDER_MODEL", default="bge-m3"),
            "embedding_dims": int(_env(f"{p}_DIMENSION", "EMBEDDING_DIMENSION", default="1024"))
            if send_dimensions
            else None,
            "base_url": _env(f"{p}_API_BASE", "MOS_EMBEDDER_API_BASE"),
        },
    }


def build_embedder() -> Any | None:
    cfg = embedder_config()
    if cfg is None:
        return None
    from memos.configs.embedder import EmbedderConfigFactory
    from memos.embedders.factory import EmbedderFactory

    return EmbedderFactory.from_config(EmbedderConfigFactory.model_validate(cfg))


def embedding_dims() -> int:
    p = "PROJECT_MEMORY_EMBEDDER"
    return int(_env(f"{p}_DIMENSION", "EMBEDDING_DIMENSION", default="1024"))


def postgres_config(embedding_dimension: int | None = None) -> dict[str, Any]:
    """What the Add storage needs beyond its connection pool, which it shares with
    memos.project_dbs (PROJECT_DB_*)."""
    return {
        # The shared storage layer (memos.project_dbs, schema_name) reads the same variable.
        "schema_name": os.getenv("PROJECT_MEMORY_POSTGRES_SCHEMA", "project_memory"),
        "embedding_dimension": embedding_dimension or embedding_dims(),
        # zhparser in production; simple where the extension is not installed (tests).
        "text_search_parser": (os.getenv("PROJECT_DB_TEXT_SEARCH_PARSER") or "zhparser")
        .strip()
        .lower(),
    }


# ---------- entry types ----------
def _checked_types(names: Iterable[str]) -> frozenset[str]:
    selected = frozenset(names)
    if unknown := sorted(selected - set(ENTRY_TYPE_NAMES)):
        raise ValueError(
            f"{ENTRY_TYPES_ENV} has unknown entry types {unknown}; "
            f"choose from {', '.join(ENTRY_TYPE_NAMES)}"
        )
    if not selected:
        raise ValueError(f"{ENTRY_TYPES_ENV} must enable at least one entry type")
    return selected


def parse_entry_types(raw: str | None) -> frozenset[str]:
    """The entry types `PROJECT_MEMORY_ENTRY_TYPES` enables: a comma list of decision,
    experience and timeline (case and spaces ignored); unset or blank enables all three."""
    if raw is None or not raw.strip():
        return frozenset(ENTRY_TYPE_NAMES)
    return _checked_types(part.strip().lower() for part in raw.split(",") if part.strip())


# Read once: a deployment switches types with a restart, never per request.
ENTRY_TYPES = parse_entry_types(os.getenv(ENTRY_TYPES_ENV))


def enabled_entry_types(selected: Iterable[str] | None = None) -> frozenset[str]:
    """`selected` checked, or the configured types when None (Add's default everywhere)."""
    return ENTRY_TYPES if selected is None else _checked_types(selected)


@dataclass(frozen=True)
class S4Settings:
    """Environment keys are PROJECT_MEMORY_ADD_S4_<FIELD>."""

    conflict_timeout_seconds: int = 7200
    min_conflict_retries: int = 3
    warn_retries: int = 10
    warn_retry_ratio: float = 3.0

    retry_ratio: float = 0.10
    window_seconds: int = 600
    guaranteed_retries: int = 3
    max_retries: int = 10
    queue_size: int = 128
    hot_seconds: int = 1200
    wait_min_seconds: float = 1.0
    wait_max_seconds: float = 5.0
    model_retry_seconds: float = 5.0
    prepare_seconds: int = 1200

    @classmethod
    def from_env(cls) -> S4Settings:
        values = {}
        for field in fields(cls):
            name = f"PROJECT_MEMORY_ADD_S4_{field.name.upper()}"
            raw = _env(name)
            if raw is None:
                continue
            try:
                value = type(field.default)(raw)
            except ValueError as exc:
                raise ValueError(f"Invalid number for {name}") from exc
            if (
                not isfinite(value)
                or value < 0
                or (not value and field.name not in {"retry_ratio", "warn_retry_ratio"})
            ):
                raise ValueError(f"Invalid range for {name}")
            values[field.name] = value
        settings = cls(**values)
        if settings.retry_ratio > 1 or settings.max_retries < settings.guaranteed_retries:
            raise ValueError("Invalid S4 retry ratio or retry limits")
        if settings.wait_min_seconds > settings.wait_max_seconds:
            raise ValueError("S4 minimum wait exceeds maximum wait")
        return settings


@lru_cache(maxsize=1)
def s4_settings() -> S4Settings:
    return S4Settings.from_env()
