"""M02 Episode boundary and closure: when an Episode closes, and did the member switch work.

Two decisions live here:

- **Closure** (`CloseRules`). Acceptance (M01) stores the messages; every reason an Episode
  closes comes from M02: idle or maximum wait, Turn count, input volume, a changed domain set,
  a Turn that does not continue the range, and a work switch.
- **A work switch** (`judge_switch`). Every Add asks one yes/no question per new Turn, comparing
  it with the Turn before it (for the first new Turn, the open Episode's last Turn). A switch
  closes the Episode before that Turn, so a closed Episode never holds two pieces of work and
  extraction starts at once instead of waiting for the idle timeout.

Extraction asks one further question, `continues`: does the Episode's first Turn continue the
previous Episode's work? Only that answer needs the previous Episode's summary, which is ready
only after it has been extracted, so it stays in the extraction stage. `unsure` never splits and
counts as continuing, so doubt keeps the conservative default. Answers are a few tokens without
free-text reasons, so a cheaper judge model or a Jev backend can serve them.
"""

from __future__ import annotations

import logging
import os

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from .add_extraction import _shorten
from .judge import NO, YES, ModelError


if TYPE_CHECKING:
    from datetime import datetime

    from .judge import ModelHub


logger = logging.getLogger(__name__)

# Stated once in the material; each question only names the Turn it asks about.
_RULE = (
    "工作指一个功能、接口、配置项、规则、文档或分析产出。同一工作的追问、修正、补充要求、验收、"
    "测试和发布前检查都不算转换；寒暄、致谢和结束语不算新工作。只有转到可以独立交付、结论互不影响"
    "的另一项工作才算转换。"
)
_SWITCH = "按 `rule`，`turns` 里的第 {i} 轮是否转到了与 `before` 不同的另一项工作？"
_CONTINUES = "按 `rule`，`turn` 是否接着 `previous` 的那项工作？"

_MEMBER_CHARS = 1200
_AGENT_CHARS = 400


@dataclass(frozen=True)
class CloseRules:
    """When an Episode closes. M01 stores messages; M02 owns every threshold."""

    idle_seconds: int = 15 * 60
    wait_seconds: int = 30 * 60
    max_turns: int = 8
    max_characters: int = 12_000 * 2

    def __post_init__(self) -> None:
        if min(self.idle_seconds, self.wait_seconds, self.max_turns, self.max_characters) <= 0:
            raise ValueError("Project memory Episode thresholds must be positive")

    @classmethod
    def from_env(cls) -> CloseRules:
        return cls(
            idle_seconds=int(os.getenv("PROJECT_MEMORY_EPISODE_IDLE_SECONDS", str(15 * 60))),
            wait_seconds=int(os.getenv("PROJECT_MEMORY_EPISODE_WAIT_SECONDS", str(30 * 60))),
            max_turns=int(os.getenv("PROJECT_MEMORY_EPISODE_MAX_TURNS", "8")),
            max_characters=2 * int(os.getenv("PROJECT_MEMORY_EPISODE_MAX_TOKENS", "12000")),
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

    def before_turn(
        self,
        *,
        domains_changed: bool = False,
        contiguous: bool = True,
        switched: bool = False,
    ) -> str | None:
        """Why the Episode must close before this Turn is appended."""
        if not contiguous:
            return "interleaved"
        if domains_changed:
            return "domain_change"
        return "work_switch" if switched else None

    def after_turn(
        self, *, turns: int, characters: int, has_conversation: bool = True
    ) -> str | None:
        """Why the Episode must close once this Turn is part of it."""
        if not has_conversation:
            return "no_conversation"
        if turns >= self.max_turns:
            return "turn_count"
        if characters >= self.max_characters:
            return "volume"
        return None


# Kept so older imports (acceptance, legacy migration) keep working.
AcceptanceSettings = CloseRules


@dataclass(frozen=True)
class Boundary:
    """Where the member's work starts in an Episode, and whether it continues the previous one."""

    starts: tuple[int, ...]
    continues_previous: bool
    reasons: tuple[str, ...] = ()
    judged: bool = True


@dataclass(frozen=True)
class Switch:
    """New Turns of one Add that start another piece of work (indexes into the request)."""

    starts: tuple[int, ...] = ()
    judged: bool = False


def turn_text(turn: dict[str, Any]) -> dict[str, str]:
    """A Turn's member words and Agent reply, shortened for the judge."""
    return {
        "member": _shorten(str(turn.get("member") or ""), _MEMBER_CHARS),
        "agent": _shorten(str(turn.get("agent") or ""), _AGENT_CHARS),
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
        f"t{index}": {"type": "noul", "instructions": _SWITCH.format(i=index)}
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
        logger.warning("Project Episode switch judgment failed (%s); keeping one Episode", exc)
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
    return {"continues": {"type": "noul", "instructions": _CONTINUES}}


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
