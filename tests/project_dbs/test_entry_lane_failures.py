"""条目级合并失败——只回退那一条、返回给调用方重试、不把整次提交丢掉。"""

from __future__ import annotations

from datetime import datetime, timezone

from memos.project_dbs.item import (
    Decision,
    Experience,
    ExperienceCard,
    ExperienceExtra,
    Timeline,
    TopicUpdate,
)
from memos.project_dbs.postgres_writer import _apply_lane, _write_lanes


T0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
CARD = {"task_intent": "导出", "problem": "丢行", "principle": "先读代码"}


def experience(entry_id: str, version: int, topic: str = "topic") -> Experience:
    return Experience(
        id=entry_id,
        topic_ids=[topic],
        content="",
        chat_time=T0,
        user_ids=["alice"],
        version=version,
        extra=ExperienceExtra(card=ExperienceCard(**CARD)),
    )


def decision(entry_id: str, version: int) -> Decision:
    return Decision(
        id=entry_id,
        topic_ids=["topic"],
        content="导出走 CSV",
        chat_time=T0,
        user_ids=["alice"],
        version=version,
    )


def timeline(entry_id: str, version: int) -> Timeline:
    return Timeline(
        id=entry_id,
        topic_ids=["topic"],
        content="导出已完成",
        chat_time=T0,
        user_ids=["alice"],
        version=version,
    )


class Cursor:
    """Stored rows by id; records the entries the lane actually replaced."""

    def __init__(self, stored: dict[str, tuple[list[str], int]]):
        self.stored = stored
        self.updated: list[str] = []
        self.rowcount = 0
        self.rows: list[tuple] = []

    def execute(self, sql, params=None):
        if "SELECT id, topic_ids, version" in sql:
            self.rows = [
                (entry_id, *self.stored[entry_id])
                for entry_id in params[0]
                if entry_id in self.stored
            ]
            return
        if "SELECT id, status" in sql:
            self.rows = []  # no child rows in these fixtures
            return
        if sql.lstrip().startswith("UPDATE"):
            entry_id = params[7]
            held = self.stored.get(entry_id)
            if held is not None and params[8] in held[0]:
                self.updated.append(entry_id)
                self.rowcount = 1
            else:
                self.rowcount = 0
            return
        self.rowcount = 0

    def fetchall(self):
        return self.rows


def test_a_conflicting_entry_is_returned_and_the_rest_of_its_lane_commits():
    cur = Cursor({"stale": (["topic"], 2), "fresh": (["topic"], 5)})

    failures = _apply_lane(
        cur,
        "space",
        "experience",
        [("topic", experience("stale", 3)), ("topic", experience("fresh", 5))],
        [],
        T0,
        "project_memory",
    )

    assert failures == [
        {
            "topic_id": "topic",
            "entry_type": "experience",
            "entry_ids": ["stale"],
            "reason": "version_conflict",
        }
    ]
    assert cur.updated == ["fresh"]


def test_an_entry_of_another_topic_is_a_failure_not_an_error():
    cur = Cursor({"moved": (["elsewhere"], 1)})

    failures = _apply_lane(
        cur, "space", "experience", [("topic", experience("moved", 1))], [], T0, "project_memory"
    )

    assert [f["reason"] for f in failures] == ["entry_not_in_topic"]
    assert not cur.updated


def test_a_timeline_row_that_is_already_stored_does_not_fail_or_overwrite():
    cur = Cursor({"said": (["topic"], 1)})

    failures = _apply_lane(
        cur, "space", "timeline", [("topic", timeline("said", 1))], [], T0, "project_memory"
    )

    assert failures == [] and cur.updated == []


def test_each_lane_reports_its_own_failures_and_the_others_still_run():
    cur = Cursor({"rule": (["topic"], 1), "lesson": (["topic"], 4)})
    update = TopicUpdate(
        topic_id="topic",
        expected_version=1,
        upsert_entries=[decision("rule", 2), experience("lesson", 5)],
    )

    failures = _write_lanes(cur, "space", [update], T0, "project_memory")

    assert {(f["entry_type"], f["reason"]) for f in failures} == {
        ("decision", "version_conflict"),
        ("experience", "version_conflict"),
    }
    assert cur.updated == []


def test_a_successful_decision_lane_is_not_a_failure():
    cur = Cursor({"rule": (["topic"], 1)})
    update = TopicUpdate(topic_id="topic", expected_version=1, upsert_entries=[decision("rule", 1)])

    assert _write_lanes(cur, "space", [update], T0, "project_memory") == []
    assert cur.updated == ["rule"]
