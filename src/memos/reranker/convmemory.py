# memos/reranker/convmemory.py
from __future__ import annotations

import math
import re
import threading

from collections import OrderedDict
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import numpy as np

from memos.log import get_logger
from memos.utils import timed_with_status

from .base import BaseReranker


if TYPE_CHECKING:
    from memos.memories.textual.item import TextualMemoryItem


logger = get_logger(__name__)

DEFAULT_MODEL = "Purdy0228/ConvMemory-LoCoMo-MPNet"

# Strip a leading "[...]" tag, as the HTTP rerankers do.
_TAG1 = re.compile(r"^\s*\[[^\]]*\]\s*")


def _get(item: Any, key: str) -> Any:
    return item.get(key) if isinstance(item, dict) else getattr(item, key, None)


def _written_at(item: Any) -> datetime | None:
    value = _get(_get(item, "metadata") or {}, "created_at")
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _to_unit_scores(logits: list[float]) -> list[float]:
    """Map logits to (0, 1] without changing the ranking they arrive in."""
    scores = []
    ceiling = math.inf
    for logit in logits:
        ceiling = min(ceiling, logit)
        scores.append(1.0 / (1.0 + math.exp(-max(min(ceiling, 60.0), -60.0))))
    return scores


class ConvMemoryReranker(BaseReranker):
    """
    In-process reranker built for conversational memory.

    ConvMemory (https://github.com/pth2002/ConvMemory) is a 14 MB model that reorders
    the retrieved memories. It needs no reranking service and runs on CPU. Embeddings
    of memory texts are cached, so a memory is encoded once and reused across queries.

    Requires `pip install "convmemory[all]"`.
    """

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        device: str = "cpu",
        cache_size: int = 20000,
        **kwargs,
    ):
        """
        Parameters
        ----------
        model : str
            Hugging Face repo id or local path of a ConvMemory checkpoint.
        device : str
            Torch device for the reranker and its text encoder.
        cache_size : int
            Number of text embeddings kept in memory (about 3 KB each).
        """
        try:
            from convmemory import ConvMemory
        except ImportError as exc:
            raise ImportError(
                "The convmemory reranker backend requires the convmemory package. "
                'Install it with `pip install "convmemory[all]"`.'
            ) from exc

        self.model = ConvMemory.from_pretrained(model, device=device)
        self.cache_size = max(int(cache_size), 0)
        self._embeddings: OrderedDict[str, np.ndarray] = OrderedDict()
        # The searcher reranks several memory types in parallel threads. The lock covers
        # the tokenizer and the cache; scoring keeps no state and runs outside it.
        self._lock = threading.Lock()
        self._warned_missing_time = False

    def _in_write_order(self, candidates: list[tuple[Any, str]]) -> list[tuple[Any, str]]:
        """
        Sort candidates from oldest to newest.

        ConvMemory scores a memory together with its neighbors in the store, so it reads
        candidates in the order they were written. If any timestamp is missing, the
        retrieval order is kept.
        """
        times = [_written_at(item) for item, _ in candidates]
        if any(t is None for t in times):
            if not self._warned_missing_time:
                self._warned_missing_time = True
                logger.warning("ConvMemoryReranker: created_at missing, keeping retrieval order")
            return candidates
        order = sorted(range(len(candidates)), key=times.__getitem__)
        return [candidates[i] for i in order]

    def _embed(self, texts: list[str]) -> np.ndarray:
        found = {text: self._embeddings[text] for text in texts if text in self._embeddings}
        missing = [text for text in dict.fromkeys(texts) if text not in found]
        if missing:
            # Copy each row: a view would keep its whole batch in memory after eviction.
            encoded = self.model.encode(missing)
            found.update((t, np.array(row)) for t, row in zip(missing, encoded, strict=True))
        for text in texts:
            self._embeddings[text] = found[text]
            self._embeddings.move_to_end(text)
        while len(self._embeddings) > self.cache_size:
            self._embeddings.popitem(last=False)
        return np.stack([found[text] for text in texts])

    @timed_with_status(
        log_prefix="model_timed_rerank",
        log_extra_args={"model_name_or_path": "convmemory"},
        fallback=lambda exc, self, query, graph_results, top_k, *a, **kw: [
            (item, 0.0) for item in graph_results[:top_k]
        ],
    )
    def rerank(
        self,
        query: str,
        graph_results: list[TextualMemoryItem] | list[dict[str, Any]],
        top_k: int,
        search_filter: dict | None = None,
        **kwargs,
    ) -> list[tuple[TextualMemoryItem, float]]:
        """Return top_k (item, score) sorted by score desc, with scores in (0, 1]."""
        candidates = []
        for item in graph_results or []:
            memory = _get(item, "memory")
            text = _TAG1.sub("", memory).strip() if isinstance(memory, str) else ""
            if text:
                candidates.append((item, text))
        if not candidates or top_k <= 0:
            return []

        candidates = self._in_write_order(candidates)
        texts = [text for _, text in candidates]
        with self._lock:
            vectors = self._embed([query, *texts])
        ranked = self.model.rerank_embeddings(
            query_embedding=vectors[0],
            memory_embeddings=vectors[1:],
            memory_ids=[str(i) for i in range(len(texts))],
            memory_texts=texts,
            query=query,
            top_k=top_k,
        )

        scores = _to_unit_scores([result.score for result in ranked])
        return [
            (candidates[int(result.memory_id)][0], score)
            for result, score in zip(ranked, scores, strict=True)
        ]
