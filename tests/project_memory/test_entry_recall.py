"""entry_recall: drafts meet the entries of the whole Space, not only their own Topic."""

from __future__ import annotations

import pytest

from memos.project_memory.entry_recall import recall_entries


class Cursor:
    """Answers each recall channel by the SQL it recognises; records what ran."""

    def __init__(self, *, fts=(), vector=(), anchors=(), topic=(), found=None):
        self.channels = {
            "fts": list(fts),
            "vector": list(vector),
            "anchors": list(anchors),
            "topic": list(topic),
        }
        self.found = found or {}
        self.rows = []
        self.statements = []

    def execute(self, sql, params=None):
        self.statements.append((sql, params))
        if "search_tsv @@ plainto_tsquery" in sql:
            self.rows = [{"id": entry_id} for entry_id in self.channels["fts"]]
        elif "embedding <=>" in sql:
            self.rows = [{"id": entry_id} for entry_id in self.channels["vector"]]
        elif "?|" in sql:
            self.rows = self.channels["anchors"]
        elif "topic_ids &&" in sql:
            self.rows = [{"id": entry_id} for entry_id in self.channels["topic"]]
        elif "id = ANY" in sql:
            self.rows = [
                {"id": entry_id, "topic_ids": self.found.get(entry_id, ["home"])}
                for entry_id in (params or [[]])[0]
                if entry_id in self.found
            ]
        else:  # pragma: no cover - a channel the recall stopped using
            raise AssertionError(f"unexpected SQL: {sql}")
        return self

    def fetchall(self):
        return self.rows


def _recall(cur, **kwargs):
    options = {
        "schema": "s",
        "space_id": "space",
        "draft": {"content": "连接池设为 16", "quote": "池大小设为 16"},
        "topic_ids": ["topic"],
    }
    options.update(kwargs)
    return recall_entries(cur, **options)


def test_an_entry_found_by_two_channels_outranks_one_found_by_one_channel():
    cur = Cursor(
        fts=["both", "fts-only"], topic=["both"], found={"both": ["t1"], "fts-only": ["t2"]}
    )

    rows = _recall(cur)

    assert [row["id"] for row in rows] == ["both", "fts-only"]


def test_a_verified_anchor_outweighs_the_same_entry_cited_by_path():
    episode = {
        "anchors": [
            {"observation_id": "o1", "binding_id": "b", "path": "x"},
            {
                "observation_id": "o2",
                "binding_id": "b",
                "anchor_id": "y",
                "status": "resolved",
                "trust": "verified",
            },
        ]
    }
    cur = Cursor(
        anchors=[
            {"id": "cited-by-path", "keys": ["path:b:x"]},
            {"id": "verified", "keys": ["anchor:b:y"]},
        ],
        found={"cited-by-path": ["t"], "verified": ["t"]},
    )

    rows = _recall(cur, episode=episode)

    assert [row["id"] for row in rows] == ["verified", "cited-by-path"]


@pytest.mark.parametrize(
    ("entry_keys", "expected"),
    [
        pytest.param(["path:a.py", "path:b.py"], ["entry", "control"], id="full"),
        pytest.param(["path:a.py", "path:other.py"], ["control", "entry"], id="partial"),
        pytest.param(["path:other.py"], ["control"], id="disjoint"),
    ],
)
def test_anchor_score_counts_only_keys_shared_with_the_draft(
    entry_keys: list[str], expected: list[str]
) -> None:
    episode = {"anchor_keys": ["path:a.py", "path:b.py"]}
    # A single shared key ties with the control, which sorts first by ID.
    cur = Cursor(
        anchors=[{"id": "entry", "keys": entry_keys}, {"id": "control", "keys": ["path:a.py"]}],
        found={"entry": ["t"], "control": ["t"]},
    )

    assert [row["id"] for row in _recall(cur, episode=episode)] == expected


@pytest.mark.parametrize("scope", ["assigned", "other"])
def test_recall_scores_only_anchors_shared_with_the_draft(scope):
    shared = "path:reports.json"
    cur = Cursor(
        anchors=[
            {"id": "partial", "keys": [shared, "path:old_test.py"]},
            {"id": "both", "keys": [shared, "path:new_test.py"]},
        ],
        found={"partial": ["t"], "both": ["t"]},
    )

    rows = _recall(
        cur,
        episode={"anchor_keys": [shared, "path:new_test.py"]},
        experience_scope=scope,
    )

    assert [row["id"] for row in rows] == ["both", "partial"]


def test_an_anchor_key_every_entry_carries_is_not_a_signal():
    rows = [
        {"id": "common-1", "keys": ["symbol:db.pool"]},
        {"id": "common-2", "keys": ["symbol:db.pool"]},
        {"id": "common-3", "keys": ["symbol:db.pool"]},
        {"id": "rare", "keys": ["symbol:db.pool", "anchor:b:7"]},
    ]
    cur = Cursor(anchors=rows, found={row["id"]: ["t"] for row in rows})
    episode = {
        "anchors": [
            {"observation_id": "o1", "binding_id": "b", "path": "db.pool"},
            {
                "observation_id": "o2",
                "binding_id": "b",
                "anchor_id": "7",
                "status": "resolved",
                "trust": "verified",
            },
        ]
    }

    recalled = _recall(cur, episode=episode)

    # The shared key is on every row and scores nothing (max(3, 4 // 3) = 3), so only the
    # row that also carries the unique anchor key comes back.
    assert [row["id"] for row in recalled] == ["rare"]


def test_draft_anchor_ids_restrict_the_recalled_keys():
    episode = {
        "anchor_ids": ["obs-1"],
        "anchors": [
            {"observation_id": "obs-1", "binding_id": "b", "anchor_id": "one", "path": "src/a.py"},
            {"observation_id": "obs-2", "binding_id": "b", "anchor_id": "two", "path": "src/b.py"},
        ],
    }
    cur = Cursor(anchors=[], found={})

    _recall(cur, draft={"content": "连接池设为 16", "anchor_ids": ["obs-1"]}, episode=episode)

    anchor_sql, params = next((sql, p) for sql, p in cur.statements if "?|" in sql)
    assert sorted(params[1]) == ["path:b:src/a.py"]


def test_no_vector_channel_without_an_embedding():
    cur = Cursor(fts=[], found={})

    _recall(cur)

    assert not any("embedding <=>" in sql for sql, _ in cur.statements)


def test_archived_entries_and_timeline_are_never_recalled():
    cur = Cursor(fts=["a"], found={"a": ["t"]})

    _recall(cur)

    for sql, _ in cur.statements:
        if "project_entries" in sql and "id = ANY" not in sql:
            assert "status = 0" in sql
            assert "entry_type <> 'timeline'" in sql
            assert "parent_decision_id IS NULL" in sql


def test_an_empty_draft_asks_nothing():
    cur = Cursor(found={})

    assert _recall(cur, draft={"content": "", "quote": "  "}) == []
    assert cur.statements == []


@pytest.mark.parametrize("limit", [1, 12])
def test_the_result_is_capped(limit):
    ids = [f"e{n}" for n in range(20)]
    cur = Cursor(fts=ids, found={entry_id: ["t"] for entry_id in ids})

    assert len(_recall(cur, limit=limit)) == limit


def test_rank_fusion_combines_channels_and_breaks_ties_by_id():
    from memos.project_memory.index import fuse_rankings, reciprocal_rank

    scores = fuse_rankings([["b", "shared"], ["a", "shared"]], limit=3)
    assert scores == [("shared", 2 / 62), ("a", 1 / 61), ("b", 1 / 61)]
    assert fuse_rankings([["b", "a"], ["a", "b"]], limit=1) == [("a", 1 / 61 + 1 / 62)]
    assert reciprocal_rank(2, weight=1.5) == 1.5 / 62
