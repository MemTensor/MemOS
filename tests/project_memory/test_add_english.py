"""Keep release sources in English while accepting multilingual evidence."""

import re

from pathlib import Path


_ROOT = Path(__file__).resolve().parents[2] / "src" / "memos"


def test_add_sources_are_in_english():
    # Language-specific input patterns and old storage tokens live in a separate resource.
    # store.py implements Search. Add uses add_store.py and the shared project_dbs backend.
    paths = [
        _ROOT / "configs/project_memory_limits.yaml",
        _ROOT / "configs/project_memory_limits.py",
        _ROOT / "project_dbs/sql/postgres_init.sql",
        _ROOT / "project_dbs/sql.py",
        _ROOT / "project_dbs/item.py",
        *(path for path in (_ROOT / "project_memory").rglob("*.py") if path.name != "store.py"),
    ]
    hits = [
        f"{path.relative_to(_ROOT)}:{number}"
        for path in paths
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if re.search(r"[\u3400-\u9fff\uf900-\ufaff]", line)
    ]
    assert not hits, hits


def test_old_prompt_delimiters_and_answers_still_parse():
    from memos.project_memory.judge import normalize_noul, split_prompt

    assert split_prompt("[系统]\nCheck the quote.\n[用户]\n原文") == ("Check the quote.", "原文")
    assert normalize_noul("是") == "yes"
    assert normalize_noul("否") == "no"


def test_turn_labels_match_for_storage_and_prompt_callers():
    from memos.project_memory.add_turns import turn_skeleton

    messages = [{"role": "user", "content": "保留原文"}]
    assert turn_skeleton(messages) == turn_skeleton(messages, for_prompt=True) == "Member: 保留原文"


def test_shared_extraction_frame_keeps_kind_limit_and_input_markers():
    from memos.project_memory.extract.common import CITATION_RULE, frame
    from memos.project_memory.judge import split_prompt

    system, user = split_prompt(frame("decision", "team rule", [CITATION_RULE]))
    assert user == "{inputs}"
    assert "team rule" in system and "{decision_limit}" in system
    assert "citations" in system and "message_id" in system
    assert not re.search(r"[\u3400-\u9fff]", system)
