"""Evidence checks after generation. Never ask a model to approve an unsupported value."""

from memos.project_memory.add_evidence import OMISSION, omitted_spans, unwitnessed_tokens


def unsupported_values(content: str, evidence: str, *, space_decision: bool) -> list[str]:
    """The full-space extractor can convert units but cannot invent identifiers or paths."""
    return sorted(unwitnessed_tokens(content, evidence, check_numbers=not space_decision))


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
