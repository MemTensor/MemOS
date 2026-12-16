"""Project memory SQL belongs in project_dbs.sql, including dynamic query builders."""

import ast
import re

from pathlib import Path


ROOT = Path(__file__).resolve().parents[2] / "src" / "memos"
STATEMENT = re.compile(
    r"^\s*(?:SELECT\s|INSERT INTO\s|UPDATE\s+\S+\s+SET\s|DELETE FROM\s|WITH\s+\w+\s+AS\s*\("
    r"|CREATE (?:SCHEMA|TABLE|TEXT SEARCH)\s|SET (?:LOCAL|TRANSACTION)\s|SAVEPOINT\s"
    r"|(?:RELEASE|ROLLBACK TO) SAVEPOINT\s)"
)


def test_no_inline_statements():
    paths = [
        ROOT / "project_dbs/postgres_rows.py",
        ROOT / "project_memory/add_acceptance.py",
        ROOT / "project_memory/add_attachment.py",
        ROOT / "project_memory/add_attachments.py",
        ROOT / "project_memory/add_commit.py",
        ROOT / "project_memory/add_index.py",
        ROOT / "project_memory/add_layout.py",
        ROOT / "project_memory/add_store.py",
        ROOT / "project_memory/add_view.py",
    ]
    leaks = []
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and STATEMENT.match(node.value)
            ):
                leaks.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert not leaks, leaks
