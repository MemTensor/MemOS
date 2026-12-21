"""Evidence checks after generation. Never ask a model to approve an unsupported value."""

import re

from decimal import Decimal

from memos.project_memory.add_evidence import OMISSION, omitted_spans, unwitnessed_tokens


# Match whole compound literals. Matching fragments independently lets a model
# recombine unrelated dates, version numbers, or ratios into a new value.
_LITERAL = re.compile(
    r"(?<![A-Za-z0-9_])(?:\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?|"
    r"\d+(?:\.\d+){2,}|\d+[:/]\d+|"
    r"\d+(?:\.\d+)?(?:[ -]*(?:[kKMGT]i?[bB](?:ps)?|%|milliseconds?|ms|seconds?|minutes?|hours?|s|毫秒|秒|分钟|小时)(?![a-zA-Z]))?)"
)
_DURATION = re.compile(
    r"(\d+(?:\.\d+)?)[ -]*(milliseconds?|ms|seconds?|s|minutes?|hours?|毫秒|秒|分钟|小时)"
)
_SCALE = {
    "millisecond": 1,
    "ms": 1,
    "毫秒": 1,
    "s": 1000,
    "second": 1000,
    "秒": 1000,
    "minute": 60000,
    "分钟": 60000,
    "hour": 3600000,
    "小时": 3600000,
}


def _literal(token: str) -> str:
    if match := _DURATION.fullmatch(token):
        unit = match[2]
        scale = _SCALE[unit] if unit in _SCALE else _SCALE[unit.removesuffix("s")]
        milliseconds = Decimal(match[1]) * scale
        return f"{milliseconds.normalize():f}ms"
    if re.fullmatch(r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?", token):
        return "-".join(str(int(v)) for v in re.findall(r"\d+", token))
    return token.replace(" ", "")


def unsupported_values(content: str, evidence: str, *, space_decision: bool) -> list[str]:
    """Check complete numeric literals where both sides supply explicit values."""
    missing = unwitnessed_tokens(content, evidence, check_numbers=not space_decision)
    if space_decision:
        # Common fractional durations are equivalent to their literal restatement.
        evidence = re.sub(r"(?i)half(?: a| an)?[ -](minute|hour|second)\b", r"0.5 \1", evidence)
        evidence = re.sub(r"半(分钟|小时|秒)", r"0.5 \1", evidence)
        supported = {_literal(v) for v in _LITERAL.findall(evidence)}
        # Spelled-out quantities are checked by the extraction prompt.
        if supported:
            missing.update(v for v in _LITERAL.findall(content) if _literal(v) not in supported)
    return sorted(missing)


def verify_results(
    checks: list[dict],
    sources: list[tuple[str, str, str]],
    clipped_sources: list[tuple[str, str]],
    member_roles: set[str],
) -> None:
    """Match each validation to a single field, preserving role and clipping constraints."""
    normalized = [" ".join(text.split()) for _, _, text in sources]
    for draft in checks:
        card = draft["card"]
        quote = card["validation"]
        needle = " ".join(quote.split())
        roles = [
            role for (_, role, _), text in zip(sources, normalized, strict=True) if needle in text
        ]
        if not roles and OMISSION in quote:
            roles = [role for role, text in clipped_sources for _ in omitted_spans(text, quote)]
            if len(roles) != 1:
                roles = []
        if roles:
            card["validation_witnessed"] = card.get("signal") != "user" or any(
                role in member_roles for role in roles
            )
        else:
            card["validation_witnessed"] = False
