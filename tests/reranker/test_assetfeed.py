from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from memos.configs.reranker import RerankerConfigFactory
from memos.reranker.assetfeed import (
    ASSETFEED_RERANK_MODEL,
    ASSETFEED_RERANK_URL,
    AssetFeedReranker,
)
from memos.reranker.factory import RerankerFactory


def _items(n):
    return [SimpleNamespace(memory=f"doc {i}", metadata=None) for i in range(n)]


def _response(results):
    resp = MagicMock()
    resp.json.return_value = {"results": results}
    resp.raise_for_status.return_value = None
    return resp


def test_requires_api_key(monkeypatch):
    monkeypatch.delenv("ASSETFEED_API_KEY", raising=False)
    with pytest.raises(ValueError, match="ASSETFEED_API_KEY"):
        AssetFeedReranker()


def test_factory_builds_assetfeed_reranker(monkeypatch):
    monkeypatch.setenv("ASSETFEED_API_KEY", "test-key")
    config = RerankerConfigFactory(backend="assetfeed")

    reranker = RerankerFactory.from_config(config)

    assert isinstance(reranker, AssetFeedReranker)
    assert reranker.reranker_url == ASSETFEED_RERANK_URL
    assert reranker.model == ASSETFEED_RERANK_MODEL


def test_rerank_sends_bearer_and_sorts_by_score():
    reranker = AssetFeedReranker(token="test-key")
    items = _items(3)
    results = [
        {"index": 0, "relevance_score": 0.1},
        {"index": 2, "relevance_score": 0.9},
        {"index": 1, "relevance_score": 0.5},
    ]
    with patch("memos.reranker.http_bge.requests.post", return_value=_response(results)) as post:
        ranked = reranker.rerank("query", items, top_k=2)

    assert [item.memory for item, _ in ranked] == ["doc 2", "doc 1"]
    _, kwargs = post.call_args
    assert post.call_args.args[0] == ASSETFEED_RERANK_URL
    assert kwargs["headers"]["Authorization"] == "Bearer test-key"
    assert kwargs["json"]["model"] == ASSETFEED_RERANK_MODEL
    assert kwargs["json"]["documents"] == ["doc 0", "doc 1", "doc 2"]


def test_rerank_sends_at_most_100_documents():
    reranker = AssetFeedReranker(token="test-key")
    with patch("memos.reranker.http_bge.requests.post", return_value=_response([])) as post:
        reranker.rerank("query", _items(150), top_k=5)

    assert len(post.call_args.kwargs["json"]["documents"]) == 100
