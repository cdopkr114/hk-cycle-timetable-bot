#!/usr/bin/env python3
"""
bot.py
HK Cycle Timetable Bot — Discord slash-command timetable bot with rich Embed cards
and interactive dual-dropdown view switcher.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

import discord
from discord import app_commands
from dotenv import load_dotenv

from schedule_engine import (
    build_schedule_payload,
    compact_lesson_chain,
    get_local_now,
    load_config,
    sync_calendar,
)

TIMETABLE_MENU_OPTIONS: list[tuple[str, str, str, str]] = [
    ("next_school", "下一個上課天（預設）", "🎒", "自動定位最近一個上課日（放學後自動切換下一天）"),
    ("today", "今天", "📅", "查看今天的官方校曆與個人課表"),
    ("tomorrow", "明天", "🌅", "查看明天的官方校曆與個人課表"),
    ("day_after", "後天", "🗓️", "查看後天的官方校曆與個人課表"),
    ("week", "本周（未來 7 天）", "📆", "按天分欄速覽未來 7 天活動與課表"),
    ("refresh", "刷新官網校曆", "🔄", "立即直連學校公開日曆源重新抓取最新數據"),
]


def _format_lesson_row(lesson: dict[str, Any], config: dict[str, Any]) -> str:
    subjects_cfg = config.get("subjects") or {}
    homeroom = (config.get("student") or {}).get("homeroom", "")
    subj = lesson["subject"]
    meta = subjects_cfg.get(subj) or {}
    zh = meta.get("name", subj)
    emoji = meta.get("emoji", "📘")
    room = lesson.get("room", "")
    teacher = lesson.get("teacher", "")
    room_badge = f"**`📍{room}`**" if room and room != homeroom else f"`{room}`"
    teacher_part = f" · {teacher}" if teacher else ""
    return f"`P{lesson['period']} {lesson['time']}` {emoji} **{subj}** {zh} · {room_badge}{teacher_part}"


def build_timetable_embed(payload: dict[str, Any], config: dict[str, Any]) -> discord.Embed:
    """Render structured schedule payload into a clean, mobile-friendly Discord Embed card."""
    school_cfg = config.get("school") or {}
    student_cfg = config.get("student") or {}
    subjects_cfg = config.get("subjects") or {}
    bell_cfg = config.get("bell_schedule") or {}

    short_school = school_cfg.get("short_name") or school_cfg.get("name") or "School"
    class_name = student_cfg.get("class_name", "")
    homeroom = student_cfg.get("homeroom", "")
    electives_str = student_cfg.get("electives_summary", "")
    author_line = f"📅 {short_school} {class_name} 班即時校曆" + (f" · 班房 {homeroom}" if homeroom else "")

    kind = payload.get("kind", "single")
    sync_banner = payload.get("sync_banner")

    if kind == "error":
        embed = discord.Embed(
            title="📅 校曆查詢提示",
            description=payload.get("message", "未能識別該日期。"),
            color=0xF5A623,
        )
        embed.set_footer(text=f"🌐 同步於 {payload.get('synced_at_local', '未知')}")
        return embed

    if kind == "week":
        days_list: list[dict[str, Any]] = payload.get("days") or []
        start_s = str(payload.get("start_date", ""))[5:]
        end_s = str(payload.get("end_date", ""))[5:]
        desc = f"{class_name} 班個人課表" + (f"（選修：`{electives_str}` · 班房 `{homeroom}`）" if electives_str else "")
        embed = discord.Embed(
            title=f"📆 未來 7 天即時校曆速覽（{start_s} ~ {end_s}）",
            description=desc,
            color=0x7C8CFF,
        )
        embed.set_author(name=author_line)

        for idx, info in enumerate(days_list):
            short_d = info["date"][5:]
            wd = info["weekday"]
            today_mark = " · 今天" if idx == 0 else ""

            if info["cycle_day"]:
                has_pe = any(x["subject"] == "PE" for x in info["lessons"])
                icon = "👕" if has_pe else "📘"
                tags = [f"Day {info['cycle_day']}"]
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

            val_lines: list[str] = [f"📌 {ev}" for ev in info["events"][:2]]
            if info["lessons"]:
                val_lines.append(f"📚 {compact_lesson_chain(info['lessons'], subjects_cfg)}")
            if not val_lines:
                val_lines.append("🛏️ 休息日")

            embed.add_field(
                name=f"{icon} {short_d}（{wd}{today_mark}）｜ {tag_txt}",
                value="\n".join(val_lines)[:1024],
                inline=False,
            )

        embed.set_footer(text=f"🌐 同步於 {payload.get('synced_at_local', '未知')} · 下方拉表可隨時切換")
        return embed

    if kind == "cycle":
        day_num = int(payload["cycle_day"])
        lessons = payload.get("lessons") or []
        has_pe = any(x["subject"] == "PE" for x in lessons)
        reg = bell_cfg.get("regular") or {}
        split_p = int(reg.get("afternoon_start_period") or 6)
        embed = discord.Embed(
            title=f"📚 Day {day_num} 完整課表{' 👕' if has_pe else ''}",
            description=f"{class_name} 班選修組合：`{electives_str}`" if electives_str else None,
            color=0xF5A623 if has_pe else 0x5865F2,
        )
        embed.set_author(name=author_line)
        morning = [_format_lesson_row(x, config) for x in lessons if x["period"] < split_p]
        afternoon = [_format_lesson_row(x, config) for x in lessons if x["period"] >= split_p]
        if morning:
            embed.add_field(name=reg.get("morning_label", "☀️ 上午課表"), value="\n".join(morning), inline=False)
        if afternoon:
            embed.add_field(name=reg.get("afternoon_label", "🌤️ 下午課表"), value="\n".join(afternoon), inline=False)
        if payload.get("tip"):
            embed.add_field(name="💡 課表小提醒", value=payload["tip"], inline=False)
        embed.set_footer(text=f"🌐 同步於 {payload.get('synced_at_local', '未知')} · 下方拉表可隨時切換")
        return embed

    # Single-day card
    info = payload["info"]
    short_d = info["date"][5:]
    wd = info["weekday"]
    prefix = payload.get("heading_prefix", "📅 校曆")
    rel_label = payload.get("relative_label", "")
    lessons = info.get("lessons") or []
    has_pe = any(x["subject"] == "PE" for x in lessons)

    if info["cycle_day"]:
        status_pill = f"Day {info['cycle_day']}{' 👕' if has_pe else ''}"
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
        if sync_banner.get("live_ok"):
            desc_parts.append(
                f"✅ **已即時同步官網校曆**（循環日 `{sync_banner['cycle_days_count']}` 天 · 活動 `{sync_banner['event_ranges_count']}` 條）"
            )
        else:
            desc_parts.append(f"⚠️ 同步提示：`{sync_banner.get('last_error') or '使用本地快取'}`")

    meta_badges: list[str] = []
    if rel_label and rel_label not in prefix:
        meta_badges.append(f"🕒 **{rel_label}**")
    if info["cycle_day"]:
        meta_badges.append(f"🏷️ `Day {info['cycle_day']}`")
    if info["is_compressed"]:
        meta_badges.append("⏱️ **壓縮時間表**")
    if info["is_exam"]:
        meta_badges.append("📝 **考試日程**")
    if info["is_holiday"]:
        meta_badges.append("🛏️ **假期**")
    if meta_badges:
        desc_parts.append(" ｜ ".join(meta_badges))

    if payload.get("not_found"):
        desc_parts.append("🌴 未來 60 天內暫無常規循環上課日（或尚未設定學校公開 `.ics` 連結）。")

    if info["events"]:
        desc_parts.append("\n".join(f"> 📌 **{ev}**" for ev in info["events"]))

    if info["is_compressed"]:
        cmp_note = (bell_cfg.get("compressed") or {}).get("summary_note")
        if cmp_note:
            desc_parts.append(f"⏱️ *{cmp_note}*")

    intervening = payload.get("intervening_events") or []
    if intervening:
        iv_lines = [
            f"> 🔔 `{item['short_date']}（{item['weekday']}）` {' / '.join(item['events'])}"
            for item in intervening
        ]
        desc_parts.append("**期間特別校曆日程（非循環課表日）：**\n" + "\n".join(iv_lines))

    embed = discord.Embed(
        title=f"{prefix} · {short_d}（{wd}）｜ {status_pill}",
        description="\n".join(desc_parts) if desc_parts else None,
        color=color,
    )
    embed.set_author(name=author_line)

    if lessons:
        if info["is_compressed"] and (bell_cfg.get("compressed") or {}).get("sections"):
            for sec in bell_cfg["compressed"]["sections"]:
                p_set = set(sec.get("periods") or [])
                rows = [_format_lesson_row(x, config) for x in lessons if x["period"] in p_set]
                if rows:
                    embed.add_field(name=sec["label"], value="\n".join(rows), inline=False)
        else:
            reg = bell_cfg.get("regular") or {}
            split_p = int(reg.get("afternoon_start_period") or 6)
            morning = [_format_lesson_row(x, config) for x in lessons if x["period"] < split_p]
            afternoon = [_format_lesson_row(x, config) for x in lessons if x["period"] >= split_p]
            if morning:
                embed.add_field(name=reg.get("morning_label", "☀️ 上午課表"), value="\n".join(morning), inline=False)
            if afternoon:
                embed.add_field(name=reg.get("afternoon_label", "🌤️ 下午課表"), value="\n".join(afternoon), inline=False)
        if info.get("tip"):
            embed.add_field(name="💡 課表小提醒", value=info["tip"], inline=False)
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
        else:
            rest_msg = "暫無常規循環課表，可在下方拉表選擇「🔄 刷新官網校曆」或輸入 `Day 1` 查看示例課表。"
        embed.add_field(name="🗓️ 今日安排", value=rest_msg, inline=False)

    embed.set_footer(text=f"🌐 同步於 {info.get('synced_at_local', '未知')} · 下方拉表可隨時切換")
    return embed


def main() -> None:
    load_dotenv()
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("請先於 .env 填寫 DISCORD_BOT_TOKEN！")

    raw_channels = os.getenv("ALLOWED_CHANNEL_IDS", "").strip()
    allowed_channel_ids = {int(x.strip()) for x in raw_channels.split(",") if x.strip().isdigit()}
    config = load_config()

    intents = discord.Intents.default()
    client = discord.Client(intents=intents)
    tree = app_commands.CommandTree(client)
    synced_once = False

    class TimetableSelect(discord.ui.Select):
        def __init__(self, active_mode: str = "next_school") -> None:
            options = [
                discord.SelectOption(
                    label=label,
                    value=val,
                    emoji=emoji,
                    description=desc,
                    default=(val == active_mode),
                )
                for val, label, emoji, desc in TIMETABLE_MENU_OPTIONS
            ]
            super().__init__(
                placeholder="📋 切換課表視角（預設下一個上課天 / 本周 / 刷新）...",
                min_values=1,
                max_values=1,
                options=options,
            )

        async def callback(self, select_interaction: discord.Interaction) -> None:
            chosen = self.values[0]
            await select_interaction.response.defer()
            payload = await asyncio.to_thread(build_schedule_payload, config, chosen, "", get_local_now())
            embed = build_timetable_embed(payload, config)
            next_active = "next_school" if chosen == "refresh" else chosen
            await select_interaction.edit_original_response(
                embed=embed,
                view=TimetableView(active_mode=next_active),
            )

    class TimetableView(discord.ui.View):
        def __init__(self, active_mode: str = "next_school") -> None:
            super().__init__(timeout=900)
            self.add_item(TimetableSelect(active_mode=active_mode))

    @tree.command(
        name="timetable",
        description="即時校曆與循環課表卡片（預設下一個上課天，下拉可選今天/明天/後天/本周/刷新）",
    )
    @app_commands.rename(option="選項", custom="指定日期")
    @app_commands.describe(
        option="下拉選擇視角（留空預設顯示「下一個上課天」）",
        custom="可選：手動輸入 Day 3、12-07 或 2027-01-05",
    )
    @app_commands.choices(
        option=[
            app_commands.Choice(name="🎒 下一個上課天（預設）", value="next_school"),
            app_commands.Choice(name="📅 今天", value="today"),
            app_commands.Choice(name="🌅 明天", value="tomorrow"),
            app_commands.Choice(name="🗓️ 後天", value="day_after"),
            app_commands.Choice(name="📆 本周（未來 7 天）", value="week"),
            app_commands.Choice(name="🔄 刷新官網校曆", value="refresh"),
        ]
    )
    async def slash_timetable(
        interaction: discord.Interaction,
        option: app_commands.Choice[str] | None = None,
        custom: str | None = None,
    ) -> None:
        if allowed_channel_ids and interaction.guild is not None and interaction.channel_id not in allowed_channel_ids:
            await interaction.response.send_message("此頻道未啟用課表指令。", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        mode_val = option.value if option is not None else "next_school"
        payload = await asyncio.to_thread(
            build_schedule_payload,
            config,
            mode_val,
            (custom or "").strip(),
            get_local_now(),
        )
        embed = build_timetable_embed(payload, config)
        active = "next_school" if payload.get("mode") == "refresh" else payload.get("mode", mode_val)
        await interaction.followup.send(embed=embed, view=TimetableView(active_mode=active))

    @client.event
    async def on_ready() -> None:
        nonlocal synced_once
        print(f"✅ HK Cycle Timetable Bot online as {client.user}")
        if not synced_once:
            await asyncio.to_thread(sync_calendar, config, False)
            for guild in client.guilds:
                tree.copy_global_to(guild=guild)
                await tree.sync(guild=guild)
            if not client.guilds:
                await tree.sync()
            synced_once = True

    client.run(token)


if __name__ == "__main__":
    main()
