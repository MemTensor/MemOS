"""Generate a Topic overview from its durable attachments, independently of entry merging."""

from __future__ import annotations

import threading
import time

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from memos.llms.usage import COUNTERS, meter_usage
from memos.log import get_logger

from .add_index import _vectors
from .add_layout import load_topics
from .add_merge import topic_metadata
from .add_metrics import allocate
from .add_store import json_value, record_event


if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from .add_store import PostgresAddStore
    from .judge import ModelHub


logger = get_logger(__name__)


@dataclass(frozen=True)
class _Claim:
    topic: dict
    generation: int
    token: str
    pending: list[str]
    episodes: list[dict]
    accepted_at: datetime | None


def _claim(store: PostgresAddStore) -> _Claim | None:
    """Only the short snapshot read holds a row lock. An expired lease is recoverable."""
    with store.transaction() as cur:
        cur.execute(
            """SELECT id, space_id, extra FROM topics
               WHERE extra->'metadata_pending' <> '[]'::jsonb
                 AND (extra->'metadata_lease' IS NULL
                   OR extra->'metadata_lease'->>'generation' <> extra->>'metadata_generation'
                   OR (extra->'metadata_lease'->>'until')::timestamptz <= clock_timestamp())
               ORDER BY commit_time, id LIMIT 1 FOR UPDATE SKIP LOCKED"""
        )
        row = cur.fetchone()
        if row is None:
            return None
        extra = row["extra"]
        pending = extra["metadata_pending"]
        generation = extra["metadata_generation"]
        token = uuid4().hex
        cur.execute(
            """UPDATE topics SET extra = extra || jsonb_build_object('metadata_lease',
                   jsonb_build_object('token', %s::text, 'generation', %s,
                                      'until', clock_timestamp() + interval '10 minutes'))
               WHERE id = %s""",
            (token, generation, row["id"]),
        )
        # Pending work survives even if stage4 has finished. Conversely, an earlier
        # attachment already summarized may still have drafts that are absent from the entries.
        ids = list(dict.fromkeys([*pending, *(extra.get("metadata_context") or [])]))
        cur.execute(
            """SELECT e.id, e.episode_summary, j.drafts, j.accept_time
               FROM episodes e JOIN add_jobs j ON j.episode_id = e.id
               JOIN spaces s ON s.id = e.space_id
               WHERE e.id = ANY(%s) AND e.topic_id = %s AND e.space_id = %s
                 AND (s.clear_time IS NULL OR j.accept_time > s.clear_time)
               ORDER BY e.last_chat_time DESC, e.id""",
            (ids, row["id"], row["space_id"]),
        )
        episodes = list(cur.fetchall())
        (topic,) = load_topics(cur, "t.id = %s", (row["id"],))
        accepted_at = min((ep["accept_time"] for ep in episodes), default=None)
        return _Claim(topic, generation, token, pending, episodes, accepted_at)


def _lock_event_jobs(cur: Any, episode_ids: list[str]) -> None:
    cur.execute(
        """SELECT episode_id FROM add_jobs WHERE episode_id = ANY(%s)
           ORDER BY episode_id FOR UPDATE""",
        (episode_ids,),
    )


def _record(
    cur: Any, claim: _Claim, applied: bool, ms: int, usage: list[dict], warnings: list[str]
) -> None:
    """Charge each call and token exactly once, shared among this generation's Episodes."""
    weights = dict.fromkeys(claim.pending, 1)
    times = allocate(ms, weights)
    shares: dict[str, list] = {eid: [] for eid in weights}
    for row in usage:
        counters = {key: allocate(int(row.get(key) or 0), weights) for key in COUNTERS}
        for eid in weights:
            shares[eid].append(
                {
                    "kind": row["kind"],
                    "model": row["model"],
                    **{key: values[eid] for key, values in counters.items()},
                }
            )
    for eid in weights:
        record_event(
            cur,
            None,
            eid,
            "metadata_done",
            stage="metadata",
            detail={
                "topic_id": claim.topic["id"],
                "generation": claim.generation,
                "token": claim.token,
                "applied": applied,
                "run_ms": times[eid],
                "batch_run_ms": ms,
                "usage": shares[eid],
                "warnings": warnings,
            },
        )


class MetadataWorker:
    """One local worker, woken at attachment. Other processes can claim different Topics.

    The service's start() enables periodic recovery. A standalone Add caller's wake()
    drains the available work and releases its thread when idle.
    """

    def __init__(
        self,
        store: PostgresAddStore,
        hub: ModelHub,
        embedder: Callable[[list[str]], list[list[float]]] | None,
        embedding_model_id: str | None,
    ) -> None:
        self.store = store
        self.hub = hub
        self.embedder = embedder
        self.model = embedding_model_id
        self._lock = threading.Lock()
        self._signal = threading.Event()
        self._thread: threading.Thread | None = None
        self._persistent = False
        self._stopped = False

    def start(self) -> None:
        """Start periodic recovery, including work left behind at process shutdown."""
        with self._lock:
            self._persistent = True
            self._stopped = False
            self._schedule()

    def wake(self) -> None:
        """Notify a worker without accessing the database or waiting for a model call."""
        with self._lock:
            if not self._stopped:
                self._schedule()

    def _schedule(self) -> None:
        self._signal.set()
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._run, name="project-add-metadata", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            self._signal.set()
            thread = self._thread
        if thread:
            thread.join(timeout=5)

    def _run(self) -> None:
        while True:
            with self._lock:
                if self._stopped:
                    self._thread = None
                    return
                self._signal.clear()
            try:
                if self.process_one():
                    continue
            except Exception as exc:
                logger.warning("Project Add metadata recovery will retry (%s)", type(exc).__name__)
            with self._lock:
                if self._signal.is_set():
                    continue
                if not self._persistent:
                    self._thread = None
                    return
            self._signal.wait(5)

    def process_one(self) -> bool:
        """Claim and process one pending generation. A different process can supersede it."""
        claim = _claim(self.store)
        if claim is None:
            return False
        start = time.monotonic()
        warnings: list[str] = []
        with meter_usage() as meter:
            try:
                metadata, vector = {}, None
                if claim.episodes:
                    metadata, warning = topic_metadata(self.hub, claim.topic, claim.episodes)
                    if warning:
                        warnings.append(warning)
                    if self.embedder:
                        text = "\n".join(
                            [
                                claim.topic["topic_name"],
                                metadata["topic_summary"],
                                metadata["topic_description"],
                            ]
                        )
                        try:
                            vector = _vectors(self.embedder, [text], self.store.dim)[0]
                        except Exception as exc:
                            logger.warning(
                                "Project Add metadata embedding unavailable (%s)",
                                type(exc).__name__,
                            )
                            warnings.append("EMBEDDING_UNAVAILABLE")
                self._finish(claim, metadata, vector, start, meter.summary(), warnings)
            except Exception:
                self._backoff(claim, start, meter.summary())
                raise
        return True

    def _finish(
        self,
        claim: _Claim,
        metadata: dict,
        vector: str | None,
        start: float,
        usage: list[dict],
        warnings: list[str],
    ) -> None:
        topic = claim.topic
        with self.store.transaction() as cur:
            # Stage workers lock a job before touching its Space or Topic.
            _lock_event_jobs(cur, claim.pending)
            cur.execute(
                "SELECT project_id, clear_time FROM spaces WHERE id=%s FOR UPDATE",
                (topic["space_id"],),
            )
            space = cur.fetchone()
            eligible = (
                space
                and metadata
                and (space["clear_time"] is None or claim.accepted_at > space["clear_time"])
            )
            applied = False
            if eligible:
                cur.execute(
                    """UPDATE topics SET topic_summary=%s, topic_description=%s,
                              embedding=%s::vector, version=version+1, commit_time=clock_timestamp(),
                              extra=(extra - 'metadata_lease') || jsonb_build_object(
                                  'metadata_pending', '[]'::jsonb, 'metadata_warnings', %s::jsonb,
                                  'topic_embedding_model_id', %s::text,
                                  'metadata_writes', COALESCE((extra->>'metadata_writes')::bigint,0)+1)
                       WHERE id=%s AND space_id=%s AND topic_name=%s
                         AND extra->'metadata_lease'->>'token'=%s
                         AND (extra->>'metadata_generation')::bigint=%s""",
                    (
                        metadata["topic_summary"],
                        metadata["topic_description"],
                        vector,
                        json_value(warnings),
                        self.model if vector else None,
                        topic["id"],
                        topic["space_id"],
                        topic["topic_name"],
                        claim.token,
                        claim.generation,
                    ),
                )
                applied = cur.rowcount == 1
            if not applied:
                # Renamed or superseded while the model ran: leave its new work available.
                # With no eligible source after a clear there is nothing left to write.
                cur.execute(
                    """UPDATE topics SET extra=(extra - 'metadata_lease') || %s::jsonb
                       WHERE id=%s AND extra->'metadata_lease'->>'token'=%s
                         AND (extra->>'metadata_generation')::bigint=%s""",
                    (
                        json_value({} if eligible else {"metadata_pending": []}),
                        topic["id"],
                        claim.token,
                        claim.generation,
                    ),
                )
            _record(cur, claim, applied, round((time.monotonic() - start) * 1000), usage, warnings)

    def _backoff(self, claim: _Claim, start: float, usage: list[dict]) -> None:
        with self.store.transaction() as cur:
            _lock_event_jobs(cur, claim.pending)
            cur.execute(
                """UPDATE topics SET extra=jsonb_set(extra, '{metadata_lease,until}',
                                          to_jsonb(clock_timestamp() + interval '15 seconds'))
                   WHERE id=%s AND extra->'metadata_lease'->>'token'=%s""",
                (claim.topic["id"], claim.token),
            )
            # A lost commit reply can arrive after _finish has written both text and metrics.
            cur.execute(
                """SELECT 1 FROM add_jobs WHERE episode_id = ANY(%s)
                       AND stage_events @> jsonb_build_array(jsonb_build_object(
                           'event', 'metadata_done', 'detail',
                           jsonb_build_object('token', %s::text))) LIMIT 1""",
                (claim.pending, claim.token),
            )
            if cur.fetchone() is None:
                _record(
                    cur,
                    claim,
                    False,
                    round((time.monotonic() - start) * 1000),
                    usage,
                    ["METADATA_RETRY"],
                )
