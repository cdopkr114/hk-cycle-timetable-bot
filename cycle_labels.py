"""Common numeral sets for the 1–14 day school cycle."""

import re

ROMAN_DAY_MAP = {label: n for n, label in enumerate(
    ("I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII", "XIII", "XIV"), 1
)}
ZH_DAY_MAP = {label: n for n, label in enumerate(
    ("一", "二", "三", "四", "五", "六", "七", "八", "九", "十", "十一", "十二", "十三", "十四"), 1
)}
ROMAN_PATTERN = "|".join(sorted(ROMAN_DAY_MAP, key=len, reverse=True))
ZH_DAY_RE = re.compile(r"第\s*([1-9]\d?|十[一二三四]|[一二三四五六七八九十])\s*[日天]")


def chinese_day_number(label: str) -> int | None:
    match = ZH_DAY_RE.fullmatch(label)
    if not match:
        return None
    token = match.group(1)
    return int(token) if token.isdigit() else ZH_DAY_MAP[token]


LETTER_DAY_MAP: dict[str, int] = {
    "A": 1,
    "B": 2,
    "C": 3,
    "D": 4,
    "E": 5,
    "F": 6,
    "G": 7,
    "H": 8,
}

WEEKDAY_ZH = ["週一", "週二", "週三", "週四", "週五", "週六", "週日"]
