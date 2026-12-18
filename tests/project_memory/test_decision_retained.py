"""Partial Decision replacement keeps the original evidence and verifies the change evidence."""

from copy import deepcopy
from unittest.mock import Mock

import pytest

from memos.project_memory.add_index import index_changeset
from memos.project_memory.add_merge import VersionConflictError
from memos.project_memory.decision_retained import materialize_retained, validate_partials
from memos.project_memory.decision_status import _statement, apply_status, judge_batch
from memos.project_memory.judge import Answer, ModelError


def _case():
    old = {
        "id": "D1",
        "status": 0,
        "content": "All APIs have a 30 second timeout.",
        "quote": "所有接口超时 30 秒，周报需附统计。",
        "chat_time": "2026-01-01T00:00:00Z",
        "version": 4,
        "parent_decision_id": None,
        "user_ids": ["author"],
    }
    new = {
        "id": "D2",
        "content": "Payment APIs have a 60 second timeout.",
        "quote": "团队决定，支付接口超时改为 60 秒。",
        "chat_time": "2026-01-02T00:00:00Z",
    }
    updates = {
        "D1": {"status": 1, "target_id": "D2", "reason": "New payment timeout."},
        "D2": {"status": 0, "target_id": None, "reason": "New payment timeout."},
    }
    split = {
        "old_id": "D1",
        "replaced_by": ["D2"],
        "retained": [
            {
                "ref": "R1",
                "content": "Non-payment APIs retain the 30-second timeout.",
                "old_quote": "所有接口超时 30 秒",
                "change_quotes": [{"id": "D2", "quote": "支付接口超时改为 60 秒"}],
            },
        ],
    }
    return old, new, updates, split


def _actions(updates):
    return [
        {
            "id": key,
            "action": ("active", "archived", "conflict")[row["status"]],
            "target_id": row["target_id"],
            "reason": row["reason"],
        }
        for key, row in updates.items()
    ]


def _reject_retained(old, new, updates, split):
    """A semantically wrong remainder must reach the judge with the cited spans."""
    hub = Mock()
    hub.write.return_value = {
        "actions": _actions(updates),
        "partial_replacements": [split],
    }
    hub.judge.return_value = {"D1": Answer("D1", "no")}
    parts = {}
    with pytest.raises(ModelError, match="verify retained scope"):
        judge_batch(hub, [old], [new], retained=parts)
    assert not parts and hub.judge.call_count == 2
    scope, state, questions = hub.judge.call_args.args
    assert scope == "dec.retained" and set(questions) == {"D1"}
    candidate = split["retained"][0]
    assert state["D1"]["retained"] == [
        {k: candidate[k] for k in ("content", "old_quote", "change_quotes")}
    ]
    return state["D1"]


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("ref", "D2"),
        ("ref", ""),
        ("old_quote", "所有接口超时 99 秒"),
        ("old_quote", " "),
        ("change_quotes", []),
        ("change_quotes", [{"id": "D2", "quote": "所有接口超时 30 秒"}]),
        ("change_quotes", [{"id": "D1", "quote": "所有接口超时 30 秒"}]),
        ("change_quotes", [{"id": "D2", "quote": " "}]),
        ("change_quotes", [None]),
        ("content", "Use exports/invented for other endpoints."),
        ("content", "All APIs have a 30 second timeout."),
        ("content", "Payment APIs have a 60 second timeout."),
        ("content", ""),
        ("content", "bogus " * 1024),
        ("content", "NUL\x00"),
        ("status", 0),
    ],
)
def test_invalid_retained_rows_are_rejected(field, bad):
    old, new, updates, split = _case()
    split["retained"][0][field] = bad
    with pytest.raises(ModelError):
        validate_partials([split], [old], [new], updates)


@pytest.mark.parametrize(
    "bad",
    [
        {"old_id": "D2"},
        {"old_id": "MISSING"},
        {"old_id": []},
        {"replaced_by": ["D1"]},
        {"replaced_by": ["D2", "D2"]},
        {"replaced_by": []},
        {"replaced_by": ["D2", None]},
        {"retained": []},
        {"retained": [None]},
    ],
)
def test_invalid_replacement_is_rejected(bad):
    old, new, updates, split = _case()
    with pytest.raises(ModelError):
        validate_partials([{**split, **bad}], [old], [new], updates)


def test_witnesses_require_a_unique_retirement_and_visible_adoption():
    old, new, updates, split = _case()
    assert validate_partials([], [old], [new], updates) == {}
    for raw in (None, {}, [split, split], [None]):
        with pytest.raises(ModelError):
            validate_partials(raw, [old], [new], updates)
    for invalid in ({"status": 2}, {"effective_time": "2026-01-03T00:00:00Z"}):
        with pytest.raises(ModelError):
            validate_partials([split], [{**old, **invalid}], [new], updates)
    with pytest.raises(ModelError):
        validate_partials([split], [old], [new], {"D2": updates["D2"]})
    updates["D2"]["status"] = 2
    with pytest.raises(ModelError):
        validate_partials([split], [old], [new], updates)


def test_multiscope_retention_is_stable_across_ref_and_input_order():
    old, payment, updates, split = _case()
    search = dict(payment, id="D3", content="Search timeout 15s.", quote="查询接口超时 15 秒")
    updates["D3"] = dict(updates["D2"])
    split["replaced_by"].append("D3")
    row = split["retained"][0]
    row["content"] = "All other APIs retain the 30-second timeout."
    with pytest.raises(ModelError):
        validate_partials([split], [old], [payment, search], updates)
    row["change_quotes"].append({"id": "D3", "quote": "查询接口超时 15 秒"})
    snapshot = {"old": (0, None, 4)}
    rows = {"pay": payment, "search": search}

    def make(ref, space="project"):
        row["ref"] = ref
        out = validate_partials([split], [old], [payment, search], updates)
        labels = {"D1": "old", "D2": "pay", "D3": "search"}
        saved = materialize_retained(space, out, labels, snapshot, rows)
        assert list(saved) == [labels[ref]]
        return saved

    saved = make("R1")
    split["replaced_by"].reverse()
    row["change_quotes"].reverse()
    assert saved == make("R2")
    assert saved.keys() != make("R1", "another").keys()
    snapshot["old"] = (0, None, 5)
    assert saved.keys() != make("R1").keys()


@pytest.mark.parametrize("host", ["10.0.0.9", "1.2.3", "42"])
def test_retained_judge_receives_the_exact_evidence_for_a_numeric_exception(host):
    old, new, updates, split = _case()
    old["quote"] = old["content"] = "All hosts use a half-minute timeout."
    new["quote"] = new["content"] = f"Host {host} uses a 60 second timeout."
    item = split["retained"][0]
    item.update(
        content=f"All hosts except {host} time out after 30 seconds.",
        old_quote=old["quote"],
        change_quotes=[{"id": new["id"], "quote": new["quote"]}],
    )
    hub = Mock()
    hub.write.return_value = {
        "actions": _actions(updates),
        "partial_replacements": [split],
    }
    hub.judge.return_value = {"D1": Answer("D1", "yes")}
    parts = {}
    judge_batch(hub, [old], [new], retained=parts)
    hub.write.assert_called_once()
    hub.judge.assert_called_once()
    scope, state, questions = hub.judge.call_args.args
    assert scope == "dec.retained" and set(questions) == {"D1"}
    assert state["D1"]["retained"] == [
        {k: item[k] for k in ("content", "old_quote", "change_quotes")}
    ]
    assert parts["R1"]["content"] == item["content"]


def test_two_unchanged_clauses_are_kept_separately():
    old, new, updates, split = _case()
    old["content"] = old["quote"] = "Use HTTPS, wait 30 seconds, and retry 3 times."
    row = split["retained"][0]
    row.update(content="Use HTTPS.", old_quote="Use HTTPS")
    split["retained"].append(
        dict(row, ref="R2", content="Retry 3 times.", old_quote="retry 3 times")
    )
    valid = validate_partials([split], [old], [new], updates)
    assert set(valid) == {"R1", "R2"}
    split["retained"].append(dict(row, ref="R3"))
    with pytest.raises(ModelError):
        validate_partials([split], [old], [new], updates)


@pytest.mark.parametrize(
    "content",
    [
        "Non-payment APIs time out after 60 seconds.",
        "Non-payment APIs time out after 30 minutes.",
        "Non-payment APIs time out after 30.",
        "非支付接口的超时时间为 60 秒。",
        "非支付接口的超时时间为 30 分钟。",
        "Non-payment APIs use 30 seconds, with a second timeout of 60 seconds.",
        "Except for client 42, endpoints wait 60 seconds.",
        "Except for client 42, endpoints wait 42 seconds.",
    ],
)
def test_retained_judge_can_reject_substituted_measurements(content):
    old, new, updates, split = _case()
    new["quote"] = "For client 42, payment timeout is 60 seconds."
    split["retained"][0].update(
        content=content, change_quotes=[{"id": "D2", "quote": new["quote"]}]
    )
    _reject_retained(old, new, updates, split)


@pytest.mark.parametrize(
    ("previous", "change", "kept", "wrong"),
    [
        ("All tiers allow 5 GB.", "Tier 2 allows 12 GB.", "5 GB", "12 GB"),
        ("All tiers allow 5 MB.", "Tier 2 allows 12 MB.", "5 MB", "5 Mb"),
        ("Use 10.0.0.1.", "Tier 9 uses 10.0.0.9.", "10.0.0.1", "10.0.0.9"),
        ("Sample 1/10.", "Tier 9 samples 1/90.", "1/10", "1/90"),
        ("Discount is 7.5%.", "Branch 8 gets 15%.", "7.5%", "7.5 days"),
        ("Retry 3 times.", "Job 6 retries 4 times.", "3 times", "4 times"),
        ("超时 30 秒", "client 42 has 60 seconds.", "30-second timeout", "30 hours"),
        ("応答時間は 30 秒", "client 42 has 60 seconds.", "30 s", "60 s"),
    ],
)
def test_retained_judge_can_distinguish_values_from_numeric_scope(previous, change, kept, wrong):
    old, new, updates, split = _case()
    old["content"] = old["quote"] = previous
    new["content"] = new["quote"] = change
    scope = " ".join(change.split()[:2])
    row = split["retained"][0]
    row.update(
        content=f"Except for {scope}, use {kept}.",
        old_quote=previous,
        change_quotes=[{"id": "D2", "quote": change}],
    )
    assert validate_partials([split], [old], [new], updates)["R1"]["content"] == row["content"]
    row["content"] = f"Except for {scope}, use {wrong}."
    _reject_retained(old, new, updates, split)


def test_retained_judge_sees_which_old_clause_was_cited():
    old, new, updates, split = _case()
    old["content"] += " Post updates every 15 minutes."
    old["quote"] += "每 15 分钟提交一次。"
    split["retained"][0]["content"] = "Non-payment APIs time out after 15 seconds."
    _reject_retained(old, new, updates, split)


def test_new_value_in_retained_clause_uses_the_existing_correction_path():
    old, new, updates, split = _case()
    old["parent_decision_id"] = None
    changes = _actions(updates)
    invalid = deepcopy(split)
    invalid["retained"][0]["content"] = "Non-payment APIs time out after 60 seconds."
    hub = Mock()
    hub.judge.side_effect = [{"D1": Answer("D1", verdict)} for verdict in ("no", "yes")]
    hub.write.side_effect = [
        {"actions": changes, "partial_replacements": [item]} for item in (invalid, split)
    ]
    parts = {}
    judge_batch(hub, [old], [new], retained=parts)
    assert hub.write.call_count == 2
    assert hub.judge.call_count == 2
    assert "verify retained scope" in hub.write.call_args.args[2]["validation_error"]
    assert parts["R1"]["content"] == split["retained"][0]["content"]


@pytest.mark.parametrize(
    ("scope", "ungrounded"),
    [("/v2/pay", "/v3/pay"), ("client 42", "client 43"), ("API23", "API24")],
)
def test_excluded_identifiers_need_a_verified_change_quote(scope, ungrounded):
    old, new, updates, split = _case()
    change = f"Set {scope} timeout to 60 seconds."
    new.update(content=change, quote=f"{change} Release 99 is ready.")
    row = split["retained"][0]
    row["change_quotes"][0]["quote"] = change
    row["content"] = f"Except for {scope}, APIs time out after 30 seconds."
    assert validate_partials([split], [old], [new], updates)["R1"]["content"] == row["content"]
    row["content"] = f"Except for {ungrounded}, APIs time out after 30 seconds."
    if scope == "client 42":
        _reject_retained(old, new, updates, split)
    else:
        with pytest.raises(ModelError, match="identifier"):
            validate_partials([split], [old], [new], updates)
    row["content"] = f"Except for {scope}, APIs time out after 99 seconds."
    _reject_retained(old, new, updates, split)


@pytest.mark.parametrize("phase", ["plan", "commit"])
def test_second_split_checks_identifiers_and_passes_prior_exclusions_to_judge(phase):
    old, new, updates, split = _case()
    old.update(
        content="Except for client 42, APIs time out after 30 seconds.",
        retained_history=[
            {"change_quotes": [{"id": "D0", "quote": "Client 42 now uses 15 seconds."}]}
        ],
    )
    new["quote"] = new["content"] = "Client 51 now uses 60 seconds."
    row = split["retained"][0]
    row["change_quotes"][0]["quote"] = new["quote"]
    kept = "Except for clients 42 and 51, APIs time out after 30 seconds."

    def verify(prior, content=kept):
        row["content"] = content
        source = _statement(prior) if phase == "plan" else prior
        return validate_partials([split], [source], [new], updates)

    assert verify(old)["R1"]["content"] == kept
    with pytest.raises(ModelError, match="identifier"):
        verify(old, kept + " Also exclude API99.")
    for invalid in (
        kept.replace("42", "99"),
        kept.replace("42", "15"),
        kept.replace("30 seconds", "42 seconds"),
        kept.replace("30 seconds", "60 seconds"),
        kept.replace("30 seconds", "30 minutes"),
        kept + " Wait 42 seconds.",
    ):
        row["content"] = invalid
        state = _reject_retained(_statement(old), new, updates, split)
        assert state["original"]["previous_changes"] == ["Client 42 now uses 15 seconds."]
        assert state["replacements"][0]["quote"] == new["quote"]


@pytest.mark.parametrize(
    "content",
    [
        "All service endpoints in this project other than payment service endpoints "
        "must keep their current timeout unchanged.",
        "Non-payment endpoints keep their current timeout.",
        "The timeout for non-payment endpoints stays the same.",
        "For all endpoints besides payment, set the timeout as before.",
        "Except for client 42, timeouts remain unchanged.",
        "除支付接口外，其余服务接口超时保持不变。",
        "其他服务接口沿用原有超时设置。",
    ],
)
def test_retained_judge_can_require_explicit_old_values(content):
    old, new, updates, split = _case()
    old["content"] = old["quote"] = (
        "All service endpoints in this project must use a timeout of 30 seconds."
    )
    new["content"] = new["quote"] = (
        "From now on, only payment service endpoints must use a timeout of 60 seconds. "
        "The other endpoints must keep their current timeout."
    )
    if "42" in content:
        new["content"] = new["quote"] = "Set client 42's timeout to 60 seconds."
    row = split["retained"][0]
    row.update(
        content=content, old_quote=old["quote"], change_quotes=[{"id": "D2", "quote": new["quote"]}]
    )
    _reject_retained(old, new, updates, split)


@pytest.mark.parametrize(
    ("quote", "content"),
    [
        ("30 seconds", "The timeout for non-payment endpoints stays unchanged at 30 seconds."),
        ("30 seconds", "Non-payment endpoints retain the existing 30-second timeout."),
        ("30 seconds", "除支付外，超时时间保持 30 秒不变。"),
        ("Use HTTPS", "For all endpoints, the requirement to use HTTPS remains unchanged."),
        ("Use HTTPS", "All endpoints must keep using HTTPS."),
    ],
)
def test_explicit_retained_terms_can_describe_continuity(quote, content):
    old, new, updates, split = _case()
    old["content"] = old["quote"] = "Use HTTPS and set a timeout of 30 seconds for every endpoint."
    split["retained"][0].update(content=content, old_quote=quote)
    assert validate_partials([split], [old], [new], updates)["R1"]["content"] == content


def _plan(*, narrowed=False):
    old, new, updates, split = _case()
    if narrowed:
        old["content"] = "Non-search APIs have a 30 second timeout."
        old["effective_time"] = "2026-01-01T18:00:00Z"
        split["retained"][0]["content"] = (
            "Except for payment and search, APIs time out after 30 seconds."
        )
    retained = validate_partials([split], [old], [new], updates)
    labels = {"D1": "D1", "D2": "D2"}
    snapshot = {"D1": (0, None, 4)}
    draft = {
        "draft_id": "draft",
        "content": new["content"],
        "quote": new["quote"],
        "kind": "decision",
        "authors": ["member"],
        "chat_time": new["chat_time"],
        "source_refs": [{"message_id": "M2"}],
    }
    new.update(
        episode_id="E2",
        draft_id="draft",
        source_message=new["quote"],
        user_ids=["member"],
        author_name="member",
        author_role=None,
        topic_ids=["T2"],
        extra={
            "sources": [{"author_name": "member", "quote": new["quote"], "message_id": "M2"}],
            "source_refs": draft["source_refs"],
        },
    )
    rows = {"D2": new}
    saved = materialize_retained("space", retained, labels, snapshot, rows)
    batch = {"snapshot": snapshot, "rows": rows, "updates": updates, "retained": saved}
    return old, batch, {"E2": {"drafts": [draft]}}


def test_retained_vector_uses_final_text():
    _, batch, _ = _plan()
    hit = next(iter(batch["retained"].values()))
    embed = Mock(side_effect=lambda texts: [[1, 2] for _ in texts])
    result = index_changeset(
        {"topics": [{"topicless": True, "topic": {}}], "decision_batch": batch},
        embed,
        2,
    )
    assert hit["content"] in embed.call_args.args[0]
    assert next(iter(result["decision_batch"]["retained"].values()))["embedding"]
    assert "embedding" not in hit


def _cursor(old):
    source = {"message_id": "M1", "author_name": "Original", "quote": old["quote"]}
    extra = {
        "sources": [source],
        "anchor_keys": ["K"],
        "source_refs": [{"message_id": "M1"}],
        "scope_from": "previous",
        "scope_quote": "All APIs",
        "retained_history": [
            {
                "old_id": "ancient",
                "old_quote": "所有接口超时 30 秒",
                "change_quotes": [{"id": "D0", "quote": "查询接口超时 15 秒"}],
            },
        ],
    }
    cur = Mock()
    cur.rowcount = 1
    # No confirmation replays, then the locked snapshot and the full retained parent.
    cur.fetchall.side_effect = [[], [old], [dict(old, extra=extra, topic_ids=["T1"])]]
    return cur


def test_commit_rechecks_witnesses_and_keeps_earlier_derivation(monkeypatch):
    old, batch, scoped = _plan(narrowed=True)
    cur = _cursor(old)
    monkeypatch.setattr("memos.project_memory.decision_status.json_value", lambda obj: obj)
    apply_status(cur, "space", batch, {"T2": "topic2"}, scoped)
    writes = [
        c.args[1] for c in cur.execute.call_args_list if "INSERT INTO project_entries" in c.args[0]
    ]
    kept = next(w for w in writes if w[0] in batch["retained"])
    assert kept[2:5] == (["T1"], 0, None)
    assert kept[6:8] == (old["chat_time"], old["user_ids"])
    extra = kept[8]
    assert extra["sources"][0] == {
        "message_id": "M1",
        "author_name": "Original",
        "quote": old["quote"],
    }
    assert extra["scope_quote"] == "All APIs" and extra["anchor_keys"] == ["K"]
    assert extra["retained_from"] == "D1"
    assert extra["old_quote"] == "所有接口超时 30 秒"
    assert extra["change_quotes"][0]["id"] == "D2"
    assert extra["change_quotes"][0]["quote"] == "支付接口超时改为 60 秒"
    assert extra["change_quotes"][0]["source"]["quote"] == batch["rows"]["D2"]["quote"]
    assert extra["change_quotes"][0]["source"]["message_id"] == "M2"
    assert extra["retained_history"][0]["old_id"] == "ancient"
    assert extra["retained_history"][-1]["old_id"] == "D1"
    assert extra["effective_time"] == batch["rows"]["D2"]["chat_time"]
    assert "source_message" not in extra
    reloaded = _statement(
        {
            **old,
            "id": kept[0],
            "content": kept[5],
            "quote": extra["sources"][0]["quote"],
            "retained_history": extra["retained_history"],
            "effective_time": extra["effective_time"],
        }
    )
    assert reloaded["quote"] == old["quote"]
    assert reloaded["previous_changes"] == ["查询接口超时 15 秒", "支付接口超时改为 60 秒"]
    archived = next(c.args[1] for c in cur.execute.call_args_list if "SET status=" in c.args[0])
    assert archived[2]["partial_replacement"] == {"replaced_by": ["D2"], "retained_ids": [kept[0]]}


@pytest.mark.parametrize(
    "field", ["content", "old_quote", "target", "source", "message_id", "quote"]
)
def test_commit_rejects_changed_plan(field):
    old, batch, scoped = deepcopy(_plan())
    cur = _cursor(old)
    row = next(iter(batch["retained"].values()))
    if field == "target":
        batch["updates"]["D1"]["target_id"] = "oops"
    elif field == "source":
        old["quote"] = "new text at same timestamp"
    elif field in ("message_id", "quote"):
        batch["rows"]["D2"]["extra"]["sources"][0][field] = "altered"
    else:
        row[field] = "tampered"
    with pytest.raises(VersionConflictError):
        apply_status(cur, "space", batch, {"T2": "topic2"}, scoped)
    assert not any("INSERT INTO" in c.args[0] for c in cur.execute.call_args_list)


@pytest.mark.parametrize(
    ("replacement", "wrong"),
    [
        ("Payment APIs have a 60 second timeout.", "Payment APIs retain the 30-second timeout."),
        ("支付接口超时改为 60 秒。", "支付接口超时保持 30 秒。"),
    ],
)
def test_retained_judge_can_reject_repeating_the_changed_scope(replacement, wrong):
    old, new, updates, split = _case()
    new["content"] = replacement
    split["retained"][0]["content"] = wrong
    _reject_retained(old, new, updates, split)


@pytest.mark.parametrize("verdict", ["no", "unsure", None])
def test_unconfirmed_scope_never_publishes_even_on_retry(verdict):
    old, new, updates, split = _case()
    split["retained"][0]["content"] = "Checkout endpoints must time out after 30 seconds."
    hub = Mock()
    hub.write.return_value = {
        "actions": _actions(updates),
        "partial_replacements": [split],
    }
    hub.judge.return_value = {"D1": Answer("D1", verdict)} if verdict else {}
    parts = {}
    with pytest.raises(ModelError, match="scope"):
        judge_batch(hub, [old], [new], retained=parts)
    assert not parts
    assert hub.write.call_count == 2
    assert "scope" in hub.write.call_args.args[2]["validation_error"]


def test_scope_review_accepts_only_the_corrected_plan():
    old, new, updates, split = _case()
    invalid = deepcopy(split)
    invalid["retained"][0]["content"] = "Internal APIs have a 30 second timeout."
    hub = Mock()
    hub.write.side_effect = [
        {"actions": _actions(updates), "partial_replacements": [item]} for item in (invalid, split)
    ]
    hub.judge.side_effect = [{"D1": Answer("D1", "no")}, {"D1": Answer("D1", "yes")}]
    parts = {}
    judge_batch(hub, [old], [new], retained=parts)
    assert parts["R1"]["content"] == split["retained"][0]["content"]
    scope, state, questions = hub.judge.call_args.args
    assert scope == "dec.retained" and set(questions) == {"D1"}
    assert state["D1"]["original"]["quote"] == old["quote"]
    assert state["D1"]["replacements"][0]["quote"] == new["quote"]


def test_retry_cannot_discard_an_unverified_remainder():
    old, new, updates, split = _case()
    hub = Mock()
    hub.write.side_effect = [
        {"actions": _actions(updates), "partial_replacements": groups} for groups in ([split], [])
    ]
    hub.judge.return_value = {"D1": Answer("D1", "unsure")}
    parts = {}
    with pytest.raises(ModelError, match="scope"):
        judge_batch(hub, [old], [new], retained=parts)
    assert parts == {}
