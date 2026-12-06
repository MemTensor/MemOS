from memos.mem_chat.simple import SimpleMemChat
from memos.memories.textual.item import TextualMemoryItem, TextualMemoryMetadata


def _build_prompt(metadata: TextualMemoryMetadata) -> str:
    chat = SimpleMemChat.__new__(SimpleMemChat)
    return chat._build_system_prompt(
        [
            TextualMemoryItem(
                memory="Alice likes green tea",
                metadata=metadata,
            )
        ]
    )


def test_system_prompt_uses_updated_at_when_memory_time_is_absent():
    prompt = _build_prompt(
        TextualMemoryMetadata(updated_at="2026-12-06T08:00:00"),
    )

    assert "1. (2026-12-06T08:00:00) Alice likes green tea" in prompt


def test_system_prompt_prefers_explicit_memory_time():
    prompt = _build_prompt(
        TextualMemoryMetadata(
            updated_at="2026-12-06T08:00:00",
            memory_time="2026-12-05",
        ),
    )

    assert "1. (2026-12-05) Alice likes green tea" in prompt


def test_system_prompt_omits_timestamp_when_metadata_has_none():
    prompt = _build_prompt(TextualMemoryMetadata(updated_at=None))

    assert "1. Alice likes green tea" in prompt
    assert "None" not in prompt
