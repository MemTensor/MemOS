"""Golden outputs of the project memory HTTP interfaces on real PostgreSQL.

`capture()` builds one FastAPI app with both project paths wired as in production (the plugin
routes over `ProjectMemoryService(RelationalProjectView(PostgresAddStore),
PostgresProjectDB)` on the same schema, and
`server_router` with `app.state.project_retrieval` over the same store), seeds one random
schema with fixed rows, runs an ordered battery of requests and returns every response.
`test_golden_interfaces.py` compares the result with `golden/interfaces.json`, so a storage
migration that changes any response for the same input fails the comparison.

Only volatile values are normalised: server-generated UUIDs (space and domain IDs from the
create calls) become `<uuid-N>` in order of first appearance, the server timestamps of spaces
created through the API become `<server-time>`, the random schema name becomes `<schema>`, and
floats are rounded to 6 decimals. Ordering, field presence, status codes, reasons and messages
are kept as they are.

Requires a PostgreSQL database with the vector and btree_gist extensions (`PG_TEST_DSN`).
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock, patch
from uuid import uuid4


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


GOLDEN_FILE = os.path.join(os.path.dirname(__file__), "golden", "interfaces.json")

# Gateway identities the fake authentication middleware understands (Authorization header).
AUTH_HEADERS = {
    "alpha": "Token alpha-member",
    "wide": "Token alpha-wide",
    "beta": "Token beta-member",
    "none": "none",
}

# Personal memory returned by the patched cube view for mixed searches.
PERSONAL_RESULTS = {
    "text_mem": [
        {
            "cube_id": "member-1",
            "memories": [
                {
                    "id": "personal-release-note",
                    "memory": "release notes live in the wiki",
                    "metadata": {
                        "relativity": 0.92,
                        "memory_type": "WorkingMemory",
                        "sources": [],
                    },
                },
                {
                    "id": "personal-cache-tip",
                    "memory": "clear the local cache before a release",
                    "metadata": {
                        "relativity": 0.3,
                        "memory_type": "LongTermMemory",
                        "sources": [],
                    },
                },
            ],
        }
    ],
    "pref_mem": [
        {
            "cube_id": "member-1",
            "memories": [
                {
                    "id": "personal-pref-short",
                    "memory": "prefers short answers",
                    "metadata": {"relativity": 0.8, "memory_type": "PreferenceMemory"},
                }
            ],
        }
    ],
}

# ───────────────────────────── query embedder ─────────────────────────────

_AXES = {
    "release": (1.0, 0.0, 0.0),
    "rollback": (0.6, 0.8, 0.0),
    "deploy": (0.6, 0.8, 0.0),
    "oncall": (0.0, 1.0, 0.0),
    "rotation": (0.0, 1.0, 0.0),
    "cache": (0.0, 0.0, 1.0),
    # Words that occur in no seeded text: vector-only recall.
    "shipping": (1.0, 0.0, 0.0),
    "standby": (0.0, 1.0, 0.0),
}


def query_vector(text: str):
    """A fixed 3-d vector per text: known words add their axis, anything else is derived from
    a SHA-256 of the text (no randomness), so vector recall always takes part."""
    from memos.project_memory.index import Vector

    values = [0.0, 0.0, 0.0]
    for word in re.findall(r"\w+", text.casefold()):
        for i, axis in enumerate(_AXES.get(word, (0.0, 0.0, 0.0))):
            values[i] += axis
    if not any(values):
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        values = [b / 127.5 - 1.0 for b in digest[:3]]
    return Vector(model="fixture", values=[round(v, 6) for v in values])


# ───────────────────────────────── seed ─────────────────────────────────

T = "+08:00"


def ts(day: str, clock: str = "09:00:00") -> str:
    return f"2026-{day}T{clock}{T}"


def _topic_modified(index: int) -> tuple[str, str]:
    """A topic's modification times (create_time, update_time), deliberately unlike its
    conversation times: those of the topic three places further on. Orderings and filters
    on modification time therefore differ from ones on conversation time."""
    donor = TOPICS[(index + 3) % len(TOPICS)]
    return donor[10], donor[11]


def _entry_modified(chat_time: str) -> str:
    """An entry's modification time, in reverse order of its chat_time: the entry said
    first was written last. Orderings on update_time and on chat_time disagree."""
    origin = datetime.fromisoformat("2026-01-01T00:00:00+08:00")
    said = datetime.fromisoformat(chat_time)
    return (datetime.fromisoformat("2026-06-01T00:00:00+08:00") - (said - origin)).isoformat()


SPACES = [
    # id, project_id, space_name, instructions, create_time, update_time, clear_time
    ("space-alpha", "proj-alpha", "Alpha 主空间", "按模块整理", ts("01-01"), ts("01-02"), None),
    (
        "space-ops",
        "proj-alpha",
        "Alpha 运维",
        None,
        ts("01-01", "10:00:00"),
        ts("01-03"),
        ts("01-15", "00:00:00"),
    ),
    (
        "space-empty",
        "proj-alpha",
        "Alpha 空",
        "",
        ts("01-01", "11:00:00"),
        ts("01-01", "11:00:00"),
        None,
    ),
    ("space-beta", "proj-beta", "Beta 主空间", "beta 指令", ts("01-04"), ts("01-04"), None),
]

DOMAINS = [
    # id, space_id, domain, description, create_time (= update_time)
    ("dom-alpha-dev", "space-alpha", "开发", "开发相关", ts("01-01", "09:00:00")),
    ("dom-alpha-ops", "space-alpha", "运维", "", ts("01-01", "09:01:00")),
    ("dom-alpha-design", "space-alpha", "设计", "界面与交互", ts("01-01", "09:02:00")),
    ("dom-ops-infra", "space-ops", "基础设施", "", ts("01-01", "10:00:00")),
    ("dom-ops-oncall", "space-ops", "值班", "值班安排", ts("01-01", "10:01:00")),
    ("dom-empty-dev", "space-empty", "开发", "", ts("01-01", "11:00:00")),
    ("dom-beta-dev", "space-beta", "开发", "", ts("01-04", "09:00:00")),
]


def _src(conversation, users, agent=None):
    out = {"conversation_id": conversation, "user_id": users}
    if agent:
        out["agent_id"] = agent
    return out


TOPICS = [
    # id, space_id, domain_id, name, summary, description, sources, conversation_ids, extra,
    # embedding, create_time, update_time
    (
        "topic_release_pipeline",
        "space-alpha",
        "dom-alpha-dev",
        "release pipeline",
        "build and release flow with friday cadence",
        "how the team cuts and ships releases",
        [_src("conv-build", ["alice", "bob"], "agent-ci")],
        ["conv-build"],
        {},
        "[1,0,0]",
        ts("01-05"),
        ts("03-10", "18:00:00"),
    ),
    (
        "topic_cache_strategy",
        "space-alpha",
        "dom-alpha-dev",
        "cache strategy",
        "redis cache layering and eviction",
        "where caches live and how they expire",
        [_src("conv-cache", ["carol"])],
        ["conv-cache"],
        {},
        "[0,0,1]",
        ts("01-10"),
        ts("02-20", "12:00:00"),
    ),
    (
        "topic_deploy_rollback",
        "space-alpha",
        "dom-alpha-ops",
        "deploy rollback",
        "rollback procedure when a release fails",
        "steps to roll back a bad deploy",
        [_src("conv-build", ["bob"], "agent-ops")],
        ["conv-build"],
        {"note": "storage only, never returned"},
        "[0.6,0.8,0]",
        ts("02-01"),
        ts("03-01"),
    ),
    (
        "topic_api_naming",
        "space-alpha",
        "dom-alpha-dev",
        "api naming",
        "naming rules for public endpoints",
        "",
        [],
        [],
        {},
        None,
        ts("02-15", "10:00:00"),
        ts("02-15", "10:00:00"),
    ),
    (
        "topic_test_flaky",
        "space-alpha",
        "dom-alpha-dev",
        "flaky tests",
        "retry policy for flaky release tests",
        "which tests are retried",
        [_src("conv-cache", ["alice"]), _src("conv-build", ["dave"], "agent-ci")],
        ["conv-cache", "conv-build"],
        {},
        "[0.9,0.1,0.4]",
        ts("01-20"),
        ts("03-10", "18:00:00"),
    ),
    (
        "topic_oncall_rotation",
        "space-ops",
        "dom-ops-oncall",
        "oncall rotation",
        "weekly oncall rotation",
        "who is on call",
        [_src("conv-ops", ["dave"])],
        ["conv-ops"],
        {},
        "[0,1,0]",
        ts("01-03"),
        ts("01-30"),
    ),
    (
        "topic_infra_release",
        "space-ops",
        "dom-ops-infra",
        "infra release window",
        "release window for infra changes",
        "",
        [_src("conv-build", ["alice"])],
        ["conv-build"],
        {},
        "[1,0,0]",
        ts("02-10"),
        ts("02-28"),
    ),
    (
        "topic_beta_release",
        "space-beta",
        "dom-beta-dev",
        "beta release",
        "release notes for the beta tenant",
        "",
        [_src("conv-build", ["erin"])],
        ["conv-build"],
        {},
        "[1,0,0]",
        ts("01-06"),
        ts("01-25"),
    ),
]

_SPACE_OF = {t[0]: t[1] for t in TOPICS}


def _quote(conversation, message, text):
    return {"conversation_id": conversation, "message_id": message, "quote": text}


def _card(intent, problem, principle, **more):
    return {"task_intent": intent, "problem": problem, "principle": principle, **more}


def _entry(
    entry_id, topic, kind, content, when, users, extra=None, *, status=0, parent=None, emb=None
):
    return (
        entry_id,
        topic,
        _SPACE_OF[topic],
        kind,
        status,
        parent,
        content,
        when,
        users,
        extra or {},
        emb,
    )


def _decision(entry_id, topic, content, when, users, extra=None, emb=None):
    return _entry(entry_id, topic, "decision", content, when, users, extra, emb=emb)


def _history(entry_id, parent, content, when, users, extra=None):
    topic = next(e[1] for e in ENTRIES if e[0] == parent)
    return _entry(entry_id, topic, "decision", content, when, users, extra, status=1, parent=parent)


def _conflict(entry_id, parent, content, when, users, extra=None):
    topic = next(e[1] for e in ENTRIES if e[0] == parent)
    return _entry(entry_id, topic, "decision", content, when, users, extra, status=2, parent=parent)


def _experience(
    entry_id, topic, card, when, users, status, confidence, sources=(), *, archived=False, emb=None
):
    extra = {"card": card, "exp_status": status, "confidence": confidence, "sources": list(sources)}
    content = "｜".join(card[k] for k in ("task_intent", "problem", "principle"))
    return _entry(
        entry_id,
        topic,
        "experience",
        content,
        when,
        users,
        extra,
        status=1 if archived else 0,
        emb=emb,
    )


def _timeline(entry_id, topic, content, when, users, extra=None):
    return _entry(entry_id, topic, "timeline", content, when, users, extra)


ENTRIES: list[tuple] = []
ENTRIES += [
    _decision(
        "dec-release-1",
        "topic_release_pipeline",
        "release every friday",
        ts("01-05", "10:00:00"),
        ["alice", "bob"],
        {
            "sources": [_quote("conv-build", "m-build-2", "we release every friday after CI")],
            "user_labels": {"alice": "Alice", "bob": "Bob"},
        },
        emb="[1,0,0]",
    ),
    _decision(
        "dec-release-2",
        "topic_release_pipeline",
        "use semantic versioning",
        ts("01-08", "10:00:00"),
        ["alice"],
    ),
    _decision(
        "dec-release-3",
        "topic_release_pipeline",
        "tag every build in CI",
        ts("02-01", "11:00:00"),
        ["carol"],
    ),
    _decision(
        "dec-release-4",
        "topic_release_pipeline",
        "freeze releases before holidays",
        ts("02-10", "11:00:00"),
        [],
    ),
    _decision(
        "dec-release-5",
        "topic_release_pipeline",
        "changelog required for each release",
        ts("03-01", "11:00:00"),
        ["alice", "bob", "carol"],
    ),
    _decision(
        "dec-release-6",
        "topic_release_pipeline",
        "sign release artifacts",
        ts("03-05", "11:00:00"),
        ["bob"],
    ),
    _decision(
        "dec-cache-1",
        "topic_cache_strategy",
        "use redis for session cache",
        ts("01-10", "10:00:00"),
        ["carol"],
        emb="[0,0,1]",
    ),
    _decision(
        "dec-cache-2",
        "topic_cache_strategy",
        "evict with LRU and ttl",
        ts("02-18", "10:00:00"),
        ["carol", "alice"],
    ),
    _decision(
        "dec-rollback-1",
        "topic_deploy_rollback",
        "rollback to the previous tag",
        ts("02-01", "10:00:00"),
        ["bob"],
        {"sources": [_quote("conv-build", "m-build-6", "rollback uses the previous tag")]},
    ),
    _decision(
        "dec-api-1",
        "topic_api_naming",
        "endpoints use snake_case",
        ts("02-15", "10:00:00"),
        ["alice"],
    ),
    _decision(
        "dec-flaky-1",
        "topic_test_flaky",
        "retry flaky release tests twice",
        ts("03-10", "17:00:00"),
        ["alice"],
    ),
    _decision(
        "dec-oncall-1",
        "topic_oncall_rotation",
        "rotate oncall weekly",
        ts("01-03", "10:00:00"),
        ["dave"],
        emb="[0,1,0]",
    ),
    _decision(
        "dec-infra-1",
        "topic_infra_release",
        "infra releases on tuesday",
        ts("02-10", "10:00:00"),
        ["alice"],
    ),
    _decision(
        "dec-beta-1",
        "topic_beta_release",
        "beta releases monthly",
        ts("01-06", "10:00:00"),
        ["erin"],
    ),
]
ENTRIES += [
    _history(
        "dec-release-1-h1",
        "dec-release-1",
        "release every monday",
        ts("01-02", "10:00:00"),
        ["alice"],
        {
            "reason": "moved to friday for QA",
            "source": _quote("conv-build", "m-build-1", "monday releases"),
            "change_source": _quote("conv-build", "m-build-2", "friday is better"),
        },
    ),
    _history(
        "dec-release-1-h2",
        "dec-release-1",
        "release daily",
        "2025-12-20T10:00:00+08:00",
        ["bob"],
        {"reason": "too noisy"},
    ),
    _conflict(
        "dec-release-2-c1",
        "dec-release-2",
        "use calendar versioning",
        ts("02-01", "10:00:00"),
        ["bob"],
        {"source": _quote("conv-build", "m-build-6", "calver is simpler")},
    ),
    _history(
        "dec-rollback-1-h1",
        "dec-rollback-1",
        "rollback by hotfix",
        ts("01-20", "10:00:00"),
        ["bob"],
        {"reason": "hotfixes were slow"},
    ),
    _conflict(
        "dec-rollback-1-c1",
        "dec-rollback-1",
        "never rollback, roll forward",
        ts("02-25", "10:00:00"),
        ["dave"],
    ),
]
ENTRIES += [
    _experience(
        "exp-release-1",
        "topic_release_pipeline",
        _card("speed up release build", "cold cache", "warm the build cache"),
        ts("01-06", "10:00:00"),
        ["alice"],
        "verified",
        0.9,
        [
            {
                **_quote("conv-build", "m-build-3", "cache hit made it fast"),
                "signal": "build",
                "action": "add",
                "chat_time": ts("01-06", "10:00:00"),
                "role_id": "alice",
            }
        ],
        emb="[1,0,0]",
    ),
    _experience(
        "exp-release-2",
        "topic_release_pipeline",
        _card("pin toolchain", "drifting compilers", "pin versions in CI"),
        ts("01-12", "10:00:00"),
        ["bob"],
        "candidate",
        0.5,
    ),
    _experience(
        "exp-release-3",
        "topic_release_pipeline",
        _card(
            "parallel release jobs",
            "race on tags",
            "serialize tag pushes",
            technical_context="GitLab runners",
            failed_shape="two jobs push the same tag",
        ),
        ts("02-03", "10:00:00"),
        ["carol"],
        "failed_attempt",
        0.3,
        [{"signal": "none", "chat_time": ts("02-03", "10:00:00"), "quote": "it raced again"}],
    ),
    _experience(
        "exp-release-4",
        "topic_release_pipeline",
        _card("old advice", "outdated", "skip tests on release"),
        ts("01-07", "10:00:00"),
        ["bob"],
        "candidate",
        0.2,
        archived=True,
    ),
    _experience(
        "exp-release-5",
        "topic_release_pipeline",
        _card("release notes", "missing context", "generate notes from PR titles"),
        ts("02-20", "10:00:00"),
        ["alice", "bob"],
        "verified",
        0.6,
        [
            {
                "signal": "review",
                "action": "confirm",
                "chat_time": ts("02-20", "10:00:00"),
                "role_id": "bob",
            }
        ],
    ),
    _experience(
        "exp-release-6",
        "topic_release_pipeline",
        _card("artifact size", "large images", "strip debug symbols"),
        ts("03-02", "10:00:00"),
        ["bob"],
        "candidate",
        0.7,
    ),
    _experience(
        "exp-release-7",
        "topic_release_pipeline",
        _card("rollback drills", "unpracticed rollback", "run monthly drills"),
        ts("03-06", "10:00:00"),
        [],
        "candidate",
        0.5,
    ),
    _experience(
        "exp-cache-1",
        "topic_cache_strategy",
        _card("cache invalidation", "stale reads", "version the cache keys"),
        ts("02-19", "10:00:00"),
        ["carol"],
        "verified",
        0.8,
        emb="[0,0,1]",
    ),
    _experience(
        "exp-rollback-1",
        "topic_deploy_rollback",
        _card("failed deploy", "bad migration", "make migrations reversible"),
        ts("02-26", "10:00:00"),
        ["bob"],
        "candidate",
        0.5,
    ),
    _experience(
        "exp-infra-1",
        "topic_infra_release",
        _card("infra change", "surprise downtime", "announce maintenance windows"),
        ts("02-27", "10:00:00"),
        ["alice"],
        "verified",
        0.95,
    ),
]
_TL_EXTRA = {
    "conversation_id": "conv-build",
    "message_ids": ["m-build-2"],
    "episode_id": "ep-alpha-build-1",
    "role_id": "alice",
}
ENTRIES += [
    _timeline(
        "tl-release-1",
        "topic_release_pipeline",
        "first friday release shipped",
        ts("01-09", "18:00:00"),
        ["alice"],
        _TL_EXTRA,
    ),
    _timeline(
        "tl-release-2",
        "topic_release_pipeline",
        "semver adopted",
        ts("01-15", "18:00:00"),
        ["alice"],
    ),
    _timeline(
        "tl-release-3",
        "topic_release_pipeline",
        "CI tagging enabled",
        ts("02-02", "18:00:00"),
        ["carol"],
    ),
    _timeline(
        "tl-release-4",
        "topic_release_pipeline",
        "holiday freeze started",
        ts("02-12", "18:00:00"),
        [],
    ),
    _timeline(
        "tl-release-5",
        "topic_release_pipeline",
        "changelog check added",
        ts("03-02", "18:00:00"),
        ["bob"],
    ),
    _timeline(
        "tl-release-6",
        "topic_release_pipeline",
        "artifact signing live",
        ts("03-08", "18:00:00"),
        ["bob"],
    ),
    _timeline(
        "tl-cache-1",
        "topic_cache_strategy",
        "redis cluster provisioned",
        ts("01-12", "18:00:00"),
        ["carol"],
    ),
    _timeline(
        "tl-rollback-1",
        "topic_deploy_rollback",
        "rollback drill done",
        ts("03-01", "09:00:00"),
        ["bob"],
    ),
    _timeline(
        "tl-flaky-1",
        "topic_test_flaky",
        "quarantine list created",
        ts("01-21", "18:00:00"),
        ["alice"],
    ),
    _timeline(
        "tl-oncall-1",
        "topic_oncall_rotation",
        "dave starts oncall",
        ts("01-30", "09:00:00"),
        ["dave"],
    ),
    _timeline(
        "tl-beta-1", "topic_beta_release", "beta 1 released", ts("01-25", "09:00:00"), ["erin"]
    ),
]

_CALL = [
    {
        "id": "call-1",
        "type": "function",
        "function": {"name": "run_ci", "arguments": '{"target": "release"}'},
    }
]

MESSAGES = [
    # project, conversation, message_id, seq, role, role_id, role_name, agent_id, content,
    # tool_calls, tool_call_id, chat_time, task_id
    (
        "proj-alpha",
        "conv-build",
        "m-build-1",
        1,
        "user",
        "alice",
        "Alice",
        "agent-ci",
        "how do we release the build",
        None,
        None,
        ts("01-05", "09:00:00"),
        "task-build-1",
    ),
    (
        "proj-alpha",
        "conv-build",
        "m-build-2",
        2,
        "assistant",
        None,
        None,
        "agent-ci",
        "we release every friday after CI",
        _CALL,
        None,
        ts("01-05", "09:01:00"),
        "task-build-1",
    ),
    (
        "proj-alpha",
        "conv-build",
        "m-build-3",
        3,
        "tool",
        None,
        None,
        "agent-ci",
        "build log: cache hit, release artifact ERR409 resolved",
        None,
        "call-1",
        ts("01-05", "09:02:00"),
        "task-build-1",
    ),
    (
        "proj-alpha",
        "conv-build",
        "m-build-4",
        4,
        "system",
        None,
        None,
        None,
        "policy: answer briefly about release",
        None,
        None,
        ts("01-05", "09:03:00"),
        "task-build-1",
    ),
    (
        "proj-alpha",
        "conv-build",
        "m-build-5",
        5,
        "user",
        "bob",
        "Bob",
        None,
        "rollback if the release fails",
        None,
        None,
        ts("02-01", "09:00:00"),
        "task-build-2",
    ),
    (
        "proj-alpha",
        "conv-build",
        "m-build-6",
        6,
        "assistant",
        None,
        None,
        None,
        "rollback uses the previous tag",
        None,
        None,
        ts("02-01", "09:01:00"),
        "task-build-2",
    ),
    (
        "proj-alpha",
        "conv-build",
        "m-build-7",
        7,
        "user",
        "alice",
        "Alice",
        None,
        "deploy the cache layer",
        None,
        None,
        ts("02-01", "10:00:00"),
        "task-build-2",
    ),
    (
        "proj-alpha",
        "conv-build",
        "m-build-8",
        8,
        "assistant",
        None,
        None,
        None,
        "cache layer deployed",
        None,
        None,
        ts("02-01", "10:01:00"),
        "task-build-2",
    ),
    (
        "proj-alpha",
        "conv-cache",
        "m-cache-1",
        1,
        "user",
        "carol",
        "Carol",
        None,
        "redis cache eviction policy",
        None,
        None,
        ts("01-10", "09:00:00"),
        "task-cache",
    ),
    (
        "proj-alpha",
        "conv-cache",
        "m-cache-2",
        2,
        "assistant",
        None,
        None,
        None,
        "use LRU with a ttl",
        None,
        None,
        ts("01-10", "09:01:00"),
        "task-cache",
    ),
    (
        "proj-alpha",
        "conv-cache",
        "m-cache-3",
        3,
        "user",
        "alice",
        "Alice",
        None,
        "flaky release tests again",
        None,
        None,
        ts("01-20", "09:00:00"),
        "task-cache",
    ),
    (
        "proj-alpha",
        "conv-cache",
        "m-cache-4",
        4,
        "assistant",
        None,
        None,
        None,
        "retry them twice",
        None,
        None,
        ts("01-20", "09:01:00"),
        "task-cache",
    ),
    (
        "proj-alpha",
        "conv-ops",
        "m-ops-1",
        1,
        "user",
        "dave",
        "Dave",
        None,
        "who is oncall this week",
        None,
        None,
        ts("01-03", "09:00:00"),
        "task-ops",
    ),
    (
        "proj-alpha",
        "conv-ops",
        "m-ops-2",
        2,
        "assistant",
        None,
        None,
        None,
        "dave is oncall",
        None,
        None,
        ts("01-20", "09:00:00"),
        "task-ops",
    ),
    (
        "proj-beta",
        "conv-build",
        "m-beta-1",
        1,
        "user",
        "erin",
        "Erin",
        None,
        "beta release schedule",
        None,
        None,
        ts("01-06", "09:00:00"),
        "task-beta",
    ),
    (
        "proj-beta",
        "conv-build",
        "m-beta-2",
        2,
        "assistant",
        None,
        None,
        None,
        "beta releases monthly",
        None,
        None,
        ts("01-06", "09:01:00"),
        "task-beta",
    ),
]

EPISODES = [
    # id, space_id, conversation, seq_start, seq_end, previous, topic, summary, embedding,
    # first_chat_time, last_chat_time, create_time
    (
        "ep-alpha-build-1",
        "space-alpha",
        "conv-build",
        1,
        4,
        None,
        "topic_release_pipeline",
        "release discussion with build cache",
        "[1,0,0]",
        ts("01-05", "09:00:00"),
        ts("01-05", "09:03:00"),
        ts("01-05", "09:10:00"),
    ),
    (
        "ep-alpha-build-2",
        "space-alpha",
        "conv-build",
        5,
        8,
        "ep-alpha-build-1",
        "topic_deploy_rollback",
        "rollback and cache deploy",
        "[0.6,0.8,0]",
        ts("02-01", "09:00:00"),
        ts("02-01", "10:01:00"),
        ts("02-01", "10:10:00"),
    ),
    (
        "seg-alpha-cache",
        "space-alpha",
        "conv-cache",
        1,
        4,
        None,
        "topic_cache_strategy",
        "cache eviction and flaky tests",
        None,
        ts("01-10", "09:00:00"),
        ts("01-20", "09:01:00"),
        ts("01-20", "09:10:00"),
    ),
    (
        "ep-ops-build-partial",
        "space-ops",
        "conv-build",
        5,
        6,
        None,
        "topic_infra_release",
        "infra rollback window",
        "[1,0,0]",
        ts("02-01", "09:00:00"),
        ts("02-01", "09:01:00"),
        ts("02-01", "09:10:00"),
    ),
    # space-ops was cleared on 01-15: clear_space deleted its earlier Episodes.
    (
        "ep-ops-new",
        "space-ops",
        "conv-ops",
        2,
        2,
        None,
        "topic_oncall_rotation",
        "oncall answer",
        None,
        ts("01-20", "09:00:00"),
        ts("01-20", "09:00:00"),
        ts("01-20", "09:10:00"),
    ),
    (
        "ep-beta-build",
        "space-beta",
        "conv-build",
        1,
        2,
        None,
        "topic_beta_release",
        "beta release schedule",
        "[1,0,0]",
        ts("01-06", "09:00:00"),
        ts("01-06", "09:01:00"),
        ts("01-06", "09:10:00"),
    ),
]

ADD_JOBS = [
    # episode_id, project, space, conversation, user, task_ids, domains, stage, outcome,
    # accept_time, close_due_time, organize_result, topic_ids
    (
        "ep-alpha-build-1",
        "proj-alpha",
        "space-alpha",
        "conv-build",
        "alice",
        ["task-build-1"],
        ["开发"],
        "done",
        "staged",
        ts("01-05", "09:05:00"),
        None,
        {"task_ranges": {"task-build-1": [1, 4]}, "staged": {"status": "active", "domain": "开发"}},
        [],
    ),
    (
        "ep-alpha-build-2",
        "proj-alpha",
        "space-alpha",
        "conv-build",
        "bob",
        ["task-build-2"],
        ["运维"],
        "done",
        "committed",
        ts("02-01", "10:05:00"),
        None,
        {"task_ranges": {"task-build-2": [5, 8]}},
        ["topic_deploy_rollback"],
    ),
    (
        "seg-alpha-cache",
        "proj-alpha",
        "space-alpha",
        "conv-cache",
        "carol",
        ["task-cache"],
        ["开发"],
        "organizing",
        "pending",
        ts("01-20", "09:05:00"),
        None,
        {"task_ranges": {"task-cache": [1, 4]}},
        [],
    ),
    (
        "ep-ops-new",
        "proj-alpha",
        "space-ops",
        "conv-ops",
        "dave",
        ["task-ops"],
        ["值班"],
        "episode_open",
        "pending",
        ts("01-20", "09:05:00"),
        ts("01-20", "10:05:00"),
        {},
        [],
    ),
]

TURNS = [
    # project, conversation, turn_id, msg_ids, content, embedding
    (
        "proj-alpha",
        "conv-build",
        "m-build-1",
        ["m-build-1", "m-build-2", "m-build-3"],
        "how do we release the build — we release every friday after CI — cache hit",
        "[1,0,0]",
    ),
    (
        "proj-alpha",
        "conv-build",
        "m-build-5",
        ["m-build-5", "m-build-6"],
        "rollback if the release fails — rollback uses the previous tag",
        "[0.6,0.8,0]",
    ),
    (
        "proj-alpha",
        "conv-build",
        "m-build-7",
        ["m-build-7", "m-build-8"],
        "deploy the cache layer — cache layer deployed",
        "[0,0,1]",
    ),
    (
        "proj-alpha",
        "conv-cache",
        "m-cache-1",
        ["m-cache-1", "m-cache-2"],
        "redis cache eviction policy — use LRU with a ttl",
        None,
    ),
    (
        "proj-alpha",
        "conv-cache",
        "m-cache-3",
        ["m-cache-3", "m-cache-4"],
        "flaky release tests again — retry them twice",
        "[0.9,0.1,0.4]",
    ),
    (
        "proj-alpha",
        "conv-ops",
        "m-ops-1",
        ["m-ops-1", "m-ops-2"],
        "who is oncall this week — dave is oncall",
        "[0,1,0]",
    ),
    (
        "proj-beta",
        "conv-build",
        "m-beta-1",
        ["m-beta-1", "m-beta-2"],
        "beta release schedule — beta releases monthly",
        "[1,0,0]",
    ),
]


# add_jobs stores the stage as a number and the candidate domains by id (project_dbs layout).
ADD_STAGES = {"episode_open": 0, "extracting": 1, "organizing": 3, "awaiting_merge": 4,
              "committing": 4, "done": 5}  # fmt: skip


def seed(cursor: Any) -> None:
    """Insert the fixed rows; every timestamp is given explicitly."""
    from psycopg2.extras import Json

    domain_ids = {(row[1], row[2]): row[0] for row in DOMAINS}

    cursor.executemany(
        """INSERT INTO spaces (id, project_id, space_name, instructions, create_time, update_time,
                               clear_time) VALUES (%s, %s, %s, %s, %s, %s, %s)""",
        SPACES,
    )
    cursor.executemany(
        """INSERT INTO domains (id, space_id, domain, description, create_time, update_time)
           VALUES (%s, %s, %s, %s, %s, %s)""",
        [(*row, row[-1]) for row in DOMAINS],
    )
    cursor.executemany(
        """INSERT INTO topics (id, space_id, domain_id, topic_name, topic_summary,
                               topic_description, sources, conversation_ids, extra, embedding,
                               create_time, update_time, commit_time,
                               first_chat_time, last_chat_time)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::vector, %s, %s, %s, %s, %s)""",
        [
            (
                *row[:6],
                Json(row[6]),
                row[7],
                Json(row[8]),
                row[9],
                *_topic_modified(i),
                row[11],
                row[10],
                row[11],
            )
            for i, row in enumerate(TOPICS)
        ],
    )
    # Parents first: child rows reference their decision.
    for row in sorted(ENTRIES, key=lambda r: r[5] is not None):
        cursor.execute(
            """INSERT INTO project_entries (id, topic_id, space_id, entry_type, status,
                   parent_decision_id, content, chat_time, user_ids, extra, embedding,
                   create_time, update_time)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::vector, %s, %s)""",
            (*row[:9], Json(row[9]), row[10], _entry_modified(row[7]), _entry_modified(row[7])),
        )
    cursor.executemany(
        """INSERT INTO messages (project_id, conversation_key, message_id, msg_seq, role,
               role_id, role_name, agent_id, content, tool_calls, tool_call_id, chat_time,
               accept_time, task_id, content_sha256)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                   %s::timestamptz + interval '1 minute', %s, 'fixture')""",
        [
            (
                *row[:9],
                Json(row[9]) if row[9] is not None else None,
                row[10],
                row[11],
                row[11],
                row[12],
            )
            for row in MESSAGES
        ],
    )
    cursor.executemany(
        """INSERT INTO episodes (id, space_id, conversation_key, message_seq_start,
               message_seq_end, previous_episode_id, topic_id, episode_summary, embedding,
               first_chat_time, last_chat_time, create_time)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::vector, %s, %s, %s)""",
        EPISODES,
    )
    cursor.executemany(
        """INSERT INTO add_jobs (episode_id, project_id, space_id, conversation_key, user_id,
               task_ids, domain_ids, stage, outcome, accept_time, close_due_time, organize_result,
               topic_ids, update_time)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        [
            (
                *row[:6],
                [domain_ids[(row[2], name)] for name in row[6]],
                ADD_STAGES[row[7]],
                *row[8:11],
                Json(row[11]),
                row[12],
                row[9],
            )
            for row in ADD_JOBS
        ],  # fmt: skip
    )
    cursor.executemany(
        """INSERT INTO turns (project_id, conversation_key, turn_id, msg_ids, content, embedding)
           VALUES (%s, %s, %s, %s, %s, %s::vector)""",
        TURNS,
    )


# ───────────────────────────────── app ─────────────────────────────────

_CORE_COMPONENTS = (
    "mem_scheduler",
    "llm",
    "naive_mem_cube",
    "redis_client",
    "graph_db",
    "chat_llms",
    "searcher",
    "deepsearch_agent",
    "mem_reader",
    "feedback_server",
    "reranker",
)


def _server_router():
    with patch(
        "memos.api.handlers.init_server",
        return_value={k: Mock() for k in _CORE_COMPONENTS},
    ):
        from memos.api.routers import server_router
    return server_router


@contextmanager
def _isolated_hooks() -> Iterator[None]:
    """Run with only the hooks registered here; restore the process-wide registry after."""
    from memos.plugins.hooks import _hooks

    saved = {name: list(callbacks) for name, callbacks in _hooks.items()}
    _hooks.clear()
    try:
        yield
    finally:
        _hooks.clear()
        _hooks.update(saved)


@contextmanager
def _environment() -> Iterator[None]:
    """Pin the knobs that change responses or timing: no env tenant, default naive time zone,
    a fixed PostgreSQL session time zone, and generous retrieval budgets so no channel times
    out on a slow machine."""
    pinned = {
        "MEMOS_PROJECT_MEMORY_TENANT_ID": None,
        "PROJECT_MEMORY_NAIVE_TZ": None,
        "PGTZ": "Asia/Shanghai",
        "MEMOS_PROJECT_RETRIEVAL_TIME_SCALE": "20",
    }
    saved = {key: os.environ.get(key) for key in pinned}
    try:
        for key, value in pinned.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _personal_stubs(server_router) -> list:
    """Deterministic personal-memory answers for requests that fall through to the core."""
    memory = server_router.handlers.memory_handler

    def get_one(memory_id, naive_mem_cube=None, **_):
        return {"code": 200, "message": "personal get stub", "data": {"personal_id": memory_id}}

    def get_many(get_mem_req=None, naive_mem_cube=None, **_):
        return {
            "code": 200,
            "message": "personal list stub",
            "data": {"mem_cube_id": get_mem_req.mem_cube_id},
        }

    def delete(delete_mem_req=None, naive_mem_cube=None, **_):
        return {
            "code": 200,
            "message": "personal delete stub",
            "data": {
                "memory_ids": delete_mem_req.memory_ids,
                "space_id": delete_mem_req.space_id,
            },
        }

    cube = Mock()
    cube.search_memories.side_effect = lambda _req: copy.deepcopy(PERSONAL_RESULTS)
    return [
        patch.object(memory, "handle_get_memory", side_effect=get_one),
        patch.object(memory, "handle_get_memories", side_effect=get_many),
        patch.object(memory, "handle_delete_memories", side_effect=delete),
        patch.object(server_router.search_handler, "_build_cube_view", return_value=cube),
    ]


@dataclass(frozen=True)
class ProjectAccess:
    """What a trusted gateway would put on request.state.project_access. The retrieval
    handlers no longer read it (upstream #2669); kept so the requests stay the same."""

    tenant_id: str
    readable_space_ids: frozenset[str]


@contextmanager
def golden_app(dsn: str) -> Iterator[SimpleNamespace]:
    """The app on a fresh seeded schema `golden_<hex>`; the schema is dropped afterwards."""
    from fastapi import FastAPI, HTTPException
    from fastapi.exceptions import RequestValidationError
    from fastapi.responses import JSONResponse
    from fastapi.testclient import TestClient
    from psycopg2 import sql

    from memos.api.exceptions import APIExceptionHandler
    from memos.api.handlers.project_view import ProjectHTTPError
    from memos.plugins.hook_defs import H
    from memos.plugins.hooks import register_hook
    from memos.plugins.result_kinds import register_result_kind
    from memos.project_memory.add_view import RelationalProjectView
    from memos.project_memory.plugin import PROJECT_RESULT_KIND, _tagged
    from memos.project_memory.retrieval import ProjectRetrieval
    from memos.project_memory.routes import create_router
    from memos.project_memory.service import ProjectMemoryService
    from memos.project_memory.store import RetrievalStore
    from tests.project_memory.helpers import add_store_on, project_db_on

    schema = "golden_" + uuid4().hex
    store = add_store_on({"dsn": dsn, "schema_name": schema, "embedding_dimension": 3})
    retrieval = project_db = None
    try:
        with store.transaction() as cursor:
            seed(cursor)
        server_router = _server_router()
        project_db = project_db_on(dsn, schema)
        service = ProjectMemoryService(RelationalProjectView(store), project_db)
        retrieval = ProjectRetrieval(RetrievalStore(project_db), query_vector)
        gateway = {
            AUTH_HEADERS["alpha"]: ProjectAccess(
                "proj-alpha", frozenset(("space-alpha", "space-ops", "space-empty"))
            ),
            AUTH_HEADERS["wide"]: ProjectAccess(
                "proj-alpha",
                frozenset(("space-alpha", "space-ops", "space-empty", "space-missing")),
            ),
            AUTH_HEADERS["beta"]: ProjectAccess("proj-beta", frozenset(("space-beta",))),
        }

        app = FastAPI()
        app.state.project_retrieval = retrieval

        @app.middleware("http")
        async def fake_gateway(request, call_next):
            access = gateway.get(request.headers.get("Authorization", ""))
            if access is not None:
                request.state.project_access = access
            return await call_next(request)

        app.include_router(server_router.router)
        app.exception_handler(RequestValidationError)(APIExceptionHandler.validation_error_handler)
        app.exception_handler(ValueError)(APIExceptionHandler.value_error_handler)
        app.exception_handler(HTTPException)(APIExceptionHandler.http_error_handler)
        app.exception_handler(Exception)(APIExceptionHandler.global_exception_handler)

        # The project memory plugin's own error handler and routes (plugin.init_app).
        @app.exception_handler(ProjectHTTPError)
        async def project_error(_request, exc: ProjectHTTPError):
            body = {"code": exc.status_code, "message": str(exc.detail), "data": None}
            if exc.reason:
                body["reason"] = exc.reason
            return JSONResponse(status_code=exc.status_code, content=body)

        app.include_router(create_router(SimpleNamespace(service=service)))

        with ExitStack() as stack:
            stack.enter_context(_isolated_hooks())
            register_result_kind(PROJECT_RESULT_KIND)
            register_hook(H.PROJECT_MEMORY_ACCEPT, lambda **kw: None)  # marks the plugin enabled
            register_hook(
                H.PROJECT_MEMORY_DELETE, _tagged(lambda request, **kw: service.delete(request))
            )
            for stub in _personal_stubs(server_router):
                stack.enter_context(stub)
            client = stack.enter_context(TestClient(app, raise_server_exceptions=False))
            yield SimpleNamespace(client=client, retrieval=retrieval, store=store, schema=schema)
    finally:
        if retrieval is not None:
            retrieval.close()
        if project_db is not None:
            project_db.close()
        try:
            with store.transaction() as cursor:
                cursor.execute(
                    sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema))
                )
        finally:
            store.pool.closeall()


# ─────────────────────────────── requests ───────────────────────────────

_KEEP = object()


@dataclass
class Req:
    name: str
    method: str
    path: str
    json: Any = None  # dict, or callable(ctx) -> dict
    params: Any = None  # dict, or callable(ctx) -> dict
    auth: str = "alpha"
    embed: Any = _KEEP  # replaces the query embedder for this request (None: unavailable)
    save: Callable[[dict, dict], None] | None = field(default=None, repr=False)


def _post(name, path, body=None, **kw) -> Req:
    return Req(name, "POST", "/product/" + path, json=body if body is not None else {}, **kw)


def _get(name, memory_id, params=None, **kw) -> Req:
    return Req(name, "GET", "/product/get_memory/" + memory_id, params=params, **kw)


def _search(
    name,
    query="release",
    spaces="space-alpha",
    views=("project",),
    *,
    auth="alpha",
    embed=_KEEP,
    **options,
) -> Req:
    body = {"query": query, "user_id": "member-1", "space_ids": spaces, **options}
    if views is not None:
        body["include_memory_view"] = list(views)
    return Req(name, "POST", "/product/search", json=body, auth=auth, embed=embed)


def _list(name, auth="alpha", **body) -> Req:
    return _post(name, "get_memory", body, auth=auth)


def _messages(name, auth="alpha", **body) -> Req:
    return _post(name, "get_message", body, auth=auth)


def _remember(alias: str) -> Callable[[dict, dict], None]:
    """Keep a created space's ID and its domain IDs by name for later requests."""

    def save(ctx: dict, body: dict) -> None:
        data = body["data"]
        ctx[alias] = data["space_id"]
        for domain in data["domains"]:
            ctx[f"{alias}:{domain['name']}"] = domain["domain_id"]

    return save


def _remember_domains(alias: str) -> Callable[[dict, dict], None]:
    def save(ctx: dict, body: dict) -> None:
        for domain in body["data"]["domains"]:
            ctx[f"{alias}:{domain['name']}"] = domain["domain_id"]

    return save


def _space_requests() -> list[Req]:
    s1 = lambda ctx: ctx["s1"]  # noqa: E731
    return [
        # ── create ──
        _post(
            "space.create.with_domains_and_instructions",
            "create_space",
            {
                "project_id": "proj-alpha",
                "space_name": " Memmy ",
                "instructions": "先写测试",
                "domains": [
                    {"name": "开发", "description": "开发说明"},
                    {"name": " 运维 ", "description": "运维说明"},
                ],
            },
            save=_remember("s1"),
        ),
        _post(
            "space.create.minimal",
            "create_space",
            {"project_id": "proj-alpha", "space_name": "Bare"},
            save=_remember("s2"),
        ),
        _post(
            "space.create.empty_domain_list",
            "create_space",
            {
                "project_id": " proj-alpha ",
                "space_name": "ToDelete",
                "instructions": "",
                "domains": [],
            },
            save=_remember("s3"),
        ),
        _post(
            "space.create.err.empty_project", "create_space", {"project_id": " ", "space_name": "A"}
        ),
        _post(
            "space.create.err.empty_name",
            "create_space",
            {"project_id": "proj-alpha", "space_name": " "},
        ),
        _post(
            "space.create.err.empty_domain_name",
            "create_space",
            {"project_id": "proj-alpha", "space_name": "A", "domains": [{"name": " "}]},
        ),
        _post(
            "space.create.err.duplicate_domains",
            "create_space",
            {
                "project_id": "proj-alpha",
                "space_name": "A",
                "domains": [{"name": "甲"}, {"name": " 甲"}],
            },
        ),
        _post(
            "space.create.err.domain_limit",
            "create_space",
            {
                "project_id": "proj-alpha",
                "space_name": "A",
                "domains": [{"name": f"d{i}"} for i in range(21)],
            },
        ),
        _post(
            "space.create.ok.domain_limit_exact",
            "create_space",
            {
                "project_id": "proj-beta",
                "space_name": "Twenty",
                "domains": [{"name": f"d{i:02d}"} for i in range(20)],
            },
            save=_remember("s20"),
        ),
        _post("space.create.err.missing_name_422", "create_space", {"project_id": "proj-alpha"}),
        # ── get ──
        _post("space.get.created", "get_space", lambda ctx: {"space_id": s1(ctx)}),
        _post("space.get.seeded", "get_space", {"space_id": "space-alpha"}),
        _post("space.get.seeded_null_instructions", "get_space", {"space_id": "space-ops"}),
        _post("space.get.err.missing", "get_space", {"space_id": "space-missing"}),
        # ── update ──
        _post(
            "space.update.name",
            "update_space",
            lambda ctx: {"space_id": s1(ctx), "space_name": " MemOS "},
        ),
        _post(
            "space.update.instructions",
            "update_space",
            lambda ctx: {"space_id": s1(ctx), "instructions": "新指令"},
        ),
        _post(
            "space.update.clear_instructions",
            "update_space",
            lambda ctx: {"space_id": s1(ctx), "instructions": ""},
        ),
        _post(
            "space.update.both",
            "update_space",
            lambda ctx: {"space_id": s1(ctx), "space_name": "MemOS 2", "instructions": "最终指令"},
        ),
        _post("space.update.no_fields", "update_space", lambda ctx: {"space_id": ctx["s2"]}),
        _post(
            "space.update.err.empty_name",
            "update_space",
            lambda ctx: {"space_id": s1(ctx), "space_name": "  "},
        ),
        _post(
            "space.update.err.missing",
            "update_space",
            {"space_id": "space-missing", "space_name": "x"},
        ),
        _post("space.get.after_updates", "get_space", lambda ctx: {"space_id": s1(ctx)}),
        # ── create_domains ──
        _post(
            "domains.create.new_and_existing",
            "create_domains",
            lambda ctx: {
                "space_id": s1(ctx),
                "domains": [{"name": "开发", "description": "改不了"}, {"name": "测试"}],
            },
            save=_remember_domains("s1"),
        ),
        _post(
            "domains.create.on_bare_space",
            "create_domains",
            lambda ctx: {
                "space_id": ctx["s2"],
                "domains": [{"name": " 文档 ", "description": "docs"}],
            },
            save=_remember_domains("s2"),
        ),
        _post(
            "domains.create.err.duplicate_batch",
            "create_domains",
            lambda ctx: {"space_id": s1(ctx), "domains": [{"name": "甲"}, {"name": "甲"}]},
        ),
        _post(
            "domains.create.err.empty_name",
            "create_domains",
            lambda ctx: {"space_id": s1(ctx), "domains": [{"name": ""}]},
        ),
        _post(
            "domains.create.err.limit",
            "create_domains",
            lambda ctx: {"space_id": s1(ctx), "domains": [{"name": f"x{i}"} for i in range(18)]},
        ),
        _post(
            "domains.create.err.limit_on_full_space",
            "create_domains",
            lambda ctx: {"space_id": ctx["s20"], "domains": [{"name": "one more"}]},
        ),
        _post(
            "domains.create.existing_only_on_full_space",
            "create_domains",
            lambda ctx: {"space_id": ctx["s20"], "domains": [{"name": "d00"}]},
        ),
        _post(
            "domains.create.err.missing_space",
            "create_domains",
            {"space_id": "space-missing", "domains": [{"name": "x"}]},
        ),
        # ── update_domains ──
        _post(
            "domains.update.rename_and_clear_description",
            "update_domains",
            lambda ctx: {
                "space_id": s1(ctx),
                "domains": [
                    {"domain_id": ctx["s1:开发"], "new_name": " 研发 "},
                    {"domain_id": ctx["s1:运维"], "description": ""},
                ],
            },
        ),
        _post(
            "domains.update.description_only",
            "update_domains",
            lambda ctx: {
                "space_id": s1(ctx),
                "domains": [{"domain_id": ctx["s1:测试"], "description": "测试说明"}],
            },
        ),
        _post(
            "domains.update.rename_to_own_name",
            "update_domains",
            lambda ctx: {
                "space_id": s1(ctx),
                "domains": [{"domain_id": ctx["s1:测试"], "new_name": "测试"}],
            },
        ),
        _post(
            "domains.update.empty_new_name_is_ignored",
            "update_domains",
            lambda ctx: {
                "space_id": s1(ctx),
                "domains": [{"domain_id": ctx["s1:测试"], "new_name": ""}],
            },
        ),
        _post(
            "domains.update.swap_names_rejected",
            "update_domains",
            lambda ctx: {
                "space_id": s1(ctx),
                "domains": [
                    {"domain_id": ctx["s1:测试"], "new_name": "运维"},
                    {"domain_id": ctx["s1:运维"], "new_name": "测试"},
                ],
            },
        ),
        _post("domains.list.after_updates", "list_domains", lambda ctx: {"space_id": s1(ctx)}),
        _post(
            "domains.update.err.unknown_id",
            "update_domains",
            lambda ctx: {
                "space_id": s1(ctx),
                "domains": [{"domain_id": "unknown", "new_name": "x"}],
            },
        ),
        _post(
            "domains.update.err.domain_of_other_space",
            "update_domains",
            lambda ctx: {
                "space_id": s1(ctx),
                "domains": [{"domain_id": "dom-alpha-dev", "description": "x"}],
            },
        ),
        _post(
            "domains.update.err.empty_id",
            "update_domains",
            lambda ctx: {"space_id": s1(ctx), "domains": [{"domain_id": " ", "new_name": "x"}]},
        ),
        _post(
            "domains.update.err.rename_conflict",
            "update_domains",
            lambda ctx: {
                "space_id": s1(ctx),
                "domains": [{"domain_id": ctx["s1:开发"], "new_name": "运维"}],
            },
        ),
        _post(
            "domains.update.err.same_new_name_twice",
            "update_domains",
            lambda ctx: {
                "space_id": s1(ctx),
                "domains": [
                    {"domain_id": ctx["s1:开发"], "new_name": "新名"},
                    {"domain_id": ctx["s1:测试"], "new_name": "新名"},
                ],
            },
        ),
        _post(
            "domains.update.err.duplicate_ids",
            "update_domains",
            lambda ctx: {
                "space_id": s1(ctx),
                "domains": [
                    {"domain_id": ctx["s1:开发"], "description": "a"},
                    {"domain_id": ctx["s1:开发"], "description": "b"},
                ],
            },
        ),
        _post(
            "domains.update.err.missing_space",
            "update_domains",
            {"space_id": "space-missing", "domains": [{"domain_id": "d", "new_name": "x"}]},
        ),
        # ── list_domains ──
        _post("domains.list.created", "list_domains", lambda ctx: {"space_id": s1(ctx)}),
        _post("domains.list.bare", "list_domains", lambda ctx: {"space_id": ctx["s2"]}),
        _post("domains.list.seeded", "list_domains", {"space_id": "space-alpha"}),
        _post("domains.list.err.missing_space", "list_domains", {"space_id": "space-missing"}),
        # ── delete_domains ──
        _post(
            "domains.delete.unused_and_unknown",
            "delete_domains",
            lambda ctx: {"space_id": s1(ctx), "domain_ids": [ctx["s1:测试"], "gone"]},
        ),
        _post(
            "domains.delete.blank_ids_ignored",
            "delete_domains",
            lambda ctx: {"space_id": s1(ctx), "domain_ids": ["", " "]},
        ),
        _post(
            "domains.delete.err.duplicate_ids",
            "delete_domains",
            lambda ctx: {"space_id": s1(ctx), "domain_ids": [ctx["s1:开发"], ctx["s1:开发"]]},
        ),
        _post(
            "domains.delete.err.missing_space",
            "delete_domains",
            {"space_id": "space-missing", "domain_ids": ["d"]},
        ),
        _post(
            "domains.delete.err.in_use_seeded",
            "delete_domains",
            {"space_id": "space-alpha", "domain_ids": ["dom-alpha-design", "dom-alpha-dev"]},
        ),
        _post("domains.list.after_deletes", "list_domains", lambda ctx: {"space_id": s1(ctx)}),
        _post("domains.list.seeded_unchanged", "list_domains", {"space_id": "space-alpha"}),
        _post("space.get.after_domain_changes", "get_space", lambda ctx: {"space_id": s1(ctx)}),
        # ── delete_space ──
        _post("space.delete.created", "delete_space", lambda ctx: {"space_id": ctx["s3"]}),
        _post("space.get.err.deleted", "get_space", lambda ctx: {"space_id": ctx["s3"]}),
        _post("space.delete.err.again", "delete_space", lambda ctx: {"space_id": ctx["s3"]}),
        _post("space.delete.err.missing", "delete_space", {"space_id": "space-missing"}),
    ]


def _list_requests() -> list[Req]:
    f = lambda **filt: {"space_id": "space-alpha", "filter": filt}  # noqa: E731
    reqs = [
        _list("list.space.default", space_id="space-alpha"),
        _list("list.space.page2_size2", space_id="space-alpha", page=2, size=2),
        _list("list.space.page_size", space_id="space-alpha", page_size=3),
        _list("list.space.size_equals_page_size", space_id="space-alpha", size=2, page_size=2),
        _list("list.space.page_beyond_end", space_id="space-alpha", page=9, size=2),
        _list("list.space.ops", space_id="space-ops"),
        _list("list.space.empty", space_id="space-empty"),
        _list("list.space.no_gateway_other_tenant", auth="none", space_id="space-beta"),
    ]
    for field_name in ("create_time", "update_time"):
        for op, value in (
            ("gt", "2026-02-15T10:00:00+08:00"),
            ("gte", "2026-02-15T10:00:00+08:00"),
            ("lt", "2026-02-15T10:00:00+08:00"),
            ("lte", "2026-02-15T10:00:00+08:00"),
            ("eq", "2026-02-15T10:00:00+08:00"),
        ):
            reqs.append(
                _post(
                    f"list.filter.{field_name}.{op}", "get_memory", f(**{field_name: {op: value}})
                )
            )
    reqs += [
        _post(
            "list.filter.update_time.eq_utc",
            "get_memory",
            f(update_time={"eq": "2026-03-10T10:00:00Z"}),
        ),
        _post(
            "list.filter.update_time.naive_date", "get_memory", f(update_time={"gte": "2026-03-01"})
        ),
        _post(
            "list.filter.range_same_field",
            "get_memory",
            f(update_time={"gte": "2026-02-20T12:00:00+08:00", "lt": "2026-03-10T18:00:00+08:00"}),
        ),
        _post(
            "list.filter.combined_fields",
            "get_memory",
            f(create_time={"lt": "2026-01-25"}, update_time={"gt": "2026-02-21"}),
        ),
        _post(
            "list.filter.combined_with_related_and_paging",
            "get_memory",
            {**f(related_id="alice", update_time={"gte": "2026-01-01"}), "size": 1, "page": 2},
        ),
        _post("list.filter.related_user", "get_memory", f(related_id="alice")),
        _post("list.filter.related_contains", "get_memory", f(related_id={"contains": "bob"})),
        _post("list.filter.related_agent", "get_memory", f(related_id="agent-ci")),
        _post("list.filter.related_nobody", "get_memory", f(related_id="nobody")),
        _post("list.filter.empty_dict", "get_memory", f()),
        _post("list.filter.err.unknown_key", "get_memory", f(bogus=1)),
        _post("list.filter.err.unknown_op", "get_memory", f(update_time={"after": "2026-01-01"})),
        _post("list.filter.err.non_string_value", "get_memory", f(update_time={"lt": 1})),
        _post("list.filter.err.empty_bounds", "get_memory", f(update_time={})),
        _post("list.filter.err.bounds_not_dict", "get_memory", f(create_time="2026-01-01")),
        _post("list.filter.err.related_empty", "get_memory", f(related_id=" ")),
        _post("list.filter.err.related_bad_contains", "get_memory", f(related_id={"has": "alice"})),
        _post("list.filter.err.unparsable_time", "get_memory", f(update_time={"lt": "yesterday"})),
        _list("list.space.err.missing_space_wide_gateway", auth="wide", space_id="space-missing"),
        _list("list.space.err.out_of_gateway_scope", space_id="space-beta"),
        _list("list.space.err.missing_space_no_gateway", auth="none", space_id="space-missing"),
        _list("list.space.err.mem_cube_id_conflict", space_id="space-alpha", mem_cube_id="cube-1"),
        _list(
            "list.space.err.size_page_size_conflict", space_id="space-alpha", size=2, page_size=3
        ),
        _list("list.space.err.size_over_limit", space_id="space-alpha", size=51),
        _list("list.space.err.page_zero", space_id="space-alpha", page=0),
        _list("list.space.err.blank_space_id", space_id=" "),
        _list(
            "list.err.space_and_topic",
            space_id="space-alpha",
            topic_id="topic_release_pipeline",
            type="decision",
        ),
        _list("list.personal_fallback", mem_cube_id="cube-1", user_id="member-1"),
    ]
    for kind in ("decision", "experience", "timeline"):
        reqs.append(_list(f"entries.{kind}.default", topic_id="topic_release_pipeline", type=kind))
        reqs.append(
            _list(
                f"entries.{kind}.page2_size2",
                topic_id="topic_release_pipeline",
                type=kind,
                page=2,
                size=2,
            )
        )
    reqs += [
        _list(
            "entries.decision.with_history_and_conflicts",
            topic_id="topic_deploy_rollback",
            type="decision",
        ),
        _list("entries.timeline.empty_type", topic_id="topic_api_naming", type="timeline"),
        _list(
            "entries.decision.page_beyond_end",
            topic_id="topic_release_pipeline",
            type="decision",
            page=5,
            size=5,
        ),
        _list("entries.err.unknown_topic", topic_id="topic_unknown", type="decision"),
        _list("entries.err.out_of_gateway_scope", topic_id="topic_beta_release", type="decision"),
        _list(
            "entries.no_gateway_any_space",
            auth="none",
            topic_id="topic_beta_release",
            type="decision",
        ),
        _list(
            "entries.err.size_over_limit",
            topic_id="topic_release_pipeline",
            type="decision",
            size=51,
        ),
        _list("entries.err.bad_type", topic_id="topic_release_pipeline", type="history"),
        _list("entries.err.missing_type", topic_id="topic_release_pipeline"),
        _list("entries.err.empty_topic_id", topic_id="", type="decision"),
    ]
    return reqs


def _get_requests() -> list[Req]:
    alpha = {"space_id": "space-alpha"}
    return [
        # path ID only (#2669 rejects query parameters on get_memory/{id})
        _get("get.path.topic", "topic_release_pipeline"),
        _get("get.path.topic_extra_hidden", "topic_deploy_rollback"),
        _get("get.path.decision", "dec-release-1"),
        _get("get.path.decision_with_conflict", "dec-release-2"),
        _get("get.path.history_child", "dec-release-1-h1"),
        _get("get.path.conflict_child", "dec-rollback-1-c1"),
        _get("get.path.experience_verified", "exp-release-1"),
        _get("get.path.experience_failed_attempt", "exp-release-3"),
        _get("get.path.experience_cache", "exp-cache-1"),
        _get("get.path.experience_archived", "exp-release-4"),
        _get("get.path.timeline", "tl-release-1"),
        _get("get.path.timeline_ops", "tl-oncall-1"),
        _get("get.path.episode_id", "ep-alpha-build-1"),
        _get("get.topic.content", "topic_release_pipeline", {**alpha, "view": "content"}),
        _get("get.topic.metadata", "topic_release_pipeline", {**alpha, "view": "metadata"}),
        _get("get.topic.extra_hidden", "topic_deploy_rollback", alpha),
        _get("get.topic.gateway_scope", "topic_cache_strategy"),
        _get("get.topic.no_gateway", "topic_beta_release", auth="none"),
        _get(
            "get.topic.err.explicit_other_space",
            "topic_release_pipeline",
            {"space_id": "space-ops"},
        ),
        _get(
            "get.topic.err.out_of_gateway_scope", "topic_beta_release", {"space_id": "space-beta"}
        ),
        _get("get.topic.out_of_gateway_falls_to_personal", "topic_beta_release"),
        _get("get.topic.beta_gateway", "topic_beta_release", auth="beta"),
        _get("get.decision.content", "dec-release-1", alpha),
        _get("get.decision.metadata", "dec-release-1", {**alpha, "view": "metadata"}),
        _get("get.decision.with_conflict", "dec-release-2", alpha),
        _get("get.decision.history_child", "dec-release-1-h1", alpha),
        _get("get.decision.conflict_child", "dec-rollback-1-c1", alpha),
        _get("get.experience.verified_stale", "exp-release-1", alpha),
        _get("get.experience.failed_attempt", "exp-release-3", {**alpha, "view": "content"}),
        _get("get.experience.metadata", "exp-cache-1", {**alpha, "view": "metadata"}),
        _get("get.experience.err.archived", "exp-release-4", alpha),
        _get("get.timeline.content", "tl-release-1", alpha),
        _get("get.timeline.gateway_scope", "tl-oncall-1"),
        _get("get.episode.prefixed", "ep-alpha-build-1", alpha),
        _get("get.episode.prefixed_metadata", "ep-alpha-build-2", {**alpha, "view": "metadata"}),
        _get("get.episode.unprefixed", "seg-alpha-cache", alpha),
        _get("get.episode.err.before_clear_time", "ep-ops-old", {"space_id": "space-ops"}),
        _get("get.episode.after_clear_time", "ep-ops-new", {"space_id": "space-ops"}),
        _get("get.episode.no_gateway", "ep-beta-build", auth="none"),
        _get(
            "get.episode.kind_explicit",
            "ep-ops-build-partial",
            {"space_id": "space-ops", "kind": "episode"},
        ),
        _get("get.message.err.ambiguous_with_turn", "m-build-1", alpha),
        _get(
            "get.message.kind_and_conversation",
            "m-build-1",
            {**alpha, "kind": "message", "conversation_id": "conv-build"},
        ),
        _get("get.message.kind_only", "m-build-3", {**alpha, "kind": "message"}),
        _get("get.message.metadata", "m-build-2", {**alpha, "kind": "message", "view": "metadata"}),
        _get("get.message.not_a_turn", "m-build-2", alpha),
        _get("get.message.err.system_hidden", "m-build-4", {**alpha, "kind": "message"}),
        _get("get.message.partial_episode_space", "m-build-6", {"space_id": "space-ops"}),
        _get(
            "get.message.err.outside_partial_episode",
            "m-build-2",
            {"space_id": "space-ops", "kind": "message"},
        ),
        _get("get.message.err.ambiguous_across_spaces", "m-build-6"),
        _get(
            "get.message.gateway_scope_with_conversation",
            "m-build-6",
            {"conversation_id": "conv-build", "kind": "message"},
        ),
        _get(
            "get.turn.kind_and_conversation",
            "m-build-1",
            {**alpha, "kind": "turn", "conversation_id": "conv-build"},
        ),
        _get("get.turn.kind_only", "m-build-5", {**alpha, "kind": "turn"}),
        _get(
            "get.turn.conversation_only_is_ambiguous",
            "m-build-5",
            {**alpha, "conversation_id": "conv-build"},
        ),
        _get(
            "get.turn.err.partially_visible", "m-ops-1", {"space_id": "space-ops", "kind": "turn"}
        ),
        _get(
            "get.turn.err.wrong_conversation",
            "m-build-1",
            {**alpha, "kind": "turn", "conversation_id": "conv-cache"},
        ),
        _get("get.err.unknown_with_space", "nothing-here", alpha),
        _get("get.unknown_without_space_falls_to_personal", "nothing-here"),
        _get("get.unknown_no_gateway_falls_to_personal", "nothing-here", auth="none"),
        _get("get.err.unknown_metadata_view", "nothing-here", {"view": "metadata"}),
        _get(
            "get.err.missing_space_wide_gateway",
            "topic_release_pipeline",
            {"space_id": "space-missing"},
            auth="wide",
        ),
        _get("get.err.blank_space_id", "topic_release_pipeline", {"space_id": " "}),
        _get("get.err.bad_view", "topic_release_pipeline", {"view": "full"}),
        _get("get.err.bad_kind", "m-build-1", {"kind": "topic"}),
    ]


def _message_requests() -> list[Req]:
    return [
        _messages("messages.space_alpha", conversation_id="conv-build", space_id="space-alpha"),
        _messages("messages.space_ops_partial", conversation_id="conv-build", space_id="space-ops"),
        _messages(
            "messages.space_ops_after_clear", conversation_id="conv-ops", space_id="space-ops"
        ),
        _messages(
            "messages.space_alpha_cache", conversation_id="conv-cache", space_id="space-alpha"
        ),
        _messages("messages.gateway_scope_multiple_spaces", conversation_id="conv-build"),
        _messages(
            "messages.limit_2",
            conversation_id="conv-build",
            space_id="space-alpha",
            message_limit_number=2,
        ),
        _messages(
            "messages.limit_over_total",
            conversation_id="conv-build",
            space_id="space-ops",
            message_limit_number=99,
        ),
        _messages(
            "messages.unknown_conversation", conversation_id="conv-nobody", space_id="space-alpha"
        ),
        _messages("messages.empty_space", conversation_id="conv-build", space_id="space-empty"),
        _messages("messages.no_gateway_single_tenant", auth="none", conversation_id="conv-cache"),
        _messages(
            "messages.no_gateway_with_space",
            auth="none",
            conversation_id="conv-build",
            space_id="space-beta",
        ),
        _messages("messages.beta_gateway", auth="beta", conversation_id="conv-build"),
        _messages(
            "messages.err.no_gateway_ambiguous_tenant", auth="none", conversation_id="conv-build"
        ),
        _messages(
            "messages.err.missing_space_wide_gateway",
            auth="wide",
            conversation_id="conv-build",
            space_id="space-missing",
        ),
        _messages(
            "messages.err.wide_gateway_scope_has_missing", auth="wide", conversation_id="conv-build"
        ),
        _messages(
            "messages.err.out_of_gateway_scope", conversation_id="conv-build", space_id="space-beta"
        ),
        _messages(
            "messages.err.missing_space_no_gateway",
            auth="none",
            conversation_id="conv-build",
            space_id="space-missing",
        ),
        _messages(
            "messages.err.limit_zero",
            conversation_id="conv-build",
            space_id="space-alpha",
            message_limit_number=0,
        ),
        _messages("messages.err.empty_conversation", conversation_id="", space_id="space-alpha"),
    ]


def _search_requests() -> list[Req]:
    return [
        _search("search.project.default"),
        _search("search.project.cache", "cache"),
        _search("search.project.rollback_vector", "how to rollback a deploy"),
        _search("search.project.lexical_only_word", "flaky"),
        _search("search.project.hash_vector_no_match", "zzz unmatched words"),
        _search("search.project.vector_only_turn_skeleton", "shipping"),
        _search("search.project.vector_only_ops", "standby", spaces=["space-alpha", "space-ops"]),
        _search("search.project.err.views_as_string", views=None, include_memory_view="project"),
        _search("search.project.duplicate_views", views=("project", "project")),
        _search("search.limit.three", memory_limit_number=3),
        # result formats and item types (upstream #2669)
        _search("search.format.item", project_result_format="item"),
        _search("search.format.item_cache", "cache", project_result_format="item"),
        _search(
            "search.format.item_vector", "how to rollback a deploy", project_result_format="item"
        ),
        _search(
            "search.format.item_decisions",
            project_result_format="item",
            project_item_types=["decision"],
        ),  # fmt: skip
        _search(
            "search.format.item_topics_only",
            project_result_format="item",
            project_item_types=["topic"],
        ),  # fmt: skip
        _search("search.format.item_low_threshold", project_result_format="item", relativity=0),
        _search("search.format.topic_entries_only", project_item_types=["decision", "timeline"]),
        _search("search.format.topic_experiences", "cache", project_item_types=["experience"]),
        _search(
            "search.format.topic_two_spaces",
            "release",
            spaces=["space-alpha", "space-ops"],
            project_item_types=["timeline"],
        ),  # fmt: skip
        _search("search.format.err.bad_format", project_result_format="list"),
        _search("search.format.err.bad_type", project_item_types=["episode"]),
        _search("search.format.err.empty_types", project_item_types=[]),
        _search("search.domains.single", domains="运维"),
        _search("search.domains.list", domains=["开发", "运维"]),
        _search("search.domains.unused_domain", domains="设计"),
        _search("search.domains.err.unregistered", domains="财务"),
        _search(
            "search.domains.err.unregistered_in_one_space",
            spaces=["space-alpha", "space-ops"],
            domains="开发",
        ),
        _search("search.domains.err.blank", domains=" "),
        _search("search.domains.err.empty_list", domains=[]),
        _search("search.domains.err.explicit_null", domains=None),
        _search("search.limit.zero_defaults", memory_limit_number=0),
        _search("search.limit.one", memory_limit_number=1),
        _search("search.limit.two", memory_limit_number=2),
        _search("search.limit.negative", memory_limit_number=-5),
        _search("search.limit.25", memory_limit_number=25),
        _search("search.limit.26_capped", memory_limit_number=26),
        _search("search.relativity.zero", relativity=0),
        _search("search.relativity.0_9", relativity=0.9),
        _search("search.relativity.1", relativity=1),
        _search("search.relativity.err.negative", relativity=-0.1),
        _search("search.conversation.boost_build", conversation_id="conv-build"),
        _search("search.conversation.boost_cache", conversation_id="conv-cache"),
        _search("search.conversation.cache_query_no_conversation", "cache", memory_limit_number=4),
        _search(
            "search.conversation.cache_query_boost_cache",
            "cache",
            conversation_id="conv-cache",
            memory_limit_number=4,
        ),
        _search(
            "search.conversation.cache_query_boost_build",
            "cache",
            conversation_id="conv-build",
            memory_limit_number=4,
        ),
        _search(
            "search.conversation.vector_only_boost_cache", "shipping", conversation_id="conv-cache"
        ),
        _search("search.conversation.session_id_alias", session_id="conv-cache"),
        _search(
            "search.conversation.same_session_and_conversation",
            conversation_id="conv-cache",
            session_id="conv-cache",
        ),
        _search(
            "search.conversation.err.conflicting_session",
            conversation_id="conv-build",
            session_id="conv-cache",
        ),
        _search("search.spaces.multiple", spaces=["space-alpha", "space-ops"]),
        _search("search.spaces.duplicates", spaces=["space-alpha", "space-alpha"]),
        _search("search.spaces.ops_after_clear", "oncall", spaces="space-ops"),
        _search("search.spaces.empty_space", spaces="space-empty"),
        _search("search.spaces.beta_gateway", spaces="space-beta", auth="beta"),
        _search("search.spaces.no_gateway", spaces="space-beta", auth="none"),
        _search("search.spaces.err.cross_tenant_gateway", spaces=["space-alpha", "space-beta"]),
        _search(
            "search.spaces.err.cross_tenant_no_gateway",
            spaces=["space-alpha", "space-beta"],
            auth="none",
        ),
        _search(
            "search.spaces.err.missing_wide_gateway",
            spaces=["space-alpha", "space-missing"],
            auth="wide",
        ),
        _search("search.spaces.err.missing_no_gateway", spaces="space-missing", auth="none"),
        _search("search.spaces.err.not_given", spaces=None),
        _search("search.spaces.err.blank", spaces=" "),
        _search("search.spaces.err.too_many", spaces=[f"space-{i}" for i in range(21)]),
        _search("search.embedder.unavailable", embed=None),
        _search(
            "search.embedder.wrong_dimension",
            embed=lambda _text: query_vector("release").model_copy(update={"values": [1.0, 0.0]}),
        ),
        _search("search.views.err.trajectory", views=("trajectory",)),
        _search("search.views.err.project_with_episode", views=("project", "episode")),
        _search("search.views.err.unknown_view", views=("project", "bogus")),
        _search("search.err.blank_query", " "),
        _search("search.err.blank_user", user_id=" "),
        _search(
            "search.mixed.detail_factual",
            views=("project", "detail_factual"),
            dedup="no",
            relativity=0,
        ),
        _search(
            "search.mixed.detail_factual_default_threshold",
            views=("project", "detail_factual"),
            dedup="no",
        ),
        _search(
            "search.mixed.preference_and_profile",
            views=("project", "preference", "profile"),
            dedup="no",
            relativity=0,
        ),
        _search("search.mixed.default_dedup", views=("project", "detail_factual")),
        _search(
            "search.mixed.err.cross_tenant",
            views=("project", "detail_factual"),
            spaces=["space-alpha", "space-beta"],
        ),
        _search("search.personal_only", views=("detail_factual",), dedup="no", relativity=0),
    ]


def _destructive_requests() -> list[Req]:
    return [
        # Rename a domain that topics use: the topics follow the new name.
        _post(
            "destructive.domains.rename_in_use",
            "update_domains",
            {
                "space_id": "space-ops",
                "domains": [{"domain_id": "dom-ops-infra", "new_name": "平台"}],
            },
        ),
        _get(
            "destructive.domains.rename_read_topic",
            "topic_infra_release",
            {"space_id": "space-ops"},
        ),
        _list("destructive.domains.rename_list_topics", space_id="space-ops"),
        _search("destructive.domains.rename_search_new_name", spaces="space-ops", domains="平台"),
        _search(
            "destructive.domains.rename_search_old_name", spaces="space-ops", domains="基础设施"
        ),
        # delete_memory by topic IDs
        _post(
            "delete.topics.known_and_unknown",
            "delete_memory",
            {"memory_ids": ["topic_api_naming", "topic_unknown"]},
        ),
        _post(
            "delete.topics.across_spaces",
            "delete_memory",
            {"memory_ids": ["topic_infra_release", "topic_beta_release"]},
        ),
        _post("delete.topics.all_unknown", "delete_memory", {"memory_ids": ["topic_gone"]}),
        _post(
            "delete.topics.mixed_ids_go_personal",
            "delete_memory",
            {"memory_ids": ["topic_cache_strategy", "personal-1"]},
        ),
        _post(
            "delete.topics.prefix_case_goes_personal",
            "delete_memory",
            {"memory_ids": ["Topic_cache_strategy"]},
        ),
        _post("delete.empty_ids_go_personal", "delete_memory", {"memory_ids": []}),
        _post("delete.empty_space_id_goes_personal", "delete_memory", {"space_id": ""}),
        _get("delete.read.deleted_topic", "topic_api_naming", {"space_id": "space-alpha"}),
        _get("delete.read.deleted_entry", "dec-api-1", {"space_id": "space-alpha"}),
        _get(
            "delete.read.episode_of_deleted_topic",
            "ep-ops-build-partial",
            {"space_id": "space-ops"},
        ),
        _list("delete.read.alpha_after_topic_deletes", space_id="space-alpha"),
        _list("delete.read.beta_after_topic_deletes", auth="beta", space_id="space-beta"),
        _search("delete.read.search_ops_after_topic_delete", spaces="space-ops"),
        # delete_memory by space_id
        _post(
            "delete.space.err.with_memory_ids",
            "delete_memory",
            {"space_id": "space-alpha", "memory_ids": ["topic_release_pipeline"]},
        ),
        _post(
            "delete.space.err.with_user_id",
            "delete_memory",
            {"space_id": "space-alpha", "user_id": "member-1"},
        ),
        _post(
            "delete.space.err.with_file_ids",
            "delete_memory",
            {"space_id": "space-alpha", "file_ids": []},
        ),
        _post(
            "delete.space.err.with_filter",
            "delete_memory",
            {"space_id": "space-alpha", "filter": {}},
        ),
        _post(
            "delete.space.err.with_session_id",
            "delete_memory",
            {"space_id": "space-alpha", "session_id": "conv-build"},
        ),
        _post(
            "delete.space.err.with_conversation_id",
            "delete_memory",
            lambda ctx: {"space_id": ctx["s2"], "conversation_id": "conv-build"},
        ),
        _post("delete.space.err.missing", "delete_memory", {"space_id": "space-missing"}),
        _list("delete.read.alpha_before_clear", space_id="space-alpha"),
        _post("delete.space.clear_alpha", "delete_memory", {"space_id": "space-alpha"}),
        _post("delete.space.clear_alpha_again", "delete_memory", {"space_id": "space-alpha"}),
        _list("delete.read.alpha_after_clear", space_id="space-alpha"),
        _search("delete.read.search_alpha_after_clear"),
        _search("delete.read.search_alpha_after_clear_vector_only", "shipping"),
        _search(
            "delete.read.search_alpha_and_ops_after_clear", spaces=["space-alpha", "space-ops"]
        ),
        _get(
            "delete.read.topic_after_clear", "topic_release_pipeline", {"space_id": "space-alpha"}
        ),
        _get("delete.read.episode_after_clear", "ep-alpha-build-1", {"space_id": "space-alpha"}),
        _get(
            "delete.read.message_after_clear",
            "m-build-1",
            {"space_id": "space-alpha", "kind": "message"},
        ),
        _get(
            "delete.read.message_ops_after_alpha_clear",
            "m-build-6",
            {"space_id": "space-ops", "kind": "message"},
        ),
        _messages(
            "delete.read.messages_alpha_after_clear",
            conversation_id="conv-build",
            space_id="space-alpha",
        ),
        _messages("delete.read.messages_gateway_after_clear", conversation_id="conv-build"),
        _list(
            "delete.read.entries_after_clear", topic_id="topic_release_pipeline", type="decision"
        ),
        _post("delete.read.space_alpha_after_clear", "get_space", {"space_id": "space-alpha"}),
        _post("delete.read.domains_alpha_after_clear", "list_domains", {"space_id": "space-alpha"}),
        _post(
            "delete.read.domain_free_after_clear",
            "delete_domains",
            {"space_id": "space-alpha", "domain_ids": ["dom-alpha-design"]},
        ),
        _post(
            "delete.read.domains_alpha_after_domain_delete",
            "list_domains",
            {"space_id": "space-alpha"},
        ),
        _list("delete.read.ops_untouched", space_id="space-ops"),
        # delete_space on a seeded space with topics, episodes and Add jobs.
        _post("delete.space_row.ops", "delete_space", {"space_id": "space-ops"}),
        _post("delete.read.ops_space_gone", "get_space", {"space_id": "space-ops"}),
        _list("delete.read.ops_listing_gone", auth="none", space_id="space-ops"),
        _messages("delete.read.messages_ops_gone", auth="none", conversation_id="conv-ops"),
        _get("delete.read.ops_topic_gone", "topic_oncall_rotation", auth="none"),
    ]


def requests() -> list[Req]:
    """The ordered battery; destructive requests come last, followed by read-backs."""
    return [
        *_space_requests(),
        *_list_requests(),
        *_get_requests(),
        *_message_requests(),
        *_search_requests(),
        *_destructive_requests(),
    ]


# ───────────────────────────── normalisation ─────────────────────────────

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SPACE_PATHS = {"/product/create_space", "/product/get_space", "/product/update_space"}


class Normaliser:
    def __init__(self, schema: str):
        self.schema = schema
        self.uuids: dict[str, str] = {}

    def _uuid(self, match: re.Match) -> str:
        return self.uuids.setdefault(match.group(), f"<uuid-{len(self.uuids) + 1}>")

    def __call__(self, value: Any) -> Any:
        if isinstance(value, str):
            return _UUID.sub(self._uuid, value.replace(self.schema, "<schema>"))
        if isinstance(value, float):
            return round(value, 6)
        if isinstance(value, list):
            return [self(v) for v in value]
        if isinstance(value, dict):
            return {self(k): self(v) for k, v in value.items()}
        return value

    def response(self, path: str, body: Any) -> Any:
        body = self(body)
        data = body.get("data") if isinstance(body, dict) else None
        if (
            path in _SPACE_PATHS
            and isinstance(data, dict)
            and str(data.get("space_id", "")).startswith("<uuid-")
        ):
            for key in ("create_time", "update_time"):
                if key in data:
                    data[key] = "<server-time>"
        return body


# ─────────────────────────────── capture ───────────────────────────────


def _resolve(value: Any, ctx: dict) -> Any:
    return value(ctx) if callable(value) else value


def capture(dsn: str | None = None) -> list[dict[str, Any]]:
    """Run the battery on a fresh seeded schema and return one record per request."""
    dsn = dsn or os.environ["PG_TEST_DSN"]
    out: list[dict[str, Any]] = []
    with _environment(), golden_app(dsn) as env:
        normalise = Normaliser(env.schema)
        ctx: dict[str, Any] = {}
        names: set[str] = set()
        for req in requests():
            if req.name in names:
                raise ValueError(f"duplicate request name {req.name}")
            names.add(req.name)
            body = _resolve(req.json, ctx) if req.method == "POST" else None
            params = _resolve(req.params, ctx)
            headers = {"Authorization": AUTH_HEADERS[req.auth]}
            saved_embed = env.retrieval.embed
            if req.embed is not _KEEP:
                env.retrieval.embed = req.embed
            try:
                if req.method == "POST":
                    response = env.client.post(req.path, json=body, headers=headers)
                else:
                    response = env.client.get(req.path, params=params, headers=headers)
            finally:
                env.retrieval.embed = saved_embed
            payload = response.json()
            if req.save is not None:
                if response.status_code != 200:
                    raise AssertionError(f"{req.name}: setup request failed: {response.text}")
                req.save(ctx, payload)
            record: dict[str, Any] = {
                "name": req.name,
                "method": req.method,
                "path": req.path,
                "auth": req.auth,
            }
            if body is not None:
                record["json"] = normalise(body)
            if params is not None:
                record["params"] = normalise(params)
            record["status"] = response.status_code
            record["body"] = normalise.response(req.path, payload)
            out.append(record)
    return out


def dumps(records: list[dict[str, Any]]) -> str:
    return json.dumps(records, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
