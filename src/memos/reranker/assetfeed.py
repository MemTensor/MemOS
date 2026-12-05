# memos/reranker/assetfeed.py
from __future__ import annotations

import os

from .http_bge import HTTPBGEReranker


ASSETFEED_RERANK_URL = "https://api.assetfeed.com/api/v1/models/rerank"
ASSETFEED_RERANK_MODEL = "assetfeed/assetfeed-rerank-v1"
# The API accepts at most 100 documents per request.
ASSETFEED_MAX_DOCUMENTS = 100


class AssetFeedReranker(HTTPBGEReranker):
    """
    Reranker backed by the hosted AssetFeed rerank API (Cohere-style request/response).

    The API key is read from the ``token`` argument or the ``ASSETFEED_API_KEY``
    environment variable and is sent as ``Authorization: Bearer <key>``.
    Only the first 100 candidates are sent; the rest are not ranked.
    """

    def __init__(
        self,
        reranker_url: str | None = None,
        token: str = "",
        model: str = ASSETFEED_RERANK_MODEL,
        timeout: int = 10,
        **kwargs,
    ):
        token = token or os.getenv("ASSETFEED_API_KEY", "")
        if not token:
            raise ValueError("AssetFeed reranker needs an API key: set ASSETFEED_API_KEY")
        headers_extra = {**(kwargs.pop("headers_extra", None) or {})}
        headers_extra["Authorization"] = f"Bearer {token}"
        super().__init__(
            reranker_url=reranker_url or ASSETFEED_RERANK_URL,
            token=token,
            model=model,
            timeout=timeout,
            headers_extra=headers_extra,
            **kwargs,
        )

    def rerank(self, query, graph_results, top_k, search_priority=None, **kwargs):
        return super().rerank(
            query,
            graph_results[:ASSETFEED_MAX_DOCUMENTS],
            top_k,
            search_priority=search_priority,
            **kwargs,
        )
