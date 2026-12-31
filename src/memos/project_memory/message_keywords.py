"""Select plain-text keywords for PostgreSQL message search."""

import re

from collections import Counter
from collections.abc import Callable
from functools import cache

from memos.log import get_logger
from memos.memories.textual.tree_text_memory.retrieve.retrieve_utils import (
    StopwordManager,
    detect_lang,
)
from memos.project_dbs.message_rows import (
    EXTRA_KEYWORD_BONUS,
    MAX_EXTRA_KEYWORDS,
    MAX_MESSAGE_KEYWORDS,
)
from memos.project_memory.index import TOKEN


logger = get_logger(__name__)
# Jieba tags some technical qualifiers, including the Chinese term for timeout, as "b".
_ALLOW_POS = ("n", "nr", "nrt", "ns", "nt", "nz", "vn", "v", "t", "eng", "m", "b")
_IDENTIFIER = re.compile(r"(?<![a-zA-Z0-9_])[a-zA-Z][a-zA-Z0-9]*(?:_[a-zA-Z0-9]+)+")
_ASCII_WORD = re.compile(r"[a-z0-9_]+")


def _keyword_limit(query: str, *, word_count: int | None = None) -> int:
    """Keep room for both technical identifiers and the action in a project query."""
    if len(query) <= 12:
        return 2
    long_query = len(query) > 120 if word_count is None else word_count > 8
    return MAX_MESSAGE_KEYWORDS if long_query else 5


@cache
def chinese_extractor() -> Callable[..., list[str]] | None:
    """Load the optional tokenizer once, outside the search deadline."""
    try:
        import jieba

        from jieba.analyse import extract_tags

        jieba.initialize()
    except ImportError:
        return None
    except Exception as exc:
        logger.warning("Message keyword initialization failed (%s)", type(exc).__name__)
        return None
    return extract_tags


def _english_keywords(query: str) -> list[str]:
    # Keep project identifiers such as HTTP_409 intact. Counter preserves the
    # first occurrence for ties in the UserMemory / LongTermMemory weighting.
    words = TOKEN.findall(re.sub(r"(?<=\w)['’]s\b", "", query.casefold()))
    limit = _keyword_limit(query, word_count=len(words))
    counts = Counter(word for word in words if not StopwordManager.is_search_stopword(word))

    def score(word: str) -> int:
        return (
            counts[word] * 30
            + min(len(word), 16)
            + 10 * any(c.isdigit() for c in word)
            - 5 * (len(word) <= 2)
        )

    return sorted(counts, key=score, reverse=True)[:limit]


def coverage_bonus(content: str, keywords: tuple[str, ...]) -> float:
    """Reward distinct selected keywords once, including unspaced Chinese terms."""
    if len(keywords) < 2:
        return 0.0
    text = content.casefold()
    tokens = set(_ASCII_WORD.findall(text))
    matches = sum(word in tokens if word.isascii() else word in text for word in keywords)
    return EXTRA_KEYWORD_BONUS * min(MAX_EXTRA_KEYWORDS, max(0, matches - 1))


def message_fulltext_query(query: str) -> str:
    """Select bounded plain terms before checkout; no model or storage calls."""
    query = query.strip()
    if not query:
        return ""
    if detect_lang(query) != "zh":
        return " ".join(_english_keywords(query)) or query

    extract = chinese_extractor()
    if extract is None:
        return query
    limit = _keyword_limit(query)
    try:
        # Jieba would split snake_case names and error codes into separate terms.
        identifiers = _IDENTIFIER.findall(query)
        text = _IDENTIFIER.sub(" ", query) if identifiers else query
        tags = extract(text, topK=limit * 2, allowPOS=_ALLOW_POS)
    except Exception as exc:
        logger.warning("Message keyword extraction failed (%s)", type(exc).__name__)
        return query
    words = dict.fromkeys(
        tag.casefold()
        for tag in (*identifiers, *tags)
        if not StopwordManager.is_search_stopword(tag)
    )
    return " ".join(list(words)[:limit]) or query
