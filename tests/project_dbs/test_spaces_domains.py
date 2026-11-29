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
    space = db.create_space(
        project,
        "Memmy 开发",
        domains=[Domain(domain="开发", description="实现"), Domain(domain="运维")],
    )
    assert uuid.UUID(space.id)
    assert (space.project_id, space.space_name, space.instructions) == (project, "Memmy 开发", None)
    assert space.create_time == space.update_time and space.create_time.tzinfo is not None
    domains = db.list_domains(space.id)
    assert {d.domain: d.description for d in domains} == {"开发": "实现", "运维": ""}
    assert all(d.id and d.space_id == space.id for d in domains)


def test_create_space_same_name_gets_new_id(db, project):
    assert db.create_space(project, "同名").id != db.create_space(project, "同名").id


def test_create_space_rolls_back_when_too_many_domains(db, project):
    with pytest.raises(DomainLimitExceededError):
        db.create_space(project, "s", domains=[Domain(domain=f"d{i}") for i in range(21)])


def test_assert_spaces_checks_existence_and_domains(db, project):
    a = db.create_space(project, "a", domains=[Domain(domain="开发"), Domain(domain="运维")])
    b = db.create_space(project, "b", domains=[Domain(domain="开发")])
    assert [s.id for s in db.assert_spaces([b.id, a.id, b.id])] == [b.id, a.id]
    assert len(db.assert_spaces([a.id, b.id], ["开发"])) == 2
    with pytest.raises(DomainNotFoundError):
        db.assert_spaces([a.id, b.id], ["运维"])  # b lacks it
    with pytest.raises(SpaceNotFoundError):
        db.assert_spaces([a.id, "space_missing"])
    assert db.assert_spaces([]) == []
    # ownership is the caller's check: spaces of any project come back with their project_id
    other = db.create_space(f"{project}_other", "c")
    (got,) = db.assert_spaces([other.id])
    assert (got.project_id, got.space_name, got.create_time) == (
        f"{project}_other",
        "c",
        other.create_time,
    )


def test_update_space_keeps_omitted_fields(db, project):
    space = db.create_space(project, "旧名", instructions="指令")
    renamed = db.update_space(space.id, space_name="新名")
    assert (renamed.space_name, renamed.instructions) == ("新名", "指令")
    assert renamed.update_time > space.update_time and renamed.create_time == space.create_time
    assert db.update_space(space.id, instructions="新指令").space_name == "新名"
    assert db.update_space(space.id, instructions="").instructions is None
    assert db.assert_spaces([space.id])[0].space_name == "新名"
    with pytest.raises(SpaceNotFoundError):
        db.update_space("space_missing", space_name="x")


def test_delete_space_is_idempotent_and_removes_config(db, project):
    space = db.create_space(project, "s", domains=[Domain(domain="开发")])
    add_topic(db, space.id, "开发")
    assert db.delete_space(space.id) is True
    assert db.delete_space(space.id) is False
    with pytest.raises(SpaceNotFoundError):
        db.assert_spaces([space.id])
    assert db.list_domains(space.id) == []


# ---------- domains ----------
def test_create_domains_keeps_existing_values(db, project):
    space = db.create_space(project, "s", domains=[Domain(domain="开发", description="原说明")])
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
    space = db.create_space(project, "s", domains=[Domain(domain=f"d{i}") for i in range(19)])
    with pytest.raises(DomainLimitExceededError):
        db.create_domains(space.id, [Domain(domain="x"), Domain(domain="y")])
    assert len(db.list_domains(space.id)) == 19
    db.create_domains(space.id, [Domain(domain="x"), Domain(domain="d0")])  # only one is new
    assert len(db.list_domains(space.id)) == 20


def test_update_domains_renames_and_keeps_id(db, project):
    space = db.create_space(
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
    assert [(d.domain, d.description) for d in result] == [("工程", "说明"), ("运维", "值班")]
    assert result[0].id == before["开发"]
    assert ids(db, space.id) == {"工程": before["开发"], "运维": before["运维"]}
    cleared = db.update_domains(space.id, [DomainUpdate(domain_id=before["开发"], description="")])
    assert cleared[0].description == ""


def test_update_domains_rejects_whole_batch_on_error(db, project):
    space = db.create_space(project, "s", domains=[Domain(domain="开发"), Domain(domain="运维")])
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
    a = db.create_space(project, "a", domains=[Domain(domain="开发")])
    b = db.create_space(project, "b", domains=[Domain(domain="开发")])
    db.update_domains(a.id, [DomainUpdate(domain_id=ids(db, a.id)["开发"], new_domain="工程")])
    assert names(db.list_domains(b.id)) == ["开发"]


def test_domain_of_another_space_cannot_be_changed_or_deleted(db, project):
    a = db.create_space(project, "a", domains=[Domain(domain="开发")])
    b = db.create_space(project, "b", domains=[Domain(domain="运维")])
    other = ids(db, b.id)["运维"]
    with pytest.raises(DomainNotFoundError):
        db.update_domains(a.id, [DomainUpdate(domain_id=other, new_domain="x")])
    assert db.delete_domains(a.id, [other]) == []
    assert ids(db, b.id) == {"运维": other}


def test_delete_domains_ignores_missing(db, project):
    space = db.create_space(project, "s", domains=[Domain(domain="开发"), Domain(domain="运维")])
    deleted = db.delete_domains(space.id, [ids(db, space.id)["运维"], "不存在"])
    assert names(deleted) == ["运维"]
    assert names(db.list_domains(space.id)) == ["开发"]


def test_delete_domains_rejects_whole_batch_when_in_use(db, project):
    space = db.create_space(project, "s", domains=[Domain(domain="开发"), Domain(domain="运维")])
    by_name = ids(db, space.id)
    add_topic(db, space.id, "开发")
    with pytest.raises(DomainInUseError):
        db.delete_domains(space.id, [by_name["运维"], by_name["开发"]])
    assert sorted(names(db.list_domains(space.id))) == ["开发", "运维"]
    assert names(db.delete_domains(space.id, [by_name["运维"]])) == ["运维"]


def test_create_domains_dedupes_within_batch_and_lists_earliest_first(db, project):
    space = db.create_space(project, "s", domains=[Domain(domain="z")])
    result = db.create_domains(
        space.id, [Domain(domain="b"), Domain(domain="a"), Domain(domain="b", description="重复")]
    )
    assert sorted((d.domain, d.description) for d in result) == [("a", ""), ("b", "")]
    assert names(db.list_domains(space.id)) == ["z", "a", "b"]  # earlier batch, then by name


def test_update_space_without_fields_only_bumps_update_time(db, project):
    space = db.create_space(project, "s", instructions="指令")
    touched = db.update_space(space.id)
    assert (touched.space_name, touched.instructions) == ("s", "指令")
    assert touched.update_time > space.update_time
    with pytest.raises(SpaceNotFoundError):
        db.update_space("space_missing")


def test_update_domains_rename_to_own_name_is_allowed(db, project):
    space = db.create_space(project, "s", domains=[Domain(domain="a"), Domain(domain="b")])
    by_name = ids(db, space.id)
    renamed = db.update_domains(space.id, [DomainUpdate(domain_id=by_name["a"], new_domain="a")])
    assert names(renamed) == ["a"]


def conflict(db, space_id, updates):
    with pytest.raises(DomainRenameConflictError) as caught:
        db.update_domains(space_id, updates)
    assert isinstance(caught.value, DomainAlreadyExistsError)
    return caught.value.old, caught.value.new


def test_update_domains_rename_conflicts(db, project):
    space = db.create_space(
        project, "s", domains=[Domain(domain="a"), Domain(domain="b", description="说明")]
    )
    by_name = ids(db, space.id)
    a, b = by_name["a"], by_name["b"]
    # a current name of another domain, even when that domain is renamed in the same batch
    assert conflict(
        db,
        space.id,
        [DomainUpdate(domain_id=a, new_domain="c"), DomainUpdate(domain_id=b, new_domain="a")],
    ) == ("b", "a")
    assert conflict(
        db,
        space.id,
        [DomainUpdate(domain_id=a, new_domain="b"), DomainUpdate(domain_id=b, new_domain="a")],
    ) == ("a", "b")
    # the same new name twice in one batch: the later item conflicts
    assert conflict(
        db,
        space.id,
        [DomainUpdate(domain_id=a, new_domain="c"), DomainUpdate(domain_id=b, new_domain="c")],
    ) == ("b", "c")
    # an empty new name is never valid
    assert conflict(db, space.id, [DomainUpdate(domain_id=b, new_domain="")]) == ("b", "")
    assert {d.domain: d.description for d in db.list_domains(space.id)} == {"a": "", "b": "说明"}


def test_update_domains_reports_the_first_error_in_order(db, project):
    space = db.create_space(project, "s", domains=[Domain(domain="a"), Domain(domain="b")])
    by_name = ids(db, space.id)
    with pytest.raises(DomainNotFoundError) as caught:
        db.update_domains(
            space.id,
            [
                DomainUpdate(domain_id="unknown"),
                DomainUpdate(domain_id=by_name["a"], new_domain="b"),
            ],
        )
    assert caught.value.domain_id == "unknown"
    assert conflict(
        db,
        space.id,
        [
            DomainUpdate(domain_id=by_name["a"], new_domain="b"),
            DomainUpdate(domain_id="unknown"),
        ],
    ) == ("a", "b")


def test_update_domains_returns_rows_in_request_order(db, project):
    space = db.create_space(
        project, "s", domains=[Domain(domain="a"), Domain(domain="b"), Domain(domain="c")]
    )
    by_name = ids(db, space.id)
    result = db.update_domains(
        space.id,
        [
            DomainUpdate(domain_id=by_name["c"], description="三"),
            DomainUpdate(domain_id=by_name["a"], new_domain="甲"),
        ],
    )
    assert [(d.id, d.domain, d.description) for d in result] == [
        (by_name["c"], "c", "三"),
        (by_name["a"], "甲", ""),
    ]
    assert db.update_domains(space.id, []) == []


def test_delete_domains_in_use_names_the_referenced_domains(db, project):
    space = db.create_space(project, "s", domains=[Domain(domain="z")])
    db.create_domains(space.id, [Domain(domain="b"), Domain(domain="a"), Domain(domain="c")])
    by_name = ids(db, space.id)
    for name in ("a", "b", "z"):
        add_topic(db, space.id, name)
    other = db.create_space(project, "o", domains=[Domain(domain="x")])
    add_topic(db, other.id, "x")
    with pytest.raises(DomainInUseError) as caught:
        db.delete_domains(
            space.id,
            [by_name["b"], by_name["c"], by_name["a"], by_name["z"], ids(db, other.id)["x"]],
        )
    # earlier batches first, then by name; unreferenced targets and other spaces' ids left out
    assert caught.value.names == ["z", "a", "b"]
    assert sorted(names(db.list_domains(space.id))) == ["a", "b", "c", "z"]


def test_domain_writes_bump_the_space_update_time(db, project):
    space = db.create_space(project, "s", domains=[Domain(domain="a")])
    by_name = ids(db, space.id)

    def touched(write) -> bool:
        before = db.assert_spaces([space.id])[0].update_time
        write()
        return db.assert_spaces([space.id])[0].update_time > before

    assert touched(lambda: db.create_domains(space.id, [Domain(domain="a")]))  # nothing new
    assert touched(lambda: db.create_domains(space.id, [Domain(domain="b")]))
    assert touched(lambda: db.update_domains(space.id, []))
    assert touched(lambda: db.update_domains(space.id, [DomainUpdate(domain_id=by_name["a"])]))
    assert touched(lambda: db.delete_domains(space.id, ["unknown"]))
    assert touched(lambda: db.delete_domains(space.id, [ids(db, space.id)["b"]]))

    def rejected():
        with pytest.raises(DomainNotFoundError):
            db.update_domains(space.id, [DomainUpdate(domain_id="unknown")])

    assert not touched(rejected)  # a rejected batch rolls the bump back


def test_domain_methods_on_missing_space(db):
    with pytest.raises(SpaceNotFoundError):
        db.update_domains("missing", [DomainUpdate(domain_id="a", description="x")])
    with pytest.raises(SpaceNotFoundError):
        db.update_domains("missing", [])
    with pytest.raises(SpaceNotFoundError):
        db.delete_domains("missing", ["a"])
    with pytest.raises(SpaceNotFoundError):
        db.delete_domains("missing", [])
    assert db.list_domains("missing") == []


def test_full_space_and_domain_flow(db, project):
    """create/space -> list -> update -> domains CRUD -> topic blocks delete -> delete/space."""
    space = db.create_space(project, "Memmy 开发", domains=[Domain(domain="代码开发")])
    assert [s.id for s in db.assert_spaces([space.id])] == [space.id]

    # get/space and add/message validation both go through assert_spaces
    (got,) = db.assert_spaces([space.id], ["代码开发"])
    assert got.space_name == "Memmy 开发"

    updated = db.update_space(space.id, instructions="只记录工程决策")
    assert updated.instructions == "只记录工程决策"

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
    assert names(db.delete_domains(space.id, [by_name["运维"]])) == ["运维"]

    db.delete_space(space.id)
    with pytest.raises(SpaceNotFoundError):
        db.assert_spaces([space.id])
