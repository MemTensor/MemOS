"""Row vectors and turn vectors of the messages rows.

Acceptance writes the rows without vectors; this module fills them in, and never fails the Add:

- `write`: the fast path, after the acceptance transaction commits and before the `task_id` is
  returned. It embeds the request's rows in one batch (one call per row when the batch fails; a
  row whose vector still fails stays `failed` for the background), then the turn vector of every
  turn the request wrote, and writes it to all rows of that turn. A turn never crosses a request,
  so all of its rows exist by then.
- `backfill`: the queue timer. It retries rows and turns that are `pending` or failed fewer than
  three times. Turns whose rows came from an attachment parse copy the turn's existing vector
  instead (`add_rows.attachment_text_rows`), so they are not re-embedded here.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from memos.log import get_logger

from .add_turns import turn_embed_text


if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from memos.project_dbs.base import BaseProjectDB
    from memos.project_dbs.item import Message

    from .add_store import PostgresAddStore


logger = get_logger(__name__)
MAX_ATTEMPTS = 3


class SourceVectors:
    def __init__(
        self,
        store: PostgresAddStore,
        db: BaseProjectDB,
        embedder: Callable[[list[str]], list[list[float]]] | None,
        mode: str | None = None,
    ) -> None:
        self.store = store
        self.db = db
        self.embedder = embedder
        # PROJECT_MEMORY_TURN_EMBED_MODE: skeleton (default) or summary, which falls back.
        self.mode = mode

    # ---------- fast path ----------
    def write(self, rows: Sequence[Message]) -> None:
        """Embed the request's rows and the vectors of the turns it closed."""
        vectors = [row for row in rows if row.embed_status == "pending"]
        self._write_rows(vectors)
        turns = sorted({(row.project_id, row.conversation_key, row.turn_seq) for row in rows})
        self._write_turns(turns)

    def _write_rows(self, rows: Sequence[Message]) -> int:
        if self.embedder is None or not rows:
            return 0
        results = self._vectors([_row_text(row) for row in rows])
        self.db.set_message_vectors(None, dict(zip([row.id for row in rows], results, strict=True)))
        return sum(vector is not None for vector in results)

    def _write_turns(self, turns: Sequence[tuple[str, str, int]]) -> int:
        if self.embedder is None or not turns:
            return 0
        texts = []
        for project_id, conversation_key, turn_seq in turns:
            messages = self.db.list_turn_messages(project_id, conversation_key, turn_seq)
            texts.append(turn_embed_text([m.model_dump() for m in messages], self.mode))
        results = self._vectors(texts)
        self.db.set_turn_vectors(None, dict(zip(turns, results, strict=True)), MAX_ATTEMPTS)
        return sum(vector is not None for vector in results)

    # ---------- background ----------
    def backfill(self, limit: int = 100) -> int:
        """Embed rows and turns still waiting for a vector; returns how many got one."""
        if self.embedder is None:
            return 0
        done = self._write_rows(self.db.list_pending_message_vectors(limit, MAX_ATTEMPTS))
        done += self._write_turns(self.db.list_pending_turns(limit, MAX_ATTEMPTS))
        return done

    def _vectors(self, texts: list[str]) -> list[list[float] | None]:
        """One batch, else one call per text; None where the vector failed."""
        from .add_index import _vectors
        from .add_layout import vector_values

        dim = self.store.dim
        try:
            vectors = _vectors(self.embedder, texts, dim)
            return [vector_values(vector) for vector in vectors]
        except Exception as exc:
            logger.warning(
                "[EMBED_FALLBACK] row batch of %d failed (%s)", len(texts), type(exc).__name__
            )
        out: list[list[float] | None] = []
        for text in texts:
            try:
                out.append(vector_values(_vectors(self.embedder, [text], dim)[0]))
            except Exception as exc:
                logger.warning("Project row vector failed (%s)", type(exc).__name__)
                out.append(None)
        return out


def _row_text(row: Message) -> str:
    """The text a row's vector is made from: its prefix and content."""
    from .add_chunks import EMBED_CHARS

    text = f"{row.prefix}\n{row.content}" if row.prefix else row.content
    return text[:EMBED_CHARS]
