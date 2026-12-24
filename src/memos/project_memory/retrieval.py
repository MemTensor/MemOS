"""Fan out once per requested view, combine ranks, then apply one result budget."""

import asyncio

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from threading import BoundedSemaphore
from time import monotonic
from typing import TYPE_CHECKING

from memos.embedders.base import embedding_deadline
from memos.log import get_logger
from memos.project_dbs.item import EntryStatus
from memos.project_dbs.pool import db_context, db_deadline
from memos.project_memory.index import Vector, reciprocal_rank, terms
from memos.project_memory.store import Hit, PendingEmbedding, RetrievalUnavailableError, Scope
from memos.project_memory.types import time_key
from memos.project_memory.views import budget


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


class ProjectRetrieval:
    def __init__(
        self,
        store: "RetrievalStore",
        embed: Callable[[str], Vector] | None = None,
    ):
        self.store = store
        self.embed = embed
        self.providers = ThreadPoolExecutor(max_workers=8, thread_name_prefix="memos-project")
        self.provider_slots = BoundedSemaphore(8)

    def close(self) -> None:
        self.providers.shutdown(wait=False, cancel_futures=True)
        self.store.close()

    def _submit_provider(self, call: Callable, *args) -> Future:
        # A timed-out synchronous provider may keep running. Reserve its slot until
        # it actually finishes; leave the event loop's workers free for SQL reads.
        if not self.provider_slots.acquire(blocking=False):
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
        search_project = project_requested and not scope.empty
        if project_requested and scope.empty:
            # A successful empty project still participates in a mixed search.
            lanes["project"] = []
            project_ready.set_result([])

        fanout = monotonic()
        deadline = min(started + budget(0.46), fanout + budget(0.30))
        read_deadline = deadline - budget(0.02)
        vector_deadline = min(read_deadline, fanout + budget(0.23))
        failures: dict[str, type[Exception]] = {}
        degraded: set[str] = set()
        embed = self.embed if search_project else None
        queue_ms: dict[str, float] = {}
        vector_error = None

        def embedding() -> Vector | None:
            nonlocal vector_error
            queue_ms["vector"] = (monotonic() - fanout) * 1000
            try:
                if monotonic() >= vector_deadline:
                    return None
                with embedding_deadline(vector_deadline):
                    result = embed(query)
                self.store.validate_vector(result)
                if monotonic() < vector_deadline:
                    return result
            except Exception as exc:
                vector_error = type(exc).__name__
            return None

        shared_vector: Future[Vector | None]
        if embed is not None:
            try:
                shared_vector = self._submit_provider(embedding)
            except TimeoutError:
                vector_error = "ProviderBusy"
                shared_vector = Future()
                shared_vector.set_result(None)
        else:
            shared_vector = Future()
            shared_vector.set_result(None)
        reads = {
            name: PendingEmbedding(read_deadline, shared_vector, vector_deadline)
            for name in ("project", "evidence", "episodes")
        }

        async def database_call(name: str, call: Callable, *args):
            def invoke():
                queue_ms[name] = (monotonic() - fanout) * 1000
                if monotonic() >= read_deadline:
                    raise TimeoutError
                with db_deadline(deadline):
                    result = call(*args)
                if monotonic() > deadline:
                    raise TimeoutError
                return result

            # Inspect already completed results before expiring pending work when
            # the loop wakes late. Only the worker knows when the transaction ended.
            future = asyncio.get_running_loop().run_in_executor(None, copy_context().run, invoke)
            try:
                done, _ = await asyncio.wait([future], timeout=max(0, deadline - monotonic()))
                if not done:
                    raise TimeoutError
                return future.result()
            finally:
                future.cancel()

        async def recall_project() -> None:
            hits, partial = await database_call(
                "project",
                self.store.recall,
                scope,
                query,
                reads["project"],
                session,
                limit,
                threshold,
                filters,
            )
            reads["project"].partial = partial
            lanes["project"] = hits
            project_ready.set_result(hits)

        evidence = []
        episodes = []

        async def recall_evidence() -> None:
            evidence.extend(
                await database_call(
                    "evidence",
                    self.store.search_messages,
                    scope,
                    query,
                    reads["evidence"],
                    limit,
                    threshold,
                    filters,
                )
            )

        async def recall_episodes() -> None:
            episodes.extend(
                await database_call(
                    "episodes",
                    self.store.search_episodes,
                    scope,
                    query,
                    reads["episodes"],
                    limit,
                    threshold,
                    filters,
                )
            )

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

        channels = []
        if search_project:
            channels.append(run("project", recall_project))
            channels.append(run("evidence", recall_evidence))
            channels.append(run("episodes", recall_episodes))
        if any(v in PERSONAL_GROUPS for v in views):
            channels.append(run("personal", recall_personal))
        loop = asyncio.get_running_loop()
        wake_lag_ms = 0.0

        def measure_lag() -> None:
            nonlocal wake_lag_ms
            wake_lag_ms = max(0, monotonic() - vector_deadline) * 1000

        timer = loop.call_later(max(0, vector_deadline - monotonic()), measure_lag)
        try:
            await asyncio.gather(*channels)
        finally:
            timer.cancel()
        if embed is not None and (
            not shared_vector.done() or shared_vector.cancelled() or shared_vector.result() is None
        ):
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
        return data
