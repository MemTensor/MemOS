"""Shared PostgreSQL storage for project memory and its Add stages.

Add reads and writes the shared tables of `memos.project_dbs` (spaces, topics,
project_entries, messages, episodes, add_jobs); the messages rows go through the project_dbs
storage methods and are rebuilt whole here with `message_rows`. An Episode is a
`messages.message_seq` range of one conversation in one Space (`episodes`); its progress
through the stages (0 open, 1 segment, 2 extract, 3 topics, 4 entries, 5 done) is its
`add_jobs` row, claimed and advanced by the Add queue (`add_queue`). `load_episode` /
`read_staged` return one dict per Episode joining both rows, with Add's state from
`add_jobs.organize_result` lifted to top-level keys (see `episode_view`).

organize_result keys kept across stage hand-offs (PERSISTENT_KEYS); every other key is the
transient hand-off of the current stage (e.g. the Formation plan of a quiet Space):

- task_ranges   {task_id: [seq_start, seq_end]}: the messages each Add request (Task) put in
                this Episode; per-Task ownership for status, metrics, witnesses and replays;
- task_owners   {task_id: {"user_id", "accepted_at"}}: the caller and acceptance time of each;
- close         {"reason", "at"}: why and when the Episode was closed;
- anchors       the Episode's resource anchors, besides the drafts (add_jobs.drafts) and the
                summary (episodes.episode_summary); anchor_keys are derived on read;
- extract       {"at", "status", "windows_done", "carry", "draft_notes"}: S2's extraction
                report, null when the Episode had no window to process;
- boundary      {"starts", "continues_previous", "judged", "reasons"}: S1's boundary judgment
                ("switch": true on an Episode split off at a work switch);
- receipt       {"commit_key", "outcome", "topic_ids", "created_topic_ids", "warnings"}: the
                commit receipt; add_jobs.topic_ids holds the same topic ids and the outcome
                is derived from them (item.add_outcome), not stored;
- lanes         {"decision" | "experience" | "timeline": "committed" | "skipped"}: S4's entry
                lanes; a type switched off by PROJECT_MEMORY_ENTRY_TYPES is skipped;
- staged        {"status", "reason", "at", "attempts", "moved_to", "participant_topic_count",
                "awaiting_formation", "last_attempt_at"}: Default Topic
                state; status active (staged), moved (committed: episodes.topic_ids set and
                add_jobs.topic_ids once its entries are committed), archived /
                long_unassigned (skipped: its drafts are dropped);
- topic_plan S3's existing Topic assignments or an unfiled staging_episode for S4;
- last_error    the last retryable error (PipelineError shape); add_jobs.error is the final one;
- warnings      warnings raised before the commit (e.g. BOUNDARY_MODEL_UNAVAILABLE).
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta
from threading import BoundedSemaphore
from typing import TYPE_CHECKING, Any

from memos.project_dbs import sql
from memos.project_dbs.exceptions import PoolCapacityError
from memos.project_dbs.item import AddStage, add_outcome
from memos.project_dbs.message_rows import rebuild_messages
from memos.project_dbs.pool import checkout
from memos.project_dbs.postgres import json_value as json_value
from memos.project_dbs.sql import _INIT_LOCK_KEY as INIT_LOCK_KEY
from memos.project_memory import config
from memos.project_memory.types import as_list

from .add_evidence import anchor_keys
from .add_layout import aware_time, load_space_topics
from .config import s4_settings
from .entry_budget import remaining


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from datetime import datetime


PERSISTENT_KEYS = (
    "task_ranges",
    "task_owners",
    "close",
    "anchors",
    "extract",
    "boundary",
    "receipt",
    "lanes",
    "staged",
    "last_error",
    "topic_plan",
    "warnings",
)


def stage_name(stage: int) -> str:
    """The name of an Add stage in its job's events."""
    return AddStage(stage).name.lower()


@contextmanager
def add_cursor(cursor: Any, schema: str) -> Iterator[Any]:
    """A dictionary cursor on the connection of `cursor`, so in its transaction, with Add's
    unqualified table names resolved in `schema` for the rest of that transaction."""
    from psycopg2.extras import RealDictCursor

    with cursor.connection.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql.search_path(schema))
        yield cur


def _parsed(value: Any) -> datetime | None:
    return aware_time(value) if value else None


def conversation_id_of(conversation_key: str) -> str | None:
    """The caller's conversation id; requests without one use a `task:` key."""
    return None if conversation_key.startswith("task:") else conversation_key


def episode_view(row: dict[str, Any]) -> dict[str, Any]:
    """One Episode as the Add stages read it: the episodes and add_jobs columns plus the
    persistent organize_result keys lifted to the top level, under their historical names."""
    data = dict(row.get("organize_result") or {})
    kept = {key: data.pop(key) for key in PERSISTENT_KEYS if key in data}
    close = kept.get("close") or {}
    extract = kept.get("extract") or {}
    anchors = kept.get("anchors") or []
    receipt = kept.get("receipt") or {}
    staged = kept.get("staged") or {}
    skipped = set(receipt.get("rejected_decisions", ())) | set(receipt.get("failed_decisions", ()))
    if row["stage"] == AddStage.DONE and (receipt.get("merged_draft_ids") or skipped):
        # Formation still sees the evidence, but a cross-Topic update already landed in S4.
        done = set(receipt.get("merged_draft_ids", ()))
        row = {
            **row,
            "drafts": [
                {**draft, "committed": True} if draft["draft_id"] in done else draft
                for draft in row["drafts"]
                if draft["draft_id"] not in skipped
            ],
        }
    if row["stage"] == AddStage.EPISODE_OPEN:
        state = "open"
    elif extract.get("at"):
        state = "extracted"
    else:
        state = "closed"
    return {
        **row,
        # Not a column any more: the result of the stage, topic_ids and drafts.
        "outcome": add_outcome(row["stage"], row.get("receipt_topic_ids"), row["drafts"]).value,
        "organize_result": data,
        "conversation_id": conversation_id_of(row["conversation_key"]),
        "state": state,
        "opened_at": row["create_time"],
        "last_turn_at": row["last_chat_time"],
        "next_retry_at": row["next_retry_time"],
        "updated_at": row["update_time"],
        "task_ranges": kept.get("task_ranges") or {},
        "task_owners": kept.get("task_owners") or {},
        "close_reason": close.get("reason"),
        "closed_at": _parsed(close.get("at")),
        "extracted_at": _parsed(extract.get("at")),
        "extract_status": extract.get("status"),
        "user_language_sample": extract.get("user_language_sample") or "",
        "anchors": anchors,
        "anchor_keys": anchor_keys(anchors),
        "draft_notes": extract.get("draft_notes") or [],
        "boundary": kept.get("boundary"),
        "topic_plan": kept.get("topic_plan"),
        "commit_key": receipt.get("commit_key"),
        "result": {**receipt, "topic_ids": list(row.get("receipt_topic_ids") or [])},
        "created_topic_ids": receipt.get("created_topic_ids") or [],
        "warnings": kept.get("warnings") or [],
        "last_error": kept.get("last_error"),
        "staged_status": staged.get("status"),
        "staged_reason": staged.get("reason"),
        "staged_at": _parsed(staged.get("at")),
        "staged_attempts": int(staged.get("attempts") or 0),
        "last_attempt_at": _parsed(staged.get("last_attempt_at")),
        "awaiting_formation": bool(staged.get("awaiting_formation")),
        "participant_topic_count": staged.get("participant_topic_count"),
        "moved_to_topic_id": staged.get("moved_to"),
    }


def task_at(task_ranges: dict[str, list[int]], seq: int) -> str | None:
    """The Task whose range in this Episode holds message `seq`."""
    for task_id, (start, end) in task_ranges.items():
        if start <= seq <= end:
            return task_id
    return None


def turn_id(turn_seq: int) -> str:
    """Conversation-local Turn identity, independent of client message IDs."""
    return f"turn:{turn_seq}"


def annotate_messages(episode: dict[str, Any], messages: list[dict[str, Any]]) -> list[dict]:
    """Messages in message_seq order with their Turn, owning Task and the Task's caller."""
    out = [dict(message) for message in messages]
    ranges = episode.get("task_ranges") or {}
    owners = episode.get("task_owners") or {}
    tasks = episode.get("task_ids") or []
    sole_task = tasks[0] if len(tasks) == 1 else None
    for message in out:
        task = task_at(ranges, message["message_seq"]) or message.get("task_id") or sole_task
        owner = owners.get(task) or {}
        caller = owner.get("user_id") or (
            episode.get("user_id") if sole_task and task == sole_task else None
        )
        message.update(
            turn_id=turn_id(message["turn_seq"]),
            origin_task_id=task,
            origin_user_id=caller,
            submitter_ids=owner.get("member_ids") or as_list(caller),
            accepted_at=message["accept_time"],
            conversation_id=conversation_id_of(message["conversation_key"]),
        )
    return out


def episode_turns(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The Turns of annotated messages: id, owning Task and caller, message count and range."""
    turns: dict[str, dict[str, Any]] = {}
    for message in messages:
        turn = turns.get(message["turn_id"])
        if turn is None:
            turn = turns[message["turn_id"]] = {
                "turn_id": message["turn_id"],
                "task_id": message["origin_task_id"],
                "user_id": message["origin_user_id"],
                "agent_id": message.get("agent_id"),
                "chat_time": message["chat_time"],
                "accepted_at": message["accept_time"],
                "seq_start": message["message_seq"],
                "message_count": 0,
            }
        turn["message_count"] += 1
        turn["seq_end"] = message["message_seq"]
    return list(turns.values())


def record_event(
    cursor: Any,
    project_id: str | None,
    episode_id: str,
    event: str,
    at: Any | None = None,
    *,
    stage: str | None = None,
    attempt: int | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    """Append one Episode lifecycle event in the caller's transaction (database clock if no time).

    If supplied, the project must match the project of the Episode's Space.
    """
    cursor.execute(
        sql.RECORD_EVENT,
        (event, at, stage, attempt, json_value(detail or {}), episode_id, project_id, project_id),
    )


def read_space(
    cursor: Any, space_id: str, *, lock: bool = False, shared: bool = False
) -> dict[str, Any] | None:
    """A Space row with Add's Formation state under its historical names, and the database
    clock. Unlocked reads also count Episodes staged after the last Formation
    (Formation stamps its own changes and spaces.last_formation_time with one clock).
    For locked reads, shared=True fences clear/delete without blocking ordinary writers.
    """
    cursor.execute(sql.read_space(lock, shared=shared), (space_id,))
    return cursor.fetchone()


class PostgresAddStore:
    """Add's storage over the shared project memory schema, on the connection pool of
    memos.project_dbs (which owns and closes it).

    The store serves every project: a row's project comes from the request or from the Space
    that owns it, never from the process environment."""

    def __init__(self, config: dict[str, Any], *, pool: Any) -> None:
        try:
            from psycopg2.extras import RealDictCursor
        except ImportError as exc:
            raise ImportError("Project memory Add requires the psycopg2 PostgreSQL driver") from exc

        self.schema_name = config.get("schema_name") or "project_memory"
        self.dim = int(config.get("embedding_dimension") or 1024)
        # The shared schema's full-text configuration; zhparser in production, simple in tests.
        self.text_search_parser = config.get("text_search_parser") or "simple"
        if self.text_search_parser not in ("simple", "zhparser"):
            raise ValueError("Text search parser must be zhparser or simple")
        self.text_search_config = f"{self.schema_name}.zh"
        if not 1 <= self.dim <= 16000:
            raise ValueError("Project memory embedding dimension must be between 1 and 16000")
        self._search_path = sql.search_path(self.schema_name)
        self._cursor_factory = RealDictCursor
        self.pool = pool
        # Limit concurrent S4 publishers so readers and lease renewals
        # can still borrow a connection when all results become ready.
        self._entry_slots = BoundedSemaphore(max(1, pool.maxconn - 1))
        with self.transaction() as cursor:
            # Same lock as memos.project_dbs, so the two installers never race.
            cursor.execute(sql.LOCK_INIT, (INIT_LOCK_KEY,))
            self._install(cursor)

    def _install(self, cursor: Any) -> None:
        """Check the shared schema, extensions and vector dimension.

        The database is built beforehand or by memos.project_dbs with PROJECT_DB_AUTO_INIT=true.
        """
        cursor.execute(sql.HAS_TEXT_CONFIG, (self.schema_name,))
        # An installed zh configuration is used as is, whatever parser it was created with.
        zh_installed = cursor.fetchone() is not None
        needs_parser = self.text_search_parser == "zhparser" and not zh_installed
        # vector: embedding columns; btree_gist: the EXCLUDE constraint on Episode ranges.
        required = sql.required_extensions("zhparser" if needs_parser else "simple")
        cursor.execute(sql.INSTALLED_EXTENSIONS, (required,))
        missing = sorted(set(required) - {row["extname"] for row in cursor.fetchall()})
        if missing:
            raise RuntimeError(
                f"PostgreSQL extensions {missing} are not installed; run CREATE EXTENSION with a "
                "privileged account (vector and btree_gist are required), or set "
                "PROJECT_DB_TEXT_SEARCH_PARSER=simple without zhparser"
            )

        cursor.execute(sql.HAS_SCHEMA, (self.schema_name,))
        if cursor.fetchone() is None:
            cursor.execute(sql.create_schema(self.schema_name))
        cursor.execute(sql.EMBEDDING_DIMENSION, (f"{self.schema_name}.topics",))
        installed = cursor.fetchone()
        if installed and installed["atttypmod"] > 0 and installed["atttypmod"] != self.dim:
            raise RuntimeError(
                f"{self.schema_name}.topics stores {installed['atttypmod']}-dimension vectors; "
                f"the embedder is configured for {self.dim}"
            )

    @contextmanager
    def _entry_slot(self) -> Iterator[None]:
        from .entry_checkpoint import active

        if not active():
            yield
            return
        left = remaining()
        wait = s4_settings().pool_wait_seconds
        if not self._entry_slots.acquire(timeout=min(wait, left) if left is not None else wait):
            raise PoolCapacityError("Waiting for an S4 database slot")
        try:
            remaining()
            yield
        finally:
            self._entry_slots.release()

    @contextmanager
    def transaction(self, *, readonly: bool = False) -> Iterator[Any]:
        """Yield a dictionary cursor and commit all writes as one unit."""
        with self._entry_slot():
            connection = checkout(self.pool)
            try:
                # Cancellation or deadline expiry can race a long pool wait.
                remaining()
                with connection, connection.cursor(cursor_factory=self._cursor_factory) as cursor:
                    if readonly:
                        cursor.execute(sql.READ_ONLY)
                    cursor.execute(self._search_path)
                    yield cursor
            finally:
                self.pool.putconn(connection)

    # ---------- spaces ----------
    def read_space(self, space_id: str) -> dict[str, Any] | None:
        with self.transaction(readonly=True) as cursor:
            return read_space(cursor, space_id)

    # ---------- Episodes ----------
    def load_episode(self, episode_id: str) -> dict[str, Any] | None:
        """Load an Episode with its messages and Turns, and its predecessor likewise."""
        with self.transaction(readonly=True) as cursor:
            cursor.execute(sql.REPEATABLE_READ)
            episode = load_episode(cursor, episode_id)
            if episode is not None:
                previous_id = episode["previous_episode_id"]
                episode["previous"] = load_episode(cursor, previous_id) if previous_id else None
            return episode

    def record_event(
        self, episode_id: str, event: str, at: Any | None = None, **fields: Any
    ) -> None:
        with self.transaction() as cursor:
            record_event(cursor, None, episode_id, event, at, **fields)

    # ---------- Topics ----------
    def read_topics(
        self, space_id: str, *, topic_ids: Sequence[str] | None = None
    ) -> list[dict[str, Any]]:
        """A Space's Topics."""
        with self.transaction(readonly=True) as cursor:
            return load_space_topics(cursor, space_id, topic_ids)

    def read_candidates(self, episodes: list[dict], rank: Callable) -> dict[str, list[dict]]:
        return self.read_candidate_snapshot(episodes, rank)[0]

    def read_candidate_snapshot(
        self, episodes: list[dict], rank: Callable
    ) -> tuple[dict[str, list[dict]], set[str], dict[str, int]]:
        """Return candidates, visible titles and participation counts from the same Space snapshot.

        The ranker is purely local. Both indexed recall and model calls run outside
        this transaction.
        """
        from .add_algorithm import RecallIndex
        from .formation_policy import participant_topic_counts

        if not episodes:
            return {}, set(), {}
        space = episodes[0]["space_id"]
        if any(ep["space_id"] != space for ep in episodes):
            raise ValueError("A recall batch must belong to one Space")
        with self.transaction(readonly=True) as cur:
            cur.execute(sql.REPEATABLE_READ)
            cur.execute(sql.RECALL_SIGNALS, (space, space))
            topics = cur.fetchall()
            for topic in topics:
                topic["anchor_keys"] = anchor_keys(topic.get("anchors") or [])
                topic["recent_progress"] = list(reversed(topic.pop("latest") or []))
            index = RecallIndex(space, topics)
            titles = {t["topic_name"] for t in index.by_id.values()}
            counts = participant_topic_counts(episodes, index.by_id.values())
            selected = {ep["id"]: rank(ep, index) for ep in episodes}
            ids = sorted({row["id"] for rows in selected.values() for row in rows})
            if not ids:
                return selected, titles, counts
            full = {t["id"]: t for t in load_space_topics(cur, space, ids)}
        return (
            {
                eid: [{**full[row["id"]], "recall": row["recall"]} for row in rows]
                for eid, rows in selected.items()
            },
            titles,
            counts,
        )

    # ---------- Default Topic ----------
    def staged_space_ids(self) -> list[str]:
        """Spaces that still hold staged Episodes awaiting Formation."""
        with self.transaction(readonly=True) as cursor:
            cursor.execute(sql.STAGED_SPACE_IDS)
            return [row["space_id"] for row in cursor.fetchall()]

    def recent_episode_count(self, space_id: str, now: datetime) -> int:
        """Space usage over the trailing intake window, including already filed Episodes."""
        with self.transaction(readonly=True) as cursor:
            cursor.execute(
                sql.RECENT_EPISODE_COUNT,
                (space_id, now - timedelta(minutes=config.FORMATION_INTAKE_MINUTES), now),
            )
            return cursor.fetchone()["n"]

    def staged_count(self, space_id: str) -> int:
        """Staged Episodes of a Space, without the read_staged page limit."""
        with self.transaction(readonly=True) as cursor:
            cursor.execute(sql.STAGED_COUNT, (space_id,))
            return int(cursor.fetchone()["n"])

    def unfinished_episode_ids(self, space_id: str) -> list[str]:
        """Closed Episodes of a Space that are still moving through the Add stages."""
        with self.transaction(readonly=True) as cursor:
            cursor.execute(sql.UNFINISHED_EPISODES, (space_id,))
            return [row["episode_id"] for row in cursor.fetchall()]

    def staged_episode_ids(self, space_id: str) -> list[str]:
        """Snapshot flush order, respecting any batches moved to the tail."""
        with self.transaction(readonly=True) as cursor:
            cursor.execute(sql.STAGED_EPISODE_IDS, (space_id,))
            return [row["id"] for row in cursor.fetchall()]

    def read_staged(
        self,
        space_id: str,
        limit: int = 50,
        *,
        episode_ids: list[str] | None = None,
        background: bool = False,
        prioritize_fresh: bool = False,
    ) -> list[dict[str, Any]]:
        """Rotate background work by wait time. Keep flush pages in conversation order."""
        with self.transaction(readonly=True) as cursor:
            cursor.execute(
                sql.read_formation_batch(prioritize_fresh) if background else sql.READ_STAGED,
                (space_id, episode_ids, episode_ids, limit),
            )
            rows = cursor.fetchall()
        staged = []
        for row in rows:
            previous_topics = list(row.pop("previous_topic_ids") or [])
            previous_receipt = row.pop("previous_receipt")
            previous_staged = row.pop("previous_staged") or {}
            episode = episode_view(row)
            episode["previous"] = (
                {
                    "topic_ids": previous_topics,
                    "topic_id": previous_topics[0] if previous_topics else None,
                    "result": {"topic_ids": list(previous_receipt or [])},
                    "staged_status": previous_staged.get("status"),
                    "moved_to_topic_id": previous_staged.get("moved_to"),
                }
                if row["previous_episode_id"]
                else None
            )
            staged.append(episode)
        return staged


def lock_batch_jobs(cur: Any, space: str, owner: str, batch: dict) -> None:
    """Prelock a multi-Episode batch in ID order before loading its owner or any Topic.

    The planning owner, the first assignment and the final receipt owner can differ.
    A single owner already has a locking read (or a guarded stage update).
    """
    ids = {owner}
    ids.update(u["episode_id"] for u in batch.get("staged_updates", ()))
    ids.update(
        ep["id"] for a in batch.get("assignments", ()) for ep in a.get("episodes", ()) if "id" in ep
    )
    ids.update(eid for edit in batch.get("topics", ()) for eid in edit["episode_ids"])
    if len(ids) > 1:
        cur.execute(sql.LOCK_BATCH_JOBS, (space, sorted(ids)))


def load_episode_header(
    cursor: Any, episode_id: str, *, lock: bool = False
) -> dict[str, Any] | None:
    """Read the Episode and its job without fetching or reconstructing source messages."""
    cursor.execute(sql.load_episode(lock), (episode_id,))
    row = cursor.fetchone()
    return episode_view(row) if row is not None else None


def load_episode(cursor: Any, episode_id: str, *, lock: bool = False) -> dict[str, Any] | None:
    """One Episode view with its messages (annotated, message_seq order, each with its
    `attachments` and their parse state) and Turns; `lock` takes the add_jobs row FOR UPDATE."""
    episode = load_episode_header(cursor, episode_id, lock=lock)
    if episode is None:
        return None
    cursor.execute(
        sql.EPISODE_MESSAGES,
        (
            episode["project_id"],
            episode["conversation_key"],
            episode["message_seq_start"],
            episode["message_seq_end"],
        ),
    )
    episode["messages"] = annotate_messages(episode, rebuild_messages(cursor.fetchall()))
    episode["turns"] = episode_turns(episode["messages"])
    episode["speaker_ids"] = list(
        dict.fromkeys(
            m["origin_user_id"]
            for m in episode["messages"]
            if m["role"] == "user" and m["origin_user_id"]
        )
    )
    episode["agent_id"] = next((m["agent_id"] for m in episode["messages"] if m["agent_id"]), None)
    episode["owner_task_id"] = (
        episode["turns"][0]["task_id"] if episode["turns"] else (episode["task_ids"] or [None])[0]
    )
    return episode
