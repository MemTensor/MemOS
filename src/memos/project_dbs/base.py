"""Abstract storage interface for project memory.

Ownership is checked by the outer layer (Playground): storage reads and writes by space_id,
topic id or entry id directly; only create_space takes project_id.

Times: a topic carries conversation times (first_chat_time / last_chat_time, the chat_time of
its messages, given by the organizer) and modification times (create_time / update_time,
written by storage from the database clock on every write to the topic row). Entries carry
chat_time plus their own create_time / update_time.

Filter parameters mean the same everywhere:
  filters  list[TopicFilter]; groups are ORed, conditions inside a group ANDed; None or []
           means no filter. Only create_time and update_time exist this phase, and they
           compare modification times.
  domains  domain names; None means no filter.
messages, episodes, turns and add_jobs are written by the Add plugin's storage, not here;
the retrieval reads below only read them.

Retrieval reads of messages, Episodes and Turns share one scope: space_ids (None: any space;
[]: none), domains (None or []: any; else the domain of the Episode's topic, so unfiled
Episodes drop out) and only Episodes created after their space's clear_time. A message or
Turn is visible only through such an Episode (a Turn needs both ends inside it). Scores are
raw: ts_rank_cd for full text, 1 - cosine distance for vectors; thresholds are the caller's.
"""

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Literal

from memos.project_dbs.exceptions import DomainNotFoundError, DomainRenameConflictError
from memos.project_dbs.item import (
    AnyEntry,
    ConversationMessage,
    Decision,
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


def check_domain_updates(names: dict[str, str], updates: list[DomainUpdate]) -> None:
    """The update_domains rules on the space's current domains (domain_id -> name), item by
    item in order; the first violation is raised. A new name (new_domain not None) must be
    non-empty, must not be the current name of another domain (even one renamed in the same
    batch) and must not repeat the new name of an earlier item. Checking against current names
    keeps the result independent of the order of the batch and lets one statement apply it."""
    taken: set[str] = set()
    for item in updates:
        old = names.get(item.domain_id)
        if old is None:
            raise DomainNotFoundError(f"Domain not found: {item.domain_id}", item.domain_id)
        new = item.new_domain
        if new is None:
            continue
        if (
            not new
            or new in taken
            or any(name == new and i != item.domain_id for i, name in names.items())
        ):
            raise DomainRenameConflictError(f"Domain rename conflict: {old} -> {new}", old, new)
        taken.add(new)


class BaseProjectDB(ABC):
    # ---------- spaces ----------
    @abstractmethod
    def create_space(
        self,
        project_id: str,
        space_name: str,
        instructions: str | None = None,
        domains: list[Domain] | None = None,
    ) -> Space:
        """Create the space and its initial domains in one transaction."""

    @abstractmethod
    def assert_spaces(self, space_ids: list[str], domains: list[str] | None = None) -> list[Space]:
        """Check that every space exists (SpaceNotFoundError) and has every given domain
        registered (DomainNotFoundError). Returns the spaces in the given order, duplicates
        dropped, [] for []. Ownership is the caller's check: each Space carries project_id."""

    @abstractmethod
    def update_space(
        self, space_id: str, space_name: str | None = None, instructions: str | None = None
    ) -> Space:
        """Omitted fields are kept; an empty instructions string clears it. update_time is
        bumped even when neither field is given. SpaceNotFoundError if the space is missing."""

    @abstractmethod
    def delete_space(self, space_id: str) -> bool:
        """Delete the space; domains, topics, entries and Episodes cascade. Idempotent:
        returns True if a space was deleted, False if there was none."""

    # ---------- domains ----------
    # create_domains, update_domains and delete_domains lock the space row and bump its
    # update_time (the domains are part of the space), also when the batch changes nothing;
    # a rejected batch leaves both untouched. A missing space is SpaceNotFoundError.
    @abstractmethod
    def create_domains(self, space_id: str, domains: list[Domain]) -> list[Domain]:
        """Register in batch; existing names are skipped and keep their values. Returns only
        the newly registered domains. DomainLimitExceededError if the space would exceed the cap."""

    @abstractmethod
    def update_domains(self, space_id: str, updates: list[DomainUpdate]) -> list[Domain]:
        """Locate each item by domain_id within the space and validate the batch in order
        against the current domains (check_domain_updates): DomainNotFoundError (unknown id or
        an id of another space, carrying domain_id) / DomainRenameConflictError (carrying old
        and new) reject the whole batch. Then apply it at once (new_domain None keeps the name,
        description None keeps it, "" clears it) and return the updated rows in the order of
        updates. Topics refer to domains by id, so renames need no topic writes."""

    @abstractmethod
    def delete_domains(self, space_id: str, domain_ids: list[str]) -> list[Domain]:
        """Delete by domain_id within the space. Unknown ids and ids of another space are
        ignored; returns the deleted rows. DomainInUseError rejects the whole batch if any
        domain is used by a topic; its names are the referenced domains of the batch in list
        order (create_time, then name)."""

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
        size: int = 10,
        preview_size: int = 5,
    ) -> Page[Topic]:
        """get/memory by space_id. Topics by update_time (modification) newest first, then
        id. Each topic carries at most preview_size ACTIVE entries per type, without
        history/conflicts: the entries of the type with the newest entry update_time (then
        id), returned in that order for every type."""

    @abstractmethod
    def list_entries(
        self,
        topic_id: str,
        entry_type: Literal["decision", "experience", "timeline"],
        filters: list[TopicFilter] | None = None,
        page: int = 1,
        size: int = 10,
    ) -> Page[AnyEntry]:
        """get/memory by topic_id. ACTIVE entries of one type by entry update_time newest
        first, then id (timeline too), paginated; decisions carry their full history and
        conflicts. Filter ranges compare the entry create_time / update_time."""

    @abstractmethod
    def get_topics_detail(self, topic_ids: list[str], with_entries: bool = True) -> list[Topic]:
        """Full topics with all ACTIVE entries (decisions with history/conflicts), for
        organizing and retrieval, in the given order. Unknown ids are skipped.
        with_entries=False returns the topic headers only."""

    @abstractmethod
    def get_entry(self, entry_id: str) -> AnyEntry | None:
        """get/memory/{id}: one entry with topic_id and space_id; a decision child-row id
        returns its decision. None when the id does not exist."""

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
    ) -> Decision:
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
    def clear_space(self, space_id: str) -> int:
        """Delete topics and entries and record clear_time; keep space and domains.
        Returns the number of deleted topics."""

    # ---------- search ----------
    @abstractmethod
    def search_topics_by_embedding(
        self,
        space_ids: list[str],
        query_vec: list[float],
        domains: list[str] | None = None,
        filters: list[TopicFilter] | None = None,
        top_k: int = 20,
    ) -> list[SearchHit]:
        """Recall topic headers by cosine similarity within the supplied filters."""

    @abstractmethod
    def search_topics_by_fulltext(
        self,
        space_ids: list[str],
        query_text: str,
        domains: list[str] | None = None,
        filters: list[TopicFilter] | None = None,
        top_k: int = 20,
    ) -> list[SearchHit]:
        """Recall topic headers matching any query term, best match first."""

    @abstractmethod
    def search_entries_by_embedding(
        self,
        space_ids: list[str],
        query_vec: list[float],
        domains: list[str] | None = None,
        filters: list[TopicFilter] | None = None,
        top_k: int = 20,
        per_topic: int = 6,
        topic_ids: list[str] | None = None,
    ) -> list[EntryHit]:
        """Recall entries; decision child rows count for their decision (best score kept);
        retired experiences are skipped. filters apply to the topic modification times.

        topic_ids None: across the spaces, not limited to recalled topics; score is
        1 - cosine distance; returns the entries of the top_k best topics, at most per_topic
        each, best first.
        topic_ids given ([] gives []): only inside those topics (still within space_ids,
        domains and filters); top_k is not used. This is the entry stage of retrieval: per
        topic the per_topic best entries (score, then entry id), all of them ordered by
        score (raw: 1 - cosine distance, no threshold), then entry id, then space id. Ties
        on score are not ordered by the current conversation; callers that need it re-sort
        stably."""

    @abstractmethod
    def search_entries_by_fulltext(
        self,
        space_ids: list[str],
        query_text: str,
        domains: list[str] | None = None,
        filters: list[TopicFilter] | None = None,
        top_k: int = 20,
        per_topic: int = 6,
        topic_ids: list[str] | None = None,
    ) -> list[EntryHit]:
        """Same as search_entries_by_embedding, matching any query term. Scores: ts_rank
        without topic_ids; ts_rank_cd with topic_ids (as the retrieval entry stage)."""

    # ---------- retrieval reads: Episodes, messages, Turns (see the module docstring) ----------
    @abstractmethod
    def search_episodes_by_fulltext(
        self,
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
        domains: list[str] | None = None,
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
        domains: list[str] | None = None,
    ) -> list[EvidenceMessage]:
        """Like find_episode for a non-system message id (message ids are per conversation),
        each through its lowest-id visible Episode in that (space, conversation)."""

    @abstractmethod
    def find_turn(
        self,
        memory_id: str,
        space_ids: list[str] | None,
        conversation_key: str | None = None,
        domains: list[str] | None = None,
    ) -> list[EvidenceTurn]:
        """Like find_message for a Turn id; both Turn ends must lie inside the Episode."""

    @abstractmethod
    def list_conversation_messages(
        self,
        conversation_key: str,
        space_ids: list[str] | None,
        limit: int | None,
        domains: list[str] | None = None,
    ) -> list[ConversationMessage]:
        """The newest `limit` (None: all) user / assistant / tool messages of the
        conversation covered by a visible Episode, each once, returned oldest first (by
        msg_seq). SpaceNotFoundError if a given space does not exist;
        AmbiguousConversationError if the conversation is visible in more than one project."""

    # ---------- lifecycle ----------
    def close(self) -> None:  # noqa: B027 - optional hook
        """Release connections and other resources."""
