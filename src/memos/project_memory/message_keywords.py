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
    MAX_MESSAGE_KEYWORDS,
)
from memos.project_memory.index import TOKEN


logger = get_logger(__name__)
# Jieba tags some technical qualifiers, including the Chinese term for timeout, as "b".
_ALLOW_POS = ("n", "nr", "nrt", "ns", "nt", "nz", "vn", "v", "t", "eng", "m", "b")
_IDENTIFIER = re.compile(r"(?<![a-zA-Z0-9_])[a-zA-Z][a-zA-Z0-9]*(?:_[a-zA-Z0-9]+)+")


def _keyword_limit(count: int) -> int:
    """Keep the first 16 distinct terms, then one per four additional terms."""
    if count <= 16:
        return count
    return min(MAX_MESSAGE_KEYWORDS, 16 + (count - 16 + 3) // 4)


def _fallback_query(query: str) -> str:
    """Keep short raw fallbacks, but bound OR expansion if extraction fails."""
    words = TOKEN.findall(query.casefold())
    if len(words) <= MAX_MESSAGE_KEYWORDS:
        return query
    unique = list(dict.fromkeys(words))
    return " ".join(unique[: _keyword_limit(len(unique))])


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
    counts = Counter(word for word in words if not StopwordManager.is_search_stopword(word))

    def score(word: str) -> int:
        return (
            counts[word] * 30
            + min(len(word), 16)
            + 10 * any(c.isdigit() for c in word)
            - 5 * (len(word) <= 2)
        )

    return sorted(counts, key=score, reverse=True)[: _keyword_limit(len(counts))]


def message_fulltext_query(query: str) -> str:
    """Select bounded plain terms before checkout; no model or storage calls."""
    query = query.strip()
    if not query:
        return ""
    if detect_lang(query) != "zh":
        return " ".join(_english_keywords(query)) or _fallback_query(query)

    extract = chinese_extractor()
    if extract is None:
        return _fallback_query(query)
    try:
        # Jieba would split snake_case names and error codes into separate terms.
        identifiers = _IDENTIFIER.findall(query)
        text = _IDENTIFIER.sub(" ", query) if identifiers else query
        tags = extract(text, topK=None, allowPOS=_ALLOW_POS)
    except Exception as exc:
        logger.warning("Message keyword extraction failed (%s)", type(exc).__name__)
        return _fallback_query(query)
    words = dict.fromkeys(
        tag.casefold()
        for tag in (*identifiers, *tags)
        if not StopwordManager.is_search_stopword(tag)
    )
    return " ".join(list(words)[: _keyword_limit(len(words))]) or _fallback_query(query)
