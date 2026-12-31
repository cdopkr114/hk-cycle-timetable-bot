"""Classify school calendar events and apply grade-specific closures per lookup."""
from __future__ import annotations

import re
from typing import Any

HOLIDAY_KEYWORDS = (
    "holiday",
    "vacation",
    "day after learning",
    "day after parents",
    "day after sports",
    "day after christmas",
    "day after mid-autumn",
    "day after open",
    "day following",
    "christmas day",
    "christmas break",
    "boxing day",
    "new year's day",
    "new year day",
    "the first day of january",
    "lunar new year",
    "good friday",
    "easter monday",
    "easter break",
    "ching ming",
    "labour day",
    "staff development",
    "teacher development",
    "teachers' development",
    "teacher's development",
    "teachers development",
    "birthday of the buddha",
    "tuen ng",
    "establishment day",
    "chung yeung",
    "national day",
    "元旦",
    "一月一日",
    "農曆年初一",
    "农历年初一",
    "農曆年初二",
    "农历年初二",
    "農曆年初三",
    "农历年初三",
    "農曆年初四",
    "农历年初四",
    "耶穌受難節",
    "耶稣受难节",
    "復活節星期一",
    "复活节星期一",
    "清明節",
    "清明节",
    "勞動節",
    "劳动节",
    "佛誕",
    "佛诞",
    "端午節",
    "端午节",
    "香港特別行政區成立紀念日",
    "香港特别行政区成立纪念日",
    "回歸紀念日",
    "回归纪念日",
    "國慶日",
    "国庆日",
    "重陽節",
    "重阳节",
    "聖誕節",
    "圣诞节",
    "聖誕節後第一個周日",
    "圣诞节后第一个周日",
    "聖誕節後第一個週日",
    "中秋節翌日",
    "中秋节翌日",
    "假期",
    "放假",
    "公眾假期",
    "公众假期",
    "教師發展日",
    "教师发展日",
    "教師專業發展日",
    "教师专业发展日",
    "教職員發展日",
    "教职员发展日",
    "補假",
    "补假",
)

_HOLIDAY_KEYWORD_RE = re.compile(
    "|".join((r"(?<![a-z])" + re.escape(kw) + r"(?![a-z])") if kw.isascii() else re.escape(kw)
             for kw in HOLIDAY_KEYWORDS), re.I,
)

_NON_HOLIDAY_SCHOOL_EVENT_RE = re.compile(
    r"\b(?:party|mass|service|assembly|celebration|fair|ceremony|concert|carnival|eve|rehearsal|competition"
    r"|no\s+school\s+uniform|dress\s+casual|casual\s+wear|homework|assignment|submission|briefing|results?|release)\b"
    r"|聯歡|联欢|崇拜|早會|早会|典禮|典礼|慶祝|庆祝|晚會|晚会|嘉年華|嘉年华|花市|升旗|便服日|功課|功课|作業|作业"
    r"|前夕|預演|预演|彩排|比賽|比赛",
    re.I,
)

_NON_HOLIDAY_FALSE_POSITIVE_RE = re.compile(
    r"假期[後后]\s*(?:復課|复课|開課|开课|返校)|(?:復課|复课)日|\b(?:return to school|classes resume)\s+after\b|"
    r"(?<!no )\bnormal (?:classes|lessons)\b|照常上課|照常上课|"
    r"\bno\s+school\s+uniform\b|\bholiday\s+(?:homework|assignment|assignments|reading|pack|booklet|revision|project|work)\b",
    re.I,
)

_NON_EXAM_FALSE_POSITIVE_RE = re.compile(
    r"\b(?:dental|medical|physical|eye)\s+exam(?:ination)?s?\b|(?<!no )\bnormal (?:classes|lessons)\b|照常上課|照常上课|"
    r"\b(?:(?:re-?)?exam(?:ination)?s?|uniform\s+tests?|mid-?term\s+tests?|term\s+tests?)\s*"
    r"(?:results?|release|briefing|talk|orientation|info(?:rmation)?|timetable|schedule|paper\s*check(?:ing)?|review|checking)\b"
    r"|放榜|成績公佈|成绩公布|派卷|對卷|对卷|試前簡介|试前简介|考試簡介|考试简介|考試時間表|考试时间表"
    r"|統測時間表|统测时间表|統一測驗時間表|统一测验时间表|測驗時間表|测验时间表|測驗範圍|测验范围",
    re.I,
)

_EXPLICIT_HOLIDAY_RE = re.compile(
    r"\b(?:holidays?|vacation|(?:summer|winter|spring|autumn|term|easter|christmas|new year|school)\s+break"
    r"|day\s+after|day\s+following|no\s+school(?!\s+uniform)|school\s+(?:closed|closure|off)|classes\s+suspended"
    r"|staff\s+development|teacher(?:s'?|'s)?\s+(?:professional\s+)?development)\b"
    r"|假期|放假|補假|补假|公眾假期|公众假期|停課|停课"
    r"|教(?:師|师|職|职)(?:員|员)?(?:專業|专业)?(?:發展|发展)日"
    r"|(?:中秋(?:節|节)?|家長日|家长日|陸運會|陆运会|水運會|水运会|運動會|运动会|開放日|开放日|校慶|校庆"
    r"|學?習慶祝會|学习庆祝会|耶穌受難節|耶稣受难节|佛誕|佛诞|重陽節|重阳节|聖誕節|圣诞节)翌日",
    re.I,
)

COMPRESSED_KEYWORDS = (
    "compressed",
    "壓縮",
    "压缩",
    "shortened timetable",
    "half-day timetable",
)

EXAM_KEYWORDS = (
    "examination",
    "term test",
    "考試",
    "考试",
    "統測",
    "统测",
    "統一測驗",
    "统一测验",
    "測驗週",
    "測驗周",
    "测验週",
    "测验周",
)
_EXAM_WORD_RE = re.compile(
    r"\b(?:re-?)?exam(?:ination)?s?\b|\buniform\s+tests?\b|\bmid-?term\s+test\b|\bterm\s+test\b",
    re.I,
)

# Match class scope only on recognised grade labels, not a bare number in a date
# or an event such as "Day 3". Include lists/ranges such as S1-5 and 中一至中五.
_NUMBER = r"[1-6一二三四五六]"
_LEVEL = r"(?:[中小]|(?<![A-Za-z0-9])(?:[SFP]\.?|Forms?|Secondary|Primary)\s*)"
_GRADE = rf"{_NUMBER}(?!\d)"
_JOIN = r"(?:-|–|—|~|至|到|to|、|,|，|及|和|&|and|/)"
_GRADES = re.compile(rf"{_LEVEL}{_GRADE}(?:\s*{_JOIN}\s*(?:{_LEVEL})?{_GRADE})*", re.I)
_STUDENT = re.compile(
    rf"(?:class\s*)?(?:(?:[中小]|[sfp]\.?|form|secondary|primary)\s*)?({_GRADE})", re.I,
)
_CN_NUMBERS = str.maketrans("一二三四五六", "123456")
_ALL_GRADES = re.compile(r"全校|各級|各级|\ball\s+(?:students|grades|forms)\b", re.I)
_RANGE = re.compile(r"[-–—~至到]|to", re.I)


def student_grade(class_name: str) -> int | None:
    match = _STUDENT.match(class_name.strip())
    return int(match[1].translate(_CN_NUMBERS)) if match else None


def is_other_grade(summary: str, grade: int) -> bool:
    if _ALL_GRADES.search(summary):
        return False
    found = False
    for group in _GRADES.finditer(summary):
        found = True
        parts = re.split(r"([1-6])", group[0].translate(_CN_NUMBERS))
        numbers = [int(x) for x in parts[1::2]]
        if grade in numbers:
            return False
        for a, b, join in zip(numbers, numbers[1:], parts[2::2], strict=False):
            if _RANGE.search(join) and a <= grade <= b:
                return False
    return found


# These phrases refer to after-school activities or report cards, not the
# school day itself. Remove just that phrase so an independent closure survives.
_ACTIVITY = re.compile(r"(?:暫|暂)?停[課课](?:後|后|外)(?:活[動动]|[課课]程|補習|补习|訓練|训练)")
_REPORT = re.compile(
    r"(?:統測|统测|統一測驗|统一测验|考試|考试|測驗|测验)\s*(?:成績|成绩|分數|分数|報告表|报告表)"
    r"|\b(?:uniform\s+tests?|(?:mid-?)?term\s+tests?|exams?|examinations?)\s+report\s+cards?\b", re.I,
)
_BREAK = re.compile(
    r"^(?:學校|学校)?(?:暑假|寒假)(?:開始|开始|首日|最後一天|最后一天)?"
    r"(?:\s*[（(]?\s*[\d年月日./至到~–—\s-]+[）)]?)?$"
)


def _event_title(summary: str) -> str:
    return _REPORT.sub(" ", _ACTIVITY.sub(" ", summary)).strip()


def event_for_grade(event: dict[str, Any], grade: int | None) -> dict[str, Any]:
    """Correct legacy feed/snapshot tags without editing the shared calendar."""
    title = str(event.get("summary") or "").strip()
    tags = event.get("tags") or []
    if not title or not isinstance(tags, list):
        return event
    updated = tags
    if "holiday" in tags or "exam" in tags:
        if _ACTIVITY.search(title) or _REPORT.search(title):
            fresh = classify_event_tags(title)
            updated = [t for t in tags if t not in ("exam", "holiday") or t in fresh]
        if grade is not None and is_other_grade(title, grade):
            updated = [t for t in updated if t not in ("exam", "holiday")]
    elif tags == ["school_event"] and _BREAK.fullmatch(title):
        updated = ["holiday"]
    if updated == tags:
        return event
    return {**event, "tags": updated or ["school_event"]}


def classify_event_tags(summary: str) -> list[str]:
    summary = _event_title(summary)
    if _BREAK.fullmatch(summary):
        return ["holiday"]
    low = summary.lower()
    tags: list[str] = []
    is_compressed = any(kw in low for kw in COMPRESSED_KEYWORDS)
    if is_compressed:
        tags.append("compressed")
    has_holiday_kw = bool(_HOLIDAY_KEYWORD_RE.search(low)) or bool(_EXPLICIT_HOLIDAY_RE.search(summary))
    if has_holiday_kw and not is_compressed and not _NON_HOLIDAY_FALSE_POSITIVE_RE.search(summary):
        if _EXPLICIT_HOLIDAY_RE.search(summary) or not _NON_HOLIDAY_SCHOOL_EVENT_RE.search(summary):
            tags.append("holiday")
    if (any(kw in low for kw in EXAM_KEYWORDS) or _EXAM_WORD_RE.search(low)) and not _NON_EXAM_FALSE_POSITIVE_RE.search(summary):
        tags.append("exam")
    if not tags:
        tags.append("school_event")
    return tags
