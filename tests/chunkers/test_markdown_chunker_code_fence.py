"""Fenced code blocks must never be treated as markdown headers.

``#``-comment lines inside embedded code (```python blocks, shell scripts,
...) used to be counted as level-1 headers by ``_detect_malformed_headers``;
enough of them triggered the "malformed hierarchy" repair, and
``_fix_header_hierarchy`` rewrote the comments into ``## ...`` lines inside
the code block, corrupting it.
"""

from unittest.mock import patch

from memos.chunkers.markdown_chunker import MarkdownChunker


def _chunker() -> MarkdownChunker:
    """Build a chunker without the optional ``langchain-text-splitters`` package.

    The header helpers under test do not use the splitter.
    """
    with patch.object(MarkdownChunker, "__init__", return_value=None):
        return MarkdownChunker()


def test_code_block_only_has_no_headers():
    text = "```python\n# one\n# two\n# three\n# four\n# five\nx = 1\n```\n"
    chunker = _chunker()

    assert chunker._detect_malformed_headers(text) is False


def test_fix_leaves_code_block_intact():
    text = (
        "# Title\n\n"
        "Intro.\n\n"
        "```python\n"
        "# comment one\n"
        "# comment two\n"
        "# comment three\n"
        "# comment four\n"
        "# comment five\n"
        "x = 1\n"
        "```\n"
    )
    chunker = _chunker()

    # the fixer must leave fenced code byte-for-byte intact
    assert chunker._fix_header_hierarchy(text) == text


def test_real_malformed_headers_are_still_fixed():
    text = "# A\n# B\n# C\nbody\n"
    chunker = _chunker()

    assert chunker._detect_malformed_headers(text) is True
    assert chunker._fix_header_hierarchy(text) == "# A\n## B\n## C\nbody\n"


def test_tilde_fence_is_ignored_and_real_headers_are_fixed():
    text = "~~~\n# not a header\n~~~\n\n# Real One\n# Real Two\n"
    chunker = _chunker()

    # only the two real headers are counted, which is malformed
    assert chunker._detect_malformed_headers(text) is True
    assert (
        chunker._fix_header_hierarchy(text)
        == "~~~\n# not a header\n~~~\n\n# Real One\n## Real Two\n"
    )


def test_shorter_fence_does_not_close_a_longer_one():
    text = "`````python\n# not a header\n```\nstill code\n# nor this\n`````\n# Real One\n"
    chunker = _chunker()

    # a closing fence must be at least as long as the opening one
    assert chunker._code_block_mask(text.split("\n")) == [
        True,
        True,
        True,
        True,
        True,
        True,
        False,
        False,
    ]
    assert chunker._fix_header_hierarchy(text) == text


def test_other_fence_character_does_not_close():
    text = "```\n~~~\n# not a header\n```\n# Real One\n"
    chunker = _chunker()

    assert chunker._code_block_mask(text.split("\n")) == [
        True,
        True,
        True,
        True,
        False,
        False,
    ]
    assert chunker._fix_header_hierarchy(text) == text


def test_unclosed_fence_holds_to_end():
    text = "```python\n# one\n# two\n# three\n# four\n# five\n"
    chunker = _chunker()

    assert chunker._detect_malformed_headers(text) is False
    assert chunker._fix_header_hierarchy(text) == text
