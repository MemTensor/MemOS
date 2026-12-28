import uuid

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from memos.vec_dbs.milvus import MilvusVecDB


@pytest.mark.parametrize(
    ("search_type", "metric", "distances", "expected"),
    [
        ("dense", "cosine", [0.95, 0.2], [0.95, 0.2]),
        ("dense", "dot", [2.5, -0.1], [2.5, -0.1]),
        ("dense", "euclidean", [0.1, 0.8], [0.9, 0.2]),
        ("sparse", "euclidean", [4.0, 1.5], [4.0, 1.5]),
        ("hybrid", "euclidean", [0.03, 0.01], [0.03, 0.01]),
    ],
)
def test_search_scores_preserve_relevance_order(search_type, metric, distances, expected):
    db = MilvusVecDB.__new__(MilvusVecDB)
    db.config = SimpleNamespace(distance_metric=metric)
    hits = [{"entity": {"id": str(uuid.uuid4())}, "distance": d} for d in distances]
    setattr(db, f"_{search_type}_search", Mock(return_value=[hits]))

    items = db.search([1.0, 0.0], "tea", "preferences", top_k=2, search_type=search_type)

    assert [item.score for item in items] == pytest.approx(expected)
    # Preference memory sorts by descending score before selecting an update target.
    assert max(items, key=lambda item: item.score).id == hits[0]["entity"]["id"]
