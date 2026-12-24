"""A project label cannot supply missing values in a Timeline result."""

import pytest

from memos.project_memory.extract.repair import repair_draft
from tests.project_memory.test_contextual_identifiers import extract, row


@pytest.mark.parametrize(
    ("original", "changed"),
    [
        ("12%", "13%"),
        ("12%", "-12%"),
        ("12％", "12"),
        ("１２．５％", "12.5%"),
        ("百分之十二", "百分之十三"),
        ("百分之十二", "12%"),
        ("twelve point five percent", "five percent"),
        ("十二パーセント", "十一パーセント"),
        ("twelve percent", "minus twelve percent"),
        ("twelve percent", "thirteen percent"),
        ("12%", "treize pour cent"),
        ("١٢٫٥٪", "١٢٫٦٪"),
        ("12,5 %", "5%"),
        ("१२%", "१३%"),
        ("1.25e-3", "1.25"),
        ("1,234", "234"),
        ("30 天", "30 年"),
        ("500 ms", "500s"),
        ("10 MB", "10 Mb"),
        ("12:30", "30:12"),
        ("1/4", "4/1"),
        ("10%–20%", "20%–10%"),
        ("2026/12/03", "2026/03/12"),
        ("V2.0", "0"),
        ("api/v1.0", "0"),
    ],
)
def test_short_quote_preserves_written_values_and_rejects_changed_claims(original, changed):
    quote = f"已按 {original} 的限制暂停。"
    message = row("result", "user", f"Atlas V2.0 发布记录。{quote}")
    content = f"Atlas V2.0 {quote}"
    (draft,) = extract([message], quote, content)["drafts"]
    assert (draft["content"], draft["quote"]) == (content, quote)
    (ref,) = draft["source_refs"]
    assert message["content"][ref["start"] : ref["end"]] == quote

    result = extract([message], quote, f"Atlas V2.0 已按 {changed} 的限制暂停。")
    assert not result["drafts"]
    assert result["draft_notes"][0]["reason"] == "timeline_unwitnessed_value"


@pytest.mark.parametrize(
    ("source", "replacement", "accepted"),
    [
        ("Atlas V2.0", "Atlas V2.0 灰度已暂停在 12%。", True),
        ("Atlas V2.0.1", "Atlas V2.0 灰度已暂停在 12%。", False),
        ("Atlas V2.0", "Atlas V3.0 灰度已暂停在 12%。", False),
        ("Atlas V2.0", "Orion V2.0 灰度已暂停在 12%。", False),
        ("Atlas V2.0", "Atlas V2.0 灰度已暂停在 12%，失败 0 次。", False),
        ("HX731 V2.0", "HX731 V2.0 灰度已暂停在 12%。", True),
        ("HX731 V2.0", "HX732 V2.0 灰度已暂停在 12%。", False),
        ("Atlas V2.0", "灰度已暂停在 -12%。", False),
        ("Atlas V2.0", "灰度已暂停在 13%。", False),
    ],
)
def test_repair_can_retain_only_the_previously_checked_label(source, replacement, accepted):
    quote = "灰度在 12% 暂停。"
    message = row("result", "user", f"{source} 发布记录。{quote}")
    (original,) = extract([message], quote, f"{source} {quote}")["drafts"]

    class Repair:
        def write(self, scope, prompt, inputs):
            return {"draft": {"content": replacement, "verified_change": True}}

    result = repair_draft(Repair(), original, "retry")
    assert result["quote"] == quote
    assert result["content"] == (replacement if accepted else original["content"])
