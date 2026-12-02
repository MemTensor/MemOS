"""Abstract storage interface for project memory.

Conventions:
    - Ownership is checked by the caller (Playground); storage reads and writes by id. A
      write to a missing space does nothing unless the write itself reveals it
      (SpaceNotFoundError); assert_spaces and clear_space raise it.
    - Topics carry conversation times (first_chat_time / last_chat_time) and modification
      times (create_time / update_time, from the database clock); entries carry chat_time
      and their own create_time / update_time.
    - filters: groups are ORed, conditions inside a group ANDed; None or [] means no
      filter. On topics they compare the conversation times.
    - domains: domain names; None means no filter.
    - Retrieval reads see messages and Turns only through a visible Episode: one of
      space_ids (None: any space; []: none) whose topic is in domains (None or []: any).
    - Scores are raw (ts_rank_cd, or 1 - cosine distance); thresholds are the caller's.
"""

from abc import ABC, abstractmethod
from contextlib import AbstractContextManager
from datetime import datetime, timedelta
from typing import Any, Literal

from memos.project_dbs.item import (
    AddJob,
    AddStage,
    AnyEntry,
    ChunkHit,
    ConversationMessage,
    Domain,
    DomainUpdate,
    EntryHit,
    Episode,
    EpisodeHit,
    EvidenceMessage,
    EvidenceTurn,
    Message,
    MessageChunk,
    MessageHit,
    Page,
    SearchHit,
    Space,
    Topic,
    TopicChangeResult,
    TopicChangeSet,
    TopicFilter,
    Turn,
    TurnHit,
)


MAX_DOMAINS_PER_SPACE = 20


class BaseProjectDB(ABC):
    # ---------- spaces ----------
    @abstractmethod
    def create_space(
        self,
        project_id: str,
        space_name: str,
        instructions: str | None = None,
        domains: list[Domain] | None = None,
    ) -> tuple[Space, list[Domain]]:
        """Create a space and its initial domains in one transaction.

        Args:
            domains: Initial domains; a repeated name is inserted once.

        Returns:
            The space and the created domains with their ids.
        """

    @abstractmethod
    def assert_spaces(self, space_ids: list[str], domains: list[str] | None = None) -> list[Space]:
        """Check that the spaces exist and have the given domains registered.

        Args:
            domains: Domain names every space must have.

        Returns:
            The spaces in the given order, duplicates dropped.
        """

    @abstractmethod
    def update_space(
        self, space_id: str, space_name: str | None = None, instructions: str | None = None
    ) -> None:
        """Update the name and instructions of a space.

        Args:
            space_name: New name; None keeps it.
            instructions: New instructions; None keeps them, "" clears them.
        """

    @abstractmethod
    def delete_space(self, space_id: str) -> None:
        """Delete a space with its domains, topics, entries and Episodes."""

    @abstractmethod
    def get_space(self, space_id: str) -> Space | None:
        """Get a space with its Add columns (resource_bindings, Formation state).

        Returns:
            The space, or None if it does not exist.
        """

    # ---------- domains ----------
    # Domain writes touch only domain rows; a rejected batch changes nothing.
    @abstractmethod
    def create_domains(self, space_id: str, domains: list[Domain]) -> list[Domain]:
        """Register domains in batch; existing names are skipped.

        Returns:
            The newly registered domains.
        """

    @abstractmethod
    def update_domains(self, space_id: str, updates: list[DomainUpdate]) -> None:
        """Rename domains and update their descriptions in one write.

        Args:
            updates: One per domain_id; new_domain None keeps the name, description None keeps
                it and "" clears it.
        """

    @abstractmethod
    def delete_domains(self, space_id: str, domain_ids: list[str]) -> None:
        """Delete domains of a space; unknown ids are ignored.

        A domain still used by a topic rejects the whole batch.
        """

    @abstractmethod
    def list_domains(self, space_id: str) -> list[Domain]:
        """List every domain of a space, earlier batches first, then by name."""

    # ---------- topic and entry reads ----------
    @abstractmethod
    def list_topics(
        self,
        space_id: str,
        filters: list[TopicFilter] | None = None,
        page: int = 1,
        size: int | None = 10,
        preview_size: int = 5,
    ) -> Page[Topic]:
        """get/memory by space_id: a page of topics, latest conversation first.

        Args:
            size: Page size; None returns every topic.
            preview_size: ACTIVE entries shown per type on each topic, latest first.

        Returns:
            A page of topics.
        """

    @abstractmethod
    def list_entries(
        self,
        topic_id: str,
        entry_type: Literal["decision", "experience", "timeline"],
        filters: list[TopicFilter] | None = None,
        page: int = 1,
        size: int = 10,
    ) -> Page[AnyEntry]:
        """get/memory by topic_id: a page of ACTIVE entries of one type, latest first.

        Decisions carry their history and conflicts.

        Args:
            filters: Compared with the entry create_time / update_time.

        Returns:
            A page of entries.
        """

    @abstractmethod
    def get_topics_detail(
        self, cur: Any | None, topic_ids: list[str], with_entries: bool = True
    ) -> list[Topic]:
        """Get topics with all their ACTIVE entries.

        Args:
            cur: Cursor of transaction(), or None for a transaction of its own.
            with_entries: False returns the topic headers only.

        Returns:
            The topics in the given order; unknown ids are skipped.
        """

    @abstractmethod
    def get_entry(self, entry_id: str) -> AnyEntry | None:
        """get/memory/{id}: one ACTIVE entry of any type.

        A decision child-row id returns its decision.

        Returns:
            The entry with its topic_id and space_id, or None if it is missing or retired.
        """

    # ---------- topic writes ----------
    @abstractmethod
    def apply_changes(self, cur: Any | None, change_set: TopicChangeSet) -> list[TopicChangeResult]:
        """Write topic creates and updates; any failure rolls back the batch.

        Args:
            cur: Cursor of transaction(), or None for a transaction of its own.
            change_set: Creates and updates, with their conversation times.

        Returns:
            Results of the creates (ADD), then of the updates (UPDATE).
        """

    @abstractmethod
    def update_decision(
        self,
        decision_id: str,
        expected_update_time: datetime,
        content: str,
        embedding: list[float] | None = None,
    ) -> None:
        """update/memory: replace the content of a decision and clear its conflicts.

        Args:
            expected_update_time: update_time of the decision as read, timezone-aware.
            embedding: New vector; None clears it.
        """

    @abstractmethod
    def delete_topics(self, topic_ids: list[str]) -> None:
        """Delete topics with their entries; unknown ids are ignored."""

    @abstractmethod
    def clear_space(self, space_id: str) -> None:
        """delete/memory by space_id: delete the topics and Episodes of a space.

        The space, its domains, messages and Turns are kept. clear_time is recorded, and
        write-backs of tasks accepted before it are rejected.
        """

    # ---------- transactions ----------
    # Methods with a leading cur run inside that transaction(), or in their own when None.
    @abstractmethod
    def transaction(
        self, timeout_ms: float | None = None, *, snapshot: bool = True
    ) -> AbstractContextManager[Any]:
        """Open a transaction; it commits when the block ends and rolls back on an error.

        Args:
            timeout_ms: Statement timeout.
            snapshot: True for reads (one snapshot, repeatable read); False for writes such as
                an Add stage (read committed).

        Returns:
            A context manager yielding the cursor.
        """

    @abstractmethod
    def savepoint(self, cur: Any, timeout_ms: float) -> AbstractContextManager[None]:
        """Run the block in a savepoint of cur with a statement timeout.

        A timeout or rejected input rolls back to the savepoint as QueryAbortedError; cur
        stays usable.

        Args:
            timeout_ms: Statement timeout inside the block.
        """

    # ---------- search ----------
    @abstractmethod
    def search_topics_by_embedding(
        self,
        cur: Any | None,
        space_ids: list[str],
        query_vec: list[float],
        domains: list[str] | None = None,
        filters: list[TopicFilter] | None = None,
        top_k: int = 20,
        conversation_id: str | None = None,
    ) -> list[SearchHit]:
        """Topic stage of retrieval: the nearest topics with a vector.

        Args:
            cur: Cursor of transaction(), or None for a transaction of its own.
            conversation_id: Topics from this conversation come first on ties.

        Returns:
            At most top_k hits scored by 1 - cosine distance, best first.
        """

    @abstractmethod
    def search_topics_by_fulltext(
        self,
        cur: Any | None,
        space_ids: list[str],
        query_text: str,
        domains: list[str] | None = None,
        filters: list[TopicFilter] | None = None,
        top_k: int = 20,
        conversation_id: str | None = None,
    ) -> list[SearchHit]:
        """Like search_topics_by_embedding, for topics matching any query term.

        Returns:
            At most top_k hits scored by ts_rank_cd, best first.
        """

    @abstractmethod
    def search_entries_by_embedding(
        self,
        cur: Any | None,
        space_ids: list[str],
        query_vec: list[float],
        *,
        domains: list[str] | None = None,
        filters: list[TopicFilter] | None = None,
        top_k: int | None = None,
        per_topic: int = 6,
        topic_ids: list[str] | None = None,
        entry_types: list[str] | None = None,
        conversation_id: str | None = None,
    ) -> list[EntryHit]:
        """Entry stage of retrieval: the nearest entries, at most per_topic per topic.

        Decision child rows count for their decision; retired experiences are skipped.

        Args:
            cur: Cursor of transaction(), or None for a transaction of its own.
            top_k: Total limit; None returns all.
            topic_ids: Only these topics; None means any.
            entry_types: Only these types; None means any.
            conversation_id: Entries of topics from this conversation come first on ties.

        Returns:
            Hits scored by 1 - cosine distance, best first.
        """

    @abstractmethod
    def search_entries_by_fulltext(
        self,
        cur: Any | None,
        space_ids: list[str],
        query_text: str,
        *,
        domains: list[str] | None = None,
        filters: list[TopicFilter] | None = None,
        top_k: int | None = None,
        per_topic: int = 6,
        topic_ids: list[str] | None = None,
        entry_types: list[str] | None = None,
        conversation_id: str | None = None,
    ) -> list[EntryHit]:
        """Like search_entries_by_embedding, for entries matching any query term.

        Returns:
            Hits scored by ts_rank_cd, best first; [] for blank text.
        """

    # ---------- retrieval reads: Episodes, messages, Turns ----------
    # TODO(cleanup): unused since #2669 (reads go through project_memory.evidence_reads);
    # remove, or rework when evidence_reads moves here.
    @abstractmethod
    def search_episodes_by_fulltext(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        query_text: str,
        domains: list[str] | None = None,
        top_k: int = 20,
    ) -> list[EpisodeHit]:
        """Visible Episodes whose summary matches any query term.

        Returns:
            At most top_k hits by ts_rank_cd, best first; [] for blank text.
        """

    @abstractmethod
    def search_episodes_by_embedding(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        query_vec: list[float],
        domains: list[str] | None = None,
        top_k: int = 20,
    ) -> list[EpisodeHit]:
        """Visible Episodes with a summary and a vector, nearest first.

        Returns:
            At most top_k hits.
        """

    @abstractmethod
    def search_messages_by_fulltext(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        query_text: str,
        domains: list[str] | None = None,
        top_k: int = 20,
    ) -> list[MessageHit]:
        """Non-system messages matching any query term, each through one visible Episode.

        Returns:
            At most top_k hits by ts_rank_cd, best first; [] for blank text.
        """

    @abstractmethod
    def search_turns_by_embedding(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        query_vec: list[float],
        domains: list[str] | None = None,
        top_k: int = 20,
    ) -> list[TurnHit]:
        """Turns with a vector inside one visible Episode, nearest first.

        Returns:
            At most top_k hits.
        """

    @abstractmethod
    def get_messages_by_ids(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        domains: list[str] | None,
        pairs: list[tuple[str, str]],
    ) -> list[EvidenceMessage]:
        """Get non-system messages by (episode_id, message_id) through visible Episodes.

        Returns:
            The messages in the order of pairs; misses are skipped.
        """

    @abstractmethod
    def find_episode(
        self,
        memory_id: str,
        space_ids: list[str] | None,
        conversation_key: str | None = None,
    ) -> list[Episode]:
        """Find the visible Episode with this id and a summary.

        Args:
            conversation_key: Only this conversation.

        Returns:
            At most 2 Episodes, one per (space, conversation); more than one is ambiguous.
        """

    @abstractmethod
    def find_message(
        self,
        memory_id: str,
        space_ids: list[str] | None,
        conversation_key: str | None = None,
    ) -> list[EvidenceMessage]:
        """Like find_episode, for a non-system message id."""

    @abstractmethod
    def find_turn(
        self,
        memory_id: str,
        space_ids: list[str] | None,
        conversation_key: str | None = None,
    ) -> list[EvidenceTurn]:
        """Like find_episode, for a Turn id; both ends of the Turn lie inside the Episode."""

    @abstractmethod
    def list_conversation_messages(
        self,
        conversation_key: str,
        space_ids: list[str] | None,
        limit: int | None,
    ) -> list[ConversationMessage]:
        """The latest user / assistant / tool messages of a conversation.

        Only messages covered by a visible Episode are returned.

        Args:
            limit: Number of messages; None returns all.

        Returns:
            The messages, oldest first.
        """

    # ---------- lifecycle ----------
    def close(self) -> None:  # noqa: B027 - optional hook
        """Release connections and other resources."""

    # ---------- Add: Episodes, messages, Turns ----------
    @abstractmethod
    def get_episodes(self, episode_ids: list[str]) -> list[Episode]:
        """Get Episodes by id, without their messages.

        Returns:
            The Episodes in the given order, each once; unknown ids are skipped.
        """

    @abstractmethod
    def list_episode_messages(self, episode_id: str) -> list[Message]:
        """List every message in the range of an Episode, by message_seq."""

    @abstractmethod
    def update_episode(
        self,
        cur: Any | None,
        episode_id: str,
        summary: str | None,
        embedding: list[float] | None,
    ) -> None:
        """S2: write the trajectory summary and vector of an Episode.

        Args:
            cur: Cursor of transaction(), or None for a transaction of its own.
            summary: None clears it.
            embedding: None clears it.
        """

    @abstractmethod
    def upsert_turns(self, cur: Any | None, turns: list[Turn]) -> None:
        """S1: insert Turns, or replace existing ones, in one statement.

        An existing Turn is replaced only when the new message_ids contain every stored one.

        Args:
            cur: Cursor of transaction(), or None for a transaction of its own.
            turns: Distinct Turns, each with message ids.
        """

    # ---------- Add: message chunks ----------
    # A chunk is readable in a space when its [message_seq_start, message_seq_end] lies inside
    # one Episode of that space (open ones included), like a Turn; spaces share one copy.
    @abstractmethod
    def insert_chunks(self, cur: Any | None, chunks: list[MessageChunk]) -> list[MessageChunk]:
        """Insert chunks, giving each conversation's next chunk_seq in the given order.

        Embedding, embed_status and embed_attempt are written as given (the fast path embeds
        before inserting; a chunk without a vector stays pending).

        Args:
            cur: Cursor of transaction(), or None for a transaction of its own.

        Returns:
            The chunks with their chunk_seq.
        """

    @abstractmethod
    def list_pending_chunks(self, limit: int = 100, max_attempts: int = 3) -> list[MessageChunk]:
        """Chunks waiting for a vector: pending, or failed fewer than max_attempts times;
        least recently updated first. Skipped chunks never get one."""

    @abstractmethod
    def set_chunk_embeddings(self, cur: Any | None, results: dict[str, list[float] | None]) -> None:
        """Record one embedding attempt per chunk id: a vector marks it done, None marks it
        failed (retried by the backfill until max_attempts). Done and skipped chunks are not
        touched.

        Args:
            cur: Cursor of transaction(), or None for a transaction of its own.
        """

    @abstractmethod
    def search_chunks_by_embedding(
        self, cur: Any | None, space_ids: list[str], query_vec: list[float], top_k: int = 20
    ) -> list[ChunkHit]:
        """Chunks with a vector readable in the spaces, nearest first, each through one
        Episode (the first by space id, then Episode id)."""

    @abstractmethod
    def search_chunks_by_fulltext(
        self, cur: Any | None, space_ids: list[str], query_text: str, top_k: int = 20
    ) -> list[ChunkHit]:
        """Chunks readable in the spaces whose prefix or content matches any query term, by
        ts_rank_cd; [] for blank text."""

    @abstractmethod
    def delete_messages(
        self, cur: Any | None, project_id: str, conversation_key: str, message_ids: list[str]
    ) -> int:
        """Delete messages of one conversation and, in the same transaction, every chunk whose
        range covers one of them (chunks have no foreign key: one covers several messages).

        Returns:
            The number of messages deleted.
        """

    # ---------- Add jobs ----------
    # Stages: 0 accumulating -> 1 segment -> 2 extract -> 3 topics -> 4 decisions and
    # experiences -> 5 done. A worker claims a stage, runs it, then advances or fails the job;
    # both raise LeaseLostError when the job is no longer held under its lease.
    @abstractmethod
    def get_task_jobs(self, task_id: str) -> list[AddJob]:
        """get/status: the jobs of every Episode holding messages of a Task.

        Returns:
            The jobs by accept_time, then episode_id.
        """

    @abstractmethod
    def claim_job(self, stage: AddStage, lease: timedelta) -> AddJob | None:
        """Claim the oldest claimable job of a stage and lease it.

        Stages 1, 3 and 4 wait until the previous Episode has passed the same stage.

        Args:
            stage: Stage 1-4.
            lease: Lease duration; an expired lease can be claimed again.

        Returns:
            The job with its new lease_token and lease_until, or None if there is none.
        """

    @abstractmethod
    def advance_job(self, cur: Any | None, job: AddJob, target_stage: AddStage) -> None:
        """Advance a claimed job and write its fields; attempt, error and lease are cleared.

        In the write transaction of a stage, call it before the business writes.

        Args:
            cur: Cursor of transaction(), or None for a transaction of its own.
            job: The claimed job, carrying the fields to write.
            target_stage: A stage above job.stage.
        """

    @abstractmethod
    def fail_job(self, job: AddJob, error: dict[str, Any]) -> None:
        """Record a failure of the claimed stage; the third one marks the job failed.

        Args:
            job: The claimed job.
            error: Error details to store.
        """

    @abstractmethod
    def close_due_episodes(self, limit: int = 100) -> list[str]:
        """Close accumulating Episodes whose close_due_time has passed (stage 0 -> 1).

        Args:
            limit: Most Episodes closed per call.

        Returns:
            Ids of the closed Episodes.
        """

    @abstractmethod
    def close_open_episodes(self, space_id: str, conversation_key: str | None = None) -> list[str]:
        """flush: close the accumulating Episodes of a space now (stage 0 -> 1).

        Args:
            conversation_key: Only this conversation.

        Returns:
            Ids of the closed Episodes.
        """

    @abstractmethod
    def split_episode(
        self,
        cur: Any | None,
        current_episode: Episode,
        new_episodes: list[Episode],
        new_jobs: list[AddJob],
    ) -> None:
        """S1: shrink the current Episode and insert the new Episodes and their jobs.

        The new jobs start at stage 2, and successors of the current Episode follow the last
        new one. The current job is not touched; call advance_job first in the same transaction.

        Args:
            cur: Cursor of transaction(), or None for a transaction of its own.
            current_episode: The current Episode with its shrunk range.
            new_episodes: The new Episodes in order, previous_episode_id already chained.
            new_jobs: One job per new Episode, in the same order.
        """
