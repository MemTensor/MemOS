"""Timeline preserves original evidence independently of the generated text."""

import pytest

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
def test_short_quote_always_preserves_written_values(original, changed):
    quote = f"已按 {original} 的限制暂停。"
    message = row("result", "user", f"Atlas V2.0 发布记录。{quote}")
    content = f"Atlas V2.0 {quote}"
    (draft,) = extract([message], quote, content)["drafts"]
    assert (draft["content"], draft["quote"]) == (content, quote)
    (ref,) = draft["source_refs"]
    assert message["content"][ref["start"] : ref["end"]] == quote

    paraphrase = f"Atlas V2.0 已按 {changed} 的限制暂停。"
    (event,) = extract([message], quote, paraphrase)["drafts"]
    assert (event["content"], event["quote"]) == (paraphrase, quote)
    assert event["source_refs"] == [ref]
