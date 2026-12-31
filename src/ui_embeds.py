#!/usr/bin/env python3
"""
ui_embeds.py
Mobile-friendly trilingual Discord Embed builders for HK Primary & Secondary Timetable Bot
(Traditional Chinese zh-Hant, Simplified Chinese zh-Hans, and English en):
- Single-day, 7-day overview, cycle/weekly day, error, and unconfigured timetable cards.
- /setup dashboard checklist embed.
- Strict Discord Embed length bounds protection (title <= 256, description <= 3500,
  field name <= 256, field value <= 1024, total safely <= 6000).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

import discord

from hk_holidays import is_pe_subject, lookup_subject_meta
from i18n import LANGUAGE_LABELS, normalize_lang, to_zh_hans, tr
from calendar_rules import format_date_spans
from lesson_status import compact_lesson_chain
from ui_links import policy_url


def _clamp(text: str, limit: int) -> str:
    """Safely truncate *text* to *limit* characters so Discord never rejects oversized Embeds."""
    s = str(text or "")
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def _add_clamped_field(embed: discord.Embed, *, name: str, value: str, inline: bool = False) -> None:
    if len(embed.fields) >= 25:
        return
    safe_name = _clamp(name, 256).strip() or "—"
    safe_val = _clamp(value, 1024).strip() or "—"
    embed.add_field(name=safe_name, value=safe_val, inline=inline)


def _add_chunked_field(embed: discord.Embed, *, name: str, lines: list[str]) -> None:
    """Split long lesson lists (>1024 chars) across continuation fields within Discord's 25-field cap."""
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for ln in lines:
        add_len = len(ln) + (1 if cur else 0)
        if cur and cur_len + add_len > 1000:
            chunks.append("\n".join(cur))
            cur = [ln]
            cur_len = len(ln)
        else:
            cur.append(ln)
            cur_len += add_len
    if cur:
        chunks.append("\n".join(cur))
    for idx, chunk in enumerate(chunks):
        fld_name = name if idx == 0 else f"{_clamp(name, 240)} ({idx + 1})"
        _add_clamped_field(embed, name=fld_name, value=chunk, inline=False)


def _safe_int(val: Any, default: int) -> int:
    if isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _enforce_embed_budget(embed: discord.Embed, max_total: int = 5900) -> discord.Embed:
    """Guarantee total Embed character count never exceeds Discord's 6000-char limit."""
    if len(embed) <= max_total:
        return embed

    # 1. Trim description first if it's long
    if embed.description and len(embed.description) > 200:
        excess = len(embed) - max_total
        target_desc = max(200, len(embed.description) - excess)
        embed.description = _clamp(embed.description, target_desc)
    if len(embed) <= max_total:
        return embed

    # 2. Shrink field values proportionally while keeping at least 60 chars per field
    if embed.fields:
        for _ in range(4):
            if len(embed) <= max_total:
                break
            excess = len(embed) - max_total
            val_lens = [len(f.value or "") for f in embed.fields]
            reducible = sum(max(0, ln - 60) for ln in val_lens)
            if reducible <= 0:
                break
            for idx, f in enumerate(list(embed.fields)):
                cur_len = len(f.value or "")
                avail = max(0, cur_len - 60)
                if avail <= 0:
                    continue
                cut = max(1, int((excess * avail) / reducible) + 1)
                new_len = max(60, cur_len - cut)
                embed.set_field_at(idx, name=f.name, value=_clamp(f.value or "", new_len), inline=f.inline)
    if len(embed) <= max_total:
        return embed

    # 3. Last-resort fallback: drop trailing fields until safely within budget
    while len(embed) > max_total and len(embed.fields) > 1:
        embed.remove_field(len(embed.fields) - 1)
    if len(embed) > max_total and embed.description:
        excess = len(embed) - max_total
        embed.description = _clamp(embed.description, max(0, len(embed.description) - excess))
    if len(embed) > max_total and embed.fields:
        excess = len(embed) - max_total
        last = embed.fields[-1]
        embed.set_field_at(
            len(embed.fields) - 1,
            name=last.name,
            value=_clamp(last.value or "", max(1, len(last.value or "") - excess)),
            inline=last.inline,
        )
    return embed


def _format_lesson_row(
    lesson: dict[str, Any],
    config: dict[str, Any],
    *,
    live_status: dict[str, Any] | None = None,
    lang: str = "zh-Hant",
) -> str:
    norm = normalize_lang(lang)
    subjects_cfg = config.get("subjects") or {}
    homeroom = str((config.get("student") or {}).get("homeroom") or "").strip()
    subj = str(lesson["subject"] or "").strip()
    meta = lookup_subject_meta(subj, subjects_cfg, lang=norm)
    zh = meta.get("name", subj)
    emoji = meta.get("emoji", "📘")
    if norm == "en" and re.search(r"[\u4e00-\u9fff]", subj) and zh and not re.search(r"[\u4e00-\u9fff]", zh):
        disp_subj = zh
        zh_part = ""
    else:
        disp_subj = to_zh_hans(subj) if norm == "zh-Hans" else subj
        zh_part = f" {zh}" if zh and to_zh_hans(zh).upper() != to_zh_hans(disp_subj).upper() else ""
    room_raw = str(lesson.get("room") or "").strip()
    teacher_raw = str(lesson.get("teacher") or "").strip()
    is_special_room = bool(room_raw and homeroom and room_raw.upper() != homeroom.upper())
    room = to_zh_hans(room_raw) if norm == "zh-Hans" else room_raw
    teacher = to_zh_hans(teacher_raw) if norm == "zh-Hans" else teacher_raw
    room_badge = f"**`📍{room}`**" if is_special_room else (f"`{room}`" if room else "")
    room_part = f" · {room_badge}" if room_badge else ""
    teacher_part = f" · {teacher}" if teacher else ""
    p_badge = f"P{lesson['period']} {lesson['time']}" if lesson.get("time") else f"P{lesson['period']}"
    live_prefix = ""
    if live_status:
        p_int = int(lesson["period"])
        if live_status.get("active_period") == p_int:
            live_prefix = "▶️ "
        elif (
            live_status.get("state") == "upcoming"
            and live_status.get("next_period") == p_int
            and (live_status.get("wait_min") or 999) <= 90
        ):
            live_prefix = "⏭️ "
    return f"{live_prefix}`{p_badge}` {emoji} **{disp_subj}**{zh_part}{room_part}{teacher_part}"


def _localize_class_note(raw_note: str, lang: str) -> str:
    """Dynamically localize system-generated B2C2B class change notes across zh-Hant/zh-Hans/en."""
    s = str(raw_note or "").strip()
    if not s:
        return ""
    norm = normalize_lang(lang)
    if s == "全班已恢復跟隨學校原校曆":
        s = "已清除班別校準，個人設定仍然有效"
    if norm == "en":
        if s == "初始班別課表已發布":
            return "Initial class timetable published"
        if s == "已清除班別校準，個人設定仍然有效":
            return "Class calibration cleared. Personal settings still apply."
        if s == "由班別部署包匯入建立":
            return "Deployed from class pack"
        if s == "全班停課標記已更新":
            return "Class suspension dates updated"
        m_upd = re.fullmatch(r"班別課表已更新至\s*v(\d+)", s)
        if m_upd:
            return f"Class timetable updated to v{m_upd.group(1)}"
        m_cal = re.fullmatch(r"全班統一校準[：:]\s*(\d{4}-\d{2}-\d{2})\s*起為\s*(.+)", s)
        if m_cal:
            anchor, _, dates = m_cal.group(2).partition(" · 停課 ")
            extra = " · Suspended " + dates.replace(" 天", " days") if dates else ""
            return f"Class-wide calibration: {anchor.strip()} from {m_cal.group(1)}{extra}"
        m_susp = re.fullmatch(r"全班特別停課標記[：:]\s*(.+)", s)
        if m_susp:
            return f"Class suspended date(s): {m_susp.group(1).strip()}"
        return s
    return to_zh_hans(s) if norm == "zh-Hans" else s


def _localize_bell_label(raw_label: str, fallback_zh: str, fallback_en: str, lang: str) -> str:
    norm = normalize_lang(lang)
    if norm == "en":
        return fallback_en
    txt = (raw_label or fallback_zh).replace('今日課表', '當日課表').replace('今日课表', '当日课表')
    return to_zh_hans(txt) if norm == "zh-Hans" else txt


def build_public_schedule(payload: dict[str, Any], lang: str) -> discord.Embed | None:
    """Only numeric dates, periods and clock times may leave the personal card."""
    if payload.get("not_found") or payload.get("kind") in ("error", "unconfigured"):
        return None
    days = payload.get("days") if payload.get("kind") == "week" else [payload.get("info") or payload]
    card = discord.Embed(title=tr(lang, "📅 上課時間", "📅 Lesson times"), color=0x16877A)
    for day in (days or [])[:7]:
        date_label = str(day.get("date") or "")
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date_label):
            date_label = ""
        n = day.get("cycle_day")
        if not date_label and type(n) is int and 1 <= n <= 14:
            date_label = f"Day {n}"
        if not date_label:
            continue
        periods = []
        provisional = day.get("is_compressed") and not day.get("compressed_times_set")
        for lesson in day.get("lessons") or []:
            p = str(lesson.get("period", ""))
            if not re.fullmatch("[0-9]{1,2}", p):
                continue
            t = str(lesson.get("time") or "")
            if not re.fullmatch(r"[0-9]{1,2}:[0-9]{2}(?:[-–][0-9]{1,2}:[0-9]{2})?", t):
                t = ""
            if provisional:
                t = tr(lang, "時間待確認", "Time pending")
            periods.append(f"P{p} {t}".strip())
        if periods:
            card.add_field(name=date_label, value=" · ".join(periods[:25]), inline=False)
    return card if card.fields else None


def build_timetable_embed(payload: dict[str, Any], config: dict[str, Any] | None = None) -> discord.Embed:
    """Render structured schedule payload into a clean, mobile-friendly trilingual Discord Embed card."""
    cfg = config or {}
    lang = normalize_lang(cfg.get("language") or payload.get("language") or "zh-Hant")
    kind = payload.get("kind", "single")
    if kind == "unconfigured":
        return _welcome_card(lang)
    if kind == "error":
        return _calendar_error_card(payload, lang)

    author = _timetable_author(cfg, lang)
    if payload.get("calendar_mode") == "timetable_only" and kind != "cycle":
        card = discord.Embed(
            title=tr(lang, "📅 尚未綁定校曆，暫時無法按日期查課", "📅 Add a calendar to look up dates"),
            description=tr(lang, "用 `/setup` → 📅 校曆設定綁定學校。\n已知循環日？點「🔎 查日期」輸入 `Day 1` 預覽。",
                           "Use `/setup` → 📅 Calendar.\nKnow the cycle day? Enter `Day 1` in 🔎 Lookup to preview."),
            color=0xEAB308,
        )
        date_label = (payload.get("info") or {}).get("date")
        if date_label:
            card.set_footer(text=f"📅 {date_label} · HKT")
        return card
    if kind == "week":
        card = _week_card(payload, cfg, lang, author)
    elif kind == "cycle":
        card = _cycle_card(payload, cfg, lang, author)
    else:
        card = _single_day_card(payload, cfg, lang, author)
    if (cfg.get("student") or {}).get("electives_pending"):
        warning = tr(lang, "⚠️ 選修是預選值，請到 `/setup` → 🎯 確認選修。",
                     "⚠️ Electives are provisional. Use `/setup` → 🎯 Electives.")
        card.description = _clamp(warning + "\n" + (card.description or ""), 4096)
        _enforce_embed_budget(card)
    return card


def static_dm_card(embed: discord.Embed, payload: dict[str, Any], lang: str) -> discord.Embed:
    """DMs have no buttons. Never imply that an incomplete timetable is a day off."""
    info = payload.get("info") or {}
    day = info.get("cycle_label") or f"Day {info.get('cycle_day')}"
    if info.get("is_exam") and info.get("is_holiday"):
        embed.clear_fields()
        embed.description = _conflict_message(lang)
    elif info.get("explicitly_empty"):
        embed.clear_fields()
        embed.description = _empty_slot(info, lang)
    elif info.get("cycle_day") and not info.get("lessons"):
        embed = discord.Embed(
            title=tr(lang, f"📚 {day} 是上課日", f"📚 {day} is a school day"),
            description=tr(lang, "尚未匯入這天的課表，請到 `/setup` → 更新課表補齊，或向班別管理員查詢。",
                           "This day's lessons are missing. Use `/setup` → Update TT or ask your class manager."),
            color=0xEAB308,
        )
    elif payload.get("calendar_mode") == "timetable_only":
        embed.description = tr(lang, "請先用 `/setup` 綁定校曆，才能接收每晚提醒。",
                              "Add a calendar in `/setup` to receive nightly reminders.")
    elif info.get("is_exam"):
        embed.clear_fields()
        embed.description = tr(lang, "考試日請按學校考試時間表應考。", "Follow your school’s exam timetable.")
    elif not info.get("lessons") and payload.get("kind") == "single":
        embed.clear_fields()
        embed.description = tr(lang, "暫無可顯示的課節，請用 `/timetable` 查看校曆。",
                              "No lessons to display. Check your calendar with `/timetable`.")
    date = info.get("date")
    embed.set_footer(text=(f"📅 {date} · " if date else "") +
                     tr(lang, "輸入 /timetable 切換日期", "Use /timetable to change dates"))
    return _enforce_embed_budget(embed)


def reminder_status(user: Mapping[str, Any] | None, lang: str) -> str:
    if user and user.get("dm_delivery_paused"):
        return tr(lang, "私訊無法送達，已暫停。請檢查 Discord 私訊權限，再開啟並試發。",
                  "Paused after DM delivery failed. Check Discord permissions, re-enable and send a test DM.")
    if not user or not user.get("dm_push_enabled"):
        return tr(lang, "未開啟", "Off")
    time = user.get("dm_push_time") or "21:00"
    if not user.get("school_key"):
        return tr(lang, f"待綁定校曆（{time} HKT）", f"Waiting for calendar ({time} HKT)")
    return tr(lang, f"已開啟（上課前一晚 {time} HKT）", f"On ({time} HKT before school days)")


def _welcome_card(lang: str) -> discord.Embed:
    embed = discord.Embed(
        title=tr(lang, "📅 歡迎使用香港中小學課表機器人！", "📅 Welcome to HK Primary & Secondary Timetable Bot!"),
        description=tr(
            lang,
            "你還沒有設定個人課表哦！全程只需用手機 **20 秒**就能搞定：\n"
            "1. 輸入 **`/setup`** 綁定學校校曆（支援小學固定週、離線循環周、單雙周或官網 `.ics`）\n"
            "2. 上傳課表 PDF、貼入同班 10 秒分享碼，或用免費 AI Prompt 轉 JSON 匯入\n"
            "3. 隨時敲 **`/timetable`** 查看下一個上課天、壓縮時間表和跑班課室！",
            "You haven't set up your timetable yet — it only takes **20 seconds** on mobile:\n"
            "1. Run **`/setup`** to pick your calendar (Weekly Mon–Fri for Primary, Cycle Day, Odd/Even, or `.ics`)\n"
            "2. Upload a timetable PDF, redeem a classmate share code, or paste AI-converted JSON\n"
            "3. Run **`/timetable`** anytime for live period countdowns, compressed schedules & room alerts!",
        ),
        color=0x5865F2,
    )
    embed.set_footer(
        text=tr(
            lang,
            "💡 點下方按鈕可直接載入虛構示例體驗，或開啟設定精靈",
            "💡 Tap a button below to open Setup or try a sample timetable",
        )
    )
    return embed


def _calendar_error_card(payload: dict[str, Any], lang: str) -> discord.Embed:
    embed = discord.Embed(
        title=tr(lang, "📅 校曆查詢提示", "📅 Calendar Lookup Notice"),
        description=_clamp(payload.get("message", tr(lang, "未能識別該日期。", "Date could not be recognized.")), 3500),
        color=0xF5A623,
    )
    raw_synced = str(payload.get("synced_at_local") or "").strip()
    synced_lbl = tr(lang, "未知", "Unknown") if raw_synced in ("", "未知", "Unknown") else (
        to_zh_hans(raw_synced) if lang == "zh-Hans" else raw_synced
    )
    embed.set_footer(
        text=_clamp(
            tr(
                lang,
                f"🌐 同步於 {synced_lbl}",
                f"🌐 Synced {synced_lbl}",
            ),
            512,
        )
    )
    return embed


def _timetable_author(cfg: dict[str, Any], lang: str) -> str:
    school_cfg = cfg.get("school") or {}
    student_cfg = cfg.get("student") or {}
    short_school = school_cfg.get("short_name") or school_cfg.get("name") or "School"
    class_name = student_cfg.get("class_name", "")
    homeroom = student_cfg.get("homeroom", "")
    if lang == "en":
        cls_part = f" {class_name}" if class_name else ""
        room_part = f" · Room {homeroom}" if homeroom else ""
        author_line = _clamp(f"📅 {short_school}{cls_part} Timetable{room_part}", 256)
    else:
        cls_part = f" {class_name} 班" if class_name else ""
        room_part = f" · 班房 {homeroom}" if homeroom else ""
        author_line = _clamp(tr(lang, f"📅 {short_school}{cls_part}即時校曆{room_part}", ""), 256)
    return author_line


def _week_card(
    payload: dict[str, Any], cfg: dict[str, Any], lang: str, author_line: str,
) -> discord.Embed:
    student_cfg = cfg.get("student") or {}
    subjects_cfg = cfg.get("subjects") or {}
    class_name = student_cfg.get("class_name", "")
    homeroom = student_cfg.get("homeroom", "")
    electives_str = student_cfg.get("electives_summary", "")
    days_list: list[dict[str, Any]] = payload.get("days") or []
    start_s = str(payload.get("start_date", ""))[5:]
    end_s = str(payload.get("end_date", ""))[5:]
    if lang == "en":
        room_suffix = f" · Room `{homeroom}`" if homeroom else ""
        desc = f"{class_name or 'Personal'} Timetable" + (
            f" (Electives: `{electives_str}`{room_suffix})" if electives_str else ""
        )
    else:
        room_suffix = f" · 班房 `{homeroom}`" if homeroom else ""
        desc = tr(
            lang,
            f"{class_name or '個人'}課表" + (f"（選修：`{electives_str}`{room_suffix}）" if electives_str else ""),
            "",
        )
    embed = discord.Embed(
        title=_clamp(
            tr(lang, f"📆 未來 7 天即時校曆速覽（{start_s} ~ {end_s}）", f"📆 Next 7 Days Overview ({start_s} – {end_s})"),
            256,
        ),
        description=_clamp(desc, 1024),
        color=0x7C8CFF,
    )
    embed.set_author(name=author_line)

    today_iso = str(payload.get("today_iso") or "")
    for idx, info in enumerate(days_list[:10]):
        is_today = (info["date"] == today_iso) if today_iso else (idx == 0)
        _add_week_day(embed, info, subjects_cfg, lang, is_today)

    start_iso = str(payload.get("start_date") or "")
    week_cursor = f"📆 {start_iso} · " if start_iso else ""
    embed.set_footer(
        text=_clamp(
            tr(
                lang,
                f"{week_cursor}🌐 {payload.get('synced_at_local', '未知')} · 下方拉表可隨時切換",
                f"{week_cursor}🌐 {payload.get('synced_at_local', 'Unknown')} · Use menu below to switch",
            ),
            512,
        )
    )
    return _enforce_embed_budget(embed)


def _empty_slot(info: dict[str, Any], lang: str) -> str:
    if info.get("explicitly_empty"):
        return tr(lang, "📄 已設為空課，當天沒有排課。", "📄 Marked as empty. No lessons scheduled.")
    return tr(lang, "📄 當天是上課日，尚缺課表。請到 `/setup` 更新課表或聯絡班別管理員。",
              "📄 School day. Lessons are missing. Use `/setup` to update your timetable or ask your class manager.")


def _conflict_message(lang: str) -> str:
    return tr(lang, "⚠️ 考試與假期重疊，請核對學校通告和考試時間表。",
              "⚠️ Exam and holiday overlap. Check the school notice and exam timetable.")


def _add_week_day(
    embed: discord.Embed, info: dict[str, Any], subjects_cfg: dict[str, Any], lang: str, is_today: bool,
) -> None:
    short_d = info["date"][5:]
    wd = info["weekday"]
    today_mark = tr(lang, " · 今天", " · Today") if is_today else ""

    if info["is_exam"] and info["is_holiday"]:
        _add_clamped_field(embed, name=f"⚠️ {short_d} ({wd}{today_mark})",
                           value=_conflict_message(lang), inline=False)
        return
    if info["cycle_day"]:
        has_pe = any(is_pe_subject(x["subject"]) for x in info["lessons"])
        icon = "👕" if has_pe else "📘"
        slot_label = info.get("cycle_label") or f"Day {info['cycle_day']}"
        tags = [slot_label]
        if info.get("calibration_applied"):
            tags.append(tr(lang, "🌀校準", "🌀Calibrated"))
        if info["is_compressed"]:
            tags.append(tr(lang, "⏱️壓縮", "⏱️Compressed"))
        if has_pe:
            tags.append(tr(lang, "體育課", "PE"))
        tag_txt = " · ".join(tags)
    elif info["is_exam"]:
        icon, tag_txt = "📝", tr(lang, "考試日", "Exam")
    elif info["is_holiday"]:
        icon, tag_txt = "🛏️", tr(lang, "假期", "Holiday")
    elif info["events"] and not info["is_weekend"]:
        icon, tag_txt = "🎉", tr(lang, "校園活動", "School Event")
    elif info["is_weekend"]:
        icon, tag_txt = "🟢", (tr(lang, "週末活動", "Weekend Event") if info["events"] else tr(lang, "週末", "Weekend"))
    else:
        icon, tag_txt = "📌", tr(lang, "常規日", "Regular")

    val_lines: list[str] = [f"📌 {_clamp(ev, 160)}" for ev in info["events"][:2]]
    if info["lessons"]:
        val_lines.append(f"📚 {compact_lesson_chain(info['lessons'], subjects_cfg, lang=lang)}")
    elif info["cycle_day"]:
        val_lines.append(_empty_slot(info, lang))
    elif not val_lines:
        if info["is_exam"]:
            val_lines.append(tr(lang, "請按考試時間表應考。", "Follow your exam timetable."))
        else:
            val_lines.append(tr(lang, "🛏️ 休息日", "🛏️ Rest Day"))

    hdr = f"{icon} {short_d} ({wd}{today_mark}) | {tag_txt}" if lang == "en" else f"{icon} {short_d}（{wd}{today_mark}）｜ {tag_txt}"
    _add_clamped_field(embed, name=hdr, value="\n".join(val_lines), inline=False)


def _cycle_card(
    payload: dict[str, Any], cfg: dict[str, Any], lang: str, author_line: str,
) -> discord.Embed:
    student_cfg = cfg.get("student") or {}
    bell_cfg = cfg.get("bell_schedule") or {}
    class_name = student_cfg.get("class_name", "")
    electives_str = student_cfg.get("electives_summary", "")
    day_num = int(payload["cycle_day"])
    slot_label = payload.get("cycle_label") or f"Day {day_num}"
    lessons = payload.get("lessons") or []
    has_pe = any(is_pe_subject(x["subject"]) for x in lessons)
    reg = bell_cfg.get("regular") or {}
    split_p = _safe_int(reg.get("afternoon_start_period"), 6)
    cls_disp = class_name or tr(lang, "個人", "Personal")
    embed = discord.Embed(
        title=_clamp(
            tr(lang, f"📚 {slot_label} 完整課表", f"📚 {slot_label} Full Timetable") + (" 👕" if has_pe else ""),
            256,
        ),
        description=(
            _clamp(
                tr(lang, f"{cls_disp} 選修組合：`{electives_str}`", f"{cls_disp} Electives: `{electives_str}`"),
                1024,
            )
            if electives_str
            else None
        ),
        color=0xF5A623 if has_pe else 0x5865F2,
    )
    embed.set_author(name=author_line)
    morning = [_format_lesson_row(x, cfg, lang=lang) for x in lessons if x["period"] < split_p]
    afternoon = [_format_lesson_row(x, cfg, lang=lang) for x in lessons if x["period"] >= split_p]
    if morning:
        _add_chunked_field(
            embed,
            name=_localize_bell_label(reg.get("morning_label", ""), "☀️ 上午課表", "☀️ Morning Lessons", lang),
            lines=morning,
        )
    if afternoon:
        _add_chunked_field(
            embed,
            name=_localize_bell_label(reg.get("afternoon_label", ""), "🌤️ 下午課表", "🌤️ Afternoon Lessons", lang),
            lines=afternoon,
        )
    if not morning and not afternoon:
        _add_clamped_field(
            embed,
            name=tr(lang, "🗓️ 課表內容", "🗓️ Lessons"),
            value=tr(lang, "📄 這一天暫無排課。", "📄 No lessons scheduled for this day yet."),
            inline=False,
        )
    if payload.get("tip"):
        tip_s = to_zh_hans(str(payload["tip"])) if lang == "zh-Hans" else str(payload["tip"])
        _add_clamped_field(embed, name=tr(lang, "💡 課表小提醒", "💡 Reminders"), value=tip_s, inline=False)
    embed.set_footer(
        text=_clamp(
            tr(
                lang,
                f"🏷️ {slot_label} · 🌐 {payload.get('synced_at_local', '未知')} · 下方拉表可隨時切換",
                f"🏷️ {slot_label} · 🌐 {payload.get('synced_at_local', 'Unknown')} · Use menu below to switch",
            ),
            512,
        )
    )
    return _enforce_embed_budget(embed)


def _single_day_card(
    payload: dict[str, Any], cfg: dict[str, Any], lang: str, author_line: str,
) -> discord.Embed:
    info = payload["info"]
    short_d = info["date"][5:]
    wd = info["weekday"]
    prefix = payload.get("heading_prefix", tr(lang, "📅 校曆", "📅 Calendar"))
    lessons = info.get("lessons") or []
    has_pe = any(is_pe_subject(x["subject"]) for x in lessons)
    slot_label = info.get("cycle_label") or (f"Day {info['cycle_day']}" if info["cycle_day"] else "")
    status_pill, color = _day_status(info, slot_label, has_pe, lang)
    needs_calibration = _needs_calibration(cfg)
    desc_parts = _sync_messages(payload.get("sync_banner"), lang)
    desc_parts.extend(_day_badges(payload, prefix, slot_label, lang))
    live_status = payload.get("live_status")
    if isinstance(live_status, dict) and live_status.get("banner"):
        desc_parts.append(str(live_status["banner"]))
    desc_parts.extend(_calendar_notices(payload, cfg, needs_calibration, lang))

    raw_desc = "\n".join(desc_parts) if desc_parts else None
    title_str = (
        f"{prefix} · {short_d} ({wd}) | {status_pill}"
        if lang == "en"
        else f"{prefix} · {short_d}（{wd}）｜ {status_pill}"
    )
    embed = discord.Embed(
        title=_clamp(title_str, 256),
        description=_clamp(raw_desc, 3500) if raw_desc else None,
        color=color,
    )
    embed.set_author(name=author_line)

    if lessons:
        _add_day_lessons(embed, info, cfg, live_status, lang)
    else:
        _add_empty_day(embed, info, cfg, needs_calibration, lang)

    if info.get("tip"):
        tip_s = to_zh_hans(str(info["tip"])) if lang == "zh-Hans" else str(info["tip"])
        _add_clamped_field(embed, name=tr(lang, "💡 課表小提醒", "💡 Reminders"), value=tip_s, inline=False)

    embed.set_footer(
        text=_clamp(
            tr(
                lang,
                f"📅 {info['date']} · 🌐 {info.get('synced_at_local', '未知')} · 下方拉表可隨時切換",
                f"📅 {info['date']} · 🌐 {info.get('synced_at_local', 'Unknown')} · Use menu below to switch",
            ),
            512,
        )
    )
    return _enforce_embed_budget(embed)


def _day_status(
    info: dict[str, Any], slot_label: str, has_pe: bool, lang: str,
) -> tuple[str, int]:
    if info["is_exam"] and info["is_holiday"]:
        return tr(lang, "⚠️ 校曆日期衝突", "⚠️ Calendar conflict"), 0xD97706
    if info["cycle_day"]:
        status_pill = f"{slot_label}{' 👕' if has_pe else ''}"
    elif info["is_exam"]:
        status_pill = tr(lang, "📝 考試日", "📝 Exam Day")
    elif info["is_holiday"]:
        status_pill = tr(lang, "🛏️ 假期", "🛏️ Holiday")
    elif info["events"] and not info["is_weekend"]:
        status_pill = tr(lang, "🎉 校園活動", "🎉 School Event")
    elif info["is_weekend"]:
        status_pill = tr(lang, "🟢 週末", "🟢 Weekend")
    else:
        status_pill = tr(lang, "常規日", "Regular")

    if info["is_exam"]:
        color = 0x7C8CFF
    elif info["is_holiday"] or (info["is_weekend"] and not info["cycle_day"]):
        color = 0x6BCB77
    elif has_pe or info["is_compressed"]:
        color = 0xF5A623
    else:
        color = 0x5865F2
    return status_pill, color


def _sync_messages(sync_banner: dict[str, Any] | None, lang: str) -> list[str]:
    desc_parts: list[str] = []
    if sync_banner:
        b_mode = sync_banner.get("calendar_mode")
        has_live_ics = bool(
            b_mode != "snapshot"
            and (
                sync_banner.get("has_live_ics")
                or b_mode in (None, "ics", "hybrid")
                or sync_banner.get("cycle_days_count")
            )
        )
        if b_mode == "snapshot":
            desc_parts.append(tr(lang, "🏫 **當前使用校級不可變校曆快照**（免重複解析官網）", "🏫 **Using Shared School Calendar Snapshot**"))
        elif has_live_ics:
            if sync_banner.get("live_ok") and not sync_banner.get("last_error"):
                if b_mode in ("weekly", "offline", "odd_even") and not sync_banner.get("cycle_days_count"):
                    desc_parts.append(
                        tr(
                            lang,
                            f"✅ **已即時同步官網活動 `.ics`**（活動／假期 `{sync_banner['event_ranges_count']}` 條）",
                            f"✅ **Synced live events `.ics`** (`{sync_banner['event_ranges_count']}` holidays/events)",
                        )
                    )
                else:
                    desc_parts.append(
                        tr(
                            lang,
                            f"✅ **已即時同步官網校曆**（循環日 `{sync_banner['cycle_days_count']}` 天 · 活動 `{sync_banner['event_ranges_count']}` 條）",
                            f"✅ **Synced live `.ics` calendar** (`{sync_banner['cycle_days_count']}` cycle days · `{sync_banner['event_ranges_count']}` events)",
                        )
                    )
            else:
                desc_parts.append(
                    tr(
                        lang,
                        f"⚠️ 同步提示：`{_clamp(sync_banner.get('last_error') or '使用本地快取', 200)}`",
                        f"⚠️ Sync notice: `{_clamp(sync_banner.get('last_error') or 'Using local cache', 200)}`",
                    )
                )
        elif b_mode == "weekly":
            desc_parts.append(tr(lang, "🗓️ **當前使用固定星期一至五課表（小學／固定週制）**", "🗓️ **Using Fixed Weekly Timetable (Mon–Fri)**"))
        elif b_mode == "offline":
            desc_parts.append(tr(lang, "📆 **當前使用離線循環周推算引擎**（無需依賴學校官網 `.ics`）", "📆 **Using Offline Cycle Engine** (no school `.ics` needed)"))
        elif b_mode == "odd_even":
            desc_parts.append(tr(lang, "🗓️ **當前使用固定單雙周引擎**（Week A / Week B · 假期不順延）", "🗓️ **Using Odd/Even Week Engine** (Week A / B · fixed weekdays)"))
    return desc_parts


def _day_badges(
    payload: dict[str, Any], prefix: str, slot_label: str, lang: str,
) -> list[str]:
    desc_parts: list[str] = []
    info = payload["info"]
    rel_label = payload.get("relative_label", "")
    meta_badges: list[str] = []
    cls_sync = payload.get("class_sync") if isinstance(payload.get("class_sync"), dict) else None
    if rel_label and rel_label not in prefix:
        meta_badges.append(f"🕒 **{rel_label}**")
    if info["cycle_day"]:
        meta_badges.append(f"🏷️ `{slot_label}`")
    if cls_sync:
        meta_badges.append(f"🏫 `v{cls_sync['version']}`")
    if info.get("calibration_applied"):
        if cls_sync and cls_sync.get("calibration_from_class"):
            meta_badges.append(tr(lang, "🌀 **已套用班別統一校準**", "🌀 **Class-Wide Calibration**"))
        else:
            meta_badges.append(tr(lang, "🌀 **已套用颱風/手動校準**", "🌀 **Typhoon / Manual Calibration**"))
    if info["is_compressed"]:
        meta_badges.append(tr(lang, "⏱️ **壓縮時間表**", "⏱️ **Compressed Timetable**"))
    if info["is_exam"] and not info["is_holiday"]:
        meta_badges.append(tr(lang, "📝 **考試日程**", "📝 **Exam Schedule**"))
    if info["is_holiday"] and not info["is_exam"]:
        meta_badges.append(tr(lang, "🛏️ **假期**", "🛏️ **Holiday**"))
    if meta_badges:
        desc_parts.append((" | " if lang == "en" else " ｜ ").join(meta_badges))
    if cls_sync and cls_sync.get("last_change_note"):
        raw_note = str(cls_sync["last_change_note"]).strip()
        is_default_v1 = int(cls_sync.get("version") or 1) == 1 and raw_note in (
            "初始班別課表已發布",
            "初始班别课表已发布",
            "Initial class timetable published",
        )
        note_fresh = True
        raw_upd = str(cls_sync.get("updated_at") or "").strip()
        if raw_upd:
            try:
                upd_dt = datetime.fromisoformat(raw_upd.replace("Z", "+00:00"))
                if upd_dt.tzinfo is None:
                    upd_dt = upd_dt.replace(tzinfo=timezone.utc)
                if (datetime.now(timezone.utc) - upd_dt).days > 7:
                    note_fresh = False
            except ValueError:
                pass
        if note_fresh and not is_default_v1:
            note_loc = _localize_class_note(raw_note, lang)
            desc_parts.append(
                tr(
                    lang,
                    f"> 📢 **班別同步更新 (v{cls_sync['version']})**：{_clamp(note_loc, 160)}",
                    f"> 📢 **Class Sync Update (v{cls_sync['version']})**: {_clamp(note_loc, 160)}",
                )
            )
    return desc_parts


def _needs_calibration(cfg: dict[str, Any]) -> bool:
    school_cfg = cfg.get("school") or {}
    off_cfg = cfg.get("offline_config") or school_cfg.get("offline_config") or {}
    cal_mode_cfg = school_cfg.get("calendar_mode", "")
    return bool(
        school_cfg.get("school_key")
        and cal_mode_cfg in ("offline", "odd_even")
        and not off_cfg.get("anchor_date")
        and not cfg.get("calibration")
    )


def _calendar_notices(
    payload: dict[str, Any], cfg: dict[str, Any], needs_calibration: bool, lang: str,
) -> list[str]:
    desc_parts: list[str] = []
    info = payload["info"]
    bell_cfg = cfg.get("bell_schedule") or {}
    if payload.get("not_found"):
        if needs_calibration:
            desc_parts.append(
                tr(
                    lang,
                    "🌀 **尚未校準基準循環日！** 你已綁定循環周／單雙周校曆，只需點下方 **「🌀 校準」** 設定一次今天是 `Day X`（或 `Week A/B`），即可自動推算全年課表！",
                    "🌀 **Calibration needed!** Tap **`🌀 Calibrate`** below once to set today's `Day X` (or `Week A/B`) and unlock automatic cycle calculation!",
                )
            )
        else:
            desc_parts.append(
                tr(
                    lang,
                    "🌴 未來 60 天內暫無常規循環上課日（或尚未設定學校校曆，可輸入 `/setup` 設定）。",
                    "🌴 No regular school days found in the next 60 days (or calendar not set yet — run `/setup`).",
                )
            )

    if info["events"]:
        desc_parts.append("\n".join(f"> 📌 **{_clamp(ev, 200)}**" for ev in info["events"][:8]))

    if info.get("compressed_end_pending"):
        desc_parts.append(tr(
            lang, "⏱️ *壓縮課表缺少末節鐘點，放學時間待確認。暫按常規放學時間切換日期。*",
            "⏱️ *The final compressed bell is missing. Using regular dismissal for day navigation.*",
        ))
    elif info["is_compressed"]:
        cmp_note = (bell_cfg.get("compressed") or {}).get("summary_note")
        if not cmp_note and info.get("compressed_times_set"):
            cmp_note = tr(lang, "已套用壓縮鐘點。", "Compressed timetable in effect.")
        if cmp_note:
            note_loc = to_zh_hans(cmp_note) if lang == "zh-Hans" else (cmp_note if lang == "zh-Hant" else "Compressed timetable in effect.")
            desc_parts.append(f"⏱️ *{_clamp(note_loc, 300)}*")
        else:
            desc_parts.append(
                tr(
                    lang,
                    "⏱️ *當日為壓縮時間表（下方暫按常規鐘點顯示；可在 `/setup` → `📄 更新課表` → `⏱️ 編輯鐘點` 填入貴校壓縮時間）*",
                    "⏱️ *Compressed schedule (showing regular bell times — set compressed times under `/setup` → Bell Schedule)*",
                )
            )

    intervening = payload.get("intervening_events") or []
    if intervening:
        iv_lines = [
            f"> 🔔 `{item['short_date']} ({item['weekday']})` {_clamp(' / '.join(item['events']), 200)}"
            if lang == "en"
            else f"> 🔔 `{item['short_date']}（{item['weekday']}）` {_clamp(' / '.join(item['events']), 200)}"
            for item in intervening[:8]
        ]
        desc_parts.append(
            tr(lang, "**期間特別校曆日程（非循環課表日）：**\n", "**Upcoming Special Dates:**\n") + "\n".join(iv_lines)
        )
    return desc_parts


def _add_day_lessons(
    embed: discord.Embed, info: dict[str, Any], cfg: dict[str, Any],
    live_status: dict[str, Any] | None, lang: str,
) -> None:
    lessons = info["lessons"]
    bell_cfg = cfg.get("bell_schedule") or {}
    if info["is_compressed"] and (bell_cfg.get("compressed") or {}).get("sections"):
        covered_periods: set[int] = set()
        for idx_s, sec in enumerate(bell_cfg["compressed"]["sections"], start=1):
            if not isinstance(sec, dict):
                continue
            p_set = {
                p_val for p_val in (_safe_int(x, -1) for x in (sec.get("periods") or []))
                if p_val > 0
            }
            covered_periods.update(p_set)
            rows = [_format_lesson_row(x, cfg, live_status=live_status, lang=lang) for x in lessons if x["period"] in p_set]
            if rows:
                sec_lbl = _localize_bell_label(sec.get("label", ""), sec.get("label", ""), f"⏱️ Session {idx_s}", lang)
                if info.get("compressed_end_pending"):
                    sec_lbl = tr(lang, f"⏱️ 壓縮課表 · 第 {idx_s} 段", f"⏱️ Compressed session {idx_s}")
                _add_chunked_field(embed, name=sec_lbl, lines=rows)
        extra_rows = [
            _format_lesson_row(x, cfg, live_status=live_status, lang=lang)
            for x in lessons
            if x["period"] not in covered_periods
        ]
        if extra_rows:
            _add_chunked_field(
                embed,
                name=tr(lang, "📌 其他節次", "📌 Other Periods"),
                lines=extra_rows,
            )
    else:
        reg = bell_cfg.get("regular") or {}
        split_p = _safe_int(reg.get("afternoon_start_period"), 6)
        morning = [_format_lesson_row(x, cfg, live_status=live_status, lang=lang) for x in lessons if x["period"] < split_p]
        afternoon = [_format_lesson_row(x, cfg, live_status=live_status, lang=lang) for x in lessons if x["period"] >= split_p]
        fallback_suffix = (tr(lang, "（暫按常規鐘點）", " (Regular times)")
                           if info["is_compressed"] and not info.get("compressed_times_set") else "")
        if morning:
            m_base = _localize_bell_label(reg.get("morning_label", ""), "☀️ 上午課表", "☀️ Morning Lessons", lang)
            _add_chunked_field(embed, name=f"{m_base}{fallback_suffix}", lines=morning)
        if afternoon:
            a_base = _localize_bell_label(reg.get("afternoon_label", ""), "🌤️ 下午課表", "🌤️ Afternoon Lessons", lang)
            _add_chunked_field(embed, name=f"{a_base}{fallback_suffix}", lines=afternoon)


def _add_empty_day(
    embed: discord.Embed, info: dict[str, Any], cfg: dict[str, Any], needs_calibration: bool, lang: str,
) -> None:
    if info["is_exam"] and info["is_holiday"]:
        rest_msg = _conflict_message(lang)
    elif info["is_holiday"]:
        rest_msg = tr(lang, "🛏️ 當天是假期，無需按課表上課。", "🛏️ It's a holiday — no classes scheduled.")
    elif info["is_exam"]:
        rest_msg = tr(lang, "📝 當天是考試日程，請按考卷時間表應考。", "📝 Exam day — please follow your exam timetable.")
    elif info["cycle_day"] and (cfg.get("cycle_days") or info.get("explicitly_empty")):
        rest_msg = _empty_slot(info, lang)
    elif info["is_weekend"] and info["events"]:
        rest_msg = tr(
            lang,
            "🟢 當天是週末無常規課表（上方為公開校曆活動記錄，請依學校通告為準）。",
            "🟢 Weekend — no regular classes (see school event notes above).",
        )
    elif info["events"]:
        rest_msg = tr(
            lang,
            "🎒 當天是校園特別活動日，無常規課表，請留意班主任通知。",
            "🎒 Special school event day — no regular classes. Check teacher notices.",
        )
    elif info["is_weekend"]:
        rest_msg = tr(lang, "🟢 當天是週末，好好休息！", "🟢 Happy weekend — enjoy your rest!")
    elif info["cycle_day"] and not (cfg.get("cycle_days")):
        rest_msg = tr(
            lang,
            "📄 尚未匯入個人課表，請輸入 `/setup` 點「📄 上傳 PDF」或「📋 AI Prompt」匯入！",
            "📄 No timetable imported yet — run `/setup` to upload a PDF or paste AI JSON!",
        )
    else:
        cal_mode = (cfg.get("school") or {}).get("calendar_mode", "offline")
        if needs_calibration:
            rest_msg = tr(
                lang,
                "請點下方 **「🌀 校準」** 設定今天是 Day 幾（或 Week A/B），馬上開始自動推算；也可點 `🔎 查日期` 輸入 `Day 1` 先預覽課表。",
                "Tap **`🌀 Calibrate`** below to set today's Day X (or Week A/B), or tap `🔎 Lookup` and enter `Day 1` to preview.",
            )
        elif cal_mode == "ics":
            rest_msg = tr(
                lang,
                "暫無常規課表，可在下方拉表「🔄 刷新官網校曆」、點 `🔎 查日期` 輸入 `Day 1`，或用 `🌀 校準` 設定基準日。",
                "No regular lessons listed. Refresh `.ics`, tap `🔎 Lookup`, or use `🌀 Calibrate`.",
            )
        else:
            rest_msg = tr(
                lang,
                "暫無常規課表，可點 `🔎 查日期` 查固定課表，或用 `🌀 校準` 設定基準日。",
                "No regular lessons listed. Tap `🔎 Lookup` or `🌀 Calibrate` below.",
            )
    _add_clamped_field(embed, name=tr(lang, "🗓️ 當日安排", "🗓️ Schedule"), value=rest_msg, inline=False)


def build_setup_dashboard_embed(
    user: Mapping[str, Any] | None,
    school: Mapping[str, Any] | None,
    *,
    lang_override: str | None = None,
) -> discord.Embed:
    """Build the private /setup dashboard checklist embed in zh-Hant / zh-Hans / en."""
    lang = normalize_lang((user or {}).get("language") or lang_override)
    has_school = school is not None
    non_empty_days = sum(1 for v in ((user or {}).get("cycle_days") or {}).values() if v)
    has_timetable = bool(
        user
        and (
            non_empty_days > 0
            or any(((user.get("raw_class_template") or {}).get("grid") or {}).values())
        )
    )
    pending = bool(((user or {}).get("raw_class_template") or {}).get("electives_pending"))
    has_electives = bool(
        not pending and has_timetable
        and user
        and (user.get("electives_summary") or not ((user.get("raw_class_template") or {}).get("elective_groups")))
    )
    has_dm = bool(user and user.get("dm_push_enabled"))

    def _bell_summary_part(usr: Mapping[str, Any] | None) -> str:
        bell = (usr or {}).get("bell_schedule") or {}
        reg_p = (bell.get("regular") or {}).get("periods") or {}
        if not isinstance(reg_p, dict) or not reg_p:
            return ""
        items = sorted(
            ((int(k), str(v)) for k, v in reg_p.items() if str(k).isdigit() and "-" in str(v)),
            key=lambda x: x[0],
        )
        if not items:
            return ""
        start_s = items[0][1].split("-", 1)[0].strip()
        end_s = items[-1][1].split("-", 1)[1].strip()
        cmp_p = (bell.get("compressed") or {}).get("periods") or {}
        cmp_tag = tr(lang, " · 含壓縮表", " · +Compressed") if (isinstance(cmp_p, dict) and cmp_p) else ""
        return tr(lang, f" · {len(items)} 節 `{start_s}–{end_s}`{cmp_tag}", f" · {len(items)}p `{start_s}–{end_s}`{cmp_tag}")

    def _school_mode_desc(sch: Mapping[str, Any]) -> str:
        mode = sch.get("calendar_mode")
        if mode == "weekly":
            return tr(lang, "固定星期一至五（小學／固定週）", "Fixed Weekly (Mon–Fri)")
        if mode == "odd_even":
            return tr(lang, "單雙周 (Week A/B)", "Odd/Even (Week A/B)")
        if mode == "snapshot":
            return tr(lang, f"校曆快照 · Day 1–{sch['cycle_length']}", f"Snapshot · Day 1–{sch['cycle_length']}")
        if mode == "offline":
            return tr(lang, f"離線循環周 · Day 1–{sch['cycle_length']}", f"Offline Cycle · Day 1–{sch['cycle_length']}")
        return tr(lang, f"官網 .ics · Day 1–{sch['cycle_length']}", f"Live .ics · Day 1–{sch['cycle_length']}")

    bell_part = _bell_summary_part(user) if has_timetable else ""
    lang_label = LANGUAGE_LABELS.get(lang, "繁體中文")
    sch_name_raw = (school["name"] or school["short_name"]) if has_school else ""
    sch_name_disp = to_zh_hans(sch_name_raw) if lang == "zh-Hans" else sch_name_raw
    lines = [
        f"{'✅' if has_school else '⬜'} **" + tr(lang, "1. 學校校曆", "1. School Calendar") + "**" + (": " if lang == "en" else "：")
        + (
            (f"{_clamp(sch_name_disp, 60)} ({_school_mode_desc(school)})" if lang == "en" else f"{_clamp(sch_name_disp, 60)}（{_school_mode_desc(school)}）")
            if has_school
            else tr(
                lang,
                "支援小學「固定週(一至五)」、中學「離線循環」「單雙周」「官網/.ics」或「校曆庫」",
                "Pick Weekly (Mon–Fri, Primary), Offline Cycle, Odd/Even, Live `.ics`, or Snapshot",
            )
        ),
        f"{'✅' if has_timetable else '⬜'} **" + tr(lang, "2. 班別課表", "2. Class Timetable") + "**" + (": " if lang == "en" else "：")
        + (
            tr(
                lang,
                f"{_clamp(user['class_name'] or '已匯入', 30)}（班房 `{_clamp(user['homeroom'] or '未指定', 20)}` · 共 {non_empty_days} 天{bell_part}）",
                f"{_clamp(user['class_name'] or 'Imported', 30)} (Room `{_clamp(user['homeroom'] or 'N/A', 20)}` · {non_empty_days} days{bell_part})",
            )
            if has_timetable
            else tr(
                lang,
                "點「📄 課表匯入」上傳 PDF 或 JSON",
                "Tap `📄 Timetable` to import PDF or JSON",
            )
        ),
        f"{'✅' if has_electives else '⬜'} **" + tr(lang, "3. 個人選修", "3. Electives") + "**" + (": " if lang == "en" else "：")
        + (
            f"`{_clamp(user['electives_summary'], 80)}`"
            if (not pending and user and user.get("electives_summary"))
            else (
                tr(lang, "無須分組選修", "No elective splits needed")
                if has_electives
                else (
                    tr(lang, "待確認，請點「🎯 確認選修」" if pending else "待點選修分組", "Pending — tap 🎯 Electives" if pending else "Pending selection")
                    if has_timetable
                    else tr(lang, "匯入課表後點選下拉選單", "Available after importing class timetable")
                )
            )
        ),
        f"{'🔔' if has_dm else '🔕'} **" + tr(lang, "4. 每晚私訊推送", "4. Nightly DM Reminder") + "**" + (": " if lang == "en" else "：")
        + reminder_status(user, lang),
        f"🌐 **" + tr(lang, "介面語言", "Language") + "**" + (": " if lang == "en" else "：") + f"`{lang_label}`",
    ]

    if user and user.get("calibration"):
        cal = user["calibration"]
        if not cal.get("anchor_day") and not cal.get("anchor_week"):
            susp = list(cal.get("suspended_dates") or [])
            span_s = format_date_spans(susp) or "—"
            mode_s = (school or {}).get("calendar_mode", "offline")
            shift_note = (
                tr(lang, " · 星期不順延", " · fixed weekdays")
                if mode_s in ("weekly", "odd_even")
                else tr(lang, " · 停課日不計循環", " · excluded from cycle")
            )
            lines.append(
                tr(
                    lang,
                    f"🌀 **颱風/特別停課標記**：`{span_s}`（共 {len(susp)} 天{shift_note}）",
                    f"🌀 **Suspended date(s)**: `{span_s}` ({len(susp)}d{shift_note})",
                )
            )
        else:
            cal_val = f"Week {cal['anchor_week']}" if cal.get("anchor_week") else f"Day {cal.get('anchor_day')}"
            lines.append(
                tr(
                    lang,
                    f"🌀 **颱風/黑雨校準中**：自 `{cal.get('anchor_date')}` 起為 `{cal_val}`",
                    f"🌀 **Calibration active**: `{cal_val}` from `{cal.get('anchor_date')}`",
                )
            )
    if user and user.get("managed_class_id"):
        mc_id = str(user["managed_class_id"])
        mc_ver = int(user.get("synced_class_version") or 0)
        lines.append(
            tr(
                lang,
                f"🏫 **班別同步**：`{mc_id}`（`v{mc_ver}` · 可用 `/class` 管理或退出）",
                f"🏫 **Class Sync**: `{mc_id}` (`v{mc_ver}` · run `/class` to manage or leave)",
            )
        )

    if not has_timetable and not has_school:
        hint_line = tr(
            lang,
            "💡 點下方按鈕開始設定（有同班分享碼可直接點「🔗 輸分享碼」）！",
            "💡 Tap a button below to start (or `🔗 Share Code` if you have a class code)!",
        )
    elif not has_school:
        hint_line = tr(lang, "📅 請先綁定校曆，才能按日期查課及接收每晚提醒。", "📅 Add a calendar to enable date lookup and nightly reminders.")
    elif not has_timetable:
        hint_line = tr(
            lang,
            "💡 點下方按鈕繼續設定（有同班分享碼請點「🔗 分享更多 → 🔗 輸分享碼」）！",
            "💡 Tap a button below to continue (class share codes are under `🔗 More`)!",
        )
    else:
        hint_line = tr(
            lang,
            "💡 點下方分類按鈕即可隨時調整設定或切換繁／簡／英語言！",
            "💡 Tap any category button below to update your setup or switch language!",
        )

    # Keep both links intact on first use and after the profile is configured.
    privacy = tr(lang, "私隱政策", "Privacy policy", "隐私政策")
    terms = tr(lang, "使用條款", "Terms of service", "使用条款")
    privacy_url = policy_url("PRIVACY_POLICY_URL", "PRIVACY.md")
    terms_url = policy_url("TERMS_OF_SERVICE_URL", "TERMS.md")
    links = f"\n\n[{privacy}]({privacy_url}) · [{terms}]({terms_url})"
    embed = discord.Embed(
        title=tr(lang, "📱 香港中小學課表機器人 — 20 秒手機設定精靈", "📱 HK School Timetable Bot — 20s Setup Wizard"),
        description=_clamp(
            tr(lang, "所有設定均只對你自己可見（不會洗版群組）！\n\n", "Private setup panel — only visible to you!\n\n")
            + "\n".join(lines)
            + f"\n\n{hint_line}",
            3500 - len(links),
        ) + links,
        color=0x22C55E if (has_school and has_timetable and not pending) else 0x5865F2,
    )
    embed.set_footer(
        text=tr(
            lang,
            "🔒 僅儲存必要課表設定 · 支援小學／中學 · 繁體／简体／English",
            "🔒 Zero chat logging · HK Primary & Secondary · 繁體 / 简体 / English",
        )
    )
    return _enforce_embed_budget(embed)


def build_class_publish_preview(
    class_name: str | None, school: dict[str, Any] | None, *, lang: str,
) -> discord.Embed:
    """Preview only the identity and scope of a new class before issuing a code."""
    def display(value: str) -> str:
        plain = " ".join(value.split())
        return discord.utils.escape_markdown(discord.utils.escape_mentions(_clamp(plain, 100)))

    embed = discord.Embed(
        title=tr(lang, "🏫 確認發布班別同步", "🏫 Publish Managed Class"),
        description=tr(
            lang,
            "確認後會產生加入碼。同學用碼加入後會同步班別課表，並保留各自的選修和提醒。",
            "Publishing creates a join code. Classmates who join sync the class timetable and keep their own electives and reminders.",
        ),
        color=0x5865F2,
    )
    embed.add_field(
        name=tr(lang, "班別", "Class"),
        value=display(class_name or "") or tr(lang, "未命名班別", "Unnamed class"),
        inline=False,
    )
    if school:
        calendar = display(school.get("name") or school.get("short_name") or "") or tr(lang, "已綁定", "Linked")
    else:
        calendar = tr(lang, "尚未綁定。可先發布課表，綁定校曆後才能按日期查課。",
                      "No calendar yet. You can publish now. Date lookup needs a calendar.")
    embed.add_field(name=tr(lang, "學校校曆", "School calendar"), value=calendar, inline=False)
    return embed


def build_class_admin_embed(
    metrics: dict[str, Any] | None,
    *,
    role: str,
    lang: str = "zh-Hant",
) -> discord.Embed:
    """Build the trilingual B2C2B /class management & sync console embed (zero student PII)."""
    norm = normalize_lang(lang)

    def _cal_summary(cal_obj: dict[str, Any] | None) -> str:
        if not cal_obj:
            return tr(norm, "未設定班別校準", "No class override")
        parts: list[str] = []
        if cal_obj.get("anchor_week") or cal_obj.get("anchor_day"):
            slot = f"Week {cal_obj['anchor_week']}" if cal_obj.get("anchor_week") else f"Day {cal_obj['anchor_day']}"
            date = cal_obj.get("anchor_date")
            parts.append(tr(norm, f"自 `{date}` 起為 `{slot}`", f"`{slot}` from `{date}`"))
        dates = list(cal_obj.get("suspended_dates") or [])
        if dates:
            span = _clamp(format_date_spans(dates), 450)
            parts.append(tr(norm, f"停課 {len(dates)} 天 `{span}`", f"Suspended ({len(dates)} days) `{span}`"))
        return " · ".join(parts) or "—"

    if role == "manager" and metrics is not None:
        cls_name = metrics.get("class_name") or metrics["class_id"]
        sch_name = metrics.get("school_name") or tr(norm, "未綁定學校", "No School Bound")
        note_raw = str(metrics.get("last_change_note") or "").strip()
        note_loc = _localize_class_note(note_raw, norm) if note_raw else "—"
        mode_map = {
            "ics": tr(norm, "官網 .ics", "Live .ics"),
            "hybrid": tr(norm, "混合 .ics", "Hybrid .ics"),
            "offline": tr(norm, "離線循環周", "Offline Cycle"),
            "odd_even": tr(norm, "單雙周 A/B", "Odd/Even A/B"),
            "weekly": tr(norm, "固定星期一至五", "Fixed Mon–Fri"),
            "snapshot": tr(norm, "校曆快照", "Snapshot"),
        }
        mode_txt = mode_map.get(str(metrics.get("calendar_mode")), "—")
        if not metrics.get("school_key") and not metrics.get("school_name"):
            mode_txt = tr(norm, "未綁定校曆，暫時只可按 Day 查課", "No calendar. Look up by Day only")
        students = max(0, int(metrics["active_members"]) - 1)
        embed = discord.Embed(
            title=_clamp(
                tr(norm, f"🏫 B2C2B 班別同步控制台 — {cls_name}", f"🏫 B2C2B Class Sync Console — {cls_name}"),
                256,
            ),
            description=_clamp(
                tr(
                    norm,
                    f"管理者只需維護一份校曆與班別課表，全班輸入加入碼即可同步更新，**並保留各人個人選修科與提醒**！\n\n"
                    f"• 🔑 加入碼：`{metrics['join_code']}`　｜　版本：`v{metrics['version']}`\n"
                    f"• 🏫 學校／模式：**{_clamp(sch_name, 60)}**（{mode_txt}）\n"
                    f"• 🌀 全班統一校準：{_cal_summary(metrics.get('class_calibration'))}\n"
                    f"• 📢 最新變更說明：{_clamp(note_loc, 160)}",
                    f"Maintain one school calendar & class timetable — classmates join once and stay synced while **keeping their own electives and reminders**!\n\n"
                    f"• 🔑 Join Code: `{metrics['join_code']}` | Version: `v{metrics['version']}`\n"
                    f"• 🏫 School / Mode: **{_clamp(sch_name, 60)}** ({mode_txt})\n"
                    f"• 🌀 Class Calibration: {_cal_summary(metrics.get('class_calibration'))}\n"
                    f"• 📢 Latest Update: {_clamp(note_loc, 160)}",
                ),
                3500,
            ),
            color=0x22C55E,
        )
        _add_clamped_field(
            embed,
            name=tr(norm, "📊 B 端部署效益（匿名聚合統計）", "📊 Aggregate Deployment Metrics"),
            value=tr(
                norm,
                f"• 同步同學：**`{students}`** 人（另有管理者本人）\n"
                f"• 已省去重複設定：**`{metrics['avoided_duplicate_setups']}`** 次\n"
                f"• 累計加入／推送：`{metrics['total_joins']}` 次加入 · `{metrics['sync_push_count']}` 次同步推送\n"
                f"• 累計課表查詢：`{metrics['query_count']}` 次",
                f"• Synced students: **`{students}`** (manager excluded)\n"
                f"• Avoided duplicate setups: **`{metrics['avoided_duplicate_setups']}`**\n"
                f"• Total joins / sync pushes: `{metrics['total_joins']}` joins · `{metrics['sync_push_count']}` pushes\n"
                f"• Anonymous timetable queries: `{metrics['query_count']}`",
            ),
            inline=False,
        )
        embed.set_footer(
            text=tr(
                norm,
                "🔒 僅顯示匿名聚合統計，絕不暴露學生名單或個人選修 · MIT 開源核心",
                "🔒 Aggregate stats only — never exposes student identities or electives · MIT Open Source",
            )
        )
        return _enforce_embed_budget(embed)

    if role == "member" and metrics is not None:
        source = ""
        if metrics.get("personal_calibration"):
            source = tr(norm, "（目前以個人校準為準）", " (your personal override takes priority)")
        elif metrics.get("opted_out"):
            source = tr(norm, "（已停用班別校準）", " (class calibration disabled)")
        cls_name = metrics.get("class_name") or metrics["class_id"]
        sch_name = metrics.get("school_name") or tr(norm, "未綁定學校", "No School Bound")
        note_raw = str(metrics.get("last_change_note") or "").strip()
        note_loc = _localize_class_note(note_raw, norm) if note_raw else "—"
        embed = discord.Embed(
            title=_clamp(
                tr(norm, f"🏫 已連結班別同步 — {cls_name}", f"🏫 Synced Class — {cls_name}"),
                256,
            ),
            description=_clamp(
                tr(
                    norm,
                    f"你的課表會隨班別管理者發布的更新自動同步，同時**完全保留你自己的選修科、自訂提醒與語言偏好**！\n\n"
                    f"• 班別編號（不能用於加入）：`{metrics['class_id']}`　｜　版本：`v{metrics['version']}`\n"
                    f"• 🏫 學校：**{_clamp(sch_name, 60)}**\n"
                    f"• 🌀 全班校準：{_cal_summary(metrics.get('class_calibration'))}{source}\n"
                    f"• 📢 最新變更：{_clamp(note_loc, 160)}",
                    f"Your core timetable stays synced automatically with your class manager while **preserving your own electives, reminders, and language**!\n\n"
                    f"• Class ID (not a join code): `{metrics['class_id']}` | Version: `v{metrics['version']}`\n"
                    f"• 🏫 School: **{_clamp(sch_name, 60)}**\n"
                    f"• 🌀 Class Calibration: {_cal_summary(metrics.get('class_calibration'))}{source}\n"
                    f"• 📢 Latest Update: {_clamp(note_loc, 160)}",
                ),
                3500,
            ),
            color=0x5865F2,
        )
        embed.set_footer(
            text=tr(
                norm,
                "💡 退出同步後仍會完整保留你的個人課表 · 零個人私隱外洩",
                "💡 Leaving sync keeps your full personal timetable intact · Privacy-first",
            )
        )
        return _enforce_embed_budget(embed)

    embed = discord.Embed(
        title=tr(norm, "🏫 B2C2B 班別同步控制台", "🏫 B2C2B Class Sync Console"),
        description=tr(
            norm,
            "「**一次設定、全班同步**」——把重複設定和群組人手提醒交給平台統一處理：\n\n"
            "1️⃣ **管理者** 用 `/setup` 設好課表和校曆，點「🚀 發布託管班別」，核對後點「確認發布」取得 `CLS-XXXXXX` 加入碼。\n"
            "2️⃣ **同學加入**：輸入 `CLS-XXXXXX` 即可自動跟隨最新課表，並**保留各自的選修科與提醒**。\n"
            "3️⃣ **學校自建部署**：支援匯出／匯入零個人資料的 `b2c2b_class_pack_v1` 部署包，搭配 MIT 開源核心自由審查。",
            "**Set up once, sync the whole class** — remove duplicate setup and manual group reminders:\n\n"
            "1️⃣ **Managers** set up a timetable and calendar in `/setup`. Tap **🚀 Publish Class**, review the details and tap **Publish** to get a `CLS-XXXXXX` join code.\n"
            "2️⃣ **Students**: Enter `CLS-XXXXXX` to stay synced automatically while **keeping personal electives and reminders**.\n"
            "3️⃣ **Self-Hosted Schools**: Export/import zero-PII `b2c2b_class_pack_v1` bundles on the MIT-licensed open core.",
        ),
        color=0x5865F2,
    )
    embed.set_footer(
        text=tr(
            norm,
            "🔒 僅儲存必要聚合統計，管理者永遠看不到學生名單或個人選修",
            "🔒 Aggregate stats only — managers never see student lists or electives",
        )
    )
    return _enforce_embed_budget(embed)
