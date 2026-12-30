"""Check eligibility for Topic creation before naming or assigning work."""

from __future__ import annotations

from memos.project_memory import config

from .formation_policy import maturity
from .judge import (
    TOPIC_JEV_CONFIDENCE,
    ModelError,
    ModelHub,
    log_model_issue,
    model_failure_category,
)
from .topic_rules import CREATION_RULES, WORK_RULES


_SCOPE = "episode.formation.create"
_CHOICES = {
    "create": "Independent new deliverable supported by a decision or verifiable outcome.",
    "assign": "Advances an existing specific deliverable. Check its Topic in a separate step.",
    "stage": "Insufficient evidence, ambiguous object or only a status inquiry.",
}


_COLD_CONFIDENCE = config.COLD_TOPIC_CONFIDENCE


def creation_choices(
    hub: ModelHub, inputs: dict, instructions: str, *, topic_counts: dict[str, int] | None = None
) -> dict[str, str] | None:
    """Return one route per Episode. Only an unavailable judgment needs the business fallback."""
    if getattr(hub, "has_topic_jev", False) is not True:
        return None
    questions = {
        ep["id"]: {
            "type": "choice",
            "question": f"Under rules, does Episode {ep['id']} warrant a new Topic?",
            "criteria": _CHOICES,
        }
        for ep in inputs["episodes"]
    }
    state = {"rules": WORK_RULES + CREATION_RULES + instructions, **inputs}
    try:
        answers = hub.judge(_SCOPE, state, questions)
    except ModelError as exc:
        log_model_issue(_SCOPE, model_failure_category(exc), action="fallback", error=exc)
        return None
    choices = {}
    for eid, answer in answers.items():
        minimum = TOPIC_JEV_CONFIDENCE
        if answer.value == "create":
            progress = maturity((topic_counts or {}).get(eid))
            minimum = round(_COLD_CONFIDENCE + progress * (minimum - _COLD_CONFIDENCE), 4)
        choices[eid] = (
            "stage"
            if answer.confidence is not None and answer.confidence < minimum
            else answer.value
        )
    return choices
