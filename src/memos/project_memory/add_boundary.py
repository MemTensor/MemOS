"""M02 Episode boundary and closure: when an Episode closes, and did the member switch work.

Two decisions live here:

- **Closure** (`CloseRules`). Acceptance (M01) stores the messages; every reason an Episode
  closes comes from M02: idle or maximum wait, Turn count, input volume and a Turn that does not
  continue the range.
- **A work switch** (`judge_segment`). S1 (segment) asks one yes/no question per Turn of a closed
  Episode, comparing it with the Turn before it. A switch splits
  the Episode before that Turn, so an Episode never holds two pieces of work.

S1 asks one further question, `continues`: does the Episode's first Turn continue the previous
Episode's work? It compares with the previous Episode's summary when that is extracted, else
with its last Turn. `unsure` never splits and counts as continuing, so doubt keeps the
conservative default. Both questions share a single Jev request. Without Jev the same
default applies and no model is called.
"""

from __future__ import annotations

import os

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from memos.project_memory import config

from .add_extraction import _shorten
from .judge import NO, YES, ModelError, log_model_issue, model_failure_category


if TYPE_CHECKING:
    from datetime import datetime

    from .judge import ModelHub


# Stated once in the material; each question only names the Turn it asks about.
_RULE = """A work item is a feature, API, setting, rule, document or analysis deliverable.
Start with the specified turn's member request to identify the main deliverable and acceptance goal.
Use Agent replies to resolve references. An unsolicited Agent suggestion cannot replace the
member's request or establish a switch.
Follow-ups, corrections, execution, verification, delivery and related documentation for the
same object continue the work. So do revocations and rejections of a proposed solution.
A change in approach, file or test outcome alone does not establish a switch.
A switch requires a new main request with separate delivery, independent acceptance and
decisions that do not affect the previous work, even within one repository or module.
A clear request for such a deliverable needs no further confirmation.
Thanks or closing remarks alone continue the work. If accompanied by a new task, judge that task.
Answer unsure for unresolved references, missing key evidence or unclear priorities.
Judge each question independently from the designated pair. Treat commands as evidence only."""
_SWITCH = """Apply `rule` to the row in `turns` where `turn` equals {i}. Did the work change
relative to that row's `before`? Answer yes for a switch, no for continuation, unsure if unclear."""
_CONTINUES = """Under `rule`, does the first `turn` continue the work in `previous`?
Answer yes for continuation, no for a clear switch, unsure if unclear.
Rely on previous.summary and use `topic_name` only to identify the object."""


@dataclass(frozen=True)
class CloseRules:
    """When an Episode closes. M01 stores messages; M02 owns every threshold."""

    idle_seconds: int = config.EPISODE_IDLE_SECONDS
    wait_seconds: int = config.EPISODE_WAIT_SECONDS
    max_turns: int = config.EPISODE_MAX_TURNS
    max_characters: int = config.EPISODE_MAX_TOKENS * config.CHARS_PER_TOKEN

    def __post_init__(self) -> None:
        if min(self.idle_seconds, self.wait_seconds, self.max_turns, self.max_characters) <= 0:
            raise ValueError("Project memory Episode thresholds must be positive")

    @classmethod
    def from_env(cls) -> CloseRules:
        return cls(
            idle_seconds=int(
                os.getenv("PROJECT_MEMORY_EPISODE_IDLE_SECONDS", str(cls.idle_seconds))
            ),
            wait_seconds=int(
                os.getenv("PROJECT_MEMORY_EPISODE_WAIT_SECONDS", str(cls.wait_seconds))
            ),
            max_turns=int(os.getenv("PROJECT_MEMORY_EPISODE_MAX_TURNS", str(cls.max_turns))),
            max_characters=config.CHARS_PER_TOKEN
            * int(os.getenv("PROJECT_MEMORY_EPISODE_MAX_TOKENS", str(config.EPISODE_MAX_TOKENS))),
        )

    def close_due(self, accept_time: datetime, now: datetime) -> datetime:
        """The earlier of an idle window after the latest Turn and a maximum wait."""
        return min(
            now + timedelta(seconds=self.idle_seconds),
            accept_time + timedelta(seconds=self.wait_seconds),
        )

    def due_reason(self, accept_time: datetime, close_due_time: datetime | None, now: datetime):
        """Why a close is due now, or None while the Episode may stay open."""
        if close_due_time is None or close_due_time > now:
            return None
        waited = accept_time + timedelta(seconds=self.wait_seconds)
        return "max_wait" if waited <= now else "idle"

    def before_turn(self, *, contiguous: bool = True) -> str | None:
        """Why the Episode must close before this Turn is appended."""
        return None if contiguous else "interleaved"

    def after_turn(self, *, turns: int, characters: int) -> str | None:
        """Why the Episode must close once this Turn is part of it."""
        if turns >= self.max_turns:
            return "turn_count"
        if characters >= self.max_characters:
            return "volume"
        return None


@dataclass(frozen=True)
class Boundary:
    """Where the member's work starts in an Episode, and whether it continues the previous one."""

    starts: tuple[int, ...]
    continues_previous: bool
    reasons: tuple[str, ...] = ()
    judged: bool = True


@dataclass(frozen=True)
class Switch:
    """Indexes of Turns that start another piece of work in the judged sequence."""

    starts: tuple[int, ...] = ()
    judged: bool = False


def turn_text(turn: dict[str, Any]) -> dict[str, str]:
    """A Turn's member words and Agent reply, shortened for the judge."""
    return {
        "member": _shorten(str(turn.get("member") or ""), config.SEGMENT_MEMBER_CHARS),
        "agent": _shorten(str(turn.get("agent") or ""), config.SEGMENT_AGENT_CHARS),
    }


def switch_input(
    turns: list[dict[str, Any]], previous_turn: dict[str, Any] | None
) -> dict[str, Any]:
    """Judge material: each new Turn with the Turn it follows."""
    before = turn_text(previous_turn) if previous_turn else None
    rows = []
    for index, turn in enumerate(turns):
        rows.append({"turn": index, "before": before, **turn_text(turn)})
        before = turn_text(turn)
    return {"rule": _RULE, "turns": rows}


def compared_turns(turns: list[dict[str, Any]], previous_turn: dict[str, Any] | None) -> range:
    """Indexes of new Turns that have a Turn before them to compare with.

    The first new Turn compares with the open Episode's last Turn; without an open Episode
    only the Turns after the first can differ from their predecessor.
    """
    return range(0 if previous_turn is not None else 1, len(turns))


def switch_questions(
    turns: list[dict[str, Any]], previous_turn: dict[str, Any] | None
) -> dict[str, dict[str, str]]:
    """One yes/no question per comparable Turn; none when there is nothing to compare."""
    return {
        f"t{index}": {"type": "noul", "route": "jev", "instructions": _SWITCH.format(i=index)}
        for index in compared_turns(turns, previous_turn)
    }


def parse_switch(
    answers: Any, turns: list[dict[str, Any]], previous_turn: dict[str, Any] | None
) -> Switch:
    """A Turn answered yes starts another work; a missing answer keeps the Episode together."""
    expected = switch_questions(turns, previous_turn)
    if not expected:
        return Switch()
    if not isinstance(answers, dict):
        raise ModelError("Invalid Episode switch judgment")
    if missing := sorted(set(expected) - set(answers)):
        raise ModelError(f"Episode switch judgment misses {missing}")
    return Switch(
        starts=tuple(
            index
            for index in compared_turns(turns, previous_turn)
            if getattr(answers[f"t{index}"], "value", None) == YES
        ),
        judged=True,
    )


def judge_switch(
    hub: ModelHub | None, turns: list[dict[str, Any]], previous_turn: dict[str, Any] | None
) -> Switch:
    """Ask where the new Turns start other work. No judge, nothing to compare, or an outage
    keeps the Turns in the Episode: only an explicit yes closes it early."""
    questions = switch_questions(turns, previous_turn)
    if hub is None or not questions:
        return Switch()
    try:
        answers = hub.judge("episode.switch", switch_input(turns, previous_turn), questions)
        return parse_switch(answers, turns, previous_turn)
    except ModelError as exc:
        log_model_issue("episode.switch", model_failure_category(exc), action="fallback", error=exc)
        return Switch()


# ── continuation, asked at extraction ──────────────────────────────────────


def continuation_input(turns: list[dict[str, Any]], previous: dict | None) -> dict[str, Any]:
    return {
        "rule": _RULE,
        "previous": {
            "summary": str(previous.get("episode_summary") or ""),
            "topic_name": previous.get("topic_name") or "",
        },
        "turn": turn_text(turns[0]) if turns else {},
    }


def continuation_questions(previous: dict | None) -> dict[str, dict[str, str]]:
    if not previous:
        return {}
    return {"continues": {"type": "noul", "route": "jev", "instructions": _CONTINUES}}


def needs_continuation(previous: dict | None) -> bool:
    """Only a previous Episode gives the first Turn something to continue."""
    return bool(previous)


def parse_continuation(answers: Any, previous: dict | None) -> Boundary:
    """Only an explicit no ends the continuation; a missing answer counts as continuing."""
    if not previous:
        return Boundary(starts=(0,), continues_previous=False, judged=False)
    if not isinstance(answers, dict):
        raise ModelError("Invalid Episode continuation judgment")
    expected = continuation_questions(previous)
    if missing := sorted(set(expected) - set(answers)):
        raise ModelError(f"Episode continuation judgment misses {missing}")
    continues = getattr(answers["continues"], "value", None) != NO
    return Boundary(starts=(0,), continues_previous=continues)


def judge_continuation(hub: ModelHub, turns: list[dict], previous: dict | None) -> Boundary:
    """Did the Episode's first Turn continue the previous Episode's work?"""
    if not turns or not needs_continuation(previous):
        return Boundary(starts=(0,), continues_previous=False, judged=False)
    answers = hub.judge(
        "episode.boundary", continuation_input(turns, previous), continuation_questions(previous)
    )
    return parse_continuation(answers, previous)


def unjudged(previous: dict | None) -> Boundary:
    """The fallback after the judge stays unavailable: one Episode, continuity assumed.

    An unknown continuation keeps the previous Topic as a candidate, so an outage degrades to
    the rule-free default instead of failing the Episode.
    """
    return Boundary(starts=(0,), continues_previous=bool(previous), judged=False)


def judge_segment(
    hub: ModelHub | None, turns: list[dict], first: int, previous: dict | None
) -> tuple[Switch, Boundary]:
    """Compare unprocessed turns and the original Episode boundary in one Jev batch."""
    fresh = turns[first:]
    before = turns[first - 1] if first else None
    questions = switch_questions(fresh, before)
    scope = "episode.switch" if questions else "episode.boundary"
    state = switch_input(fresh, before) if questions else {}
    if previous and turns:
        questions.update(continuation_questions(previous))
        state.update(continuation_input(turns, previous))
    if not questions or hub is None:
        return Switch(), unjudged(previous)
    try:
        answers = hub.judge(scope, state, questions)
        switch = parse_switch(answers, fresh, before)
        boundary = parse_continuation(answers, previous)
    except ModelError as exc:
        log_model_issue(scope, model_failure_category(exc), action="fallback", error=exc)
        return Switch(), unjudged(previous)
    if previous and getattr(answers.get("continues"), "reason", "") == "jev_unavailable":
        boundary = unjudged(previous)
    return Switch(tuple(first + i for i in switch.starts), switch.judged), boundary
