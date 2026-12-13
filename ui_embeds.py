#!/usr/bin/env python3
"""
ui_embeds.py
Mobile-friendly Discord Embed builders for HK Cycle Timetable Bot:
- Single-day, 7-day overview, cycle-day, error, and unconfigured timetable cards.
- /setup dashboard checklist embed.
- Strict Discord Embed length bounds protection (title <= 256, description <= 3500,
  field name <= 256, field value <= 1024, total safely <= 6000).
"""

from __future__ import annotations

from typing import Any

import discord

from hk_holidays import is_pe_subject, lookup_subject_meta
from schedule_engine import compact_lesson_chain


def _clamp(text: str, limit: int) -> str:
    """Safely truncate *text* to *limit* characters so Discord never rejects oversized Embeds."""
    s = str(text or "")
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def _add_clamped_field(embed: discord.Embed, *, name: str, value: str, inline: bool = False) -> None:
    safe_name = _clamp(name, 256) or "—"
    safe_val = _clamp(value, 1024) or "—"
    embed.add_field(name=safe_name, value=safe_val, inline=inline)


def _format_lesson_row(
    lesson: dict[str, Any],
    config: dict[str, Any],
    *,
    live_status: dict[str, Any] | None = None,
) -> str:
    subjects_cfg = config.get("subjects") or {}
    homeroom = (config.get("student") or {}).get("homeroom", "")
    subj = lesson["subject"]
    meta = lookup_subject_meta(subj, subjects_cfg)
    zh = meta.get("name", subj)
    emoji = meta.get("emoji", "📘")
    zh_part = f" {zh}" if zh and zh != subj else ""
    room = lesson.get("room", "")
    teacher = lesson.get("teacher", "")
    room_badge = f"**`📍{room}`**" if room and room != homeroom else (f"`{room}`" if room else "")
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
    return f"{live_prefix}`{p_badge}` {emoji} **{subj}**{zh_part}{room_part}{teacher_part}"


def build_timetable_embed(payload: dict[str, Any], config: dict[str, Any] | None = None) -> discord.Embed:
    """Render structured schedule payload into a clean, mobile-friendly Discord Embed card."""
    kind = payload.get("kind", "single")
    if kind == "unconfigured":
        embed = discord.Embed(
            title="📅 歡迎使用香港中學循環周課表機器人！",
            description=(
                "你還沒有設定個人課表哦！全程只需用手機 **20 秒**就能搞定：\n"
                "1. 輸入 **`/setup`** 貼學校校曆網址（或選離線循環周免官網）\n"
                "2. 上傳課表 PDF、貼入同班 10 秒分享碼，或用免費 AI Prompt 轉 JSON 匯入\n"
                "3. 隨時敲 **`/timetable`** 查看下一個上課天、壓縮時間表和跑班課室！"
            ),
            color=0x5865F2,
        )
        embed.set_footer(text="💡 點下方按鈕可直接載入虛構示例體驗，或開啟設定精靈")
        return embed

    cfg = config or {}
    school_cfg = cfg.get("school") or {}
    student_cfg = cfg.get("student") or {}
    subjects_cfg = cfg.get("subjects") or {}
    bell_cfg = cfg.get("bell_schedule") or {}

    short_school = school_cfg.get("short_name") or school_cfg.get("name") or "School"
    class_name = student_cfg.get("class_name", "")
    homeroom = student_cfg.get("homeroom", "")
    electives_str = student_cfg.get("electives_summary", "")
    cls_part = f" {class_name} 班" if class_name else ""
    room_part = f" · 班房 {homeroom}" if homeroom else ""
    author_line = _clamp(f"📅 {short_school}{cls_part}即時校曆{room_part}", 256)

    sync_banner = payload.get("sync_banner")

    if kind == "error":
        embed = discord.Embed(
            title="📅 校曆查詢提示",
            description=_clamp(payload.get("message", "未能識別該日期。"), 3500),
            color=0xF5A623,
        )
        embed.set_footer(text=_clamp(f"🌐 同步於 {payload.get('synced_at_local', '未知')}", 512))
        return embed

    if kind == "week":
        days_list: list[dict[str, Any]] = payload.get("days") or []
        start_s = str(payload.get("start_date", ""))[5:]
        end_s = str(payload.get("end_date", ""))[5:]
        desc = f"{class_name or '個人'}課表" + (f"（選修：`{electives_str}` · 班房 `{homeroom}`）" if electives_str else "")
        embed = discord.Embed(
            title=_clamp(f"📆 未來 7 天即時校曆速覽（{start_s} ~ {end_s}）", 256),
            description=_clamp(desc, 1024),
            color=0x7C8CFF,
        )
        embed.set_author(name=author_line)

        for idx, info in enumerate(days_list[:10]):
            short_d = info["date"][5:]
            wd = info["weekday"]
            today_mark = " · 今天" if idx == 0 else ""

            if info["cycle_day"]:
                has_pe = any(is_pe_subject(x["subject"]) for x in info["lessons"])
                icon = "👕" if has_pe else "📘"
                slot_label = info.get("cycle_label") or f"Day {info['cycle_day']}"
                tags = [slot_label]
                if info.get("calibration_applied"):
                    tags.append("🌀校準")
                if info["is_compressed"]:
                    tags.append("⏱️壓縮")
                if has_pe:
                    tags.append("體育課")
                tag_txt = " · ".join(tags)
            elif info["is_exam"]:
                icon, tag_txt = "📝", "考試日"
            elif info["is_holiday"]:
                icon, tag_txt = "🛏️", "假期"
            elif info["events"] and not info["is_weekend"]:
                icon, tag_txt = "🎉", "校園活動"
            elif info["is_weekend"]:
                icon, tag_txt = "🟢", ("週末活動" if info["events"] else "週末")
            else:
                icon, tag_txt = "📌", "常規日"

            val_lines: list[str] = [f"📌 {_clamp(ev, 160)}" for ev in info["events"][:2]]
            if info["lessons"]:
                val_lines.append(f"📚 {compact_lesson_chain(info['lessons'], subjects_cfg)}")
            if not val_lines:
                val_lines.append("🛏️ 休息日")

            _add_clamped_field(
                embed,
                name=f"{icon} {short_d}（{wd}{today_mark}）｜ {tag_txt}",
                value="\n".join(val_lines),
                inline=False,
            )

        embed.set_footer(text=_clamp(f"🏷️ Day {day_num} · 🌐 {payload.get('synced_at_local', '未知')} · 下方拉表可隨時切換", 512))
        return embed

    if kind == "cycle":
        day_num = int(payload["cycle_day"])
        slot_label = payload.get("cycle_label") or f"Day {day_num}"
        lessons = payload.get("lessons") or []
        has_pe = any(is_pe_subject(x["subject"]) for x in lessons)
        reg = bell_cfg.get("regular") or {}
        split_p = int(reg.get("afternoon_start_period") or 6)
        embed = discord.Embed(
            title=_clamp(f"📚 {slot_label} 完整課表{' 👕' if has_pe else ''}", 256),
            description=_clamp(f"{class_name} 班選修組合：`{electives_str}`", 1024) if electives_str else None,
            color=0xF5A623 if has_pe else 0x5865F2,
        )
        embed.set_author(name=author_line)
        morning = [_format_lesson_row(x, cfg) for x in lessons if x["period"] < split_p]
        afternoon = [_format_lesson_row(x, cfg) for x in lessons if x["period"] >= split_p]
        if morning:
            _add_clamped_field(embed, name=reg.get("morning_label", "☀️ 上午課表"), value="\n".join(morning), inline=False)
        if afternoon:
            _add_clamped_field(embed, name=reg.get("afternoon_label", "🌤️ 下午課表"), value="\n".join(afternoon), inline=False)
        if payload.get("tip"):
            _add_clamped_field(embed, name="💡 課表小提醒", value=str(payload["tip"]), inline=False)
        embed.set_footer(text=_clamp(f"🏷️ Day {day_num} · 🌐 {payload.get('synced_at_local', '未知')} · 下方拉表可隨時切換", 512))
        return embed

    # Single-day card
    info = payload["info"]
    short_d = info["date"][5:]
    wd = info["weekday"]
    prefix = payload.get("heading_prefix", "📅 校曆")
    rel_label = payload.get("relative_label", "")
    lessons = info.get("lessons") or []
    has_pe = any(is_pe_subject(x["subject"]) for x in lessons)

    slot_label = info.get("cycle_label") or (f"Day {info['cycle_day']}" if info["cycle_day"] else "")
    if info["cycle_day"]:
        status_pill = f"{slot_label}{' 👕' if has_pe else ''}"
    elif info["is_exam"]:
        status_pill = "📝 考試日"
    elif info["is_holiday"]:
        status_pill = "🛏️ 假期"
    elif info["events"] and not info["is_weekend"]:
        status_pill = "🎉 校園活動"
    elif info["is_weekend"]:
        status_pill = "🟢 週末"
    else:
        status_pill = "常規日"

    if info["is_exam"]:
        color = 0x7C8CFF
    elif info["is_holiday"] or (info["is_weekend"] and not info["cycle_day"]):
        color = 0x6BCB77
    elif has_pe or info["is_compressed"]:
        color = 0xF5A623
    else:
        color = 0x5865F2

    desc_parts: list[str] = []
    if sync_banner:
        b_mode = sync_banner.get("calendar_mode")
        if b_mode == "offline":
            desc_parts.append("📆 **當前使用離線循環周推算引擎**（無需依賴學校官網 `.ics`）")
        elif b_mode == "odd_even":
            desc_parts.append("🗓️ **當前使用固定單雙周引擎**（Week A / Week B · 假期不順延）")
        elif b_mode == "snapshot":
            desc_parts.append("🏫 **當前使用校級不可變校曆快照**（免重複解析官網）")
        elif sync_banner.get("live_ok"):
            desc_parts.append(
                f"✅ **已即時同步官網校曆**（循環日 `{sync_banner['cycle_days_count']}` 天 · 活動 `{sync_banner['event_ranges_count']}` 條）"
            )
        else:
            desc_parts.append(f"⚠️ 同步提示：`{_clamp(sync_banner.get('last_error') or '使用本地快取', 200)}`")

    meta_badges: list[str] = []
    if rel_label and rel_label not in prefix:
        meta_badges.append(f"🕒 **{rel_label}**")
    if info["cycle_day"]:
        meta_badges.append(f"🏷️ `{slot_label}`")
    if info.get("calibration_applied"):
        meta_badges.append("🌀 **已套用颱風/手動校準**")
    if info["is_compressed"]:
        meta_badges.append("⏱️ **壓縮時間表**")
    if info["is_exam"]:
        meta_badges.append("📝 **考試日程**")
    if info["is_holiday"]:
        meta_badges.append("🛏️ **假期**")
    if meta_badges:
        desc_parts.append(" ｜ ".join(meta_badges))

    live_status = payload.get("live_status")
    if isinstance(live_status, dict) and live_status.get("banner"):
        desc_parts.append(str(live_status["banner"]))

    if payload.get("not_found"):
        desc_parts.append("🌴 未來 60 天內暫無常規循環上課日（或尚未設定學校校曆，可輸入 `/setup` 設定）。")

    if info["events"]:
        desc_parts.append("\n".join(f"> 📌 **{_clamp(ev, 200)}**" for ev in info["events"][:8]))

    if info["is_compressed"]:
        cmp_note = (bell_cfg.get("compressed") or {}).get("summary_note")
        if cmp_note:
            desc_parts.append(f"⏱️ *{_clamp(cmp_note, 300)}*")
        else:
            desc_parts.append("⏱️ *今日為壓縮時間表（下方暫按常規鐘點顯示；可在 `/setup` → `📄 更新課表` → `⏱️ 編輯鐘點` 填入貴校壓縮時間）*")

    intervening = payload.get("intervening_events") or []
    if intervening:
        iv_lines = [
            f"> 🔔 `{item['short_date']}（{item['weekday']}）` {_clamp(' / '.join(item['events']), 200)}"
            for item in intervening[:8]
        ]
        desc_parts.append("**期間特別校曆日程（非循環課表日）：**\n" + "\n".join(iv_lines))

    raw_desc = "\n".join(desc_parts) if desc_parts else None
    embed = discord.Embed(
        title=_clamp(f"{prefix} · {short_d}（{wd}）｜ {status_pill}", 256),
        description=_clamp(raw_desc, 3500) if raw_desc else None,
        color=color,
    )
    embed.set_author(name=author_line)

    if lessons:
        if info["is_compressed"] and (bell_cfg.get("compressed") or {}).get("sections"):
            for sec in bell_cfg["compressed"]["sections"]:
                p_set = set(sec.get("periods") or [])
                rows = [_format_lesson_row(x, cfg, live_status=live_status) for x in lessons if x["period"] in p_set]
                if rows:
                    _add_clamped_field(embed, name=sec["label"], value="\n".join(rows), inline=False)
        else:
            reg = bell_cfg.get("regular") or {}
            split_p = int(reg.get("afternoon_start_period") or 6)
            morning = [_format_lesson_row(x, cfg, live_status=live_status) for x in lessons if x["period"] < split_p]
            afternoon = [_format_lesson_row(x, cfg, live_status=live_status) for x in lessons if x["period"] >= split_p]
            fallback_suffix = "（暫按常規鐘點）" if info["is_compressed"] else ""
            if morning:
                m_lbl = f"{reg.get('morning_label', '☀️ 上午課表')}{fallback_suffix}"
                _add_clamped_field(embed, name=m_lbl, value="\n".join(morning), inline=False)
            if afternoon:
                a_lbl = f"{reg.get('afternoon_label', '🌤️ 下午課表')}{fallback_suffix}"
                _add_clamped_field(embed, name=a_lbl, value="\n".join(afternoon), inline=False)
        if info.get("tip"):
            _add_clamped_field(embed, name="💡 課表小提醒", value=str(info["tip"]), inline=False)
    else:
        if info["is_holiday"]:
            rest_msg = "🛏️ 今天是假期，無需按循環課表上課。"
        elif info["is_exam"]:
            rest_msg = "📝 今天是考試日程，請按考卷時間表應考。"
        elif info["is_weekend"] and info["events"]:
            rest_msg = "🟢 今天是週末無常規課表（上方為公開校曆活動記錄，請依學校通告為準）。"
        elif info["events"]:
            rest_msg = "🎒 今天是校園特別活動日，無常規循環課表，請留意班主任通知。"
        elif info["is_weekend"]:
            rest_msg = "🟢 今天是週末，好好休息！"
        elif info["cycle_day"] and not (cfg.get("cycle_days")):
            rest_msg = "📄 尚未匯入個人課表，請輸入 `/setup` 點「📄 上傳 PDF」或「📋 AI Prompt」匯入！"
        else:
            cal_mode = (cfg.get("school") or {}).get("calendar_mode", "offline")
            if cal_mode == "ics":
                rest_msg = "暫無常規循環課表，可在下方拉表「🔄 刷新官網校曆」、輸入 `Day 1`，或用 `🌀 颱風/校準 Day` 設定基準日。"
            else:
                rest_msg = "暫無常規循環課表，可輸入 `Day 1` 查固定課表，或用 `🌀 颱風/校準 Day` 設定基準日。"
        _add_clamped_field(embed, name="🗓️ 今日安排", value=rest_msg, inline=False)

    embed.set_footer(text=_clamp(f"📅 {info['date']} · 🌐 {info.get('synced_at_local', '未知')} · 下方拉表可隨時切換", 512))
    return embed


def build_setup_dashboard_embed(
    user: dict[str, Any] | None,
    school: dict[str, Any] | None,
) -> discord.Embed:
    """Build the private /setup dashboard checklist embed."""
    has_school = school is not None
    has_timetable = bool(user and (user.get("cycle_days") or (user.get("raw_class_template") or {}).get("grid")))
    has_electives = bool(
        has_timetable
        and user
        and (user.get("electives_summary") or not ((user.get("raw_class_template") or {}).get("elective_groups")))
    )
    has_dm = bool(user and user.get("dm_push_enabled"))

    def _bell_summary_part(usr: dict[str, Any] | None) -> str:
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
        cmp_tag = " · 含壓縮表" if isinstance(cmp_p, dict) and cmp_p else ""
        return f" · {len(items)} 節 `{start_s}–{end_s}`{cmp_tag}"

    def _school_mode_desc(sch: dict[str, Any]) -> str:
        mode = sch.get("calendar_mode")
        if mode == "odd_even":
            return "單雙周 (Week A/B)"
        if mode == "snapshot":
            return f"校曆快照 · Day 1–{sch['cycle_length']}"
        if mode == "offline":
            return f"離線循環周 · Day 1–{sch['cycle_length']}"
        return f"官網 .ics · Day 1–{sch['cycle_length']}"

    bell_part = _bell_summary_part(user) if has_timetable else ""
    lines = [
        f"{'✅' if has_school else '⬜'} **1. 學校校曆**："
        + (
            f"{_clamp(school['name'] or school['short_name'], 60)}（{_school_mode_desc(school)}）"
            if has_school
            else "可選「官網/.ics」、「離線循環周」、「單雙周 (A/B)」或「搜同校校曆庫」"
        ),
        f"{'✅' if has_timetable else '⬜'} **2. 班別課表**："
        + (
            f"{_clamp(user['class_name'] or '已匯入', 30)}（班房 `{_clamp(user['homeroom'] or '未指定', 20)}` · 共 {len(user.get('cycle_days') or {})} 天{bell_part}）"
            if has_timetable
            else "點下方「📄 課表匯入」即可上傳 PDF、AI 轉 JSON、輸分享碼或體驗示例"
        ),
        f"{'✅' if has_electives else '⬜'} **3. 個人選修**："
        + (
            f"`{_clamp(user['electives_summary'], 80)}`"
            if (user and user.get("electives_summary"))
            else ("無須分組選修" if has_timetable else "匯入課表後點選下拉選單")
        ),
        f"{'🔔' if has_dm else '🔕'} **4. 每晚私訊推送**："
        + (
            f"已開啟（每晚 `{_clamp(user.get('dm_push_time', '21:00'), 10)}` HKT 自動推播次日課表）"
            if (user and has_dm)
            else "未開啟（可一鍵啟用次日課表自動提醒）"
        ),
    ]

    if user and user.get("calibration"):
        cal = user["calibration"]
        cal_val = f"Week {cal['anchor_week']}" if cal.get("anchor_week") else f"Day {cal.get('anchor_day')}"
        lines.append(
            f"🌀 **颱風/黑雨校準中**：自 `{cal.get('anchor_date')}` 起為 `{cal_val}`"
        )

    if user is None:
        hint_line = "💡 點下方按鈕開始設定（有同班分享碼可直接點「🔗 輸分享碼」）！"
    elif not has_timetable:
        hint_line = "💡 點下方按鈕繼續設定（有同班分享碼請點「🔗 分享更多 → 🔗 輸分享碼」）！"
    else:
        hint_line = "💡 點下方 4 顆分類按鈕即可隨時調整設定！"

    embed = discord.Embed(
        title="📱 香港中學課表機器人 — 20 秒手機設定精靈",
        description=_clamp(
            "所有設定均只對你自己可見（不會洗版群組）！\n\n"
            + "\n".join(lines)
            + f"\n\n{hint_line}",
            3500,
        ),
        color=0x22C55E if (has_school and has_timetable) else 0x5865F2,
    )
    embed.set_footer(text="🔒 僅儲存必要課表設定，絕不讀取聊天訊息或真實姓名")
    return embed
