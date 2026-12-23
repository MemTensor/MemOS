"""每个生成 scope 的提示词注入：跑通 S1–S4（含 Formation / Assignment），
用真 ModelHub + 假 LLM 记录消息，校验 system/user 拆分、输入 JSON 与占位符填充。
"""

from __future__ import annotations

import json

from memos.project_memory.add_acceptance import AddAcceptance
from memos.project_memory.add_queue.steps import (
    EntryStep,
    ExtractStep,
    SegmentStep,
    StepContext,
    TopicStep,
)
from memos.project_memory.judge import (
    Answer,
    ModelHub,
    fill,
    split_prompt,
    to_json_text,
)
from tests.project_memory import test_add_store
from tests.project_memory.helpers import decision_gate, drain, extract_reply, status_reply
from tests.project_memory.test_add_topics import _add


add_store = test_add_store.add_store

PLACEHOLDERS = (
    "{inputs}",
    "{state}",
    "{questions}",
    "{{new_card}}",
    "{{candidates}}",
    "{summary_limit}",
    "{decision_limit}",
    "{timeline_limit}",
    "{experience_limit}",
    "{description_limit}",
)

EXPERIENCE_CARD = {
    "task": "连接池调优",
    "problem": "连接池耗尽",
    "apply_conditions": None,
    "failed_attempt": None,
    "why": None,
    "apply_steps": "1. 查看连接数\n2. 调大上限",
    "validation": "Pool tests passed after tuning the limit.",
    "signal": "test",
    "status": "verified",
}


def _reply(scope, inputs, *, with_experience=False, attach_topic=None):
    """每个 scope 的固定回复，取自 hub_for / _merge_hub。"""
    if scope == "episode.summary" or scope.startswith("episode.extract."):
        message = inputs["episode"][0]
        drafts = [
            {
                "kind": "decision",
                "message_id": message["id"],
                "quote": message["content"],
                "content": message["content"],
            }
        ]
        if with_experience:
            result = inputs["episode"][-1]["id"]
            drafts.append(
                {
                    "admission_basis": (
                        f"type:feedback｜feedback_id:{message['id']}｜action_id:{result}｜"
                        f"success_id:{result}｜reason:Pool tests passed"
                    ),
                    "kind": "experience",
                    "message_id": message["id"],
                    "quote": message["content"],
                    "content": "先看连接数再调上限",
                    "card": dict(EXPERIENCE_CARD),
                }
            )
        return extract_reply(
            scope,
            {
                "episode_summary": "connection pool sizing " + message["content"],
                "drafts": drafts,
            },
        )
    if scope == "episode.assign":
        if attach_topic is None:
            return {"attachments": []}
        return {
            "attachments": [
                {
                    "topic_id": attach_topic,
                    "relationship": "same_work",
                    "same_deliverable": True,
                    "positive_basis": "same_goal",
                    "independently_deliverable": False,
                    "affects_existing_decisions": True,
                }
            ]
        }
    if scope == "episode.formation":
        ids = [ep["id"] for ep in inputs["episodes"]]
        return {
            "clusters": [
                {
                    "episode_ids": ids,
                    "name": "Connection pool sizing",
                    "deliverable": "connection pool sizing",
                    "independently_deliverable": True,
                    "affects_existing_decisions": False,
                }
            ]
        }
    if scope == "episode.metadata":
        return {"summary": "Connection pool", "description": "Connection pool sizing"}
    if scope == "dec.status":
        return status_reply(inputs)
    if scope == "exp.merge":
        return [{"action": "add", "target_id": None, "card": None, "reason": "new"}]
    raise AssertionError(f"Unexpected model operation {scope}")


class RecordingHub:
    """真 ModelHub + 假 LLM：写出前记录 (scope, prompt, inputs, placeholders)，
    LLM 收到的是 generate/fill/split_prompt 之后的 system/user。"""

    def __init__(self, reply):
        self.reply = reply
        self.records = []
        self._pending = None
        self.hub = ModelHub(llm=self)

    # 假 LLM 接口
    def generate(self, messages):
        rec = self._pending
        rec["system"] = messages[0]["content"] if len(messages) > 1 else ""
        rec["user"] = messages[-1]["content"]
        return json.dumps(self.reply(rec["scope"], rec["inputs"]), ensure_ascii=False)

    # StepContext 调用的 hub 接口
    def write(self, scope, prompt, inputs=None, placeholders=None):
        rec = {
            "scope": scope,
            "prompt": prompt,
            "inputs": inputs,
            "placeholders": dict(placeholders or {}),
        }
        self.records.append(rec)
        self._pending = rec
        return self.hub.write(scope, prompt, inputs, placeholders)

    def judge(self, scope, state, questions):
        self.records.append(
            {"scope": scope, "prompt": None, "inputs": state, "questions": questions}
        )
        # Continuation, the decision gate, Formation's new-work gate and the merge checks all
        # answer "yes"; every other question stays "no". A "no" on the decision gate would drop
        # the statement as not a decision, and a "no" on Formation's gate would leave the
        # staged Episode without a Topic.
        if scope == "episode.gate.decision":
            return decision_gate(questions)
        keep = {
            "episode.boundary",
            "episode.gate.timeline",
            "episode.gate.experience",
            "exp.relevant",
            "exp.gate",
        }
        return {q: Answer(q, "yes" if scope in keep else "no") for q in questions}


def _expected(rec):
    ph = dict(rec["placeholders"])
    if rec["inputs"] is not None:
        ph.setdefault("{inputs}", to_json_text(rec["inputs"]))
    return split_prompt(fill(rec["prompt"], ph))


def _steps(project_db, store, hub):
    ctx = StepContext(store, hub, embedder=lambda texts: [[1, 0, 0] for _ in texts],
                      embedding_model_id="m")  # fmt: skip
    return [
        SegmentStep(project_db, ctx),
        ExtractStep(project_db, ctx),
        TopicStep(project_db, ctx),
        EntryStep(project_db, ctx),
    ]


def _check(hub, expected_scopes):
    writes = [r for r in hub.records if r["prompt"] is not None]
    scopes = [r["scope"] for r in writes]
    print("\nscopes:", scopes)
    for scope in expected_scopes:
        assert scope in scopes, f"{scope} 未触发"

    problems = []
    for rec in writes:
        scope, prompt = rec["scope"], rec["prompt"]
        if max(prompt.count("[用户]"), prompt.count("[user]")) > 1:
            problems.append(f"{scope}: 多个 user 标记")
        expected_sys, expected_user = _expected(rec)
        if (rec["system"], rec["user"]) != (expected_sys, expected_user):
            problems.append(f"{scope}: 实际发送内容与渲染结果不一致")
        if prompt.lstrip().startswith(("[系统]", "[system]")) and not expected_sys:
            problems.append(f"{scope}: system 段为空")
        if not expected_user:
            problems.append(f"{scope}: user 段为空")
        for token in PLACEHOLDERS:
            if token in expected_sys or token in expected_user:
                problems.append(f"{scope}: 残留占位符 {token}")
        if rec["inputs"] is not None:
            try:
                json.loads(expected_user)
            except json.JSONDecodeError:
                problems.append(f"{scope}: user 段不是可解析的 JSON")
        print(
            f"  {scope:26s} prompt={len(prompt):5d} sys={len(expected_sys):5d} "
            f"user={len(expected_user):5d} inputs={'json' if rec['inputs'] is not None else '-'}"
        )
    assert not problems, "\n".join(problems)


def test_e2e_formation_prompt_injection(add_store, project_db):
    with add_store.transaction() as cursor:
        cursor.execute("INSERT INTO spaces (id, project_id, space_name) VALUES ('s', 'p', 'S')")
    hub = RecordingHub(_reply)
    acceptance = AddAcceptance(add_store, db=project_db)
    steps = _steps(project_db, add_store, hub)
    _add(acceptance, "t1", "Pool size is 8 connections.", conversation="a")
    drain(project_db, steps)
    _add(acceptance, "t2", "Keep the pool at 8 per worker.", conversation="b")
    drain(project_db, steps)
    from tests.project_memory.test_add_runtime import _runtime

    assert _runtime(add_store, project_db, hub, formation_count=2).form_space("s")["ran"]
    _check(
        hub,
        [
            "episode.summary",
            "episode.extract.decision",
            "episode.extract.experience",
            "episode.extract.timeline",
            "episode.formation",
            "episode.metadata",
            "dec.status",
        ],
    )


def test_e2e_assignment_and_experience_merge_prompt_injection(add_store, project_db):
    with add_store.transaction() as cursor:
        cursor.execute("INSERT INTO spaces (id, project_id, space_name) VALUES ('s', 'p', 'S')")
    topic = {"id": None}
    hub = RecordingHub(
        lambda scope, inputs: _reply(scope, inputs, with_experience=True, attach_topic=topic["id"])
    )
    acceptance = AddAcceptance(add_store, db=project_db)
    steps = _steps(project_db, add_store, hub)
    _add(
        acceptance,
        "t1",
        "Pool size is 8 connections. The limit is too low. Tune it and retest.",
        reply="I tuned the pool limit. Pool tests passed after tuning the limit.",
        conversation="a",
    )
    drain(project_db, steps)
    _add(
        acceptance,
        "t2",
        "Keep the pool at 8 per worker. The limit is too low. Tune it and retest.",
        reply="I tuned the pool limit. Pool tests passed after tuning the limit.",
        conversation="b",
    )
    drain(project_db, steps)
    from tests.project_memory.test_add_runtime import _runtime

    assert _runtime(add_store, project_db, hub, formation_count=2).form_space("s")["ran"]
    (topic["id"],) = [row["id"] for row in add_store.read_topics("s")]
    _add(
        acceptance,
        "t3",
        "We raised the limit to 16. The limit is too low. Tune it and retest.",
        reply="I tuned the pool limit. Pool tests passed after tuning the limit.",
        conversation="c",
    )
    drain(project_db, steps)
    _check(
        hub,
        [
            "episode.assign",
            "episode.extract.experience",
            "exp.merge",
            "dec.status",
        ],
    )
