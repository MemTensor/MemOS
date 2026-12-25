"""Keep local references in a model plan separate from other replies."""


def bind_references(parts: dict, updates: dict, reserved: set[str]) -> tuple[dict, dict]:
    """A model's retained refs are local to one reply, including on checkpoint replay."""
    collisions = reserved & parts.keys()
    if not collisions:
        return parts, updates
    aliases = {}
    index = 0
    for ref in sorted(collisions):
        while (label := f"_retained_{index}") in reserved or label in parts:
            index += 1
        aliases[ref] = label
        index += 1
    return (
        {aliases.get(k, k): v for k, v in parts.items()},
        {
            k: dict(v, target_id=aliases[v["target_id"]]) if v.get("target_id") in aliases else v
            for k, v in updates.items()
        },
    )
