#!/usr/bin/env python3
"""
hk_holidays.py
Built-in Hong Kong general holiday presets (2025-2028), common HK secondary
school subject metadata, and default regular/compressed bell schedule presets.
All data here is generic Hong Kong public information with zero personal/school PII.
"""

from __future__ import annotations

from copy import deepcopy
import re
from collections.abc import Mapping, Sequence
from typing import Any

from i18n import normalize_lang, to_zh_hans, tr

HK_PUBLIC_HOLIDAYS: list[dict[str, str]] = [
    # 2025 general holidays: https://www.info.gov.hk/gia/general/202405/03/P2024043000417.htm
    {"start": "2025-01-01", "end": "2025-01-01", "label": "元旦 (New Year's Day)"},
    {"start": "2025-01-29", "end": "2025-01-31", "label": "農曆新年 (Lunar New Year)"},
    {"start": "2025-04-04", "end": "2025-04-04", "label": "清明節 (Ching Ming Festival)"},
    {"start": "2025-04-18", "end": "2025-04-21", "label": "復活節假期 (Easter Holiday)"},
    {"start": "2025-05-01", "end": "2025-05-01", "label": "勞動節 (Labour Day)"},
    {"start": "2025-05-05", "end": "2025-05-05", "label": "佛誕 (Birthday of the Buddha)"},
    {"start": "2025-05-31", "end": "2025-05-31", "label": "端午節 (Tuen Ng Festival)"},
    {"start": "2025-07-01", "end": "2025-07-01", "label": "香港特區成立紀念日 (HKSAR Establishment Day)"},
    # 2025-2026 School Year
    {"start": "2025-10-01", "end": "2025-10-01", "label": "國慶日 (National Day)"},
    {"start": "2025-10-07", "end": "2025-10-07", "label": "中秋節翌日 (Day after Mid-Autumn)"},
    {"start": "2025-10-29", "end": "2025-10-29", "label": "重陽節 (Chung Yeung Festival)"},
    {"start": "2025-12-25", "end": "2025-12-26", "label": "聖誕節假期 (Christmas Holiday)"},
    {"start": "2026-01-01", "end": "2026-01-01", "label": "元旦 (New Year's Day)"},
    {"start": "2026-02-17", "end": "2026-02-19", "label": "農曆新年 (Lunar New Year)"},
    {"start": "2026-04-03", "end": "2026-04-07", "label": "復活節及清明節假期 (Easter & Ching Ming)"},
    {"start": "2026-05-01", "end": "2026-05-01", "label": "勞動節 (Labour Day)"},
    {"start": "2026-05-25", "end": "2026-05-25", "label": "佛誕翌日 (Day following Buddha's Birthday)"},
    {"start": "2026-06-19", "end": "2026-06-19", "label": "端午節 (Tuen Ng Festival)"},
    {"start": "2026-07-01", "end": "2026-07-01", "label": "香港特區成立紀念日 (HKSAR Establishment Day)"},
    # 2026-2027 School Year
    {"start": "2026-09-26", "end": "2026-09-26", "label": "中秋節翌日 (Day after Mid-Autumn)"},
    {"start": "2026-10-01", "end": "2026-10-01", "label": "國慶日 (National Day)"},
    {"start": "2026-10-19", "end": "2026-10-19", "label": "重陽節翌日 (Day following Chung Yeung)"},
    {"start": "2026-12-25", "end": "2026-12-26", "label": "聖誕節假期 (Christmas Holiday)"},
    {"start": "2027-01-01", "end": "2027-01-01", "label": "元旦 (New Year's Day)"},
    {"start": "2027-02-06", "end": "2027-02-09", "label": "農曆新年 (Lunar New Year)"},
    {"start": "2027-03-26", "end": "2027-03-29", "label": "復活節假期 (Easter Holiday)"},
    {"start": "2027-04-05", "end": "2027-04-05", "label": "清明節 (Ching Ming Festival)"},
    {"start": "2027-05-01", "end": "2027-05-01", "label": "勞動節 (Labour Day)"},
    {"start": "2027-05-13", "end": "2027-05-13", "label": "佛誕 (Birthday of the Buddha)"},
    {"start": "2027-06-09", "end": "2027-06-09", "label": "端午節 (Tuen Ng Festival)"},
    {"start": "2027-07-01", "end": "2027-07-01", "label": "香港特區成立紀念日 (HKSAR Establishment Day)"},
    # 2027-2028 School Year
    {"start": "2027-09-16", "end": "2027-09-16", "label": "中秋節翌日 (Day following Mid-Autumn)"},
    {"start": "2027-10-01", "end": "2027-10-01", "label": "國慶日 (National Day)"},
    {"start": "2027-10-08", "end": "2027-10-08", "label": "重陽節 (Chung Yeung Festival)"},
    {"start": "2027-12-25", "end": "2027-12-27", "label": "聖誕節假期 (Christmas Holiday)"},
    # 2028 is provisional until the HKSAR Government gazettes the list.
    {"start": "2028-01-01", "end": "2028-01-01", "label": "元旦 (New Year's Day)"},
    {"start": "2028-01-26", "end": "2028-01-28", "label": "農曆新年 (Lunar New Year)"},
    {"start": "2028-04-04", "end": "2028-04-04", "label": "清明節 (Ching Ming Festival)"},
    {"start": "2028-04-14", "end": "2028-04-17", "label": "復活節假期 (Easter Holiday)"},
    {"start": "2028-05-01", "end": "2028-05-01", "label": "勞動節 (Labour Day)"},
    {"start": "2028-05-02", "end": "2028-05-02", "label": "佛誕 (Birthday of the Buddha)"},
    {"start": "2028-05-29", "end": "2028-05-29", "label": "端午節翌日 (Day following Tuen Ng)"},
    {"start": "2028-07-01", "end": "2028-07-01", "label": "香港特區成立紀念日 (HKSAR Establishment Day)"},
    # 2028-2029 School Year (Sep-Dec 2028)
    {"start": "2028-10-02", "end": "2028-10-02", "label": "國慶日翌日 (The day following National Day)"},
    {"start": "2028-10-04", "end": "2028-10-04", "label": "香港中秋節翌日 (The day following the Chinese Mid-Autumn Festival)"},
    {"start": "2028-10-26", "end": "2028-10-26", "label": "重陽節 (Chung Yeung Festival)"},
    {"start": "2028-12-25", "end": "2028-12-25", "label": "聖誕節 (Christmas Day)"},
    {"start": "2028-12-26", "end": "2028-12-26", "label": "聖誕節後第一個周日 (The first weekday after Christmas Day)"},
]

DEFAULT_SUBJECTS: dict[str, dict[str, str]] = {
    # Core Languages & Literature
    "CHIN": {"name": "中文", "emoji": "📖"},
    "CHI": {"name": "中文", "emoji": "📖"},
    "CHLANG": {"name": "中文", "emoji": "📖"},
    "CHIL": {"name": "中國文學", "emoji": "📚"},
    "CLIT": {"name": "中國文學", "emoji": "📚"},
    "ENG": {"name": "英文", "emoji": "🔤"},
    "EL": {"name": "英文", "emoji": "🔤"},
    "ENGL": {"name": "英文", "emoji": "🔤"},
    "ENGO": {"name": "英文口語", "emoji": "🗣️"},
    "ORAL": {"name": "英語口語", "emoji": "🗣️"},
    "NET": {"name": "外籍英語", "emoji": "🗣️"},
    "ELIT": {"name": "英國文學", "emoji": "🪶"},
    "LIT": {"name": "文學", "emoji": "🪶"},
    "READ": {"name": "閱讀課", "emoji": "📚"},
    "PTH": {"name": "普通話", "emoji": "🗣️"},
    "PUT": {"name": "普通話", "emoji": "🗣️"},
    "FREN": {"name": "法文", "emoji": "🇫🇷"},
    "FRE": {"name": "法文", "emoji": "🇫🇷"},
    "JAP": {"name": "日文", "emoji": "🇯🇵"},
    "JPN": {"name": "日文", "emoji": "🇯🇵"},
    "SPAN": {"name": "西班牙文", "emoji": "🇪🇸"},
    "SPA": {"name": "西班牙文", "emoji": "🇪🇸"},
    "KOR": {"name": "韓文", "emoji": "🇰🇷"},
    # Mathematics
    "MATH": {"name": "數學", "emoji": "📐"},
    "MAT": {"name": "數學", "emoji": "📐"},
    "MATHS": {"name": "數學", "emoji": "📐"},
    "M1": {"name": "數學延伸(M1)", "emoji": "📊"},
    "M2": {"name": "數學延伸(M2)", "emoji": "📈"},
    # Citizenship, Humanities & Business
    "CS": {"name": "公社", "emoji": "🌏"},
    "CSD": {"name": "公社", "emoji": "🌏"},
    "LS": {"name": "通識/公社", "emoji": "🌏"},
    "CIV": {"name": "公民教育", "emoji": "🌏"},
    "CES": {"name": "公民經濟與社會", "emoji": "🏛️"},
    "IH": {"name": "綜合人文", "emoji": "🌐"},
    "L&S": {"name": "生活與社會", "emoji": "🏛️"},
    "LNS": {"name": "生活與社會", "emoji": "🏛️"},
    "PSHE": {"name": "個人社會及人文", "emoji": "🌐"},
    "CHIS": {"name": "中史", "emoji": "📜"},
    "CHIST": {"name": "中史", "emoji": "📜"},
    "HIST": {"name": "世界歷史", "emoji": "🏛️"},
    "WHIST": {"name": "世界歷史", "emoji": "🏛️"},
    "GEOG": {"name": "地理", "emoji": "🗺️"},
    "GEO": {"name": "地理", "emoji": "🗺️"},
    "ECON": {"name": "經濟", "emoji": "💹"},
    "ECO": {"name": "經濟", "emoji": "💹"},
    "BAFS": {"name": "企會財", "emoji": "🧾"},
    "BAF": {"name": "企會財", "emoji": "🧾"},
    "ACC": {"name": "會計", "emoji": "🧾"},
    "ACCT": {"name": "會計", "emoji": "🧾"},
    "BUS": {"name": "商業", "emoji": "💼"},
    "BM": {"name": "商業管理", "emoji": "💼"},
    "THS": {"name": "旅遊與款待", "emoji": "✈️"},
    "TH": {"name": "旅遊與款待", "emoji": "✈️"},
    "HMSC": {"name": "健康管理與社會關懷", "emoji": "🩺"},
    "HMS": {"name": "健康管理", "emoji": "🩺"},
    # Sciences & STEM / IT
    "PHY": {"name": "物理", "emoji": "⚡"},
    "PHYS": {"name": "物理", "emoji": "⚡"},
    "CHEM": {"name": "化學", "emoji": "🧪"},
    "CHE": {"name": "化學", "emoji": "🧪"},
    "BIO": {"name": "生物", "emoji": "🧬"},
    "BIOL": {"name": "生物", "emoji": "🧬"},
    "IS": {"name": "綜合科學", "emoji": "🔬"},
    "SCI": {"name": "科學", "emoji": "🔬"},
    "CSCI": {"name": "組合科學", "emoji": "⚗️"},
    "ICT": {"name": "資訊科技", "emoji": "💻"},
    "IT": {"name": "資訊科技", "emoji": "💻"},
    "CL": {"name": "電腦", "emoji": "💻"},
    "COMP": {"name": "電腦", "emoji": "💻"},
    "COM": {"name": "電腦", "emoji": "💻"},
    "STEAM": {"name": "STEAM創科", "emoji": "🤖"},
    "STEM": {"name": "STEM創科", "emoji": "🤖"},
    "AI": {"name": "人工智能", "emoji": "🤖"},
    "CODE": {"name": "編程", "emoji": "⌨️"},
    "ROBOT": {"name": "機械人", "emoji": "🤖"},
    "DAT": {"name": "設計與應用科技", "emoji": "🛠️"},
    "DT": {"name": "設計與科技", "emoji": "🛠️"},
    "D&T": {"name": "設計與科技", "emoji": "🛠️"},
    "TE": {"name": "科技教育", "emoji": "🛠️"},
    "TL": {"name": "科技與生活", "emoji": "🧵"},
    "T&L": {"name": "科技與生活", "emoji": "🧵"},
    # Arts, Home Economics & Sports
    "VA": {"name": "視藝", "emoji": "🎨"},
    "ART": {"name": "視藝", "emoji": "🎨"},
    "ARTD": {"name": "視藝設計", "emoji": "🎨"},
    "MUS": {"name": "音樂", "emoji": "🎵"},
    "MUSIC": {"name": "音樂", "emoji": "🎵"},
    "DRAMA": {"name": "戲劇", "emoji": "🎭"},
    "DRA": {"name": "戲劇", "emoji": "🎭"},
    "HE": {"name": "家政", "emoji": "🍳"},
    "HEC": {"name": "家政", "emoji": "🍳"},
    "HECON": {"name": "家政", "emoji": "🍳"},
    "TLF": {"name": "科技與生活(食物)", "emoji": "🍳"},
    "COOK": {"name": "烹飪/家政", "emoji": "🍳"},
    "FN": {"name": "食物科學", "emoji": "🍳"},
    "F&N": {"name": "食物及營養", "emoji": "🍳"},
    "SEW": {"name": "縫紉/服裝", "emoji": "🧵"},
    "PE": {"name": "體育", "emoji": "👕"},
    "PED": {"name": "體育", "emoji": "👕"},
    "P.E.": {"name": "體育", "emoji": "👕"},
    "SPORT": {"name": "體育", "emoji": "👕"},
    "SWIM": {"name": "游泳", "emoji": "🏊"},
    # Ethics, Religion, Pastoral & Activities
    "RME": {"name": "宗教/倫理", "emoji": "🕊️"},
    "ERS": {"name": "倫理與宗教", "emoji": "🕊️"},
    "RS": {"name": "宗教科", "emoji": "🕊️"},
    "REL": {"name": "宗教科", "emoji": "🕊️"},
    "RE": {"name": "宗教教育", "emoji": "🕊️"},
    "BIBLE": {"name": "聖經科", "emoji": "🕊️"},
    "BK": {"name": "聖經知識", "emoji": "🕊️"},
    "ETH": {"name": "倫理", "emoji": "🕊️"},
    "ME": {"name": "德育課", "emoji": "💛"},
    "MCE": {"name": "德育及公民教育", "emoji": "💛"},
    "LWL": {"name": "全方位學習", "emoji": "🌱"},
    "OLE": {"name": "其他學習經歷", "emoji": "🌱"},
    "ECA": {"name": "課外活動", "emoji": "🎪"},
    "CCA": {"name": "聯課活動", "emoji": "🎪"},
    "CLUB": {"name": "學會活動", "emoji": "🎪"},
    "ACT": {"name": "校園活動", "emoji": "🎉"},
    "HM": {"name": "班主任課", "emoji": "🏫"},
    "CT": {"name": "班主任課", "emoji": "🏫"},
    "CTP": {"name": "班主任課", "emoji": "🏫"},
    "FORM": {"name": "班主任課", "emoji": "🏫"},
    "FT": {"name": "班主任課", "emoji": "🏫"},
    "TUT": {"name": "導修課", "emoji": "🏫"},
    "ASM": {"name": "週會/早會", "emoji": "📣"},
    "ASS": {"name": "週會/早會", "emoji": "📣"},
    "ASSEM": {"name": "週會/早會", "emoji": "📣"},
    "LIB": {"name": "圖書館課", "emoji": "📚"},
    "STUDY": {"name": "自修課", "emoji": "🤫"},
    "SS": {"name": "自修課", "emoji": "🤫"},
    "SELF": {"name": "自修課", "emoji": "🤫"},
    "GUID": {"name": "成長/輔導課", "emoji": "🧭"},
    "CAREER": {"name": "生涯規劃", "emoji": "🧭"},
    "CLP": {"name": "生涯規劃", "emoji": "🧭"},
    "LP": {"name": "生命教育", "emoji": "🧭"},
    # Hong Kong Primary School Curriculum (including 2025/26 Primary Humanities & Primary Science)
    "GS": {"name": "常識", "emoji": "🌐"},
    "GEN": {"name": "常識", "emoji": "🌐"},
    "PH": {"name": "小學人文", "emoji": "🌏"},
    "PHUM": {"name": "小學人文", "emoji": "🌏"},
    "HUM": {"name": "人文科", "emoji": "🌏"},
    "PS": {"name": "小學科學", "emoji": "🔬"},
    "PSCI": {"name": "小學科學", "emoji": "🔬"},
    "HW": {"name": "導修/功課", "emoji": "✏️"},
    "GD": {"name": "功課輔導", "emoji": "✏️"},
    "MR": {"name": "早讀課", "emoji": "📚"},
    "MGA": {"name": "成長課", "emoji": "🌱"},
    "MGE": {"name": "德育成長", "emoji": "🌱"},
    "LIFE": {"name": "生命教育", "emoji": "🌱"},
}

SUBJECT_EN_NAMES: dict[str, str] = {
    "CHIN": "Chinese", "CHI": "Chinese", "CHLANG": "Chinese", "CHIL": "Chinese Lit.", "CLIT": "Chinese Lit.",
    "ENG": "English", "EL": "English", "ENGL": "English", "ENGO": "Eng. Oral", "ORAL": "Oral", "NET": "NET",
    "ELIT": "Eng. Lit.", "LIT": "Literature", "READ": "Reading", "MR": "Morning Reading",
    "PTH": "Putonghua", "PUT": "Putonghua",
    "FREN": "French", "FRE": "French", "JAP": "Japanese", "JPN": "Japanese", "SPAN": "Spanish", "SPA": "Spanish", "KOR": "Korean",
    "MATH": "Maths", "MAT": "Maths", "MATHS": "Maths", "M1": "Maths (M1)", "M2": "Maths (M2)",
    "CS": "Citizenship", "CSD": "Citizenship", "LS": "Liberal Studies", "CIV": "Civic Ed.",
    "CES": "Citizenship & Econ", "IH": "Int. Humanities", "L&S": "Life & Society", "LNS": "Life & Society", "PSHE": "PSHE",
    "CHIS": "Chinese History", "CHIST": "Chinese History", "HIST": "History", "WHIST": "World History",
    "GEOG": "Geography", "GEO": "Geography", "ECON": "Economics", "ECO": "Economics",
    "BAFS": "BAFS", "BAF": "BAFS", "ACC": "Accounting", "ACCT": "Accounting", "BUS": "Business", "BM": "Business Mgmt",
    "THS": "Tourism", "TH": "Tourism", "HMSC": "Health Mgmt", "HMS": "Health Mgmt",
    "PHY": "Physics", "PHYS": "Physics", "CHEM": "Chemistry", "CHE": "Chemistry", "BIO": "Biology", "BIOL": "Biology",
    "IS": "Int. Science", "SCI": "Science", "CSCI": "Combined Sci.", "PS": "Primary Science", "PSCI": "Primary Science",
    "GS": "General Studies", "GEN": "General Studies", "PH": "Primary Humanities", "PHUM": "Primary Humanities", "HUM": "Humanities",
    "ICT": "ICT", "IT": "IT", "CL": "Computer", "COMP": "Computer", "COM": "Computer",
    "STEAM": "STEAM", "STEM": "STEM", "AI": "AI", "CODE": "Coding", "ROBOT": "Robotics",
    "DAT": "Design & Tech", "DT": "Design & Tech", "D&T": "Design & Tech", "TE": "Tech Ed.", "TL": "Tech & Living", "T&L": "Tech & Living",
    "VA": "Visual Arts", "ART": "Visual Arts", "ARTD": "Art & Design",
    "MUS": "Music", "MUSIC": "Music", "DRAMA": "Drama", "DRA": "Drama",
    "HE": "Home Econ.", "HEC": "Home Econ.", "HECON": "Home Econ.", "TLF": "Food & Living",
    "COOK": "Cooking", "FN": "Food Science", "F&N": "Food & Nutrition", "SEW": "Needlework",
    "PE": "PE", "PED": "PE", "P.E.": "PE", "SPORT": "Sports", "SWIM": "Swimming",
    "RME": "Religious Ed.", "ERS": "Ethics & Rel.", "RS": "Religious Studies", "REL": "Religion", "RE": "Religious Ed.",
    "BIBLE": "Bible", "BK": "Bible Knowledge", "ETH": "Ethics", "ME": "Moral Ed.", "MCE": "Moral & Civic",
    "LWL": "Life-wide Learning", "OLE": "OLE", "ECA": "ECA", "CCA": "CCA", "CLUB": "Club", "ACT": "Activity",
    "HM": "Class Period", "CT": "Class Teacher", "CTP": "Class Period", "FORM": "Form Period", "FT": "Form Teacher",
    "TUT": "Tutorial", "HW": "Homework", "GD": "Guided Study", "MGA": "Growth Ed.", "MGE": "Moral Growth", "LIFE": "Life Ed.",
    "ASM": "Assembly", "ASS": "Assembly", "ASSEM": "Assembly",
    "LIB": "Library", "STUDY": "Self-Study", "SS": "Self-Study", "SELF": "Self-Study",
    "GUID": "Guidance", "CAREER": "Career Planning", "CLP": "Life Planning", "LP": "Life Ed.",
}

_ZH_SUBJECT_FALLBACKS: list[tuple[tuple[str, ...], str, str]] = [
    (("常識", "常识"), "GS", "🌐"),
    (("個人、社會及人文", "個人社會及人文", "个人、社会及人文", "个人社会及人文"), "PSHE", "🌐"),
    (("綜合人文", "综合人文"), "IH", "🌐"),
    (("小學人文", "小学人文"), "PH", "🌏"),
    (("小學科學", "小学科学"), "PS", "🔬"),
    (("導修", "导修", "功課", "功课"), "HW", "✏️"),
    (("早讀", "早读"), "MR", "📚"),
    (("成長", "成长"), "MGA", "🌱"),
    (("游泳", "游水"), "SWIM", "🏊"),
    (("體育", "体育"), "PE", "👕"),
    (("視覺藝術", "视觉艺术", "視藝", "视艺", "美術", "美术"), "VA", "🎨"),
    (("音樂", "音乐"), "MUS", "🎵"),
    (("科技與生活", "科技与生活"), "T&L", "🧵"),
    (("家政", "烹飪", "烹饪", "食物"), "HE", "🍳"),
    (("設計", "设计"), "DAT", "🛠️"),
    (("化學", "化学"), "CHEM", "🧪"),
    (("物理",), "PHY", "⚡"),
    (("生物",), "BIO", "🧬"),
    (("資訊", "资讯", "電腦", "电脑", "編程", "编程"), "ICT", "💻"),
    (("科學", "科学"), "IS", "🔬"),
    (("中史", "中國歷史", "中国历史"), "CHIS", "📜"),
    (("歷史", "历史"), "HIST", "🏛️"),
    (("地理",), "GEOG", "🗺️"),
    (("人文",), "PH", "🌏"),
    (("公民、經濟與社會", "公民經濟與社會", "公民、经济与社会", "公民经济与社会"), "CES", "🏛️"),
    (("生活與社會", "生活与社会"), "L&S", "🏛️"),
    (("健康管理", "社會關懷", "社会关怀"), "HMSC", "🩺"),
    (("經濟", "经济"), "ECON", "💹"),
    (("企會財", "企会财", "會計", "会计"), "BAFS", "🧾"),
    (("德育",), "MCE", "💛"),
    (("公民教育",), "CIV", "🌏"),
    (("公社", "公民", "通識", "通识"), "CS", "🌏"),
    (("戲劇", "戏剧"), "DRAMA", "🎭"),
    (("圖書", "图书"), "LIB", "📚"),
    (("閱讀", "阅读"), "READ", "📖"),
    (("中國文學", "中国文学"), "CHIL", "📚"),
    (("英國文學", "英国文学"), "ELIT", "🪶"),
    (("英語口語", "英语口语", "英文口語", "英文口语"), "ENGO", "🗣️"),
    (("普通話", "普通话"), "PTH", "🗣️"),
    (("數學延伸(M1)", "数学延伸(M1)", "數學延伸（M1）", "数学延伸（M1）", "延伸部分單元一", "延伸部分单元一", "微積分與統計", "微积分与统计"), "M1", "📊"),
    (("數學延伸(M2)", "数学延伸(M2)", "數學延伸（M2）", "数学延伸（M2）", "延伸部分單元二", "延伸部分单元二", "代數與微積分", "代数与微积分"), "M2", "📈"),
    (("數學", "数学"), "MATH", "📐"),
    (("中文", "中國語文", "中国语文"), "CHIN", "📖"),
    (("英文", "英國語文", "英国语文", "英語", "英语"), "ENG", "🔤"),
    (("宗教", "聖經", "圣经", "倫理", "伦理"), "RME", "🕊️"),
    (("生命教育",), "LP", "🧭"),
    (("全方位學習", "全方位学习", "其他學習經歷", "其他学习经历"), "LWL", "🌱"),
    (("班主任", "班會", "班会"), "HM", "🏫"),
    (("週會", "周会", "早會", "早会"), "ASM", "📣"),
    (("自修",), "STUDY", "🤫"),
    (("旅遊", "旅游"), "THS", "✈️"),
]

PE_SUBJECT_CODES: frozenset[str] = frozenset({"PE", "PED", "P.E.", "SPORT", "SWIM"})
LAB_SUBJECT_CODES: frozenset[str] = frozenset({"CHEM", "CHE", "PHY", "PHYS", "BIO", "BIOL", "IS", "SCI", "CSCI", "PS", "PSCI"})
HIGHLIGHT_CHAIN_CODES: frozenset[str] = frozenset(
    {
        "PE", "PED", "P.E.", "SPORT", "SWIM",
        "CHEM", "CHE", "PHY", "PHYS", "BIO", "BIOL", "IS", "SCI", "CSCI", "PS", "PSCI", "GS", "PH", "PHUM",
        "ICT", "IT", "CL", "COMP", "STEAM", "STEM", "AI", "DAT", "DT", "D&T",
        "VA", "ART", "MUS", "MUSIC", "HE", "HEC", "HECON", "TL", "T&L", "TLF", "COOK", "FN", "F&N",
        "CHIS", "HIST", "GEOG", "ECON", "BAFS", "M1", "M2", "DRAMA",
    }
)


_ZH_EXACT_SUBJECT_MAP: dict[str, str] = {
    "英語口語": "ENGO",
    "英语口语": "ENGO",
}
_BUILTIN_ZH_NAMES_BY_CODE: dict[str, set[str]] = {}
for _subj_code, _subj_meta in DEFAULT_SUBJECTS.items():
    _nm = str(_subj_meta.get("name") or "").strip()
    if _nm:
        _ZH_EXACT_SUBJECT_MAP.setdefault(_nm.upper(), _subj_code)
        _ZH_EXACT_SUBJECT_MAP.setdefault(to_zh_hans(_nm).upper(), _subj_code)
        _BUILTIN_ZH_NAMES_BY_CODE.setdefault(_subj_code, set()).update({_nm, to_zh_hans(_nm)})
for _kws, _fb_code, _ in _ZH_SUBJECT_FALLBACKS:
    _bucket = _BUILTIN_ZH_NAMES_BY_CODE.setdefault(_fb_code, set())
    for _kw in _kws:
        _bucket.add(_kw)
        _bucket.add(to_zh_hans(_kw))


def normalize_subject_code_base(raw_subject: str) -> str:
    """Normalize codes like 'CHEM(1)', 'P.E.', 'ENG-2' to their base uppercase lookup token."""
    raw = str(raw_subject or "").strip()
    if not raw:
        return ""
    up = raw.upper()
    if up in DEFAULT_SUBJECTS:
        return up
    if up in _ZH_EXACT_SUBJECT_MAP:
        return _ZH_EXACT_SUBJECT_MAP[up]
    no_dots = up.replace(".", "")
    if no_dots in DEFAULT_SUBJECTS:
        return no_dots
    base = re.sub(r"[\s(\[（\-_/].*$", "", up).strip()
    if base in DEFAULT_SUBJECTS:
        return base
    base_no_dots = base.replace(".", "")
    if base_no_dots in DEFAULT_SUBJECTS:
        return base_no_dots
    base_no_digits = re.sub(r"\d+$", "", base_no_dots)
    if base_no_digits and base_no_digits in DEFAULT_SUBJECTS:
        return base_no_digits
    for keywords, code, _ in _ZH_SUBJECT_FALLBACKS:
        if any(kw in raw or kw.upper() in up for kw in keywords):
            return code
    return up


def lookup_subject_meta(
    raw_subject: str,
    subjects_cfg: dict[str, Any] | None = None,
    lang: str = "zh-Hant",
) -> dict[str, str]:
    """Resolve localized display name and emoji for any subject code, alias, suffix, or Chinese name."""
    raw = str(raw_subject or "").strip()
    norm_lang = normalize_lang(lang)
    cfg = subjects_cfg if isinstance(subjects_cfg, dict) else DEFAULT_SUBJECTS
    base = normalize_subject_code_base(raw)

    def _localize_meta(name_val: str, emoji_val: str, code_hint: str) -> dict[str, str]:
        if norm_lang == "en":
            default_meta = DEFAULT_SUBJECTS.get(code_hint) or DEFAULT_SUBJECTS.get(base)
            known_zh = _BUILTIN_ZH_NAMES_BY_CODE.get(code_hint, set()) | _BUILTIN_ZH_NAMES_BY_CODE.get(base, set())
            # Only swap in built-in English name when name_val matches the built-in default or known synonym for this code
            if default_meta is None or name_val in known_zh:
                en_name = SUBJECT_EN_NAMES.get(code_hint) or SUBJECT_EN_NAMES.get(base)
                return {"name": en_name or name_val, "emoji": emoji_val}
            return {"name": name_val, "emoji": emoji_val}
        if norm_lang == "zh-Hans":
            return {"name": to_zh_hans(name_val), "emoji": emoji_val}
        return {"name": name_val, "emoji": emoji_val}

    if raw in cfg and isinstance(cfg[raw], dict):
        return _localize_meta(str(cfg[raw].get("name") or raw), str(cfg[raw].get("emoji") or "📘"), raw.upper())
    up = raw.upper()
    if up in cfg and isinstance(cfg[up], dict):
        return _localize_meta(str(cfg[up].get("name") or raw), str(cfg[up].get("emoji") or "📘"), up)
    if base in cfg and isinstance(cfg[base], dict):
        return _localize_meta(str(cfg[base].get("name") or raw), str(cfg[base].get("emoji") or "📘"), base)
    if base in DEFAULT_SUBJECTS:
        d = DEFAULT_SUBJECTS[base]
        return _localize_meta(d["name"], d["emoji"], base)
    return {"name": to_zh_hans(raw) if norm_lang == "zh-Hans" else raw, "emoji": "📘"}


def is_pe_subject(raw_subject: str) -> bool:
    """Return True if *raw_subject* is PE / Sports / Swimming."""
    base = normalize_subject_code_base(raw_subject)
    return base in PE_SUBJECT_CODES


def build_auto_day_reminders(
    lessons: Sequence[Mapping[str, Any]],
    *,
    special_notes: list[str] | None = None,
    max_lines: int = 3,
    lang: str = "zh-Hant",
) -> str:
    """
    Generate concise, practical daily packing/preparation reminders in zh-Hant / zh-Hans / en
    based on today's subjects and lab rooms (PE, Swim, Lab, VA, Music, HE, D&T/STEM, ICT).
    """
    if not lessons and not special_notes:
        return ""

    codes = [normalize_subject_code_base(str(it.get("subject") or "")) for it in lessons]
    code_set = set(codes)
    reminders: list[str] = []

    if "SWIM" in code_set:
        reminders.append(
            tr(
                lang,
                "🏊 今天有游泳課，記得帶泳衣、泳鏡、泳帽和毛巾！",
                "🏊 Swimming today — remember your swimwear, goggles, cap, and towel!",
            )
        )
    elif code_set & {"PE", "PED", "P.E.", "SPORT"}:
        reminders.append(
            tr(
                lang,
                "👕 今天有體育課，記得帶體育服、運動鞋和水壺！",
                "👕 PE today — remember your PE kit, sports shoes, and water bottle!",
            )
        )

    norm_lang = normalize_lang(lang)
    effective_notes = list(special_notes or [])
    if not effective_notes:
        for it in lessons:
            note_s = str(it.get("note") or "").strip()
            matched_pref = next((pref for pref in ("特例課室 ", "特例课室 ") if note_s.startswith(pref)), "")
            if matched_pref:
                p = it.get("period", "")
                subj = str(it.get("subject") or "").strip()
                rm = str(it.get("room") or note_s.removeprefix(matched_pref).strip()).strip()
                if norm_lang == "en":
                    disp_subj = lookup_subject_meta(subj, lang="en")["name"] if re.search(r"[\u4e00-\u9fff]", subj) else subj
                    effective_notes.append(f"P{p} **{disp_subj}** is in **`{rm}`** (special room)")
                else:
                    effective_notes.append(f"第 {p} 節 **{subj}** 改於 **`{rm}`** 上課（非平時課室）")

    if effective_notes:
        sep = "; " if norm_lang == "en" else "；"
        notes_joined = sep.join(to_zh_hans(n) if norm_lang == "zh-Hans" else n for n in effective_notes)
        reminders.append(f"📍 {notes_joined}")

    # Science lab reminder when a science class is scheduled in a lab / science room
    lab_rooms: list[str] = []
    for it, c in zip(lessons, codes):
        room = str(it.get("room") or "").strip()
        if c in LAB_SUBJECT_CODES and room and re.search(r"(?:LAB|SCI|STEM|實驗|实验|科學|科学)", room, re.I):
            if room not in lab_rooms:
                lab_rooms.append(room)
    if lab_rooms:
        rooms_str = " / ".join(lab_rooms[:2])
        reminders.append(
            tr(
                lang,
                f"🧪 今天有科學實驗課（`{rooms_str}`），記得帶實驗袍與實驗簿！",
                f"🧪 Science Lab today (`{rooms_str}`) — remember your lab coat & workbook!",
            )
        )

    if code_set & {"VA", "ART", "ARTD"}:
        reminders.append(
            tr(
                lang,
                "🎨 今天有視藝課，記得帶畫具、顏料或作品資料夾！",
                "🎨 Visual Arts today — remember your art supplies & portfolio!",
            )
        )
    if code_set & {"HE", "HEC", "HECON", "TL", "T&L", "TLF", "COOK", "FN", "F&N", "SEW"}:
        reminders.append(
            tr(
                lang,
                "🍳 今天有家政／科技與生活課，記得帶圍裙、食材或針線材料！",
                "🍳 Home Econ / Tech & Living today — remember your apron & materials!",
            )
        )
    if code_set & {"MUS", "MUSIC"}:
        reminders.append(
            tr(
                lang,
                "🎵 今天有音樂課，記得帶樂譜或牧童笛／樂器！",
                "🎵 Music today — remember your music book & recorder/instrument!",
            )
        )
    if code_set & {"DAT", "DT", "D&T", "TE", "STEAM", "STEM", "ROBOT"}:
        reminders.append(
            tr(
                lang,
                "🛠️ 今天有設計與科技／STEM 課，記得帶草圖或作品材料！",
                "🛠️ D&T / STEM today — remember your sketches & project materials!",
            )
        )
    if code_set & {"ICT", "IT", "CL", "COMP", "COM", "CODE"} and any(
        re.search(r"(?<![A-Z])(?:COMP|ICT|MMLC|IT)(?:\d+|[A-Z]?)(?![A-Z])|電腦|电脑", str(it.get("room") or ""), re.I)
        for it, c in zip(lessons, codes)
        if c in {"ICT", "IT", "CL", "COMP", "COM", "CODE"}
    ):
        reminders.append(
            tr(
                lang,
                "💻 今天有電腦室課堂，記得帶練習檔／USB 或確認登入帳號！",
                "💻 Computer Room lesson today — remember your files/USB & login!",
            )
        )

    return "\n".join(reminders[:max_lines])


def matches_auto_tip(tip_text: str, lessons: Sequence[Mapping[str, Any]]) -> bool:
    clean = (tip_text or "").strip()
    if not clean:
        return False
    return clean in {
        build_auto_day_reminders(lessons, lang=cand_l)
        for cand_l in ("zh-Hant", "zh-Hans", "en")
    }


def resolve_day_tip(
    saved_tip: str | None,
    lessons: Sequence[Mapping[str, Any]],
    *,
    lang: str = "zh-Hant",
) -> str:
    """
    Return localized day reminder tip:
    - If *saved_tip* is empty or matches the unmodified system-generated auto-tip in any language,
      dynamically render `build_auto_day_reminders` in *lang* (zero cross-language leak!).
    - Otherwise preserve the user's custom tip (converting Traditional->Simplified for zh-Hans).
    """
    clean_saved = str(saved_tip or "").strip()
    if not clean_saved:
        return build_auto_day_reminders(lessons, lang=lang)
    if matches_auto_tip(clean_saved, lessons):
        return build_auto_day_reminders(lessons, lang=lang)
    return to_zh_hans(clean_saved) if normalize_lang(lang) == "zh-Hans" else clean_saved

BELL_PRESETS: dict[str, dict[str, Any]] = {
    "hk_7p": {
        "label": "標準 7 節制（08:30–15:35 · 壓縮 12:50 完課）",
        "regular": {
            "assembly": "08:00-08:30",
            "morning_label": "☀️ 上午課表（08:00–08:30 早會 · 小息 09:15 / 11:05）",
            "afternoon_label": "🌤️ 下午課表（午飯 12:50–13:55 · 15:35 放學）",
            "dismissal_hm": [15, 35],
            "afternoon_start_period": 6,
            "periods": {
                "1": "08:30-09:15",
                "2": "09:30-10:15",
                "3": "10:20-11:05",
                "4": "11:15-12:00",
                "5": "12:05-12:50",
                "6": "14:00-14:45",
                "7": "14:50-15:35",
            },
        },
        "compressed": {
            "assembly": "08:00-08:15",
            "summary_note": "已按壓縮時間表排時（08:00 早會 · 每節 35 分鐘 · 12:50 完課）",
            "dismissal_hm": [12, 50],
            "sections": [
                {"label": "☀️ 第一段（08:00–08:15 早會 · P1–P3）", "periods": [1, 2, 3]},
                {"label": "🌤️ 第二段（10:00–10:15 小息 · P4–P5）", "periods": [4, 5]},
                {"label": "🕛 第三段（11:25–11:40 小息 · P6–P7 · 12:50 完課）", "periods": [6, 7]},
            ],
            "periods": {
                "1": "08:15-08:50",
                "2": "08:50-09:25",
                "3": "09:25-10:00",
                "4": "10:15-10:50",
                "5": "10:50-11:25",
                "6": "11:40-12:15",
                "7": "12:15-12:50",
            },
        },
    },
    "hk_8p": {
        "label": "標準 8 節制（08:20–15:35 · 壓縮 12:45 完課）",
        "regular": {
            "assembly": "08:00-08:20",
            "morning_label": "☀️ 上午課表（P1–P5）",
            "afternoon_label": "🌤️ 下午課表（P6–P8 · 15:35 放學）",
            "dismissal_hm": [15, 35],
            "afternoon_start_period": 6,
            "periods": {
                "1": "08:20-09:00",
                "2": "09:00-09:40",
                "3": "09:55-10:35",
                "4": "10:35-11:15",
                "5": "11:30-12:10",
                "6": "13:25-14:05",
                "7": "14:05-14:45",
                "8": "14:55-15:35",
            },
        },
        "compressed": {
            "assembly": "08:00-08:15",
            "summary_note": "已按壓縮時間表排時（每節 30 分鐘 · 12:45 完課）",
            "dismissal_hm": [12, 45],
            "sections": [
                {"label": "☀️ 第一段（P1–P3）", "periods": [1, 2, 3]},
                {"label": "🌤️ 第二段（P4–P6）", "periods": [4, 5, 6]},
                {"label": "🕛 第三段（P7–P8 · 12:45 完課）", "periods": [7, 8]},
            ],
            "periods": {
                "1": "08:15-08:45",
                "2": "08:45-09:15",
                "3": "09:15-09:45",
                "4": "10:00-10:30",
                "5": "10:30-11:00",
                "6": "11:00-11:30",
                "7": "11:45-12:15",
                "8": "12:15-12:45",
            },
        },
    },
    "hk_9p": {
        "label": "標準 9 節制（08:15–15:40 · 壓縮 12:57 完課）",
        "regular": {
            "assembly": "08:00-08:15",
            "morning_label": "☀️ 上午課表（P1–P6）",
            "afternoon_label": "🌤️ 下午課表（P7–P9 · 15:40 放學）",
            "dismissal_hm": [15, 40],
            "afternoon_start_period": 7,
            "periods": {
                "1": "08:15-08:50",
                "2": "08:50-09:25",
                "3": "09:40-10:15",
                "4": "10:15-10:50",
                "5": "11:05-11:40",
                "6": "11:40-12:15",
                "7": "13:30-14:05",
                "8": "14:05-14:40",
                "9": "14:55-15:40",
            },
        },
        "compressed": {
            "assembly": "08:00-08:15",
            "summary_note": "已按壓縮時間表排時（每節 28 分鐘 · 12:57 完課）",
            "dismissal_hm": [12, 57],
            "sections": [
                {"label": "☀️ 第一段（P1–P3）", "periods": [1, 2, 3]},
                {"label": "🌤️ 第二段（P4–P6）", "periods": [4, 5, 6]},
                {"label": "🕛 第三段（P7–P9 · 12:57 完課）", "periods": [7, 8, 9]},
            ],
            "periods": {
                "1": "08:15-08:43",
                "2": "08:43-09:11",
                "3": "09:11-09:39",
                "4": "09:54-10:22",
                "5": "10:22-10:50",
                "6": "10:50-11:18",
                "7": "11:33-12:01",
                "8": "12:01-12:29",
                "9": "12:29-12:57",
            },
        },
    },
}


def get_default_bell_schedule(preset_key: str = "hk_7p") -> dict[str, Any]:
    preset = BELL_PRESETS.get(preset_key) or BELL_PRESETS["hk_7p"]
    return {
        "regular": deepcopy(preset["regular"]),
        "compressed": deepcopy(preset["compressed"]),
    }


def merge_subject_metadata(custom_subjects: dict[str, Any] | None = None) -> dict[str, dict[str, str]]:
    merged = deepcopy(DEFAULT_SUBJECTS)
    if isinstance(custom_subjects, dict):
        for code, meta in custom_subjects.items():
            if not isinstance(code, str) or not code.strip():
                continue
            key = code.strip().upper()
            if isinstance(meta, dict):
                base = merged.get(key, {"name": key, "emoji": "📘"})
                merged[key] = {
                    "name": str(meta.get("name") or base["name"]),
                    "emoji": str(meta.get("emoji") or base["emoji"]),
                }
            elif isinstance(meta, str) and meta.strip():
                merged[key] = {"name": meta.strip(), "emoji": merged.get(key, {}).get("emoji", "📘")}
    return merged
