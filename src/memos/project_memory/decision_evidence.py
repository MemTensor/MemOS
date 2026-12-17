"""Original member quotes and measured values shared by extraction and Decision status."""

from __future__ import annotations

import re

from decimal import Decimal

from .types import time_key


# Recognize spelling variants without converting between units.
_UNITS = {
    alias: names.split()[0]
    for names in (
        "ms msec millisecond milliseconds 毫秒",
        "s sec secs second seconds 秒",
        "min mins minute minutes 分钟",
        "h hr hrs hour hours 小时",
        "d day days 天 日",
        "week weeks 周",
        "month months 个月",
        "year years 年",
        "times time 次",
        "% percent ％",
        "bytes byte 字节",
        "kb",
        "mb",
        "gb",
        "tb",
        "kib",
        "mib",
        "gib",
        "tib",
    )
    for alias in names.split()
}
QUANTITY = re.compile(
    r"(?<![a-zA-Z0-9_./])([+-]?\d+(?:\.\d+)?)"
    rf"(?:[\s-]*({'|'.join(_UNITS)})(?![a-zA-Z]))?",
    re.IGNORECASE,
)


def quantities(text: str) -> set[tuple[Decimal, str]]:
    return {(Decimal(n), _UNITS.get(unit.lower(), "")) for n, unit in QUANTITY.findall(text)}


def unsupported_quantities(content: str, quotes: list[str]) -> list[str]:
    """Compare each value with its cited unit, allowing counts with an implicit 'times'."""

    def values(text: str) -> set[tuple[Decimal, str]]:
        return {(n, "" if unit == "times" else unit) for n, unit in quantities(text)}

    supported = set().union(*(values(q) for q in quotes))
    return [f"{n}{unit}" for n, unit in sorted(values(content) - supported)]


def speaker_role(member: dict, name: str) -> str | None:
    """A role declared in a speaker header is context, never proof of authority."""
    if role := member.get("author_role"):
        return role if isinstance(role, str) else None
    # Require the actual member name at the start, not a third party in quoted prose.
    header = re.match(
        rf"^(?:\[[^\]\n]{{1,64}}\]\s*)?{re.escape(name)}\s*\(([^()\r\n]{{1,64}})\)",
        member.get("content") or "",
    )
    return header.group(1).strip() if header else None


def member_support(
    earlier: dict, primary: dict, ref: dict, episode_id: str | None, conversation_id: str | None
) -> dict | None:
    """Resolve an earlier member quote without transferring authorship to that member."""
    author = earlier.get("role_id") or earlier.get("origin_user_id") or earlier.get("user_id")
    text = earlier.get("content") or ""
    seq, final_seq = earlier.get("message_seq"), primary.get("message_seq")
    if (
        not author
        or not episode_id
        or earlier["role"] not in {"user", "member"}
        or str(earlier["message_id"]) != ref.get("message_id")
        or earlier["message_id"] == primary["message_id"]
        or earlier.get("conversation_key") != primary.get("conversation_key")
        or (seq is not None and final_seq is not None and seq >= final_seq)
        or time_key(earlier["chat_time"]) > time_key(primary["chat_time"])
        or ref.get("source_path") != "/content"
        or not 0 <= ref["start"] < ref["end"] <= len(text)
    ):
        return None
    name = earlier.get("role_name") or str(author)
    return {
        "type": "supporting",
        "message_id": str(earlier["message_id"]),
        "episode_id": episode_id,
        "conversation_id": conversation_id,
        "user_ids": [str(author)],
        "author_name": name,
        "author_role": speaker_role(earlier, name),
        "quote": text[ref["start"] : ref["end"]],
        "ref": ref,
    }


def supporting_quotes(row: dict) -> list[dict]:
    """Project verified member quotes without internal source coordinates."""
    if "extra" in row:
        sources = [s for s in row["extra"].get("sources") or [] if s.get("type") == "supporting"]
    else:
        sources = row.get("supporting_sources") or []
    return [{k: s[k] for k in ("message_id", "author_name", "quote")} for s in sources]
