"""Abstract storage interface for project memory.

Ownership is checked by the outer layer (Playground): storage reads and writes by space_id,
topic id or entry id directly; only create_space takes project_id. Storage does not check that a
space exists before writing: a write that finds no space does nothing, unless the write itself
reveals it (inserting domains into a missing space is SpaceNotFoundError). Reads that return the
space (assert_spaces) raise SpaceNotFoundError.

Times: a topic carries conversation times (first_chat_time / last_chat_time, the chat_time of
its messages, given by the organizer) and modification times (create_time / update_time,
written by storage from the database clock on every write to the topic row). Entries carry
chat_time plus their own create_time / update_time.

Filter parameters mean the same everywhere:
  filters  list[TopicFilter]; groups are ORed, conditions inside a group ANDed; None or []
           means no filter. Only create_time and update_time exist this phase; on topics
           they compare the conversation times (first_chat_time / last_chat_time).
  domains  domain names; None means no filter.
messages, episodes, turns and add_jobs are written by the Add plugin's storage, not here;
the retrieval reads below only read them.

Retrieval reads of messages, Episodes and Turns share one scope: space_ids (None: any space;
[]: none), domains (None or []: any; else the domain of the Episode's topic, so unfiled
Episodes drop out); clear_space deletes a space's Episodes. A message or
Turn is visible only through such an Episode (a Turn needs both ends inside it). Scores are
raw: ts_rank_cd for full text, 1 - cosine distance for vectors; thresholds are the caller's.
"""

from abc import ABC, abstractmethod
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Any, Literal

from memos.project_dbs.item import (
    AnyEntry,
    ConversationMessage,
    Domain,
    DomainUpdate,
    EntryHit,
    Episode,
    EpisodeHit,
    EvidenceMessage,
    EvidenceTurn,
    MessageHit,
    Page,
    SearchHit,
    Space,
    Topic,
    TopicChangeResult,
    TopicChangeSet,
    TopicFilter,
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
        """Create the space and its initial domains in one transaction; returns the space and
        the created domains with their ids (a repeated name is inserted once).
        DomainLimitExceededError if they exceed the cap."""

    @abstractmethod
    def assert_spaces(self, space_ids: list[str], domains: list[str] | None = None) -> list[Space]:
        """Check that every space exists (SpaceNotFoundError) and has every given domain
        registered (DomainNotFoundError). Returns the spaces in the given order, duplicates
        dropped, [] for []. Ownership is the caller's check: each Space carries project_id."""

    @abstractmethod
    def update_space(
        self, space_id: str, space_name: str | None = None, instructions: str | None = None
    ) -> None:
        """Omitted fields are kept; an empty instructions string clears it. update_time is
        bumped even when neither field is given. A missing space: nothing happens."""

    @abstractmethod
    def delete_space(self, space_id: str) -> None:
        """Delete the space; domains, topics, entries and Episodes cascade. A missing space:
        nothing happens."""

    # ---------- domains ----------
    # Domain writes touch only domain rows (each written row gets update_time = now()); the
    # space row's update_time is left alone. A rejected batch changes nothing.
    @abstractmethod
    def create_domains(self, space_id: str, domains: list[Domain]) -> list[Domain]:
        """Register in batch; existing names are skipped and keep their values. Returns only
        the newly registered domains. DomainLimitExceededError if the space would exceed the
        cap, also under concurrent batches. SpaceNotFoundError if the space is missing (seen by
        the insert); an empty batch writes nothing and returns []."""

    @abstractmethod
    def update_domains(self, space_id: str, updates: list[DomainUpdate]) -> None:
        """Apply the batch in one write (new_domain None keeps the name, description None keeps
        it, "" clears it); domain_ids must be distinct (the caller rejects duplicates). Rejects
        the whole batch with DomainRenameConflictError (carrying old and new) when a rename hits
        the unique name of the space: the first item in request order whose new name is the
        current name of another domain or the new name of an earlier item. Otherwise
        DomainNotFoundError (carrying domain_id) for the first requested id, in request order,
        that is not a domain of the space (unknown, of another space, or the space is missing).
        Renames are applied by the database row by row, so a chained rename (a -> c together
        with b -> a) may pass or fail depending on row order; swaps and two items with the same
        new name always fail. Topics refer to domains by id, so renames need no topic writes."""

    @abstractmethod
    def delete_domains(self, space_id: str, domain_ids: list[str]) -> None:
        """Delete by domain_id within the space. Unknown ids, ids of another space and a
        missing space are ignored. DomainInUseError rejects the whole batch if any domain is
        used by a topic; its names are the referenced domains of the batch in list order
        (create_time, then name)."""

    @abstractmethod
    def list_domains(self, space_id: str) -> list[Domain]:
        """Full list, not paginated, in list order: earlier batches first (create_time), then
        by name. A missing space gives []."""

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
        """get/memory by space_id. Topics by last_chat_time (latest conversation) first, then
        id; size None returns every topic (page is then ignored). Each topic carries at most
        preview_size ACTIVE entries per type, without history/conflicts: the latest by
        chat_time (then id), returned in that order for every type."""

    @abstractmethod
    def list_entries(
        self,
        topic_id: str,
        entry_type: Literal["decision", "experience", "timeline"],
        filters: list[TopicFilter] | None = None,
        page: int = 1,
        size: int = 10,
    ) -> Page[AnyEntry]:
        """get/memory by topic_id. ACTIVE entries of one type by chat_time newest first, then
        id (timeline too), paginated; decisions carry their full history and conflicts.
        Filter ranges compare the entry create_time / update_time."""

    @abstractmethod
    def get_topics_detail(
        self, cur: Any | None, topic_ids: list[str], with_entries: bool = True
    ) -> list[Topic]:
        """cur: as for the search methods. Full topics with all ACTIVE entries (decisions with history/conflicts; entries by
        chat_time, then id), in the given order of topics. Unknown ids are skipped.
        with_entries=False returns the topic headers only. Display order is the caller's."""

    @abstractmethod
    def get_entry(self, entry_id: str) -> AnyEntry | None:
        """get/memory/{id}: one ACTIVE entry, any type, with topic_id and space_id; a decision
        child-row id returns its decision. None when the id does not exist or is a retired
        (ARCHIVED) experience."""

    # ---------- topic writes ----------
    @abstractmethod
    def apply_changes(self, change_set: TopicChangeSet) -> list[TopicChangeResult]:
        """Write creates and updates in one transaction; any failure rolls back the batch.
        first_chat_time / last_chat_time come from the change set (an update moves
        last_chat_time only when given); create_time / update_time are the database clock
        (a create sets both, an update sets update_time). Errors:
        SpaceNotFoundError, SpaceClearedError (accept_time <= clear_time), VersionConflictError,
        DomainNotFoundError (unregistered domain), TopicNotFoundError (unknown topic),
        EntryNotFoundError (upserted entry or child id not found).
        Writing sources recomputes conversation_ids, writing anchors recomputes anchor_keys,
        in the same statement. Decision history becomes ARCHIVED child rows (append-only;
        items with an id are kept untouched), conflicts replace the CONFLICT child rows
        (items with an id keep it). An entry upserted by id is replaced whole; a missing
        embedding clears the stored vector. Results: creates (ADD) then updates (UPDATE)."""

    @abstractmethod
    def update_decision(
        self,
        decision_id: str,
        expected_update_time: datetime,
        content: str,
        embedding: list[float] | None = None,
    ) -> None:
        """update/memory. Replace content and embedding (None clears it), delete the
        CONFLICT child rows and bump the entry version, in one transaction; the topic
        version and modification times are unchanged. UpdateConflictError if update_time
        differs (exact, microsecond precision) or the id is not an ACTIVE decision.
        expected_update_time must be timezone-aware."""

    @abstractmethod
    def delete_topics(self, topic_ids: list[str]) -> None:
        """Entries cascade with topics; Episodes filed under them get topic_id NULL.
        Unknown ids are ignored."""

    @abstractmethod
    def clear_space(self, space_id: str) -> None:
        """delete/memory by space_id: delete the space's topics (entries cascade) and its
        Episodes (Add's add_jobs and add_episode_events cascade), record clear_time and reset
        the Formation state; keep the space, its domains, and the messages and Turns (they
        belong to the project). Write-backs of tasks accepted before clear_time are rejected.
        SpaceNotFoundError if the space does not exist."""

    # ---------- transactions ----------
    # The search methods (search_* and get_messages_by_ids) take cur first: the cursor of a
    # transaction() to run inside it, or None to run in a transaction of their own. They may
    # execute on that cursor itself: rows of cur not yet fetched are lost.
    @abstractmethod
    def transaction(self, timeout_ms: float | None = None) -> AbstractContextManager[Any]:
        """A transaction yielding cur: one snapshot for every statement in the block
        (repeatable read; not enforced read-only), each statement limited to timeout_ms when
        given. Commits when the block ends normally, rolls back on an error."""

    @abstractmethod
    def savepoint(self, cur: Any, timeout_ms: float) -> AbstractContextManager[None]:
        """Run the block in a savepoint of cur with its statements limited to timeout_ms. A
        statement that times out or rejects its input rolls back to the savepoint and raises
        QueryAbortedError; cur stays usable and gets its own timeout back. Any other database
        error leaves cur aborted (releasing the savepoint then fails as well)."""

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
        """The topic stage of retrieval: the top_k topics with a vector, by cosine distance,
        ties: topics of conversation_id first, then topic id, then space id. Within space_ids,
        domains and filters. Score is
        1 - cosine distance (raw, no threshold); in_conversation tells whether the topic
        comes from conversation_id."""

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
        """Like search_topics_by_embedding for topics matching any query term (name, summary,
        description); score is ts_rank_cd, best first."""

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
        """The entry stage of retrieval: entries in space_ids, domains and filters
        (filters apply to the topic conversation times), of topic_ids and entry_types when
        given (None: any; [] gives []). Decision child rows count for their decision (best
        score kept); retired experiences are skipped. Per topic the per_topic best entries
        (score, then entry id), all of them ordered by score (raw: 1 - cosine distance, no
        threshold), then entries of topics from conversation_id (as the topic stage:
        conversation_id = ANY(conversation_ids) DESC NULLS LAST, so with no conversation_id
        topics without conversations come first), then entry id, then space id; at most top_k
        (None: all)."""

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
        """Same as search_entries_by_embedding, matching any query term; score is
        ts_rank_cd. Blank text gives []."""

    # ---------- retrieval reads: Episodes, messages, Turns (see the module docstring) ----------
    # TODO(cleanup): unused since #2669 (search has no episode / trajectory lane; get_memory/{id}
    # and get_message read through project_memory.evidence_reads on Add's coming layout).
    # Remove with the final cleanup, or rework when evidence_reads moves here.
    @abstractmethod
    def search_episodes_by_fulltext(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        query_text: str,
        domains: list[str] | None = None,
        top_k: int = 20,
    ) -> list[EpisodeHit]:
        """Visible Episodes with a non-empty summary matching any query term; best ts_rank_cd
        first, then Episode id, then space id; at most top_k. Blank text gives []."""

    @abstractmethod
    def search_episodes_by_embedding(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        query_vec: list[float],
        domains: list[str] | None = None,
        top_k: int = 20,
    ) -> list[EpisodeHit]:
        """Visible Episodes with a non-empty summary and a vector; nearest first, then
        Episode id, then space id; at most top_k."""

    @abstractmethod
    def search_messages_by_fulltext(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        query_text: str,
        domains: list[str] | None = None,
        top_k: int = 20,
    ) -> list[MessageHit]:
        """Non-system messages matching any query term, each through one visible Episode
        (lowest space id, then Episode id); best ts_rank_cd first, then message id, space id,
        conversation; at most top_k. Blank text gives []."""

    @abstractmethod
    def search_turns_by_embedding(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        query_vec: list[float],
        domains: list[str] | None = None,
        top_k: int = 20,
    ) -> list[TurnHit]:
        """Turns with a vector whose first and last messages lie inside one visible Episode
        (lowest space id, then Episode id); nearest first, then Turn id, space id,
        conversation; at most top_k."""

    @abstractmethod
    def get_messages_by_ids(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        domains: list[str] | None,
        pairs: list[tuple[str, str]],
    ) -> list[EvidenceMessage]:
        """For each (episode_id, message_id): the non-system message of that id inside that
        Episode, when the Episode is visible. In the order of pairs; misses are skipped."""

    @abstractmethod
    def find_episode(
        self,
        memory_id: str,
        space_ids: list[str] | None,
        conversation_key: str | None = None,
    ) -> list[Episode]:
        """The visible Episode with this id and a non-empty summary, optionally in one
        conversation. At most 2 results, one per (space, conversation) by space id then
        conversation; more than one means ambiguous, which the caller decides."""

    @abstractmethod
    def find_message(
        self,
        memory_id: str,
        space_ids: list[str] | None,
        conversation_key: str | None = None,
    ) -> list[EvidenceMessage]:
        """Like find_episode for a non-system message id (message ids are per conversation),
        each through the visible Episode of that (space, conversation) that covers it."""

    @abstractmethod
    def find_turn(
        self,
        memory_id: str,
        space_ids: list[str] | None,
        conversation_key: str | None = None,
    ) -> list[EvidenceTurn]:
        """Like find_message for a Turn id; both Turn ends must lie inside the Episode. Of
        several such Episodes in one (space, conversation) the lowest id is used."""

    @abstractmethod
    def list_conversation_messages(
        self,
        conversation_key: str,
        space_ids: list[str] | None,
        limit: int | None,
    ) -> list[ConversationMessage]:
        """The newest `limit` (None: all) user / assistant / tool messages of the
        conversation covered by a visible Episode, each once, returned oldest first (by
        message_seq). Whether the given spaces exist is the caller's check (a missing one adds
        nothing). AmbiguousConversationError if the conversation is visible in more than one
        project."""

    # ---------- lifecycle ----------
    def close(self) -> None:  # noqa: B027 - optional hook
        """Release connections and other resources."""
