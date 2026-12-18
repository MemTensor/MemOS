from unittest.mock import MagicMock

import pytest

from memos.mem_reader.read_multi_modal.multi_modal_parser import MultiModalParser
from memos.memories.textual.item import (
    SourceMessage,
    TextualMemoryItem,
    TreeNodeTextualMemoryMetadata,
)


@pytest.mark.parametrize("explicit_info", [None, {"user_id": "bob", "session_id": "s2"}])
def test_process_transfer_preserves_info(explicit_info):
    parser = MultiModalParser.__new__(MultiModalParser)
    parser.llm = MagicMock()
    parser.file_content_parser = MagicMock()
    parser.file_content_parser.rebuild_from_source.return_value = {"type": "file"}
    parser.file_content_parser.parse_fine.return_value = []
    context_items = [
        TextualMemoryItem(
            memory="File context",
            metadata=TreeNodeTextualMemoryMetadata(user_id="alice", session_id="s1"),
        )
    ]
    kwargs = {} if explicit_info is None else {"info": explicit_info}

    parser.process_transfer(
        SourceMessage(type="file", content="File content"),
        context_items=context_items,
        **kwargs,
    )

    parser.file_content_parser.parse_fine.assert_called_once_with(
        {"type": "file"},
        explicit_info if explicit_info is not None else {"user_id": "alice", "session_id": "s1"},
        context_items=context_items,
        custom_tags=None,
    )
    if explicit_info is not None:
        assert parser.file_content_parser.parse_fine.call_args.args[1] is explicit_info
