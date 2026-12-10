"""S1 segment: build the Episode's Turns and split it where the member switched work.

One Add request is one Turn: the Episode's non-system messages grouped by `messages.task_id`
(the request that first accepted them), in message_seq order. For each Turn the rule skeleton
(`add_turns.turn_skeleton`) and, best effort, its vector are written to `turns`.

M02 then asks, per Turn after the first, whether it switches to another piece of work
(`judge_switch`; doubt or an outage keeps the Turns together), and whether the first Turn
continues the previous Episode's work (`judge_continuation`, against the previous Episode's
summary or, before it is extracted, its last Turn). A failed continuation judgment is retried by
the stage; on the last try continuity is assumed and BOUNDARY_MODEL_UNAVAILABLE is noted.

At every switch the Episode is split (`split_episode`): it keeps the first segment and each
later one becomes an Episode of its own with its job at stage 2, with the Tasks, owners and
`turn` events of its range. The boundary goes to organize_result.boundary.
"""

from __future__ import annotations

from datetime import datetime
from itertools import pairwise
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from memos.log import get_logger
from memos.project_dbs.item import AddJob, AddStage
from memos.project_memory.add_boundary import (
    Switch,
    judge_continuation,
    judge_switch,
    unjudged,
)
from memos.project_memory.add_commit import EpisodeFenceError
from memos.project_memory.add_layout import aware_time
from memos.project_memory.add_store import record_event, stage_name
from memos.project_memory.add_turns import (
    episode_content,
    group_turns,
    last_turn_skeleton,
)
from memos.project_memory.judge import ModelError

from .common import (
    AddResult,
    AddStep,
    last_attempt,
    organize_result,
    set_organize_result,
)


if TYPE_CHECKING:
    from memos.project_dbs.item import Episode


logger = get_logger(__name__)


def turn_text(messages: list[dict[str, Any]]) -> dict[str, str]:
    """A Turn's member words and Agent replies, for the M02 judgments."""
    return {
        "member": "\n".join(m.get("content") or "" for m in messages if m["role"] == "user"),
        "agent": "\n".join(
            m["content"] for m in messages if m["role"] == "assistant" and m.get("content")
        ),
    }


def switched_boundary() -> dict[str, Any]:
    """The boundary of an Episode split off at a work switch: it keeps no previous-Episode
    basis for recall."""
    return {"starts": [0], "continues_previous": False, "judged": False, "reasons": [],
            "switch": True}  # fmt: skip


def _segments(turns: list[list[dict]], starts: tuple[int, ...]) -> list[list[list[dict]]]:
    bounds = [0, *sorted(set(starts) - {0}), len(turns)]
    return [turns[lo:hi] for lo, hi in pairwise(bounds) if lo < hi]


def _ranges(task_ranges: dict[str, list[int]], start: int, end: int) -> dict[str, list[int]]:
    """The parts of the Tasks' ranges inside [start, end]."""
    out = {}
    for task, (lo, hi) in task_ranges.items():
        if lo <= end and start <= hi:
            out[task] = [max(lo, start), min(hi, end)]
    return out


class SegmentStep(AddStep):
    """Judge every Turn of the Episode with M02 and split it at work switches.

    work: the turns and the judgments; the target is EXTRACT (stage 2).
    write: split_episode when the member switched work.
    """

    stage = AddStage.SEGMENT

    def work(self, job: AddJob) -> AddResult:
        episode = self.store.load_episode(job.episode_id)
        if episode is None:
            raise EpisodeFenceError("The Episode no longer exists")
        data = organize_result(job)
        warnings = list(data.get("warnings") or [])
        turns = group_turns(episode["messages"])
        texts = [turn_text(turn) for turn in turns]
        segmentation = dict(data.get("segmentation") or {})
        switch, segmentation = self._switches(turns, texts, segmentation)
        data["segmentation"] = segmentation
        data["boundary"] = self._continuation(job, episode, texts, warnings)
        if warnings:
            data["warnings"] = list(dict.fromkeys(warnings))
        segments = _segments(turns, switch.starts)
        contents = [episode_content(segment) for segment in segments]
        result = AddResult(target=AddStage.EXTRACT, data={"content": contents[0]})
        if len(segments) > 1:
            result.data["split"] = self._split(job, episode, segments, contents, data)
        set_organize_result(job, data)
        return result

    def _switches(
        self, turns: list[list[dict]], texts: list[dict[str, str]], segmentation: dict
    ) -> tuple[Any, dict]:
        """Judge only the Turns the checkpoint has not judged yet; keep the progress."""
        judged = {int(turn) for turn in segmentation.get("judged_turns") or []}
        first = next(
            (i for i, turn in enumerate(turns) if turn[0]["turn_seq"] not in judged),
            len(turns),
        )
        if first >= len(turns):
            return Switch(), segmentation
        before = texts[first - 1] if first else None
        switch = judge_switch(self.ctx.hub, texts[first:], before)
        starts = tuple(first + start for start in switch.starts)
        segmentation = {
            **segmentation,
            "judged_turns": sorted(judged | {turn[0]["turn_seq"] for turn in turns[first:]}),
        }
        return Switch(starts=starts, judged=switch.judged), segmentation

    def _continuation(
        self, job: AddJob, episode: dict, texts: list[dict[str, str]], warnings: list[str]
    ) -> dict[str, Any]:
        previous = episode.get("previous")
        prior = None
        if previous:
            prior = {
                # Before the previous Episode is extracted, its last Turn stands in.
                "episode_summary": previous.get("episode_summary")
                or last_turn_skeleton(previous.get("content"), previous["messages"]),
                "topic_name": previous.get("topic_name"),
            }
        try:
            if self.ctx.hub is None:
                raise ModelError("No judge model is configured")
            judged = judge_continuation(self.ctx.hub, texts, prior)
        except ModelError:
            if not last_attempt(job):
                raise
            judged = unjudged(prior)
            warnings.append("BOUNDARY_MODEL_UNAVAILABLE")
        return {
            "starts": list(judged.starts),
            "continues_previous": judged.continues_previous,
            "judged": judged.judged,
            "reasons": list(judged.reasons),
        }

    def _split(
        self,
        job: AddJob,
        episode: dict,
        segments: list[list[list[dict]]],
        contents: list[str],
        data: dict,
    ) -> dict[str, Any]:
        """The current Episode shrunk to the first segment, and one Episode and job per later
        segment; narrows the current job to its segment."""
        (current,) = self.db.get_episodes([job.episode_id])
        messages = episode["messages"]
        starts = [segment[0][0]["message_seq"] for segment in segments]
        starts[0] = current.message_seq_start
        ends = [start - 1 for start in starts[1:]] + [current.message_seq_end]
        ranges = data.get("task_ranges") or {}
        owners = data.get("task_owners") or {}
        close = data.get("close") or {}
        now = self.ctx.clock()
        switch_close = {"reason": "work_switch", "at": close.get("at") or now.isoformat()}
        # Narrowing job.task_ids for the first segment must not hide the Tasks that only appear
        # in a later segment: each segment looks them up in the whole list.
        all_tasks = list(job.task_ids)
        episodes: list[Episode] = []
        jobs: list[AddJob] = []
        moved_turns: list[list[str]] = []
        previous_id = current.id
        for index, (start, end) in enumerate(zip(starts, ends, strict=True)):
            times = [m["chat_time"] for m in messages if start <= m["message_seq"] <= end]
            spans = _ranges(ranges, start, end)
            tasks = [task for task in all_tasks if task in spans] or list(spans)
            last = index == len(starts) - 1
            segment_data = {
                key: value
                for key, value in data.items()
                if key not in ("task_ranges", "task_owners", "boundary", "close")
            }
            segment_data.update(
                task_ranges=spans,
                task_owners={task: owners[task] for task in tasks if task in owners},
                close=close if last and close else switch_close,
                boundary=data["boundary"] if index == 0 else switched_boundary(),
            )
            if index == 0:
                current = current.model_copy(
                    update={"message_seq_end": end, "first_chat_time": min(times),
                            "last_chat_time": max(times)}
                )  # fmt: skip
                job.task_ids = tasks
                data.clear()
                data.update(segment_data)
                continue
            first = min(tasks, key=lambda task: spans[task][0]) if tasks else None
            owner = owners.get(first) or {}
            episode_id = str(uuid4())
            episodes.append(
                current.model_copy(
                    update={
                        "id": episode_id,
                        "message_seq_start": start,
                        "message_seq_end": end,
                        "previous_episode_id": previous_id,
                        "topic_id": None,
                        "episode_summary": None,
                        "first_chat_time": min(times),
                        "last_chat_time": max(times),
                        "create_time": None,
                    }
                )  # fmt: skip
            )
            jobs.append(
                AddJob(
                    episode_id=episode_id,
                    space_id=job.space_id,
                    conversation_key=job.conversation_key,
                    user_id=owner.get("user_id") or job.user_id,
                    task_ids=tasks,
                    stage=AddStage.EXTRACT,
                    accept_time=aware_time(owner.get("accepted_at"), job.accept_time),
                    organize_result=segment_data,
                    update_time=now,
                )
            )
            moved_turns.append(
                [m["message_id"] for m in messages if start <= m["message_seq"] <= end]
            )
            previous_id = episode_id
        return {
            "current": current,
            "episodes": episodes,
            "jobs": jobs,
            "turns": moved_turns,
            "contents": contents,
        }

    def write(self, cur: Any, tx: Any, job: AddJob, result: AddResult) -> None:
        # S1 ends the first range that no longer moves: write every Turn's skeleton.
        if (content := result.data.get("content")) is not None:
            cur.execute("UPDATE episodes SET content = %s WHERE id = %s", (content, job.episode_id))
        split = result.data.get("split")
        if not split:
            return
        self.db.split_episode(tx, split["current"], split["episodes"], split["jobs"])
        for new, segment_content in zip(split["episodes"], split["contents"][1:], strict=True):
            cur.execute("UPDATE episodes SET content = %s WHERE id = %s", (segment_content, new.id))
        for new, messages in zip(split["jobs"], split["turns"], strict=True):
            data = organize_result(new)
            opened = aware_time((data["task_owners"].get(new.task_ids[0]) or {}).get(
                "accepted_at")) if new.task_ids else None  # fmt: skip
            close = data["close"]
            record_event(cur, None, new.episode_id, "opened", opened or new.accept_time,
                         stage=stage_name(AddStage.EPISODE_OPEN),
                         detail={"split_from": job.episode_id})  # fmt: skip
            # The Turns' input sizes weigh the usage of the Episode that now holds them.
            cur.execute(
                """WITH moved AS (
                       SELECT value, ordinality FROM add_jobs
                       CROSS JOIN LATERAL jsonb_array_elements(stage_events) WITH ORDINALITY
                       WHERE episode_id = %s AND value->>'event' = 'turn'
                         AND value->'detail'->>'turn_id' = ANY(%s::text[])
                   ), retained AS (
                       UPDATE add_jobs SET stage_events = COALESCE((
                           SELECT jsonb_agg(value ORDER BY ordinality)
                           FROM jsonb_array_elements(stage_events) WITH ORDINALITY
                           WHERE ordinality NOT IN (SELECT ordinality FROM moved)
                       ), '[]'::jsonb) WHERE episode_id = %s
                   )
                   UPDATE add_jobs SET stage_events = stage_events || COALESCE((
                       SELECT jsonb_agg(value ORDER BY ordinality) FROM moved
                   ), '[]'::jsonb) WHERE episode_id = %s""",
                (job.episode_id, messages, job.episode_id, new.episode_id),
            )
            record_event(cur, None, new.episode_id, "closed",
                         aware_time(close.get("at")) or datetime.now(new.accept_time.tzinfo),
                         stage=stage_name(AddStage.SEGMENT),
                         detail={"reason": close.get("reason")})  # fmt: skip
