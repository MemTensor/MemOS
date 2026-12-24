"""Timeline numeric evidence is independent of the project version and original script."""

import pytest

from memos.project_memory.extract.repair import repair_draft
from tests.project_memory.test_contextual_identifiers import extract, row


def _event(quote, claim):
    prefix = "Atlas V2.0"
    message = row("result", "user", f"{prefix} — {quote}")
    return extract([message], quote, f"{prefix} {claim}")


@pytest.mark.parametrize(
    ("sentence", "source", "equivalent", "changed"),
    [
        ("灰度在{}暂停。", "１２．５０％", "12.5%", "12.6%"),
        ("灰度在{}暂停。", "百分之十二", "12%", "百分之十三"),
        ("灰度在{}暂停。", "百分之十二点五", "12.50%", "12.5‰"),
        ("Paused at {}.", "twelve point five percent", "12.5%", "five percent"),
        ("Paused at {}.", "minus 12 percent", "-12%", "12%"),
        ("本次变动为{}。", "负12％", "−12%", "12%"),
        ("展開を{}で停止しました。", "十二パーセント", "12%", "十一パーセント"),
        ("Dağıtım {} seviyesinde durdu.", "%12,5", "12.5%", "12,5"),
        ("Paused at {}.", "twelve percent", "12%", "thirteen percent"),
        ("Paused at {}.", "12 per cent", "12 %", "12"),
        ("Déploiement suspendu à {}.", "12,5\u202f%", "12.5%", "12,5"),
        ("Rollout bei {} gestoppt.", "12,5 Prozent", "12.5%", "12.5 ms"),
        ("Despliegue detenido al {}.", "12 por ciento", "12%", "12‰"),
        ("展開を{}で停止しました。", "１２パーセント", "12%", "12.1%"),
        ("{}에서 배포를 중단했습니다.", "12퍼센트", "12%", "12"),
        ("تم إيقاف النشر عند {}.", "١٢٫٥٪", "12.5%", "١٢٫٥"),
        ("انتشار در {} متوقف شد.", "۱۲٪", "12%", "13%"),
        ("रोलआउट {} पर रोका गया।", "१२ प्रतिशत", "12%", "12"),
        ("Выпуск остановлен на {}.", "12,50 %", "12.5%", "12,5‰"),
        ("Recorded {}.", "−0.50%", "-.5%", "+0.5%"),
        ("Recorded {}.", "1.25e-3", "0.00125", "1.25"),
        ("Recorded {}.", "1,234.50", "1234.5", "234.5"),
        ("Erfasst wurden {}.", "1.234,50", "1234.5", "1.234"),
        ("Mesure terminée à {}.", "1\u202f234,50", "1234.5", "234.5"),
        ("已记录{}。", "1.20 万", "1.2万", "1.2亿"),
        ("Completed in {}.", "500 milliseconds", "500毫秒", "500s"),
        ("Uploaded {}.", "1.50 MB", "1.5MB", "1.5Mb"),
        ("Recorded {}.", "10.0‰", "10‰", "10%"),
        ("Paid {}.", "$12.50", "$12.5", "€12.50"),
        ("已于{}暂停。", "2026年12月3日", "2026-12-03", "2026-03-12"),
    ],
)
@pytest.mark.parametrize("case", ["equivalent", "reverse", "changed"])
def test_timeline_localized_values(sentence, source, equivalent, changed, case):
    if case == "reverse":
        source, equivalent = equivalent, source
    quote = sentence.format(source)
    claim = sentence.format(changed if case == "changed" else equivalent)
    result = _event(quote, claim)
    if case == "changed":
        assert not result["drafts"]
        assert result["draft_notes"][0]["reason"] == "timeline_unwitnessed_value"
    else:
        (draft,) = result["drafts"]
        assert (draft["content"], draft["quote"]) == (f"Atlas V2.0 {claim}", quote)
        (ref,) = draft["source_refs"]
        assert f"Atlas V2.0 — {quote}"[ref["start"] : ref["end"]] == quote


@pytest.mark.parametrize(
    ("source", "invented"),
    [
        ("12%", "negative 12 percent"),
        ("5%", "twelve point five percent"),
        ("12", "%12"),
        ("12％", "12"),
        ("12", "12％"),
        ("12%", "−12%"),
        ("12%", "12 percentage points"),
        ("12%", "百分之二十五"),
        ("12%", "twenty-five percent"),
        ("12‰", "12"),
        ("10秒", "10分钟"),
        ("10 GB", "10 GiB"),
        ("12,5%", "5%"),
        ("1,234", "234"),
        ("1,234", "1.234"),
        ("1.2e3", "1.2"),
        ("1/4", "4/1"),
        ("12:30", "30:12"),
        ("10-20%", "20-10%"),
        ("2026/12/03", "2026/03/12"),
        ("2.1.0", "2.0.1"),
        ("V2.0", "0"),
        ("V2.0", "V3.0"),
        ("api/v1.0", "0"),
        ("1.000000000000000001", "1"),
        ("0", "V3.0"),
    ],
)
def test_no_recombination_of_components_or_units(source, invented):
    result = _event(f"Recorded {source}.", f"Recorded {invented}.")
    assert not result["drafts"]
    assert result["draft_notes"][0]["reason"] == "timeline_unwitnessed_value"


@pytest.mark.parametrize(
    ("source", "correct", "incorrect"),
    [
        ("百分之12.5", "12.5%", "12.5"),
        ("负百分之五", "-5%", "5%"),
        ("twenty five percent", "25%", "5%"),
        ("one hundred percent", "100%", "0%"),
        ("0.01%", "百分之零点零一", "百分之零点一"),
        ("12,000%", "12,000 %", "12000%"),
        ("1,234.56%", "1234.56%", "1.23456%"),
        ("١٬٢٣٤٫٥٪", "1234.5%", "234.5%"),
        ("1e+8", "100000000", "1"),
        ("2.5 kg", "2.50kg", "2.5 mg"),
        ("1.2 GB", "1.20GB", "1.2 Gb"),
        ("500 ms", "500ms", "500"),
        ("10:20:30", "10:20:30", "20:30"),
        ("1/2", "1/2", "1"),
        ("1.2.3", "1.2.3", "1.2"),
        ("12-15%", "12-15%", "15%"),
        ("One hundred and twelve percent", "One hundred and twelve percent", "12%"),
        ("12%", "twelve percent", "one hundred and twelve percent"),
        ("12%", "百分之十二", "百分之一百一十二"),
        ("12%", "12%", "minus twelve percent"),
        ("12%", "12%", "12%–15%"),
        ("12%–15%", "12%–15%", "15%–12%"),
        ("2026-12-03T12:30:00Z", "2026-12-03T12:30:00Z", "2026-12-03T15:30:00Z"),
        ("0xFF", "0xFF", "0xFE"),
        ("1e9999999999999999999999999", "1e9999999999999999999999999", "1"),
    ],
)
@pytest.mark.parametrize("accepted", [True, False])
def test_additional_literal_boundaries(source, correct, incorrect, accepted):
    quote = f"Recorded {source}."
    claim = correct if accepted else incorrect
    assert bool(_event(quote, f"Recorded {claim}.")["drafts"]) is accepted


@pytest.mark.parametrize(
    ("source", "replacement", "accepted"),
    [
        ("１２．５０％", "12.5%", True),
        ("百分之十二", "twelve percent", True),
        ("12％", "12", False),
        ("−12%", "12%", False),
        ("12%", "13%", False),
        ("12%", "12%，失败 0 次", False),
    ],
)
def test_repair_verifies_the_same_quantities_against_the_unchanged_quote(
    source, replacement, accepted
):
    quote = f"灰度在{source}暂停。"
    original = {"kind": "timeline", "content": quote, "quote": quote, "draft_id": "d"}
    revised = f"已暂停灰度，进度为 {replacement}。"

    class Repair:
        def write(self, scope, prompt, inputs):
            return {"draft": {"content": revised, "verified_change": True}}

    result = repair_draft(Repair(), original, "retry")
    assert result["quote"] == quote
    assert result["content"] == (revised if accepted else quote)
