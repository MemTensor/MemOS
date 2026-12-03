"""Contract tests for Space methods; run on every backend."""

import uuid

import pytest

from memos.project_dbs.exceptions import (
    SpaceNotFoundError,
)
from memos.project_dbs.item import Domain
from tests.project_dbs.conftest import add_topic


@pytest.fixture
def project():
    return f"project_{uuid.uuid4().hex}"


# ---------- spaces ----------
def test_create_space_initializes_configuration(db, project):
    space, legacy = db.create_space(project, "Memmy 开发")
    assert legacy == []
    assert uuid.UUID(space.id)
    assert (space.project_id, space.space_name, space.instructions) == (project, "Memmy 开发", None)
    assert space.create_time == space.update_time and space.create_time.tzinfo is not None


def test_create_space_same_name_gets_new_id(db, project):
    assert db.create_space(project, "同名")[0].id != db.create_space(project, "同名")[0].id


def test_spaces_carry_the_add_columns(db, project):
    space, _ = db.create_space(project, "a")
    assert (space.resource_bindings, space.last_formation_time, space.formation_version) == (
        [], None, 0,
    )  # fmt: skip
    (got,) = db.assert_spaces([space.id])
    assert (got.resource_bindings, got.last_formation_time, got.formation_version) == ([], None, 0)
    assert db.get_space(space.id) == got
    assert db.get_space("space_missing") is None


def test_only_get_space_reads_the_add_columns(pg_db, project):
    space, _ = pg_db.create_space(project, "a")
    with pg_db._tx() as cur:
        cur.execute(
            """UPDATE project_memory.spaces SET resource_bindings = '[{"kind": "repo"}]',
                   last_formation_time = '2026-11-01T00:00:00Z', formation_version = 3
               WHERE id = %s""",
            (space.id,),
        )
    got = pg_db.get_space(space.id)
    assert ([b.model_dump() for b in got.resource_bindings], got.formation_version) == (
        [{"kind": "repo"}], 3,
    )  # fmt: skip
    assert got.last_formation_time is not None
    # A binding that is not an object only breaks get_space, not the space interfaces.
    with pg_db._tx() as cur:
        cur.execute(
            "UPDATE project_memory.spaces SET resource_bindings = '[\"git@host\"]' WHERE id = %s",
            (space.id,),
        )
    (plain,) = pg_db.assert_spaces([space.id])
    assert plain.formation_version == 0  # not read on the hot path
    pg_db.delete_space(space.id)


def test_assert_spaces_checks_existence_and_order(db, project):
    a, _ = db.create_space(project, "a")
    b, _ = db.create_space(project, "b")
    assert [s.id for s in db.assert_spaces([b.id, a.id, b.id])] == [b.id, a.id]
    with pytest.raises(SpaceNotFoundError):
        db.assert_spaces([a.id, "space_missing"])
    assert db.assert_spaces([]) == []
    # ownership is the caller's check: spaces of any project come back with their project_id
    other, _ = db.create_space(f"{project}_other", "c")
    (got,) = db.assert_spaces([other.id])
    assert (got.project_id, got.space_name, got.create_time) == (
        f"{project}_other",
        "c",
        other.create_time,
    )


def test_update_space_keeps_omitted_fields(db, project):
    space, _ = db.create_space(project, "旧名", instructions="指令")

    def stored():
        return db.assert_spaces([space.id])[0]

    assert db.update_space(space.id, space_name="新名") is None
    renamed = stored()
    assert (renamed.space_name, renamed.instructions) == ("新名", "指令")
    assert renamed.update_time > space.update_time and renamed.create_time == space.create_time
    db.update_space(space.id, instructions="新指令")
    assert (stored().space_name, stored().instructions) == ("新名", "新指令")
    db.update_space(space.id, instructions="")
    assert stored().instructions is None
    # a missing space is not checked: nothing to update, no error
    assert db.update_space("space_missing", space_name="x") is None


def test_delete_space_is_idempotent_and_removes_config(db, project):
    space, _ = db.create_space(project, "s", domains=[Domain(domain="开发")])
    add_topic(db, space.id, "开发")
    assert db.delete_space(space.id) is None
    assert db.delete_space(space.id) is None  # already gone: nothing happens
    with pytest.raises(SpaceNotFoundError):
        db.assert_spaces([space.id])
    assert db.get_space(space.id) is None


def test_update_space_without_fields_only_bumps_update_time(db, project):
    space, _ = db.create_space(project, "s", instructions="指令")
    db.update_space(space.id)
    touched = db.assert_spaces([space.id])[0]
    assert (touched.space_name, touched.instructions) == ("s", "指令")
    assert touched.update_time > space.update_time
    assert db.update_space("space_missing") is None
