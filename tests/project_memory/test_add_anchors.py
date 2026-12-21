"""Anchors as GitHub Copilot Memory-style citations: observed evidence, never verified by Add."""

from __future__ import annotations

import hashlib
import json

from memos.project_dbs.postgres_writer import merge_anchors
from memos.project_memory.add_evidence import collect_anchors


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _call(name: str, **arguments) -> dict:
    return {"function": {"name": name, "arguments": json.dumps(arguments)}}


def _row(mid, role, content="", calls=None):
    return {"message_id": mid, "role": role, "content": content, "tool_calls": calls,
            "conversation_key": "chat", "origin_task_id": "task"}  # fmt: skip


MESSAGES = [
    _row("log", "tool", "commit 1a2b3c4d5e6f\nAuthor: someone"),
    _row("ask", "user", "Please look at src/cache.py before editing."),
    _row(
        "edit",
        "assistant",
        calls=[
            _call(
                "Edit",
                file_path="src/cache.py",
                old_string="ttl = 5",
                new_string="ttl = 30",
                start_line=42,
            ),
            _call("Read", file_path="src/pool.py", offset=120),
            _call("Write", file_path="docs/notes.md", content="# Notes\n"),
        ],
    ),  # fmt: skip
    _row("status", "tool", "On branch feature/cache-ttl\nnothing to commit"),
    _row("later", "assistant", calls=[_call("Edit", path="src/late.py", new_str="x = 1")]),
]


def _by(anchors, message_id, path):
    return next(
        a for a in anchors if a["source_refs"][0]["message_id"] == message_id and a["path"] == path
    )


def test_every_anchor_starts_unchecked_with_a_key():
    anchors = collect_anchors(MESSAGES)
    assert anchors
    for anchor in anchors:
        assert anchor["validation"] == "unchecked"
        assert anchor["checked_at"] is None
        assert (anchor["confirm_count"], anchor["contradict_count"]) == (0, 0)
        assert anchor["key"] == f"path:{anchor['path']}"


def test_tool_arguments_give_strength_line_and_snippet_hash():
    from copy import deepcopy

    rows = deepcopy(MESSAGES)
    for i, call in enumerate(rows[2]["tool_calls"]):
        call["id"] = str(i)
        rows.append({**_row(f"result-{i}", "tool", '{"exit_code":0}'), "tool_call_id": str(i)})
    anchors = collect_anchors(rows)
    edit = _by(anchors, "edit", "src/cache.py")
    assert (edit["strength"], edit["change_kind"]) == ("strong", "modified")
    assert (edit["line_hint"], edit["snippet_sha256"]) == (42, _sha("ttl = 30"))
    read = _by(anchors, "edit", "src/pool.py")
    assert (read["strength"], read["line_hint"], read["snippet_sha256"]) == ("strong", 120, None)
    write = _by(anchors, "edit", "docs/notes.md")
    assert (write["line_hint"], write["snippet_sha256"]) == (None, _sha("# Notes\n"))
    late = _by(anchors, "later", "src/late.py")
    assert late["snippet_sha256"] == _sha("x = 1")


def test_a_prose_mention_is_weak_without_hints():
    mention = _by(collect_anchors(MESSAGES), "ask", "src/cache.py")
    assert (mention["strength"], mention["change_kind"]) == ("weak", "mention")
    assert (mention["line_hint"], mention["snippet_sha256"]) == (None, None)


def test_the_branch_or_commit_seen_in_the_conversation_is_recorded():
    anchors = collect_anchors(MESSAGES)
    # The latest ref at or before the observation; a later edit sees the branch.
    assert _by(anchors, "ask", "src/cache.py")["observed_ref"] == "commit:1a2b3c4d5e6f"
    assert _by(anchors, "edit", "src/cache.py")["observed_ref"] == "commit:1a2b3c4d5e6f"
    assert _by(anchors, "later", "src/late.py")["observed_ref"] == "branch:feature/cache-ttl"
    # Without any ref before it, the first one seen later is used; none at all leaves it unset.
    alone = collect_anchors(MESSAGES[1:])
    assert _by(alone, "ask", "src/cache.py")["observed_ref"] == "branch:feature/cache-ttl"
    assert _by(collect_anchors(MESSAGES[1:2]), "ask", "src/cache.py")["observed_ref"] is None


def test_unparsable_arguments_leave_the_hints_unset():
    broken = _row("b", "assistant", calls=[{"function": {"name": "Edit",
                  "arguments": '{"file_path": "src/a.py", "line": "x"'}}])  # fmt: skip
    (anchor,) = collect_anchors([broken])
    assert (anchor["path"], anchor["line_hint"], anchor["snippet_sha256"]) == (
        "src/a.py", None, None
    )  # fmt: skip


# ---------- Only a resolvable repository path is an anchor ----------
def _paths(anchors):
    return [anchor["path"] for anchor in anchors]


def test_a_documentation_url_is_not_a_path():
    row = _row("u", "assistant", "See https://docs.pytest.org/en/stable/deprecations.html#x")
    assert collect_anchors([row]) == []
    # A URL that carries a query string is rejected whole, not just up to the '?'.
    query = _row("q", "assistant", "open https://example.com/a/b.py?ref=main")
    assert collect_anchors([query]) == []


def test_a_diff_header_drops_the_a_and_b_prefix():
    row = _row("d", "tool", "diff --git a/src/click/exceptions.py b/src/click/exceptions.py")
    assert set(_paths(collect_anchors([row]))) == {"src/click/exceptions.py"}
    unified = _row("u", "tool", "--- a/src/click/core.py\n+++ b/src/click/core.py\n@@ -1,2 +1,2 @@")
    assert set(_paths(collect_anchors([unified]))) == {"src/click/core.py"}


def test_a_diff_header_behind_a_line_number_still_drops_the_prefix():
    """回归：`grep -n` 给行号后，`3:--- a/x` 不再位于行首，前缀仍要剥掉。"""
    row = _row("g", "tool", "[输出]\n3:--- a/src/jinja2/env.py\n4:+++ b/src/jinja2/env.py")
    assert set(_paths(collect_anchors([row]))) == {"src/jinja2/env.py"}


def test_a_relative_path_outside_a_diff_header_keeps_its_first_segment():
    row = _row("p", "user", "the fixture under a/fixtures.py is stale")
    assert _paths(collect_anchors([row])) == ["a/fixtures.py"]


def test_a_version_number_is_not_a_path():
    assert collect_anchors([_row("v", "assistant", "Version 8.1.8 fixes the alignment.")]) == []
    (anchor,) = collect_anchors(
        [_row("s", "assistant", calls=[_call("Read", file_path="src/cache.py", line=42)])]
    )
    assert anchor["path"] == "src/cache.py"
    assert collect_anchors([_row("n", "assistant", calls=[_call("Read", file_path="8.1.8")])]) == []


def test_a_bare_file_name_needs_a_directory_prefix_or_a_code_extension():
    only_bare = [_row("t", "assistant", calls=[_call("Read", file_path="Makefile")])]
    assert collect_anchors(only_bare) == []
    in_dir = [_row("t", "assistant", calls=[_call("Read", file_path="src/Makefile")])]
    assert _paths(collect_anchors(in_dir)) == ["src/Makefile"]
    with_ext = [_row("t", "assistant", calls=[_call("Read", file_path="setup.py")])]
    assert _paths(collect_anchors(with_ext)) == ["setup.py"]


# ---------- Topic anchors merge by key ----------
def _anchor(observation, key, **extra):
    return {"observation_id": observation, "key": key, "kind": "file", "strength": "weak",
            "source_refs": [{"message_id": observation, "source_path": "/content", "start": 0,
                             "end": 1}], "line_hint": None, "snippet_sha256": None,
            "observed_ref": None, "validation": "unchecked", "checked_at": None,
            "confirm_count": 0, "contradict_count": 0, **extra}  # fmt: skip


def test_topic_anchors_are_a_union_by_key():
    stored = [_anchor("o1", "path:a.py"), _anchor("o2", "path:b.py")]
    added = [_anchor("o3", "path:a.py", strength="strong", line_hint=7), _anchor("o4", "path:c.py")]
    merged = merge_anchors(stored, added)
    assert [a["key"] for a in merged] == ["path:a.py", "path:b.py", "path:c.py"]
    first = merged[0]
    assert first["observation_id"] == "o1" and first["observation_ids"] == ["o1", "o3"]
    assert (first["strength"], first["line_hint"]) == ("strong", 7)
    assert [ref["message_id"] for ref in first["source_refs"]] == ["o1", "o3"]
    # Merging the same observations again changes nothing.
    assert merge_anchors(merged, added) == merged
    # The set of keys and observations does not depend on the order of the writers.
    other = merge_anchors(merge_anchors([], added), stored)
    assert {a["key"]: set(a.get("observation_ids") or [a["observation_id"]]) for a in other} == {
        a["key"]: set(a.get("observation_ids") or [a["observation_id"]]) for a in merged
    }


def test_merging_keeps_a_readers_verification():
    checked = _anchor("o1", "path:a.py", validation="confirmed", confirm_count=2,
                      checked_at="2026-12-01T00:00:00+00:00")  # fmt: skip
    (merged,) = merge_anchors([checked], [_anchor("o2", "path:a.py")])
    assert (merged["validation"], merged["confirm_count"]) == ("confirmed", 2)
    (reverse,) = merge_anchors([_anchor("o2", "path:a.py")], [checked])
    assert (reverse["validation"], reverse["confirm_count"]) == ("confirmed", 2)


def test_merge_unions_episode_anchors_into_the_topic_by_key():
    from memos.project_memory.add_merge import prepare_merge
    from tests.project_memory.test_add_merge import plan_for

    plan = plan_for({"kind": "timeline", "content": "改了缓存"})
    plan["assignments"][0]["topic"]["anchors"] = [_anchor("o1", "path:src/cache.py")]
    plan["assignments"][0]["episodes"][0]["anchors"] = [
        _anchor("o2", "path:src/cache.py", strength="strong"),
        _anchor("o3", "path:src/pool.py"),
    ]
    change = prepare_merge(None, plan)
    edit = change["topics"][0]
    anchors = edit["topic"]["anchors"]
    assert [a["key"] for a in anchors] == ["path:src/cache.py", "path:src/pool.py"]
    assert anchors[0]["observation_ids"] == ["o1", "o2"] and anchors[0]["strength"] == "strong"
    assert {a["key"] for a in edit["append"]["anchors"]} == {
        "path:src/cache.py",
        "path:src/pool.py",
    }
    assert change["kind"] == "append"  # anchors and a timeline record modify no entry


def test_inline_line_hint_preserves_mention_identity_and_source() -> None:
    body = "See src/cache.py:42:9: error and src/cache.py:73."
    anchors = collect_anchors([_row("log", "tool", body)])
    assert [a["line_hint"] for a in anchors] == [42, 73]
    for a in anchors:
        assert a["key"] == "path:src/cache.py"
        assert a["change_kind"] == "mention" and a["strength"] == "weak"
        assert a["validation"] == "unchecked" and a["trust"] == "inferred"
        ref = a["source_refs"][0]
        assert body[ref["start"] : ref["end"]] == a["quote"] == "src/cache.py"


def test_inline_line_hint_requires_an_explicit_positive_bounded_integer() -> None:
    for suffix in ["", ":0", ":-2", ":1.5", ":1a", ": 12", ":1234567890", ":" + "9" * 5000]:
        anchors = collect_anchors([_row("m", "user", "cache.py" + suffix)])
        assert len(anchors) == 1 and anchors[0]["line_hint"] is None
    assert not collect_anchors([_row("m", "user", "https://test.invalid/src/cache.py:42")])


def test_short_symbols_only_attach_to_one_explicit_file_location():
    from memos.project_memory.add_evidence import anchor_keys, strong_anchor_keys

    body = (
        "a/x.py:42 `reset()` and `flush()`\n"
        "b/x.py:7 `reset()`\n"
        "`lonely()`\n"
        "x.py:1 y.py:2 `ambiguous()`\n"
        "no_line.py `guess()`\n"
        "keep `Class.reset()`"
    )
    anchors = collect_anchors([_row("ask", "user", body)])
    keys = anchor_keys(anchors)
    assert {k for k in keys if k.startswith("symbol:")} == {
        "symbol:a/x.py#reset",
        "symbol:a/x.py#flush",
        "symbol:b/x.py#reset",
        "symbol:Class.reset",
    }
    assert not strong_anchor_keys(anchors)
    for a in anchors:
        if a["qualified_name"]:
            ref = a["source_refs"][0]
            assert body[ref["start"] : ref["end"]] == a["qualified_name"]
            assert a["change_kind"] == "mention"


def test_a_file_binding_does_not_verify_its_function():
    from memos.project_memory.add_evidence import strong_anchor_keys

    items = collect_anchors(
        [_row("ask", "user", "a.py:2 `open_file()`")],
        [{"binding_id": "repo", "paths": {"a.py": "file-id"}}],
    )
    symbol = next(a for a in items if a["qualified_name"])
    assert symbol["key"] == "symbol:repo:a.py#open_file"
    assert symbol["trust"] == "inferred" and not strong_anchor_keys([symbol])


def test_file_locations_are_not_limited_to_a_fixed_list_of_languages():
    body = (
        "docs/api.rst:123 src/ext.pyx:40:2 i18n/en.po:12 "
        "https://example.org/docs/x.rst:42 v1.2.3:999 x/y.rst:0 "
        "a/b.rst:12.5 a/b.rst:12ms arbitrary.host:443"
    )
    observations = collect_anchors([_row("ask", "user", body)])
    assert [(a["path"], a["line_hint"]) for a in observations] == [
        ("docs/api.rst", 123),
        ("src/ext.pyx", 40),
        ("i18n/en.po", 12),
    ]


def _operation(name, result, **arguments):
    call = {"id": "c", **_call(name, **arguments)}
    request = _row("request", "assistant", calls=[call])
    reply = {**_row("reply", "tool", result), "tool_call_id": "c", "origin_task_id": "next"}
    return request, reply


def test_tool_results_control_inheritance_and_assignment_even_with_an_old_strong_path():
    from memos.project_memory.add_evidence import anchor_keys, strong_anchor_keys
    from tests.project_memory.test_add_algorithm_gating import (
        STRONG,
        attachment,
        episode,
        plan_for,
        recall_candidates,
        topic,
    )

    for result, ok in [
        ("Error: edit failed", False),
        ('{"success":false,"exit_code":0}', False),
        ('{"exit_code":1}', False),
        ("nothing here", False),
        ("", False),
        ("Successfully edited file", True),
        ('{"success":true}', True),
    ]:
        anchors = collect_anchors(_operation("edit_file", result, path="src/cache.py"))
        anchor = anchors[0]
        assert (anchor["change_kind"] == "modified") == ok
        assert bool(strong_anchor_keys(anchors)) == ok
        current = episode(
            "new",
            anchors=anchors,
            anchor_keys=anchor_keys(anchors),
            previous={"result": {"topic_ids": ["prior"]}},
        )
        candidates = recall_candidates(
            current, [topic("prior", anchors=STRONG, anchor_keys=["path:src/cache.py"])]
        )
        recall = candidates[0]["recall"]
        assert bool(recall["shared_strong_anchors"]) == ok
        assert recall["inherited"] == ok
        assert (
            bool(
                plan_for(current, candidates, [attachment("prior", basis="shared_anchor")])[
                    "assignments"
                ]
            )
            == ok
        )


def test_duplicate_unmatched_and_cross_scope_results_never_confirm_edits():
    from memos.project_memory.add_evidence import strong_anchor_keys

    request, reply = _operation("edit_file", "success", path="src/cache.py")
    bindings = [{"binding_id": "git", "paths": {"src/cache.py": "cache"}}]
    for rows in [
        [request],
        [request, reply, reply],
        [request, request, reply],
        [reply, request],
        *[
            [request, {**reply, k: "other"}]
            for k in ("project_id", "conversation_key", "agent_id", "tool_call_id")
        ],
    ]:
        anchors = collect_anchors(rows, bindings)
        assert anchors and not strong_anchor_keys(anchors)


def test_patch_and_shell_paths_keep_exact_argument_offsets():
    patch = "*** Begin Patch\n*** Update File: src/my pool.py\n*** Move to: src/b.py\n*** Delete File: src/c.py\n*** Add File: src/d.py\n*** End Patch"
    for name, args, expected in [
        (
            "apply_patch",
            {"patch": patch},
            {
                "src/my pool.py": "modified",
                "src/b.py": "moved",
                "src/c.py": "deleted",
                "src/d.py": "created",
            },
        ),
        (
            "exec_command",
            {"cmd": "cat './src/my pool.py' > out/tmp.py"},
            {"src/my pool.py": "viewed", "out/tmp.py": "modified"},
        ),
    ]:
        request, reply = _operation(name, '{"exit_code":0}', **args)
        anchors = collect_anchors([request, reply])
        assert {a["path"]: a["change_kind"] for a in anchors} == expected
        for a in anchors:
            ref = a["source_refs"][0]
            assert (
                request["tool_calls"][0]["function"]["arguments"][ref["start"] : ref["end"]]
                == a["quote"]
            )
    assert not collect_anchors(_operation("example", "success", patch=patch))
    assert all(
        a["strength"] == "weak"
        for a in collect_anchors(_operation("apply_patch", "partial failure", patch=patch))
    )
