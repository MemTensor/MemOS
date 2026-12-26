"""Evidence checks after generation. Never ask a model to approve an unsupported value."""

import re

from decimal import Decimal

from memos.project_memory._input_language import INPUT_PATTERNS, INPUT_TERMS
from memos.project_memory.add_evidence import has_omission, omitted_spans, unwitnessed_tokens


# Match whole compound literals. Matching fragments independently lets a model
# recombine unrelated dates, version numbers, or ratios into a new value.
_LITERAL = re.compile(INPUT_PATTERNS["literal"])
_DURATION = re.compile(INPUT_PATTERNS["duration"])
# Only a whole, unnamed scalar edit requires a separate source. Named edits
# and quotes that include the antecedent stay on the ordinary evidence path.
_REFERENCE_EDIT = re.compile(INPUT_PATTERNS["reference_edit"], re.I)
_TIMEOUT_SETTING = re.compile(INPUT_PATTERNS["timeout_setting"], re.I)
_UNRESOLVED_CONDITION = re.compile(INPUT_PATTERNS["unresolved_condition"], re.I)
_SCALE = {
    "millisecond": 1,
    "ms": 1,
    **INPUT_TERMS["duration_ms"],
    "s": 1000,
    "second": 1000,
    "minute": 60000,
    "hour": 3600000,
}


def _literal(token: str) -> str:
    if match := _DURATION.fullmatch(token):
        unit = match[2]
        scale = _SCALE[unit] if unit in _SCALE else _SCALE[unit.removesuffix("s")]
        milliseconds = Decimal(match[1]) * scale
        return f"{milliseconds.normalize():f}ms"
    if re.fullmatch(INPUT_PATTERNS["full_date"], token):
        return "-".join(str(int(v)) for v in re.findall(r"\d+", token))
    return token.replace(" ", "")


# A pure lookup supplies no authority even if the model paraphrases the
# question as a statement or quotes only the value, omitting punctuation.
_REQUEST = re.compile(INPUT_PATTERNS["lookup_request"], re.I)
_APPROVER = re.compile(INPUT_PATTERNS["approver"], re.I)
_LOOKUP = re.compile(INPUT_PATTERNS["lookup"], re.I)
# A period inside a decimal or filename is part of the value being looked up.
_SENTENCE_END = r"[。!！?？;；\n]|\.(?=\s|$)"
_EXECUTION = re.compile(INPUT_PATTERNS["execution"], re.I)
_ATTRIBUTION = re.compile(INPUT_PATTERNS["attribution"], re.I)


def approver_lookup(text: str) -> bool:
    """Require a question about authorship and no independent statement."""
    text = text.strip()
    if not text.endswith(("?", "？")) and not _REQUEST.match(text):
        return False
    if re.search(
        INPUT_PATTERNS["approval"],
        text,
        re.I,
    ):
        return False
    clauses = re.split(_SENTENCE_END + r"|[,，]", _REQUEST.sub("", text))
    parts = [c.strip() for c in clauses if c.strip()]
    return any(_APPROVER.search(c) for c in parts) and all(
        _APPROVER.search(c) or _LOOKUP.search(c) for c in parts
    )


def repeats_approval(text: str, start: int, end: int) -> bool:
    """Check the quoted answer, including attribution just after a clipped value."""
    quote = text[start:end]
    # An execution result can itself mention the person who confirmed it.
    # Only the quoted span can supply that result, never a neighboring clause.
    if _EXECUTION.search(quote):
        return False
    # A multi-clause quote can combine the answer with a separate change.
    # Do not veto that change just because another clause names the approver.
    if any(
        re.search(INPUT_PATTERNS["reported_change"], part, re.I) and not _ATTRIBUTION.search(part)
        for part in re.split(_SENTENCE_END + r"|[,，]", quote)
    ):
        return False
    boundary = _SENTENCE_END + r"|[,，]"
    before = re.split(boundary, text[max(0, start - 80) : start])[-1]
    tail = re.split(boundary, text[end : end + 80], maxsplit=2)
    clause = before + quote + tail[0]
    if _ATTRIBUTION.search(clause):
        return True
    # Only a restated setting can borrow attribution from a following clause.
    # An adjacent report of a pause, recovery or delivery stands on its own.
    return bool(
        len(tail) > 1
        and text[end + len(tail[0]) :].startswith(("，", ","))
        and re.search(INPUT_PATTERNS["current_value"], clause, re.I)
        and _ATTRIBUTION.search(tail[1])
    )


def unresolved_condition(quote: str) -> bool:
    """An absent prerequisite cannot be inferred from a reference to a prior agreement."""
    # A longer quote may itself spell out the prerequisite in another clause.
    if re.search(r"[，,；;:：。.!！?？]", quote.strip().rstrip("。.!！")):
        return False
    return bool(_UNRESOLVED_CONDITION.search(quote))


def incomplete_edit(quote: str) -> str | None:
    """Identify a bare reference or a timeout assignment without a unit."""
    text = quote.strip(" 。.!！").strip()
    values = list(_LITERAL.finditer(text))
    if len(values) != 1 or values[0].end() != len(text):
        return None
    prefix = text[: values[0].start()]
    value = values[0].group()
    if _REFERENCE_EDIT.fullmatch("".join(prefix.split())):
        return value
    if re.fullmatch(r"\d+(?:\.\d+)?", value) and _TIMEOUT_SETTING.search(prefix):
        return value
    return None


def inherits_duration(value: str, previous: str, missing: list[str]) -> bool:
    """Allow only the exact new number with the single cited duration's unit."""
    prior = _LITERAL.findall(previous)
    if len(prior) != 1 or len(missing) != 1:
        return False
    old = _DURATION.fullmatch(prior[0])
    new = _DURATION.fullmatch(missing[0])
    return bool(
        old and new and value == new[1] and _literal(value + old[2]) == _literal(missing[0])
    )


def copied_reply_clause(content: str, evidence: str, replies: list[str]) -> bool:
    """Compare whole clauses, without judging a paraphrase by word overlap."""

    def clauses(text: str) -> set[str]:
        parts = re.split(r"[。！？，；\n]|[.!?,;](?=\s|$)", text)
        return {part.strip() for part in parts if part.strip()}

    parts = clauses(content)
    if len(parts) < 2:
        return False
    extra = {part for part in parts if part not in evidence}
    return bool(extra) and any(extra.intersection(clauses(reply)) for reply in replies)


def unsupported_values(content: str, evidence: str, *, space_decision: bool) -> list[str]:
    """Require evidence for each numeric literal, allowing known equivalent forms."""
    missing = unwitnessed_tokens(content, evidence, check_numbers=not space_decision)
    if space_decision:
        # Common fractional durations are equivalent to their literal restatement.
        evidence = re.sub(r"(?i)half(?: a| an)?[ -](minute|hour|second)\b", r"0.5 \1", evidence)
        evidence = re.sub(INPUT_PATTERNS["half_duration"], r"0.5 \1", evidence)
        supported = {_literal(v) for v in _LITERAL.findall(evidence)}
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
        if not roles and has_omission(quote):
            roles = [role for role, text in clipped_sources for _ in omitted_spans(text, quote)]
            if len(roles) != 1:
                roles = []
        if roles:
            card["validation_witnessed"] = card.get("signal") != "user" or any(
                role in member_roles for role in roles
            )
        else:
            card["validation_witnessed"] = False
