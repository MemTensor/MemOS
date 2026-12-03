"""Contract tests for space and domain methods; run on every backend."""

import uuid

import pytest

from memos.project_dbs.exceptions import (
    DomainAlreadyExistsError,
    DomainInUseError,
    DomainLimitExceededError,
    DomainNotFoundError,
    DomainRenameConflictError,
    SpaceNotFoundError,
)
from memos.project_dbs.item import Domain, DomainUpdate
from tests.project_dbs.conftest import add_topic


@pytest.fixture
def project():
    return f"project_{uuid.uuid4().hex}"


def names(domains):
    return [d.domain for d in domains]


def ids(db, space_id):
    """Domain name -> domain_id of a space."""
    return {d.domain: d.id for d in db.list_domains(space_id)}


# ---------- spaces ----------
def test_create_space_with_initial_domains(db, project):
    space, created = db.create_space(
        project,
        "Memmy 开发",
        domains=[Domain(domain="开发", description="实现"), Domain(domain="运维")],
    )
    assert uuid.UUID(space.id)
    assert (space.project_id, space.space_name, space.instructions) == (project, "Memmy 开发", None)
    assert space.create_time == space.update_time and space.create_time.tzinfo is not None
    # the created domains come back with the space, with their storage ids
    assert sorted((d.domain, d.description) for d in created) == [
        ("开发", "实现"),
        ("运维", ""),
    ]
    assert all(d.id and d.space_id == space.id for d in created)
    domains = db.list_domains(space.id)
    assert {d.id: d.domain for d in domains} == {d.id: d.domain for d in created}
    assert db.create_space(project, "空")[1] == []


def test_create_space_same_name_gets_new_id(db, project):
    assert db.create_space(project, "同名")[0].id != db.create_space(project, "同名")[0].id


def test_create_space_rolls_back_when_too_many_domains(db, project):
    with pytest.raises(DomainLimitExceededError):
        db.create_space(project, "s", domains=[Domain(domain=f"d{i}") for i in range(21)])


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


def test_assert_spaces_checks_existence_and_domains(db, project):
    a, _ = db.create_space(project, "a", domains=[Domain(domain="开发"), Domain(domain="运维")])
    b, _ = db.create_space(project, "b", domains=[Domain(domain="开发")])
    assert [s.id for s in db.assert_spaces([b.id, a.id, b.id])] == [b.id, a.id]
    assert len(db.assert_spaces([a.id, b.id], ["开发"])) == 2
    with pytest.raises(DomainNotFoundError):
        db.assert_spaces([a.id, b.id], ["运维"])  # b lacks it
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
    assert db.list_domains(space.id) == []


# ---------- domains ----------
def test_create_domains_keeps_existing_values(db, project):
    space, _ = db.create_space(project, "s", domains=[Domain(domain="开发", description="原说明")])
    result = db.create_domains(
        space.id, [Domain(domain="运维", description="新"), Domain(domain="开发", description="改")]
    )
    assert [(d.domain, d.description) for d in result] == [("运维", "新")]
    assert {d.domain: d.description for d in db.list_domains(space.id)} == {
        "开发": "原说明",
        "运维": "新",
    }
    with pytest.raises(SpaceNotFoundError):
        db.create_domains("space_missing", [Domain(domain="x")])


def test_create_domains_enforces_limit_for_whole_batch(db, project):
    space, _ = db.create_space(project, "s", domains=[Domain(domain=f"d{i}") for i in range(19)])
    with pytest.raises(DomainLimitExceededError):
        db.create_domains(space.id, [Domain(domain="x"), Domain(domain="y")])
    assert len(db.list_domains(space.id)) == 19
    db.create_domains(space.id, [Domain(domain="x"), Domain(domain="d0")])  # only one is new
    assert len(db.list_domains(space.id)) == 20


def test_update_domains_renames_and_keeps_id(db, project):
    space, _ = db.create_space(
        project, "s", domains=[Domain(domain="开发", description="说明"), Domain(domain="运维")]
    )
    before = ids(db, space.id)
    result = db.update_domains(
        space.id,
        [
            DomainUpdate(domain_id=before["开发"], new_domain="工程"),
            DomainUpdate(domain_id=before["运维"], description="值班"),
        ],
    )
    assert result is None
    assert [(d.id, d.domain, d.description) for d in db.list_domains(space.id)] == [
        (before["开发"], "工程", "说明"),
        (before["运维"], "运维", "值班"),
    ]
    db.update_domains(space.id, [DomainUpdate(domain_id=before["开发"], description="")])
    assert db.list_domains(space.id)[0].description == ""
    assert db.update_domains(space.id, []) is None


def test_update_domains_rejects_whole_batch_on_error(db, project):
    space, _ = db.create_space(project, "s", domains=[Domain(domain="开发"), Domain(domain="运维")])
    by_name = ids(db, space.id)
    with pytest.raises(DomainAlreadyExistsError):
        db.update_domains(
            space.id,
            [
                DomainUpdate(domain_id=by_name["开发"], description="已改"),
                DomainUpdate(domain_id=by_name["运维"], new_domain="开发"),
            ],
        )
    with pytest.raises(DomainNotFoundError):
        db.update_domains(
            space.id,
            [
                DomainUpdate(domain_id=by_name["开发"], new_domain="工程"),
                DomainUpdate(domain_id="不存在"),
            ],
        )
    assert {d.domain: d.description for d in db.list_domains(space.id)} == {"开发": "", "运维": ""}


def test_same_domain_name_allowed_across_spaces(db, project):
    a, _ = db.create_space(project, "a", domains=[Domain(domain="开发")])
    b, _ = db.create_space(project, "b", domains=[Domain(domain="开发")])
    db.update_domains(a.id, [DomainUpdate(domain_id=ids(db, a.id)["开发"], new_domain="工程")])
    assert names(db.list_domains(b.id)) == ["开发"]


def test_domain_of_another_space_cannot_be_changed_or_deleted(db, project):
    a, _ = db.create_space(project, "a", domains=[Domain(domain="开发")])
    b, _ = db.create_space(project, "b", domains=[Domain(domain="运维")])
    other = ids(db, b.id)["运维"]
    with pytest.raises(DomainNotFoundError):
        db.update_domains(a.id, [DomainUpdate(domain_id=other, new_domain="x")])
    assert db.delete_domains(a.id, [other]) is None
    assert ids(db, b.id) == {"运维": other}


def test_delete_domains_ignores_missing(db, project):
    space, _ = db.create_space(project, "s", domains=[Domain(domain="开发"), Domain(domain="运维")])
    assert db.delete_domains(space.id, [ids(db, space.id)["运维"], "不存在"]) is None
    assert names(db.list_domains(space.id)) == ["开发"]


def test_delete_domains_rejects_whole_batch_when_in_use(db, project):
    space, _ = db.create_space(project, "s", domains=[Domain(domain="开发"), Domain(domain="运维")])
    by_name = ids(db, space.id)
    add_topic(db, space.id, "开发")
    with pytest.raises(DomainInUseError):
        db.delete_domains(space.id, [by_name["运维"], by_name["开发"]])
    assert sorted(names(db.list_domains(space.id))) == ["开发", "运维"]
    db.delete_domains(space.id, [by_name["运维"]])
    assert names(db.list_domains(space.id)) == ["开发"]


def test_create_domains_dedupes_within_batch_and_lists_earliest_first(db, project):
    space, _ = db.create_space(project, "s", domains=[Domain(domain="z")])
    result = db.create_domains(
        space.id, [Domain(domain="b"), Domain(domain="a"), Domain(domain="b", description="重复")]
    )
    assert sorted((d.domain, d.description) for d in result) == [("a", ""), ("b", "")]
    assert names(db.list_domains(space.id)) == ["z", "a", "b"]  # earlier batch, then by name


def test_update_space_without_fields_only_bumps_update_time(db, project):
    space, _ = db.create_space(project, "s", instructions="指令")
    db.update_space(space.id)
    touched = db.assert_spaces([space.id])[0]
    assert (touched.space_name, touched.instructions) == ("s", "指令")
    assert touched.update_time > space.update_time
    assert db.update_space("space_missing") is None


def test_update_domains_rename_to_own_name_is_allowed(db, project):
    space, _ = db.create_space(project, "s", domains=[Domain(domain="a"), Domain(domain="b")])
    by_name = ids(db, space.id)
    db.update_domains(space.id, [DomainUpdate(domain_id=by_name["a"], new_domain="a")])
    assert names(db.list_domains(space.id)) == ["a", "b"]


def conflict(db, space_id, updates):
    with pytest.raises(DomainRenameConflictError) as caught:
        db.update_domains(space_id, updates)
    assert isinstance(caught.value, DomainAlreadyExistsError)
    return caught.value.old, caught.value.new


def test_update_domains_rename_conflicts(db, project):
    space, _ = db.create_space(
        project, "s", domains=[Domain(domain="a"), Domain(domain="b", description="说明")]
    )
    by_name = ids(db, space.id)
    a, b = by_name["a"], by_name["b"]
    # the current name of another domain
    assert conflict(db, space.id, [DomainUpdate(domain_id=a, new_domain="b")]) == ("a", "b")
    # a swap: the first item in request order whose new name is taken is reported
    assert conflict(
        db,
        space.id,
        [DomainUpdate(domain_id=b, new_domain="a"), DomainUpdate(domain_id=a, new_domain="b")],
    ) == ("b", "a")
    # the same new name twice in one batch: the later item conflicts
    assert conflict(
        db,
        space.id,
        [DomainUpdate(domain_id=a, new_domain="c"), DomainUpdate(domain_id=b, new_domain="c")],
    ) == ("b", "c")
    assert {d.domain: d.description for d in db.list_domains(space.id)} == {"a": "", "b": "说明"}


def test_update_domains_unknown_ids_are_reported_in_request_order(db, project):
    space, _ = db.create_space(project, "s", domains=[Domain(domain="a"), Domain(domain="b")])
    by_name = ids(db, space.id)
    with pytest.raises(DomainNotFoundError) as caught:
        db.update_domains(
            space.id,
            [
                DomainUpdate(domain_id=by_name["a"], description="改了"),
                DomainUpdate(domain_id="unknown-2"),
                DomainUpdate(domain_id="unknown-1"),
            ],
        )
    assert caught.value.domain_id == "unknown-2"
    assert db.list_domains(space.id)[0].description == ""  # the whole batch rolled back
    # a name conflict is raised by the write itself, before unknown ids are looked at
    assert conflict(
        db,
        space.id,
        [DomainUpdate(domain_id="unknown"), DomainUpdate(domain_id=by_name["a"], new_domain="b")],
    ) == ("a", "b")


def test_delete_domains_in_use_names_the_referenced_domains(db, project):
    space, _ = db.create_space(project, "s", domains=[Domain(domain="z")])
    db.create_domains(space.id, [Domain(domain="b"), Domain(domain="a"), Domain(domain="c")])
    by_name = ids(db, space.id)
    for name in ("a", "b", "z"):
        add_topic(db, space.id, name)
    other, _ = db.create_space(project, "o", domains=[Domain(domain="x")])
    add_topic(db, other.id, "x")
    with pytest.raises(DomainInUseError) as caught:
        db.delete_domains(
            space.id,
            [by_name["b"], by_name["c"], by_name["a"], by_name["z"], ids(db, other.id)["x"]],
        )
    # earlier batches first, then by name; unreferenced targets and other spaces' ids left out
    assert caught.value.names == ["z", "a", "b"]
    assert sorted(names(db.list_domains(space.id))) == ["a", "b", "c", "z"]


def test_domain_writes_leave_the_space_update_time(db, project):
    space, _ = db.create_space(project, "s", domains=[Domain(domain="a")])
    by_name = ids(db, space.id)
    db.create_domains(space.id, [Domain(domain="b")])
    db.update_domains(space.id, [DomainUpdate(domain_id=by_name["a"], new_domain="甲")])
    db.delete_domains(space.id, [ids(db, space.id)["b"]])
    assert db.assert_spaces([space.id])[0].update_time == space.update_time


def test_domain_methods_on_missing_space(db):
    # existence is not checked; only the create insert reveals it (foreign key)
    with pytest.raises(SpaceNotFoundError):
        db.create_domains("missing", [Domain(domain="x")])
    with pytest.raises(DomainNotFoundError) as caught:
        db.update_domains("missing", [DomainUpdate(domain_id="a", description="x")])
    assert caught.value.domain_id == "a"
    assert db.update_domains("missing", []) is None
    assert db.delete_domains("missing", ["a"]) is None
    assert db.delete_domains("missing", []) is None
    assert db.list_domains("missing") == []


def test_full_space_and_domain_flow(db, project):
    """create/space -> list -> update -> domains CRUD -> topic blocks delete -> delete/space."""
    space, _ = db.create_space(project, "Memmy 开发", domains=[Domain(domain="代码开发")])
    assert [s.id for s in db.assert_spaces([space.id])] == [space.id]

    # get/space and add/message validation both go through assert_spaces
    (got,) = db.assert_spaces([space.id], ["代码开发"])
    assert got.space_name == "Memmy 开发"

    db.update_space(space.id, instructions="只记录工程决策")
    assert db.assert_spaces([space.id])[0].instructions == "只记录工程决策"

    added = db.create_domains(space.id, [Domain(domain="运维", description="部署")])
    assert names(added) == ["运维"]
    by_name = ids(db, space.id)
    db.update_domains(
        space.id, [DomainUpdate(domain_id=by_name["代码开发"], new_domain="工程开发")]
    )
    assert sorted(names(db.list_domains(space.id))) == ["工程开发", "运维"]
    with pytest.raises(DomainNotFoundError):
        db.assert_spaces([space.id], ["代码开发"])  # old name is gone

    add_topic(db, space.id, "工程开发")
    with pytest.raises(DomainInUseError):
        db.delete_domains(space.id, [by_name["代码开发"], by_name["运维"]])
    db.delete_domains(space.id, [by_name["运维"]])
    assert names(db.list_domains(space.id)) == ["工程开发"]

    db.delete_space(space.id)
    with pytest.raises(SpaceNotFoundError):
        db.assert_spaces([space.id])
