"""Receipt, turn ownership and closure for the project Add endpoint.

Acceptance is synchronous and model-free. It writes the request's messages as `messages` rows:
every message takes the conversation's next `message_seq` in chat_time order (UTC, stable
ties). Partially timed batches keep turns together. Every row-producing message takes a
`turn_seq`. Each user starts a Turn. Assistant and tool messages can continue the last
unfinished Turn across requests until the final answer or one minute of inactivity.
Each field is cut into rows by `add_rows`. A re-delivery is stored again.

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
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from memos.api.project_fields import PROJECT_MAX_SPACES, normalize_str_list
from memos.project_dbs import sql
from memos.project_dbs.item import AddStage, Message
from memos.project_dbs.postgres import insert_message_rows, lock_add_key
from memos.project_memory import config
from memos.utils import timed_stage

from ._input_language import INPUT_TERMS
from .add_boundary import CloseRules
from .add_chunks import ChunkSettings
from .add_ingestion import AddRequestError as AddRequestError
from .add_ingestion import normalize_turns, turn_source
from .add_layout import aware_time
from .add_metrics import task_metrics
from .add_rows import message_rows, produces_rows
from .add_status import task_result
from .add_store import json_value, record_event, stage_name, turn_id


if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from memos.project_dbs.base import BaseProjectDB
    from memos.project_dbs.item import AddJob

    from .add_store import PostgresAddStore

OPEN = int(AddStage.EPISODE_OPEN)
SEGMENT = int(AddStage.SEGMENT)
TURN_IDLE = timedelta(seconds=config.TURN_IDLE_SECONDS)


@dataclass(frozen=True)
class AcceptedAdd:
    task_id: str
    closed_episode_ids: list[str]
    project_id: str = ""
    conversation_key: str = ""
    # Every row this request wrote, in write order: the fast path after the commit embeds them
    # and the turns they closed, then their pending attachments go to the background parser.
    rows: tuple[Message, ...] = ()
    previous_turn: int | None = None


@dataclass(frozen=True)
class _Request:
    project_id: str
    task_id: str
    user_id: str
    agent_id: str | None
    conversation_id: str | None
    conversation_key: str
    now: datetime
    space_ids: list[str]


@dataclass
class _Turn:
    turn_seq: int
    messages: list[dict[str, Any]]
    continued: bool = False

    @property
    def awaiting_reply(self) -> bool:
        """Only a user-led Turn can accept more fragments across requests."""
        if not self.continued and self.source["role"] != "user":
            return False
        last = self.messages[-1]
        return (
            last["role"] != "assistant"
            or bool(last.get("tool_calls"))
            or (last.get("content") or "").startswith(INPUT_TERMS["output_marker"])
        )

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
            lock_add_key(cursor, self.store.schema_name, "task", task_id)
            lock_add_key(cursor, self.store.schema_name, "conversation", conversation_key)
            scopes = self._scopes(cursor, spaces)
            project_id = self._project(scopes, requested_project)
            # Timer and flush lock jobs, not the conversation. Hold these locks from
            # the continuation decision through the final range and deadline updates.
            space_ids = [scope["id"] for scope in scopes]
            cursor.execute(sql.LOCK_OPEN_EPISODES, (space_ids, conversation_key))
            episodes = {row["space_id"]: row for row in cursor.fetchall()}
            now = self._now(cursor)
            ctx = _Request(
                project_id,
                task_id,
                user_id,
                request_agent(request),
                conversation_id,
                conversation_key,
                now,
                space_ids,
            )

            messages = normalize_turns(request.messages, task_id, now)[0]
            turns, rows, batch_start = self._store_messages(cursor, ctx, messages, episodes)
            closed = []
            for space in scopes:
                closed.extend(
                    self._append_space(
                        cursor, ctx, space, turns, batch_start, episodes.get(space["id"])
                    )
                )
            # A new Turn may seal the preceding one without adding a row to it.
            first = turns[0]
            previous = first.turn_seq - 1 if first.turn_seq > 1 and not first.continued else None
            return AcceptedAdd(task_id, closed, project_id, conversation_key, tuple(rows), previous)

    def _now(self, cursor: Any) -> datetime:
        if self.clock is not None:
            return self.clock()
        cursor.execute(sql.CURRENT_TIME)
        return cursor.fetchone()["current_time"]

    def _scopes(self, cursor: Any, spaces: list[str]) -> list[dict[str, Any]]:
        cursor.execute(sql.LOCK_ACCEPTANCE_SPACES, (spaces,))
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
    def _can_continue(
        ctx: _Request, episodes: dict[str, dict], last_seq: int, last_turn: int
    ) -> bool:
        # All Spaces share the same message rows and Turn vector. A different audience,
        # a closed range or intervening messages must never inherit that vector.
        if not ctx.conversation_id or len(episodes) != len(ctx.space_ids):
            return False
        for episode in episodes.values():
            pending = episode["pending_turn"] or {}
            until = aware_time(pending.get("until"))
            if (
                not until
                or ctx.now >= until
                or episode["message_seq_end"] != last_seq
                or pending.get("turn_seq") != last_turn
                or pending.get("user_id") != ctx.user_id
                or pending.get("agent_id") != ctx.agent_id
                or pending.get("space_ids") != ctx.space_ids
                or (episode["close_due_time"] and episode["close_due_time"] <= ctx.now)
            ):
                return False
        return True

    @staticmethod
    def _resume_turn(
        cursor: Any, ctx: _Request, turn_seq: int, messages: list[dict]
    ) -> dict[str, dict]:
        """Invalidate the old skeleton and resolve tools only in the resumed Turn."""
        key = (ctx.project_id, ctx.conversation_key, turn_seq)
        cursor.execute(sql.INVALIDATE_TURN_VECTOR, key)
        ids = [m["tool_call_id"] for m in messages if m["role"] == "tool"]
        if not ids:
            return {}
        cursor.execute(sql.TURN_TOOL_CALLS, (*key, ids))
        return {
            row["tool_call_id"]: {
                "function": {"name": row["tool_name"], "arguments": row["content"]}
            }
            for row in cursor.fetchall()
        }

    def _store_messages(
        self,
        cursor: Any,
        ctx: _Request,
        messages: list[dict[str, Any]],
        episodes: dict[str, dict],
    ) -> tuple[list[_Turn], list[Message], int]:
        """Number the batch, retaining sequence holes for system messages.
        Only the first writable fragment can continue a Turn from a previous Add.
        """
        cursor.execute(sql.CONVERSATION_SEQUENCES, (ctx.project_id, ctx.conversation_key))
        found = cursor.fetchone()
        seq, turn_seq = found["last_seq"], found["last_turn"]
        batch_start = seq + 1
        settings = ChunkSettings.from_limits()
        calls: dict[str, Any] = {}
        turns: list[_Turn] = []
        rows: list[Message] = []
        current: _Turn | None = None
        for message in messages:
            seq += 1
            message["project_id"] = ctx.project_id
            message["conversation_key"] = ctx.conversation_key
            message["message_seq"] = seq
            message["agent_id"] = ctx.agent_id
            message["accept_time"] = ctx.now
            message["task_id"] = ctx.task_id
            if not produces_rows(message):
                continue
            if current is None or message["role"] == "user":
                continued = message["role"] != "user" and self._can_continue(
                    ctx, episodes, batch_start - 1, turn_seq
                )
                if continued:
                    calls = self._resume_turn(cursor, ctx, turn_seq, messages)
                else:
                    turn_seq += 1
                    calls = {}
                current = _Turn(turn_seq, [], continued)
                turns.append(current)
            message["turn_seq"] = turn_seq
            current.messages.append(message)
            written = message_rows(message, calls=calls, settings=settings)
            rows.extend(written)
            calls.update(
                {call["id"]: call for call in message.get("tool_calls") or [] if call.get("id")}
            )
        # An empty tool result is a real event. A wholly blank Turn needs no
        # vector. A continuation must still rebuild the preceding Turn's vector.
        empty_turns = {
            turn.turn_seq
            for turn in turns
            if not turn.continued
            and not any(
                (m["content"] or "").strip() or m["tool_calls"] or m["attachments"]
                for m in turn.messages
            )
        }
        for row in rows:
            if row.turn_seq in empty_turns:
                row.turn_embed_status = "done"
        insert_message_rows(cursor, rows)
        return turns, rows, batch_start

    def _append_space(
        self,
        cursor: Any,
        ctx: _Request,
        space: dict[str, Any],
        turns: list[_Turn],
        batch_start: int,
        episode: dict[str, Any] | None,
    ) -> list[str]:
        """Charge fragments to their original Turn and close only at Turn boundaries."""
        closed = []
        if episode and not turns[0].continued:
            pending = episode["pending_turn"] or {}
            reason = (
                pending.get("close_reason")
                or self._due_reason(episode, ctx.now)
                or self.settings.before_turn(
                    contiguous=batch_start == episode["message_seq_end"] + 1
                )
            )
            if reason:
                closed.append(self._close(cursor, episode["id"], reason, ctx.now))
                episode = None
        count, size = self._current_volume(cursor, ctx, episode) if episode else (0, 0)
        for turn in turns:
            if not turn.continued:
                count += 1
            size += turn.chars
            reason = self.settings.after_turn(turns=count, characters=size)
            started = episode["accept_time"] if episode else ctx.now
            due = self.settings.close_due(started, ctx.now)
            reason = reason or self.settings.due_reason(started, due, ctx.now)
            tail = {}
            if ctx.conversation_id and turn is turns[-1] and turn.awaiting_reply:
                # The deadline seals just this Turn. Only a deferred Episode limit
                # needs to wake the timer early. A new user seals it immediately.
                until = ctx.now + TURN_IDLE
                tail["pending_turn"] = {
                    "turn_seq": turn.turn_seq,
                    "until": until.isoformat(),
                    "episode_due": due.isoformat(),
                    "user_id": ctx.user_id,
                    "agent_id": ctx.agent_id,
                    "space_ids": ctx.space_ids,
                    "close_reason": reason,
                }
                due = until if reason else max(due, until)
                reason = None
            if episode is None:
                episode = self._open(cursor, ctx, space, turn, due, tail)
            else:
                self._extend(cursor, ctx, episode, turn, due, tail)
            self._turn_event(cursor, ctx, episode["id"], turn)
            if reason:
                closed.append(self._close(cursor, episode["id"], reason, ctx.now))
                episode = None
                count, size = 0, 0
        if episode is not None and not ctx.conversation_id:
            closed.append(self._close(cursor, episode["id"], "no_conversation", ctx.now))
        return closed

    @staticmethod
    def _current_volume(cursor: Any, ctx: _Request, episode: dict[str, Any]) -> tuple[int, int]:
        """Turns (distinct turn_seq) and raw text of the open Episode's range."""
        cursor.execute(
            sql.EPISODE_VOLUME,
            (
                ctx.project_id,
                ctx.conversation_key,
                episode["message_seq_start"],
                episode["message_seq_end"],
            ),
        )
        row = cursor.fetchone()
        return max(1, row["turns"]), int(row["size"])

    def _open(
        self,
        cursor: Any,
        ctx: _Request,
        space: dict[str, Any],
        turn: _Turn,
        close_due: datetime,
        tail: dict,
    ) -> dict[str, Any]:
        episode_id = str(uuid4())
        times = [message["chat_time"] for message in turn.messages]
        # reopen: the latest closed Episode of this Space and conversation (a clear deletes the
        # Episodes from before it); the S1 / S3 / S4 claim gates of the job follow it.
        cursor.execute(
            sql.OPEN_EPISODE,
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
        previous_episode_id = cursor.fetchone()["previous_episode_id"]
        organize = {
            **tail,
            "task_ranges": {ctx.task_id: [turn.start, turn.end]},
            "task_owners": {
                ctx.task_id: {"user_id": ctx.user_id, "accepted_at": ctx.now.isoformat()}
            },
        }
        cursor.execute(
            sql.OPEN_JOB,
            (
                episode_id,
                previous_episode_id,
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

    def _extend(
        self,
        cursor: Any,
        ctx: _Request,
        episode: dict[str, Any],
        turn: _Turn,
        close_due: datetime,
        tail: dict,
    ) -> None:
        times = [message["chat_time"] for message in turn.messages]
        cursor.execute(sql.EXTEND_EPISODE, (turn.end, max(times), min(times), episode["id"]))
        owner = {"user_id": ctx.user_id, "accepted_at": ctx.now.isoformat()}
        cursor.execute(
            sql.EXTEND_JOB,
            {
                "task": ctx.task_id,
                "start": turn.start,
                "end": turn.end,
                "owner": json.dumps(owner),
                "due": close_due,
                "tail": json.dumps(tail),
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
                "turn_id": turn_id(turn.turn_seq),
                "message_id": turn.source["message_id"],
                "chars": turn.chars,
            },
        )

    def _due_reason(self, episode: dict[str, Any], now: datetime) -> str | None:
        """A new Turn must respect the Episode's original deadline, even during a grace period."""
        pending = episode["pending_turn"] or {}
        due = aware_time(pending.get("episode_due"), episode["close_due_time"])
        return self.settings.due_reason(episode["accept_time"], due, now)

    @staticmethod
    def _close(cursor: Any, episode_id: str, reason: str, now: datetime) -> str:
        cursor.execute(sql.CLOSE_JOB, (reason, now.isoformat(), now, episode_id))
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
            sql.RECORD_CLOSURE,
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
            cursor.execute(sql.SPACE_PROJECT, (jobs[0].space_id,))
            space = cursor.fetchone()
            status, memory_ids, error = task_result(cursor, jobs)
            metrics = task_metrics(cursor, space and space["project_id"], task_id, user_id)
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
        if error:
            project["error"] = error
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
    timed_stage.emit_now(
        "project_add",
        stage_name(OPEN),
        event="episode_closed",
        episode_id=episode_id,
        close_reason=reason,
    )


def _organize(job: AddJob) -> dict[str, Any]:
    return job.organize_result.model_dump(mode="json") if job.organize_result else {}


def _owner(job: AddJob, task_id: str) -> str | None:
    """The caller who sent the Task, from organize_result.task_owners."""
    return ((_organize(job).get("task_owners") or {}).get(task_id) or {}).get("user_id")


def _task_range(job: AddJob, task_id: str) -> list[int] | None:
    return (_organize(job).get("task_ranges") or {}).get(task_id)
