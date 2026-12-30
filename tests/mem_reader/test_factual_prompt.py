import pytest

from memos.templates import mem_reader_prompts as prompts


@pytest.mark.parametrize(
    ("suffix", "certainty", "time_check"),
    [
        ("_ZH", "决定并不等于完成", "可靠时间锚点"),
        ("", "a decision does not imply completion", "reliable time reference"),
    ],
)
def test_chat_defaults_keep_certainty_checks_when_examples_are_removed(
    suffix, certainty, time_check
):
    default = getattr(prompts, "SIMPLE_STRUCT_MEM_READER_PROMPT" + suffix)
    examples = getattr(prompts, "SIMPLE_STRUCT_MEM_READER_EXAMPLE" + suffix)
    assert examples in default
    without_examples = default.replace(examples, "")
    assert "Tom" not in without_examples
    assert "Deep Work" not in without_examples
    assert certainty in without_examples
    assert without_examples.index("${conversation}") < without_examples.index(time_check)
    assert "${perspective_block}" not in default
