"""Receipt, Turn ownership, and closure for the project Add endpoint.

Acceptance is synchronous and model-free. Each message is stored once per conversation
(`messages`, keyed by project, conversation key and message id) with a conversation-wide
`message_seq`: a request's new messages follow the conversation's end in chat_time order (an
RFC 3339 date-time stored in UTC; ties keep the input order). A replay with the same id and
content keeps its seq and a different content is MESSAGE_ID_CONFLICT. In each Space the request's Turns join the
conversation's open Episode, a contiguous message_seq range (`episodes`) with its `add_jobs` row
at stage 0 (EPISODE_OPEN); the Task that sent them is recorded in `add_jobs.task_ids` and its
range in `organize_result.task_ranges`. Turns rows and their vectors are written by S1.

Whether an Episode closes is decided by M02 (add_boundary.CloseRules): Turn count, input volume,
a Turn that does not continue its range (another Space's messages in between, or an older
message) and the end of a request without a conversation id close it here (stage 1, SEGMENT);
idle and maximum wait (close_due_time) and flush close it through the storage
(`close_due_episodes`, `close_open_episodes`). Whether the member switched work is judged by S1
after the Episode closed, so acceptance calls no model. Domains play no part in Add.
"""

from __future__ import annotations

import json

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from memos.api.project_fields import PROJECT_MAX_SPACES, normalize_str_list
from memos.project_dbs.item import AddOutcome, AddStage

from .add_boundary import AcceptanceSettings as AcceptanceSettings
from .add_ingestion import AddRequestError as AddRequestError
from .add_ingestion import message_fingerprint, normalize_turns, turn_source
from .add_metrics import task_metrics
from .add_store import json_value, record_event, stage_name


if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from memos.project_dbs.base import BaseProjectDB
    from memos.project_dbs.item import AddJob

    from .add_store import PostgresAddStore

OPEN = int(AddStage.EPISODE_OPEN)
SEGMENT = int(AddStage.SEGMENT)


@dataclass(frozen=True)
class AcceptedAdd:
    task_id: str
    closed_episode_ids: list[str]
    duplicate: bool = False
    project_id: str = ""
    conversation_key: str = ""
    # The messages this request stored for the first time, in message_seq order (with seq,
    # role, content, tool_calls, attachments, chat_time): the fast path after the commit
    # chunks them and parses their attachments.
    new_messages: tuple[dict[str, Any], ...] = ()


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
    messages: list[dict[str, Any]]

    @property
    def source(self) -> dict[str, Any]:
        return turn_source(self.messages)

    @property
    def start(self) -> int:
        return self.messages[0]["message_seq"]

    @property
    def end(self) -> int:
        return self.messages[-1]["message_seq"]

    @property
    def chars(self) -> int:
        return sum(_chars(message) for message in self.messages if message["role"] != "system")


def _chars(message: dict[str, Any]) -> int:
    calls = message.get("tool_calls")
    return len(message.get("content") or "") + (
        len(json.dumps(calls, ensure_ascii=False)) if calls else 0
    )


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
        settings: AcceptanceSettings | None = None,
        clock: Callable[[], datetime] | None = None,
        db: BaseProjectDB | None = None,
    ) -> None:
        self.store = store
        self.settings = settings or AcceptanceSettings.from_env()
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
            raw_turns = normalize_turns(request.messages, task_id, now)
            stored = self._stored(cursor, ctx, raw_turns)
            owners = self._owners(cursor, ctx, spaces, raw_turns, stored)
            exact_replay = self._replayed_task(cursor, ctx, len(scopes), raw_turns, stored, owners)
            turns = self._store_messages(cursor, ctx, raw_turns, stored)
            new_messages = tuple(
                message
                for turn in turns
                for message in turn.messages
                if message["message_id"] not in stored
            )
            if exact_replay:
                return AcceptedAdd(exact_replay, [], True, project_id, conversation_key)
            closed = []
            for space in scopes:
                new_turns = [
                    (index, turn)
                    for index, turn in enumerate(turns)
                    if (space["id"], turn.start) not in owners
                ]
                if new_turns:
                    closed.extend(self._append_space(cursor, ctx, space, new_turns))
            return AcceptedAdd(task_id, closed, False, project_id, conversation_key, new_messages)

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

    @staticmethod
    def _stored(
        cursor: Any, ctx: _Request, turns: list[list[dict[str, Any]]]
    ) -> dict[str, dict[str, Any]]:
        """Messages of this request already stored, checked against their content: a Turn is
        stored whole, with its messages in consecutive seqs, or not at all."""
        cursor.execute(
            """SELECT message_id, message_seq, task_id, role, content, tool_calls,
                      tool_call_id, attachments FROM messages
               WHERE project_id = %s AND conversation_key = %s AND message_id = ANY(%s::text[])""",
            (
                ctx.project_id,
                ctx.conversation_key,
                [message["message_id"] for turn in turns for message in turn],
            ),
        )
        stored = {row["message_id"]: row for row in cursor.fetchall()}
        for turn in turns:
            found = [message for message in turn if message["message_id"] in stored]
            for message in found:
                if message_fingerprint(stored[message["message_id"]]) != message_fingerprint(
                    message
                ):
                    raise AddRequestError(
                        "MESSAGE_ID_CONFLICT",
                        f"message {message['message_id']} conflicts with stored source",
                        409,
                    )
            if not found:
                continue
            if len({stored[message["message_id"]]["task_id"] for message in found}) > 1:
                raise AddRequestError(
                    "TASK_REPLAY_CONFLICT", "replay spans multiple accepted requests", 409
                )
            seqs = [stored.get(message["message_id"], {}).get("message_seq") for message in turn]
            first = seqs[0]
            if first is None or seqs != list(range(first, first + len(turn))):
                raise AddRequestError(
                    "MESSAGE_ID_CONFLICT",
                    f"Turn {turn_source(turn)['message_id']} conflicts with stored source",
                    409,
                )
            cursor.execute(
                """SELECT 1 FROM messages WHERE project_id = %s AND conversation_key = %s
                   AND task_id = %s AND (message_seq < %s OR message_seq > %s) LIMIT 1""",
                (
                    ctx.project_id,
                    ctx.conversation_key,
                    stored[turn[0]["message_id"]]["task_id"],
                    first,
                    seqs[-1],
                ),
            )
            if cursor.fetchone() is not None:
                raise AddRequestError(
                    "TASK_REPLAY_CONFLICT", "replay omits messages from the original request", 409
                )
        return stored

    @staticmethod
    def _owners(
        cursor: Any,
        ctx: _Request,
        spaces: list[str],
        turns: list[list[dict[str, Any]]],
        stored: dict[str, dict[str, Any]],
    ) -> dict[tuple[str, int], dict[str, Any]]:
        """(space, first seq of a stored Turn) -> the Task that put it in that Space's Episode."""
        starts = [
            stored[turn[0]["message_id"]]["message_seq"]
            for turn in turns
            if turn[0]["message_id"] in stored
        ]
        if not starts:
            return {}
        cursor.execute(
            """SELECT e.space_id, e.message_seq_start, e.message_seq_end, j.task_ids,
                      j.organize_result->'task_ranges' AS task_ranges,
                      j.organize_result->'task_owners' AS task_owners
               FROM episodes e JOIN add_jobs j ON j.episode_id = e.id
               WHERE j.project_id = %s AND e.conversation_key = %s
                 AND e.space_id = ANY(%s::text[])
                 AND int8range(e.message_seq_start, e.message_seq_end, '[]')
                     && int8range(%s, %s, '[]')""",
            (ctx.project_id, ctx.conversation_key, spaces, min(starts), max(starts)),
        )
        owners = {}
        for row in cursor.fetchall():
            ranges = row["task_ranges"] or {}
            for seq in starts:
                if not row["message_seq_start"] <= seq <= row["message_seq_end"]:
                    continue
                task = next(
                    (t for t, (lo, hi) in ranges.items() if lo <= seq <= hi), row["task_ids"][0]
                )
                owners[(row["space_id"], seq)] = {
                    "task_id": task,
                    "user_id": ((row["task_owners"] or {}).get(task) or {}).get("user_id"),
                }
        return owners

    @staticmethod
    def _replayed_task(
        cursor: Any,
        ctx: _Request,
        space_count: int,
        turns: list[list[dict[str, Any]]],
        stored: dict[str, dict[str, Any]],
        owners: dict[tuple[str, int], dict[str, Any]],
    ) -> str | None:
        """The original Task when this request replays one exactly; a Task id already used
        for other messages is a conflict."""
        cursor.execute(
            """SELECT space_id, conversation_key,
                      organize_result->'task_ranges'->%s AS task_range,
                      organize_result->'task_owners'->%s->>'user_id' AS user_id
               FROM add_jobs WHERE project_id = %s AND task_ids @> ARRAY[%s]::text[]""",
            (ctx.task_id, ctx.task_id, ctx.project_id, ctx.task_id),
        )
        previous = cursor.fetchall()
        complete = len(owners) == space_count * len(turns)
        matched_tasks = {row["task_id"] for row in owners.values()}
        if previous:
            # A caller-supplied Task ID cannot authorize writes to a second request.
            request_seqs = {row["message_seq"] for row in stored.values()}
            own_spaces = {
                space for (space, _), row in owners.items() if row["task_id"] == ctx.task_id
            }
            if not complete or any(
                row["conversation_key"] != ctx.conversation_key
                or row["user_id"] != ctx.user_id
                or row["space_id"] not in own_spaces
                or not row["task_range"]
                or not set(range(row["task_range"][0], row["task_range"][1] + 1)) <= request_seqs
                for row in previous
            ):
                raise AddRequestError(
                    "TASK_ID_CONFLICT", "task_id is already used by another request", 409
                )
        if not complete:
            return None
        if len(matched_tasks) != 1 or any(row["user_id"] != ctx.user_id for row in owners.values()):
            raise AddRequestError(
                "TASK_REPLAY_CONFLICT", "replay does not identify a single owned Task", 409
            )
        return next(iter(matched_tasks))

    @staticmethod
    def _store_messages(
        cursor: Any,
        ctx: _Request,
        turns: list[list[dict[str, Any]]],
        stored: dict[str, dict[str, Any]],
    ) -> list[_Turn]:
        """Insert the new messages with the next seqs of the conversation, in the request's
        chat_time order; stored ones keep theirs. Returns the request's Turns with seqs."""
        cursor.execute(
            """SELECT COALESCE(MAX(message_seq), 0) AS last_seq FROM messages
               WHERE project_id = %s AND conversation_key = %s""",
            (ctx.project_id, ctx.conversation_key),
        )
        seq = cursor.fetchone()["last_seq"]
        out = []
        for turn in turns:
            rows = []
            for message in turn:
                row = dict(message)
                rows.append(row)
                if message["message_id"] in stored:
                    row["message_seq"] = stored[message["message_id"]]["message_seq"]
                    continue
                seq += 1
                row["message_seq"] = seq
                cursor.execute(
                    """INSERT INTO messages (
                        project_id, conversation_key, message_id, message_seq, role, agent_id,
                        content, tool_calls, tool_call_id, attachments, chat_time, accept_time,
                        task_id
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (
                        ctx.project_id,
                        ctx.conversation_key,
                        message["message_id"],
                        seq,
                        message["role"],
                        ctx.agent_id,
                        message["content"],
                        json_value(message["tool_calls"]),
                        message["tool_call_id"],
                        json_value(message["attachments"]),
                        message["chat_time"],
                        ctx.now,
                        ctx.task_id,
                    ),
                )
            out.append(_Turn(rows))
        return out

    def _append_space(
        self,
        cursor: Any,
        ctx: _Request,
        space: dict[str, Any],
        turns: list[tuple[int, _Turn]],
    ) -> list[str]:
        """Append this request's new Turns to the Space's open Episode, closing it at every
        reason M02 gives here (`CloseRules`): idle, a gap in the range, Turn count, volume."""
        cursor.execute(
            f"""SELECT j.episode_id AS id, j.accept_time, j.close_due_time,
                       e.message_seq_start, e.message_seq_end
                FROM add_jobs j JOIN episodes e ON e.id = j.episode_id
                WHERE j.project_id = %s AND j.space_id = %s AND j.conversation_key = %s
                  AND j.stage = {OPEN} FOR UPDATE OF j""",
            (ctx.project_id, space["id"], ctx.conversation_key),
        )
        episode = cursor.fetchone()
        closed = []
        if episode:
            reason = self._due_reason(episode, ctx.now)
            if reason:
                closed.append(self._close(cursor, episode["id"], reason, ctx.now))
                episode = None
        count, size = self._current_volume(cursor, ctx, episode) if episode else (0, 0)
        for _, turn in turns:
            if episode:
                reason = self.settings.before_turn(
                    contiguous=turn.start == episode["message_seq_end"] + 1
                )
                if reason:
                    closed.append(self._close(cursor, episode["id"], reason, ctx.now))
                    episode = None
            if episode is None:
                episode = self._open(cursor, ctx, space, turn)
                count, size = 0, 0
            else:
                self._extend(cursor, ctx, episode, turn)
            count += sum(message["role"] == "user" for message in turn.messages)
            size += turn.chars
            self._turn_event(cursor, ctx, episode["id"], turn)
            reason = self.settings.after_turn(
                turns=count,
                characters=size,
                has_conversation=bool(ctx.conversation_id),
            )
            if reason:
                closed.append(self._close(cursor, episode["id"], reason, ctx.now))
                episode = None
        return closed

    @staticmethod
    def _current_volume(cursor: Any, ctx: _Request, episode: dict[str, Any]) -> tuple[int, int]:
        """Turns (user messages) and input size of the open Episode's range."""
        cursor.execute(
            """SELECT COUNT(*) FILTER (WHERE role = 'user') AS turns,
                      COALESCE(SUM(char_length(content)
                                   + COALESCE(char_length(tool_calls::text), 0)), 0) AS size
               FROM messages
               WHERE project_id = %s AND conversation_key = %s AND role <> 'system'
                 AND message_seq BETWEEN %s AND %s""",
            (
                ctx.project_id,
                ctx.conversation_key,
                episode["message_seq_start"],
                episode["message_seq_end"],
            ),
        )
        row = cursor.fetchone()
        return max(1, row["turns"]), row["size"]

    def _close_due(self, ctx: _Request, accept_time: datetime) -> datetime:
        """M02 owns the idle and maximum-wait windows."""
        return self.settings.close_due(accept_time, ctx.now)

    def _open(
        self, cursor: Any, ctx: _Request, space: dict[str, Any], turn: _Turn
    ) -> dict[str, Any]:
        episode_id = str(uuid4())
        times = [message["chat_time"] for message in turn.messages]
        # reopen: the latest closed Episode of this Space and conversation (a clear deletes the
        # Episodes from before it). The job keeps a copy for the S1 / S3 / S4 claim gates.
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
                ), %s, %s, %s)
                RETURNING previous_episode_id""",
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
        previous = cursor.fetchone()["previous_episode_id"]
        organize = {
            "task_ranges": {ctx.task_id: [turn.start, turn.end]},
            "task_owners": {
                ctx.task_id: {"user_id": ctx.user_id, "accepted_at": ctx.now.isoformat()}
            },
        }
        close_due = self._close_due(ctx, ctx.now)
        # Domains play no part in Add: domain_ids stays empty.
        cursor.execute(
            f"""INSERT INTO add_jobs (episode_id, project_id, space_id, conversation_key,
                                      previous_episode_id, user_id, task_ids, domain_ids, stage,
                                      accept_time, close_due_time, organize_result, update_time)
                VALUES (%s, %s, %s, %s, %s, %s, %s, '{{}}', {OPEN}, %s, %s, %s, %s)""",
            (
                episode_id,
                ctx.project_id,
                space["id"],
                ctx.conversation_key,
                previous,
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
        reasons = self._mark_closing(
            f"""SELECT episode_id FROM add_jobs
                WHERE stage = {OPEN} AND close_due_time <= now()
                ORDER BY close_due_time, episode_id LIMIT %s""",
            [limit],
            None,
        )
        closed = self._require_db().close_due_episodes(limit)
        self._closed_events(closed, reasons)
        return closed

    def close_open(self, space_id: str, conversation_id: str | None = None) -> list[str]:
        """Close a Space's open Episodes now, as if they had gone idle (flush)."""
        reasons = self._mark_closing(
            f"""SELECT episode_id FROM add_jobs
                WHERE stage = {OPEN} AND space_id = %s
                  AND (%s::text IS NULL OR conversation_key = %s)""",
            [space_id, conversation_id, conversation_id],
            "idle",
        )
        closed = self._require_db().close_open_episodes(space_id, conversation_id)
        self._closed_events(closed, reasons)
        return closed

    def _mark_closing(self, chosen: str, params: list[Any], reason: str | None) -> dict[str, str]:
        """Write why the chosen open Episodes close (`organize_result.close`) before the
        storage closes them, so the job S1 claims carries it. Every close writes the key, so one
        left on an Episode that stayed open is replaced when it does close. Rows acceptance
        holds are skipped; the storage skips them too."""
        with self.store.transaction() as cursor:
            now = self._now(cursor)
            cursor.execute(
                f"""WITH chosen AS ({chosen} FOR UPDATE SKIP LOCKED)
                    UPDATE add_jobs j SET organize_result =
                        COALESCE(j.organize_result, '{{}}'::jsonb) || jsonb_build_object('close',
                            jsonb_build_object('reason', COALESCE(%s::text,
                                CASE WHEN j.accept_time + %s * interval '1 second' <= %s
                                     THEN 'max_wait' ELSE 'idle' END),
                            'at', %s::text))
                    FROM chosen WHERE j.episode_id = chosen.episode_id
                    RETURNING j.episode_id, j.organize_result->'close'->>'reason' AS reason""",
                [*params, reason, self.settings.wait_seconds, now, now.isoformat()],
            )
            return {row["episode_id"]: row["reason"] for row in cursor.fetchall()}

    def _closed_events(self, episode_ids: list[str], reasons: dict[str, str]) -> None:
        if not episode_ids:
            return
        with self.store.transaction() as cursor:
            now = self._now(cursor)
            for episode_id in episode_ids:
                _closed_event(cursor, episode_id, reasons.get(episode_id, "idle"), now)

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
            metrics = task_metrics(cursor, jobs[0].project_id, task_id, user_id)
        status = "completed"
        if any(job.outcome == AddOutcome.PENDING and job.stage != OPEN for job in jobs):
            status = "in_progress"
        elif any(job.outcome == AddOutcome.FAILED for job in jobs):
            status = "failed"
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
