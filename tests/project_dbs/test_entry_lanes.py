"""write_change_set(entry_lanes=True): Add's entry commit without the topic version fence."""

import json

from datetime import datetime, timedelta, timezone

import pytest

from memos.project_dbs.exceptions import VersionConflictError
from memos.project_dbs.item import (
    ConflictCard,
    Decision,
    DecisionCard,
    EntrySource,
    EntryStatus,
    Experience,
    ExperienceExtra,
    JsonPart,
    Source,
    Timeline,
    TopicChangeSet,
    TopicCreate,
    TopicUpdate,
)
from memos.project_dbs.postgres_writer import (
    stable_entry_id,
    write_change_set,
    write_unfiled_entries,
)


T0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
CARD = {"task": "导出", "problem": "丢行", "apply_steps": "先读代码"}


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def test_unfiled_writer_returns_only_top_level_ids_in_order(pg_db):
    space = pg_db.create_space("unfiled", "ids")
    entries = [
        Decision(
            content="First",
            chat_time=at(1),
            user_ids=["alice"],
            conflicts=[ConflictCard(content="Other", chat_time=at(2), user_ids=["bob"])],
        ),
        Timeline(content="Second", chat_time=at(3), user_ids=[]),
    ]
    with pg_db._tx() as cur:
        ids = write_unfiled_entries(cur, space.id, entries)
    assert [pg_db.get_entry(key).content for key in ids] == ["First", "Second"]
    assert pg_db.get_entry(ids[0]).conflicts[0].id not in ids


def test_clear_space_deletes_unfiled_entries_only_in_that_space(pg_db):
    space = pg_db.create_space("unfiled", "clear")
    other = pg_db.create_space("unfiled", "keep")
    with pg_db._tx() as cur:
        for sid in (space.id, other.id):
            write_unfiled_entries(
                cur, sid, [Decision(content="Pool", chat_time=at(1), user_ids=[])]
            )
    pg_db.clear_space(space.id)
    with pg_db._tx() as cur:
        cur.execute(
            "SELECT space_id FROM project_memory.project_entries WHERE space_id=ANY(%s)",
            ([space.id, other.id],),
        )
        assert cur.fetchall() == [(other.id,)]


def test_unfiled_rows_left_by_an_older_clear_are_not_visible(pg_db):
    space = pg_db.create_space("unfiled", "old-clear")
    decision = Decision(content="Pool", chat_time=at(1), user_ids=[])
    with pg_db._tx() as cur:
        (old,) = write_unfiled_entries(cur, space.id, [decision])
        cur.execute(
            "UPDATE project_memory.spaces SET clear_time=clock_timestamp() WHERE id=%s",
            (space.id,),
        )
        (new,) = write_unfiled_entries(cur, space.id, [decision])
    assert pg_db.get_entry(old) is None
    assert pg_db.get_entry(new).content == "Pool"
    hits = pg_db.search_entries_by_fulltext(None, [space.id], "Pool")
    assert [hit.entry.id for hit in hits] == [new]


def _anchor(key, observation, **extra):
    fields = {"key": key, "observation_id": observation, "kind": "file", "strength": "weak",
              "source_refs": [], **extra}  # fmt: skip
    return JsonPart(**fields)


@pytest.fixture
def topic(pg_db):
    space = pg_db.create_space("lanes", "s")
    decision = Decision(
        content="采用方案A",
        chat_time=at(10),
        user_ids=["alice"],
        conflicts=[ConflictCard(content="采用方案C", chat_time=at(11), user_ids=["bob"])],
    )
    experience = Experience(content="", chat_time=at(20), user_ids=[],
                            extra=ExperienceExtra(card=CARD))  # fmt: skip
    (result,) = pg_db.apply_changes(
        None,
        TopicChangeSet(
            space_id=space.id,
            accept_time=datetime.now(timezone.utc),
            creates=[
                TopicCreate(
                    topic_name="导出",
                    topic_summary="摘要",
                    topic_description="描述",
                    first_chat_time=at(0),
                    last_chat_time=at(60),
                    entries=[
                        decision,
                        experience,
                        Timeline(content="完成评审", chat_time=at(30), user_ids=[]),
                    ],
                    sources=[Source(conversation_id="c1", user_ids=["alice"])],
                    anchors=[_anchor("path:a.py", "o1")],
                )  # fmt: skip
            ],
        ),
    )
    yield space, result.topic_id
    pg_db.delete_space(space.id)


def _lanes(pg_db, space, *updates, conn=None, failures=None):
    own = conn is None
    conn = conn or pg_db.pool.getconn()
    try:
        with conn.cursor() as cur:
            change = TopicChangeSet(space_id=space.id, accept_time=datetime.now(timezone.utc),
                                    updates=list(updates))  # fmt: skip
            results = write_change_set(cur, change, entry_lanes=True, failures=failures)
        if own:
            conn.commit()
        return results
    except Exception:
        if own:
            conn.rollback()
        raise
    finally:
        if own:
            pg_db.pool.putconn(conn)


def _topic_row(pg_db, topic_id):
    conn = pg_db.pool.getconn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT version, topic_summary, sources, conversation_ids, anchors, anchor_keys,
                          last_chat_time FROM project_memory.topics WHERE id = %s""",
                (topic_id,),
            )
            row = cur.fetchone()
        conn.rollback()
    finally:
        pg_db.pool.putconn(conn)
    return dict(zip(("version", "summary", "sources", "conversation_ids", "anchors",
                     "anchor_keys", "last_chat_time"), row, strict=True))  # fmt: skip


def _entries(pg_db, topic_id):
    (topic,) = pg_db.get_topics_detail(None, [topic_id])
    return topic


def _update(topic_id, **kw):
    return TopicUpdate(topic_id=topic_id, expected_version=999, **kw)  # a stale version


def test_the_header_merges_without_the_version_fence(pg_db, topic):
    space, topic_id = topic
    before = _topic_row(pg_db, topic_id)
    _lanes(
        pg_db,
        space,
        _update(
            topic_id,
            add_sources=[Source(conversation_id="c2", user_ids=["bob"])],
            anchors=[_anchor("path:a.py", "o2", strength="strong"), _anchor("path:b.py", "o3")],
            last_chat_time=at(5),  # older than the stored one: never moves it back
            upsert_entries=[Timeline(content="新进展", chat_time=at(70), user_ids=[])],
        ),
    )
    after = _topic_row(pg_db, topic_id)
    assert after["version"] == before["version"]  # no header text rewritten
    assert after["conversation_ids"] == ["c1", "c2"]
    assert after["anchor_keys"] == ["path:a.py", "path:b.py"]
    first = after["anchors"][0]
    assert (first["observation_ids"], first["strength"]) == (["o1", "o2"], "strong")
    assert after["last_chat_time"] == before["last_chat_time"] == at(60)
    # A later chat time does move it; rewriting the summary is what bumps the version.
    _lanes(pg_db, space, _update(topic_id, last_chat_time=at(90), topic_summary="新摘要"))
    after = _topic_row(pg_db, topic_id)
    assert (after["version"], after["summary"], after["last_chat_time"]) == (
        before["version"] + 1, "新摘要", at(90)
    )  # fmt: skip
    _lanes(pg_db, space, _update(topic_id, topic_summary="新摘要"))
    assert _topic_row(pg_db, topic_id)["version"] == before["version"] + 1


def test_timeline_only_appends_under_stable_ids(pg_db, topic):
    space, topic_id = topic
    entry_id = stable_entry_id("timeline", "episode-1:draft-1")
    assert entry_id.startswith("timeline_") and entry_id == stable_entry_id(
        "timeline", "episode-1:draft-1"
    )
    progress = Timeline(id=entry_id, content="上线导出", chat_time=at(70), user_ids=[])
    _lanes(pg_db, space, _update(topic_id, upsert_entries=[progress]))
    # The same entry committed again (a retried stage), even reworded, stays one row as stored.
    again = progress.model_copy(update={"content": "上线导出（重试）"})
    _lanes(pg_db, space, _update(topic_id, upsert_entries=[again]))
    timeline = {t.id: t.content for t in _entries(pg_db, topic_id).timeline}
    assert timeline[entry_id] == "上线导出" and len(timeline) == 2


def test_experience_updates_check_the_entry_row_version(pg_db, topic):
    space, topic_id = topic
    (stored,) = _entries(pg_db, topic_id).experiences
    changed = stored.model_copy(
        update={"extra": ExperienceExtra(card={**CARD, "apply_steps": "先读代码再改"})}
    )
    _lanes(pg_db, space, _update(topic_id, upsert_entries=[changed]))
    (current,) = _entries(pg_db, topic_id).experiences
    assert (current.version, current.extra.card.apply_steps) == (stored.version + 1, "先读代码再改")
    stale = stored.model_copy(update={"extra": ExperienceExtra(card={**CARD, "apply_steps": "旧"})})
    failures = []
    _lanes(pg_db, space, _update(topic_id, upsert_entries=[stale]), failures=failures)
    assert failures == [
        {
            "topic_id": topic_id,
            "entry_type": "experience",
            "entry_ids": [stored.id],
            "reason": "version_conflict",
        }
    ]
    assert _entries(pg_db, topic_id).experiences[0].extra.card.apply_steps == "先读代码再改"


def test_decisions_append_history_and_replace_conflicts(pg_db, topic):
    space, topic_id = topic
    (stored,) = _entries(pg_db, topic_id).decisions
    revised = stored.model_copy(
        update={
            "content": "采用方案B",
            "conflicts": [
                stored.conflicts[0].model_copy(update={"content": "更新方案C"}),
                ConflictCard(content="采用方案D", chat_time=at(72), user_ids=["dana"]),
            ],
            "history": [
                *stored.history,
                DecisionCard(content="采用方案A", chat_time=at(10), user_ids=["alice"],
                             change_sources=[EntrySource(message_id="m9", quote="改成 B")]),
            ],
        }
    )  # fmt: skip
    new = Decision(content="另一条", chat_time=at(80), user_ids=["alice"],
                   conflicts=[ConflictCard(content="x", chat_time=at(80), user_ids=["bob"])])  # fmt: skip
    _lanes(pg_db, space, _update(topic_id, upsert_entries=[revised, new]))
    decisions = {d.content: d for d in _entries(pg_db, topic_id).decisions}
    current = decisions["采用方案B"]
    assert [h.content for h in current.history] == ["采用方案A"]
    assert [c.content for c in current.conflicts] == ["更新方案C", "采用方案D"]
    assert current.conflicts[0].id == stored.conflicts[0].id
    assert current.conflicts[1].id is not None
    assert [c.content for c in decisions["另一条"].conflicts] == ["x"]


@pytest.mark.parametrize("duplicate_id", [True, False])
def test_a_failed_lane_rolls_back_to_its_savepoint(pg_db, topic, duplicate_id):
    space, topic_id = topic
    (stored,) = _entries(pg_db, topic_id).experiences
    from psycopg2.errors import DataException, UniqueViolation

    # Stale versions now return individual failures. Force a real SQL error in the
    # experience lane to verify its savepoint still protects earlier lanes.
    duplicate = stored.model_copy(update={"id": stable_entry_id("experience", "duplicate")})
    invalid = stored.model_copy(update={"embedding": [0.5]})
    errors = [duplicate, duplicate] if duplicate_id else [invalid]
    conn = pg_db.pool.getconn()
    try:
        update = _update(
            topic_id,
            upsert_entries=[
                Timeline(content="先写进展", chat_time=at(70), user_ids=[]),
                *errors,
            ],
        )
        with pytest.raises(
            UniqueViolation if duplicate_id else DataException,
            match=None if duplicate_id else "dimensions",
        ):
            _lanes(pg_db, space, update, conn=conn)
        with conn.cursor() as cur:  # the transaction is still usable after the lane's rollback
            cur.execute(
                """SELECT count(*) FROM project_memory.project_entries
                   WHERE %s = ANY(topic_ids) AND entry_type = 'timeline'""",
                (topic_id,),
            )
            assert cur.fetchone()[0] == 2  # the timeline lane before it was applied
            cur.execute(
                "SELECT count(*) FROM project_memory.project_entries WHERE id = %s", (duplicate.id,)
            )
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT status FROM project_memory.project_entries WHERE %s = ANY(topic_ids) "
                        "AND status = %s", (topic_id, int(EntryStatus.CONFLICT)))  # fmt: skip
            assert len(cur.fetchall()) == 1
        conn.rollback()  # the caller decides: an Add stage rolls back and retries
    finally:
        pg_db.pool.putconn(conn)
    assert len(_entries(pg_db, topic_id).timeline) == 1


def test_lanes_leave_other_callers_on_the_version_fence(pg_db, topic):
    space, topic_id = topic
    with pytest.raises(VersionConflictError):
        pg_db.apply_changes(
            None,
            TopicChangeSet(
                space_id=space.id,
                accept_time=datetime.now(timezone.utc),
                updates=[TopicUpdate(topic_id=topic_id, expected_version=999)],
            ),
        )
    assert json.dumps(_topic_row(pg_db, topic_id)["anchors"])  # untouched and readable
