"""Read project evidence sources."""


def source_records(record: dict, field: str = "sources") -> list[dict]:
    value = record.get(field)
    if isinstance(value, dict):
        return [value] if any(value.values()) else []
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict) and item]


def source_user_ids(source: dict) -> list[str]:
    value = source.get("user_ids")
    if isinstance(value, str):
        return [value] if value else []
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(member, str) for member in value):
        raise ValueError("Evidence member IDs must be strings")
    return list(dict.fromkeys(member for member in value if member))
