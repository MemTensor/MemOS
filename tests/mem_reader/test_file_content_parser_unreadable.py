"""A file that cannot be read must not become a memory of its own error text (#2702)."""

import os

from unittest.mock import MagicMock, patch

from memos.mem_reader.read_multi_modal.file_content_parser import FileContentParser


INFO = {"user_id": "user-1", "session_id": "session-1"}


def _document_message(url: str = "https://memos.example/report.doc") -> dict:
    return {"type": "file", "file": {"file_data": url, "filename": "report.doc"}}


def _parser() -> FileContentParser:
    return FileContentParser(
        embedder=MagicMock(),
        llm=MagicMock(),
        parser=MagicMock(),
        direct_markdown_hostnames=[],
    )


def test_unparseable_download_produces_no_memory_and_is_not_sent_to_the_llm():
    parser = _parser()
    parser.parser.parse.side_effect = ValueError("Could not convert stream to Markdown.")
    response = MagicMock()
    response.text = ""
    response.content = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

    with patch("requests.get", return_value=response):
        items = parser.parse_fine(_document_message(), INFO)

    assert items == []
    parser.llm.generate.assert_not_called()
    temp_file = parser.parser.parse.call_args.args[0]
    assert not os.path.exists(temp_file)


def test_failed_download_produces_no_memory_and_is_not_sent_to_the_llm():
    parser = _parser()

    with patch("requests.get", side_effect=ConnectionError("connection refused")):
        items = parser.parse_fine(_document_message(), INFO)

    assert items == []
    parser.llm.generate.assert_not_called()
    parser.parser.parse.assert_not_called()
