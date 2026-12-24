"""Compare Timeline quantities without rewriting the quote or its source offsets."""

from __future__ import annotations

import re

from decimal import Decimal, InvalidOperation
from unicodedata import decimal

from memos.project_memory.add_evidence import unwitnessed_tokens


# Normalize number punctuation only. Broad Unicode compatibility folding would
# also turn superscripts, circled labels and fractions into ordinary digits.
_MARKS = str.maketrans("．％＋－−٫٪٬：／\u00a0\u202f", ".%+--.%_:/  ")
_PERCENT = (
    r"(?i:per[ ]?cent|prozent|por ciento|pour cent|percento|por cento|процент(?:а|ов)?)(?![a-zA-Zа-яА-Я])"
    r"|パーセント|퍼센트|प्रतिशत|بالمئة|درصد"
)
# Limit word conversion to explicit percentages. In particular, never treat
# an ordinary 一 or "one" in prose as an independent numeric witness.
_CN = "零一二三四五六七八九"
_EN = [
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
]
_TENS = ["twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
_WORDS = {word: str(n) for n, word in enumerate(_EN)}
_WORDS.update({word: str(n) for n, word in enumerate(_CN)})
for _n in range(10, 100):
    _t, _u = divmod(_n, 10)
    _prefix = "" if _t == 1 else _CN[_t]
    _WORDS[_prefix + "十" + (_CN[_u] if _u else "")] = str(_n)
    if _t >= 2:
        _WORDS[_TENS[_t - 2] + (" " + _EN[_u] if _u else "")] = str(_n)
_WORDS.update({"一百": "100", "one hundred": "100"})
_EN_NUMBER = "(?:" + "|".join([*_EN, *_TENS, "hundred", "thousand", "million"]) + ")"
_EN_PERCENT = (
    rf"(?i:(?:minus |negative )?{_EN_NUMBER}(?:[ -](?:and )?{_EN_NUMBER}){{0,6}}"
    rf"(?: point(?: {_EN_NUMBER})+)? per ?cent\b)"
)
_CJK_NUMBER = rf"[{_CN}十百千万两]+"
_CJK_PERCENT = (
    rf"负?百分之(?:{_CJK_NUMBER}|\d+)(?:[点.][{_CN}\d]+)?|"
    rf"{_CJK_NUMBER}(?:点[{_CN}]+)?パーセント"
)


def _word_percent(text: str) -> Decimal | str:
    """Keep unsupported word forms intact so their suffix cannot justify a smaller claim."""
    if "百分之" in text or text.endswith("パーセント"):
        sign = text.startswith("负")
        words = text.removeprefix("负").removeprefix("百分之").removesuffix("パーセント")
        whole, _, fraction = words.replace("点", ".").partition(".")
        digits = _WORDS.get(whole, whole)
        if fraction:
            digits += "." + fraction.translate(str.maketrans(_CN, "0123456789"))
    else:
        words = text.lower().replace("-", " ").split(" per")[0]
        sign = words.startswith(("minus ", "negative "))
        whole, _, fraction = words.partition(" point ")
        digits = _WORDS.get(whole.partition(" ")[2] if sign else whole)
        if digits and fraction:
            parts = [_WORDS.get(word, "") for word in fraction.split()]
            if any(len(part) != 1 for part in parts):
                return text
            digits += "." + "".join(parts)
    if not digits or not digits.replace(".", "").isdecimal():
        return text
    return Decimal(("-" if sign else "") + digits)


_UNIT_ALIASES = {
    alias: symbol
    for symbol, aliases in {
        "ms": ("millisecond", "milliseconds", "毫秒"),
        "s": ("second", "seconds", "秒"),
        "min": ("minute", "minutes", "分钟"),
        "h": ("hour", "hours", "小时"),
        "pp": ("percentage point", "percentage points", "个百分点"),
    }.items()
    for alias in (symbol, *aliases)
}
_UNIT = (
    r"%|‰|‱|[kKMGT]i?[Bb](?:ps|/s)?|[kMGT]?Hz|"
    r"kg|km|cm|mm|mg|°[CF]|元|万|亿|萬|億|" + "|".join(_UNIT_ALIASES)
)
# A lone comma followed by three digits is ambiguous (1,234). Preserve
# it literally. Mixed separators and repeated groups disambiguate grouping.
_NUMBER = (
    r"\d{1,3}(?:,\d{3})+\.\d+|\d{1,3}(?:\.\d{3})+,\d+|"
    r"\d{1,3}(?:,\d{3}){2,}|\d{1,3}(?:[ _']\d{3})+(?:[.,]\d+)?|"
    r"\d+(?:[.,]\d+)?|\.\d+"
)
_VALUE = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"(?P<path>[A-Za-z_][\w.-]*/[\w./-]+)|"
    rf"(?P<words>{_EN_PERCENT}|{_CJK_PERCENT})|"
    r"(?P<timestamp>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?)|"
    r"(?P<base>0[xX][a-fA-F0-9]+|0[bB][01]+|0[oO][0-7]+)|"
    r"(?P<version>[vV]\d+(?:\.\d+)+)|"
    r"(?P<date>\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?)|"
    r"(?P<compound>\d+(?:\.\d+){2,}|\d+(?:[:/]\d+)+|\d+(?:\.\d+)?%?[-–~至]\d+(?:\.\d+)?)|"
    r"(?:(?P<currency>[$€£¥₹]) *|(?P<prefix>%) *)?"
    r"(?P<sign>[+-]|负|(?i:minus |negative ))?"
    rf"(?P<number>{_NUMBER})(?P<exponent>[eE][+-]?\d+)?"
    rf")(?: *(?:(?P<percent>{_PERCENT})|(?P<unit>{_UNIT})(?![A-Za-z])))?"
)


def _scalar(match: re.Match[str]) -> Decimal | str:
    sign = match["sign"] or ""
    if sign not in ("", "+"):
        sign = "-"
    exponent = match["exponent"] or ""
    digits = match["number"]
    if "," in digits and "." in digits:
        group = "," if digits.rfind(".") > digits.rfind(",") else "."
        digits = digits.replace(group, "")
    elif digits.count(",") > 1:
        digits = digits.replace(",", "")
    elif re.fullmatch(r"\d{1,3},\d{3}", digits):
        return sign + digits + exponent
    digits = re.sub("[ _']", "", digits).replace(",", ".")
    try:
        # Decimal equality is exact, even beyond the active context precision.
        # Never expand exponents to a fixed-width decimal string.
        return Decimal(sign + digits + exponent)
    except InvalidOperation:
        return sign + digits + exponent


def _values(text: str) -> dict[tuple, str]:
    normalized = "".join(str(decimal(c, c)) for c in text.translate(_MARKS))
    values = {}
    for match in _VALUE.finditer(normalized):
        if match["path"]:
            continue  # Checked independently, including path boundaries.
        unit = "%" if match["percent"] or match["prefix"] else match["unit"] or ""
        unit = _UNIT_ALIASES.get(unit, unit)
        if match["words"]:
            value = _word_percent(match["words"])
            unit = "%"
        elif match["date"]:
            value = tuple(int(s) for s in re.findall(r"\d+", match["date"]))
        else:
            value = (
                match["timestamp"]
                or match["base"]
                or match["version"]
                or match["compound"]
                or _scalar(match)
            )
        values[value, unit, match["currency"]] = match[0].strip()
    return values


def unsupported_values(content: str, evidence: str) -> list[str]:
    """Keep code and path checks separate from localized quantities."""
    missing = unwitnessed_tokens(content, evidence, check_numbers=False)
    claimed = _values(content)
    supported = _values(evidence)
    missing.update(claimed[key] for key in claimed.keys() - supported.keys())
    return sorted(missing)
