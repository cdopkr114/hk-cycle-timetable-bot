#!/usr/bin/env python3
"""
ui_setup.py
Mobile-first ephemeral Discord UI components for /setup and /calibrate:
- Website .ics auto-discovery modal (with SSRF guard & friendly offline fallback)
- Co-primary Offline Cycle Calculator modal (with built-in HK holidays + custom holidays)
- Track B Free-AI Prompt display + Paste JSON modal
- Dynamic Elective Dropdown picker (preserving per-period special room overrides)
- Bell preset selector (7/8/9 periods)
- 10-second Classmate Share Code create & redeem modals
- Typhoon / Black Rainstorm 1-Tap Day Calibration modal & reset
- 2-step Privacy Delete confirmation view
"""

from __future__ import annotations

import asyncio
import json
from datetime import date
from typing import Any

import discord

from db import CooldownManager, TimetableDB
from hk_holidays import BELL_PRESETS, get_default_bell_schedule
from schedule_engine import (
    DEFAULT_CONFIG_PATH,
    discover_school_ics,
    expand_date_ranges,
    get_local_now,
    make_school_key,
    parse_date_ranges_text,
    parse_flexible_date,
)
from ssrf_guard import FetchBlockedError, SSRFBlockedError
from timetable_parser import (
    AI_CONVERSION_PROMPT,
    build_elective_option_entries,
    parse_ai_json_timetable,
    resolve_template_with_electives,
)
from ui_embeds import build_setup_dashboard_embed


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
    target_school = school_key if school_key is not None else (existing or {}).get("school_key")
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

    user_rec = db.upsert_user(
        user_id,
        school_key=target_school,
        class_name=resolved["class_name"],
        homeroom=resolved["homeroom"],
        electives_summary=resolved["electives_summary"],
        bell_schedule=resolved["bell_schedule"],
        subjects=resolved["subjects"],
        cycle_days=resolved["cycle_days"],
        raw_class_template=template,
        day_tips=resolved["day_tips"],
    )
    return user_rec, needs_picker


def _dashboard_for_user(db: TimetableDB, user_id: str) -> tuple[discord.Embed, dict[str, Any] | None]:
    user = db.get_user(user_id)
    school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
    return build_setup_dashboard_embed(user, school), user


# ==================== Elective Picker ====================


class _ElectiveGroupSelect(discord.ui.Select):
    def __init__(self, group_name: str, options_list: list[dict[str, str]], parent_view: "ElectivePickerView") -> None:
        self.group_name = group_name
        self.parent_view = parent_view
        entries = build_elective_option_entries(options_list)[:25]
        select_options: list[discord.SelectOption] = []
        for idx, entry in enumerate(entries):
            desc_parts = [p for p in (entry.get("teacher"), entry.get("room")) if p]
            select_options.append(
                discord.SelectOption(
                    label=entry["label"],
                    value=entry["option_id"],
                    description=(" · ".join(desc_parts) if desc_parts else "點擊選擇此科目")[:100],
                    default=(idx == 0),
                )
            )
        super().__init__(
            placeholder=f"選擇 {group_name} 科目...",
            min_values=1,
            max_values=1,
            options=select_options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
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
        super().__init__(timeout=600)
        self.db = db
        self.user_id = user_id
        self.template = template
        self.cooldowns = cooldowns or CooldownManager()
        self.selected: dict[str, str] = {}
        groups: dict[str, list[dict[str, str]]] = template.get("elective_groups") or {}
        for g_name, opts in list(groups.items())[:4]:
            entries = build_elective_option_entries(opts)
            if entries:
                self.selected[g_name] = entries[0]["option_id"]
                self.add_item(_ElectiveGroupSelect(g_name, opts, self))

    @discord.ui.button(label="✅ 確認選修並生成個人課表", style=discord.ButtonStyle.success, row=4)
    async def confirm_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message("只有本人可以確認設定哦。", ephemeral=True)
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
            content=f"🎉 **個人選修已綁定完成！** 你的選修組合：`{resolved['electives_summary']}`\n現在隨時敲 `/timetable` 就可以查課表啦！",
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )

    @discord.ui.button(label="⬅️ 返回設定主頁", style=discord.ButtonStyle.secondary, row=4)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message("只有本人可以操作哦。", ephemeral=True)
            return
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )


# ==================== Modals ====================


class WebsiteIcsModal(discord.ui.Modal, title="🌐 自動探測學校官網校曆 (.ics)"):
    url_input = discord.ui.TextInput(
        label="貼上學校官網校曆頁網址（或公開 .ics 連結）",
        placeholder="https://www.yourschool.edu.hk/school-calendar/",
        required=True,
        max_length=500,
    )
    school_name_input = discord.ui.TextInput(
        label="學校簡稱（選填，方便顯示在卡片頂部）",
        placeholder="例如：ABCSS（留空自動從網頁讀取）",
        required=False,
        max_length=40,
    )

    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        super().__init__()
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = user_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        wait_s = self.cooldowns.check_and_touch(self.user_id, "ics_discover", 15.0)
        if wait_s > 0:
            await interaction.response.send_message(
                f"⏳ 請稍候 `{wait_s}` 秒後再探測網址（保護學校官網流量）。",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        raw_url = self.url_input.value.strip()
        custom_name = self.school_name_input.value.strip()
        try:
            info = await asyncio.to_thread(discover_school_ics, raw_url)
        except (SSRFBlockedError, FetchBlockedError, ValueError) as err:
            await interaction.followup.send(
                f"⚠️ **未能自動連線該校曆源**：\n{err}\n\n"
                "👉 可回到 `/setup` 點 **「📆 離線循環周（免官網）」**，只需填今天是 Day X 就能立即使用！",
                ephemeral=True,
            )
            return
        except Exception as err:
            await interaction.followup.send(
                f"⚠️ 探測校曆時發生未預期錯誤：`{err}`\n建議改用「📆 離線循環周（免官網）」。",
                ephemeral=True,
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
        self.db.upsert_user(self.user_id, school_key=school["school_key"])
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.followup.send(
            f"✅ **成功綁定學校公開校曆！** 已自動抓回 `{info['cycle_days_count']}` 天循環日（Day 1–{info['cycle_length']}）與 `{info['events_count']}` 條活動。",
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
            ephemeral=True,
        )


class OfflineCalendarModal(discord.ui.Modal, title="📆 離線循環周設定（無需官網 .ics）"):
    school_name = discord.ui.TextInput(
        label="學校名稱或簡稱",
        placeholder="例如：My Secondary School / MSS",
        required=True,
        max_length=50,
    )
    cycle_len = discord.ui.TextInput(
        label="循環總天數（例如 Day 1–6 填 6，Day 1–7 填 7）",
        default="6",
        required=True,
        max_length=2,
    )
    anchor_info = discord.ui.TextInput(
        label="校準基準（格式：YYYY-MM-DD DayX，或只填今天 Day幾）",
        placeholder="例如：2026-12-06 Day 1  或只填  Day 3",
        required=True,
        max_length=30,
    )
    hk_holidays = discord.ui.TextInput(
        label="自動套用香港法定公眾假期？（填 是 / 否）",
        default="是",
        required=True,
        max_length=5,
    )
    custom_holidays = discord.ui.TextInput(
        label="額外學校假期／考試日（選填，逗號分隔）",
        placeholder="例如：2026-12-21..2027-01-01 聖誕假期, 2027-02-02 旅行日",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=500,
    )

    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        super().__init__()
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = user_id
        today_iso = get_local_now().date().isoformat()
        self.anchor_info.placeholder = f"例如：{today_iso} Day 1  或只填  Day 3"

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            c_len = int(self.cycle_len.value.strip())
            if not (2 <= c_len <= 14):
                raise ValueError("循環天數必須介於 2 到 14 之間。")

            raw_anchor = self.anchor_info.value.strip()
            import re

            m_full = re.match(r"^(\d{4}[-/]\d{1,2}[-/]\d{1,2})\s*(?:day\s*|d\s*)?(\d{1,2})$", raw_anchor, re.I)
            m_day_only = re.match(r"^(?:day\s*|d\s*)?(\d{1,2})$", raw_anchor, re.I)
            if m_full:
                anchor_d = parse_flexible_date(m_full.group(1)).isoformat()
                anchor_day = int(m_full.group(2))
            elif m_day_only:
                anchor_d = get_local_now().date().isoformat()
                anchor_day = int(m_day_only.group(1))
            else:
                raise ValueError("校準基準格式請填 `YYYY-MM-DD DayX` 或只填 `Day X`（例如 `Day 3`）。")

            if not (1 <= anchor_day <= c_len):
                raise ValueError(f"基準 Day 必須介於 1 到 {c_len} 之間。")

            holidays_list = parse_date_ranges_text(
                self.custom_holidays.value,
                default_label="學校假期",
                strict=True,
            )
        except ValueError as err:
            await interaction.response.send_message(f"⚠️ 輸入格式有誤：{err}", ephemeral=True)
            return

        use_hk = self.hk_holidays.value.strip().lower() in ("是", "y", "yes", "true", "1", "對")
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
            content=f"✅ **離線循環周已設定完成！**（{s_name} · Day 1–{c_len} · 基準 `{anchor_d} = Day {anchor_day}`）",
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )


class ShareCodeRedeemModal(discord.ui.Modal, title="🔗 輸入同班 10 秒分享碼"):
    code_input = discord.ui.TextInput(
        label="貼上同班同學分享給你的代碼",
        placeholder="例如：HK-7F3K9A",
        required=True,
        max_length=20,
    )

    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        super().__init__()
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = user_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        redeemed = self.db.redeem_share_code(self.code_input.value)
        if redeemed is None:
            await interaction.response.send_message(
                "⚠️ 找不到這個分享碼，或該分享碼已過期／已被刪除。",
                ephemeral=True,
            )
            return

        payload = redeemed["payload"]
        template = payload.get("template") or {}
        school_key = redeemed["school_key"] or None
        _, needs_picker = apply_template_to_user(self.db, self.user_id, template, school_key=school_key)

        if needs_picker:
            await interaction.response.edit_message(
                content=(
                    f"✅ **成功套用分享碼 `{redeemed['code']}`**（已複製學校校曆＋全班課表框架）！\n"
                    "👇 請在下方下拉選單點選**你自己的選修科目**，按確認就 10 秒完工啦："
                ),
                embed=None,
                view=ElectivePickerView(self.db, self.user_id, template, self.cooldowns),
            )
        else:
            embed, _ = _dashboard_for_user(self.db, self.user_id)
            await interaction.response.edit_message(
                content=f"✅ **成功套用分享碼 `{redeemed['code']}`**！現在隨時可敲 `/timetable` 查課表啦！",
                embed=embed,
                view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
            )


class PasteAiJsonModal(discord.ui.Modal, title="📥 貼上 AI 轉換後的課表 JSON"):
    json_input = discord.ui.TextInput(
        label="貼上 JSON（支援直接貼入 ```json ... ``` 程式碼框）",
        style=discord.TextStyle.paragraph,
        placeholder='{"class_name": "4A", "cycle_length": 6, "grid": {...}}',
        required=True,
        max_length=4000,
    )

    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        super().__init__()
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = user_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        parsed = parse_ai_json_timetable(self.json_input.value)
        if not parsed["ok"]:
            await interaction.response.send_message(
                f"⚠️ **JSON 匯入失敗**：{parsed['error']}",
                ephemeral=True,
            )
            return

        template = parsed["template"]
        _, needs_picker = apply_template_to_user(self.db, self.user_id, template)
        if needs_picker:
            await interaction.response.edit_message(
                content="✅ **JSON 課表格式驗證成功！**\n👇 偵測到選修組別，請點選你的個人選修科目：",
                embed=None,
                view=ElectivePickerView(self.db, self.user_id, template, self.cooldowns),
            )
        else:
            embed, _ = _dashboard_for_user(self.db, self.user_id)
            await interaction.response.edit_message(
                content="✅ **個人 JSON 課表匯入成功！** 隨時敲 `/timetable` 即可使用。",
                embed=embed,
                view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
            )


class CalibrationModal(discord.ui.Modal, title="🌀 颱風 / 黑雨後手動校準 Day"):
    actual_day = discord.ui.TextInput(
        label="指定日期實際上是 Day 幾？（只填數字，例如 3）",
        placeholder="例如：3",
        required=True,
        max_length=2,
    )
    anchor_date = discord.ui.TextInput(
        label="校準生效日期（預設今天，格式 YYYY-MM-DD）",
        placeholder="YYYY-MM-DD（留空或預設今天）",
        required=True,
        max_length=10,
    )
    suspended_dates = discord.ui.TextInput(
        label="停課／八號風球日期（選填，支援 2026-09-02..2026-09-03）",
        placeholder="例如：2026-09-02 或 2026-09-02..2026-09-03",
        required=False,
        max_length=120,
    )

    def __init__(self, db: TimetableDB, user_id: str) -> None:
        super().__init__()
        self.db = db
        self.user_id = user_id
        self.anchor_date.default = get_local_now().date().isoformat()

    async def on_submit(self, interaction: discord.Interaction) -> None:
        user = self.db.get_user(self.user_id)
        if user is None:
            await interaction.response.send_message("請先執行 `/setup` 建立課表後再校準哦！", ephemeral=True)
            return
        school = self.db.get_school(user["school_key"]) if user.get("school_key") else None
        cycle_len = int((school or {}).get("cycle_length") or len(user.get("cycle_days") or {}) or 6)

        try:
            d_val = int(self.actual_day.value.strip())
            if not (1 <= d_val <= cycle_len):
                raise ValueError(f"Day 必須介於 1 到 {cycle_len} 之間。")
            a_date = parse_flexible_date(self.anchor_date.value.strip()).isoformat()
            susp_ranges = parse_date_ranges_text(self.suspended_dates.value, strict=True)
            susp_dates = expand_date_ranges(susp_ranges)
            if a_date in susp_dates:
                raise ValueError(f"校準生效日 {a_date} 不能同時列為停課日哦（請將校準生效日設為復課當天）！")
        except ValueError as err:
            await interaction.response.send_message(f"⚠️ 格式有誤：{err}", ephemeral=True)
            return

        cal_payload = {
            "anchor_date": a_date,
            "anchor_day": d_val,
            "cycle_length": cycle_len,
            "suspended_dates": susp_dates,
            "note": "manual_calibration",
        }
        self.db.update_user_calibration(self.user_id, cal_payload)
        await interaction.response.send_message(
            f"🌀 **已校準完成！** 自 `{a_date}` 起按 `Day {d_val}` 順延推算（Day 1–{cycle_len}）。\n"
            "💡 以後學校官網 `.ics` 更新好，隨時可用 `/calibrate` 點「恢復跟隨官網」還原！",
            ephemeral=True,
        )


# ==================== Secondary Views ====================


class AiTrackBView(discord.ui.View):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        super().__init__(timeout=600)
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = user_id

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


class BellPresetView(discord.ui.View):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        super().__init__(timeout=300)
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = user_id
        options = [
            discord.SelectOption(label=meta["label"], value=key)
            for key, meta in BELL_PRESETS.items()
        ]
        sel = discord.ui.Select(placeholder="選擇節數與鐘點時間表預設...", options=options, row=0)
        sel.callback = self._on_select  # type: ignore[method-assign]
        self.add_item(sel)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message("只有本人可以修改哦。", ephemeral=True)
            return
        chosen = interaction.data["values"][0]  # type: ignore[index]
        bell = get_default_bell_schedule(chosen)
        self.db.upsert_user(self.user_id, bell_schedule=bell)
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=f"⏱️ **已切換鐘點時間表預設：** `{BELL_PRESETS[chosen]['label']}`",
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )

    @discord.ui.button(label="⬅️ 返回設定主頁", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message("只有本人可以操作哦。", ephemeral=True)
            return
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=None,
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
        self.user_id = user_id
        self.cooldowns = cooldowns or CooldownManager()
        self.from_setup = from_setup
        if from_setup:
            back_btn = discord.ui.Button(label="⬅️ 返回設定主頁", style=discord.ButtonStyle.secondary, row=1)
            back_btn.callback = self._back_to_setup  # type: ignore[method-assign]
            self.add_item(back_btn)

    async def _back_to_setup(self, interaction: discord.Interaction) -> None:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message("只有本人可以操作哦。", ephemeral=True)
            return
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )

    @discord.ui.button(label="🌀 設定今日為 Day X", style=discord.ButtonStyle.primary, row=0)
    async def set_day_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message("只有本人可以校準哦。", ephemeral=True)
            return
        await interaction.response.send_modal(CalibrationModal(self.db, self.user_id))

    @discord.ui.button(label="🔄 恢復跟隨官網 .ics / 原始基準", style=discord.ButtonStyle.secondary, row=0)
    async def reset_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message("只有本人可以重設哦。", ephemeral=True)
            return
        self.db.update_user_calibration(self.user_id, None)
        if self.from_setup:
            embed, _ = _dashboard_for_user(self.db, self.user_id)
            await interaction.response.edit_message(
                content="✅ 已清除手動覆蓋，恢復跟隨學校原校曆！",
                embed=embed,
                view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
            )
        else:
            await interaction.response.send_message("✅ 已清除手動覆蓋，恢復跟隨學校原校曆！", ephemeral=True)


class ConfirmDeleteView(discord.ui.View):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        super().__init__(timeout=120)
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = user_id

    @discord.ui.button(label="⚠️ 確認徹底刪除我的全部資料", style=discord.ButtonStyle.danger)
    async def confirm_delete_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message("只有本人可以刪除自己的資料哦。", ephemeral=True)
            return
        stats = self.db.delete_user_data(self.user_id, delete_created_share_codes=True)
        await interaction.response.edit_message(
            content=(
                "🗑️ **你的全部個人資料已從資料庫徹底清除！**\n"
                f"- 已移除個人課表：`{stats['deleted_users']}` 筆\n"
                f"- 已撤銷你建立的分享碼：`{stats['deleted_share_codes']}` 個\n"
                f"- 已清理孤立學校快取：`{stats['cleaned_orphan_schools']}` 間\n\n"
                "隨時想重新使用，再敲 `/setup` 就好！"
            ),
            embed=None,
            view=None,
        )

    @discord.ui.button(label="取消", style=discord.ButtonStyle.secondary)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content="已取消刪除操作，你的資料完好無損。",
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )


# ==================== Main /setup Dashboard View ====================


class SetupDashboardView(discord.ui.View):
    def __init__(
        self,
        db: TimetableDB,
        user_id: str,
        cooldowns: CooldownManager | None = None,
    ) -> None:
        super().__init__(timeout=600)
        self.db = db
        self.user_id = str(user_id)
        self.cooldowns = cooldowns or CooldownManager()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message("這是另一位同學的私人設定精靈，請自行輸入 `/setup` 開啟哦！", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="🌐 官網網址 / .ics", style=discord.ButtonStyle.primary, row=0)
    async def web_ics_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(WebsiteIcsModal(self.db, self.cooldowns, self.user_id))

    @discord.ui.button(label="📆 離線循環周（免官網）", style=discord.ButtonStyle.primary, row=0)
    async def offline_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(OfflineCalendarModal(self.db, self.cooldowns, self.user_id))

    @discord.ui.button(label="🔗 輸入同班 10 秒分享碼", style=discord.ButtonStyle.success, row=0)
    async def redeem_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(ShareCodeRedeemModal(self.db, self.cooldowns, self.user_id))

    @discord.ui.button(label="📄 上傳課表 PDF", style=discord.ButtonStyle.secondary, row=1)
    async def pdf_hint_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            "📄 **Track A — 零成本 PDF 課表匯入方法**：\n"
            "在訊息欄輸入 `/setup` 時點選可選參數 **`課表pdf`** 直接上傳學校班別課表 PDF（上限 2 MB / 3 頁），系統會自動清洗時間字串與合併選修對照表，並彈出選修下拉選單！\n\n"
            "💡 如果你們學校用圖片版 PDF 或特殊排版，點旁邊 **「🤖 拍照/任意格式（免費 AI 轉 JSON）」** 一樣 10 秒匯入！",
            ephemeral=True,
        )

    @discord.ui.button(label="🤖 拍照/任意格式（免費 AI 轉 JSON）", style=discord.ButtonStyle.secondary, row=1)
    async def ai_json_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(
            content=(
                "🤖 **Track B — 萬能零 AI 成本匯入法（支援 eClass / aSc / WebSAMS / 手機拍照截圖）**\n"
                "1️⃣ **長按複製下面這段 Prompt**，連同你的課表截圖或 PDF 丟給任何你常用的免費 AI：\n"
                f"```text\n{AI_CONVERSION_PROMPT}\n```\n"
                "2️⃣ 複製 AI 輸出的 JSON，點下方綠色按鈕貼回匯入（若 JSON 太長，也可存成 `.json` 檔用 `/setup json檔案:<檔案>` 上傳）！"
            ),
            embed=None,
            view=AiTrackBView(self.db, self.cooldowns, self.user_id),
        )

    @discord.ui.button(label="✨ 載入虛構示例體驗", style=discord.ButtonStyle.secondary, row=1)
    async def demo_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        apply_demo_profile(self.db, self.user_id)
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content="✨ **已載入虛構示例學校與 4A 班課表！** 現在立刻敲 `/timetable` 體驗彩色課表卡片與雙拉表切換吧！",
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )

    @discord.ui.button(label="🎯 選擇我的選修科", style=discord.ButtonStyle.primary, row=2)
    async def electives_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        user = self.db.get_user(self.user_id)
        tpl = (user or {}).get("raw_class_template") or {}
        if not (tpl.get("elective_groups") or {}):
            await interaction.response.send_message(
                "ℹ️ 你目前匯入的課表沒有設定選修分組（或已經是個人完整課表）。",
                ephemeral=True,
            )
            return
        await interaction.response.edit_message(
            content="🎯 請在下方下拉選單點選你的個人選修科目（單節特例課室覆蓋會自動保留）：",
            embed=None,
            view=ElectivePickerView(self.db, self.user_id, tpl, self.cooldowns),
        )

    @discord.ui.button(label="⏱️ 鐘點／壓縮時間表", style=discord.ButtonStyle.secondary, row=2)
    async def bell_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(
            content="⏱️ 請選擇接近貴校節數的鐘點時間表預設：",
            embed=None,
            view=BellPresetView(self.db, self.cooldowns, self.user_id),
        )

    @discord.ui.button(label="🔗 生成同班 10 秒分享碼", style=discord.ButtonStyle.success, row=2)
    async def create_share_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        wait_s = self.cooldowns.check_and_touch(self.user_id, "share_create", 10.0)
        if wait_s > 0:
            await interaction.response.send_message(f"⏳ 請 `{wait_s}` 秒後再產生分享碼。", ephemeral=True)
            return

        user = self.db.get_user(self.user_id)
        if not user or not user.get("cycle_days"):
            await interaction.response.send_message("⚠️ 請先匯入班別課表後再產生分享碼哦！", ephemeral=True)
            return
        school_key = user.get("school_key") or ""
        tpl = user.get("raw_class_template") or {
            "class_name": user.get("class_name", ""),
            "homeroom": user.get("homeroom", ""),
            "bell_schedule": user.get("bell_schedule") or get_default_bell_schedule("hk_7p"),
            "subjects": user.get("subjects") or {},
            "elective_groups": {},
            "grid": user.get("cycle_days") or {},
            "day_tips": user.get("day_tips") or {},
        }
        code = self.db.create_share_code(self.user_id, school_key, {"template": tpl})
        await interaction.response.send_message(
            f"🔗 **你的同班 10 秒分享碼已產生：`{code}`**\n"
            f"把這句複製給同班同學即可（**不含你個人的選修或隱私**）：\n"
            f"```text\n/setup 同班分享碼:{code}\n```",
            ephemeral=True,
        )

    @discord.ui.button(label="🌀 颱風/黑雨校準 Day", style=discord.ButtonStyle.secondary, row=3)
    async def calibrate_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(
            content="🌀 **颱風／黑雨／特別停課後手動校準**：可手動指定某日起實際為 Day X，或一鍵恢復跟隨官網。",
            embed=None,
            view=CalibrationView(self.db, self.user_id, self.cooldowns, from_setup=True),
        )

    @discord.ui.button(label="🗑️ 刪除我的所有資料", style=discord.ButtonStyle.danger, row=3)
    async def delete_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(
            content="⚠️ **確定要刪除你在本機器人內的全部個人課表、校準與分享碼嗎？**（此操作無法復原）",
            embed=None,
            view=ConfirmDeleteView(self.db, self.cooldowns, self.user_id),
        )
