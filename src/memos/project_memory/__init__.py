"""Project Memory implements the MemOS `project` memory view.

The Add pipeline and memos.project_dbs share a PostgreSQL schema.

- plugin connects the Add runtime, Space and domain interfaces, and deletion hooks.
- service manages Spaces, domains and Topic removal.
- add_* accepts messages, segments Episodes, extracts drafts, assigns Topics,
  merges entries and commits changes.
- decision and experience modules define the merge rules.
- retrieval, store and views implement project search and get_memory.
- judge exposes judge() and write() for classification and generation.
- types defines decisions, experiences, Topics and actions.

Load the plugin lazily so the algorithms and storage can run without the full MemOS stack.
"""

from typing import Any


__all__ = ["CommunityProjectMemoryPlugin"]


def __getattr__(name: str) -> Any:
    if name == "CommunityProjectMemoryPlugin":
        from memos.project_memory.plugin import CommunityProjectMemoryPlugin

        return CommunityProjectMemoryPlugin
    raise AttributeError(name)
