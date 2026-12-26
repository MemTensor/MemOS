"""Message chronology in S4, including out-of-order writes to real PostgreSQL rows."""

import json

import pytest

from memos.project_memory.add_merge import prepare_merge
from tests.project_memory import test_experience_writes as pg
from tests.project_memory.test_experience_batches import Hub, action
from tests.project_memory.test_experience_revisions import change, matching_plan


add_store = pg.add_store
space = pg.space
cards = pg.cards
OLDER = "2026-11-19T03:00:00Z"
NEWER = "2026-11-19T11:00:02+08:00"
LATEST = "2026-11-19T03:00:04Z"


def publish(store, space, did, at, *replies, **kwargs):
    draft = {"chat_time": at, **kwargs.pop("draft", {})}
    changes = pg.prepare(store, space, did, *replies, draft=draft, **kwargs)
    assert not pg.write(store, changes)
    return changes["draft_entries"][did]


@pytest.mark.parametrize("operation", ["update", "refute"])
def test_older_correction_changes_historical_card_only(cards, space, operation):
    with cards.transaction() as cur:
        cur.execute("""UPDATE project_entries SET extra=jsonb_set(extra,'{item_version}','28')
                       WHERE id='X'""")
    publish(cards, space, "E32", NEWER, change(apply_steps="每批 480 行"))
    previous = pg.stored(cards)
    assert previous["extra"]["item_version"] == 29
    result = publish(
        cards,
        space,
        "E31",
        OLDER,
        change(op=operation, apply_steps="每批 490 行"),
        draft={
            "card": {
                "validation_witnessed": True,
                "status": "verified",
                "signal": "test",
                "validation": "ok",
            }
        },
    )
    current = pg.stored(cards)
    assert current["extra"]["card"]["apply_steps"] == "每批 480 行"
    assert current["extra"]["item_version"] == 29
    assert current["chat_time"] == previous["chat_time"]
    for key in ("sources", "confidence", "signal", "exp_status", "revision_id"):
        assert current["extra"][key] == previous["extra"][key]
    assert result["experience_actions"]["X"]["target_revision_id"] == "X@0"
    base, past = current["extra"]["history"]
    assert past["parent_revision_id"] == base["revision_id"]
    assert past["card"]["apply_steps"] == "每批 490 行"
    assert past["source"]["action"] == operation
    assert past["source"]["conversation_id"] == "E31"


def test_no_prior_revision_preserves_the_draft_only_if_no_other_match(cards, space):
    with cards.transaction() as cur:
        cur.execute("UPDATE project_entries SET chat_time=%s WHERE id='X'", (NEWER,))
    original = pg.stored(cards)
    result = publish(cards, space, "old", OLDER, change(why="过期"), change("Y", why="合法"))
    assert result["entries"] == ["Y"]
    assert pg.stored(cards) == original
    assert pg.stored(cards, "Y")["extra"]["card"]["why"] == "合法"
    (key,) = publish(cards, space, "repeat", OLDER, change(why="过期"))["entries"]
    assert key not in ("X", "Y")
    assert pg.stored(cards, key)["extra"]["card"]["apply_steps"] == "先查连接池上限"
    assert pg.stored(cards) == original


@pytest.mark.parametrize(
    ("conversation", "seq", "allowed"),
    [
        ("thread", 0, False),
        ("thread", 1, True),
        ("thread", 2, True),
        ("thread", None, True),
        ("other", 0, True),
    ],
)
def test_equal_times_compare_only_same_conversation_message_sequence(
    cards, space, conversation, seq, allowed
):
    publish(
        cards,
        space,
        "first",
        OLDER,
        change(why="第一条"),
        conversation_id="thread",
        draft={"message_seq": 1},
    )
    publish(
        cards,
        space,
        "second",
        "2026-11-19T11:00:00+08:00",
        change(why="另一条"),
        conversation_id=conversation,
        draft={"message_seq": seq},
    )
    extra = pg.stored(cards)["extra"]
    assert extra["card"]["why"] == ("另一条" if allowed else "第一条")
    assert extra["item_version"] == (3 if allowed else 2)
    assert extra["sources"][0]["message_seq"] == 1
    if seq == 0:
        witness = extra["sources"][-1] if allowed else extra["history"][-1]["source"]
        assert witness["message_seq"] == 0


def test_a_later_confirmation_does_not_mask_the_actual_edit_time(cards, space):
    publish(cards, space, "edit", OLDER, change(why="保留原因"))
    publish(cards, space, "confirm", LATEST, action("X"))
    publish(cards, space, "partial", NEWER, change(failed_attempt="新增失败案例"))
    row = pg.stored(cards)
    assert row["extra"]["item_version"] == 3
    assert row["extra"]["card"]["why"] == "保留原因"
    assert row["extra"]["card"]["failed_attempt"] == "新增失败案例"
    assert [s["action"] for s in row["extra"]["sources"]] == ["update", "confirm", "update"]
    assert row["chat_time"].isoformat() == LATEST.replace("Z", "+00:00")


def test_out_of_order_edits_show_only_one_as_of_revision_to_model():
    class AsOf(Hub):
        def write(self, scope, prompt, inputs, placeholders):
            (view,) = json.loads(placeholders["{{candidates}}"])
            assert view["apply_steps"] == "当时的方法"
            assert view["revision_id"] == "X@1"
            assert "history" not in view
            return super().write(scope, prompt, inputs, placeholders)

    plan = matching_plan("X")
    plan["formation"] = {"version": 1}
    for a in plan["assignments"]:
        row = a["topic"]["experiences"][0]
        row.update(
            version=3,
            time=LATEST,
            history=[
                {"time": row["time"], "version": 1, "card": change()["card"]},
                {"time": OLDER, "version": 2, "card": change(apply_steps="当时的方法")["card"]},
            ],
        )
        a["episodes"][0]["drafts"][0]["chat_time"] = NEWER
    result = prepare_merge(AsOf(lambda _: [change(apply_steps="更正的方法")]), plan)
    row = result["topics"][0]["topic"]["experiences"][0]
    assert row["version"] == 3 and row["history"][-1]["parent_revision_id"] == "X@1"


@pytest.mark.parametrize("overlap", [True, False])
def test_retry_reuses_checked_patch_on_the_earlier_snapshot_only(cards, space, overlap):
    earlier = pg.prepare(cards, space, "E31", change(why="待写入"), draft={"chat_time": OLDER})
    newer = change(why="当前原因") if overlap else change(failed_attempt="当前案例")
    publish(cards, space, "E32", NEWER, newer)
    (failure,) = pg.write(cards, earlier)
    assert failure["reason"] == "version_conflict"
    assert (failure["expected_version"], failure["actual_version"]) == (1, 2)
    retry = publish(
        cards,
        space,
        "E31",
        OLDER,
        change(why="不应再调用模型"),
        draft={
            "retry_entry_ids": ["X"],
            "required_entry_ids": ["X"],
            "experience_actions": failure["experience_actions"],
        },
    )
    assert retry["modifications"] == {"X": "X"}
    extra = pg.stored(cards)["extra"]
    assert extra["card"]["why"] == newer["card"]["why"]
    assert extra["card"]["failed_attempt"] == newer["card"]["failed_attempt"]
    assert extra["item_version"] == 2
    assert extra["history"][-1]["card"]["why"] == "待写入"


def test_older_confirmation_rebased_after_content_change_does_not_add_live_evidence(cards, space):
    earlier = pg.prepare(
        cards,
        space,
        "proof",
        {**action("X"), "confirmed_fields": ["apply_steps"]},
        draft={"chat_time": OLDER},
    )
    publish(cards, space, "latest", NEWER, change(why="新内容"))
    latest = pg.stored(cards)
    assert not pg.write(cards, earlier)
    row = pg.stored(cards)
    assert row["extra"]["sources"] == latest["extra"]["sources"]
    assert row["extra"]["confidence"] == latest["extra"]["confidence"]
    assert row["extra"]["card"] == latest["extra"]["card"]
    assert row["extra"]["history"][-1]["source"]["action"] == "confirm"


def test_older_shared_edit_cannot_leak_into_other_topic_or_replace_current_card(cards, space):
    pg.share(cards)
    publish(cards, space, "later", NEWER, change(why="两个项目通用"), topics="AB")
    publish(cards, space, "earlier", OLDER, change(why="旧版仅适用 A"))
    a, b = (pg.under(cards, tid)["extra"] for tid in "AB")
    assert a["card"] == b["card"]
    assert a["sources"] == b["sources"]
    assert a["item_version"] == b["item_version"] == 2
    assert a["history"][:-1] == b["history"]
    assert a["history"][-1]["card"]["why"] == "旧版仅适用 A"


def test_older_explicit_add_still_inserts_a_separate_card(cards, space):
    publish(cards, space, "later", NEWER, change(why="保留"))
    before = pg.stored(cards)
    result = publish(cards, space, "earlier", OLDER, action(None, "add"), draft={"message_seq": 7})
    (key,) = result["entries"]
    assert key not in ("X", "Y")
    assert pg.stored(cards) == before
    assert pg.stored(cards, key)["extra"]["sources"][0]["message_seq"] == 7


@pytest.mark.parametrize("from_ref", [True, False])
@pytest.mark.parametrize("formation", [True, False])
def test_same_time_drafts_follow_message_order_before_the_model_sees_them(from_ref, formation):
    plan = matching_plan("X")
    plan["entry_routes"] = {"aa": ["A", "B"], "zz": ["A", "B"]}
    if formation:
        plan["formation"] = {"version": 1}
    for assignment in plan["assignments"]:
        ep = assignment["episodes"][0]
        original = ep["drafts"][0]
        ep["drafts"] = []
        for seq, did in [(1, "aa"), (0, "zz")]:
            draft = {**original, "draft_id": did}
            if from_ref:
                draft["source_refs"] = [{**original["source_refs"][0], "message_seq": seq}]
            else:
                draft["message_seq"] = seq
            ep["drafts"].append(draft)
    edits = iter([change(why="原因"), change(failed_attempt="补充失败案例")])
    result = prepare_merge(Hub(lambda _: [next(edits)]), plan)
    row = result["topics"][0]["topic"]["experiences"][0]
    assert [s["message_seq"] for s in row["sources"]] == [0, 1]
    assert row["version"] == 3
    assert row["card"]["why"] == "原因"
    assert row["card"]["failed_attempt"] == "补充失败案例"


def test_batch_keeps_other_conversations_and_unknown_sequences_in_place():
    from memos.project_memory.merge_experience import _ordered_drafts

    work = {}
    for did, conversation, seq in [
        ("later", "A", 8),
        ("other", "B", 0),
        ("unknown", "A", None),
        ("first", "A", 2),
    ]:
        work[did] = (
            {"conversation_id": conversation},
            {"draft_id": did, "chat_time": OLDER, "message_seq": seq, "source_refs": [{}]},
        )
    assert [d["draft_id"] for _, d in _ordered_drafts(work)] == [
        "first",
        "other",
        "unknown",
        "later",
    ]


@pytest.mark.parametrize("action_type", ["confirm", "update"])
@pytest.mark.parametrize("same_time", [True, False])
def test_late_witness_cannot_replace_a_newer_verified_result(cards, space, action_type, same_time):
    def witnessed(text, seq):
        return {
            "message_seq": seq,
            "card": {
                "validation": text,
                "validation_witnessed": True,
                "status": "verified",
                "signal": "test",
            },
        }

    publish(cards, space, "start", OLDER, change(why="已确认的原因"))
    publish(
        cards,
        space,
        "newest",
        LATEST,
        action("X"),
        conversation_id="thread",
        draft=witnessed("全量成功", 1),
    )
    edit = (
        action("X")
        if action_type == "confirm"
        else change(failed_attempt="失败案例", validation="初步成功")
    )
    publish(
        cards,
        space,
        "late",
        LATEST if same_time else NEWER,
        edit,
        conversation_id="thread",
        draft=witnessed("初步成功", 0),
    )
    extra = pg.stored(cards)["extra"]
    assert extra["last_supported_at"] == LATEST
    assert extra["card"]["validation"] == "全量成功"
    assert extra["card"]["why"] == "已确认的原因"
    if action_type == "update":
        assert extra["card"]["failed_attempt"] == "失败案例"
    assert [s["conversation_id"] for s in extra["sources"]] == ["start", "thread", "thread"]
