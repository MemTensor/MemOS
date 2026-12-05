"""Parse the image and file attachments of accepted messages (Add 05).

Acceptance registers every image or file part of a message as a placeholder `messages` row
(`/attachments/<i>/text`, content '', an attachment JSON `pending`). http(s) and
data:image;base64 images and file URLs wait there until parsed:

- in the background right after the acceptance transaction commits (`submit`, a small thread
  pool; best effort), and
- at the start of S2 (`ensure_attachments`) for any still pending, so extraction sees them.

Images reuse the original MemOS `ImageParser` (its sendable-URL rule and the vision call with
IMAGE_ANALYSIS_PROMPT and the message's surrounding text); files reuse `FileContentParser`
(`_handle_url`: a 30 s download, Markdown as is, other types through markitdown). Both are
injectable callables, so tests and deployments can swap them.

Each attempt is claimed and written back conditionally on the row: a claim moves a pending
attachment whose last attempt failed or went stale to the next attempt; the result is written
only while the row is still pending at that attempt, so a parser that lost its claim cannot
overwrite a newer one. A failure leaves the row pending with its error until the third attempt,
which marks it failed. A parsed text replaces the placeholder row and its following chunks are
inserted, copying the turn vector of the placeholder.
"""

from __future__ import annotations

import json
import os
import threading
import time

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from memos.context.context import ContextThreadPoolExecutor
from memos.exceptions import MemOSError
from memos.log import get_logger
from memos.project_dbs.item import Message

from .add_rows import attachment_text_rows
from .add_store import json_value


if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from .add_store import PostgresAddStore

    # (url, the message's text) -> description, or (description, locations)
    ImageParse = Callable[[str, str], "str | tuple[str, list[dict[str, Any]]]"]
    # (url, filename) -> Markdown, or (Markdown, locations)
    FileParse = Callable[[str, "str | None"], "str | tuple[str, list[dict[str, Any]]]"]


logger = get_logger(__name__)

MAX_ATTEMPTS = 3
CLAIM_SECONDS = 120  # an attempt older than this is taken over
CONTEXT_CHARS = 2000  # surrounding text handed to the vision model
_WAIT_STEP = 0.5
_IMAGE_ERROR_BACKGROUND = "Image processing encountered an error."


ROW_COLUMNS = """id, project_id, conversation_key, message_id, message_seq, turn_seq, chunk_seq,
    role, agent_id, tool_name, tool_call_id, chunk_kind, prefix, source_path, source_start,
    source_end, content, token_count, attachment, chat_time, accept_time, task_id"""


def as_message(row: dict[str, Any]) -> Message:
    """One messages row as the model reads it."""
    return Message.model_validate(row)


class AttachmentParseError(MemOSError):
    """An attachment could not be parsed this time; the attempt counts."""


class _NoEmbedding:
    """The reused parsers build memory items with a vector; attachments need only the text."""

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[] for _ in texts]


def vision_image_parser(llm: Any) -> ImageParse:
    """Describe an image with `ImageParser.parse_fine` and the given vision LLM."""

    def parse(url: str, context: str) -> str:
        from memos.mem_reader.read_multi_modal.image_parser import (
            ImageParser,
            is_sendable_image_url,
        )

        if llm is None:
            raise AttachmentParseError("No vision model is configured")
        if not is_sendable_image_url(url):
            raise AttachmentParseError("The image address cannot be sent to a vision model")
        parser = ImageParser(_NoEmbedding(), llm)
        items = parser.parse_fine(
            {"type": "image_url", "image_url": {"url": url, "detail": "auto"}},
            {},
            context_items=[SimpleNamespace(memory=context)] if context.strip() else None,
        )
        if not items or any(item.metadata.background == _IMAGE_ERROR_BACKGROUND for item in items):
            raise AttachmentParseError("The vision model returned no description")
        summary = items[0].metadata.background or ""
        lines = [summary] if summary else []
        lines += [item.memory for item in items if item.memory and item.memory != summary]
        return "\n".join(lines)

    return parse


def markdown_file_parser() -> FileParse:
    """Download a file and convert it to Markdown with `FileContentParser` (markitdown)."""

    def parse(url: str, filename: str | None) -> str:
        from memos.mem_reader.read_multi_modal.file_content_parser import FileContentParser
        from memos.mem_reader.read_multi_modal.utils import get_parser

        reader = FileContentParser(_NoEmbedding(), None, image_parser=SimpleNamespace())
        text, temp_path, _ = reader._handle_url(url, filename or "")
        try:
            if temp_path:
                document = reader.parser or get_parser()
                if document is None:
                    raise AttachmentParseError("No document parser (markitdown) is installed")
                text = document.parse(temp_path)
        except AttachmentParseError:
            raise
        except Exception as exc:
            raise AttachmentParseError(f"File parsing failed ({type(exc).__name__})") from exc
        finally:
            if temp_path and os.path.exists(temp_path):
                os.unlink(temp_path)
        if not text or text.startswith("[File URL download failed"):
            raise AttachmentParseError("The file could not be downloaded")
        return text

    return parse


def _result(value: str | tuple[str, list[dict[str, Any]]]) -> tuple[str, list[dict[str, Any]]]:
    text, locations = value if isinstance(value, tuple) else (value, [])
    if not isinstance(text, str) or not text.strip():
        raise AttachmentParseError("The parser returned no text")
    return text, list(locations or [])


class AttachmentParser:
    """Parse the pending attachments of messages, claimed one attempt at a time."""

    def __init__(
        self,
        store: PostgresAddStore,
        *,
        image: ImageParse | None,
        file: FileParse | None,
        threads: int = 2,
        claim_seconds: int = CLAIM_SECONDS,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.store = store
        self.image = image
        self.file = file
        self.claim_seconds = claim_seconds
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._threads = threads
        self._pool: ContextThreadPoolExecutor | None = None
        self._guard = threading.Lock()

    # ---------- background ----------
    def submit(self, project_id: str, conversation_key: str, message_ids: Sequence[str]) -> None:
        """Parse in the background; failures are logged and left to the next attempt."""
        if not message_ids:
            return
        with self._guard:
            if self._pool is None:
                self._pool = ContextThreadPoolExecutor(
                    max_workers=self._threads, thread_name_prefix="project-add-attachments"
                )
            self._pool.submit(self._parse_quietly, project_id, conversation_key, list(message_ids))

    def _parse_quietly(self, project_id: str, conversation_key: str, ids: list[str]) -> None:
        try:
            self.parse_messages(project_id, conversation_key, ids, retry=True)
        except Exception as exc:
            logger.warning("Project attachment parsing will retry later (%s)", type(exc).__name__)

    def close(self, *, wait: bool = False) -> None:
        """Stop the background pool; unparsed attachments wait for S2 (or the next submit)."""
        with self._guard:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=wait, cancel_futures=not wait)

    # ---------- parsing ----------
    def parse_messages(
        self,
        project_id: str,
        conversation_key: str,
        message_ids: Sequence[str],
        *,
        retry: bool = False,
    ) -> int:
        """Parse the claimable pending attachments of these messages; returns how many."""
        with self.store.transaction(readonly=True) as cursor:
            cursor.execute(
                f"""SELECT {ROW_COLUMNS} FROM messages
                    WHERE project_id = %s AND conversation_key = %s
                      AND message_id = ANY(%s::text[]) AND attachment->>'status' = 'pending'
                    ORDER BY message_seq, chunk_seq""",
                (project_id, conversation_key, list(message_ids)),
            )
            rows = cursor.fetchall()
        return sum(self._parse_row(as_message(row), retry=retry)[0] for row in rows)

    def ensure_episode(self, episode_id: str) -> int:
        """Parse what an Episode's messages still wait for; wait for attempts in flight
        elsewhere (at most one claim period). Returns how many this call parsed."""
        deadline = time.monotonic() + self.claim_seconds
        parsed = 0
        while True:
            with self.store.transaction(readonly=True) as cursor:
                cursor.execute(
                    f"""SELECT {", ".join(f"m.{name.strip()}" for name in ROW_COLUMNS.split(","))}
                        FROM episodes e JOIN spaces s ON s.id = e.space_id
                          JOIN messages m ON m.project_id = s.project_id
                           AND m.conversation_key = e.conversation_key
                           AND m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end
                        WHERE e.id = %s AND m.attachment->>'status' = 'pending'
                        ORDER BY m.message_seq, m.chunk_seq""",
                    (episode_id,),
                )
                rows = cursor.fetchall()
            in_flight = 0
            for row in rows:
                done, busy = self._parse_row(as_message(row), retry=True)
                parsed += done
                in_flight += busy
            if not in_flight or time.monotonic() >= deadline:
                return parsed
            time.sleep(_WAIT_STEP)

    def pending_count(self, episode_id: str) -> int:
        """How many of an Episode's attachments are still pending (not done or failed)."""
        with self.store.transaction(readonly=True) as cursor:
            cursor.execute(
                """SELECT count(*) AS pending
                   FROM episodes e JOIN spaces s ON s.id = e.space_id
                     JOIN messages m ON m.project_id = s.project_id
                      AND m.conversation_key = e.conversation_key
                      AND m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end
                   WHERE e.id = %s AND m.attachment->>'status' = 'pending'""",
                (episode_id,),
            )
            return int(cursor.fetchone()["pending"])

    def _surrounding(self, row: Message) -> str:
        """The message's own text (its /content rows), handed to the vision model."""
        with self.store.transaction(readonly=True) as cursor:
            cursor.execute(
                """SELECT content FROM messages
                   WHERE project_id = %s AND conversation_key = %s AND message_seq = %s
                     AND source_path = '/content' ORDER BY chunk_seq""",
                (row.project_id, row.conversation_key, row.message_seq),
            )
            return "\n".join(found["content"] for found in cursor.fetchall())[:CONTEXT_CHARS]

    def _parse_row(self, row: Message, *, retry: bool) -> tuple[int, int]:
        """(parsed, still in flight elsewhere) for one attachment placeholder row."""
        context = self._surrounding(row)
        item = row.attachment.model_dump(mode="json") if row.attachment else {}
        attempt = int(item.get("attempt") or 0)
        parsed = busy = 0
        while (claimed := self.claim(row.id, attempt=attempt)) is not None:
            if claimed > MAX_ATTEMPTS:  # the last parser died before writing its result
                self.finish(
                    row.id, attempt=claimed, fields={"status": "failed", "error": "exhausted"}
                )
                break
            result = self._attempt(row, claimed, item, context)
            if result is not None or not retry:
                parsed += int(bool(result))
                break
            attempt = claimed
        else:
            busy += 1
        return parsed, busy

    def _attempt(
        self, row: Message, attempt: int, item: dict[str, Any], context: str
    ) -> bool | None:
        """Return None when this attempt wrote a retryable failure."""
        try:
            if item.get("type") == "image":
                if self.image is None:
                    raise AttachmentParseError("No image parser is configured")
                text, locations = _result(self.image(item["url"], context))
            else:
                if self.file is None:
                    raise AttachmentParseError("No file parser is configured")
                text, locations = _result(self.file(item["url"], item.get("filename")))
        except Exception as exc:
            error = str(exc) if isinstance(exc, AttachmentParseError) else type(exc).__name__
            status = "failed" if attempt >= MAX_ATTEMPTS else "pending"
            logger.warning(
                "Project attachment parse attempt %s failed (%s)", attempt, type(exc).__name__
            )
            saved = self.finish(row.id, attempt=attempt, fields={"status": status, "error": error})
            return None if saved and status == "pending" else False
        fields = {"status": "done", "text": text, "locations": locations, "error": None}
        return self.finish(row.id, attempt=attempt, fields=fields, text=text, locations=locations)

    # ---------- conditional write-back ----------
    def claim(self, row_id: str, *, attempt: int) -> int | None:
        """Take the next attempt of a pending attachment row; None while another attempt is in
        flight (claimed less than claim_seconds ago and not failed) or the row moved on."""
        now = self.clock()
        stale = now - timedelta(seconds=self.claim_seconds)
        with self.store.transaction() as cursor:
            cursor.execute(
                """UPDATE messages SET attachment = attachment || jsonb_build_object(
                              'attempt', %(next)s, 'error', NULL, 'update_time', %(now)s::text)
                   WHERE id = %(id)s AND attachment->>'status' = 'pending'
                     AND COALESCE((attachment->>'attempt')::int, 0) = %(attempt)s
                     AND (attachment->>'error' IS NOT NULL
                          OR attachment->>'update_time' IS NULL
                          OR (attachment->>'update_time')::timestamptz <= %(stale)s)""",
                {
                    "next": attempt + 1,
                    "now": now.isoformat(),
                    "id": row_id,
                    "attempt": attempt,
                    "stale": stale,
                },
            )
            return attempt + 1 if cursor.rowcount == 1 else None

    def finish(
        self,
        row_id: str,
        *,
        attempt: int,
        fields: dict[str, Any],
        text: str | None = None,
        locations: Sequence[dict[str, Any]] = (),
    ) -> bool:
        """Write an attempt's result while the row is still pending at that attempt. A parsed
        text replaces the placeholder row and appends its further chunks in the same
        transaction, copying the turn vector of the placeholder."""
        from memos.project_dbs.postgres import insert_message_rows

        values = {**fields, "update_time": self.clock().isoformat()}
        with self.store.transaction() as cursor:
            cursor.execute(
                """UPDATE messages SET attachment = attachment || %(values)s::jsonb
                   WHERE id = %(id)s AND attachment->>'status' = 'pending'
                     AND (attachment->>'attempt')::int = %(attempt)s
                   RETURNING """
                + ROW_COLUMNS,
                {"id": row_id, "values": json_value(values), "attempt": attempt},
            )
            row = cursor.fetchone()
            if row is None:
                return False
            if text is not None:
                self._write_text(cursor, row, text, locations, insert_message_rows)
            return True

    def _write_text(
        self,
        cursor: Any,
        row: dict[str, Any],
        text: str,
        locations: Sequence[dict[str, Any]],
        insert: Any,
    ) -> None:
        """Replace a placeholder row with the rows of its parsed text, further chunks appended."""
        from .add_chunks import ChunkSettings

        placeholder = as_message(row)
        rows = attachment_text_rows(
            placeholder, text, locations, settings=ChunkSettings.from_limits()
        )
        if not rows:
            return
        first = rows[0]
        key = (first.project_id, first.conversation_key)
        lock = json.dumps([self.store.schema_name, "conversation", key[1]])
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock,))
        cursor.execute(
            """UPDATE messages SET chunk_kind = %s, prefix = %s, source_path = %s,
                      source_start = %s, source_end = %s, content = %s, token_count = %s,
                      attachment = %s, embed_status = %s, embed_attempt = 0,
                      update_time = clock_timestamp()
               WHERE id = %s""",
            (
                first.chunk_kind,
                first.prefix,
                first.source_path,
                first.source_start,
                first.source_end,
                first.content,
                first.token_count,
                json_value(first.attachment.model_dump(mode="json")),
                first.embed_status,
                first.id,
            ),
        )
        inserted = insert(cursor, rows[1:])
        if not inserted:
            return
        # The parse text is not part of the turn vector: copy the turn's existing vector.
        cursor.execute(
            """UPDATE messages m SET turn_embedding = p.turn_embedding,
                      turn_embed_status = p.turn_embed_status,
                      turn_embed_attempt = p.turn_embed_attempt
               FROM messages p
               WHERE p.id = %s AND m.id = ANY(%s::text[])""",
            (first.id, [r.id for r in inserted]),
        )


def ensure_attachments(parser: AttachmentParser | None, episode_id: str) -> int:
    """S2: parse what the Episode's messages still wait for before extraction reads them.

    Returns how many stay pending afterwards (0 without a parser): S2 re-delivers the job
    instead of extracting without them, until every attachment is done or failed."""
    if parser is None:
        return 0
    try:
        parser.ensure_episode(episode_id)
        return parser.pending_count(episode_id)
    except Exception as exc:
        # Best effort: a parser or store that cannot answer never blocks the stage.
        logger.warning("Project attachments of an Episode stay pending (%s)", type(exc).__name__)
        return 0
