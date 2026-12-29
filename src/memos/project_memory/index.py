"""Tokenization for result diversity and the retrieval projection models."""

import json
import math
import re

from collections.abc import Iterable, Iterator

from pydantic import BaseModel, Field


TOKEN = re.compile(r"[\u3400-\u9fff]+|[^\W_]+(?:_[^\W_]+)*", re.UNICODE)


RRF_K = 60


def reciprocal_rank(rank: int, weight: float = 1.0) -> float:
    """Contribution of a one-based rank to reciprocal rank fusion."""
    return weight / (RRF_K + rank)


def fuse_rankings(rankings: Iterable[Iterable[str]], *, limit: int) -> list[tuple[str, float]]:
    """Fuse equally weighted rankings of distinct IDs, with stable ties."""
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, key in enumerate(ranking, 1):
            scores[key] = scores.get(key, 0.0) + reciprocal_rank(rank)
    return sorted(scores.items(), key=lambda item: (-item[1], item[0]))[:limit]


def terms(text: str) -> Iterator[str]:
    # PostgreSQL's simple dictionary treats an entire unspaced Chinese phrase as one word.
    for match in TOKEN.finditer(re.sub(r"([\u3400-\u9fff]+)", r" \1 ", text.casefold())):
        word = match.group()
        if "\u3400" <= word[0] <= "\u9fff" and len(word) > 1:
            yield from (word[i : i + 2] for i in range(len(word) - 1))
        else:
            yield word[:128]


class Statement(BaseModel):
    id: str | None = None
    content: str
    subject: str | None = None
    time: str
    user_ids: list[str]
    reason: str | None = None
    sources: list[dict] = Field(default_factory=list)
    change_sources: list[dict] | None = None


class Entry(Statement):
    id: str = Field(min_length=1)


class Experience(Entry):
    task_intent: str | None = None
    exp_status: str | None = None
    confidence: float | None = None
    lifecycle: str | None = None
    card: dict | None = None
    version: int | None = None


class DecisionVersion(Statement):
    conflicts: list[Statement] = Field(default_factory=list)


class Decision(Entry):
    update_time: str | None = None
    user_labels: dict[str, str] = Field(default_factory=dict)
    history: list[DecisionVersion] = Field(default_factory=list)
    conflicts: list[Statement] = Field(default_factory=list)


class Topic(BaseModel):
    id: str = Field(min_length=1)
    topic_name: str
    topic_summary: str
    topic_description: str
    create_time: str
    update_time: str
    sources: list[dict] = Field(default_factory=list)
    decisions: list[Decision] = Field(default_factory=list)
    experiences: list[Experience] = Field(default_factory=list)
    timeline: list[Entry] = Field(default_factory=list)


class Vector(BaseModel):
    model: str = Field(min_length=1)
    values: list[float] = Field(min_length=1)

    def sql_value(self) -> str:
        if not all(math.isfinite(x) for x in self.values) or not any(self.values):
            raise ValueError("Embedding must be finite with a non-zero norm")
        return json.dumps(self.values, allow_nan=False)
