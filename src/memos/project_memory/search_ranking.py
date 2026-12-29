"""Fuse comparable scores and trace candidate selection without recording content."""

import json
import logging

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass
from threading import Lock
from typing import Any

from memos.log import get_logger, text_hash
from memos.project_memory.index import reciprocal_rank


logger = get_logger(__name__)

# The normal admission score is a neutral reference for an unseen vector.
# Do not use a caller's higher threshold to boost a weak semantic match.
_NEUTRAL_SCORE = 0.45
_TRACE_BATCH = 16


def lexical_score(measure: float) -> float:
    return measure / (measure + 0.1)


@dataclass(slots=True)
class Candidate:
    group: str
    item: Any
    # Only Project needs lane ranks for RRF. Message and Episode need only
    # the strongest text and semantic scores unless tracing is enabled.
    signals: dict[str, tuple[float, int]] | None = None
    text: float = -1.0
    semantic: float = -1.0
    score: float = 0.0
    rrf: float = 0.0

    def add(self, lane: str, value: float, rank: int) -> None:
        if lane == "text":
            self.text = max(self.text, value)
        else:
            # A Turn and a Message may refer to the same row. Count it only once.
            self.semantic = max(self.semantic, value)
        if self.signals is not None:
            previous = self.signals.get(lane)
            if previous is None or value > previous[0]:
                self.signals[lane] = (value, rank)

    def fuse(self, threshold: float, hybrid: bool) -> None:
        text, semantic = self.text, self.semantic
        anchor = max(semantic, _NEUTRAL_SCORE)
        if hybrid and text > anchor:
            # Only discount the excess of a saturated text score. Preserve the
            # original admission decision, including at custom thresholds.
            text = max(min(text, threshold), (text + anchor) / 2)
        self.score = max(text, semantic)
        if self.group == "topics" and self.item["current"]:
            self.score = min(1.0, self.score + 0.1)


def rank_candidates(
    candidates: dict[str, Candidate], threshold: float, *, project_peak: float | None = None
) -> list[Candidate]:
    rows = list(candidates.values())
    peak = (
        project_peak if project_peak is not None else max((c.semantic for c in rows), default=-1.0)
    )
    hybrid = peak >= max(_NEUTRAL_SCORE, threshold)
    for c in rows:
        c.fuse(threshold, hybrid)
    if project_peak is not None:
        for c in rows:
            assert c.signals is not None
            c.rrf = sum(reciprocal_rank(rank) for _, rank in c.signals.values())
        rows.sort(key=lambda c: (-c.score, -c.rrf, c.item["id"]))
    elif rows and rows[0].group == "episodes":
        rows.sort(key=lambda c: (-c.score, c.item.id))
    else:
        # Keep input order on message ties, including the DB's sequence order.
        rows.sort(key=lambda c: -c.score)
    return rows


@dataclass(slots=True)
class CandidateTrace:
    """Only IDs and numeric signals may leave the channel for background logging."""

    group: str
    key: str
    space: str
    rank: int
    score: float
    signals: dict[str, tuple[float, int]]
    conversation: str = ""
    topic_ids: tuple[str, ...] = ()
    reason: str = "threshold"
    root_rank: int | None = None
    parent: str | None = None
    reserved: bool = False

    @classmethod
    def capture(cls, c: Candidate, rank: int) -> "CandidateTrace":
        item = c.item
        assert c.signals is not None
        if c.group == "messages":
            return cls(
                c.group,
                item.row.message_id,
                getattr(item, "space_id", ""),
                rank,
                c.score,
                c.signals,
                conversation=item.row.conversation_key,
            )
        if c.group == "episodes":
            return cls(c.group, item.id, item.space_id, rank, c.score, c.signals)
        return cls(
            c.group,
            item["id"],
            item["space_id"],
            rank,
            c.score,
            c.signals,
            topic_ids=tuple(item.get("topic_ids", ())),
        )


def _emit(batch: list[dict]) -> None:
    logger.info("stage=search_rank candidates=%s", json.dumps(batch, separators=(",", ":")))


def _log_ranking(candidates: list[CandidateTrace], final: dict) -> None:
    batch = []
    for c in candidates:
        final_rank = (
            final.get((c.group, c.key, c.conversation))
            if c.reason in ("root_limit", "echo")
            else None
        )
        reason = "returned" if final_rank else c.reason
        info = {
            "group": c.group,
            "id": text_hash(str(c.key)),
            "space": text_hash(str(c.space)),
            "score": round(c.score, 5),
            "rank": c.rank,
            "reason": reason,
            "final_rank": final_rank,
        }
        if c.conversation:
            info["conversation"] = text_hash(c.conversation)
        if c.parent:
            info["parent"] = text_hash(c.parent)
        if c.root_rank:
            info["root_rank"] = c.root_rank
        if c.reserved:
            info["reserved"] = True
        for lane, (value, rank) in c.signals.items():
            info[lane] = round(value, 5)
            info[lane + "_rank"] = rank
        batch.append(info)
        if len(batch) == _TRACE_BATCH:
            _emit(batch)
            batch.clear()
    if batch:
        _emit(batch)


class RankingWriter:
    """One optional diagnostic worker per service. Drop traces instead of queueing."""

    def __init__(self) -> None:
        self._busy = Lock()
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="project-rank-log")

    def available(self) -> bool:
        return not self._busy.locked() and logger.isEnabledFor(logging.INFO)

    def submit(self, candidates: list[CandidateTrace], project: dict) -> None:
        if not candidates or not self._busy.acquire(blocking=False):
            return
        try:
            # Do not retain the response, database rows, or message text in the worker.
            final = {
                (group, row.get("message_id", row.get("id")), row.get("conversation_id", "")): rank
                for group, rows in project.items()
                for rank, row in enumerate(rows, 1)
            }
            future = self._worker.submit(copy_context().run, _log_ranking, candidates, final)
        except RuntimeError:
            # A concurrent service shutdown must not turn a successful read into a 500.
            self._busy.release()
            return
        future.add_done_callback(lambda _: self._busy.release())

    def close(self) -> None:
        self._worker.shutdown()
