"""Fan out once per requested view, combine ranks, then apply one result budget."""

import asyncio
import os

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextvars import copy_context
from threading import BoundedSemaphore, Event
from time import monotonic
from typing import TYPE_CHECKING

from memos.embedders.base import embedding_deadline
from memos.log import get_logger
from memos.project_dbs.item import EntryStatus
from memos.project_dbs.pool import db_context, db_deadline
from memos.project_memory.index import Vector, reciprocal_rank, terms
from memos.project_memory.search_ranking import RankingWriter
from memos.project_memory.store import ChannelRead, Hit, RetrievalUnavailableError, Scope
from memos.project_memory.types import time_key
from memos.project_memory.views import SEARCH_WINDOW_SECONDS, budget


if TYPE_CHECKING:
    from memos.project_dbs.item import TopicFilter
    from memos.project_memory.store import RetrievalStore


logger = get_logger(__name__)
PERSONAL_GROUPS = {
    "detail_factual": "text_mem",
    "preference": "pref_mem",
    "tool_memory": "tool_mem",
    "skill": "skill_mem",
    "profile": "profile_mem",
    "event": "event_mem",
}


class RetrievalTimeoutError(RetrievalUnavailableError):
    """All requested search channels timed out."""


class _SearchBudget:
    """Absolute deadlines shared by all three project readers."""

    def __init__(self, started: float, fanout: float) -> None:
        self.hard_deadline = started + budget(0.50)
        self.base_deadline = min(self.hard_deadline, fanout + budget(SEARCH_WINDOW_SECONDS))
        self.finish_margin = budget(0.02)
        # Even late validation must leave a chance for a text-only search.
        self.model_timeout = budget(0.25)
        self.vector_deadline = min(
            fanout + self.model_timeout, self.hard_deadline - self.finish_margin - budget(0.05)
        )

    def queued_vector_deadline(self, acquired: float) -> float:
        # Only a saturated provider gets queue credit. Never lengthen an actual
        # model call or borrow from the final 150 ms of SQL time for this credit.
        latest = self.hard_deadline - self.finish_margin - budget(0.15)
        return max(
            self.vector_deadline,
            min(acquired + self.model_timeout, self.vector_deadline + budget(0.07), latest),
        )

    def project_deadline(self, ready: float) -> float:
        # Keep the normal 350 ms target. Slow embeddings may use spare validation
        # time to leave up to 230 ms for database work, including pool checkout.
        ready = min(ready, self.vector_deadline)
        target = ready + budget(0.23) + self.finish_margin
        return min(self.hard_deadline, max(self.base_deadline, target))


def mix(lanes: list[list[Hit]], limit: int) -> tuple[list[Hit], bool]:
    hits, scores = {}, {}
    for lane in lanes:
        seen = set()
        for rank, hit in enumerate(lane, 1):
            if hit.key not in seen:
                scores[hit.key] = scores.get(hit.key, 0.0) + reciprocal_rank(rank)
                hits.setdefault(hit.key, hit)
                seen.add(hit.key)
    if not hits:
        return [], False
    peak = max(scores.values())
    features = {}
    for key, hit in hits.items():
        text = " ".join(
            str(hit.data.get(k, ""))
            for k in ("topic_name", "topic_summary", "content", "memory", "preference")
        )
        features[key] = set(terms(text))
    similarity = dict.fromkeys(hits, 0.0)
    remaining = set(hits)
    selected = []
    while remaining and len(selected) < limit:

        def priority(key: tuple) -> tuple:
            return (
                -(0.8 * scores[key] / peak - 0.2 * similarity[key]),
                not hits[key].current_session,
                key,
            )

        best = min(remaining, key=priority)
        remaining.remove(best)
        selected.append(hits[best])
        for key in remaining:
            union = features[key] | features[best]
            if union:
                overlap = len(features[key] & features[best]) / len(union)
                similarity[key] = max(similarity[key], overlap)
    return selected, bool(remaining)


def chronological_decisions(hits: list[dict]) -> list[dict]:
    """Keep archived statements under their current Decision, never as ranked hits."""

    def statement(card: dict, status: EntryStatus) -> dict:
        # The shared HTTP model keeps content but strips the status and speaker fields.
        who = card.get("speaker") or ", ".join(card["user_ids"])
        label = status.name.lower()
        return {
            **card,
            "status": int(status),
            "content": f"[{card['chat_time']} | {who} | {label}] {card['content']}",
        }

    def event_order(card):
        return time_key(card["chat_time"]), card["id"]

    rows = {}
    for hit in hits:
        if hit.get("status") == EntryStatus.ARCHIVED or hit["id"] in rows:
            continue
        root = {k: v for k, v in hit.items() if k not in ("history", "conflicts")}
        current = statement(root, EntryStatus.ACTIVE)
        if hit.get("history"):
            history = {card["id"]: statement(card, EntryStatus.ARCHIVED) for card in hit["history"]}
            current["history"] = sorted(history.values(), key=event_order)
        rows[hit["id"]] = current
        for card in hit.get("conflicts", []):
            if card["id"] not in rows:
                rows[card["id"]] = {**root, **statement(card, EntryStatus.CONFLICT)}
    return sorted(rows.values(), key=event_order)


def _discount_echoes(project, selected, limit, threshold, query):
    """Keep original evidence when it adds context beyond delivered decisions."""
    delivered = {
        row["id"]
        for row in sorted(project["decisions"], key=lambda r: -r["relativity"])[:limit]
        if row["status"] == 0
    }
    messages, episodes = {}, {}
    for root in selected:
        for hit in (root, *root.entries):
            decision = hit.decision
            if not decision or decision.id not in delivered or decision.conflicts:
                continue
            for source in decision.extra.sources:
                if source.conversation_id and source.message_id and source.quote:
                    key = source.conversation_id, source.message_id
                    messages.setdefault(key, set()).add(
                        (source.quote.strip(), decision.content.strip())
                    )
                if source.episode_id:
                    key = decision.space_id, source.episode_id
                    episodes.setdefault(key, set()).add(
                        (decision.content.strip(), decision.content.strip())
                    )

    def keep(row, statements):
        text = row["content"].strip()
        if not statements or not text or (query and query.casefold() in text.casefold()):
            return True
        if any(text == original == conclusion for original, conclusion in statements):
            return False
        # Never truncate or rewrite evidence. A partial quote or summary can
        # include an independent requirement, exception or change of scope.
        covered = {w for original, _ in statements for w in terms(original)}
        words = set(terms(text))
        if words:
            fraction = len(words & covered) / len(words)
            row["relativity"] = max(threshold, row["relativity"] * (1 - 0.2 * fraction**2))
        return True

    project["messages"] = [
        row
        for row in project["messages"]
        if keep(row, messages.get((row.get("conversation_id"), row["message_id"])))
    ]
    project["episodes"] = [
        row for row in project["episodes"] if keep(row, episodes.get((row["space_id"], row["id"])))
    ]


def _provider_workers() -> int:
    """One per-process limit for query embeddings and personal recall."""
    try:
        workers = int(os.getenv("MEMOS_PROJECT_SEARCH_PROVIDER_WORKERS") or 12)
    except ValueError:
        return 12
    return workers if 1 <= workers <= 16 else 12


class ProjectRetrieval:
    def __init__(
        self,
        store: "RetrievalStore",
        embed: Callable[[str], Vector] | None = None,
    ):
        self.store = store
        self.embed = embed
        workers = _provider_workers()
        self.providers = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="memos-project")
        self.provider_slots = BoundedSemaphore(workers)
        self.readers = ThreadPoolExecutor(max_workers=32, thread_name_prefix="memos-project-read")

        self._ranking_writer = (
            RankingWriter() if os.getenv("MEMOS_PROJECT_SEARCH_TRACE") == "1" else None
        )

    def close(self) -> None:
        self.providers.shutdown(wait=False, cancel_futures=True)
        self.readers.shutdown(wait=False, cancel_futures=True)
        self.store.close()
        if self._ranking_writer is not None:
            self._ranking_writer.close()

    def _submit_provider(self, call: Callable, *args, wait: float = 0) -> Future:
        # A timed-out synchronous provider may keep running. Reserve its slot until
        # it actually finishes; leave the event loop's workers free for SQL reads.
        if not self.provider_slots.acquire(timeout=wait):
            raise TimeoutError("Project recall provider workers are busy")
        try:
            future = self.providers.submit(copy_context().run, call, *args)
        except BaseException:
            self.provider_slots.release()
            raise
        future.add_done_callback(lambda _: self.provider_slots.release())
        return future

    async def search(
        self,
        scope: Scope,
        query: str,
        session: str | None,
        views: list[str],
        limit: int,
        personal: Callable | None = None,
        *,
        threshold: float = 0.45,
        filters: list["TopicFilter"] | None = None,
    ) -> dict:
        started = monotonic()
        with db_context("search_validate"), db_deadline(started + budget(0.25)):
            scope = await asyncio.wait_for(
                asyncio.to_thread(self.store.validate, scope), budget(0.25)
            )
        lanes = {}
        project_ready = Future()
        accepted_project = None
        project_requested = "project" in views
        personal_requested = any(v in PERSONAL_GROUPS for v in views)
        search_project = project_requested and not scope.empty
        if project_requested and scope.empty:
            # A successful empty project still participates in a mixed search.
            lanes["project"] = []
            project_ready.set_result([])

        fanout = monotonic()
        window = _SearchBudget(started, fanout)
        deadline = window.base_deadline
        read_deadline = deadline - window.finish_margin
        vector_deadline = window.vector_deadline
        failures: dict[str, type[Exception]] = {}
        degraded: set[str] = set()
        embed = self.embed if search_project else None
        queue_ms: dict[str, float] = {}
        vector_error = None
        finished = Event()

        def embedding(*, queued: bool = False) -> Vector | None:
            nonlocal vector_error
            began = monotonic()
            queue_ms["vector"] = (began - fanout) * 1000
            try:
                if finished.is_set() or began >= vector_deadline:
                    return None
                cutoff = window.queued_vector_deadline(began) if queued else vector_deadline
                with embedding_deadline(cutoff):
                    result = embed(query)
                self.store.validate_vector(result)
                if monotonic() < cutoff:
                    return result
            except Exception as exc:
                vector_error = type(exc).__name__
            return None

        # Start immediately if possible, ahead of personal recall (which may itself
        # wait for project results). Never block the event loop on a provider slot.
        shared_vector = None
        if embed is not None:
            try:
                shared_vector = self._submit_provider(embedding)
            except TimeoutError:
                if personal_requested:
                    vector_error = "ProviderBusy"

        def resolve_vector() -> Vector | None:
            nonlocal vector_error
            if embed is None or finished.is_set():
                return None
            future = shared_vector
            cutoff = vector_deadline
            if future is None:
                # Mixed recall shares these slots and may already be waiting
                # on project_ready. Keep its immediate full-text fallback.
                if personal_requested:
                    return None
                # A burst can fill all provider slots. Queue only within the original
                # embedding budget, without holding any SQL worker or connection.
                try:
                    future = self._submit_provider(
                        lambda: embedding(queued=True), wait=max(0, vector_deadline - monotonic())
                    )
                    cutoff = window.queued_vector_deadline(monotonic())
                except TimeoutError:
                    vector_error = "ProviderBusy"
                    return None
            try:
                return future.result(timeout=max(0, cutoff - monotonic()))
            except FutureTimeoutError:
                future.cancel()
                return None

        writer = self._ranking_writer
        trace = writer is not None and search_project and writer.available()
        reads = {
            name: ChannelRead(read_deadline, ranking=[] if trace else None)
            for name in ("project", "evidence", "episodes")
        }

        def invoke(name: str, queued: float, call: Callable, *args):
            queue_ms[name] = (monotonic() - queued) * 1000
            if finished.is_set() or monotonic() >= reads[name].read_deadline:
                raise TimeoutError
            channel_deadline = reads[name].read_deadline + window.finish_margin
            with db_context(f"search_{name}"), db_deadline(channel_deadline):
                result = call(scope, query, reads[name], *args, limit, threshold, filters)
            if monotonic() > channel_deadline:
                raise TimeoutError
            return result

        def dispatch() -> dict[str, Future]:
            # Wait once, before any channel borrows a connection. This deadline also
            # starts the text-only fallback if the event loop is temporarily blocked.
            vector = resolve_vector()
            queued = monotonic()
            if finished.is_set():
                return {}
            complete_by = window.project_deadline(queued) if embed is not None else deadline
            if queued >= complete_by - window.finish_margin:
                raise TimeoutError
            jobs = {}
            for name, call, args in (
                ("project", self.store.recall, (session,)),
                ("evidence", self.store.search_messages, ()),
                ("episodes", self.store.search_episodes, ()),
            ):
                reads[name].read_deadline = complete_by - window.finish_margin
                reads[name].vector = vector
                jobs[name] = self.readers.submit(
                    copy_context().run, invoke, name, queued, call, *args
                )
            return jobs

        async def database_call(name: str):
            # A delayed loop can still collect work completed before the deadline.
            done, _ = await asyncio.wait([dispatched], timeout=max(0, deadline - monotonic()))
            if not done:
                raise TimeoutError
            job = dispatched.result()[name]
            if job.done():
                return job.result()
            wrapped = asyncio.wrap_future(job)
            try:
                channel_deadline = reads[name].read_deadline + window.finish_margin
                done, _ = await asyncio.wait(
                    [wrapped], timeout=max(0, channel_deadline - monotonic())
                )
                if done:
                    return wrapped.result()
                # SQL timeouts normally roll back to a savepoint. A stalled driver
                # may outlive the channel, so keep already completed text evidence.
                fallback = reads[name].fallback
                if fallback is not None:
                    reads[name].partial = True
                    return fallback()
                raise TimeoutError
            finally:
                wrapped.cancel()

        async def recall_project() -> None:
            hits, partial = await database_call("project")
            reads["project"].partial = partial
            lanes["project"] = hits
            project_ready.set_result(hits)

        evidence = []
        episodes = []

        async def recall_evidence() -> None:
            evidence.extend(await database_call("evidence"))

        async def recall_episodes() -> None:
            episodes.extend(await database_call("episodes"))

        async def recall_personal() -> None:
            if personal is None:
                raise LookupError("Personal search is unavailable")
            nonlocal accepted_project
            hits, accepted_project = await asyncio.wait_for(
                asyncio.wrap_future(
                    self._submit_provider(personal, project_ready if project_requested else None)
                ),
                max(0, deadline - monotonic()),
            )
            lanes["personal"] = hits

        async def run(channel: str, call: Callable) -> None:
            try:
                with db_context(f"search_{channel}"):
                    await call()
                if channel in reads and reads[channel].partial:
                    degraded.add(channel)
            except Exception as exc:
                failures[channel] = type(exc)
                if channel == "project" and not project_ready.done():
                    project_ready.set_result([])
                logger.warning(
                    "Project search channel %s unavailable (%s)", channel, type(exc).__name__
                )

        loop = asyncio.get_running_loop()
        channels = []
        if search_project:
            dispatched = loop.run_in_executor(None, copy_context().run, dispatch)
            channels.append(run("project", recall_project))
            channels.append(run("evidence", recall_evidence))
            channels.append(run("episodes", recall_episodes))
        if personal_requested:
            channels.append(run("personal", recall_personal))
        wake_lag_ms = 0.0

        def measure_lag() -> None:
            nonlocal wake_lag_ms
            wake_lag_ms = max(0, monotonic() - vector_deadline) * 1000

        timer = loop.call_later(max(0, vector_deadline - monotonic()), measure_lag)
        try:
            await asyncio.gather(*channels)
        finally:
            timer.cancel()
            finished.set()
            if search_project:
                dispatched.cancel()
        if embed is not None and reads["project"].vector is None:
            degraded.add("vector")
            logger.warning(
                "Project query embedding unavailable (%s)", vector_error or "TimeoutError"
            )
        if failures or degraded or wake_lag_ms > 10:
            logger.info(
                "Project search elapsed_ms=%.2f validation_ms=%.2f loop_lag_ms=%.2f "
                "max_queue_ms=%.2f vector_queue_ms=%.2f degraded=%s",
                (monotonic() - started) * 1000,
                (fanout - started) * 1000,
                wake_lag_ms,
                max(queue_ms.values(), default=0),
                queue_ms.get("vector", 0),
                sorted(degraded.union(failures)),
            )
        # Count completed channels, including genuine misses. Embedding is only
        # an input to retrieval and cannot make an otherwise failed search succeed.
        if failures and len(failures) == len(channels) and not (project_requested and scope.empty):
            if all(
                issubclass(kind, TimeoutError | asyncio.TimeoutError) for kind in failures.values()
            ):
                raise RetrievalTimeoutError("All search channels timed out")
            raise RetrievalUnavailableError("All search channels failed")
        degraded.update(failures)
        if accepted_project is not None and "project" in lanes:
            lanes["project"] = [hit for hit in lanes["project"] if hit.key in accepted_project]
        if len(lanes) > 1:
            selected, _ = mix([lanes[k] for k in sorted(lanes)], limit)
        else:
            selected = next(iter(lanes.values()), [])[:limit]
        data = {PERSONAL_GROUPS[v]: [] for v in views if v in PERSONAL_GROUPS}
        project = {
            "topics": [],
            "decisions": [],
            "experiences": [],
            "timelines": [],
            "episodes": episodes,
            "messages": evidence,
        }
        if "project" in views:
            data["project_mem"] = project
        if degraded:
            data["degraded"] = sorted(degraded)
        personal_buckets = {}
        for hit in selected:
            if hit.bucket is None:
                project[hit.group].append(hit.data)
                for entry in hit.entries:
                    project[entry.group].append(entry.data)
                continue
            bucket_key = (hit.group, hit.bucket["cube_id"])
            if bucket_key not in personal_buckets:
                bucket = {**hit.bucket, "memories": []}
                data[hit.group].append(bucket)
                personal_buckets[bucket_key] = bucket
            bucket = personal_buckets[bucket_key]
            bucket["memories"].append(hit.data)
            if "total_nodes" in bucket:
                bucket["total_nodes"] = len(bucket["memories"])
        for rows in project.values():
            rows.sort(key=lambda row: -row["relativity"])
        if project["decisions"]:
            project["decisions"] = chronological_decisions(project["decisions"])
            if len(scope.spaces or ()) == 1 and views == ["project"]:
                _discount_echoes(project, selected, limit, threshold, query)
                for group in ("messages", "episodes"):
                    project[group].sort(key=lambda row: -row["relativity"])
        if trace:
            writer.submit(
                [c for name, state in reads.items() if name not in failures for c in state.ranking],
                project,
            )
        return data
