"""Message identity within one conversation, including the preceding Episode."""

from __future__ import annotations

from collections import Counter
from typing import Any


class MessageIndex:
    """Give repeated client IDs unambiguous names for the entire extraction, before windowing."""

    def __init__(self, messages: list[dict], previous: list[dict] | None = None) -> None:
        previous = previous or []
        counts = Counter(str(row["message_id"]) for row in [*messages, *previous])
        self.aliases: dict[str, list] = {}
        self.by_id: dict[str, list[dict]] = {}

        def project(row: dict) -> dict:
            mid = str(row["message_id"])
            if counts[mid] > 1:
                seq = row.get("message_seq")
                alias = f"m{seq if seq is not None else len(self.aliases) + 1}"
                while alias in counts or alias in self.aliases:
                    alias = "_" + alias
                # JSON form also serves as a checkpoint guard across retries and upgrades.
                self.aliases[alias] = [mid, seq]
                row = {**row, "message_id": alias}
            self.by_id.setdefault(mid, []).append(row)
            return row

        self.current = [project(row) for row in messages]
        self.previous = [project(row) for row in previous]

    def restore(self, value: Any) -> Any:
        """Restore client IDs in structured evidence only. Keep the occurrence on SourceRefs."""
        if not self.aliases:
            return value
        if isinstance(value, list):
            return [self.restore(item) for item in value]
        if not isinstance(value, dict):
            return value

        result = {key: self.restore(item) for key, item in value.items()}
        for key in ("message_id", "snapshot_id"):
            alias = value.get(key)
            if isinstance(alias, str) and alias in self.aliases:
                result[key], seq = self.aliases[alias]
                if key == "message_id" and "source_path" in value and seq is not None:
                    result["message_seq"] = seq
        for key in ("message_ids", "input_truncations"):
            if isinstance(value.get(key), list):
                result[key] = [
                    self.aliases[mid][0] if isinstance(mid, str) and mid in self.aliases else mid
                    for mid in value[key]
                ]
        return result
