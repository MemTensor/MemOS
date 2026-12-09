"""Receipt, turn ownership and closure for the project Add endpoint.

Acceptance is synchronous and model-free. It writes the request's messages as `messages` rows:
every message takes the conversation's next `message_seq` in chat_time order (an RFC 3339
date-time stored in UTC; ties keep the input order), every row-producing message takes a
`turn_seq` (a user message opens one, the first row-producing message of the request always
does, assistant and tool messages continue it), and each field of a message is cut into rows by
the rules of `add_rows`. A re-delivered message is stored again with new seqs: replay is the
caller's concern, not ours.

In each Space the request's turns join the conversation's open Episode, a contiguous
message_seq range (`episodes`) with its `add_jobs` row at stage 0 (EPISODE_OPEN); the Task that
sent them is recorded in `add_jobs.task_ids` and its range in `organize_result.task_ranges`.

Whether an Episode closes is decided by M02 (add_boundary.CloseRules): its turn count (distinct
`turn_seq`), the raw-text volume, a batch that does not continue its range and the end of a
request without a conversation id close it here (stage 1, SEGMENT); idle and maximum wait
(close_due_time) and flush close it through the storage (`close_due_episodes`,
`close_open_episodes`). Whether the member switched work is judged by S1 after the Episode
closed, so acceptance calls no model. Domains play no part in Add.
"""

from __future__ import annotations

import json

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from memos.api.project_fields import PROJECT_MAX_SPACES, normalize_str_list
from memos.project_dbs.item import AddStage, Message, add_status
from memos.project_dbs.postgres import insert_message_rows

from .add_boundary import CloseRules
from .add_chunks import ChunkSettings
from .add_ingestion import AddRequestError as AddRequestError
from .add_ingestion import normalize_turns, turn_source
from .add_metrics import task_metrics
from .add_rows import message_rows, produces_rows
from .add_store import json_value, record_event, stage_name


if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from memos.project_dbs.base import BaseProjectDB
    from memos.project_dbs.item import AddJob

    from .add_store import PostgresAddStore

OPEN = int(AddStage.EPISODE_OPEN)
SEGMENT = int(AddStage.SEGMENT)
# 整个任务取最急的一个：还在跑优先于失败，两者都优先于完成。
_STATUS_PRIORITY = ("running", "failed", "completed")


@dataclass(frozen=True)
class AcceptedAdd:
    task_id: str
    closed_episode_ids: list[str]
    project_id: str = ""
    conversation_key: str = ""
    # Every row this request wrote, in write order: the fast path after the commit embeds them
    # and the turns they closed, then their pending attachments go to the background parser.
    rows: tuple[Message, ...] = ()


@dataclass(frozen=True)
class _Request:
    project_id: str
    task_id: str
    user_id: str
    agent_id: str | None
    conversation_id: str | None
    conversation_key: str
    now: datetime


@dataclass
class _Turn:
    turn_seq: int
    messages: list[dict[str, Any]]

    @property
    def source(self) -> dict[str, Any]:
        return turn_source(self.messages)

    @property
    def start(self) -> int:
        return min(message["message_seq"] for message in self.messages)

    @property
    def end(self) -> int:
        return max(message["message_seq"] for message in self.messages)

    @property
    def chars(self) -> int:
        """Raw text of the turn: the length of every field of every message, in code points."""
        return field_lengths(self.messages)


def field_lengths(messages: list[dict[str, Any]]) -> int:
    """Raw text of these messages: content, each call's arguments and each attachment's text,
    counted once (the rows of a field overlap, so the longest row gives its length)."""
    lengths: dict[tuple[str, str], int] = {}
    for message in messages:
        for path, text in _fields(message):
            lengths[(message["message_id"], path)] = len(text)
    return sum(lengths.values())


def _fields(message: dict[str, Any]) -> list[tuple[str, str]]:
    out = [("/content", message.get("content") or "")]
    out += [
        (f"/tool_calls/{index}/function/arguments", (call.get("function") or {}).get("arguments") or "")
        for index, call in enumerate(message.get("tool_calls") or [])
    ]  # fmt: skip
    out += [
        (f"/attachments/{index}/text", item.get("text") or "")
        for index, item in enumerate(message.get("attachments") or [])
    ]  # fmt: skip
    return out


def request_agent(request: Any) -> str | None:
    """The Agent of the request: `info.related_id`, which the gateway sets to the Agent's
    internal id; messages.agent_id is NULL without one."""
    info = getattr(request, "info", None)
    agent = info.get("related_id") if isinstance(info, dict) else None
    return agent.strip() if isinstance(agent, str) and agent.strip() else None


def request_conversation(request: Any) -> str | None:
    """The conversation is the request's session_id; empty or the core's `default_session`
    means none. The `task:` prefix is reserved for requests without one."""
    conversation_id = getattr(request, "session_id", None)
    if conversation_id is not None and not isinstance(conversation_id, str):
        raise AddRequestError("INVALID_PARAM", "session_id must be a string")
    if conversation_id in (None, "", "default_session"):
        return None
    if conversation_id.startswith("task:"):
        raise AddRequestError("INVALID_PARAM", "session_id uses a reserved prefix")
    return conversation_id


class AddAcceptance:
    def __init__(
        self,
        store: PostgresAddStore,
        settings: CloseRules | None = None,
        clock: Callable[[], datetime] | None = None,
        db: BaseProjectDB | None = None,
    ) -> None:
        self.store = store
        self.settings = settings or CloseRules.from_env()
        self.clock = clock
        # Storage of the shared add_jobs: closing due or flushed Episodes and task status.
        self.db = db

    def accept(self, request: Any) -> AcceptedAdd:
        """Commit messages and ownership before handing any closed Episode to the scheduler."""
        # project_id is optional: the project is the one the Spaces belong to. When the request
        # names a project, Spaces outside it are not found.
        requested_project = getattr(request, "project_id", None)
        if not isinstance(requested_project, str) or not requested_project.strip():
            requested_project = None
        else:
            requested_project = requested_project.strip()
        user_id = request.user_id
        task_id = getattr(request, "task_id", None) or str(uuid4())
        try:
            spaces = normalize_str_list(getattr(request, "space_ids", None), "space_ids")
        except (TypeError, ValueError) as exc:
            raise AddRequestError("INVALID_PARAM", str(exc)) from exc
        if not isinstance(user_id, str) or not user_id.strip() or not spaces:
            raise AddRequestError("SCOPE_REQUIRED", "user_id and space_ids are required")
        if len(spaces) > PROJECT_MAX_SPACES:
            raise AddRequestError(
                "INVALID_PARAM", f"space_ids accepts at most {PROJECT_MAX_SPACES} IDs"
            )
        conversation_id = request_conversation(request)
        conversation_key = conversation_id or f"task:{task_id}"
        with self.store.transaction() as cursor:
            self._lock(cursor, "task", task_id)
            self._lock(cursor, "conversation", conversation_key)
            scopes = self._scopes(cursor, spaces)
            project_id = self._project(scopes, requested_project)
            now = self._now(cursor)
            ctx = _Request(
                project_id,
                task_id,
                user_id,
                request_agent(request),
                conversation_id,
                conversation_key,
                now,
            )
            messages = normalize_turns(request.messages, task_id, now)[0]
            turns, rows, batch_start = self._store_messages(cursor, ctx, messages)
            closed = []
            for space in scopes:
                closed.extend(self._append_space(cursor, ctx, space, turns, batch_start))
            return AcceptedAdd(task_id, closed, project_id, conversation_key, tuple(rows))

    def _lock(self, cursor: Any, key_type: str, key: str) -> None:
        lock_id = json.dumps([self.store.schema_name, key_type, key])
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock_id,))

    def _now(self, cursor: Any) -> datetime:
        if self.clock is not None:
            return self.clock()
        cursor.execute("SELECT clock_timestamp() AS current_time")
        return cursor.fetchone()["current_time"]

    def _scopes(self, cursor: Any, spaces: list[str]) -> list[dict[str, Any]]:
        cursor.execute(
            """SELECT s.id, s.project_id, s.resource_bindings
               FROM spaces s WHERE s.id = ANY(%s::text[])
               ORDER BY s.id FOR SHARE OF s""",
            (spaces,),
        )
        scopes = cursor.fetchall()
        if len(scopes) != len(spaces):
            raise AddRequestError("SPACE_NOT_FOUND", "Project memory Space was not found", 404)
        return scopes

    @staticmethod
    def _project(scopes: list[dict[str, Any]], requested: str | None) -> str:
        """The project the Spaces belong to; a request naming another project sees no Space."""
        projects = {scope["project_id"] for scope in scopes}
        if len(projects) != 1:
            raise AddRequestError("INVALID_PARAM", "space_ids must belong to one project")
        if requested is not None and projects != {requested}:
            raise AddRequestError("SPACE_NOT_FOUND", "Project memory Space was not found", 404)
        return projects.pop()

    def _store_messages(
        self,
        cursor: Any,
        ctx: _Request,
        messages: list[dict[str, Any]],
    ) -> tuple[list[_Turn], list[Message], int | None]:
        """Number the batch, group it into turns and insert the rows of every message.

        A message takes the conversation's next message_seq even when it produces no row (a
        system message, or nothing left once injected blocks were removed), so seqs can have
        holes. The turn of a row-producing message is a new one when it is a user message or
        the request's first row-producing message; assistant and tool messages continue it.
        Returns the batch's first message_seq as well: it, not the first row, is what tells
        whether the batch continues the open Episode.
        """
        cursor.execute(
            """SELECT COALESCE(MAX(message_seq), 0) AS last_seq,
                      COALESCE(MAX(turn_seq), 0) AS last_turn
               FROM messages WHERE project_id = %s AND conversation_key = %s""",
            (ctx.project_id, ctx.conversation_key),
        )
        found = cursor.fetchone()
        seq, turn_seq = found["last_seq"], found["last_turn"]
        settings = ChunkSettings.from_limits()
        calls: dict[str, Any] = {}
        turns: list[_Turn] = []
        rows: list[Message] = []
        current: _Turn | None = None
        first = True
        batch_start: int | None = None
        for message in messages:
            seq += 1
            if batch_start is None:
                batch_start = seq
            message["project_id"] = ctx.project_id
            message["conversation_key"] = ctx.conversation_key
            message["message_seq"] = seq
            message["agent_id"] = ctx.agent_id
            message["accept_time"] = ctx.now
            message["task_id"] = ctx.task_id
            if not produces_rows(message):
                continue
            if message["role"] == "user" or first:
                turn_seq += 1
                current = _Turn(turn_seq, [])
                turns.append(current)
            first = False
            message["turn_seq"] = turn_seq
            current.messages.append(message)  # type: ignore[union-attr]
            written = message_rows(message, calls=calls, settings=settings)
            rows.extend(written)
            calls.update(
                {call["id"]: call for call in message.get("tool_calls") or [] if call.get("id")}
            )
        insert_message_rows(cursor, rows)
        return turns, rows, batch_start

    def _append_space(
        self,
        cursor: Any,
        ctx: _Request,
        space: dict[str, Any],
        turns: list[_Turn],
        batch_start: int | None,
    ) -> list[str]:
        """Append this request's turns to the Space's open Episode, closing it at every reason
        M02 gives here (`CloseRules`): idle, a batch that does not continue the range, turn
        count and volume. A request without a conversation id closes after its last Turn."""
        cursor.execute(
            f"""SELECT j.episode_id AS id, j.accept_time, j.close_due_time,
                       e.message_seq_start, e.message_seq_end
                FROM add_jobs j JOIN episodes e ON e.id = j.episode_id
                WHERE j.space_id = %s AND j.conversation_key = %s
                  AND j.stage = {OPEN} FOR UPDATE OF j""",
            (space["id"], ctx.conversation_key),
        )
        episode = cursor.fetchone()
        closed = []
        if episode:
            reason = self._due_reason(episode, ctx.now)
            if reason:
                closed.append(self._close(cursor, episode["id"], reason, ctx.now))
                episode = None
        if episode and turns:
            # The batch must continue the open Episode: no other Space's messages in between.
            # The batch's first message counts even when it stores no row (a system message),
            # so a rowless head does not look like another Space's interleaving.
            reason = self.settings.before_turn(
                contiguous=batch_start is not None and batch_start == episode["message_seq_end"] + 1
            )
            if reason:
                closed.append(self._close(cursor, episode["id"], reason, ctx.now))
                episode = None
        count, size = self._current_volume(cursor, ctx, episode) if episode else (0, 0)
        for turn in turns:
            if episode is None:
                episode = self._open(cursor, ctx, space, turn)
                count, size = 0, 0
            else:
                self._extend(cursor, ctx, episode, turn)
            count += 1
            size += turn.chars
            self._turn_event(cursor, ctx, episode["id"], turn)
            reason = self.settings.after_turn(turns=count, characters=size)
            if reason:
                closed.append(self._close(cursor, episode["id"], reason, ctx.now))
                episode = None
        if episode is not None and turns and not ctx.conversation_id:
            # A request without a conversation id is one independent conversation: it closes
            # after the request's last message, not after every Turn.
            closed.append(self._close(cursor, episode["id"], "no_conversation", ctx.now))
        return closed

    @staticmethod
    def _current_volume(cursor: Any, ctx: _Request, episode: dict[str, Any]) -> tuple[int, int]:
        """Turns (distinct turn_seq) and raw text of the open Episode's range."""
        cursor.execute(
            """SELECT COUNT(DISTINCT field.turn_seq) AS turns,
                      COALESCE(SUM(field.length), 0) AS size
               FROM (SELECT m.turn_seq, m.message_seq, m.source_path,
                            MAX(m.source_end) AS length
                     FROM messages m
                     WHERE m.project_id = %s AND m.conversation_key = %s
                       AND m.message_seq BETWEEN %s AND %s
                     GROUP BY m.turn_seq, m.message_seq, m.source_path) field""",
            (
                ctx.project_id,
                ctx.conversation_key,
                episode["message_seq_start"],
                episode["message_seq_end"],
            ),
        )
        row = cursor.fetchone()
        return max(1, row["turns"]), int(row["size"])

    def _close_due(self, ctx: _Request, accept_time: datetime) -> datetime:
        """M02 owns the idle and maximum-wait windows."""
        return self.settings.close_due(accept_time, ctx.now)

    def _open(
        self, cursor: Any, ctx: _Request, space: dict[str, Any], turn: _Turn
    ) -> dict[str, Any]:
        episode_id = str(uuid4())
        times = [message["chat_time"] for message in turn.messages]
        # reopen: the latest closed Episode of this Space and conversation (a clear deletes the
        # Episodes from before it); the S1 / S3 / S4 claim gates of the job follow it.
        cursor.execute(
            f"""INSERT INTO episodes (id, space_id, conversation_key, message_seq_start,
                                      message_seq_end, previous_episode_id, first_chat_time,
                                      last_chat_time, create_time)
                VALUES (%s, %s, %s, %s, %s, (
                     SELECT e.id FROM episodes e
                       JOIN add_jobs j ON j.episode_id = e.id
                     WHERE e.space_id = %s AND e.conversation_key = %s
                       AND j.stage <> {OPEN}
                       AND e.message_seq_end < %s AND %s
                     ORDER BY e.message_seq_end DESC LIMIT 1
                ), %s, %s, %s)""",
            (
                episode_id,
                space["id"],
                ctx.conversation_key,
                turn.start,
                turn.end,
                space["id"],
                ctx.conversation_key,
                turn.start,
                ctx.conversation_id is not None,
                min(times),
                max(times),
                ctx.now,
            ),
        )
        organize = {
            "task_ranges": {ctx.task_id: [turn.start, turn.end]},
            "task_owners": {
                ctx.task_id: {"user_id": ctx.user_id, "accepted_at": ctx.now.isoformat()}
            },
        }
        close_due = self._close_due(ctx, ctx.now)
        cursor.execute(
            f"""INSERT INTO add_jobs (episode_id, space_id, conversation_key, user_id, task_ids,
                                      stage, accept_time, close_due_time, organize_result,
                                      update_time)
                VALUES (%s, %s, %s, %s, %s, {OPEN}, %s, %s, %s, %s)""",
            (
                episode_id,
                space["id"],
                ctx.conversation_key,
                ctx.user_id,
                [ctx.task_id],
                ctx.now,
                close_due,
                json_value(organize),
                ctx.now,
            ),
        )
        record_event(cursor, ctx.project_id, episode_id, "opened", ctx.now, stage=stage_name(OPEN))
        return {
            "id": episode_id,
            "accept_time": ctx.now,
            "close_due_time": close_due,
            "message_seq_start": turn.start,
            "message_seq_end": turn.end,
        }

    def _extend(self, cursor: Any, ctx: _Request, episode: dict[str, Any], turn: _Turn) -> None:
        times = [message["chat_time"] for message in turn.messages]
        cursor.execute(
            """UPDATE episodes SET message_seq_end = %s,
                      last_chat_time = GREATEST(last_chat_time, %s),
                      first_chat_time = LEAST(first_chat_time, %s)
               WHERE id = %s""",
            (turn.end, max(times), min(times), episode["id"]),
        )
        episode["message_seq_end"] = turn.end
        episode["close_due_time"] = self._close_due(ctx, episode["accept_time"])
        owner = {"user_id": ctx.user_id, "accepted_at": ctx.now.isoformat()}
        cursor.execute(
            """UPDATE add_jobs SET
                  task_ids = CASE WHEN task_ids @> ARRAY[%(task)s]::text[] THEN task_ids
                                  ELSE task_ids || ARRAY[%(task)s]::text[] END,
                  organize_result = jsonb_set(jsonb_set(
                      organize_result, ARRAY['task_ranges', %(task)s],
                      jsonb_build_array(COALESCE(
                          (organize_result->'task_ranges'->%(task)s->>0)::bigint, %(start)s),
                          %(end)s::bigint)),
                      ARRAY['task_owners', %(task)s],
                      COALESCE(organize_result->'task_owners'->%(task)s, %(owner)s::jsonb)),
                  close_due_time = %(due)s, update_time = %(now)s
               WHERE episode_id = %(id)s""",
            {
                "task": ctx.task_id,
                "start": turn.start,
                "end": turn.end,
                "owner": json.dumps(owner),
                "due": episode["close_due_time"],
                "now": ctx.now,
                "id": episode["id"],
            },
        )

    @staticmethod
    def _turn_event(cursor: Any, ctx: _Request, episode_id: str, turn: _Turn) -> None:
        # The Turn's input size weighs this Task's share of the Episode's model usage.
        record_event(
            cursor,
            None,
            episode_id,
            "turn",
            ctx.now,
            stage=stage_name(OPEN),
            detail={
                "task_id": ctx.task_id,
                "turn_id": turn.source["message_id"],
                "chars": turn.chars,
            },
        )

    def _due_reason(self, episode: dict[str, Any], now: datetime) -> str | None:
        """M02 owns the idle and maximum-wait windows."""
        return self.settings.due_reason(episode["accept_time"], episode["close_due_time"], now)

    @staticmethod
    def _close(cursor: Any, episode_id: str, reason: str, now: datetime) -> str:
        cursor.execute(
            f"""UPDATE add_jobs SET stage = {SEGMENT}, close_due_time = NULL,
                       organize_result = COALESCE(organize_result, '{{}}'::jsonb)
                           || jsonb_build_object('close',
                                  jsonb_build_object('reason', %s::text, 'at', %s::text)),
                       update_time = %s
                WHERE episode_id = %s AND stage = {OPEN}""",
            (reason, now.isoformat(), now, episode_id),
        )
        if cursor.rowcount == 1:
            _closed_event(cursor, episode_id, reason, now)
        return episode_id

    def _require_db(self) -> BaseProjectDB:
        if self.db is None:
            raise RuntimeError("Closing Episodes and task status need the project_db storage")
        return self.db

    def close_due(self, limit: int = 100) -> list[str]:
        """Close the open Episodes whose idle or maximum wait has passed (database clock)."""
        with self.store.transaction() as cursor:
            closed = self._require_db().close_due_episodes(limit, cur=cursor)
            self._record_closures(cursor, closed)
            return closed

    def close_open(self, space_id: str, conversation_id: str | None = None) -> list[str]:
        """Close a Space's open Episodes now, as if they had gone idle (flush)."""
        with self.store.transaction() as cursor:
            closed = self._require_db().close_open_episodes(space_id, conversation_id, cur=cursor)
            self._record_closures(cursor, closed, reason="idle")
            return closed

    def _record_closures(
        self, cursor: Any, episode_ids: list[str], *, reason: str | None = None
    ) -> None:
        """Commit the close reason and event with the stage change, before S1 can claim."""
        if not episode_ids:
            return
        now = self._now(cursor)
        cursor.execute(
            """UPDATE add_jobs SET organize_result =
                   COALESCE(organize_result, '{}'::jsonb) || jsonb_build_object('close',
                       jsonb_build_object('reason', COALESCE(%s::text,
                           CASE WHEN accept_time + %s * interval '1 second' <= %s
                                THEN 'max_wait' ELSE 'idle' END),
                           'at', %s::text))
               WHERE episode_id = ANY(%s)
               RETURNING episode_id, organize_result->'close'->>'reason' AS reason""",
            (reason, self.settings.wait_seconds, now, now.isoformat(), episode_ids),
        )
        for row in cursor.fetchall():
            _closed_event(cursor, row["episode_id"], row["reason"], now)

    def status(self, task_id: str, user_id: str) -> dict[str, Any] | None:
        """get/status of a Task from its jobs (`get_task_jobs`), for the caller who sent it."""
        jobs = [
            job
            for job in self._require_db().get_task_jobs(task_id)
            if _owner(job, task_id) == user_id
        ]
        if not jobs:
            return None
        with self.store.transaction(readonly=True) as cursor:
            cursor.execute("SELECT project_id FROM spaces WHERE id = %s", (jobs[0].space_id,))
            space = cursor.fetchone()
            metrics = task_metrics(cursor, space and space["project_id"], task_id, user_id)
        status = min((add_status(job.stage) for job in jobs), key=_STATUS_PRIORITY.index)
        memory_ids = sorted({topic for job in jobs for topic in job.topic_ids})
        # A message accepted into several Spaces counts once.
        open_messages = {
            (job.conversation_key, seq)
            for job in jobs
            if job.stage == OPEN and (span := _task_range(job, task_id))
            for seq in range(span[0], span[1] + 1)
        }
        project = {
            "memory_ids": memory_ids,
            "open_episode_messages": len(open_messages),
            # Timing and attributed model usage; completed_at stays null while an Episode is open.
            "metrics": metrics,
        }
        if status == "failed":
            first_error = next((job.error for job in jobs if job.error is not None), None)
            if first_error is not None:
                project["error"] = first_error.model_dump(mode="json")
        return {
            "task_id": task_id,
            "status": status,
            "memory_views": {
                "added": 0,
                "updated": len(memory_ids),
                "deleted": 0,
                "project": project,
            },
        }


def _closed_event(cursor: Any, episode_id: str, reason: str, now: datetime) -> None:
    record_event(
        cursor,
        None,
        episode_id,
        "closed",
        now,
        stage=stage_name(SEGMENT),
        detail={"reason": reason},
    )


def _organize(job: AddJob) -> dict[str, Any]:
    return job.organize_result.model_dump(mode="json") if job.organize_result else {}


def _owner(job: AddJob, task_id: str) -> str | None:
    """The caller who sent the Task, from organize_result.task_owners."""
    return ((_organize(job).get("task_owners") or {}).get(task_id) or {}).get("user_id")


def _task_range(job: AddJob, task_id: str) -> list[int] | None:
    return (_organize(job).get("task_ranges") or {}).get(task_id)
