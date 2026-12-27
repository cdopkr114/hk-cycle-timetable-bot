"""Bind weekly, odd/even and offline cycle calendars."""

from __future__ import annotations

import re
import secrets

import discord

from db import CooldownManager, TimetableDB
from i18n import tr
from schedule_engine import normalize_week_parity, parse_date_ranges_text, parse_flexible_date
from ui_setup_common import (
    _ProfileChangeModal,
    StaleProfileError,
    current_profile,
    _dashboard_for_user,
    _user_lang,
    edit_or_send_modal_response,
    handle_ui_error,
    reject_stale_edit,
)
from ui_setup_common import _localize_modal_err


class OfflineCalendarModal(_ProfileChangeModal):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(
            db=db, user_id=user_id,
            title=tr(lang, "📆 離線循環周設定（無需官網 .ics）", "📆 Offline Cycle Day Setup")[:45]
        )
        self.cooldowns = cooldowns
        self.lang = lang
        today_iso = self.setup.local_now().date().isoformat()

        self.school_name = discord.ui.TextInput(
            placeholder=tr(lang, "例如：My Secondary School / MSS", "e.g. My Secondary School / MSS"),
            required=True,
            max_length=50,
        )
        self.cycle_len = discord.ui.TextInput(
            default="6",
            required=True,
            max_length=10,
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
            m_cl = re.fullmatch(r"(?:day\s*1\s*[-–~至]\s*)?(\d{1,2})\s*[天日]?", self.cycle_len.value.strip(), re.I)
            if not m_cl:
                raise ValueError(
                    tr(
                        lang,
                        "循環天數請填 2 到 14 之間的數字（例如 `6`）。",
                        "Cycle length must be an integer between 2 and 14 (e.g. `6`).",
                    )
                )
            c_len = int(m_cl.group(1))
            if not (2 <= c_len <= 14):
                raise ValueError(tr(lang, "循環天數必須介於 2 到 14 之間。", "Cycle length must be between 2 and 14."))

            raw_anchor = self.anchor_info.value.strip()
            m_full = re.match(r"^(\d{4}[-/]\d{1,2}[-/]\d{1,2})\s*(?:cycle\s*day\s*|day\s*|d\s*|第)?(\d{1,2})\s*[日天]?$", raw_anchor, re.I)
            m_day_only = re.match(r"^(?:cycle\s*day\s*|day\s*|d\s*|第)?(\d{1,2})\s*[日天]?$", raw_anchor, re.I)
            if m_full:
                anchor_d = parse_flexible_date(m_full.group(1)).isoformat()
                anchor_day = int(m_full.group(2))
            elif m_day_only:
                anchor_d = self.setup.local_now().date().isoformat()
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
            err_l = _localize_modal_err(str(err), lang)
            await interaction.response.send_message(
                tr(lang, f"⚠️ 輸入格式有誤：{err_l}", f"⚠️ Invalid input: {err_l}"),
                ephemeral=True,
            )
            return

        use_hk = self.hk_holidays.value.strip().lower() in ("是", "y", "yes", "true", "1", "對", "对")
        s_name = self.school_name.value.strip()
        try:
            with current_profile(self.db, self.user_id, self._revision):
                school_key = f"offline-{secrets.token_hex(6)}"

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
                self.db.leave_managed_class(self.user_id)
                self.db.upsert_user(self.user_id, school_key=school_key, clear_calibration=True)
        except StaleProfileError:
            await reject_stale_edit(interaction, lang)
            return
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await edit_or_send_modal_response(
            interaction,
            content=tr(
                lang,
                f"✅ **離線循環周已設定完成！**（{s_name} · Day 1–{c_len} · 基準 `{anchor_d} = Day {anchor_day}`）",
                f"✅ **Offline Cycle Calendar saved!** ({s_name} · Day 1–{c_len} · Anchor `{anchor_d} = Day {anchor_day}`)",
            ),
            embed=embed,
            view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="OfflineCalendarModal")


class OddEvenCalendarModal(_ProfileChangeModal):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(
            db=db, user_id=user_id,
            title=tr(lang, "🗓️ 固定單雙周設定（Week A / Week B）", "🗓️ Fixed Odd/Even Week (Week A / B)")[:45]
        )
        self.cooldowns = cooldowns
        self.lang = lang
        today_iso = self.setup.local_now().date().isoformat()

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
                anchor_d = self.setup.local_now().date().isoformat()
                anchor_week = normalize_week_parity(raw_anchor)

            holidays_list = parse_date_ranges_text(
                self.custom_holidays.value,
                default_label=tr(lang, "學校假期", "School Holiday"),
                strict=True,
            )
        except ValueError as err:
            err_l = _localize_modal_err(str(err), lang)
            await interaction.response.send_message(
                tr(lang, f"⚠️ 輸入格式有誤：{err_l}", f"⚠️ Invalid input: {err_l}"),
                ephemeral=True,
            )
            return

        use_hk = self.hk_holidays.value.strip().lower() in ("是", "y", "yes", "true", "1", "對", "对")
        s_name = self.school_name.value.strip()
        try:
            with current_profile(self.db, self.user_id, self._revision):
                school_key = f"oddeven-{secrets.token_hex(6)}"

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
                self.db.leave_managed_class(self.user_id)
                self.db.upsert_user(self.user_id, school_key=school_key, clear_calibration=True)
        except StaleProfileError:
            await reject_stale_edit(interaction, lang)
            return
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await edit_or_send_modal_response(
            interaction,
            content=tr(
                lang,
                f"✅ **固定單雙周已設定完成！**（{s_name} · 基準 `{anchor_d} = Week {anchor_week}` · 假期不順延）\n"
                "💡 匯入課表時請以 **Week A = `1–5`（週一至五）**、**Week B = `6–10`（週一至五）** 填寫節次即可。",
                f"✅ **Fixed Odd/Even Week saved!** ({s_name} · Anchor `{anchor_d} = Week {anchor_week}` · holidays do not shift)\n"
                "💡 When importing, map **Week A Mon–Fri to `1–5`** and **Week B Mon–Fri to `6–10`**.",
            ),
            embed=embed,
            view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="OddEvenCalendarModal")


class WeeklyCalendarModal(_ProfileChangeModal):
    """Fixed Monday-Friday calendar setup (ideal for HK primary schools & fixed-week secondary schools)."""

    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(db=db, user_id=user_id, title=tr(lang, "🏫 固定星期一至五（小學／固定週）", "🏫 Fixed Weekly (Primary Mon–Fri)")[:45])
        self.cooldowns = cooldowns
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
            err_l = _localize_modal_err(str(err), lang)
            await interaction.response.send_message(
                tr(lang, f"⚠️ 輸入格式有誤：{err_l}", f"⚠️ Invalid date format: {err_l}"),
                ephemeral=True,
            )
            return

        use_hk = self.hk_holidays.value.strip().lower() in ("是", "y", "yes", "true", "1", "對", "对")
        s_name = self.school_name.value.strip()
        try:
            with current_profile(self.db, self.user_id, self._revision):
                school_key = f"weekly-{secrets.token_hex(6)}"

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
                self.db.leave_managed_class(self.user_id)
                self.db.upsert_user(self.user_id, school_key=school_key, clear_calibration=True)
        except StaleProfileError:
            await reject_stale_edit(interaction, lang)
            return
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await edit_or_send_modal_response(
            interaction,
            content=tr(
                lang,
                f"✅ **固定星期一至五校曆已設定完成！**（{s_name} · 週一至週五固定對應 `1–5` · 假期不順延）",
                f"✅ **Fixed Weekly (Mon–Fri) calendar saved!** ({s_name} · Mon–Fri map to slots `1–5` · holidays never shift weekdays)",
            ),
            embed=embed,
            view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="WeeklyCalendarModal")
