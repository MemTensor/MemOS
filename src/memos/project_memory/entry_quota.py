"""S4 failures preserve the successful part of a multi-operation write."""

from typing import Any

from .entry_conflicts import timed_out


def formation_errors(plan: dict) -> dict[str, dict]:
    """Keep a batch timeout local to its Episode, even after the plan is removed."""
    errors = {}
    for op in timed_out(plan):
        eid = op["episode_id"]
        error = errors.setdefault(
            eid,
            {
                "reason": "VERSION_CONFLICT_RETRY_EXHAUSTED",
                "retry_exhausted": True,
                "attempt": 0,
                "partial_result": {"commit_receipt": {"timed_out": []}},
            },
        )
        error["attempt"] = max(error["attempt"], op["retries"] + 1)
        error["partial_result"]["commit_receipt"]["timed_out"].append(op)
    return errors


def conflict_error(job: Any, plan: dict) -> dict | None:
    failed = timed_out(plan)
    if not failed:
        return None
    error = exhausted(job, "VERSION_CONFLICT_RETRY_EXHAUSTED", max(op["retries"] for op in failed))
    committed = {}
    for did, draft in plan["s4_conflicts"].items():
        keys = sorted(op["entry_id"] for op in draft["ops"].values() if op["state"] == "committed")
        if keys:
            committed[did] = keys
    error["partial_result"].update(
        commit_state="partial" if committed or job.topic_ids else "not_committed",
        commit_receipt={"committed": committed, "timed_out": failed},
    )
    return error


def exhausted(job: Any, reason: str, retries: int) -> dict[str, Any]:
    """PipelineError for an exhausted S4 operation. Unregistered codes stay null."""
    return {
        "code": None,
        "reason": reason,
        "message": "项目记忆条目写入重试已耗尽",
        "origin": {"module": "EntryStep", "operation": "write", "stage": "organizing"},
        "context": {
            "task_id": next(iter(getattr(job, "task_ids", []) or []), None),
            "episode_id": job.episode_id,
            "space_id": getattr(job, "space_id", None),
        },
        "retryable": False,
        "retry_exhausted": True,
        "attempt": retries + 1,
        "causes": [],
        "causes_truncated": False,
        "partial_result": {
            "trajectory_saved": True,
            "preparation": "invalidated",
            "commit_state": "not_committed",
            "commit_receipt": None,
            "topic_ids": list(job.topic_ids or []),
            "created_topic_ids": [],
            "staged_episode_ids": [],
        },
    }
