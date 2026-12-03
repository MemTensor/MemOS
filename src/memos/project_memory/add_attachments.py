"""Parse the image and file attachments of accepted messages (Add 05).

Acceptance registers every image or file part of a message in `messages.attachments`; http(s)
and data:image;base64 images and file URLs wait there as `pending`. They are parsed:

- in the background right after the acceptance transaction commits (`submit`, a small thread
  pool; best effort), and
- at the start of S2 (`ensure_attachments`) for any still pending, so extraction sees them.

Images reuse the original MemOS `ImageParser` (its sendable-URL rule and the vision call with
IMAGE_ANALYSIS_PROMPT and the message's surrounding text); files reuse `FileContentParser`
(`_handle_url`: a 30 s download, Markdown as is, other types through markitdown). Both are
injectable callables, so tests and deployments can swap them.

Each attempt is claimed and written back conditionally on the array element: a claim moves a
pending element whose last attempt failed or went stale to the next attempt; the result is
written only while the element is still pending at that attempt, so a parser that lost its
claim cannot overwrite a newer one. A failure leaves the element pending with its error until
the third attempt, which marks it failed. Parse results leave the original message text intact.
"""

from __future__ import annotations

import os
import threading
import time

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from memos.context.context import ContextThreadPoolExecutor
from memos.exceptions import MemOSError
from memos.log import get_logger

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
_PENDING = '[{"status": "pending"}]'
_IMAGE_ERROR_BACKGROUND = "Image processing encountered an error."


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
        on_parsed: Callable[[str, str, str], None] | None = None,
        threads: int = 2,
        claim_seconds: int = CLAIM_SECONDS,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.store = store
        self.image = image
        self.file = file
        # Called once per message with (project_id, conversation_key, message_id) after
        # parses of it were written, e.g. to chunk the new text.
        self.on_parsed = on_parsed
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
                f"""SELECT project_id, conversation_key, message_id, content, attachments
                    FROM messages WHERE project_id = %s AND conversation_key = %s
                      AND message_id = ANY(%s::text[]) AND attachments @> '{_PENDING}'
                    ORDER BY message_seq""",
                (project_id, conversation_key, list(message_ids)),
            )
            rows = cursor.fetchall()
        return sum(self._parse_row(row, retry=retry)[0] for row in rows)

    def ensure_episode(self, episode_id: str) -> int:
        """Parse what an Episode's messages still wait for; wait for attempts in flight
        elsewhere (at most one claim period). Returns how many this call parsed."""
        deadline = time.monotonic() + self.claim_seconds
        parsed = 0
        while True:
            with self.store.transaction(readonly=True) as cursor:
                cursor.execute(
                    f"""SELECT m.project_id, m.conversation_key, m.message_id, m.content,
                               m.attachments
                        FROM episodes e JOIN add_jobs j ON j.episode_id = e.id
                          JOIN messages m ON m.project_id = j.project_id
                           AND m.conversation_key = e.conversation_key
                           AND m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end
                        WHERE e.id = %s AND m.attachments @> '{_PENDING}'
                        ORDER BY m.message_seq""",
                    (episode_id,),
                )
                rows = cursor.fetchall()
            in_flight = 0
            for row in rows:
                done, busy = self._parse_row(row, retry=True)
                parsed += done
                in_flight += busy
            if not in_flight or time.monotonic() >= deadline:
                return parsed
            time.sleep(_WAIT_STEP)

    def _parse_row(self, row: dict[str, Any], *, retry: bool) -> tuple[int, int]:
        """(parsed, still in flight elsewhere) for one message's pending attachments."""
        key = (row["project_id"], row["conversation_key"], row["message_id"])
        context = (row["content"] or "")[:CONTEXT_CHARS]
        parsed = busy = 0
        for position, item in enumerate(row["attachments"] or []):
            if item.get("status") != "pending":
                continue
            attempt = int(item.get("attempt") or 0)
            while (claimed := self.claim(*key, position, attempt=attempt)) is not None:
                if claimed > MAX_ATTEMPTS:  # the last parser died before writing its result
                    self.finish(
                        *key,
                        position,
                        attempt=claimed,
                        fields={"status": "failed", "error": "parse attempts exhausted"},
                    )
                    break
                result = self._attempt(key, position, claimed, item, context)
                if result is not None or not retry:
                    parsed += int(bool(result))
                    break
                attempt = claimed
            else:
                busy += 1
        if parsed and self.on_parsed is not None:
            try:
                self.on_parsed(*key)
            except Exception as exc:
                logger.warning("Project attachment follow-up failed (%s)", type(exc).__name__)
        return parsed, busy

    def _attempt(
        self, key: tuple[str, str, str], position: int, attempt: int, item: dict, context: str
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
            saved = self.finish(
                *key, position, attempt=attempt, fields={"status": status, "error": error}
            )
            return None if saved and status == "pending" else False
        fields = {"status": "done", "text": text, "locations": locations, "error": None}
        return self.finish(*key, position, attempt=attempt, fields=fields)

    # ---------- conditional write-back ----------
    def claim(
        self,
        project_id: str,
        conversation_key: str,
        message_id: str,
        position: int,
        *,
        attempt: int,
    ) -> int | None:
        """Take the next attempt of a pending element; None while another attempt is in
        flight (claimed less than claim_seconds ago and not failed) or the element moved on."""
        now = self.clock()
        stale = now - timedelta(seconds=self.claim_seconds)
        with self.store.transaction() as cursor:
            cursor.execute(
                """UPDATE messages SET attachments = jsonb_set(attachments, ARRAY[%(pos)s::text],
                          (attachments->%(pos)s) || jsonb_build_object(
                              'attempt', %(next)s, 'error', NULL, 'update_time', %(now)s::text))
                   WHERE project_id = %(p)s AND conversation_key = %(c)s AND message_id = %(m)s
                     AND attachments->%(pos)s->>'status' = 'pending'
                     AND COALESCE((attachments->%(pos)s->>'attempt')::int, 0) = %(attempt)s
                     AND (attachments->%(pos)s->>'error' IS NOT NULL
                          OR attachments->%(pos)s->>'update_time' IS NULL
                          OR (attachments->%(pos)s->>'update_time')::timestamptz <= %(stale)s)""",
                {
                    "pos": position,
                    "next": attempt + 1,
                    "now": now.isoformat(),
                    "p": project_id,
                    "c": conversation_key,
                    "m": message_id,
                    "attempt": attempt,
                    "stale": stale,
                },
            )
            return attempt + 1 if cursor.rowcount == 1 else None

    def finish(
        self,
        project_id: str,
        conversation_key: str,
        message_id: str,
        position: int,
        *,
        attempt: int,
        fields: dict[str, Any],
    ) -> bool:
        """Write an attempt's result while the element is still pending at that attempt."""
        values = {**fields, "update_time": self.clock().isoformat()}
        with self.store.transaction() as cursor:
            cursor.execute(
                """UPDATE messages SET attachments = jsonb_set(attachments, ARRAY[%(pos)s::text],
                          (attachments->%(pos)s) || %(values)s::jsonb)
                   WHERE project_id = %(p)s AND conversation_key = %(c)s AND message_id = %(m)s
                     AND attachments->%(pos)s->>'status' = 'pending'
                     AND (attachments->%(pos)s->>'attempt')::int = %(attempt)s""",
                {
                    "pos": position,
                    "values": json_value(values),
                    "p": project_id,
                    "c": conversation_key,
                    "m": message_id,
                    "attempt": attempt,
                },
            )
            return cursor.rowcount == 1


def ensure_attachments(parser: AttachmentParser | None, episode_id: str) -> None:
    """S2: parse what the Episode's messages still wait for before extraction reads them.
    Best effort: extraction goes on with whatever is parsed."""
    if parser is None:
        return
    try:
        parser.ensure_episode(episode_id)
    except Exception as exc:
        logger.warning("Project attachments of an Episode stay pending (%s)", type(exc).__name__)
