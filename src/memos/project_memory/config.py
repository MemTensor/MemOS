"""Models, embeddings and storage for project memory.

Project memory uses LLMFactory and EmbedderFactory with separate settings because its
prompts require temperature 0 while MOS_CHAT_TEMPERATURE defaults to 0.8. Unset model
settings inherit core defaults. Generation shares one LLM. Jev can vary by group.

| Environment variable | Default | Purpose |
| --- | --- | --- |
| PROJECT_MEMORY_LLM_BACKEND | openai | LLMFactory backend such as openai, qwen, deepseek, vllm or ollama |
| PROJECT_MEMORY_LLM_MODEL | MOS_CHAT_MODEL | Extraction, updates, merges and Topic assignment |
| PROJECT_MEMORY_LLM_API_BASE | OPENAI_API_BASE | |
| PROJECT_MEMORY_LLM_API_KEY | OPENAI_API_KEY | |
| PROJECT_MEMORY_LLM_TEMPERATURE | 0 | |
| PROJECT_MEMORY_LLM_MAX_TOKENS | 4096 | |
| PROJECT_MEMORY_LLM_THINKING_MODE | Provider default | OpenAI-compatible Chat Completions thinking.type (enabled or disabled) |
| PROJECT_MEMORY_JEV_URL | Unset | Default Jev endpoint. Groups without an endpoint use the fallback path. |
| PROJECT_MEMORY_JEV_API_KEY | Unset | Default Jev bearer token |
| PROJECT_MEMORY_JEV_MODEL | Unset | Default model name for Jev |
| MEMOS_PROJECT_SEARCH_PROVIDER_WORKERS | 12 | Concurrent query embeddings and personal recalls per search service. Values outside 1-16 use the default. |
| PROJECT_MEMORY_GET_TIMEOUT_MS | 1500 | Total lookup time by ID in ms, including queue and query time, scaled by MEMOS_PROJECT_RETRIEVAL_TIME_SCALE |
| PROJECT_MEMORY_JEV_TIMEOUT | 30 | Default Jev request timeout in seconds |
| PROJECT_MEMORY_JEV_<GROUP>_* | Group defaults | URL, API_KEY, MODEL and TIMEOUT each inherit the default when absent. A group needs a URL. Groups include segment, chatter, topic, merge_decision and merge_experience. |
| PROJECT_MEMORY_EMBEDDER_* | MOS_EMBEDDER_* | BACKEND / PROVIDER / MODEL / API_BASE / API_KEY / DIMENSION / SEND_DIMENSIONS |
| PROJECT_DB_HOST / PORT / USER / PASSWORD / NAME / MAX_CONN | See memos.api.config | Add shares the connection pool managed by memos.project_dbs. |
| PROJECT_DB_TEXT_SEARCH_PARSER | zhparser | Chinese full-text configuration for shared tables. Use simple locally if zhparser is unavailable. |
| PROJECT_MEMORY_LIMITS_FILE | Unset | YAML or JSON overrides for selected keys in memos/configs/project_memory_limits.yaml |
| PROJECT_MEMORY_LIMIT_<KEY> | See YAML | Highest priority override, e.g. PROJECT_MEMORY_LIMIT_TOPIC_SUMMARY=200. Count each Chinese character or English word as one unit. |
| PROJECT_MEMORY_POSTGRES_SCHEMA | project_memory | Separate schema for project memory tables |
| PROJECT_MEMORY_DECISION_STATUS_TOP_K | 0 | Positive values enable multi-channel recall. Zero uses all active decisions and unresolved objections. |
| PROJECT_MEMORY_DECISION_SELECT | false | Enable dec.select to link up to three historical parents per new decision. |
| PROJECT_MEMORY_DECISION_PARTIAL | false | Allow dec.status to generate and validate retained clauses after partial replacement. |
| PROJECT_MEMORY_EXPERIENCE_TOPIC_MODE | all | Combine S4 experience candidates across Topics and use all or recall the top 12 (recall). |
| PROJECT_MEMORY_EXPERIENCE_PREFILTER | true | Prefilter S4 experience merges (true/1). When disabled (false/0), batch all distinct candidates and still review the merge. |
| PROJECT_MEMORY_ENTRY_TYPES | decision,experience,timeline | Comma-separated list with at least one type. For ablations, disabled types skip extraction, merge, commit, Topic creation criteria and summary inputs. |
| PROJECT_MEMORY_NAIVE_TZ | UTC | Time zone for naive Add chat_time values and read filters. Accepts a name such as Asia/Shanghai or an offset such as +08:00. |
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


# Project Add defaults. Lengths in units and chunk sizes are defined in
# configs/project_memory_limits.yaml. Worker settings live in add_queue/settings.py.
# The Episode close threshold and the S2 reading budget are independent token limits.
TURN_IDLE_SECONDS = 60
EPISODE_IDLE_SECONDS = 15 * 60
EPISODE_WAIT_SECONDS = 30 * 60
EPISODE_MAX_TURNS = 8
EPISODE_MAX_TOKENS = 12_000
CHARS_PER_TOKEN = 2
SEGMENT_MEMBER_CHARS = 1200
SEGMENT_AGENT_CHARS = 400

# Input projections and attachments
ROW_EMBED_CHARS = 8000
ROW_ARGUMENT_CHARS = 160
ROW_TOOL_PART_CHARS = 512
ROW_ERROR_CONTEXT_CHARS = 64
TURN_EMBED_CHARS = 6000
TURN_ARGUMENT_CHARS = 80
TURN_RESULT_END_CHARS = 40
VECTOR_ATTEMPTS = 3
VECTOR_ROW_BATCH_SIZE = 256
VECTOR_BACKFILL_TURNS = 100
VECTOR_FOREGROUND_SECONDS = 0.25
VECTOR_BACKGROUND_SECONDS = 30
ATTACHMENT_ATTEMPTS = 3
ATTACHMENT_CLAIM_SECONDS = 120
ATTACHMENT_CONTEXT_CHARS = 2000
ATTACHMENT_POLL_SECONDS = 0.5
ATTACHMENT_THREADS = 2

# S2. Attempts include the initial model output and its corrections.
EXTRACTION_ATTEMPTS = 3
EXTRACTION_WORKERS = 4
EXTRACTION_MIN_CHARS = 256
EXTRACTION_TOOL_LIMIT = 24
EXTRACTION_CITATIONS = 40
EXTRACTION_FEEDBACK_LIMIT = 8
EXPERIENCE_TOOL_CHARS = 512
EXPERIENCE_REVIEW_BATCH_CARDS = 3
USER_LANGUAGE_SAMPLE_CHARS = 120
DECISION_REVIEW_CONTEXT_CHARS = 120
CHATTER_CHARS = 800


# S3 assignment. Reserve mandatory candidates in addition to the recall limit.
TOPIC_RECALL_LIMIT = 20
TOPIC_QUERY_TERMS = 20
TOPIC_RECALL_WEIGHTS = {
    "topic_overview": 1.0,
    "recent_updates": 0.8,
    "index": 1.0,
    "anchors": 2.0,
    "conversation": 1.5,
    "explicit_reference": 2.0,
}
# S3 and S4 both downweight keys shared by too many candidates.
ANCHOR_FREQUENCY_FLOOR = 3
ANCHOR_FREQUENCY_DIVISOR = 3
VERIFIED_ANCHOR_WEIGHT = 3
GATE_PREDECESSOR = True
STAGE_NO_EVIDENCE = "single"  # "off" | "single" | "all"
INSTRUCTION_BUDGET = 3000
ASSIGNMENT_QUOTES = 4
QUOTED_CANDIDATES = 5
RECENT_DECISION_QUOTES = 3
EPISODE_ANCHORS = 80

# Formation and staged Episode aging. The recent intake window does not
# change when a deployment overrides the timer's formation_interval.
FORMATION_BATCH_SIZE = 12
FORMATION_TOPIC_LIMIT = 24
FORMATION_PLANNING_RETRIES = 3
FORMATION_INTAKE_MINUTES = 30
FORMATION_MIN_COUNT = 3
FORMATION_MAX_COUNT = 10
FORMATION_VOLUME_STEP = 2
FORMATION_COMMON_TERM_MIN_BATCH = 4
FORMATION_SHARED_TERMS = 2
COLD_TOPICS = 5
MATURE_TOPICS = 25
STAGED_MAX_ATTEMPTS = 3
STAGED_MAX_DAYS = 7

# Model judgments, S4 routing, and Topic overview generation
TOPIC_JEV_CONFIDENCE = 0.60
COLD_TOPIC_CONFIDENCE = 0.55
JEV_YES_THRESHOLD = 0.70
JEV_NO_THRESHOLD = 0.30
JEV_FAILURES_BEFORE_OPEN = 3
JEV_COOLDOWN_SECONDS = 60.0
LLM_RETRIES = 1
SHARED_ENTRY_CONFIDENCE = 0.90
OVERVIEW_SECTION_CHARS = 200
OVERVIEW_ATTEMPTS = 2
S4_INVALID_ACTION_RETRIES = 1
S4_ENTRY_RECALL_LIMIT = 12
S4_EXPERIENCE_CONTEXT_CHARS = 400
S4_EXPERIENCE_BATCH_SIZE = 10
S4_EXPERIENCE_WORKERS = 4
S4_TOPIC_TITLE_CHARS = 120
S4_TOPIC_SUMMARY_CHARS = 240
S4_TOPIC_TIMELINE_CHARS = 80
S4_TOPIC_TIMELINE_LIMIT = 5

PROJECTION_BATCH_SIZE = 128
PROJECTION_CACHE_SECONDS = 1200
PROJECTION_CACHE_BYTES = 32 * 1024 * 1024
PROJECTION_CACHE_ITEMS = 2048


def extraction_chars(budget: int) -> int:
    """Convert a reading budget in tokens to the shared window size in characters."""
    return max(EXTRACTION_MIN_CHARS, CHARS_PER_TOKEN * budget)


@dataclass(frozen=True)
class RuntimeSettings:
    """PROJECT_MEMORY_<NAME> environment variables; the queue's are QueueSettings."""

    scan_seconds: int = 60
    formation_count: int = 5
    formation_interval: int = 1800
    input_budget: int = 12_000
    experience_extra_budget: int = 2_048

    @classmethod
    def from_env(cls) -> RuntimeSettings:
        return cls(
            **{
                name: type(default)(os.getenv(f"PROJECT_MEMORY_{name.upper()}", str(default)))
                for name, default in vars(cls()).items()
            }
        )

    def __post_init__(self) -> None:
        if min(vars(self).values()) <= 0:
            raise ValueError("Project memory runtime limits must be positive")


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
    """Return LLMConfigFactory arguments or None if no usable model is configured.

    Generation shares one LLM. Without Jev the original requests handle judgments too.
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
    """Resolve JevBackend settings, inheriting PROJECT_MEMORY_JEV_* per missing field.

    Return None to disable Jev for a group without a URL.
    """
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
                    "[ProjectMemory] %s_* configured without %s_URL or PROJECT_MEMORY_JEV_URL. Group disabled.",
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
        return None  # Other backends such as ollama use the core embedder.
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

    conflict_timeout_seconds: int = 900
    min_conflict_retries: int = 3
    warn_retries: int = 10
    warn_retry_ratio: float = 3.0

    # Independent limits for preparation/model errors and rolled-back claims.
    provider_timeout_seconds: int = 7200
    prepare_retries: int = 3
    max_retries: int = 10
    queue_size: int = 128
    hot_seconds: int = 1200
    wait_min_seconds: float = 1.0
    wait_max_seconds: float = 5.0
    model_retry_seconds: float = 5.0
    retry_max_seconds: float = 60.0
    pool_wait_seconds: float = 120.0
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
            if not isfinite(value) or value < 0 or (not value and field.name != "warn_retry_ratio"):
                raise ValueError(f"Invalid range for {name}")
            values[field.name] = value
        settings = cls(**values)
        if settings.wait_min_seconds > settings.wait_max_seconds:
            raise ValueError("S4 minimum wait exceeds maximum wait")
        return settings


@lru_cache(maxsize=1)
def s4_settings() -> S4Settings:
    return S4Settings.from_env()
