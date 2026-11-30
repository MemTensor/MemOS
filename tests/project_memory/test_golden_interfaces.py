"""Every project memory HTTP interface returns what it returned before the project_dbs migration.

Runs the request battery of `golden_interfaces.py` on real PostgreSQL and compares each
response with `golden/interfaces.json`, request by request.

- Enable: `PG_TEST_DSN="host=localhost port=55432 user=postgres dbname=pm_test"` (a database
  with the vector and btree_gist extensions); skipped without it.
- The golden file is local (`*.json` is ignored and it is not committed); without it the
  test is skipped.
- Record or regenerate it (only on code whose behaviour is the reference):
  `GOLDEN_UPDATE=1 PG_TEST_DSN=... pytest tests/project_memory/test_golden_interfaces.py`
"""

from __future__ import annotations

import difflib
import json
import os

import pytest

from tests.project_memory.golden_interfaces import GOLDEN_FILE, capture, dumps


def _pretty(value) -> list[str]:
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False).splitlines()


def test_interfaces_match_golden_outputs():
    dsn = os.getenv("PG_TEST_DSN")
    if not dsn:
        pytest.skip("Set PG_TEST_DSN to a PostgreSQL database with vector and btree_gist")
    update = os.getenv("GOLDEN_UPDATE") == "1"
    if not update and not os.path.exists(GOLDEN_FILE):
        pytest.skip(
            "No golden file (it is not committed): record one on the reference code with "
            "GOLDEN_UPDATE=1, then compare later changes against it"
        )
    actual = capture(dsn)
    if update:
        os.makedirs(os.path.dirname(GOLDEN_FILE), exist_ok=True)
        with open(GOLDEN_FILE, "w", encoding="utf-8") as f:
            f.write(dumps(actual))
        pytest.skip(f"Golden file rewritten with {len(actual)} requests")
    with open(GOLDEN_FILE, encoding="utf-8") as f:
        expected = json.load(f)
    # Round-trip through JSON so both sides have the same types (tuples, key order).
    actual = json.loads(dumps(actual))

    assert [r["name"] for r in actual] == [r["name"] for r in expected], (
        "The request battery changed; regenerate the golden file on the reference code"
    )
    mismatches = []
    for got, want in zip(actual, expected, strict=True):
        if got != want:
            diff = "\n".join(
                difflib.unified_diff(
                    _pretty(want), _pretty(got), "golden", "actual", lineterm="", n=2
                )
            )
            mismatches.append(f"--- {want['name']} ---\n{diff}")
    assert not mismatches, (
        f"{len(mismatches)} of {len(expected)} responses changed:\n\n" + "\n\n".join(mismatches)
    )
