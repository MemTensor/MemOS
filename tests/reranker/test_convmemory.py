import sys

from types import SimpleNamespace

import numpy as np
import pytest

from memos.configs.reranker import RerankerConfigFactory
from memos.memories.textual.item import TextualMemoryItem, TreeNodeTextualMemoryMetadata
from memos.reranker.convmemory import ConvMemoryReranker
from memos.reranker.factory import RerankerFactory


class FakeConvMemory:
    """Stands in for the optional package: scores a text by the number it ends with."""

    def __init__(self):
        self.encoded = []
        self.seen_texts = []
        self.logits = {}

    def encode(self, texts):
        self.encoded.extend(texts)
        return np.ones((len(texts), 4), dtype=np.float32)

    def rerank_embeddings(self, *, memory_ids, memory_texts, top_k, **kwargs):
        # ConvMemory reads the order of candidate_indices as the dense ranking, so passing
        # the write order there would change its scores.
        assert "candidate_indices" not in kwargs
        self.seen_texts.append(list(memory_texts))
        order = sorted(range(len(memory_texts)), key=lambda i: -int(memory_texts[i].split()[-1]))
        return [
            SimpleNamespace(
                memory_id=memory_ids[i],
                score=self.logits.get(memory_texts[i], float(memory_texts[i].split()[-1])),
            )
            for i in order[:top_k]
        ]


@pytest.fixture
def fake(monkeypatch):
    model = FakeConvMemory()
    calls = []

    def from_pretrained(path, device="cpu"):
        calls.append((path, device))
        return model

    package = SimpleNamespace(ConvMemory=SimpleNamespace(from_pretrained=from_pretrained))
    monkeypatch.setitem(sys.modules, "convmemory", package)
    model.calls = calls
    return model


def _item(number: int, memory: str, created_at: str | None):
    return TextualMemoryItem(
        id=f"00000000-0000-0000-0000-{number:012d}",
        memory=memory,
        metadata=TreeNodeTextualMemoryMetadata(created_at=created_at, sources=[]),
    )


def test_factory_builds_convmemory_reranker_with_options(fake):
    config = RerankerConfigFactory(
        backend="convmemory", config={"model": "local/checkpoint", "device": "cuda"}
    )

    reranker = RerankerFactory.from_config(config)

    assert isinstance(reranker, ConvMemoryReranker)
    assert fake.calls == [("local/checkpoint", "cuda")]


@pytest.mark.parametrize(("configured", "expected"), [(None, 20000), (0, 0), ("50", 50)])
def test_factory_reads_cache_size(fake, configured, expected):
    config = RerankerConfigFactory(backend="convmemory", config={"cache_size": configured})

    assert RerankerFactory.from_config(config).cache_size == expected


def test_missing_package_error_names_the_install_command(monkeypatch):
    monkeypatch.setitem(sys.modules, "convmemory", None)

    with pytest.raises(ImportError, match=r"pip install \"convmemory\[all\]\""):
        ConvMemoryReranker()


def test_candidates_are_scored_in_write_order_and_returned_by_rank(fake):
    items = [
        _item(1, "[2026-03-02] march 1", "2026-03-02T08:00:00Z"),
        _item(2, "january 3", "2026-01-05T09:00:00"),
        _item(3, "february 2", "2026-02-11T09:30:00+00:00"),
    ]

    ranked = ConvMemoryReranker().rerank("query", items, top_k=2)

    assert fake.seen_texts == [["january 3", "february 2", "march 1"]]
    assert [item.id for item, _ in ranked] == [items[1].id, items[2].id]


def test_missing_timestamp_keeps_retrieval_order_and_warns_once(fake, monkeypatch):
    warnings = []
    monkeypatch.setattr("memos.reranker.convmemory.logger.warning", warnings.append)
    items = [_item(1, "first 1", "2026-03-02T08:00:00"), _item(2, "second 2", None)]
    reranker = ConvMemoryReranker()

    reranker.rerank("query", items, top_k=2)
    reranker.rerank("query", items, top_k=2)

    assert fake.seen_texts == [["first 1", "second 2"]] * 2
    assert len(warnings) == 1


def test_scoring_does_not_block_other_threads(fake, monkeypatch):
    reranker = ConvMemoryReranker()
    locked = []
    score = fake.rerank_embeddings

    def record(**kwargs):
        locked.append(reranker._lock.locked())
        return score(**kwargs)

    monkeypatch.setattr(fake, "rerank_embeddings", record)
    reranker.rerank("query", [_item(1, "a 1", "2026-01-01T00:00:00")], top_k=1)

    assert locked == [False]


def test_scores_stay_in_unit_range_and_never_contradict_the_ranking(fake):
    # ConvMemory blends in the dense score, so raw logits can rise slightly with rank.
    fake.logits = {"a 3": 900.0, "b 2": -1.0, "c 1": -0.5}
    items = [_item(i, text, "2026-01-01T00:00:00") for i, text in enumerate(fake.logits)]

    ranked = ConvMemoryReranker().rerank("query", items, top_k=3)
    scores = [score for _, score in ranked]

    assert [item.memory for item, _ in ranked] == ["a 3", "b 2", "c 1"]
    assert all(0.0 < score <= 1.0 for score in scores)
    assert scores == sorted(scores, reverse=True)


def test_each_memory_is_encoded_once_across_queries(fake):
    items = [_item(1, "a 1", "2026-01-01T00:00:00"), _item(2, "b 2", "2026-01-02T00:00:00")]
    reranker = ConvMemoryReranker()

    reranker.rerank("first query", items, top_k=2)
    reranker.rerank("second query", items, top_k=2)

    assert fake.encoded == ["first query", "a 1", "b 2", "second query"]


def test_embedding_cache_is_bounded(fake):
    reranker = ConvMemoryReranker(cache_size=2)

    reranker.rerank("query", [_item(i, f"m {i}", "2026-01-01T00:00:00") for i in range(5)], top_k=5)

    assert len(reranker._embeddings) == 2
    assert all(vector.base is None for vector in reranker._embeddings.values())


def test_dict_items_and_empty_memories(fake):
    items = [
        {"id": "x", "memory": "kept 1", "metadata": {"created_at": "2026-01-01T00:00:00"}},
        {"id": "y", "memory": "", "metadata": {}},
    ]
    reranker = ConvMemoryReranker()

    assert [item["id"] for item, _ in reranker.rerank("query", items, top_k=5)] == ["x"]
    assert reranker.rerank("query", [], top_k=5) == []


def test_inference_failure_falls_back_to_retrieval_order(fake, monkeypatch):
    items = [_item(1, "a 1", "2026-01-02T00:00:00"), _item(2, "b 2", "2026-01-01T00:00:00")]
    reranker = ConvMemoryReranker()
    monkeypatch.setattr(fake, "encode", lambda texts: 1 / 0)

    assert reranker.rerank("query", items, top_k=1) == [(items[0], 0.0)]


def test_backend_can_be_selected_with_environment_variables(monkeypatch):
    from memos.api.config import APIConfig

    monkeypatch.setenv("MOS_RERANKER_BACKEND", "convmemory")
    monkeypatch.setenv("MOS_CONVMEMORY_DEVICE", "cuda")

    config = APIConfig.get_reranker_config()

    assert config["backend"] == "convmemory"
    assert config["config"]["device"] == "cuda"
