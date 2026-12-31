"""Lesson times, live status and compact lesson summaries."""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from hk_holidays import HIGHLIGHT_CHAIN_CODES, lookup_subject_meta, normalize_subject_code_base
from i18n import normalize_lang, to_zh_hans, tr
from schedule_clock import _to_local_dt


def compact_lesson_chain(
    lessons: Sequence[Mapping[str, Any]],
    subjects_cfg: dict[str, Any],
    *,
    lang: str = "zh-Hant",
) -> str:
    """Merge consecutive identical subjects into clean backtick pills for mobile-friendly Embeds."""
    if not lessons:
        return ""
    norm_lang = normalize_lang(lang)
    grouped: list[tuple[str, int]] = []
    last_period: int | None = None
    for item in lessons:
        subj = item["subject"]
        raw_p = item.get("period")
        cur_p = int(raw_p) if isinstance(raw_p, int) or (isinstance(raw_p, str) and raw_p.isdigit()) else None
        if grouped and grouped[-1][0] == subj and cur_p is not None and last_period is not None and cur_p == last_period + 1:
            grouped[-1] = (subj, grouped[-1][1] + 1)
        else:
            grouped.append((subj, 1))
        last_period = cur_p

    tokens: list[str] = []
    for subj, cnt in grouped:
        meta = lookup_subject_meta(subj, subjects_cfg, lang=norm_lang)
        if norm_lang == "zh-Hans":
            disp_subj = to_zh_hans(subj)
        elif norm_lang == "en" and re.search(r"[\u4e00-\u9fff]", subj):
            disp_subj = meta.get("name") or subj
        else:
            disp_subj = subj
        label = f"{disp_subj}×{cnt}" if cnt > 1 else disp_subj
        base_code = normalize_subject_code_base(subj)
        emoji = meta.get("emoji", "")
        if base_code in HIGHLIGHT_CHAIN_CODES and emoji:
            tokens.append(f"`{label} {emoji}`")
        else:
            tokens.append(f"`{label}`")
    return " ".join(tokens)


def _relative_label(delta_days: int, lang: str = "zh-Hant") -> str:
    if delta_days == 0:
        return tr(lang, "今天", "Today")
    if delta_days == 1:
        return tr(lang, "明天", "Tomorrow")
    if delta_days == 2:
        return tr(lang, "後天", "In 2 days")
    if delta_days == -1:
        return tr(lang, "昨天", "Yesterday")
    if delta_days > 0:
        return tr(lang, f"{delta_days} 天後", f"In {delta_days} days")
    return tr(lang, f"{abs(delta_days)} 天前", f"{abs(delta_days)} days ago")


def _parse_time_span_minutes(raw: str) -> tuple[int, int] | None:
    norm = (
        str(raw or "")
        .replace("：", ":")
        .replace(".", ":")
        .replace("～", "-")
        .replace("〜", "-")
        .replace("－", "-")
        .replace("−", "-")
        .replace("—", "-")
    )
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*[-–~至到]\s*(\d{1,2}):(\d{2})\s*$", norm)
    if not m:
        return None
    sh, sm, eh, em = (int(m.group(i)) for i in range(1, 5))
    if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
        return None
    s_min = sh * 60 + sm
    e_min = eh * 60 + em
    return (s_min, e_min) if e_min > s_min else None


def compute_live_lesson_status(
    lessons: Sequence[Mapping[str, Any]],
    target_date_iso: str,
    now_dt: datetime,
    *,
    subjects_cfg: dict[str, Any] | None = None,
    homeroom: str = "",
    lang: str = "zh-Hant",
) -> dict[str, Any] | None:
    """Compute current/next period live highlight when viewing today's active school timetable."""
    now_dt = _to_local_dt(now_dt)
    if not lessons or target_date_iso != now_dt.date().isoformat():
        return None

    timed: list[tuple[int, int, Mapping[str, Any]]] = []
    untimed: list[int] = []
    for item in lessons:
        span = _parse_time_span_minutes(str(item.get("time") or ""))
        if span is not None:
            timed.append((span[0], span[1], item))
        else:
            untimed.append(int(item["period"]))
    if not timed:
        return None

    timed.sort(key=lambda t: (t[0], int(t[2]["period"])))
    # A missing bell is not a free period. Only make a prediction between
    # two known times if no scheduled lesson falls in that gap.
    def unknown_before(index: int) -> bool:
        prev = int(timed[index - 1][2]["period"]) if index else 0
        following = int(timed[index][2]["period"]) if index < len(timed) else None
        return any(period > prev and (following is None or period < following) for period in untimed)

    now_min = now_dt.hour * 60 + now_dt.minute
    subj_map = subjects_cfg or {}

    norm_lang = normalize_lang(lang)

    def _brief(item: Mapping[str, Any]) -> str:
        subj = str(item.get("subject") or "")
        meta = lookup_subject_meta(subj, subj_map, lang=norm_lang)
        zh = str(meta.get("name") or "")
        if norm_lang == "zh-Hans":
            disp_subj = to_zh_hans(subj)
        elif norm_lang == "en" and re.search(r"[\u4e00-\u9fff]", subj) and zh:
            disp_subj = zh
        else:
            disp_subj = subj
        same_name = to_zh_hans(zh).upper() == to_zh_hans(disp_subj).upper()
        label = f"P{item['period']} {disp_subj}" + (f" {zh}" if zh and not same_name else "")
        room = str(item.get("room") or "").strip()
        if room:
            badge = f" 📍`{room}`" if (homeroom and room != homeroom) else f" `{room}`"
            label += badge
        return label

    for idx, (s_min, e_min, item) in enumerate(timed):
        if s_min <= now_min < e_min:
            rem = e_min - now_min
            cur_b = _brief(item)
            banner = tr(
                lang,
                f"▶️ **現正上課：{cur_b}**（餘 `{rem}` 分鐘）",
                f"▶️ **In Class: {cur_b}** (`{rem}` min left)",
            )
            next_period: int | None = None
            if idx + 1 < len(timed) and not unknown_before(idx + 1):
                nxt_item = timed[idx + 1][2]
                next_period = int(nxt_item["period"])
                nxt_b = _brief(nxt_item).replace("`", "")
                banner += tr(lang, f" → 下一節 `{nxt_b}`", f" → Next `{nxt_b}`")
            return {
                "state": "ongoing",
                "active_period": int(item["period"]),
                "next_period": next_period,
                "remaining_min": rem,
                "wait_min": None,
                "banner": banner,
            }
        if now_min < s_min:
            if unknown_before(idx):
                return None
            wait = s_min - now_min
            start_hhmm = f"{s_min // 60:02d}:{s_min % 60:02d}"
            cur_b = _brief(item)
            if wait <= 90:
                banner = tr(
                    lang,
                    f"⏭️ **距離下一節還有 `{wait}` 分鐘：{cur_b}**（`{start_hhmm}` 開始）",
                    f"⏭️ **Next in `{wait}` min: {cur_b}** (starts `{start_hhmm}`)",
                )
            elif idx == 0:
                banner = tr(
                    lang,
                    f"🌅 **今日首節（`{start_hhmm}`）：{cur_b}**",
                    f"🌅 **First Period (`{start_hhmm}`): {cur_b}**",
                )
            else:
                wh, wm = divmod(wait, 60)
                wait_txt = f"{wh} 小時 {wm} 分鐘" if wm else f"{wh} 小時"
                wait_en = f"{wh}h {wm}m" if wm else f"{wh}h"
                banner = tr(
                    lang,
                    f"⏭️ **距離下一節還有 `{wait_txt}`：{cur_b}**（`{start_hhmm}` 開始）",
                    f"⏭️ **Next in `{wait_en}`: {cur_b}** (starts `{start_hhmm}`)",
                )
            return {
                "state": "before" if idx == 0 else "upcoming",
                "active_period": None,
                "next_period": int(item["period"]),
                "remaining_min": None,
                "wait_min": wait,
                "banner": banner,
            }

    if unknown_before(len(timed)):
        return None
    return {
        "state": "finished",
        "active_period": None,
        "next_period": None,
        "remaining_min": 0,
        "wait_min": None,
        "banner": tr(lang, "🎉 **今日常規課堂已全部結束**", "🎉 **All regular classes finished for today**"),
    }
