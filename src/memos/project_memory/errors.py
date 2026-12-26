"""Stable project memory error codes.

The plugin maps service message prefixes to a reason in its own HTTP error handler.
Keep the prefixes in sync with the service so clients can rely on the reason code.
"""

from __future__ import annotations

from typing import Any


# Match (message prefix, HTTP status, reason) in order, most specific first.
REASONS: list[tuple[str, int, str]] = [
    ("Space not found", 404, "SPACE_NOT_FOUND"),
    ("project_id must not be empty", 400, "FIELD_EMPTY"),
    ("space_name must not be empty", 400, "FIELD_EMPTY"),
    ("user_id and space_ids are required", 422, "SCOPE_REQUIRED"),
    ("space_ids accepts at most", 422, "TOO_MANY_SPACES"),
    ("space_ids", 422, "INVALID_PARAM"),
]


def reason_of(message: Any) -> str | None:
    text = str(message or "")
    for prefix, _status, reason in REASONS:
        if text.startswith(prefix):
            return reason
    return None


def http_error(status: int, message: Any) -> Exception:
    """Build an HTTP exception with a reason for the plugin handler or the core fallback."""
    from memos.api.handlers.project_view import ProjectHTTPError

    return ProjectHTTPError(status, str(message), reason_of(message))


def from_service(e: Exception) -> Exception:
    """Convert a service lookup or validation error to an HTTP error with a reason."""
    return http_error(404 if isinstance(e, LookupError) else 400, e)
