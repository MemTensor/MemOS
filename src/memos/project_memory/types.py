"""Data structures for the project memory view.

Add and merge operate on decisions, experiences, Episodes and messages in memory.
PostgreSQL stores them in relational tables. Decision and experience records follow
section 2.3 of their respective extraction and maintenance design reviews.
"""

from __future__ import annotations

import copy
import uuid

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field

from memos.project_dbs.evidence import source_records, source_user_ids
from memos.project_dbs.item import AddStage


# ── memory_type ────────────────────────────────────────────────────────────

PROJECT_SPACE = "ProjectSpaceMemory"
PROJECT_TOPIC = "ProjectTopicMemory"
PROJECT_DECISION = "ProjectDecisionMemory"
PROJECT_EXPERIENCE = "ExperienceMemory"
PROJECT_MESSAGE = "ProjectMessageMemory"
PROJECT_EPISODE = "ProjectEpisodeMemory"
PROJECT_TASK = "ProjectTaskMemory"

ROLE_MEMBER = "member"
ROLE_AGENT = "agent"
ROLE_TOOL = "tool"

# Experience actions (section 5.2 of the experience design)
EXP_ADD = "add"
EXP_UPDATE = "update"
EXP_CONFIRM = "confirm"
EXP_REFUTE = "refute"
EXP_ACTIONS = (EXP_ADD, EXP_UPDATE, EXP_CONFIRM, EXP_REFUTE)

EXP_VERIFIED = "verified"
EXP_CANDIDATE = "candidate"
EXP_FAILED = "failed_attempt"


def new_uuid() -> str:
    return str(uuid.uuid4())


def stable_uuid(key: str) -> str:
    """Return a stable UUID for a key used in indexing and deduplication."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"memos-project-memory:{key}"))


def time_key(t: Any) -> float:
    """Sort ISO times numerically. Assume UTC for naive values and sort invalid ones first."""
    if not t:
        return float("-inf")
    try:
        d = datetime.fromisoformat(str(t).replace("Z", "+00:00"))
    except ValueError:
        return float("-inf")
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.timestamp()


def later(a: Any, b: Any) -> Any:
    """Return the later time, preferring a nonempty value."""
    if not a:
        return b
    if not b:
        return a
    return a if time_key(a) >= time_key(b) else b


def as_list(v: Any) -> list[str]:
    """Normalize a single member or Agent ID or a list of IDs to a list."""
    if isinstance(v, list | tuple):
        return [str(x) for x in v if x]
    return [str(v)] if v else []


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


# ── Space ──────────────────────────────────────────────────────────────────


@dataclass
class Space:
    space_id: str
    space_name: str
    instructions: str = ""
    # The project supplied at Space creation never changes.
    project_id: str = ""
    # Clearing Topics advances the epoch. Check it before writes to reject older jobs.
    epoch: int = 0
    create_time: str = field(default_factory=now_iso)
    update_time: str = field(default_factory=now_iso)

    def to_props(self) -> dict[str, Any]:
        return {
            "space_id": self.space_id,
            "project_id": self.project_id,
            "space_name": self.space_name,
            "instructions": self.instructions,
            "epoch": self.epoch,
            "create_time": self.create_time,
            "update_time": self.update_time,
        }

    @classmethod
    def from_props(cls, p: dict[str, Any]) -> Space:
        return cls(
            space_id=p.get("space_id", ""),
            space_name=p.get("space_name", ""),
            instructions=p.get("instructions", "") or "",
            project_id=p.get("project_id", "") or "",
            epoch=int(p.get("epoch") or 0),
            create_time=p.get("create_time") or now_iso(),
            update_time=p.get("update_time") or now_iso(),
        )

    def to_api(self) -> dict[str, Any]:
        return {
            "space_id": self.space_id,
            "space_name": self.space_name,
            "instructions": self.instructions,
            "create_time": self.create_time,
            "update_time": self.update_time,
        }


# Conversation


@dataclass
class Msg:
    """Decisions use member and Agent messages. Experiences also use tool results."""

    id: str
    role: str  # member | agent | tool
    text: str
    chat_time: str
    user_id: str = ""
    name: str = ""
    tool_name: str = ""
    tool_args: str = ""
    tool_call_id: str = ""
    notes: list[dict[str, Any]] = field(
        default_factory=list
    )  # Experience notes written by the Agent
    seq: int = 0
    node_id: str = ""

    @property
    def is_member(self) -> bool:
        return self.role == ROLE_MEMBER

    @property
    def speaker(self) -> str:
        return self.name or self.user_id


@dataclass
class Source:
    conversation_id: str = ""
    message_id: str = ""
    quote: str = ""
    user_ids: list[str] = field(default_factory=list)
    episode_id: str | None = None

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Source:
        return cls(
            data.get("conversation_id") or "",
            data.get("message_id") or "",
            data.get("quote") or "",
            source_user_ids(data),
            data.get("episode_id"),
        )


@dataclass
class Episode:
    """A contiguous task in a conversation, shared by decisions and experiences."""

    id: str
    space_id: str
    conversation_id: str
    message_ids: list[str] = field(default_factory=list)
    # open: accumulating, closed: organized, pending: retry due, failed: retries exhausted.
    # Defer unclear assignments until the next Episode. Discard after clearing or deletion.
    state: str = "open"
    closed_reason: str = ""
    topic_ids: list[str] = field(default_factory=list)  # Assigned Topics
    prev_message_ids: list[str] = field(default_factory=list)  # Last Turn of the previous Episode
    prev_space_id: str = ""  # Source Space of a borrowed Turn on first write
    epoch: int = 0  # Space epoch at acceptance
    retries: int = 0  # Failed attempts to organize the Episode
    deferred: bool = False  # Already deferred once for unclear assignment
    task_ids: list[str] = field(default_factory=list)
    agent_id: Any = ""  # Preserve a single ID or a list of Agents in a group chat
    create_time: str = field(default_factory=now_iso)
    # Populated at runtime
    messages: list[Msg] = field(default_factory=list)
    prev: list[Msg] = field(default_factory=list)
    skip_reason: str = ""  # Reason for skipping assignment, e.g. unclear
    fence: Any = None  # Reject writes after Space deletion or clearing, or Topic deletion

    @property
    def members(self) -> list[Msg]:
        return [m for m in self.messages if m.is_member]

    @property
    def agents(self) -> list[Msg]:
        return [m for m in self.messages if m.role == ROLE_AGENT]

    @property
    def tools(self) -> list[Msg]:
        return [m for m in self.messages if m.role == ROLE_TOOL]

    def member_names(self) -> list[str]:
        seen: list[str] = []
        for m in self.prev + self.messages:
            if m.is_member and m.speaker and m.speaker not in seen:
                seen.append(m.speaker)
        return seen

    def to_props(self) -> dict[str, Any]:
        return {
            "conversation_id": self.conversation_id,
            "message_ids": list(self.message_ids),
            "episode_state": self.state,
            "closed_reason": self.closed_reason,
            "topic_ids": list(self.topic_ids),
            "prev_message_ids": list(self.prev_message_ids),
            "prev_space_id": self.prev_space_id,
            "epoch": self.epoch,
            "retries": self.retries,
            "deferred": self.deferred,
            "task_ids": list(self.task_ids),
            "agent_id": self.agent_id,
            "create_time": self.create_time,
        }

    @classmethod
    def from_node(cls, node_id: str, space_id: str, p: dict[str, Any]) -> Episode:
        return cls(
            id=node_id,
            space_id=space_id,
            conversation_id=p.get("conversation_id", ""),
            message_ids=list(p.get("message_ids") or []),
            state=p.get("episode_state", "open"),
            closed_reason=p.get("closed_reason", ""),
            topic_ids=list(p.get("topic_ids") or ([p["topic_id"]] if p.get("topic_id") else [])),
            prev_message_ids=list(p.get("prev_message_ids") or []),
            prev_space_id=p.get("prev_space_id") or "",
            epoch=int(p.get("epoch") or 0),
            retries=int(p.get("retries") or 0),
            deferred=bool(p.get("deferred")),
            task_ids=list(p.get("task_ids") or []),
            agent_id=p.get("agent_id") or "",
            create_time=p.get("create_time") or now_iso(),
        )


# Topics


@dataclass
class Topic:
    id: str = field(default_factory=new_uuid)
    space_id: str = ""
    name: str = ""
    summary: str = ""
    description: str = ""
    timeline: list[dict[str, Any]] = field(default_factory=list)
    sources: list[dict[str, Any]] = field(default_factory=list)
    create_time: str = field(default_factory=now_iso)
    update_time: str = field(default_factory=now_iso)

    @property
    def index_text(self) -> str:
        return f"{self.name}\n{self.summary}\n{self.description}"

    def related_user_ids(self) -> set[str]:
        return {user for source in self.sources for user in source_user_ids(source)}

    def related_agent_ids(self) -> set[str]:
        out: set[str] = set()
        for s in self.sources:
            out.update(as_list(s.get("agent_id")))
        return out

    def to_props(self) -> dict[str, Any]:
        return {
            "space_id": self.space_id,
            "topic_name": self.name,
            "topic_summary": self.summary,
            "topic_description": self.description,
            "timeline": copy.deepcopy(self.timeline),
            "topic_sources": copy.deepcopy(self.sources),
            "create_time": self.create_time,
            "update_time": self.update_time,
        }

    @classmethod
    def from_node(cls, node_id: str, p: dict[str, Any]) -> Topic:
        return cls(
            id=node_id,
            space_id=p.get("space_id", ""),
            name=p.get("topic_name", ""),
            summary=p.get("topic_summary", ""),
            description=p.get("topic_description", ""),
            timeline=list(p.get("timeline") or []),
            sources=list(p.get("topic_sources") or []),
            create_time=p.get("create_time") or now_iso(),
            update_time=p.get("update_time") or now_iso(),
        )


# Decisions


@dataclass
class ConflictItem:
    seq: int  # label c{seq} in the decision prompts; storage refers to the item by `id`
    content: str
    time: str
    user_ids: list[str] = field(default_factory=list)
    sources: list[Source] = field(default_factory=list)
    id: str | None = None  # stored child row; None until storage writes it

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "seq": self.seq,
            "content": self.content,
            "time": self.time,
            "user_ids": list(self.user_ids),
            # The child row carries one source; the list is kept for the in-memory snapshot.
            "source": self.sources[0].to_json() if self.sources else None,
            "sources": [s.to_json() for s in self.sources],
        }

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> ConflictItem:
        records = source_records(d, "sources") or source_records(d, "source")
        return cls(
            seq=int(d.get("seq", 0)),
            content=d.get("content", ""),
            time=d.get("time", ""),
            user_ids=list(d.get("user_ids") or []),
            sources=[Source.from_json(s) for s in records],
            id=d.get("id"),
        )


@dataclass
class HistoryItem:
    seq: int
    content: str
    time: str
    user_ids: list[str] = field(default_factory=list)
    sources: list[Source] = field(default_factory=list)
    reason: str = ""
    change_sources: list[Source] = field(default_factory=list)
    id: str | None = None  # stored child row; None until storage writes it

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "seq": self.seq,
            "content": self.content,
            "time": self.time,
            "user_ids": list(self.user_ids),
            # The child row carries one source and one change source; the lists stay in the
            # in-memory snapshot.
            "source": self.sources[0].to_json() if self.sources else None,
            "sources": [s.to_json() for s in self.sources],
            "reason": self.reason,
            "change_source": self.change_sources[0].to_json() if self.change_sources else None,
            "change_sources": [s.to_json() for s in self.change_sources],
        }

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> HistoryItem:
        sources = source_records(d, "sources") or source_records(d, "source")
        changes = source_records(d, "change_sources") or source_records(d, "change_source")
        return cls(
            seq=int(d.get("seq", 0)),
            content=d.get("content", ""),
            time=d.get("time", ""),
            user_ids=list(d.get("user_ids") or []),
            sources=[Source.from_json(s) for s in sources],
            reason=d.get("reason", "") or "",
            change_sources=[Source.from_json(s) for s in changes],
            id=d.get("id"),
        )


class InvariantError(AssertionError):
    """A failed pre-write invariant check prevents the write."""


@dataclass
class Decision:
    """A decision occupies one memory node with the current conclusion as its content."""

    id: str = field(default_factory=new_uuid)
    space_id: str = ""
    topic_ids: list[str] = field(default_factory=list)
    content: str = ""
    time: str = ""
    user_ids: list[str] = field(default_factory=list)
    sources: list[Source] = field(default_factory=list)
    conflicts: list[ConflictItem] = field(default_factory=list)
    history: list[HistoryItem] = field(default_factory=list)
    version: int = 1
    category: str = ""
    reason: str = ""
    user_labels: dict[str, str] = field(default_factory=dict)
    rev: int | None = None  # Transient revision at read time for conditional updates

    def items(self) -> dict[str, ConflictItem]:
        """Return active items I(D) (current, c1, c2, ...) for the second call and checks."""
        out = {
            "current": ConflictItem(0, self.content, self.time, list(self.user_ids), self.sources)
        }
        for c in self.conflicts:
            out[f"c{c.seq}"] = c
        return out

    def item_of(self, user_id: str) -> str | None:
        if user_id in self.user_ids:
            return "current"
        for c in self.conflicts:
            if user_id in c.user_ids:
                return f"c{c.seq}"
        return None

    def conflict(self, key: str) -> ConflictItem:
        for c in self.conflicts:
            if f"c{c.seq}" == key:
                return c
        raise KeyError(key)

    def check(self) -> None:
        seen: set[str] = set()
        for grp in [self.user_ids] + [c.user_ids for c in self.conflicts]:
            for u in grp:
                if u in seen:
                    raise InvariantError(
                        f"Invariant 1 violated: member {u} supports two conclusions"
                    )
                seen.add(u)
        if not self.user_ids:
            raise InvariantError(
                "Invariant 3 violated: the current conclusion needs at least one supporter"
            )

    def to_project(self) -> dict[str, Any]:
        return {
            "topic_ids": list(self.topic_ids),
            "space_id": self.space_id,
            "content": self.content,
            "time": self.time,
            "user_ids": list(self.user_ids),
            "source": self.sources[0].to_json() if self.sources else None,
            "sources": [s.to_json() for s in self.sources],
            "conflicts": [c.to_json() for c in self.conflicts],
            "history": [h.to_json() for h in self.history],
            "version": self.version,
            "category": self.category,
            "reason": self.reason,
            "user_labels": dict(self.user_labels),
        }

    @classmethod
    def from_node(cls, node_id: str, memory: str, p: dict[str, Any]) -> Decision:
        d = p.get("project") or {}
        records = source_records(d, "sources") or source_records(d, "source")
        return cls(
            id=node_id,
            space_id=d.get("space_id", ""),
            topic_ids=list(d.get("topic_ids") or ([d["topic_id"]] if d.get("topic_id") else [])),
            content=d.get("content") or memory,
            time=d.get("time", ""),
            user_ids=list(d.get("user_ids") or []),
            sources=[Source.from_json(s) for s in records],
            conflicts=[ConflictItem.from_json(c) for c in d.get("conflicts") or []],
            history=[HistoryItem.from_json(h) for h in d.get("history") or []],
            version=int(d.get("version", 1)),
            category=d.get("category", ""),
            reason=d.get("reason", "") or "",
            user_labels=dict(d.get("user_labels") or {}),
        )

    @property
    def index_text(self) -> str:
        """Index the current conclusion and all conflicts (decision design, section 5.2)."""
        return "\n".join([self.content] + [c.content for c in self.conflicts])


# Experiences


MERGE_CARD_FIELDS = (
    "task",
    "problem",
    "apply_conditions",
    "failed_attempt",
    "apply_steps",
    "why",
    "validation",
)
EXTRACT_CARD_FIELDS = (*MERGE_CARD_FIELDS, "signal", "status")
CARD_FIELDS = (*MERGE_CARD_FIELDS, "anchors")


@dataclass
class ExperienceCard:
    """Experience card with fields in info and top-level retrieval keys (section 2.3)."""

    id: str = field(default_factory=new_uuid)
    space_id: str = ""
    task: str = ""
    problem: str = ""
    apply_conditions: str | None = None
    failed_attempt: str | None = None
    apply_steps: str = ""
    why: str | None = None
    validation: str | None = None
    anchors: list[str] = field(default_factory=list)
    exp_status: str = EXP_CANDIDATE  # verified | candidate | failed_attempt
    signal: str = "none"  # test | build | review | user | none
    quality_score: float | None = None
    confidence: float = 0.5
    version: int = 1
    user_id: str = ""
    session_id: str = ""
    author_ids: list[str] = field(default_factory=list)
    use_count: int = 0
    topic_ids: list[str] = field(default_factory=list)
    time: str = ""
    last_supported_at: str = ""
    merged_into: str = ""
    node_status: str = "activated"  # activated | archived
    sources: list[dict[str, Any]] = field(default_factory=list)
    history: list[dict[str, Any]] = field(default_factory=list)
    rev: int | None = None  # Same as Decision.rev

    @property
    def memory_text(self) -> str:
        return "｜".join(x for x in (self.task, self.problem, self.apply_steps) if x)

    @property
    def index_text(self) -> str:
        return f"{self.task}\n{self.problem}"

    @property
    def visibility(self) -> str:
        return "private" if self.exp_status == EXP_CANDIDATE else "public"

    def card(self) -> dict[str, Any]:
        return {k: copy.deepcopy(getattr(self, k)) for k in CARD_FIELDS}

    def to_props(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "session_id": self.session_id,
            "visibility": self.visibility,
            "key": self.task,
            "confidence": round(self.confidence, 4),
            "version": self.version,
            "topic_ids": list(self.topic_ids),
            "anchors": list(self.anchors),
            "info": {
                "task": self.task,
                "problem": self.problem,
                "apply_conditions": self.apply_conditions,
                "failed_attempt": self.failed_attempt,
                "apply_steps": self.apply_steps,
                "why": self.why,
                "validation": self.validation,
                "exp_status": self.exp_status,
                "signal": self.signal,
                "quality_score": self.quality_score,
                "author_ids": list(self.author_ids),
                "use_count": self.use_count,
                "time": self.time,
                "last_supported_at": self.last_supported_at,
                "merged_into": self.merged_into,
            },
            "sources": copy.deepcopy(self.sources),
            "history": copy.deepcopy(self.history),
        }

    @classmethod
    def from_node(cls, node_id: str, p: dict[str, Any]) -> ExperienceCard:
        info = p.get("info") or {}
        return cls(
            id=node_id,
            space_id=p.get("user_name", ""),
            task=info.get("task") or p.get("key", ""),
            problem=info.get("problem", ""),
            apply_conditions=info.get("apply_conditions"),
            failed_attempt=info.get("failed_attempt"),
            apply_steps=info.get("apply_steps", ""),
            why=info.get("why"),
            validation=info.get("validation"),
            anchors=list(p.get("anchors") or []),
            exp_status=info.get("exp_status", EXP_CANDIDATE),
            signal=info.get("signal", "none") or "none",
            quality_score=info.get("quality_score"),
            confidence=float(p.get("confidence", 0.5)),
            version=int(p.get("version", 1)),
            user_id=p.get("user_id", ""),
            session_id=p.get("session_id", ""),
            author_ids=list(info.get("author_ids") or []),
            use_count=int(info.get("use_count", 0)),
            topic_ids=list(p.get("topic_ids") or []),
            time=info.get("time", ""),
            last_supported_at=info.get("last_supported_at", ""),
            merged_into=info.get("merged_into", ""),
            node_status=p.get("status", "activated"),
            sources=source_records(p),
            history=list(p.get("history") or []),
        )

    def has_evidence(self) -> bool:
        """Both success and failure need a matching evidence source and validation quote."""
        return (
            self.exp_status in (EXP_VERIFIED, EXP_FAILED)
            and self.signal in ("test", "build", "review", "user")
            and bool((self.validation or "").strip())
        )


# Project task status returned by GET /product/scheduler/status


class ProjectTaskView(BaseModel):
    """Project memory left by a task in memory_views.project."""

    memory_ids: list[str] = Field(default_factory=list)  # Topics from the commit receipt
    # Messages of this Task still waiting in an open Episode (0 once every Episode closed).
    open_episode_messages: int = 0
    metrics: dict[str, Any] | None = None  # timing and attributed model usage
    error: dict[str, Any] | None = None  # the first failed Episode's error, when failed


class ProjectMemoryViews(BaseModel):
    # A mixed task also carries the personal scheduler's original views.
    model_config = ConfigDict(extra="allow")
    project: ProjectTaskView


class ProjectTaskStatus(BaseModel):
    task_id: str
    status: Literal["running", "completed", "failed"]
    memory_views: ProjectMemoryViews


class EvalEpisodeStatus(BaseModel):
    episode_id: str
    stage: AddStage

    @computed_field
    @property
    def stage_name(self) -> str:
        return self.stage.name


class EvalTaskStatus(BaseModel):
    """Project-only polling. Terminal statuses require every Episode to have settled."""

    task_id: str
    episodes: list[EvalEpisodeStatus] = Field(min_length=1)

    @computed_field
    @property
    def status(self) -> Literal["episode_open", "running", "completed", "failed"]:
        stages = {episode.stage for episode in self.episodes}
        if stages - {AddStage.EPISODE_OPEN, AddStage.DONE, AddStage.FAILED}:
            return "running"
        if AddStage.EPISODE_OPEN in stages:
            return "episode_open"
        if AddStage.FAILED in stages:
            return "failed"
        return "completed"
