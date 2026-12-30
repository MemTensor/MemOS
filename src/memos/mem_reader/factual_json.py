"""Validate Qwen factual chat output without forcing quoted prose to end early."""

import json
import re

from typing import Any

from memos.exceptions import LLMResponseParseError
from memos.llms.openai import OpenAILLM
from memos.log import get_logger
from memos.types import MessageList


logger = get_logger(__name__)

_MEMORY_TYPES = ("UserMemory", "LongTermMemory")

# A repair must stay inside one string. Never consume a field separator,
# an object/array boundary, or the quote terminating the JSON string.
_MAX_QUOTE_REPAIRS = 64
_QUOTED_PHRASE = re.compile(r'"([^"\\\r\n{}]{1,128})(\\?)"(?!\s*(?:[,}\]:]|$))')
_RETRY_GUIDANCE = (
    '\nReturn only the complete JSON object with "memory list" and "summary". '
    'Escape embedded double quotes as \\" inside JSON strings. Preserve all text and fields.'
)


def needs_factual_quote_repair(llm: Any) -> bool:
    """Limit quote repair to the chat completions backend tested with this model."""
    return isinstance(llm, OpenAILLM) and llm.config.model_name_or_path == "qwen3.8-flash"


def _parse_facts(text: str) -> dict[str, Any]:
    if not isinstance(text, str):
        raise LLMResponseParseError("Expected text from the factual extractor")
    text = text.strip()
    fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.IGNORECASE | re.DOTALL)
    if fence:
        text = fence.group(1)

    # Repair only the quote that stopped the decoder. A global substitution
    # could also merge adjacent Chinese strings in a valid tags array.
    repairs = 0
    while True:
        try:
            result = json.loads(text)
            break
        except json.JSONDecodeError as exc:
            if exc.msg != "Expecting ',' delimiter" or repairs >= _MAX_QUOTE_REPAIRS:
                raise
            pair = _QUOTED_PHRASE.match(text, exc.pos - 1)
            if not pair or not pair[1].strip():
                raise
            # Brackets are allowed in prose only as complete, non-nested pairs.
            if re.search(r"[\[\]]", re.sub(r"\[[^\[\]]*\]", "", pair[1])):
                raise
            # The model may have already escaped the closing quote.
            escaped = '\\"' + pair[1] + '\\"'
            text = text[: pair.start()] + escaped + text[pair.end() :]
            repairs += 1
    if repairs:
        logger.info("Repaired %d embedded quote pairs in factual JSON", repairs)

    if not isinstance(result, dict) or not isinstance(result.get("memory list"), list):
        raise LLMResponseParseError("Expected a factual memory list")
    if not isinstance(result.get("summary"), str):
        raise LLMResponseParseError("Invalid factual summary")
    for item in result["memory list"]:
        if (
            not isinstance(item, dict)
            or not all(isinstance(item.get(k), str) and item[k].strip() for k in ("key", "value"))
            or item.get("memory_type") not in _MEMORY_TYPES
            or not isinstance(item.get("tags"), list)
            or not all(isinstance(tag, str) for tag in item["tags"])
        ):
            raise LLMResponseParseError("Invalid factual memory item")
    return result


class FactualJSONExhaustedError(LLMResponseParseError):
    """Both default factual responses were invalid. Skip just this chat window."""


def parse_factual_json(text: str, llm: OpenAILLM, messages: MessageList) -> dict[str, Any]:
    """Retry just the generation once, before any facts have been written."""
    try:
        return _parse_facts(text)
    except (ValueError, RecursionError, LLMResponseParseError) as exc:
        logger.warning("Retrying factual extraction after %s", type(exc).__name__)

    try:
        # Keep the original prompt intact and never feed malformed output back.
        retry_messages = [
            *messages[:-1],
            {**messages[-1], "content": messages[-1]["content"] + _RETRY_GUIDANCE},
        ]
        retry_text = llm.generate(retry_messages)
    except Exception as exc:
        # A failed retry must not enter the reader's raw-input fallback.
        raise LLMResponseParseError("Factual extraction failed after one retry") from exc

    try:
        return _parse_facts(retry_text)
    except (ValueError, RecursionError, LLMResponseParseError) as exc:
        # The logger supplies the trace ID. Never include the prompt, response or traceback.
        logger.warning(
            "factual_json_degraded model=%s attempts=2 reason=%s pos=%s chars=%s",
            llm.config.model_name_or_path,
            type(exc).__name__,
            getattr(exc, "pos", None),
            len(retry_text) if isinstance(retry_text, str) else None,
        )
        raise FactualJSONExhaustedError("Invalid factual response after one retry") from exc
