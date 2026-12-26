"""Keep release sources in English while accepting multilingual evidence."""

import re

from pathlib import Path


_ROOT = Path(__file__).resolve().parents[2] / "src" / "memos"


def test_add_storage_sources_are_in_english():
    paths = [
        _ROOT / "configs/project_memory_limits.yaml",
        _ROOT / "configs/project_memory_limits.py",
        _ROOT / "project_memory/config.py",
        _ROOT / "project_memory/types.py",
        _ROOT / "project_dbs/sql/postgres_init.sql",
        _ROOT / "project_dbs/sql.py",
        _ROOT / "project_dbs/item.py",
        _ROOT / "project_memory/add_queue/worker.py",
        _ROOT / "project_memory/add_queue/steps/entries.py",
        _ROOT / "project_memory/entry_quota.py",
        _ROOT / "project_memory/entry_recall.py",
    ]
    for path in paths:
        assert not re.search(r"[\u3400-\u9fff]", path.read_text(encoding="utf-8")), path
