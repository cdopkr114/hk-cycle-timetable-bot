#!/usr/bin/env python3
"""
ui_setup.py
Mobile-first ephemeral Discord UI components for /setup and /calibrate:
- Website .ics auto-discovery modal (with SSRF guard & friendly offline fallback)
- Co-primary Offline Cycle Calculator modal (with built-in HK holidays + custom holidays)
- Track B Free-AI Prompt display + Paste JSON modal
- Dynamic Elective Dropdown picker (preserving per-period special room overrides)
- School-specific Regular & Compressed Bell Schedule editor modal (integrated into Timetable hub)
- 10-second Classmate Share Code create & redeem modals
- Typhoon / Black Rainstorm 1-Tap Day Calibration modal & reset
- 2-step Privacy Delete confirmation view
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
from datetime import date
from typing import Any

import discord

_LOGGER = logging.getLogger(__name__)

from calendar_parser import (
    CALENDAR_AI_CONVERSION_PROMPT,
    get_calendar_ai_conversion_prompt,
    validate_calendar_json_with_weekday_crosscheck,
)
from db import CooldownManager, TimetableDB, infer_academic_year
from hk_holidays import (
    build_auto_day_reminders,
    get_default_bell_schedule,
    lookup_subject_meta,
    merge_subject_metadata,
)
from i18n import LANGUAGE_LABELS, normalize_lang, to_zh_hans, tr
from schedule_engine import (
    DEFAULT_CONFIG_PATH,
    build_user_schedule_payload,
    discover_school_ics,
    expand_date_ranges,
    format_cycle_slot_label,
    get_local_now,
    make_school_key,
    normalize_week_parity,
    parse_date_ranges_text,
    parse_flexible_date,
    sync_school_calendar,
)
from ssrf_guard import FetchBlockedError, SSRFBlockedError
from timetable_parser import (
    AI_CONVERSION_PROMPT,
    MAX_PDF_BYTES,
    build_bell_schedule_from_periods,
    build_elective_option_entries,
    format_bell_periods_text,
    get_ai_conversion_prompt,
    parse_ai_json_timetable,
    parse_bell_periods_text,
    parse_timetable_pdf,
    resolve_template_with_electives,
)
from ui_embeds import build_setup_dashboard_embed, build_timetable_embed

MAX_JSON_BYTES = 512 * 1024  # 512 KB


def load_example_template() -> dict[str, Any]:
    raw = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
    school = raw.get("school") or {}
    student = raw.get("student") or {}
    return {
        "school": school,
        "class_name": student.get("class_name", "4A"),
        "homeroom": student.get("homeroom", "R301"),
        "electives_summary": student.get("electives_summary", ""),
        "cycle_length": len(raw.get("cycle_days") or {}) or 6,
        "bell_schedule": raw.get("bell_schedule") or get_default_bell_schedule("hk_7p"),
        "subjects": raw.get("subjects") or {},
        "elective_groups": raw.get("elective_groups") or {},
        "grid": raw.get("grid") or raw.get("cycle_days") or {},
        "day_tips": {},
        "source_track": "demo",
    }


def apply_demo_profile(db: TimetableDB, user_id: str) -> dict[str, Any]:
    """Load fictional example school + timetable into SQLite for instant 1-click trial."""
    demo = load_example_template()
    today = get_local_now().date()
    school_key = "demo-example-school"
    db.upsert_school(
        school_key=school_key,
        name=demo["school"].get("name", "Example Secondary School"),
        short_name=demo["school"].get("short_name", "ESS"),
        calendar_mode="offline",
        cycle_length=demo["cycle_length"],
        offline_config={
            "cycle_length": demo["cycle_length"],
            "anchor_date": today.isoformat(),
            "anchor_day": 1,
            "use_hk_holidays": True,
            "school_weekdays": [0, 1, 2, 3, 4],
            "holidays": [],
            "exams": [],
            "compressed": [],
        },
    )
    resolved = resolve_template_with_electives(
        demo,
        {
            g: entries[0]["option_id"]
            for g, opts in (demo.get("elective_groups") or {}).items()
            if (entries := build_elective_option_entries(opts))
        },
    )
    return db.upsert_user(
        user_id,
        school_key=school_key,
        class_name=resolved["class_name"],
        homeroom=resolved["homeroom"],
        electives_summary=resolved["electives_summary"],
        bell_schedule=resolved["bell_schedule"],
        subjects=resolved["subjects"],
        cycle_days=resolved["cycle_days"],
        raw_class_template=demo,
        day_tips=resolved["day_tips"],
        clear_calibration=True,
    )


def apply_template_to_user(
    db: TimetableDB,
    user_id: str,
    template: dict[str, Any],
    *,
    school_key: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """
    Save an imported template to user profile.
    If template contains elective_groups, pre-selects first options cleanly and
    returns (user_record, needs_elective_picker=True).
    """
    existing = db.get_user(user_id)
    existing_school = (existing or {}).get("school_key")
    target_school = school_key if school_key is not None else existing_school
    school_changed = bool(school_key and school_key != existing_school)
    elective_groups: dict[str, list[dict[str, str]]] = template.get("elective_groups") or {}

    if elective_groups:
        default_sel = {
            g: entries[0]["option_id"]
            for g, opts in elective_groups.items()
            if (entries := build_elective_option_entries(opts))
        }
        resolved = resolve_template_with_electives(template, default_sel)
        needs_picker = bool(default_sel)
    else:
        resolved = resolve_template_with_electives(template, {})
        needs_picker = False

    existing_bell = (existing or {}).get("bell_schedule") or {}
    new_bell = resolved["bell_schedule"]
    if template.get("bell_from_source") or not existing_bell or school_changed:
        keep_bell = dict(new_bell)
        if not school_changed and not ((keep_bell.get("compressed") or {}).get("periods")) and (
            (existing_bell.get("compressed") or {}).get("periods")
        ):
            keep_bell["compressed"] = existing_bell["compressed"]
    else:
        keep_bell = existing_bell

    user_rec = db.upsert_user(
        user_id,
        school_key=target_school,
        class_name=resolved["class_name"],
        homeroom=resolved["homeroom"],
        electives_summary=resolved["electives_summary"],
        bell_schedule=keep_bell,
        subjects=resolved["subjects"],
        cycle_days=resolved["cycle_days"],
        raw_class_template=template,
        day_tips=resolved["day_tips"],
        clear_calibration=school_changed,
    )
    return user_rec, needs_picker


def _user_lang(db: TimetableDB, user_id: str) -> str:
    user = db.get_user(str(user_id))
    return normalize_lang((user or {}).get("language"))


def _dashboard_for_user(db: TimetableDB, user_id: str) -> tuple[discord.Embed, dict[str, Any] | None]:
    user = db.get_user(user_id)
    school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
    return build_setup_dashboard_embed(user, school), user


# ==================== Elective Picker ====================


class _ElectiveGroupSelect(discord.ui.Select):
    def __init__(self, group_name: str, options_list: list[dict[str, str]], parent_view: "ElectivePickerView") -> None:
        self.group_name = group_name
        self.parent_view = parent_view
        lang = parent_view.lang
        entries = build_elective_option_entries(options_list)[:25]
        select_options: list[discord.SelectOption] = []
        for idx, entry in enumerate(entries):
            desc_parts = [p for p in (entry.get("teacher"), entry.get("room")) if p]
            select_options.append(
                discord.SelectOption(
                    label=entry["label"],
                    value=entry["option_id"],
                    description=(
                        " · ".join(desc_parts)
                        if desc_parts
                        else tr(lang, "點擊選擇此科目", "Tap to select this subject")
                    )[:100],
                    default=(idx == 0),
                )
            )
        super().__init__(
            placeholder=tr(lang, f"選擇 {group_name} 科目...", f"Select {group_name} subject..."),
            min_values=1,
            max_values=1,
            options=select_options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if str(interaction.user.id) != self.parent_view.user_id:
            await interaction.response.send_message(
                tr(self.parent_view.lang, "只有本人可以選擇個人選修哦。", "Only the owner can choose electives."),
                ephemeral=True,
            )
            return
        self.parent_view.selected[self.group_name] = self.values[0]
        await interaction.response.defer()


class ElectivePickerView(discord.ui.View):
    def __init__(
        self,
        db: TimetableDB,
        user_id: str,
        template: dict[str, Any],
        cooldowns: CooldownManager | None = None,
    ) -> None:
        super().__init__(timeout=1800)
        self.db = db
        self.user_id = str(user_id)
        self.template = template
        self.cooldowns = cooldowns or CooldownManager()
        self.lang = _user_lang(db, self.user_id)
        self.selected: dict[str, str] = {}
        self.confirm_btn.label = tr(self.lang, "✅ 確認選修並生成個人課表", "✅ Confirm Electives & Save")
        self.back_btn.label = tr(self.lang, "⬅️ 返回設定主頁", "⬅️ Back to Home")
        groups: dict[str, list[dict[str, str]]] = template.get("elective_groups") or {}
        for g_name, opts in list(groups.items())[:4]:
            entries = build_elective_option_entries(opts)
            if entries:
                self.selected[g_name] = entries[0]["option_id"]
                self.add_item(_ElectiveGroupSelect(g_name, opts, self))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(
                tr(self.lang, "只有本人可以操作選修設定哦。", "Only the owner can edit elective settings."),
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="✅ 確認選修並生成個人課表", style=discord.ButtonStyle.success, row=4)
    async def confirm_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        lang = _user_lang(self.db, self.user_id)
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(
                tr(lang, "只有本人可以確認設定哦。", "Only the owner can confirm this."),
                ephemeral=True,
            )
            return
        resolved = resolve_template_with_electives(self.template, self.selected)
        existing = self.db.get_user(self.user_id)
        keep_bell = (existing or {}).get("bell_schedule") or resolved["bell_schedule"]
        self.db.upsert_user(
            self.user_id,
            class_name=resolved["class_name"],
            homeroom=resolved["homeroom"],
            electives_summary=resolved["electives_summary"],
            bell_schedule=keep_bell,
            subjects=resolved["subjects"],
            cycle_days=resolved["cycle_days"],
            raw_class_template=self.template,
            day_tips=resolved["day_tips"],
        )
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"🎉 **個人選修已綁定完成！** 你的選修組合：`{resolved['electives_summary']}`\n現在隨時敲 `/timetable` 就可以查課表啦！",
                f"🎉 **Electives saved!** Your electives: `{resolved['electives_summary']}`\nRun `/timetable` anytime to view your schedule!",
            ),
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )

    @discord.ui.button(label="⬅️ 返回設定主頁", style=discord.ButtonStyle.secondary, row=4)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        lang = _user_lang(self.db, self.user_id)
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(
                tr(lang, "只有本人可以操作哦。", "Only the owner can use this."),
                ephemeral=True,
            )
            return
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )


async def _finish_deferred_response(
    interaction: discord.Interaction,
    *,
    content: str | None = None,
    embed: discord.Embed | None = None,
    view: discord.ui.View | None = None,
) -> None:
    """Complete a deferred(thinking=True) interaction, falling back to followup on HTTPException."""
    try:
        await interaction.edit_original_response(content=content, embed=embed, view=view)
    except discord.HTTPException:
        kwargs: dict[str, Any] = {
            "content": content or "",
            "ephemeral": getattr(interaction, "guild", None) is not None,
        }
        if embed is not None:
            kwargs["embed"] = embed
        if view is not None:
            kwargs["view"] = view
        await interaction.followup.send(**kwargs)


# ==================== Modals ====================


class WebsiteIcsModal(discord.ui.Modal):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(
            title=tr(lang, "🌐 自動探測學校官網校曆 (.ics)", "🌐 Auto-Detect School Calendar (.ics)")[:45]
        )
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.lang = lang

        self.url_input = discord.ui.TextInput(
            placeholder=tr(
                lang,
                "例如：yourschool.edu.hk 或 https://www.yourschool.edu.hk/calendar",
                "e.g. yourschool.edu.hk or https://www.yourschool.edu.hk/calendar",
            ),
            required=True,
            max_length=500,
        )
        self.school_name_input = discord.ui.TextInput(
            placeholder=tr(
                lang,
                "例如：ABCSS（留空自動從網頁讀取）",
                "e.g. ABCSS (leave blank to auto-detect)",
            ),
            required=False,
            max_length=40,
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "學校官網網址或公開 .ics（可省略 https://）", "School Website URL or Public .ics Feed")[:45],
                component=self.url_input,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "學校簡稱（選填，顯示在卡片頂部）", "School Short Name (Optional)")[:45],
                component=self.school_name_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        wait_s = self.cooldowns.check_and_touch(self.user_id, "ics_discover", 15.0)
        if wait_s > 0:
            await interaction.response.send_message(
                tr(
                    lang,
                    f"⏳ 請稍候 `{wait_s}` 秒後再探測網址（保護學校官網流量）。",
                    f"⏳ Please wait `{wait_s}`s before probing again.",
                ),
                ephemeral=True,
            )
            return

        is_ephemeral = getattr(interaction, "guild", None) is not None
        await interaction.response.defer(ephemeral=is_ephemeral, thinking=True)
        raw_url = self.url_input.value.strip()
        custom_name = self.school_name_input.value.strip()
        try:
            info = await asyncio.to_thread(discover_school_ics, raw_url)
        except (SSRFBlockedError, FetchBlockedError, ValueError) as err:
            err_txt = str(err)
            if err_txt.startswith("已找到貴校官網的 PDF 校曆"):
                header = tr(lang, "📄 **已找到貴校官網的 PDF 校曆**", "📄 **Found School PDF Calendar**")
            elif err_txt.startswith("已找到貴校校曆網頁"):
                header = tr(lang, "🌐 **已找到貴校校曆網頁（非 `.ics` 訂閱源）**", "🌐 **Found Calendar Webpage (Not an `.ics` feed)**")
            elif err_txt.startswith("已成功讀取"):
                header = tr(lang, "ℹ️ **已連線貴校日曆，但未能自動辨識循環周**", "ℹ️ **Connected to calendar, but no cycle days detected**")
            else:
                header = tr(lang, "⚠️ **未能自動綁定該校曆源**", "⚠️ **Could not auto-bind this calendar source**")
            disp_err = to_zh_hans(err_txt) if lang == "zh-Hans" else err_txt
            await _finish_deferred_response(
                interaction,
                content=tr(
                    lang,
                    f"{header}：\n{disp_err}\n\n👇 可點下方 **「📆 離線循環」**、**「🏫 小學固定週」**、**「🗓️ 單雙周」** 或 **「🏫 校曆庫」** 繼續設定：",
                    f"{header}:\n{disp_err}\n\n👇 Tap **`📆 Cycle Day`**, **`🏫 Weekly`**, **`🗓️ Odd/Even`**, or **`🏫 Cal Lib`** below to continue:",
                ),
                embed=None,
                view=CalendarMenuView(self.db, self.cooldowns, self.user_id, force_bind=True),
            )
            return
        except Exception as err:
            await _finish_deferred_response(
                interaction,
                content=tr(
                    lang,
                    f"⚠️ **探測校曆時發生未預期錯誤**：`{err}`\n👇 建議點下方 **「📆 離線循環」** 或 **「🏫 校曆庫」**：",
                    f"⚠️ **Unexpected error probing calendar**: `{err}`\n👇 Try **`📆 Cycle Day`**, **`🏫 Weekly`**, or **`🏫 Cal Lib`** below:",
                ),
                embed=None,
                view=CalendarMenuView(self.db, self.cooldowns, self.user_id, force_bind=True),
            )
            return

        display_name = custom_name or info["name_hint"]
        short_name = custom_name or display_name[:18]
        school = self.db.upsert_school(
            school_key=info["school_key"],
            name=display_name,
            short_name=short_name,
            calendar_mode="ics",
            calendar_page_url=info["calendar_page_url"],
            cycle_ics_url=info["cycle_ics_url"],
            events_ics_url=info["events_ics_url"],
            cycle_length=info["cycle_length"],
        )
        self.db.update_school_cache(
            info["school_key"],
            cycle_days=info["cycle_days"],
            event_ranges=info["event_ranges"],
            synced_at_ts=get_local_now().timestamp(),
            synced_at_local=get_local_now().strftime("%Y-%m-%d %H:%M HKT"),
            last_error="",
        )
        self.db.upsert_user(self.user_id, school_key=school["school_key"], clear_calibration=True)
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await _finish_deferred_response(
            interaction,
            content=tr(
                lang,
                f"✅ **成功綁定學校公開校曆！** 已自動抓回 `{info['cycle_days_count']}` 天循環日（Day 1–{info['cycle_length']}）與 `{info['events_count']}` 條活動。",
                f"✅ **School `.ics` calendar bound!** Fetched `{info['cycle_days_count']}` cycle days (Day 1–{info['cycle_length']}) & `{info['events_count']}` events.",
            ),
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        _LOGGER.exception("WebsiteIcsModal failed: %s", error)
        lang = _user_lang(self.db, self.user_id)
        msg = tr(
            lang,
            f"⚠️ **處理校曆網址時發生未預期錯誤**：`{type(error).__name__}: {error}`\n請稍後再試或改用「📆 離線循環」。",
            f"⚠️ **Unexpected error handling calendar URL**: `{type(error).__name__}: {error}`\nPlease retry or use `📆 Cycle Day`.",
        )
        is_ephemeral = getattr(interaction, "guild", None) is not None
        try:
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=is_ephemeral)
            else:
                await interaction.response.send_message(msg, ephemeral=is_ephemeral)
        except discord.HTTPException:
            pass


class OfflineCalendarModal(discord.ui.Modal):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(
            title=tr(lang, "📆 離線循環周設定（無需官網 .ics）", "📆 Offline Cycle Day Setup")[:45]
        )
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.lang = lang
        today_iso = get_local_now().date().isoformat()

        self.school_name = discord.ui.TextInput(
            placeholder=tr(lang, "例如：My Secondary School / MSS", "e.g. My Secondary School / MSS"),
            required=True,
            max_length=50,
        )
        self.cycle_len = discord.ui.TextInput(
            default="6",
            required=True,
            max_length=2,
        )
        self.anchor_info = discord.ui.TextInput(
            placeholder=tr(
                lang,
                f"例如：{today_iso} Day 1  或只填  Day 3",
                f"e.g. {today_iso} Day 1  or just  Day 3",
            ),
            required=True,
            max_length=30,
        )
        self.hk_holidays = discord.ui.TextInput(
            default=tr(lang, "是", "Yes"),
            required=True,
            max_length=5,
        )
        self.custom_holidays = discord.ui.TextInput(
            placeholder=tr(
                lang,
                "例如：2026-12-21..2027-01-01 聖誕假期, 2027-02-02 旅行日",
                "e.g. 2026-12-21..2027-01-01 Christmas, 2027-02-02 School Picnic",
            ),
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=500,
        )
        self.add_item(discord.ui.Label(text=tr(lang, "學校名稱或簡稱", "School Name / Short Name")[:45], component=self.school_name))
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "循環總天數（如 Day 1–6 填 6，1–7 填 7）", "Cycle Length (e.g. 6 for Day 1–6)")[:45],
                component=self.cycle_len,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "校準基準（YYYY-MM-DD DayX 或 Day X）", "Anchor Date (YYYY-MM-DD DayX or Day X)")[:45],
                component=self.anchor_info,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "自動套用香港法定公眾假期？（是／否）", "Apply HK Public Holidays? (Yes / No)")[:45],
                component=self.hk_holidays,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "額外學校假期／考試日（選填，逗號分隔）", "Extra School Holidays (Optional)")[:45],
                component=self.custom_holidays,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        try:
            c_len = int(self.cycle_len.value.strip())
            if not (2 <= c_len <= 14):
                raise ValueError(tr(lang, "循環天數必須介於 2 到 14 之間。", "Cycle length must be between 2 and 14."))

            raw_anchor = self.anchor_info.value.strip()
            m_full = re.match(r"^(\d{4}[-/]\d{1,2}[-/]\d{1,2})\s*(?:day\s*|d\s*)?(\d{1,2})$", raw_anchor, re.I)
            m_day_only = re.match(r"^(?:day\s*|d\s*)?(\d{1,2})$", raw_anchor, re.I)
            if m_full:
                anchor_d = parse_flexible_date(m_full.group(1)).isoformat()
                anchor_day = int(m_full.group(2))
            elif m_day_only:
                anchor_d = get_local_now().date().isoformat()
                anchor_day = int(m_day_only.group(1))
            else:
                raise ValueError(
                    tr(
                        lang,
                        "校準基準格式請填 `YYYY-MM-DD DayX` 或只填 `Day X`（例如 `Day 3`）。",
                        "Use `YYYY-MM-DD DayX` or just `Day X` (e.g. `Day 3`).",
                    )
                )

            if not (1 <= anchor_day <= c_len):
                raise ValueError(
                    tr(lang, f"基準 Day 必須介於 1 到 {c_len} 之間。", f"Anchor Day must be between 1 and {c_len}.")
                )

            holidays_list = parse_date_ranges_text(
                self.custom_holidays.value,
                default_label=tr(lang, "學校假期", "School Holiday"),
                strict=True,
            )
        except ValueError as err:
            await interaction.response.send_message(
                tr(lang, f"⚠️ 輸入格式有誤：{err}", f"⚠️ Invalid input: {err}"),
                ephemeral=True,
            )
            return

        use_hk = self.hk_holidays.value.strip().lower() in ("是", "y", "yes", "true", "1", "對", "对")
        s_name = self.school_name.value.strip()
        school_key = f"offline-{make_school_key(f'{self.user_id}:{s_name}')}"

        self.db.upsert_school(
            school_key=school_key,
            name=s_name,
            short_name=s_name[:18],
            calendar_mode="offline",
            cycle_length=c_len,
            offline_config={
                "cycle_length": c_len,
                "anchor_date": anchor_d,
                "anchor_day": anchor_day,
                "use_hk_holidays": use_hk,
                "school_weekdays": [0, 1, 2, 3, 4],
                "holidays": holidays_list,
                "exams": [],
                "compressed": [],
            },
        )
        self.db.upsert_user(self.user_id, school_key=school_key, clear_calibration=True)
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"✅ **離線循環周已設定完成！**（{s_name} · Day 1–{c_len} · 基準 `{anchor_d} = Day {anchor_day}`）",
                f"✅ **Offline Cycle Calendar saved!** ({s_name} · Day 1–{c_len} · Anchor `{anchor_d} = Day {anchor_day}`)",
            ),
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )


class OddEvenCalendarModal(discord.ui.Modal):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(
            title=tr(lang, "🗓️ 固定單雙周設定（Week A / Week B）", "🗓️ Fixed Odd/Even Week (Week A / B)")[:45]
        )
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.lang = lang
        today_iso = get_local_now().date().isoformat()

        self.school_name = discord.ui.TextInput(
            placeholder=tr(lang, "例如：Example Secondary School / ESS", "e.g. Example Secondary School / ESS"),
            required=True,
            max_length=50,
        )
        self.anchor_info = discord.ui.TextInput(
            placeholder=tr(
                lang,
                f"例如：{today_iso} Week A  或只填  Week B",
                f"e.g. {today_iso} Week A  or just  Week B",
            ),
            required=True,
            max_length=30,
        )
        self.hk_holidays = discord.ui.TextInput(
            default=tr(lang, "是", "Yes"),
            required=True,
            max_length=5,
        )
        self.custom_holidays = discord.ui.TextInput(
            placeholder=tr(
                lang,
                "例如：2026-12-21..2027-01-01 聖誕假期",
                "e.g. 2026-12-21..2027-01-01 Christmas Holiday",
            ),
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=500,
        )
        self.add_item(discord.ui.Label(text=tr(lang, "學校名稱或簡稱", "School Name / Short Name")[:45], component=self.school_name))
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "單雙周基準（YYYY-MM-DD Week A 或 Week A）", "Anchor Week (YYYY-MM-DD Week A or Week A)")[:45],
                component=self.anchor_info,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "自動套用香港法定公眾假期？（是／否）", "Apply HK Public Holidays? (Yes / No)")[:45],
                component=self.hk_holidays,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "額外學校假期／考試日（選填，逗號分隔）", "Extra School Holidays (Optional)")[:45],
                component=self.custom_holidays,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        try:
            raw_anchor = self.anchor_info.value.strip()
            m_full = re.match(
                r"^(\d{4}[-/]\d{1,2}[-/]\d{1,2})\s*(.+)$",
                raw_anchor,
                re.I,
            )
            if m_full:
                anchor_d = parse_flexible_date(m_full.group(1)).isoformat()
                anchor_week = normalize_week_parity(m_full.group(2))
            else:
                anchor_d = get_local_now().date().isoformat()
                anchor_week = normalize_week_parity(raw_anchor)

            holidays_list = parse_date_ranges_text(
                self.custom_holidays.value,
                default_label=tr(lang, "學校假期", "School Holiday"),
                strict=True,
            )
        except ValueError as err:
            await interaction.response.send_message(
                tr(lang, f"⚠️ 輸入格式有誤：{err}", f"⚠️ Invalid input: {err}"),
                ephemeral=True,
            )
            return

        use_hk = self.hk_holidays.value.strip().lower() in ("是", "y", "yes", "true", "1", "對", "对")
        s_name = self.school_name.value.strip()
        school_key = f"oddeven-{make_school_key(f'{self.user_id}:{s_name}')}"

        self.db.upsert_school(
            school_key=school_key,
            name=s_name,
            short_name=s_name[:18],
            calendar_mode="odd_even",
            cycle_length=10,
            offline_config={
                "calendar_mode": "odd_even",
                "cycle_length": 10,
                "anchor_date": anchor_d,
                "anchor_week": anchor_week,
                "use_hk_holidays": use_hk,
                "school_weekdays": [0, 1, 2, 3, 4],
                "holidays": holidays_list,
                "exams": [],
                "compressed": [],
            },
        )
        self.db.upsert_user(self.user_id, school_key=school_key, clear_calibration=True)
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"✅ **固定單雙周已設定完成！**（{s_name} · 基準 `{anchor_d} = Week {anchor_week}` · 假期不順延）\n"
                "💡 匯入課表時請以 **Week A = `1–5`（週一至五）**、**Week B = `6–10`（週一至五）** 填寫節次即可。",
                f"✅ **Fixed Odd/Even Week saved!** ({s_name} · Anchor `{anchor_d} = Week {anchor_week}` · holidays do not shift)\n"
                "💡 When importing, map **Week A Mon–Fri to `1–5`** and **Week B Mon–Fri to `6–10`**.",
            ),
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )


class WeeklyCalendarModal(discord.ui.Modal):
    """Fixed Monday-Friday calendar setup (ideal for HK primary schools & fixed-week secondary schools)."""

    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(title=tr(lang, "🏫 固定星期一至五（小學／固定週）", "🏫 Fixed Weekly (Primary Mon–Fri)")[:45])
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.lang = lang

        self.school_name = discord.ui.TextInput(
            placeholder=tr(lang, "例如：示例小學 / Example Primary School", "e.g. Example Primary School / EPS"),
            required=True,
            max_length=50,
        )
        self.hk_holidays = discord.ui.TextInput(
            default=tr(lang, "是", "Yes"),
            placeholder=tr(lang, "填 是 或 否", "Yes or No"),
            required=True,
            max_length=5,
        )
        self.custom_holidays = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            placeholder=tr(
                lang,
                "例如：2026-12-21..2027-01-01 聖誕假期, 2027-02-02 學校旅行",
                "e.g. 2026-12-21..2027-01-01 Christmas, 2027-02-02 School Picnic",
            ),
            required=False,
            max_length=500,
        )
        self.add_item(discord.ui.Label(text=tr(lang, "學校名稱或簡稱", "School Name / Short Name"), component=self.school_name))
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "自動套用香港法定公眾假期？（是／否）", "Apply HK Public Holidays? (Yes / No)"),
                component=self.hk_holidays,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "額外學校假期／旅行日（選填，逗號分隔）", "Extra School Holidays (Optional)"),
                component=self.custom_holidays,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        try:
            holidays_list = parse_date_ranges_text(
                self.custom_holidays.value,
                default_label=tr(lang, "學校假期", "School Holiday"),
                strict=True,
            )
        except ValueError as err:
            await interaction.response.send_message(
                tr(lang, f"⚠️ 輸入格式有誤：{err}", f"⚠️ Invalid date format: {err}"),
                ephemeral=True,
            )
            return

        use_hk = self.hk_holidays.value.strip().lower() in ("是", "y", "yes", "true", "1", "對", "对")
        s_name = self.school_name.value.strip()
        school_key = f"weekly-{make_school_key(f'{self.user_id}:{s_name}')}"

        self.db.upsert_school(
            school_key=school_key,
            name=s_name,
            short_name=s_name[:18],
            calendar_mode="weekly",
            cycle_length=5,
            offline_config={
                "calendar_mode": "weekly",
                "cycle_length": 5,
                "use_hk_holidays": use_hk,
                "school_weekdays": [0, 1, 2, 3, 4],
                "holidays": holidays_list,
                "exams": [],
                "compressed": [],
            },
        )
        self.db.upsert_user(self.user_id, school_key=school_key, clear_calibration=True)
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"✅ **固定星期一至五校曆已設定完成！**（{s_name} · 週一至週五固定對應 `1–5` · 假期不順延）",
                f"✅ **Fixed Weekly (Mon–Fri) calendar saved!** ({s_name} · Mon–Fri map to slots `1–5` · holidays never shift weekdays)",
            ),
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )


def build_snapshot_preview_text(
    draft: dict[str, Any],
    *,
    warnings: list[str] | None = None,
    checked_weekdays: int = 0,
    lang: str = "zh-Hant",
) -> str:
    """Format the 5-second human confirmation preview card before publishing an immutable snapshot."""
    s = draft.get("summary") or {}
    c_mode = draft.get("calendar_mode")
    if c_mode == "odd_even":
        mode_txt = tr(lang, "單雙周 (Week A/B)", "Odd/Even Week (Week A/B)")
    elif c_mode == "weekly":
        mode_txt = tr(lang, "固定星期一至五", "Fixed Weekly (Mon–Fri)")
    else:
        mode_txt = tr(lang, f"循環周 Day 1–{draft.get('cycle_length', 6)}", f"Cycle Day 1–{draft.get('cycle_length', 6)}")
    src_url = draft.get("source_url") or tr(lang, "未填（僅結構化日曆資料）", "Not provided (structured JSON only)")
    if checked_weekdays > 0:
        check_txt = tr(lang, f"通過 {checked_weekdays} 個跨月星期指紋 ✅", f"Passed {checked_weekdays} weekday cross-checks ✅")
    else:
        check_txt = tr(lang, "未附帶星期指紋 ⚠️（請人工檢查日期）", "No weekday checks provided ⚠️ (verify dates)")
    lines = [
        tr(
            lang,
            "🔍 **請花 5 秒核對校曆摘要（JSON 驗證 · 未核對前不會存入資料庫）：**",
            "🔍 **Please review this calendar summary (5-sec check before saving):**",
        ),
        tr(
            lang,
            f"- 🏫 學校：**{draft['school_name']}**（學年 `{draft['academic_year']}` · {mode_txt}）",
            f"- 🏫 School: **{draft['school_name']}** (`{draft['academic_year']}` · {mode_txt})",
        ),
        tr(lang, f"- 🌐 來源：`{src_url[:140]}`", f"- 🌐 Source: `{src_url[:140]}`"),
        tr(
            lang,
            f"- 📅 已解析：循環日 `{s.get('cycle_days', 0)}` 天 · 假期 `{s.get('holidays', 0)}` 段 · 考試 `{s.get('exams', 0)}` 段 · 壓縮 `{s.get('compressed', 0)}` 段 · 活動 `{s.get('events', 0)}` 條",
            f"- 📅 Parsed: `{s.get('cycle_days', 0)}` cycle days · `{s.get('holidays', 0)}` holidays · `{s.get('exams', 0)}` exams · `{s.get('compressed', 0)}` compressed · `{s.get('events', 0)}` events",
        ),
        tr(lang, f"- 🛡️ 星期交叉指紋校驗：`{check_txt}`", f"- 🛡️ Weekday Cross-Check: `{check_txt}`"),
    ]
    for w in (warnings or [])[:3]:
        lines.append(f"- ⚠️ {to_zh_hans(w) if lang == 'zh-Hans' else w}")
    lines.append(
        tr(
            lang,
            "\n確認無誤後點下方綠色按鈕，將建立**不可覆寫的校級校曆快照**並造福同校同學！",
            "\nTap the green button below to publish an **immutable school snapshot** for your schoolmates!",
        )
    )
    return "\n".join(lines)


class CalendarSearchModal(discord.ui.Modal):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(title=tr(lang, "🔎 搜尋本校現成校曆快照", "🔎 Search School Calendar Library")[:45])
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.lang = lang

        self.query_input = discord.ui.TextInput(
            placeholder=tr(
                lang,
                "例如：Example / example.edu.hk / CAL-7F3K9A",
                "e.g. Example / example.edu.hk / CAL-7F3K9A",
            ),
            required=True,
            max_length=80,
        )
        self.year_input = discord.ui.TextInput(
            default=infer_academic_year(),
            placeholder="e.g. 2026-27",
            required=False,
            max_length=9,
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "學校名稱、網域或快照編號 (CAL-XXXXXX)", "School Name, Domain, or Snapshot ID")[:45],
                component=self.query_input,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "學年篩選（選填，留空搜全部學年）", "Academic Year (Optional)")[:45],
                component=self.year_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        q = self.query_input.value.strip()
        yr = (self.year_input.value or "").strip()
        dir_matches = self.db.search_directory_schools(q, limit=18)
        snaps = self.db.search_calendar_snapshots(q, academic_year=yr, limit=12)
        if not snaps and yr:
            snaps = self.db.search_calendar_snapshots(q, academic_year="", limit=12)
        total_found = len(dir_matches) + len(snaps)
        if total_found == 0:
            await interaction.response.edit_message(
                content=tr(
                    lang,
                    f"🔍 資料庫暫未收錄符合「`{q}`」的學校校曆。\n"
                    "👇 可直接點下方 **「📥 貼校曆 JSON」** 或 **「📋 校曆 Prompt」**，成為本校第一位建檔同學！",
                    f"🔍 No saved school calendars found matching `{q}`.\n"
                    "👇 Tap **`📥 Paste Cal JSON`** or **`📋 Cal Prompt`** below to be the first to contribute your school!",
                ),
                embed=None,
                view=CalendarLibraryView(self.db, self.cooldowns, self.user_id),
            )
            return
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"🏫 找到 `{total_found}` 份相關學校校曆（校曆目錄 `{len(dir_matches)}` 間 · 校曆快照 `{len(snaps)}` 份），請從下方下拉選單點選一秒綁定：",
                f"🏫 Found `{total_found}` matching calendar(s) (`{len(dir_matches)}` directory schools · `{len(snaps)}` snapshot(s)) — pick one below to bind instantly:",
            ),
            embed=None,
            view=CalendarSnapshotPickerView(
                self.db,
                self.cooldowns,
                self.user_id,
                snaps,
                ics_schools=dir_matches,
            ),
        )


class PasteCalendarJsonModal(discord.ui.Modal):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(title=tr(lang, "📥 貼上校曆 AI JSON（含星期交叉校驗）", "📥 Paste Calendar JSON")[:45])
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.lang = lang

        self.json_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            placeholder='{"school_name": "Example School", "academic_year": "2026-27", "weekday_checks": [...]}',
            required=True,
            max_length=4000,
        )
        self.source_url_input = discord.ui.TextInput(
            placeholder="https://www.yourschool.edu.hk/school-calendar.pdf",
            required=False,
            max_length=400,
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "貼上校曆 JSON（支援 ```json 程式碼框）", "Paste Calendar JSON (supports ```json)")[:45],
                component=self.json_input,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "學校官網校曆頁／PDF 連結（選填）", "School Calendar Page / PDF URL (Optional)")[:45],
                component=self.source_url_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        res = validate_calendar_json_with_weekday_crosscheck(
            self.json_input.value,
            default_source_url=self.source_url_input.value,
        )
        if not res["ok"]:
            err_msg = to_zh_hans(res["error"]) if lang == "zh-Hans" else res["error"]
            if len((self.json_input.value or "").strip()) >= 3900:
                err_msg += tr(
                    lang,
                    "\n\n⚠️ **偵測到貼入內容已達 Discord 彈窗 4000 字上限（極可能已被截斷）！**\n"
                    "👉 請叫 AI 重新輸出成 **「單行緊湊 JSON（無換行無縮進）」** 再貼上。",
                    "\n\n⚠️ **Input reached Discord's 4000-character modal limit (likely truncated)!**\n"
                    "👉 Ask the AI to output **minified single-line JSON (no spaces/newlines)** and paste again.",
                )
            await interaction.response.send_message(err_msg, ephemeral=True)
            return

        draft = res["draft"]
        existing = self.db.find_snapshot_by_exact_source(
            source_url=draft["source_url"],
            academic_year=draft["academic_year"],
        )
        preview = build_snapshot_preview_text(
            draft,
            warnings=res["warnings"],
            checked_weekdays=res["checked_weekdays"],
            lang=lang,
        )
        await interaction.response.edit_message(
            content=preview,
            embed=None,
            view=SnapshotPreviewConfirmView(
                self.db,
                self.cooldowns,
                self.user_id,
                draft,
                existing_match=existing,
            ),
        )


class ShareCodeRedeemModal(discord.ui.Modal):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(title=tr(lang, "🔗 輸入同班 10 秒分享碼", "🔗 Redeem Classmate Share Code")[:45])
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.lang = lang

        self.code_input = discord.ui.TextInput(
            placeholder=tr(lang, "例如：HK-7F3K9A", "e.g. HK-7F3K9A"),
            required=True,
            max_length=20,
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "貼上同班同學分享給你的代碼", "Paste the share code from your classmate")[:45],
                component=self.code_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        redeemed = self.db.redeem_share_code(self.code_input.value)
        if redeemed is None:
            await interaction.response.send_message(
                tr(
                    lang,
                    "⚠️ 找不到這個分享碼，或該分享碼已過期／已被刪除。",
                    "⚠️ Share code not found, expired, or revoked.",
                ),
                ephemeral=True,
            )
            return

        payload = redeemed["payload"]
        template = payload.get("template") or {}
        school_key = redeemed["school_key"] or None
        _, needs_picker = apply_template_to_user(self.db, self.user_id, template, school_key=school_key)

        if needs_picker:
            await interaction.response.edit_message(
                content=tr(
                    lang,
                    f"✅ **成功套用分享碼 `{redeemed['code']}`**（已複製學校校曆＋全班課表框架）！\n"
                    "👇 請在下方下拉選單點選**你自己的選修科目**，按確認就 10 秒完工啦：",
                    f"✅ **Share code `{redeemed['code']}` applied!** (Copied school calendar & class template)\n"
                    "👇 Choose **your own electives** below and tap Confirm:",
                ),
                embed=None,
                view=ElectivePickerView(self.db, self.user_id, template, self.cooldowns),
            )
        else:
            embed, _ = _dashboard_for_user(self.db, self.user_id)
            await interaction.response.edit_message(
                content=tr(
                    lang,
                    f"✅ **成功套用分享碼 `{redeemed['code']}`**！現在隨時可敲 `/timetable` 查課表啦！",
                    f"✅ **Share code `{redeemed['code']}` applied!** Run `/timetable` anytime to view your schedule!",
                ),
                embed=embed,
                view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
            )


class PasteAiJsonModal(discord.ui.Modal):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(title=tr(lang, "📥 貼上 AI 轉換後的課表 JSON", "📥 Paste Timetable JSON")[:45])
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.lang = lang

        self.json_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            placeholder='{"class_name": "4A", "cycle_length": 6, "grid": {...}}',
            required=True,
            max_length=4000,
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "貼上 JSON（支援直接貼入 ```json 程式碼框）", "Paste JSON (supports ```json code blocks)")[:45],
                component=self.json_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        parsed = parse_ai_json_timetable(self.json_input.value)
        if not parsed["ok"]:
            raw_err = to_zh_hans(parsed["error"]) if lang == "zh-Hans" else parsed["error"]
            err_msg = tr(lang, f"⚠️ **JSON 匯入失敗**：{raw_err}", f"⚠️ **JSON import failed**: {raw_err}")
            if len((self.json_input.value or "").strip()) >= 3900:
                err_msg += tr(
                    lang,
                    "\n\n⚠️ **偵測到貼入內容已達 Discord 彈窗 4000 字上限（後半段已被截斷）！**\n"
                    "👉 請二選一解決：\n"
                    "1️⃣ 請 AI 將這份 JSON **壓縮成單行無換行格式** 再貼入（可省約 1/3 字數）；\n"
                    "2️⃣ 存成 `.json` 檔改點 **「📄 上傳 PDF」** 在彈窗直接上傳（同時支援 `.pdf` 與 `.json`，無 4000 字限制）！",
                    "\n\n⚠️ **Input hit Discord's 4000-character limit (truncated)!**\n"
                    "👉 Two easy fixes:\n"
                    "1️⃣ Ask the AI to output **minified single-line JSON** and paste again; or\n"
                    "2️⃣ Save it as a `.json` file and upload it via **`📄 Upload PDF`** (no character limit)!",
                )
            await interaction.response.send_message(
                err_msg,
                ephemeral=True,
            )
            return

        template = parsed["template"]
        _, needs_picker = apply_template_to_user(self.db, self.user_id, template)
        if needs_picker:
            await interaction.response.edit_message(
                content=tr(
                    lang,
                    "✅ **JSON 課表格式驗證成功！**\n👇 偵測到選修組別，請點選你的個人選修科目：",
                    "✅ **Timetable JSON validated!**\n👇 Elective groups detected — pick your personal electives below:",
                ),
                embed=None,
                view=ElectivePickerView(self.db, self.user_id, template, self.cooldowns),
            )
        else:
            embed, _ = _dashboard_for_user(self.db, self.user_id)
            await interaction.response.edit_message(
                content=tr(
                    lang,
                    "✅ **個人 JSON 課表匯入成功！** 隨時敲 `/timetable` 即可使用。",
                    "✅ **Timetable JSON imported!** Run `/timetable` anytime.",
                ),
                embed=embed,
                view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
            )


class UploadTimetablePdfModal(discord.ui.Modal):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(
            title=tr(lang, "📄 上傳班別課表 PDF（本地免費解析）", "📄 Upload Timetable PDF / JSON")[:45]
        )
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.lang = lang
        self.pdf_upload = discord.ui.FileUpload(min_values=1, max_values=1, required=True)
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "選擇班別課表 PDF（亦支援 .json 檔案）", "Select Timetable PDF (also accepts .json)")[:45],
                description=tr(
                    lang,
                    "上限 2 MB；PDF 採本地 pdfplumber 零 AI 費用自動辨識每節時間與選修組別",
                    "Max 2 MB; local pdfplumber extracts periods, bell times & electives at zero AI cost",
                )[:100],
                component=self.pdf_upload,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        files = self.pdf_upload.values
        if not files:
            await interaction.response.send_message(
                tr(
                    lang,
                    "⚠️ 請先選擇一個課表 `.pdf`（或 `.json`）檔案再送出哦！",
                    "⚠️ Please select a `.pdf` (or `.json`) timetable file first!",
                ),
                ephemeral=True,
            )
            return

        att = files[0]
        fname = (getattr(att, "filename", "") or "").lower()
        ctype = (getattr(att, "content_type", "") or "").split(";", 1)[0].strip().lower()
        size = int(getattr(att, "size", 0) or 0)
        is_ephemeral = getattr(interaction, "guild", None) is not None

        if fname.endswith(".json") or ctype == "application/json":
            if size > MAX_JSON_BYTES:
                await interaction.response.send_message(
                    tr(
                        lang,
                        "⚠️ JSON 檔案超過 `512 KB` 上限，請確認沒有貼入多餘內容。",
                        "⚠️ JSON file exceeds the `512 KB` limit.",
                    ),
                    ephemeral=True,
                )
                return
            await interaction.response.defer(ephemeral=is_ephemeral, thinking=True)
            raw_txt = (await att.read()).decode("utf-8", errors="replace")
            parsed = parse_ai_json_timetable(raw_txt)
            if not parsed["ok"]:
                err_s = to_zh_hans(parsed["error"]) if lang == "zh-Hans" else parsed["error"]
                await _finish_deferred_response(
                    interaction,
                    content=tr(lang, f"⚠️ **JSON 匯入失敗**：{err_s}", f"⚠️ **JSON import failed**: {err_s}"),
                    embed=None,
                    view=TimetableMenuView(self.db, self.cooldowns, self.user_id),
                )
                return
            tpl = parsed["template"]
            _, needs_picker = apply_template_to_user(self.db, self.user_id, tpl)
            if needs_picker:
                await _finish_deferred_response(
                    interaction,
                    content=tr(
                        lang,
                        "✅ **JSON 課表匯入成功！**\n👇 偵測到選修組別，請點選你的個人選修科目：",
                        "✅ **Timetable JSON imported!**\n👇 Elective groups detected — pick your personal electives below:",
                    ),
                    embed=None,
                    view=ElectivePickerView(self.db, self.user_id, tpl, self.cooldowns),
                )
            else:
                embed, _ = _dashboard_for_user(self.db, self.user_id)
                await _finish_deferred_response(
                    interaction,
                    content=tr(
                        lang,
                        "✅ **個人 JSON 課表匯入成功！** 隨時敲 `/timetable` 即可使用。",
                        "✅ **Timetable JSON imported!** Run `/timetable` anytime.",
                    ),
                    embed=embed,
                    view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
                )
            return

        if fname.endswith((".png", ".jpg", ".jpeg", ".webp", ".heic", ".gif")) or ctype.startswith("image/"):
            await interaction.response.send_message(
                tr(
                    lang,
                    "ℹ️ **截圖／照片無法由本地 `pdfplumber` 直接讀表哦！**\n"
                    "👉 請點 **「📋 AI Prompt」** 複製指令連同課表圖片丟給任意免費 AI，再點 **「📥 貼課表 JSON」** 貼回匯入！",
                    "ℹ️ **Screenshots/photos cannot be read by local `pdfplumber`.**\n"
                    "👉 Tap **`📋 AI Prompt`**, send the prompt + photo to any free AI, then tap **`📥 Paste JSON`** to import!",
                ),
                ephemeral=True,
            )
            return

        wait_s = self.cooldowns.check_and_touch(self.user_id, "pdf_parse", 12.0)
        if wait_s > 0:
            await interaction.response.send_message(
                tr(lang, f"⏳ 請 `{wait_s}` 秒後再上傳 PDF。", f"⏳ Please wait `{wait_s}`s before uploading another PDF."),
                ephemeral=True,
            )
            return
        if size > MAX_PDF_BYTES:
            await interaction.response.send_message(
                tr(
                    lang,
                    "⚠️ PDF 檔案超過 `2 MB` 上限，請只匯出課表那一頁再上傳！",
                    "⚠️ PDF exceeds the `2 MB` limit. Please export only the timetable page.",
                ),
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=is_ephemeral, thinking=True)
        raw_bytes = await att.read()
        parsed = await asyncio.to_thread(parse_timetable_pdf, raw_bytes)
        if not parsed["ok"]:
            err_s = to_zh_hans(parsed["error"]) if lang == "zh-Hans" else parsed["error"]
            await _finish_deferred_response(
                interaction,
                content=tr(lang, f"⚠️ **PDF 解析未完整**：\n{err_s}", f"⚠️ **PDF parsing incomplete**:\n{err_s}"),
                embed=None,
                view=TimetableMenuView(self.db, self.cooldowns, self.user_id),
            )
            return

        tpl = parsed["template"]
        _, needs_picker = apply_template_to_user(self.db, self.user_id, tpl)
        warns = [to_zh_hans(w) if lang == "zh-Hans" else w for w in (parsed.get("warnings") or [])]
        warn_txt = ("\n⚠️ " + "\n⚠️ ".join(warns)) if warns else ""
        if needs_picker:
            await _finish_deferred_response(
                interaction,
                content=tr(
                    lang,
                    f"✅ **PDF 課表解析成功！**（識別出 `{len(tpl['grid'])}` 個循環日、共 `{len(tpl['elective_groups'])}` 組選修）{warn_txt}\n"
                    "👇 請點選你的個人選修科目：",
                    f"✅ **PDF parsed!** (Detected `{len(tpl['grid'])}` days & `{len(tpl['elective_groups'])}` elective groups){warn_txt}\n"
                    "👇 Pick your personal electives below:",
                ),
                embed=None,
                view=ElectivePickerView(self.db, self.user_id, tpl, self.cooldowns),
            )
        else:
            embed, _ = _dashboard_for_user(self.db, self.user_id)
            await _finish_deferred_response(
                interaction,
                content=tr(
                    lang,
                    f"✅ **PDF 課表匯入成功！**（識別出 `{len(tpl['grid'])}` 個循環日）{warn_txt}",
                    f"✅ **PDF timetable imported!** (Detected `{len(tpl['grid'])}` timetable days){warn_txt}",
                ),
                embed=embed,
                view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
            )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        _LOGGER.exception("UploadTimetablePdfModal failed: %s", error)
        lang = _user_lang(self.db, self.user_id)
        msg = tr(
            lang,
            f"⚠️ **讀取課表檔案時發生未預期錯誤**：`{type(error).__name__}: {error}`\n請稍後再試，或改點「📋 AI Prompt」／「📥 貼課表 JSON」匯入。",
            f"⚠️ **Unexpected error reading file**: `{type(error).__name__}: {error}`\nPlease retry, or use `📋 AI Prompt` / `📥 Paste JSON`.",
        )
        is_ephemeral = getattr(interaction, "guild", None) is not None
        try:
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=is_ephemeral)
            else:
                await interaction.response.send_message(msg, ephemeral=is_ephemeral)
        except discord.HTTPException:
            pass


class CalibrationModal(discord.ui.Modal):
    def __init__(
        self,
        db: TimetableDB,
        user_id: str,
        *,
        cooldowns: CooldownManager | None = None,
        from_setup: bool = False,
    ) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(
            title=tr(lang, "🌀 颱風 / 黑雨後手動校準 Day", "🌀 Typhoon / Rainstorm Calibration")[:45]
        )
        self.db = db
        self.user_id = str(user_id)
        self.cooldowns = cooldowns or CooldownManager()
        self.from_setup = from_setup
        self.lang = lang
        user = db.get_user(self.user_id)
        school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
        cal_mode = (school or {}).get("calendar_mode", "offline")
        if cal_mode == "odd_even":
            actual_label = tr(lang, "指定日期實際上是哪一週？（Week A / B）", "Actual Week on Date (Week A / B)")[:45]
            actual_placeholder = tr(lang, "例如：Week A 或 Week B（單周 / 雙周）", "e.g. Week A or Week B")
        else:
            actual_label = tr(lang, "指定日期實際上是 Day 幾？（填數字）", "Actual Cycle Day Number (e.g. 3)")[:45]
            actual_placeholder = tr(lang, "例如：3", "e.g. 3")

        self.actual_day = discord.ui.TextInput(
            placeholder=actual_placeholder,
            required=True,
            max_length=12,
        )
        self.anchor_date = discord.ui.TextInput(
            default=get_local_now().date().isoformat(),
            placeholder=tr(lang, "YYYY-MM-DD（預設今天）", "YYYY-MM-DD (default today)"),
            required=True,
            max_length=10,
        )
        self.suspended_dates = discord.ui.TextInput(
            placeholder=tr(lang, "例如：2026-09-02 或 2026-09-02..2026-09-03", "e.g. 2026-09-02 or 2026-09-02..2026-09-03"),
            required=False,
            max_length=120,
        )
        self.add_item(discord.ui.Label(text=actual_label, component=self.actual_day))
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "校準生效日期（預設今天，YYYY-MM-DD）", "Effective Date (default today, YYYY-MM-DD)")[:45],
                component=self.anchor_date,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "停課／八號風球日期（選填，支援區間）", "Suspended / Typhoon Dates (Optional)")[:45],
                component=self.suspended_dates,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        user = self.db.get_user(self.user_id)
        if user is None:
            await interaction.response.send_message(
                tr(lang, "請先執行 `/setup` 建立課表後再校準哦！", "Please run `/setup` first before calibrating!"),
                ephemeral=True,
            )
            return
        school = self.db.get_school(user["school_key"]) if user.get("school_key") else None
        cal_mode = (school or {}).get("calendar_mode", "offline")
        cycle_len = int((school or {}).get("cycle_length") or len(user.get("cycle_days") or {}) or 6)

        try:
            raw_val = self.actual_day.value.strip()
            a_date = parse_flexible_date(self.anchor_date.value.strip()).isoformat()
            susp_ranges = parse_date_ranges_text(self.suspended_dates.value, strict=True)
            susp_dates = expand_date_ranges(susp_ranges)
            if a_date in susp_dates:
                raise ValueError(
                    tr(
                        lang,
                        f"校準生效日 {a_date} 不能同時列為停課日哦（請將校準生效日設為復課當天）！",
                        f"Effective date {a_date} cannot also be in suspended dates (use the day classes resume)!",
                    )
                )

            anchor_week = ""
            if cal_mode == "odd_even":
                try:
                    anchor_week = normalize_week_parity(raw_val)
                    d_val = 1 if anchor_week == "A" else 6
                except ValueError:
                    if raw_val.isdigit() and 3 <= int(raw_val) <= 10:
                        d_val = int(raw_val)
                        anchor_week = "A" if d_val <= 5 else "B"
                    else:
                        raise
            else:
                d_val = int(raw_val)
                if not (1 <= d_val <= cycle_len):
                    raise ValueError(
                        tr(lang, f"Day 必須介於 1 到 {cycle_len} 之間。", f"Day must be between 1 and {cycle_len}.")
                    )
        except ValueError as err:
            await interaction.response.send_message(
                tr(lang, f"⚠️ 格式有誤：{err}", f"⚠️ Invalid format: {err}"),
                ephemeral=True,
            )
            return

        cal_payload: dict[str, Any] = {
            "anchor_date": a_date,
            "anchor_day": d_val,
            "cycle_length": cycle_len,
            "suspended_dates": susp_dates,
            "note": "manual_calibration",
        }
        if anchor_week:
            cal_payload["anchor_week"] = anchor_week
        self.db.update_user_calibration(self.user_id, cal_payload)
        label_txt = f"Week {anchor_week}" if anchor_week else f"Day {d_val}"
        if self.from_setup:
            embed, _ = _dashboard_for_user(self.db, self.user_id)
            await interaction.response.edit_message(
                content=tr(
                    lang,
                    f"🌀 **已校準完成！** 自 `{a_date}` 起按 `{label_txt}` 推算。",
                    f"🌀 **Calibration saved!** Counting from `{a_date}` as `{label_txt}`.",
                ),
                embed=embed,
                view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
            )
            return
        reset_label = (
            tr(lang, "恢復跟隨官網校曆", "Reset to Live .ics")
            if cal_mode == "ics"
            else tr(lang, "恢復原始基準", "Reset to Original Anchor")
        )
        await interaction.response.send_message(
            tr(
                lang,
                f"🌀 **已校準完成！** 自 `{a_date}` 起按 `{label_txt}` 推算。\n💡 以後隨時可用 `/calibrate` 點「{reset_label}」還原！",
                f"🌀 **Calibration saved!** Counting from `{a_date}` as `{label_txt}`.\n💡 Run `/calibrate` → `{reset_label}` anytime to revert!",
            ),
            ephemeral=True,
        )


# ==================== Secondary Views ====================


class AiTrackBView(discord.ui.View):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        super().__init__(timeout=1800)
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.lang = _user_lang(db, self.user_id)
        self.paste_json_btn.label = tr(self.lang, "📥 貼上 AI 轉好的 JSON 匯入", "📥 Paste AI JSON")
        self.back_btn.label = tr(self.lang, "⬅️ 返回設定主頁", "⬅️ Back to Home")

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(
                tr(
                    self.lang,
                    "這是另一位同學的私人設定精靈，請自行輸入 `/setup` 開啟哦！",
                    "This setup wizard belongs to another user. Run `/setup` to open yours!",
                ),
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="📥 貼上 AI 轉好的 JSON 匯入", style=discord.ButtonStyle.success)
    async def paste_json_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(PasteAiJsonModal(self.db, self.cooldowns, self.user_id))

    @discord.ui.button(label="⬅️ 返回設定主頁", style=discord.ButtonStyle.secondary)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )


def format_date_ranges_text(ranges: list[dict[str, str]] | None) -> str:
    """Format stored [{start, end, label}] ranges back into editable modal text lines."""
    lines: list[str] = []
    for r in ranges or []:
        s = str(r.get("start") or "").strip()
        e = str(r.get("end") or s).strip()
        lbl = str(r.get("label") or "").strip()
        if not s:
            continue
        span = f"{s}..{e}" if (e and e != s) else s
        lines.append(f"{span} {lbl}".strip())
    return "\n".join(lines)


class EditOfflineEventsModal(discord.ui.Modal):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(title=tr(lang, "✏️ 編輯學校假期・考試・壓縮日", "✏️ Edit Holidays, Exams & Compressed")[:45])
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.lang = lang
        user = db.get_user(self.user_id)
        school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
        off_cfg = (school or {}).get("offline_config") or {}

        self.holidays_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            default=format_date_ranges_text(off_cfg.get("holidays"))[:600],
            placeholder=tr(
                lang,
                "例如：2026-12-21..2027-01-01 聖誕假期\n2027-02-02 旅行日",
                "e.g. 2026-12-21..2027-01-01 Christmas\n2027-02-02 School Picnic",
            ),
            required=False,
            max_length=600,
        )
        self.exams_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            default=format_date_ranges_text(off_cfg.get("exams"))[:600],
            placeholder=tr(
                lang,
                "例如：2027-01-04..2027-01-15 上學期考試",
                "e.g. 2027-01-04..2027-01-15 First Term Exam",
            ),
            required=False,
            max_length=600,
        )
        self.compressed_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            default=format_date_ranges_text(off_cfg.get("compressed"))[:600],
            placeholder=tr(
                lang,
                "例如：2026-12-18 聖誕聯歡壓縮課表",
                "e.g. 2026-12-18 Christmas Party Half-Day",
            ),
            required=False,
            max_length=600,
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "學校假期／陸運會等停課日（換行或逗號分隔）", "School Holidays / Sports Days")[:45],
                component=self.holidays_input,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "考試周日期（選填；考試期間不順延循環日）", "Exam Dates (Optional; pauses cycle)")[:45],
                component=self.exams_input,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "壓縮時間表日期（選填；套用壓縮鐘點）", "Compressed Timetable Dates (Optional)")[:45],
                component=self.compressed_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        user = self.db.get_user(self.user_id)
        school = self.db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
        if school is None or school.get("calendar_mode") not in ("offline", "odd_even", "weekly"):
            await interaction.response.send_message(
                tr(
                    lang,
                    "⚠️ 僅離線循環、單雙周或小學固定週校曆支援直接編輯假期與考試日哦。",
                    "⚠️ Direct holiday/exam editing is only for Cycle Day, Odd/Even, or Weekly calendars.",
                ),
                ephemeral=True,
            )
            return
        try:
            holidays_list = parse_date_ranges_text(
                self.holidays_input.value, default_label=tr(lang, "學校假期", "School Holiday"), strict=True
            )
            exams_list = parse_date_ranges_text(
                self.exams_input.value, default_label=tr(lang, "考試日", "Exam Day"), strict=True
            )
            compressed_list = parse_date_ranges_text(
                self.compressed_input.value, default_label=tr(lang, "壓縮時間表", "Compressed Timetable"), strict=True
            )
        except ValueError as err:
            await interaction.response.send_message(
                tr(lang, f"⚠️ 日期格式有誤：{err}", f"⚠️ Invalid date format: {err}"),
                ephemeral=True,
            )
            return

        off_cfg = dict(school.get("offline_config") or {})
        off_cfg["holidays"] = holidays_list
        off_cfg["exams"] = exams_list
        off_cfg["compressed"] = compressed_list
        self.db.upsert_school(
            school_key=school["school_key"],
            name=school["name"],
            short_name=school["short_name"],
            calendar_mode=school["calendar_mode"],
            cycle_length=int(school["cycle_length"]),
            offline_config=off_cfg,
        )
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"✅ **校曆特別日程已更新！**（學校假期 `{len(holidays_list)}` 段 · 考試 `{len(exams_list)}` 段 · 壓縮時間表 `{len(compressed_list)}` 段）",
                f"✅ **Special dates updated!** (`{len(holidays_list)}` holidays · `{len(exams_list)}` exams · `{len(compressed_list)}` compressed)",
            ),
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )


def _editor_day_list_and_mode(db: TimetableDB, user: dict[str, Any] | None) -> tuple[list[int], str]:
    school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
    cal_mode = (school or {}).get("calendar_mode", "offline")
    cycle_days = (user or {}).get("cycle_days") or {}
    day_nums = {int(k) for k in cycle_days.keys() if str(k).isdigit() and 1 <= int(k) <= 14}
    default_len = 5 if cal_mode == "weekly" else (10 if cal_mode == "odd_even" else max(day_nums, default=6))
    c_len = int((school or {}).get("cycle_length") or default_len)
    day_nums.update(range(1, min(max(c_len, 1), 14) + 1))
    return sorted(day_nums), cal_mode


def _build_day_editor_embed(
    db: TimetableDB,
    user_id: str,
    day_num: int,
) -> tuple[discord.Embed, list[int], str]:
    """Build live visual preview embed for a single Day inside EditTimetableView."""
    user = db.get_user(user_id)
    lang = normalize_lang((user or {}).get("language"))
    days, cal_mode = _editor_day_list_and_mode(db, user)
    if day_num not in days and days:
        day_num = days[0]

    slot_label = format_cycle_slot_label(day_num, cal_mode, lang=lang) or f"Day {day_num}"
    cycle_days = (user or {}).get("cycle_days") or {}
    lessons = sorted(
        (dict(it) for it in (cycle_days.get(str(day_num)) or [])),
        key=lambda x: int(x.get("period", 0)),
    )
    subjects_cfg = merge_subject_metadata((user or {}).get("subjects"))
    bell_reg = (((user or {}).get("bell_schedule") or {}).get("regular") or {}).get("periods") or {}
    homeroom = str((user or {}).get("homeroom") or "")

    lines: list[str] = []
    for item in lessons:
        p = int(item.get("period", 0))
        t_str = str(bell_reg.get(str(p)) or item.get("time") or "")
        subj = str(item.get("subject") or "")
        meta = lookup_subject_meta(subj, subjects_cfg, lang=lang)
        zh = str(meta.get("name") or "")
        emoji = str(meta.get("emoji") or "📘")
        room = str(item.get("room") or "")
        teacher = str(item.get("teacher") or "")
        p_badge = f"P{p} {t_str}" if t_str else f"P{p}"
        zh_part = f" {zh}" if zh and zh.upper() != subj.upper() else ""
        room_badge = f" · **`📍{room}`**" if (room and homeroom and room != homeroom) else (f" · `{room}`" if room else "")
        teacher_part = f" · {teacher}" if teacher else ""
        lines.append(f"`{p_badge}` {emoji} **{subj}**{zh_part}{room_badge}{teacher_part}")

    tip_txt = str(((user or {}).get("day_tips") or {}).get(str(day_num)) or "").strip()
    auto_tip_txt = build_auto_day_reminders(lessons, lang=lang)
    body = "\n".join(lines) if lines else tr(
        lang,
        "*(這一天目前尚未排課，可點下方「➕ 新增節次」加入課堂)*",
        "*(No lessons yet — tap `➕ Add` below to add a period)*",
    )
    if tip_txt:
        tip_s = to_zh_hans(tip_txt) if lang == "zh-Hans" else tip_txt
        tip_block = tr(lang, f"\n\n💡 **本日自訂小提醒**：{tip_s}", f"\n\n💡 **Custom Reminder**: {tip_s}")
    elif auto_tip_txt:
        tip_block = tr(lang, f"\n\n💡 **系統自動提醒**：\n{auto_tip_txt}", f"\n\n💡 **Auto Reminders**:\n{auto_tip_txt}")
    else:
        tip_block = tr(
            lang,
            "\n\n💡 **本日小提醒**：*（未設定，點下方「💡 本日提醒」新增）*",
            "\n\n💡 **Reminder**: *(Not set — tap `💡 Day Tip` below)*",
        )

    embed = discord.Embed(
        title=tr(lang, f"📝 課表微調 — {slot_label}（共 {len(lessons)} 節）", f"📝 Edit Timetable — {slot_label} ({len(lessons)} periods)"),
        description=f"{body}{tip_block}"[:3500],
        color=0x5865F2,
    )
    embed.set_footer(
        text=tr(
            lang,
            "👆 第 1 排切 Day · 第 2 排點任一節即預填修改（連續改多節不跳離）",
            "👆 Row 1 switches Day · Row 2 taps any period to pre-fill & edit in place",
        )
    )
    return embed, days, cal_mode


def _normalize_subject_code(raw: str) -> str:
    txt = (raw or "").strip()
    if re.fullmatch(r"[A-Za-z0-9._/-]{1,12}", txt):
        return txt.upper()
    return txt


class EditLessonDetailModal(discord.ui.Modal):
    """Pre-filled modal for editing or deleting a single selected lesson period."""

    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager,
        user_id: str,
        *,
        day_num: int,
        period_num: int,
    ) -> None:
        user = db.get_user(str(user_id))
        lang = normalize_lang((user or {}).get("language"))
        _, cal_mode = _editor_day_list_and_mode(db, user)
        slot_label = format_cycle_slot_label(day_num, cal_mode, lang=lang) or f"Day {day_num}"
        super().__init__(
            title=tr(lang, f"✏️ 修改 {slot_label} P{period_num}", f"✏️ Edit {slot_label} P{period_num}")[:45]
        )
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.day_num = int(day_num)
        self.period_num = int(period_num)
        self.slot_label = slot_label
        self.lang = lang

        day_list = ((user or {}).get("cycle_days") or {}).get(str(self.day_num)) or []
        cur = next((it for it in day_list if int(it.get("period", -1)) == self.period_num), {})

        self.subject_input = discord.ui.TextInput(
            default=str(cur.get("subject") or ""),
            placeholder=tr(lang, "例如：CHEM、ENG 或 中文（留空＝刪除此節）", "e.g. CHEM, ENG, or MATH (leave blank to delete)"),
            required=False,
            max_length=32,
        )
        self.teacher_input = discord.ui.TextInput(
            default=str(cur.get("teacher") or ""),
            placeholder=tr(lang, "例如：T05（選填，留空則不顯示老師）", "e.g. T05 (optional)"),
            required=False,
            max_length=24,
        )
        self.room_input = discord.ui.TextInput(
            default=str(cur.get("room") or ""),
            placeholder=tr(lang, "例如：C.LAB 或 R301（選填，留空則不顯示課室）", "e.g. C.LAB or R301 (optional)"),
            required=False,
            max_length=24,
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "科目代碼或名稱", "Subject Code or Name")[:45],
                description=tr(lang, "留空並按送出即可刪除此節（設為空堂）", "Leave blank and submit to delete this period")[:100],
                component=self.subject_input,
            )
        )
        self.add_item(discord.ui.Label(text=tr(lang, "任教老師（選填）", "Teacher (Optional)")[:45], component=self.teacher_input))
        self.add_item(discord.ui.Label(text=tr(lang, "上課課室（選填）", "Room (Optional)")[:45], component=self.room_input))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        user = self.db.get_user(self.user_id)
        if user is None:
            await interaction.response.send_message(
                tr(lang, "請先匯入課表後再微調哦！", "Please import your timetable first!"),
                ephemeral=True,
            )
            return

        day_key = str(self.day_num)
        cycle_days = {str(k): list(v) for k, v in (user.get("cycle_days") or {}).items()}
        day_list = [dict(it) for it in cycle_days.get(day_key, [])]
        existing_idx = next((i for i, it in enumerate(day_list) if int(it.get("period", -1)) == self.period_num), None)

        subj_raw = self.subject_input.value.strip()
        if not subj_raw:
            if existing_idx is not None:
                day_list.pop(existing_idx)
                cycle_days[day_key] = day_list
                self.db.upsert_user(self.user_id, cycle_days=cycle_days)
                msg = tr(
                    lang,
                    f"🗑️ **已刪除 `{self.slot_label} P{self.period_num}`**（設為空堂）。",
                    f"🗑️ **Deleted `{self.slot_label} P{self.period_num}`** (now a free period).",
                )
            else:
                msg = tr(
                    lang,
                    f"ℹ️ `{self.slot_label} P{self.period_num}` 本來就沒有排課哦。",
                    f"ℹ️ `{self.slot_label} P{self.period_num}` was already empty.",
                )
        else:
            existing_item = day_list[existing_idx] if existing_idx is not None else {}
            bell_reg = ((user.get("bell_schedule") or {}).get("regular") or {}).get("periods") or {}
            time_str = str(bell_reg.get(str(self.period_num)) or existing_item.get("time") or "")
            new_entry = {
                "period": self.period_num,
                "time": time_str,
                "subject": _normalize_subject_code(subj_raw),
                "teacher": self.teacher_input.value.strip(),
                "room": self.room_input.value.strip(),
                "note": str(existing_item.get("note") or ""),
            }
            if existing_idx is not None:
                day_list[existing_idx] = new_entry
            else:
                day_list.append(new_entry)
            day_list.sort(key=lambda x: int(x["period"]))
            cycle_days[day_key] = day_list
            self.db.upsert_user(self.user_id, cycle_days=cycle_days)
            detail_parts = [p for p in (new_entry["teacher"], new_entry["room"]) if p]
            if lang == "en":
                detail_s = f" ({' · '.join(detail_parts)})" if detail_parts else ""
            else:
                detail_s = f"（{' · '.join(detail_parts)}）" if detail_parts else ""
            msg = tr(
                lang,
                f"✅ **已更新 `{self.slot_label} P{self.period_num}`**：**{new_entry['subject']}**{detail_s}",
                f"✅ **Updated `{self.slot_label} P{self.period_num}`**: **{new_entry['subject']}**{detail_s}",
            )

        embed, _, _ = _build_day_editor_embed(self.db, self.user_id, self.day_num)
        await interaction.response.edit_message(
            content=msg,
            embed=embed,
            view=EditTimetableView(self.db, self.cooldowns, self.user_id, day_num=self.day_num),
        )


class AddLessonModal(discord.ui.Modal):
    """Modal for adding a new period to the currently viewed Day."""

    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager,
        user_id: str,
        *,
        day_num: int,
    ) -> None:
        user = db.get_user(str(user_id))
        lang = normalize_lang((user or {}).get("language"))
        _, cal_mode = _editor_day_list_and_mode(db, user)
        slot_label = format_cycle_slot_label(day_num, cal_mode, lang=lang) or f"Day {day_num}"
        super().__init__(
            title=tr(lang, f"➕ 在 {slot_label} 新增節次", f"➕ Add Period on {slot_label}")[:45]
        )
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.day_num = int(day_num)
        self.slot_label = slot_label
        self.lang = lang

        day_list = ((user or {}).get("cycle_days") or {}).get(str(self.day_num)) or []
        used_p = {int(it.get("period", 0)) for it in day_list}
        suggested_p = next((p for p in range(1, 17) if p not in used_p), 1)

        self.period_input = discord.ui.TextInput(
            default=str(suggested_p),
            placeholder=tr(lang, "填數字 1–16（例如 3）", "Number 1–16 (e.g. 3)"),
            required=True,
            max_length=3,
        )
        self.subject_input = discord.ui.TextInput(
            placeholder=tr(lang, "例如：CHEM、ENG、MATH 或 自修", "e.g. CHEM, ENG, MATH, or PE"),
            required=True,
            max_length=32,
        )
        self.teacher_input = discord.ui.TextInput(
            placeholder=tr(lang, "例如：T05（選填）", "e.g. T05 (optional)"),
            required=False,
            max_length=24,
        )
        self.room_input = discord.ui.TextInput(
            default=str((user or {}).get("homeroom") or ""),
            placeholder=tr(lang, "例如：C.LAB 或班房（選填）", "e.g. C.LAB or Homeroom (optional)"),
            required=False,
            max_length=24,
        )
        self.add_item(discord.ui.Label(text=tr(lang, "節次編號（1–16）", "Period Number (1–16)")[:45], component=self.period_input))
        self.add_item(discord.ui.Label(text=tr(lang, "科目代碼或名稱", "Subject Code or Name")[:45], component=self.subject_input))
        self.add_item(discord.ui.Label(text=tr(lang, "任教老師（選填）", "Teacher (Optional)")[:45], component=self.teacher_input))
        self.add_item(discord.ui.Label(text=tr(lang, "上課課室（選填）", "Room (Optional)")[:45], component=self.room_input))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        user = self.db.get_user(self.user_id)
        if user is None:
            await interaction.response.send_message(
                tr(lang, "請先匯入課表後再新增節次哦！", "Please import your timetable first!"),
                ephemeral=True,
            )
            return

        raw_p = re.sub(r"^[pP第]\s*|\s*節$", "", self.period_input.value.strip())
        if not raw_p.isdigit() or not (1 <= int(raw_p) <= 16):
            await interaction.response.send_message(
                tr(lang, "⚠️ 節次編號請填 1 到 16 之間的數字哦。", "⚠️ Period number must be between 1 and 16."),
                ephemeral=True,
            )
            return
        p_num = int(raw_p)
        subj = _normalize_subject_code(self.subject_input.value)
        if not subj:
            await interaction.response.send_message(
                tr(lang, "⚠️ 請填寫科目代碼或名稱哦。", "⚠️ Please enter a subject code or name."),
                ephemeral=True,
            )
            return

        day_key = str(self.day_num)
        cycle_days = {str(k): list(v) for k, v in (user.get("cycle_days") or {}).items()}
        day_list = [dict(it) for it in cycle_days.get(day_key, [])]
        existing_idx = next((i for i, it in enumerate(day_list) if int(it.get("period", -1)) == p_num), None)
        bell_reg = ((user.get("bell_schedule") or {}).get("regular") or {}).get("periods") or {}
        time_str = str(bell_reg.get(str(p_num)) or "")
        new_entry = {
            "period": p_num,
            "time": time_str,
            "subject": subj,
            "teacher": self.teacher_input.value.strip(),
            "room": self.room_input.value.strip(),
            "note": "",
        }
        if existing_idx is not None:
            day_list[existing_idx] = new_entry
        else:
            day_list.append(new_entry)
        day_list.sort(key=lambda x: int(x["period"]))
        cycle_days[day_key] = day_list
        self.db.upsert_user(self.user_id, cycle_days=cycle_days)

        detail_parts = [p for p in (new_entry["teacher"], new_entry["room"]) if p]
        if lang == "en":
            detail_s = f" ({' · '.join(detail_parts)})" if detail_parts else ""
        else:
            detail_s = f"（{' · '.join(detail_parts)}）" if detail_parts else ""
        embed, _, _ = _build_day_editor_embed(self.db, self.user_id, self.day_num)
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"✅ **已新增 `{self.slot_label} P{p_num}`**：**{subj}**{detail_s}",
                f"✅ **Added `{self.slot_label} P{p_num}`**: **{subj}**{detail_s}",
            ),
            embed=embed,
            view=EditTimetableView(self.db, self.cooldowns, self.user_id, day_num=self.day_num),
        )


class EditDayTipModal(discord.ui.Modal):
    """Pre-filled modal for editing or clearing the daily reminder tip of a selected Day."""

    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager,
        user_id: str,
        *,
        day_num: int,
    ) -> None:
        user = db.get_user(str(user_id))
        lang = normalize_lang((user or {}).get("language"))
        _, cal_mode = _editor_day_list_and_mode(db, user)
        slot_label = format_cycle_slot_label(day_num, cal_mode, lang=lang) or f"Day {day_num}"
        super().__init__(
            title=tr(lang, f"💡 編輯 {slot_label} 小提醒", f"💡 Edit {slot_label} Reminder")[:45]
        )
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.day_num = int(day_num)
        self.slot_label = slot_label
        self.lang = lang

        cur_tip = str(((user or {}).get("day_tips") or {}).get(str(self.day_num)) or "")
        self.tip_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            default=cur_tip[:200],
            placeholder=tr(
                lang,
                "例如：記得帶體育服、實驗袍或計算機（留空送出即清除）",
                "e.g. Bring PE kit, lab coat, or calculator (leave blank to clear)",
            ),
            required=False,
            max_length=200,
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, f"{slot_label} 課表小提醒", f"{slot_label} Custom Reminder")[:45],
                description=tr(lang, "會顯示在該日課表卡片最下方；留空送出即清除提醒", "Shown at the bottom of that day's card; leave blank to clear")[:100],
                component=self.tip_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        user = self.db.get_user(self.user_id)
        if user is None:
            await interaction.response.send_message(
                tr(lang, "請先匯入課表後再設定提醒哦！", "Please import your timetable first!"),
                ephemeral=True,
            )
            return
        tips = dict(user.get("day_tips") or {})
        val_txt = self.tip_input.value.strip()
        if val_txt:
            tips[str(self.day_num)] = val_txt
            msg = tr(
                lang,
                f"✅ **已更新 `{self.slot_label}` 課表小提醒**：`{val_txt}`",
                f"✅ **Updated `{self.slot_label}` reminder**: `{val_txt}`",
            )
        else:
            tips.pop(str(self.day_num), None)
            msg = tr(
                lang,
                f"🗑️ **已清除 `{self.slot_label}` 的課表小提醒**。",
                f"🗑️ **Cleared custom reminder for `{self.slot_label}`**.",
            )
        self.db.upsert_user(self.user_id, day_tips=tips)
        embed, _, _ = _build_day_editor_embed(self.db, self.user_id, self.day_num)
        await interaction.response.edit_message(
            content=msg,
            embed=embed,
            view=EditTimetableView(self.db, self.cooldowns, self.user_id, day_num=self.day_num),
        )


def build_user_backup_json(user: dict[str, Any]) -> str:
    """Serialize a user's timetable, custom bell schedule, and day tips as re-importable JSON."""
    payload: dict[str, Any] = {
        "class_name": user.get("class_name") or "",
        "homeroom": user.get("homeroom") or "",
        "electives_summary": user.get("electives_summary") or "",
        "cycle_length": len(user.get("cycle_days") or {}) or 6,
        "bell_schedule": user.get("bell_schedule") or {},
        "subjects": user.get("subjects") or {},
        "cycle_days": user.get("cycle_days") or {},
        "day_tips": user.get("day_tips") or {},
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


class CustomBellModal(discord.ui.Modal):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(
            title=tr(lang, "⏱️ 編輯貴校常規與壓縮鐘點", "⏱️ Edit Regular & Compressed Bells")[:45]
        )
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.lang = lang
        user = db.get_user(self.user_id)
        bell = (user or {}).get("bell_schedule") or {}
        reg_periods = (bell.get("regular") or {}).get("periods") or {}
        cmp_periods = (bell.get("compressed") or {}).get("periods") or {}

        self.regular_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            default=format_bell_periods_text(reg_periods)[:600] if reg_periods else "",
            placeholder="08:30-09:15\n09:30-10:15\n10:20-11:05...",
            required=True,
            max_length=600,
        )
        self.compressed_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            default=format_bell_periods_text(cmp_periods)[:600] if cmp_periods else "",
            placeholder="08:15-08:50\n08:50-09:25...",
            required=False,
            max_length=600,
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "常規每節時間（按順序，每行或逗號分隔）", "Regular Period Times (one per line)")[:45],
                component=self.regular_input,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "壓縮每節時間（選填，留空則不設）", "Compressed Period Times (Optional)")[:45],
                component=self.compressed_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        try:
            reg_map = parse_bell_periods_text(self.regular_input.value)
            if not reg_map:
                raise ValueError(
                    tr(
                        lang,
                        "請至少填寫一節常規時間（例如 `08:30-09:15`）。",
                        "Please enter at least one regular period time (e.g. `08:30-09:15`).",
                    )
                )
            cmp_map = parse_bell_periods_text(self.compressed_input.value)
        except ValueError as err:
            await interaction.response.send_message(
                tr(lang, f"⚠️ 時間格式有誤：{err}", f"⚠️ Invalid time format: {err}"),
                ephemeral=True,
            )
            return

        bell = build_bell_schedule_from_periods(reg_map, cmp_map or None)
        user = self.db.get_user(self.user_id)
        raw_tpl = dict((user or {}).get("raw_class_template") or {})
        if raw_tpl:
            raw_tpl["bell_schedule"] = bell
            raw_tpl["bell_from_source"] = True
            self.db.upsert_user(self.user_id, bell_schedule=bell, raw_class_template=raw_tpl)
        else:
            self.db.upsert_user(self.user_id, bell_schedule=bell)

        reg_p = bell["regular"]["periods"]
        sorted_reg = sorted(reg_p.items(), key=lambda x: int(x[0]))
        reg_span = f"{sorted_reg[0][1].split('-')[0]}–{sorted_reg[-1][1].split('-')[1]}"
        cmp_p = (bell.get("compressed") or {}).get("periods") or {}
        if cmp_p:
            sorted_cmp = sorted(cmp_p.items(), key=lambda x: int(x[0]))
            cmp_span = tr(
                lang,
                f" · 壓縮 `{sorted_cmp[0][1].split('-')[0]}–{sorted_cmp[-1][1].split('-')[1]}`",
                f" · Compressed `{sorted_cmp[0][1].split('-')[0]}–{sorted_cmp[-1][1].split('-')[1]}`",
            )
        else:
            cmp_span = ""

        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"⏱️ **已更新貴校鐘點時間表！**（共 `{len(sorted_reg)}` 節 · 常規 `{reg_span}`{cmp_span}）",
                f"⏱️ **Bell schedule updated!** (`{len(sorted_reg)}` periods · Regular `{reg_span}`{cmp_span})",
            ),
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )


class CalibrationView(discord.ui.View):
    def __init__(
        self,
        db: TimetableDB,
        user_id: str,
        cooldowns: CooldownManager | None = None,
        *,
        from_setup: bool = False,
    ) -> None:
        super().__init__(timeout=300)
        self.db = db
        self.user_id = str(user_id)
        self.cooldowns = cooldowns or CooldownManager()
        self.from_setup = from_setup

        user = db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        self.lang = lang
        school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
        cal_mode = (school or {}).get("calendar_mode", "offline")
        has_calibration = bool(user and user.get("calibration"))

        set_day_btn = discord.ui.Button(
            label=(
                tr(lang, "🌀 設定 Week A / B", "🌀 Set Week A / B")
                if cal_mode == "odd_even"
                else tr(lang, "🌀 設定今日為 Day X", "🌀 Set Today's Day X")
            ),
            style=discord.ButtonStyle.primary,
            row=0,
        )
        set_day_btn.callback = self._on_set_day  # type: ignore[method-assign]
        self.add_item(set_day_btn)

        if has_calibration:
            reset_btn = discord.ui.Button(
                label=(
                    tr(lang, "🔄 恢復跟隨官網校曆", "🔄 Reset to Live .ics")
                    if cal_mode == "ics"
                    else tr(lang, "🔄 恢復原始基準", "🔄 Reset Anchor")
                ),
                style=discord.ButtonStyle.secondary,
                row=0,
            )
            reset_btn.callback = self._on_reset  # type: ignore[method-assign]
            self.add_item(reset_btn)

        if from_setup:
            back_btn = discord.ui.Button(
                label=tr(lang, "⬅️ 返回設定主頁", "⬅️ Back to Home"),
                style=discord.ButtonStyle.secondary,
                row=1,
            )
            back_btn.callback = self._back_to_setup  # type: ignore[method-assign]
            self.add_item(back_btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(
                tr(self.lang, "只有本人可以操作哦。", "Only the owner can use this."),
                ephemeral=True,
            )
            return False
        return True

    async def _back_to_setup(self, interaction: discord.Interaction) -> None:
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )

    async def _on_set_day(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            CalibrationModal(self.db, self.user_id, cooldowns=self.cooldowns, from_setup=self.from_setup)
        )

    async def _on_reset(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        self.db.update_user_calibration(self.user_id, None)
        msg = tr(lang, "✅ 已清除手動覆蓋，恢復跟隨學校原校曆！", "✅ Manual calibration cleared — back to original school calendar!")
        if self.from_setup:
            embed, _ = _dashboard_for_user(self.db, self.user_id)
            await interaction.response.edit_message(
                content=msg,
                embed=embed,
                view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
            )
        else:
            await interaction.response.edit_message(
                content=msg,
                embed=None,
                view=CalibrationView(self.db, self.user_id, self.cooldowns, from_setup=False),
            )


class ConfirmDeleteView(discord.ui.View):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        super().__init__(timeout=120)
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.lang = _user_lang(db, self.user_id)
        self.confirm_delete_btn.label = tr(self.lang, "⚠️ 確認徹底刪除我的全部資料", "⚠️ Permanently Delete All My Data")
        self.cancel_btn.label = tr(self.lang, "取消", "Cancel")

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(
                tr(self.lang, "只有本人可以操作自己的資料設定哦。", "Only the owner can manage their data."),
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="⚠️ 確認徹底刪除我的全部資料", style=discord.ButtonStyle.danger)
    async def confirm_delete_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        lang = _user_lang(self.db, self.user_id)
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(
                tr(lang, "只有本人可以刪除自己的資料哦。", "Only the owner can delete their data."),
                ephemeral=True,
            )
            return
        stats = self.db.delete_user_data(self.user_id, delete_created_share_codes=True)
        await interaction.response.edit_message(
            content=tr(
                lang,
                "🗑️ **你的全部個人資料已從資料庫徹底清除！**\n"
                f"- 已移除個人課表：`{stats['deleted_users']}` 筆\n"
                f"- 已撤銷你建立的分享碼：`{stats['deleted_share_codes']}` 個\n"
                f"- 已清理孤立學校快取：`{stats['cleaned_orphan_schools']}` 間\n\n"
                "隨時想重新使用，再敲 `/setup` 就好！",
                "🗑️ **All your personal data has been permanently deleted!**\n"
                f"- Removed timetable profile: `{stats['deleted_users']}`\n"
                f"- Revoked share codes: `{stats['deleted_share_codes']}`\n"
                f"- Cleaned orphan school caches: `{stats['cleaned_orphan_schools']}`\n\n"
                "Run `/setup` anytime if you want to start fresh!",
            ),
            embed=None,
            view=None,
        )

    @discord.ui.button(label="取消", style=discord.ButtonStyle.secondary)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        lang = _user_lang(self.db, self.user_id)
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(
                tr(lang, "只有本人可以取消此操作哦。", "Only the owner can cancel this."),
                ephemeral=True,
            )
            return
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(lang, "已取消刪除操作，你的資料完好無損。", "Deletion cancelled — your data is safe."),
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )


class CalendarSnapshotPickerView(discord.ui.View):
    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager,
        user_id: str,
        snapshots: list[dict[str, Any]],
        *,
        ics_schools: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(timeout=300)
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        lang = _user_lang(db, self.user_id)
        self.lang = lang
        self.back_lib_btn.label = tr(lang, "⬅️ 返回校曆庫", "⬅️ Cal Library")
        self.home_btn.label = tr(lang, "🏠 返回設定主頁", "🏠 Home")
        options: list[discord.SelectOption] = []
        for sch in (ics_schools or [])[:18]:
            s_name = sch.get("name") or sch.get("short_name") or sch["school_key"]
            c_len = int(sch.get("cycle_length") or 6)
            days_cnt = len(sch.get("cache_cycle_days") or {})
            ev_cnt = len(sch.get("cache_events") or {})
            mode = sch.get("calendar_mode")
            if sch.get("cycle_ics_url"):
                badge = "🌐"
                desc = tr(
                    lang,
                    f"官網即時 .ics · Day 1–{c_len}（已快取 {days_cnt} 天循環日）",
                    f"Live .ics · Day 1–{c_len} ({days_cnt} cached cycle days)",
                )
            elif sch.get("events_ics_url"):
                badge = "📅"
                if mode == "weekly":
                    desc = tr(
                        lang,
                        f"官網活動 .ics · 固定週一至五（已快取 {ev_cnt} 條活動／假期）",
                        f"Events .ics · Mon–Fri ({ev_cnt} cached holidays/events)",
                    )
                else:
                    desc = tr(
                        lang,
                        f"官網活動 .ics · 循環周＋官方假期（已快取 {ev_cnt} 條活動）",
                        f"Events .ics · Cycle + official holidays ({ev_cnt} events)",
                    )
            else:
                badge = "🔗"
                if mode == "weekly":
                    desc = tr(
                        lang,
                        "官網動態校曆 · 固定週一至五（附官網校曆連結）",
                        "Web Calendar · Mon–Fri (with official calendar URL)",
                    )
                else:
                    desc = tr(
                        lang,
                        "官網動態校曆 · 離線循環（綁定後點校準設 Day X）",
                        "Web Calendar · Cycle (tap Calibrate for Day X)",
                    )
            options.append(
                discord.SelectOption(
                    label=f"{badge} {s_name}"[:100],
                    value=f"ics:{sch['school_key']}",
                    description=desc[:100],
                )
            )
        remaining = max(0, 25 - len(options))
        for s in snapshots[:remaining]:
            options.append(
                discord.SelectOption(
                    label=f"🏫 {s['school_name']} ({s['academic_year']})"[:100],
                    value=s["snapshot_id"],
                    description=tr(
                        lang,
                        f"編號 {s['snapshot_id']} · 已被 {s['adopt_count']} 位同校同學採用",
                        f"ID {s['snapshot_id']} · Adopted by {s['adopt_count']} student(s)",
                    )[:100],
                )
            )
        sel = discord.ui.Select(
            placeholder=tr(lang, "選擇貴校已收錄的校曆一秒綁定...", "Choose a school calendar to bind instantly..."),
            options=options,
            row=0,
        )
        sel.callback = self._on_select  # type: ignore[method-assign]
        self.add_item(sel)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(tr(lang, "只有本人可以操作哦。", "Only the owner can use this."), ephemeral=True)
            return
        picked = str(interaction.data["values"][0])  # type: ignore[index]
        if picked.startswith("ics:"):
            s_key = picked[4:]
            bound = self.db.bind_existing_school(self.user_id, s_key)
            if bound is None:
                await interaction.response.send_message(
                    tr(lang, "⚠️ 找不到該學校校曆。", "⚠️ School calendar not found."),
                    ephemeral=True,
                )
                return
            embed, _ = _dashboard_for_user(self.db, self.user_id)
            days_cnt = len(bound.get("cache_cycle_days") or {})
            ev_cnt = len(bound.get("cache_events") or {})
            mode = bound.get("calendar_mode")
            page_url = bound.get("calendar_page_url") or ""
            if bound.get("cycle_ics_url"):
                msg = tr(
                    lang,
                    f"✅ **已一鍵綁定官網即時校曆！**（**{bound['name']}** · Day 1–{bound['cycle_length']} · 已快取 `{days_cnt}` 天循環日）",
                    f"✅ **Bound live `.ics` school calendar!** (**{bound['name']}** · Day 1–{bound['cycle_length']} · `{days_cnt}` cached cycle days)",
                )
            elif bound.get("events_ics_url"):
                if mode == "weekly":
                    msg = tr(
                        lang,
                        f"✅ **已綁定官網活動 `.ics`（固定週一至五）！**（**{bound['name']}** · 已載入 `{ev_cnt}` 條官方假期與活動，立即生效！）",
                        f"✅ **Bound official events `.ics` (Fixed Mon–Fri)!** (**{bound['name']}** · `{ev_cnt}` official holidays & events loaded!)",
                    )
                else:
                    msg = tr(
                        lang,
                        f"✅ **已綁定官網活動 `.ics`！**（**{bound['name']}** · 已載入 `{ev_cnt}` 條官方假期與活動）\n"
                        "💡 因貴校 `.ics` 未標註 Day 1–N，點 **「📅 管理校曆 → 🌀 颱風校準」** 設定今天是 Day X 即可自動推算循環日！",
                        f"✅ **Bound official events `.ics`!** (**{bound['name']}** · `{ev_cnt}` official holidays & events loaded)\n"
                        "💡 Tap **`📅 Manage Cal → 🌀 Calibrate`** once to set today's Day X for cycle calculation!",
                    )
            else:
                url_note = f"\n🌐 {page_url}" if page_url else ""
                if mode == "weekly":
                    msg = tr(
                        lang,
                        f"✅ **已綁定學校（固定週一至五）！**（**{bound['name']}** · 已套用香港公眾假期）{url_note}",
                        f"✅ **Bound school (Fixed Mon–Fri)!** (**{bound['name']}** · HK public holidays enabled){url_note}",
                    )
                else:
                    msg = tr(
                        lang,
                        f"✅ **已綁定學校官網校曆目錄！**（**{bound['name']}**）{url_note}\n"
                        "💡 點 **「📅 管理校曆 → 🌀 颱風校準」** 設定今天是 Day X 即可自動推算循環日（亦可點「✏️ 假期與考試」補充校假）！",
                        f"✅ **Bound school from directory!** (**{bound['name']}**){url_note}\n"
                        "💡 Tap **`📅 Manage Cal → 🌀 Calibrate`** once to set today's Day X (or **`✏️ Holidays`** to add school holidays)!",
                    )
            await interaction.response.edit_message(
                content=msg,
                embed=embed,
                view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
            )
            return
        adopted = self.db.adopt_calendar_snapshot(self.user_id, picked)
        if adopted is None:
            await interaction.response.send_message(
                tr(lang, "⚠️ 找不到該校曆快照。", "⚠️ Calendar snapshot not found."),
                ephemeral=True,
            )
            return
        snap, _ = adopted
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"✅ **已套用同校校曆快照 `{snap['snapshot_id']}`！**（{snap['school_name']} · {snap['academic_year']} · 共 `{snap['adopt_count']}` 位同學採用）",
                f"✅ **Adopted calendar snapshot `{snap['snapshot_id']}`!** ({snap['school_name']} · {snap['academic_year']} · `{snap['adopt_count']}` user(s))",
            ),
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )

    @discord.ui.button(label="⬅️ 返回校曆庫", style=discord.ButtonStyle.secondary, row=1)
    async def back_lib_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        lang = _user_lang(self.db, self.user_id)
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(tr(lang, "只有本人可以操作哦。", "Only the owner can use this."), ephemeral=True)
            return
        await interaction.response.edit_message(
            content=tr(
                lang,
                "🏫 **校級校曆快照庫（一人建檔、全校秒共用）**：",
                "🏫 **School Calendar Library (built once, shared by the whole school)**:",
            ),
            embed=None,
            view=CalendarLibraryView(self.db, self.cooldowns, self.user_id),
        )

    @discord.ui.button(label="🏠 返回設定主頁", style=discord.ButtonStyle.secondary, row=1)
    async def home_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        lang = _user_lang(self.db, self.user_id)
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(tr(lang, "只有本人可以操作哦。", "Only the owner can use this."), ephemeral=True)
            return
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )


class SnapshotPreviewConfirmView(discord.ui.View):
    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager,
        user_id: str,
        draft: dict[str, Any],
        *,
        existing_match: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(timeout=600)
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.draft = draft
        self.existing_match = existing_match
        lang = _user_lang(db, self.user_id)
        self.lang = lang
        self.confirm_publish_btn.label = tr(lang, "✅ 核對無誤，存入本校資料庫並套用", "✅ Verified — Save & Apply")
        self.cancel_btn.label = tr(lang, "⬅️ 取消返回", "⬅️ Cancel")
        if existing_match is not None:
            adopt_btn = discord.ui.Button(
                label=tr(
                    lang,
                    f"🔗 直接套用同源快照 ({existing_match['snapshot_id']})",
                    f"🔗 Adopt Existing ({existing_match['snapshot_id']})",
                )[:80],
                style=discord.ButtonStyle.primary,
                row=0,
            )
            adopt_btn.callback = self._adopt_existing  # type: ignore[method-assign]
            self.add_item(adopt_btn)

    async def _adopt_existing(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        if str(interaction.user.id) != self.user_id or self.existing_match is None:
            await interaction.response.send_message(tr(lang, "只有本人可以確認哦。", "Only the owner can confirm."), ephemeral=True)
            return
        adopted = self.db.adopt_calendar_snapshot(self.user_id, self.existing_match["snapshot_id"])
        assert adopted is not None
        snap, _ = adopted
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"✅ **已套用同校同源快照 `{snap['snapshot_id']}`！**",
                f"✅ **Adopted matching school snapshot `{snap['snapshot_id']}`!**",
            ),
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )

    @discord.ui.button(label="✅ 核對無誤，存入本校資料庫並套用", style=discord.ButtonStyle.success, row=0)
    async def confirm_publish_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        lang = _user_lang(self.db, self.user_id)
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(tr(lang, "只有本人可以確認哦。", "Only the owner can confirm."), ephemeral=True)
            return
        snap = self.db.create_calendar_snapshot(
            school_name=self.draft["school_name"],
            academic_year=self.draft["academic_year"],
            calendar_payload=self.draft["calendar_payload"],
            calendar_mode=self.draft["calendar_mode"],
            cycle_length=int(self.draft["cycle_length"]),
            source_url=self.draft.get("source_url", ""),
            source_sha256=self.draft.get("source_sha256", ""),
            creator_user_id=self.user_id,
            initial_adopt_count=0,
        )
        adopted = self.db.adopt_calendar_snapshot(self.user_id, snap["snapshot_id"])
        assert adopted is not None
        snap, _ = adopted
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"🎉 **校曆快照 `{snap['snapshot_id']}` 已建立並套用！**\n"
                f"以後同校同學只要搜尋 **{snap['school_name']}** 或輸入 `{snap['snapshot_id']}` 就能 1 秒直接使用啦！",
                f"🎉 **Calendar snapshot `{snap['snapshot_id']}` published & applied!**\n"
                f"Your schoolmates can now search **{snap['school_name']}** or `{snap['snapshot_id']}` to apply it in 1 second!",
            ),
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )

    @discord.ui.button(label="⬅️ 取消返回", style=discord.ButtonStyle.secondary, row=1)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        lang = _user_lang(self.db, self.user_id)
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(tr(lang, "只有本人可以操作哦。", "Only the owner can use this."), ephemeral=True)
            return
        await interaction.response.edit_message(
            content=tr(lang, "已取消儲存校曆草稿。", "Cancelled saving calendar draft."),
            embed=None,
            view=CalendarLibraryView(self.db, self.cooldowns, self.user_id),
        )


class _OwnerScopedSubMenu(discord.ui.View):
    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager | None,
        user_id: str,
    ) -> None:
        super().__init__(timeout=1800)
        self.db = db
        self.cooldowns = cooldowns or CooldownManager()
        self.user_id = str(user_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.user_id:
            lang = _user_lang(self.db, str(interaction.user.id))
            await interaction.response.send_message(
                tr(
                    lang,
                    "這是另一位同學的私人設定精靈，請自行輸入 `/setup` 開啟哦！",
                    "This setup wizard belongs to another user. Run `/setup` to open yours!",
                ),
                ephemeral=True,
            )
            return False
        return True

    async def _go_home(self, interaction: discord.Interaction) -> None:
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )


class CalendarLibraryView(_OwnerScopedSubMenu):
    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager | None,
        user_id: str,
        *,
        show_prompt_btn: bool = True,
    ) -> None:
        super().__init__(db, cooldowns, user_id)
        lang = _user_lang(db, self.user_id)
        self.lang = lang
        snap_count = db.count_calendar_snapshots()
        dir_counts = db.count_directory_schools()

        if snap_count + dir_counts["total"] > 0:
            search_btn = discord.ui.Button(label=tr(lang, "🔎 搜尋校曆庫", "🔎 Search"), style=discord.ButtonStyle.primary, row=0)
            search_btn.callback = self._on_search  # type: ignore[method-assign]
            self.add_item(search_btn)

        paste_btn = discord.ui.Button(label=tr(lang, "📥 貼校曆 JSON", "📥 Paste Cal JSON"), style=discord.ButtonStyle.success, row=0)
        paste_btn.callback = self._on_paste_cal_json  # type: ignore[method-assign]
        self.add_item(paste_btn)

        if show_prompt_btn:
            prompt_btn = discord.ui.Button(label=tr(lang, "📋 校曆 Prompt", "📋 Cal Prompt"), style=discord.ButtonStyle.secondary, row=1)
            prompt_btn.callback = self._on_prompt  # type: ignore[method-assign]
            self.add_item(prompt_btn)

        back_btn = discord.ui.Button(label=tr(lang, "⬅️ 返回主頁", "⬅️ Back"), style=discord.ButtonStyle.secondary, row=1)
        back_btn.callback = self._on_back  # type: ignore[method-assign]
        self.add_item(back_btn)

    async def _on_search(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(CalendarSearchModal(self.db, self.cooldowns, self.user_id))

    async def _on_paste_cal_json(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(PasteCalendarJsonModal(self.db, self.cooldowns, self.user_id))

    async def _on_prompt(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        desc = tr(
            lang,
            "1️⃣ **長按本訊息 → 點「複製文字」**，只會複製上方純 Prompt（不會夾帶這張說明卡），再連同校曆 PDF／截圖丟給任意免費 AI\n"
            "2️⃣ 複製 AI 輸出的 JSON，點下方 **「📥 貼校曆 JSON」** 驗證並建檔！\n"
            "💡 若切去問 AI 回來後此臨時訊息在群組內消失，重敲 `/setup` → `📅 校曆設定` → `🏫 校曆庫` → `📥 貼校曆 JSON` 即可貼回（或在機器人私訊 DM 用 `/setup` 就永不消失）。",
            "1️⃣ **Long-press this message → Copy Text** (copies ONLY the pure prompt above), then send it with your school calendar PDF/image to any free AI\n"
            "2️⃣ Copy the JSON output and tap **`📥 Paste Cal JSON`** below to verify & save!\n"
            "💡 If this ephemeral message disappears in a server while switching apps, run `/setup` → `📅 Calendar` → `🏫 Cal Lib` → `📥 Paste Cal JSON` (or run `/setup` in bot DM so it never expires).",
        )
        embed = discord.Embed(
            title=tr(lang, "📋 校曆轉 JSON 操作步驟", "📋 School Calendar JSON Import Steps"),
            description=desc,
            color=0x5865F2,
        )
        embed.set_footer(
            text=tr(
                lang,
                "🛡️ 內含日期＋星期交叉指紋校驗，防止 AI 讀表串列",
                "🛡️ Built-in date + weekday cross-check prevents AI column-shift hallucinations",
            )
        )
        await interaction.response.edit_message(
            content=get_calendar_ai_conversion_prompt(lang),
            embed=embed,
            view=CalendarLibraryView(self.db, self.cooldowns, self.user_id, show_prompt_btn=False),
        )

    async def _on_back(self, interaction: discord.Interaction) -> None:
        await self._go_home(interaction)


DM_TIME_PRESETS = ["20:00", "20:30", "21:00", "21:30", "22:00", "22:30"]


class DmPushSettingsView(discord.ui.View):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        super().__init__(timeout=300)
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        user = db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        self.lang = lang
        enabled = bool(user and user.get("dm_push_enabled"))
        cur_time = (user or {}).get("dm_push_time") or "21:00"

        toggle_btn = discord.ui.Button(
            label=(
                tr(lang, "🔕 關閉每晚私訊推送", "🔕 Disable Nightly DM")
                if enabled
                else tr(lang, "🔔 開啟每晚私訊推送", "🔔 Enable Nightly DM")
            ),
            style=discord.ButtonStyle.danger if enabled else discord.ButtonStyle.success,
            row=0,
        )
        toggle_btn.callback = self._on_toggle  # type: ignore[method-assign]
        self.add_item(toggle_btn)

        if enabled:
            test_dm_btn = discord.ui.Button(
                label=tr(lang, "🧪 立即試發一次私訊", "🧪 Send Test DM"),
                style=discord.ButtonStyle.primary,
                row=0,
            )
            test_dm_btn.callback = self._on_test_dm  # type: ignore[method-assign]
            self.add_item(test_dm_btn)

            time_opts = [
                discord.SelectOption(
                    label=tr(lang, f"每晚 {t} HKT 推播", f"Nightly at {t} HKT"),
                    value=t,
                    default=(t == cur_time),
                )
                for t in DM_TIME_PRESETS
            ]
            sel = discord.ui.Select(
                placeholder=tr(lang, f"調整推播時間（目前 {cur_time} HKT）...", f"Change DM time (currently {cur_time} HKT)..."),
                options=time_opts,
                row=1,
            )
            sel.callback = self._on_select_time  # type: ignore[method-assign]
            self.add_item(sel)

            back_btn = discord.ui.Button(label=tr(lang, "⬅️ 返回設定主頁", "⬅️ Back to Home"), style=discord.ButtonStyle.secondary, row=2)
        else:
            back_btn = discord.ui.Button(label=tr(lang, "⬅️ 返回設定主頁", "⬅️ Back to Home"), style=discord.ButtonStyle.secondary, row=0)
        back_btn.callback = self._on_back  # type: ignore[method-assign]
        self.add_item(back_btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(
                tr(self.lang, "只有本人可以修改哦。", "Only the owner can change this."),
                ephemeral=True,
            )
            return False
        return True

    async def _on_toggle(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        user = self.db.get_user(self.user_id)
        if user is None or not user.get("cycle_days"):
            await interaction.response.send_message(
                tr(
                    lang,
                    "請先匯入課表（或點示例體驗）後再開啟每晚推送哦！",
                    "Please import a timetable (or try the demo) before enabling nightly DM!",
                ),
                ephemeral=True,
            )
            return
        next_state = not bool(user.get("dm_push_enabled"))
        updated = self.db.update_user_dm_push(self.user_id, enabled=next_state)
        assert updated is not None
        extra_note = ""
        if next_state:
            now_local = get_local_now()
            if now_local.strftime("%H:%M") > updated["dm_push_time"]:
                self.db.mark_dm_pushed(self.user_id, now_local.date().isoformat())
                extra_note = tr(
                    lang,
                    f"\n💡 今晚 `{updated['dm_push_time']}` 時段已過，將自明晚起自動推送；如需立即預覽可點「🧪 立即試發一次私訊」。",
                    f"\n💡 Tonight's `{updated['dm_push_time']}` slot has passed — pushes start tomorrow night (tap `🧪 Send Test DM` to preview now).",
                )
        state_txt = (
            tr(lang, f"已開啟（每晚 `{updated['dm_push_time']}` HKT）", f"Enabled (nightly at `{updated['dm_push_time']}` HKT)")
            if next_state
            else tr(lang, "已關閉", "Disabled")
        )
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"🔔 **每晚私訊自動推播明天課表：{state_txt}**{extra_note}",
                f"🔔 **Nightly Timetable DM: {state_txt}**{extra_note}",
            ),
            embed=None,
            view=DmPushSettingsView(self.db, self.cooldowns, self.user_id),
        )

    async def _on_select_time(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        user = self.db.get_user(self.user_id)
        if user is None or not user.get("cycle_days"):
            await interaction.response.send_message(
                tr(
                    lang,
                    "請先匯入課表（或點示例體驗）後再設定時間哦！",
                    "Please import a timetable before setting a DM time!",
                ),
                ephemeral=True,
            )
            return
        chosen = interaction.data["values"][0]  # type: ignore[index]
        updated = self.db.update_user_dm_push(self.user_id, enabled=True, push_time=chosen)
        if updated is None:
            await interaction.response.send_message(
                tr(
                    lang,
                    "請先匯入課表（或點示例體驗）後再設定時間哦！",
                    "Please import a timetable before setting a DM time!",
                ),
                ephemeral=True,
            )
            return
        now_local = get_local_now()
        if now_local.strftime("%H:%M") > chosen:
            self.db.mark_dm_pushed(self.user_id, now_local.date().isoformat())
            note = tr(
                lang,
                f"（今晚 `{chosen}` 時段已過，將自明晚起自動推送；如需立即查看可點「🧪 立即試發一次私訊」）",
                f" (tonight's `{chosen}` slot has passed — starts tomorrow night; tap `🧪 Send Test DM` to preview)",
            )
        else:
            note = tr(
                lang,
                "（建議先點「🧪 立即試發一次私訊」確認 Discord 隱私允許收信）",
                " (tap `🧪 Send Test DM` to make sure your Discord privacy settings allow DMs)",
            )
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"⏰ **已設定每晚 `{chosen}` HKT 自動私訊推送次日課表！**{note}",
                f"⏰ **Nightly DM time set to `{chosen}` HKT!**{note}",
            ),
            embed=None,
            view=DmPushSettingsView(self.db, self.cooldowns, self.user_id),
        )

    async def _on_test_dm(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        user = self.db.get_user(self.user_id)
        if user is None or not user.get("cycle_days"):
            await interaction.response.send_message(
                tr(lang, "請先匯入課表後再測試私訊哦！", "Please import a timetable before sending a test DM!"),
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        payload, runtime_cfg = await asyncio.to_thread(
            build_user_schedule_payload,
            self.db,
            self.user_id,
            mode="next_school",
            now_dt=get_local_now(),
        )
        if payload.get("kind") == "unconfigured":
            await interaction.followup.send(
                tr(lang, "請先匯入課表後再測試私訊哦！", "Please import a timetable before sending a test DM!"),
                ephemeral=True,
            )
            return
        embed = build_timetable_embed(payload, runtime_cfg)
        try:
            await interaction.user.send(
                content=tr(lang, "🔔 **試發測試：次日課表自動提醒**", "🔔 **Test DM: Next School Day Timetable**"),
                embed=embed,
            )
        except discord.Forbidden:
            await interaction.followup.send(
                tr(
                    lang,
                    "⚠️ 無法傳送私訊給你（Discord 隱私設定封鎖了非好友／伺服器成員 DM）。\n"
                    "請在 Discord 的「使用者設定 → 內容與社交 → 允許來自伺服器成員的私人訊息」開啟後再試一次！",
                    "⚠️ Unable to DM you (blocked by Discord privacy settings).\n"
                    "Enable `User Settings → Content & Social → Allow direct messages from server members` and try again!",
                ),
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            tr(lang, "✅ **試發成功！** 請查看你的 Discord 私訊匣～", "✅ **Test DM sent!** Check your Discord Direct Messages."),
            ephemeral=True,
        )

    async def _on_back(self, interaction: discord.Interaction) -> None:
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )


# ==================== Layered 2x2 Mobile Sub-Menus & Main /setup Dashboard ====================


def _format_bound_school_banner(school: dict[str, Any], lang: str = "zh-Hant") -> str:
    mode = school.get("calendar_mode")
    has_ev_ics = bool(school.get("events_ics_url"))
    if mode == "weekly":
        mode_desc = (
            tr(lang, "固定星期一至五＋官網活動 .ics", "Fixed Weekly (Mon–Fri) + Live Events .ics")
            if has_ev_ics
            else tr(lang, "固定星期一至五（小學／固定週）", "Fixed Weekly (Primary Mon–Fri)")
        )
    elif mode == "odd_even":
        mode_desc = tr(lang, "固定單雙周 (Week A/B)", "Fixed Odd/Even (Week A/B)")
    elif mode == "snapshot":
        mode_desc = tr(lang, f"校曆快照 · Day 1–{school['cycle_length']}", f"Snapshot · Day 1–{school['cycle_length']}")
    elif mode == "offline":
        mode_desc = (
            tr(lang, f"離線循環周 · Day 1–{school['cycle_length']}＋官網活動 .ics", f"Cycle Day 1–{school['cycle_length']} + Live Events .ics")
            if has_ev_ics
            else tr(lang, f"離線循環周 · Day 1–{school['cycle_length']}", f"Offline Cycle · Day 1–{school['cycle_length']}")
        )
    else:
        mode_desc = tr(lang, f"官網 .ics · Day 1–{school['cycle_length']}", f"Live .ics · Day 1–{school['cycle_length']}")
    name = school.get("name") or school.get("short_name") or tr(lang, "已綁定學校", "Bound School")
    page_url = (school.get("calendar_page_url") or "").strip()
    url_line = f"\n🌐 {page_url}" if (page_url and mode in ("weekly", "offline")) else ""
    return tr(
        lang,
        f"📅 **目前已綁定校曆**：**{name}**（{mode_desc}）{url_line}\n"
        "如需刷新、颱風停課後手動校準，或更換其他學校校曆，請點下方按鈕：",
        f"📅 **Bound Calendar**: **{name}** ({mode_desc}){url_line}\n"
        "Use the buttons below to refresh, calibrate after typhoon suspensions, edit holidays, or switch calendars:",
    )


def _timetable_hub_content(lang: str, *, has_timetable: bool, has_school: bool) -> str:
    if has_timetable:
        return tr(
            lang,
            "📄 **課表匯入／更新**：\n"
            "• **PDF／檔案匯入**：點 **「📄 上傳 PDF」** 直接在彈窗選檔上傳（本地 `pdfplumber` 自動抓每節時間，亦支援 `.json`）\n"
            "• **免費 AI 轉換**：點 **「📋 AI Prompt」** 取得指令，若已經拿到 JSON 就直接點 **「📥 貼課表 JSON」**\n"
            "• **日常微調**：點 **「⏱️ 編輯鐘點」** 改上下課時間，或點 **「📝 微調單節」** 視覺化改單節／加提醒：",
            "📄 **Timetable Import & Editor**:\n"
            "• **PDF / File**: Tap **`📄 Upload PDF`** to upload a `.pdf` (local `pdfplumber` auto-extracts periods & bells) or `.json`\n"
            "• **Free AI Convert**: Tap **`📋 AI Prompt`** to copy the prompt, or tap **`📥 Paste JSON`** if you already have JSON\n"
            "• **Quick Edit**: Tap **`⏱️ Bells`** to edit period times, or **`📝 Edit Day`** to edit individual lessons & reminders:",
        )
    if not has_school:
        return tr(
            lang,
            "📄 **課表匯入**：\n"
            "• **PDF／檔案匯入**：點 **「📄 上傳 PDF」** 直接在彈窗選檔上傳（本地 `pdfplumber` 自動抓每節時間，亦支援 `.json`）\n"
            "• **免費 AI 轉換**：點 **「📋 AI Prompt」** 取得指令，若已經拿到 JSON 就直接點 **「📥 貼課表 JSON」**（或先點「✨ 體驗示例」試玩）：",
            "📄 **Timetable Import**:\n"
            "• **PDF / File**: Tap **`📄 Upload PDF`** to upload a `.pdf` (local `pdfplumber` auto-extracts periods & bells) or `.json`\n"
            "• **Free AI Convert**: Tap **`📋 AI Prompt`** to copy the prompt, **`📥 Paste JSON`** to import, or **`✨ Try Demo`** to preview:",
        )
    return tr(
        lang,
        "📄 **課表匯入／更新**：\n"
        "• **PDF／檔案匯入**：點 **「📄 上傳 PDF」** 直接在彈窗選檔上傳（本地 `pdfplumber` 自動抓每節時間，亦支援 `.json`）\n"
        "• **免費 AI 轉換**：點 **「📋 AI Prompt」** 取得指令，若已經拿到 JSON 就直接點 **「📥 貼課表 JSON」**：",
        "📄 **Timetable Import / Update**:\n"
        "• **PDF / File**: Tap **`📄 Upload PDF`** to upload a `.pdf` (local `pdfplumber` auto-extracts periods & bells) or `.json`\n"
        "• **Free AI Convert**: Tap **`📋 AI Prompt`** to copy the prompt, or tap **`📥 Paste JSON`** if you already have JSON:",
    )


class LanguagePickerView(_OwnerScopedSubMenu):
    """1-tap trilingual switcher (Traditional Chinese / Simplified Chinese / English)."""

    def __init__(self, db: TimetableDB, cooldowns: CooldownManager | None, user_id: str) -> None:
        super().__init__(db, cooldowns, user_id)
        cur_lang = _user_lang(db, user_id)
        for code, lbl in (
            ("zh-Hant", "繁體中文"),
            ("zh-Hans", "简体中文"),
            ("en", "English"),
        ):
            btn = discord.ui.Button(
                label=f"✅ {lbl}" if cur_lang == code else lbl,
                style=discord.ButtonStyle.success if cur_lang == code else discord.ButtonStyle.primary,
                row=0,
            )

            async def _make_cb(interaction: discord.Interaction, target_code: str = code) -> None:
                self.db.update_user_language(self.user_id, target_code)
                embed, _ = _dashboard_for_user(self.db, self.user_id)
                await interaction.response.edit_message(
                    content=tr(
                        target_code,
                        f"✅ **介面語言已切換為 `{LANGUAGE_LABELS[target_code]}`！**",
                        f"✅ **Interface language switched to `{LANGUAGE_LABELS[target_code]}`!**",
                    ),
                    embed=embed,
                    view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
                )

            btn.callback = _make_cb  # type: ignore[method-assign]
            self.add_item(btn)

        back_btn = discord.ui.Button(
            label=tr(cur_lang, "⬅️ 返回主頁", "⬅️ Back"),
            style=discord.ButtonStyle.secondary,
            row=1,
        )
        back_btn.callback = self._on_back  # type: ignore[method-assign]
        self.add_item(back_btn)

    async def _on_back(self, interaction: discord.Interaction) -> None:
        await self._go_home(interaction)


class CalendarMenuView(_OwnerScopedSubMenu):
    """Context-aware mobile calendar hub: shows bind options when unbound, or clean manage actions once bound."""

    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager | None,
        user_id: str,
        *,
        force_bind: bool = False,
    ) -> None:
        super().__init__(db, cooldowns, user_id)
        user = db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        self.lang = lang
        school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
        self.bound_school = school
        self.is_manage_mode = bool(school is not None and not force_bind)

        if self.is_manage_mode:
            assert school is not None
            if school.get("calendar_mode") == "ics":
                refresh_btn = discord.ui.Button(label=tr(lang, "🔄 刷新校曆", "🔄 Refresh"), style=discord.ButtonStyle.primary, row=0)
                refresh_btn.callback = self._on_refresh  # type: ignore[method-assign]
                self.add_item(refresh_btn)

                if school.get("events_ics_url"):
                    refresh_btn = discord.ui.Button(label=tr(lang, "🔄 刷新校曆", "🔄 Refresh"), style=discord.ButtonStyle.primary, row=0)
                    refresh_btn.callback = self._on_refresh  # type: ignore[method-assign]
                    self.add_item(refresh_btn)

                cal_btn = discord.ui.Button(label=tr(lang, "🌀 颱風校準", "🌀 Calibrate"), style=discord.ButtonStyle.primary, row=0)
                cal_btn.callback = self._on_calibrate  # type: ignore[method-assign]
                self.add_item(cal_btn)

                switch_btn = discord.ui.Button(label=tr(lang, "🔀 更換校曆", "🔀 Switch"), style=discord.ButtonStyle.secondary, row=1)
                switch_btn.callback = self._on_switch_calendar  # type: ignore[method-assign]
                self.add_item(switch_btn)

                back_btn = discord.ui.Button(label=tr(lang, "⬅️ 返回主頁", "⬅️ Back"), style=discord.ButtonStyle.secondary, row=1)
                back_btn.callback = self._on_back  # type: ignore[method-assign]
                self.add_item(back_btn)
            else:
                if school.get("events_ics_url"):
                    refresh_btn = discord.ui.Button(label=tr(lang, "🔄 刷新校曆", "🔄 Refresh"), style=discord.ButtonStyle.primary, row=0)
                    refresh_btn.callback = self._on_refresh  # type: ignore[method-assign]
                    self.add_item(refresh_btn)

                cal_btn = discord.ui.Button(label=tr(lang, "🌀 颱風校準", "🌀 Calibrate"), style=discord.ButtonStyle.primary, row=0)
                cal_btn.callback = self._on_calibrate  # type: ignore[method-assign]
                self.add_item(cal_btn)

                if school.get("calendar_mode") in ("offline", "odd_even", "weekly"):
                    edit_ev_btn = discord.ui.Button(label=tr(lang, "✏️ 假期與考試", "✏️ Holidays"), style=discord.ButtonStyle.primary, row=0)
                    edit_ev_btn.callback = self._on_edit_offline_events  # type: ignore[method-assign]
                    self.add_item(edit_ev_btn)

                switch_btn = discord.ui.Button(label=tr(lang, "🔀 更換校曆", "🔀 Switch"), style=discord.ButtonStyle.secondary, row=1)
                switch_btn.callback = self._on_switch_calendar  # type: ignore[method-assign]
                self.add_item(switch_btn)

                back_btn = discord.ui.Button(label=tr(lang, "⬅️ 返回主頁", "⬅️ Back"), style=discord.ButtonStyle.secondary, row=1)
                back_btn.callback = self._on_back  # type: ignore[method-assign]
                self.add_item(back_btn)
        else:
            web_btn = discord.ui.Button(label=tr(lang, "🌐 官網/.ics", "🌐 Live .ics"), style=discord.ButtonStyle.primary, row=0)
            web_btn.callback = self._on_web_ics  # type: ignore[method-assign]
            self.add_item(web_btn)

            off_btn = discord.ui.Button(label=tr(lang, "📆 離線循環", "📆 Cycle Day"), style=discord.ButtonStyle.primary, row=0)
            off_btn.callback = self._on_offline  # type: ignore[method-assign]
            self.add_item(off_btn)

            wk_btn = discord.ui.Button(label=tr(lang, "🏫 小學固定週", "🏫 Weekly"), style=discord.ButtonStyle.primary, row=0)
            wk_btn.callback = self._on_weekly  # type: ignore[method-assign]
            self.add_item(wk_btn)

            oe_btn = discord.ui.Button(label=tr(lang, "🗓️ 單雙周", "🗓️ Odd/Even"), style=discord.ButtonStyle.primary, row=1)
            oe_btn.callback = self._on_odd_even  # type: ignore[method-assign]
            self.add_item(oe_btn)

            lib_btn = discord.ui.Button(label=tr(lang, "🏫 校曆庫", "🏫 Cal Lib"), style=discord.ButtonStyle.success, row=1)
            lib_btn.callback = self._on_cal_library  # type: ignore[method-assign]
            self.add_item(lib_btn)

            back_btn = discord.ui.Button(label=tr(lang, "⬅️ 返回主頁", "⬅️ Back"), style=discord.ButtonStyle.secondary, row=2)
            back_btn.callback = self._on_back  # type: ignore[method-assign]
            self.add_item(back_btn)

    async def _on_web_ics(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(WebsiteIcsModal(self.db, self.cooldowns, self.user_id))

    async def _on_offline(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(OfflineCalendarModal(self.db, self.cooldowns, self.user_id))

    async def _on_weekly(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(WeeklyCalendarModal(self.db, self.cooldowns, self.user_id))

    async def _on_odd_even(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(OddEvenCalendarModal(self.db, self.cooldowns, self.user_id))

    async def _on_cal_library(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        snap_count = self.db.count_calendar_snapshots()
        dir_counts = self.db.count_directory_schools()
        if snap_count + dir_counts["total"] == 0:
            lib_content = tr(
                lang,
                "🏫 **校級校曆庫**：目前尚未收錄校曆，請點「📋 校曆 Prompt」用免費 AI 轉 JSON，成為本校第一位建檔同學！",
                "🏫 **School Calendar Library**: No calendars saved yet — tap **`📋 Cal Prompt`** to convert your school calendar with any free AI!",
            )
        else:
            lib_content = tr(
                lang,
                f"🏫 **校級校曆庫**（已收錄循環 `.ics` `{dir_counts['ics_cycle']}` 間 · 活動 `.ics` `{dir_counts['ics_events']}` 間 · 官網動態校曆 `{dir_counts['web_calendar']}` 間 · 校曆快照 `{snap_count}` 份；點「🔎 搜尋校曆庫」輸入校名或網址即可 1 秒綁定）：",
                f"🏫 **School Calendar Library** (`{dir_counts['ics_cycle']}` live `.ics` · `{dir_counts['ics_events']}` events `.ics` · `{dir_counts['web_calendar']}` web calendars · `{snap_count}` snapshot(s) — tap **`🔎 Search`** to find and bind your school in 1 second):",
            )
        await interaction.response.edit_message(
            content=lib_content,
            embed=None,
            view=CalendarLibraryView(self.db, self.cooldowns, self.user_id),
        )

    async def _on_calibrate(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                "🌀 **颱風／黑雨／特別停課後手動校準**：可手動指定某日起實際為 Day X（或單雙周 Week A/B），或一鍵恢復跟隨官網。",
                "🌀 **Typhoon / Rainstorm Calibration**: Override what Day X (or Week A/B) applies from a given date, or reset to the original calendar.",
            ),
            embed=None,
            view=CalibrationView(self.db, self.user_id, self.cooldowns, from_setup=True),
        )

    async def _on_edit_offline_events(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(EditOfflineEventsModal(self.db, self.cooldowns, self.user_id))

    async def _on_switch_calendar(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                "🔀 **更換學校校曆**：請選擇新的校曆來源（切換後會自動覆蓋舊校曆綁定）：",
                "🔀 **Switch School Calendar**: Choose a new calendar mode (replaces your current binding):",
            ),
            embed=None,
            view=CalendarMenuView(self.db, self.cooldowns, self.user_id, force_bind=True),
        )

    async def _on_refresh(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        wait_s = self.cooldowns.check_and_touch(self.user_id, "ics_refresh", 10.0)
        if wait_s > 0:
            await interaction.response.send_message(
                tr(lang, f"⏳ 剛刷新過校曆啦，請 `{wait_s}` 秒後再試！", f"⏳ Recently refreshed — please wait `{wait_s}`s!"),
                ephemeral=True,
            )
            return
        if not self.bound_school:
            await self._go_home(interaction)
            return
        is_ephemeral = getattr(interaction, "guild", None) is not None
        await interaction.response.defer(ephemeral=is_ephemeral, thinking=True)
        res = await asyncio.to_thread(sync_school_calendar, self.db, self.bound_school["school_key"], force=True)
        banner = _format_bound_school_banner(self.bound_school, lang)
        if res.get("live_ok"):
            status_line = tr(
                lang,
                f"✅ **已刷新官網校曆！**（共 `{res['cycle_days_count']}` 天循環日 · `{res['event_ranges_count']}` 條活動 · `{res['synced_at_local']}`）",
                f"✅ **Live `.ics` calendar refreshed!** (`{res['cycle_days_count']}` cycle days · `{res['event_ranges_count']}` events · `{res['synced_at_local']}`)",
            )
        else:
            err_s = res.get("last_error") or tr(lang, "暫時無法存取", "temporarily unreachable")
            status_line = tr(
                lang,
                f"⚠️ 本次刷新未能連線官網（`{err_s}`），已自動沿用本地快取。",
                f"⚠️ Could not reach school server (`{err_s}`); using cached calendar.",
            )
        await _finish_deferred_response(
            interaction,
            content=f"{status_line}\n\n{banner}",
            embed=None,
            view=CalendarMenuView(self.db, self.cooldowns, self.user_id, force_bind=False),
        )

    async def _on_back(self, interaction: discord.Interaction) -> None:
        await self._go_home(interaction)


class EditTimetableView(_OwnerScopedSubMenu):
    """Visual interactive day/period editor with pre-filled modals and live in-place preview."""

    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager | None,
        user_id: str,
        *,
        day_num: int = 1,
    ) -> None:
        super().__init__(db, cooldowns, user_id)
        user = db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        self.lang = lang
        days, cal_mode = _editor_day_list_and_mode(db, user)
        if day_num not in days and days:
            day_num = days[0]
        self.day_num = int(day_num)
        self.cal_mode = cal_mode

        cycle_days = (user or {}).get("cycle_days") or {}
        day_tips = (user or {}).get("day_tips") or {}
        subjects_cfg = merge_subject_metadata((user or {}).get("subjects"))
        bell_reg = (((user or {}).get("bell_schedule") or {}).get("regular") or {}).get("periods") or {}

        # Row 0: Day switcher dropdown
        day_opts: list[discord.SelectOption] = []
        for d in days[:25]:
            lbl = format_cycle_slot_label(d, cal_mode, lang=lang) or f"Day {d}"
            cnt = len(cycle_days.get(str(d)) or [])
            tip_tag = tr(lang, " · 含提醒", " · Has Tip") if str(day_tips.get(str(d)) or "").strip() else ""
            day_opts.append(
                discord.SelectOption(
                    label=lbl[:100],
                    value=str(d),
                    description=tr(lang, f"共 {cnt} 節課{tip_tag}", f"{cnt} period(s){tip_tag}")[:100],
                    default=(d == self.day_num),
                )
            )
        day_sel = discord.ui.Select(
            placeholder=tr(lang, "📅 選擇要查看／修改的循環日...", "📅 Choose a day to view or edit..."),
            options=day_opts,
            row=0,
        )
        day_sel.callback = self._on_select_day  # type: ignore[method-assign]
        self.add_item(day_sel)

        # Row 1: Period picker dropdown (selecting any period opens pre-filled EditLessonDetailModal)
        cur_lessons = sorted(
            (dict(it) for it in (cycle_days.get(str(self.day_num)) or [])),
            key=lambda x: int(x.get("period", 0)),
        )
        period_opts: list[discord.SelectOption] = []
        for item in cur_lessons[:24]:
            p = int(item.get("period", 0))
            subj = str(item.get("subject") or "")
            meta = lookup_subject_meta(subj, subjects_cfg, lang=lang)
            zh = str(meta.get("name") or "")
            if lang == "en":
                zh_s = f" ({zh})" if zh and zh.upper() != subj.upper() else ""
            else:
                zh_s = f"（{zh}）" if zh and zh.upper() != subj.upper() else ""
            t_str = str(bell_reg.get(str(p)) or item.get("time") or "")
            desc_parts = [x for x in (t_str, str(item.get("teacher") or ""), str(item.get("room") or "")) if x]
            period_opts.append(
                discord.SelectOption(
                    label=f"P{p} · {subj}{zh_s}"[:100],
                    value=f"p:{p}",
                    description=(
                        " · ".join(desc_parts)
                        if desc_parts
                        else tr(lang, "點擊修改此節科目／老師／課室", "Tap to edit subject / teacher / room")
                    )[:100],
                )
            )
        period_opts.append(
            discord.SelectOption(
                label=tr(lang, "➕ 新增其他節次（空堂補課）", "➕ Add Another Period"),
                value="add",
                description=tr(lang, "為這一天新增一節新課堂", "Add a new period to this day"),
            )
        )
        period_sel = discord.ui.Select(
            placeholder=tr(
                lang,
                "✏️ 點選要修改的節次（將預填原科目／老師／課室）...",
                "✏️ Tap a period to pre-fill & edit...",
            ),
            options=period_opts,
            row=1,
        )
        period_sel.callback = self._on_select_period  # type: ignore[method-assign]
        self.add_item(period_sel)

        # Row 2: Action buttons
        tip_btn = discord.ui.Button(label=tr(lang, "💡 本日提醒", "💡 Day Tip"), style=discord.ButtonStyle.primary, row=2)
        tip_btn.callback = self._on_edit_tip  # type: ignore[method-assign]
        self.add_item(tip_btn)

        add_btn = discord.ui.Button(label=tr(lang, "➕ 新增節次", "➕ Add"), style=discord.ButtonStyle.success, row=2)
        add_btn.callback = self._on_add_lesson  # type: ignore[method-assign]
        self.add_item(add_btn)

        back_tt_btn = discord.ui.Button(label=tr(lang, "⬅️ 返回課表", "⬅️ Timetable"), style=discord.ButtonStyle.secondary, row=2)
        back_tt_btn.callback = self._on_back_timetable  # type: ignore[method-assign]
        self.add_item(back_tt_btn)

        home_btn = discord.ui.Button(label=tr(lang, "🏠 主頁", "🏠 Home"), style=discord.ButtonStyle.secondary, row=2)
        home_btn.callback = self._on_back_home  # type: ignore[method-assign]
        self.add_item(home_btn)

    async def _on_select_day(self, interaction: discord.Interaction) -> None:
        chosen = int(interaction.data["values"][0])  # type: ignore[index]
        embed, _, _ = _build_day_editor_embed(self.db, self.user_id, chosen)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=EditTimetableView(self.db, self.cooldowns, self.user_id, day_num=chosen),
        )

    async def _on_select_period(self, interaction: discord.Interaction) -> None:
        val = str(interaction.data["values"][0])  # type: ignore[index]
        if val == "add":
            await interaction.response.send_modal(
                AddLessonModal(self.db, self.cooldowns, self.user_id, day_num=self.day_num)
            )
            return
        p_num = int(val.split(":", 1)[1])
        await interaction.response.send_modal(
            EditLessonDetailModal(
                self.db,
                self.cooldowns,
                self.user_id,
                day_num=self.day_num,
                period_num=p_num,
            )
        )

    async def _on_edit_tip(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            EditDayTipModal(self.db, self.cooldowns, self.user_id, day_num=self.day_num)
        )

    async def _on_add_lesson(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            AddLessonModal(self.db, self.cooldowns, self.user_id, day_num=self.day_num)
        )

    async def _on_back_timetable(self, interaction: discord.Interaction) -> None:
        user = self.db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        has_school = bool(user and user.get("school_key") and self.db.get_school(user["school_key"]))
        await interaction.response.edit_message(
            content=_timetable_hub_content(lang, has_timetable=True, has_school=has_school),
            embed=None,
            view=TimetableMenuView(self.db, self.cooldowns, self.user_id),
        )

    async def _on_back_home(self, interaction: discord.Interaction) -> None:
        await self._go_home(interaction)


class TimetableMenuView(_OwnerScopedSubMenu):
    """Focused context-aware mobile hub for importing a timetable or trying the demo."""

    def __init__(self, db: TimetableDB, cooldowns: CooldownManager | None, user_id: str) -> None:
        super().__init__(db, cooldowns, user_id)
        user = db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        self.lang = lang
        has_school = bool(user and user.get("school_key") and db.get_school(user["school_key"]))
        has_timetable = bool(user and (user.get("cycle_days") or (user.get("raw_class_template") or {}).get("grid")))

        pdf_btn = discord.ui.Button(label=tr(lang, "📄 上傳 PDF", "📄 Upload PDF"), style=discord.ButtonStyle.primary, row=0)
        pdf_btn.callback = self._on_upload_pdf  # type: ignore[method-assign]
        self.add_item(pdf_btn)

        ai_btn = discord.ui.Button(label="📋 AI Prompt", style=discord.ButtonStyle.secondary, row=0)
        ai_btn.callback = self._on_ai_json  # type: ignore[method-assign]
        self.add_item(ai_btn)

        paste_btn = discord.ui.Button(label=tr(lang, "📥 貼課表 JSON", "📥 Paste JSON"), style=discord.ButtonStyle.success, row=0)
        paste_btn.callback = self._on_paste_json  # type: ignore[method-assign]
        self.add_item(paste_btn)

        if has_timetable:
            bell_btn = discord.ui.Button(label=tr(lang, "⏱️ 編輯鐘點", "⏱️ Bells"), style=discord.ButtonStyle.secondary, row=1)
            bell_btn.callback = self._on_edit_bell  # type: ignore[method-assign]
            self.add_item(bell_btn)

            edit_one_btn = discord.ui.Button(label=tr(lang, "📝 微調單節", "📝 Edit Day"), style=discord.ButtonStyle.secondary, row=1)
            edit_one_btn.callback = self._on_edit_single_lesson  # type: ignore[method-assign]
            self.add_item(edit_one_btn)
        elif not has_school:
            demo_btn = discord.ui.Button(label=tr(lang, "✨ 體驗示例", "✨ Try Demo"), style=discord.ButtonStyle.secondary, row=1)
            demo_btn.callback = self._on_demo  # type: ignore[method-assign]
            self.add_item(demo_btn)

        back_btn = discord.ui.Button(label=tr(lang, "⬅️ 返回主頁", "⬅️ Back"), style=discord.ButtonStyle.secondary, row=1)
        back_btn.callback = self._on_back  # type: ignore[method-assign]
        self.add_item(back_btn)

    async def _on_upload_pdf(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(UploadTimetablePdfModal(self.db, self.cooldowns, self.user_id))

    async def _on_ai_json(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        embed = discord.Embed(
            title=tr(lang, "🤖 Track B — 萬能零 AI 成本匯入步驟", "🤖 Track B — Zero-Cost AI JSON Import"),
            description=tr(
                lang,
                "1️⃣ **長按本訊息 → 點「複製文字」**，只會複製上方純 Prompt（不會夾帶這張說明卡），連同課表截圖或 PDF 丟給任意免費 AI\n"
                "2️⃣ 複製 AI 輸出的 JSON，點下方綠色按鈕貼回匯入（若 JSON 超過 4000 字，也可存成 `.json` 檔點「📄 上傳 PDF」上傳）！\n"
                "💡 切 App 問 AI 回來若群組內的臨時訊息消失，重敲 `/setup` → `📄 課表匯入` → `📥 貼課表 JSON` 就能直接貼（在機器人私訊 DM 用 `/setup` 則永不消失）！",
                "1️⃣ **Long-press this message → Copy Text** (copies ONLY the pure prompt above), then send it with your timetable PDF/photo to any free AI\n"
                "2️⃣ Copy the single-line JSON output and tap the green button below to import (or save as `.json` and upload via `📄 Upload PDF`)!",
            ),
            color=0x5865F2,
        )
        embed.set_footer(
            text=tr(
                lang,
                "💡 支援香港小學／中學 eClass / aSc / WebSAMS / 手機拍照截圖",
                "💡 Supports HK Primary & Secondary eClass / aSc / WebSAMS / Photos",
            )
        )
        await interaction.response.edit_message(
            content=get_ai_conversion_prompt(lang),
            embed=embed,
            view=AiTrackBView(self.db, self.cooldowns, self.user_id),
        )

    async def _on_paste_json(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(PasteAiJsonModal(self.db, self.cooldowns, self.user_id))

    async def _on_edit_bell(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(CustomBellModal(self.db, self.cooldowns, self.user_id))

    async def _on_edit_single_lesson(self, interaction: discord.Interaction) -> None:
        user = self.db.get_user(self.user_id)
        days, _ = _editor_day_list_and_mode(self.db, user)
        first_day = days[0] if days else 1
        embed, _, _ = _build_day_editor_embed(self.db, self.user_id, first_day)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=EditTimetableView(self.db, self.cooldowns, self.user_id, day_num=first_day),
        )

    async def _on_demo(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        apply_demo_profile(self.db, self.user_id)
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                "✨ **已載入虛構示例學校與 4A 班課表！** 現在立刻敲 `/timetable` 體驗彩色課表卡片與雙拉表切換吧！",
                "✨ **Loaded sample school & Class 4A timetable!** Run `/timetable` now to preview interactive schedule cards!",
            ),
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )

    async def _on_back(self, interaction: discord.Interaction) -> None:
        await self._go_home(interaction)


class PersonalMenuView(_OwnerScopedSubMenu):
    """Focused context-aware mobile hub for electives and nightly DM push."""

    def __init__(self, db: TimetableDB, cooldowns: CooldownManager | None, user_id: str) -> None:
        super().__init__(db, cooldowns, user_id)
        user = db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        has_timetable = bool(user and user.get("cycle_days"))
        has_electives = bool(has_timetable and ((user or {}).get("raw_class_template") or {}).get("elective_groups"))

        if has_electives:
            electives_btn = discord.ui.Button(label=tr(lang, "🎯 選修科", "🎯 Electives"), style=discord.ButtonStyle.primary, row=0)
            electives_btn.callback = self._on_electives  # type: ignore[method-assign]
            self.add_item(electives_btn)

        if has_timetable:
            dm_push_btn = discord.ui.Button(label=tr(lang, "🔔 每晚私訊", "🔔 Nightly DM"), style=discord.ButtonStyle.primary, row=0)
            dm_push_btn.callback = self._on_dm_push  # type: ignore[method-assign]
            self.add_item(dm_push_btn)

        back_btn = discord.ui.Button(label=tr(lang, "⬅️ 返回主頁", "⬅️ Back"), style=discord.ButtonStyle.secondary, row=1)
        back_btn.callback = self._on_back  # type: ignore[method-assign]
        self.add_item(back_btn)

    async def _on_electives(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        user = self.db.get_user(self.user_id)
        tpl = (user or {}).get("raw_class_template") or {}
        if not (tpl.get("elective_groups") or {}):
            await interaction.response.send_message(
                tr(
                    lang,
                    "ℹ️ 你目前匯入的課表沒有設定選修分組（或已經是個人完整課表）。",
                    "ℹ️ Your imported timetable has no elective groups (or is already a personal timetable).",
                ),
                ephemeral=True,
            )
            return
        await interaction.response.edit_message(
            content=tr(
                lang,
                "🎯 請在下方下拉選單點選你的個人選修科目（單節特例課室覆蓋會自動保留）：",
                "🎯 Select your personal electives below (per-period special room overrides are preserved):",
            ),
            embed=None,
            view=ElectivePickerView(self.db, self.user_id, tpl, self.cooldowns),
        )

    async def _on_dm_push(self, interaction: discord.Interaction) -> None:
        user = self.db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        cur_time = (user or {}).get("dm_push_time") or "21:00"
        enabled = bool(user and user.get("dm_push_enabled"))
        status_s = (
            tr(lang, f"開啟（{cur_time} HKT）", f"Enabled ({cur_time} HKT)")
            if enabled
            else tr(lang, "關閉", "Off")
        )
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"🔔 **每晚定時私訊明天課表**：目前狀態 `{status_s}`。\n"
                "開啟後機器人僅在**明天要上課時**自動私訊提醒（週末與假期前一晚自動靜音不打擾），再也不怕漏帶體育服或書本！",
                f"🔔 **Nightly Next-Day Timetable DM**: Currently `{status_s}`.\n"
                "When enabled, the bot DMs you **only on evenings before a school day** (automatically quiet before weekends & holidays)!",
            ),
            embed=None,
            view=DmPushSettingsView(self.db, self.cooldowns, self.user_id),
        )

    async def _on_back(self, interaction: discord.Interaction) -> None:
        await self._go_home(interaction)


class MoreMenuView(_OwnerScopedSubMenu):
    """Focused context-aware mobile hub for class share codes and account data deletion."""

    def __init__(self, db: TimetableDB, cooldowns: CooldownManager | None, user_id: str) -> None:
        super().__init__(db, cooldowns, user_id)
        user = db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        has_timetable = bool(user and user.get("cycle_days"))

        redeem_btn = discord.ui.Button(label=tr(lang, "🔗 輸分享碼", "🔗 Redeem"), style=discord.ButtonStyle.success, row=0)
        redeem_btn.callback = self._on_redeem  # type: ignore[method-assign]
        self.add_item(redeem_btn)

        if has_timetable:
            create_share_btn = discord.ui.Button(label=tr(lang, "📤 生分享碼", "📤 Share Code"), style=discord.ButtonStyle.success, row=0)
            create_share_btn.callback = self._on_create_share  # type: ignore[method-assign]
            self.add_item(create_share_btn)

            export_btn = discord.ui.Button(label=tr(lang, "💾 匯出備份", "💾 Export"), style=discord.ButtonStyle.secondary, row=1)
            export_btn.callback = self._on_export_backup  # type: ignore[method-assign]
            self.add_item(export_btn)

        if user is not None:
            delete_btn = discord.ui.Button(label=tr(lang, "🗑️ 刪除資料", "🗑️ Delete"), style=discord.ButtonStyle.danger, row=1)
            delete_btn.callback = self._on_delete  # type: ignore[method-assign]
            self.add_item(delete_btn)

        back_btn = discord.ui.Button(label=tr(lang, "⬅️ 返回主頁", "⬅️ Back"), style=discord.ButtonStyle.secondary, row=1)
        back_btn.callback = self._on_back  # type: ignore[method-assign]
        self.add_item(back_btn)

    async def _on_redeem(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(ShareCodeRedeemModal(self.db, self.cooldowns, self.user_id))

    async def _on_create_share(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        wait_s = self.cooldowns.check_and_touch(self.user_id, "share_create", 10.0)
        if wait_s > 0:
            await interaction.response.send_message(
                tr(lang, f"⏳ 請 `{wait_s}` 秒後再產生分享碼。", f"⏳ Please wait `{wait_s}`s before generating another code."),
                ephemeral=True,
            )
            return

        user = self.db.get_user(self.user_id)
        if not user or not user.get("cycle_days"):
            await interaction.response.send_message(
                tr(lang, "⚠️ 請先匯入班別課表後再產生分享碼哦！", "⚠️ Please import a timetable before creating a share code!"),
                ephemeral=True,
            )
            return
        school_key = user.get("school_key") or ""
        if user.get("raw_class_template"):
            tpl = dict(user["raw_class_template"])
            if user.get("bell_schedule"):
                tpl["bell_schedule"] = user["bell_schedule"]
        else:
            tpl = {
                "class_name": user.get("class_name", ""),
                "homeroom": user.get("homeroom", ""),
                "bell_schedule": user.get("bell_schedule") or get_default_bell_schedule("hk_7p"),
                "bell_from_source": bool(user.get("bell_schedule")),
                "subjects": user.get("subjects") or {},
                "elective_groups": {},
                "grid": user.get("cycle_days") or {},
                "day_tips": user.get("day_tips") or {},
            }
        code = self.db.create_share_code(self.user_id, school_key, {"template": tpl})
        embed = discord.Embed(
            title=tr(lang, f"🔗 同班 10 秒分享碼已產生：{code}", f"🔗 Classmate Share Code Ready: {code}"),
            description=tr(
                lang,
                "**長按本訊息 → 點「複製文字」**，即可只複製上方純分享碼傳給同班同學（**不含你個人的選修或隱私**）！\n"
                f"同學收到後敲 `/setup` → 點 **「🔗 輸分享碼」** 貼上 `{code}` 即可 10 秒套用。",
                "**Long-press this message → Copy Text** to copy ONLY the code above for your classmates (**never includes your personal electives or private info**).\n"
                f"They can run `/setup` → **`🔗 Share Code`** and paste `{code}` to apply in 10 seconds!",
            ),
            color=0x22C55E,
        )
        await interaction.response.send_message(
            content=code,
            embed=embed,
            ephemeral=(getattr(interaction, "guild", None) is not None),
        )

    async def _on_export_backup(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        user = self.db.get_user(self.user_id)
        if not user or not user.get("cycle_days"):
            await interaction.response.send_message(
                tr(lang, "⚠️ 你尚未匯入課表，暫無可匯出的備份哦。", "⚠️ No timetable imported yet to export."),
                ephemeral=True,
            )
            return
        raw_json = build_user_backup_json(user)
        safe_cls = re.sub(r"[^A-Za-z0-9_-]+", "_", str(user.get("class_name") or "my"))[:20] or "my"
        buf = io.BytesIO(raw_json.encode("utf-8"))
        await interaction.response.send_message(
            content=tr(
                lang,
                "💾 **已匯出你的個人課表 JSON 備份檔**（含每節課表、上下課鐘點與 Day 提醒）！\n"
                "以後升班或重設時，點 `/setup` → `📄 課表匯入` → `📄 上傳 PDF` 直接上傳這份 `.json` 檔就能秒還原哦！",
                "💾 **Exported your personal timetable JSON backup** (lessons, bell times & day reminders)!\n"
                "To restore later, run `/setup` → `📄 Timetable` → `📄 Upload PDF` and upload this `.json` file.",
            ),
            file=discord.File(buf, filename=f"timetable_{safe_cls}_backup.json"),
            ephemeral=(getattr(interaction, "guild", None) is not None),
        )

    async def _on_delete(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                "⚠️ **確定要刪除你在本機器人內的全部個人課表、校準與分享碼嗎？**（此操作無法復原）",
                "⚠️ **Permanently delete all your timetable, calibration, and share-code data?** (Cannot be undone)",
            ),
            embed=None,
            view=ConfirmDeleteView(self.db, self.cooldowns, self.user_id),
        )

    async def _on_back(self, interaction: discord.Interaction) -> None:
        await self._go_home(interaction)


class SetupDashboardView(discord.ui.View):
    """Spacious context-aware category hub for mobile Discord — zero button walls, zero dead controls."""

    def __init__(
        self,
        db: TimetableDB,
        user_id: str,
        cooldowns: CooldownManager | None = None,
    ) -> None:
        super().__init__(timeout=1800)
        self.db = db
        self.user_id = str(user_id)
        self.cooldowns = cooldowns or CooldownManager()
        user = db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        self.lang = lang
        has_school = bool(user and user.get("school_key") and db.get_school(user["school_key"]))
        has_timetable = bool(user and (user.get("cycle_days") or (user.get("raw_class_template") or {}).get("grid")))
        has_electives = bool(has_timetable and ((user or {}).get("raw_class_template") or {}).get("elective_groups"))

        self.open_calendar_hub = discord.ui.Button(
            label=tr(lang, "📅 管理校曆", "📅 Manage Cal") if has_school else tr(lang, "📅 校曆設定", "📅 Calendar"),
            style=discord.ButtonStyle.secondary if has_school else discord.ButtonStyle.primary,
            row=0,
        )
        self.open_calendar_hub.callback = self._on_open_calendar_hub  # type: ignore[method-assign]
        self.add_item(self.open_calendar_hub)

        self.open_timetable_hub = discord.ui.Button(
            label=tr(lang, "📄 更新課表", "📄 Update TT") if has_timetable else tr(lang, "📄 課表匯入", "📄 Timetable"),
            style=discord.ButtonStyle.secondary if has_timetable else discord.ButtonStyle.primary,
            row=0,
        )
        self.open_timetable_hub.callback = self._on_open_timetable_hub  # type: ignore[method-assign]
        self.add_item(self.open_timetable_hub)

        if has_timetable:
            if has_electives:
                self.open_personal_hub = discord.ui.Button(
                    label=tr(lang, "⚙️ 個人提醒", "⚙️ Personal"),
                    style=discord.ButtonStyle.secondary,
                    row=1,
                )
                self.open_personal_hub.callback = self._on_open_personal_hub  # type: ignore[method-assign]
            else:
                self.open_personal_hub = discord.ui.Button(
                    label=tr(lang, "🔔 每晚私訊", "🔔 Nightly DM"),
                    style=discord.ButtonStyle.secondary,
                    row=1,
                )
                self.open_personal_hub.callback = self._on_open_dm_direct  # type: ignore[method-assign]
            self.add_item(self.open_personal_hub)

        if user is None:
            redeem_btn = discord.ui.Button(
                label=tr(lang, "🔗 輸分享碼", "🔗 Share Code"),
                style=discord.ButtonStyle.success,
                row=1,
            )
            redeem_btn.callback = self._on_quick_redeem  # type: ignore[method-assign]
            self.add_item(redeem_btn)
        else:
            more_btn = discord.ui.Button(
                label=tr(lang, "🔗 分享更多", "🔗 More"),
                style=discord.ButtonStyle.secondary,
                row=1,
            )
            more_btn.callback = self._on_open_more_hub  # type: ignore[method-assign]
            self.add_item(more_btn)

        lang_btn = discord.ui.Button(
            label=tr(lang, "🌐 語言", "🌐 Language"),
            style=discord.ButtonStyle.secondary,
            row=1,
        )
        lang_btn.callback = self._on_open_language  # type: ignore[method-assign]
        self.add_item(lang_btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.user_id:
            lang = _user_lang(self.db, str(interaction.user.id))
            await interaction.response.send_message(
                tr(
                    lang,
                    "這是另一位同學的私人設定精靈，請自行輸入 `/setup` 開啟哦！",
                    "This setup wizard belongs to another user. Run `/setup` to open yours!",
                ),
                ephemeral=True,
            )
            return False
        return True

    async def _on_open_calendar_hub(self, interaction: discord.Interaction) -> None:
        user = self.db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        school = self.db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
        if school is not None:
            content = _format_bound_school_banner(school, lang)
        else:
            content = tr(
                lang,
                "📅 **綁定學校校曆**：小學或固定星期一至五請點 **「🏫 小學固定週」**；"
                "香港中學循環周推薦 **「📆 離線循環」**（10 秒免官網）或 **「🏫 校曆庫」**；"
                "若貴校有公開 Google 日曆／`.ics`，可點 **「🌐 官網/.ics」** 自動抓取：",
                "📅 **Bind School Calendar**: For primary schools or fixed Mon–Fri timetables, tap **`🏫 Weekly`**; "
                "for HK cycle-day schools, tap **`📆 Cycle Day`** (10-sec offline) or **`🏫 Cal Lib`**; "
                "for public Google Calendar / `.ics` feeds, tap **`🌐 Live .ics`**:",
            )
        await interaction.response.edit_message(
            content=content,
            embed=None,
            view=CalendarMenuView(self.db, self.cooldowns, self.user_id, force_bind=False),
        )

    async def _on_open_timetable_hub(self, interaction: discord.Interaction) -> None:
        user = self.db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        has_school = bool(user and user.get("school_key") and self.db.get_school(user["school_key"]))
        has_timetable = bool(user and (user.get("cycle_days") or (user.get("raw_class_template") or {}).get("grid")))
        content = _timetable_hub_content(lang, has_timetable=has_timetable, has_school=has_school)
        await interaction.response.edit_message(
            content=content,
            embed=None,
            view=TimetableMenuView(self.db, self.cooldowns, self.user_id),
        )

    async def _on_open_personal_hub(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                "⚙️ **個人設定與提醒**：修改你的個人選修科目或設定每晚私訊推播次日課表：",
                "⚙️ **Personal Settings & Reminders**: Change your electives or configure nightly next-day DM pushes:",
            ),
            embed=None,
            view=PersonalMenuView(self.db, self.cooldowns, self.user_id),
        )

    async def _on_open_dm_direct(self, interaction: discord.Interaction) -> None:
        user = self.db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        cur_time = (user or {}).get("dm_push_time") or "21:00"
        enabled = bool(user and user.get("dm_push_enabled"))
        status_s = (
            tr(lang, f"開啟（{cur_time} HKT）", f"Enabled ({cur_time} HKT)")
            if enabled
            else tr(lang, "關閉", "Off")
        )
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"🔔 **每晚定時私訊明天課表**：目前狀態 `{status_s}`。\n"
                "開啟後機器人僅在**明天要上課時**自動私訊提醒（週末與假期前一晚自動靜音不打擾），再也不怕漏帶體育服或書本！",
                f"🔔 **Nightly Next-Day Timetable DM**: Currently `{status_s}`.\n"
                "When enabled, the bot DMs you **only on evenings before a school day** (automatically quiet before weekends & holidays)!",
            ),
            embed=None,
            view=DmPushSettingsView(self.db, self.cooldowns, self.user_id),
        )

    async def _on_quick_redeem(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(ShareCodeRedeemModal(self.db, self.cooldowns, self.user_id))

    async def _on_open_more_hub(self, interaction: discord.Interaction) -> None:
        user = self.db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        has_timetable = bool(user and user.get("cycle_days"))
        content = (
            tr(
                lang,
                "🔗 **同班分享與資料管理**：10 秒輸入／生成同班分享碼、匯出 JSON 備份，或隨時清除你的個人資料：",
                "🔗 **Share & Data Management**: Redeem/create class share codes, export JSON backup, or delete your data:",
            )
            if has_timetable
            else tr(
                lang,
                "🔗 **同班分享與資料管理**：輸入同班 10 秒分享碼，或清除你已綁定的資料：",
                "🔗 **Share & Data Management**: Redeem a class share code or delete your data:",
            )
        )
        await interaction.response.edit_message(
            content=content,
            embed=None,
            view=MoreMenuView(self.db, self.cooldowns, self.user_id),
        )

    async def _on_open_language(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                "🌐 **切換介面語言 / Switch Interface Language**：\n請選擇你偏好的顯示語言（繁體中文／简体中文／English）：",
                "🌐 **Switch Interface Language / 切換介面語言**:\nChoose your preferred language (繁體中文 / 简体中文 / English):",
            ),
            embed=None,
            view=LanguagePickerView(self.db, self.cooldowns, self.user_id),
        )
