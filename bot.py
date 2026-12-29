#!/usr/bin/env python3
"""
bot.py
HK Cycle Timetable Bot v2.0 — Single-process Python + SQLite Discord bot tailored
for Hong Kong secondary schools (Day 1–N cycle days, compressed timetables,
dual-track zero-AI-cost import, offline cycle engine + Typhoon calibration,
10-second classmate share codes, User Install & persistent timetable cards).
"""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import shutil
import signal
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import discord
from discord import app_commands
from dotenv import load_dotenv

from db import CooldownManager, TimetableDB
from i18n import normalize_lang, to_zh_hans, tr
from ops_metrics import record_metrics
from notification_service import DeliverySlot, delivery_decision, record_unsent_dm
from schedule_engine import (
    build_user_schedule_payload,
    get_local_now,
    get_tz,
    sync_school_calendar,
)
from ui_class_admin import ClassAdminDashboardView, resolve_class_console_state
from ui_embeds import static_dm_card, build_public_schedule, build_class_admin_embed, build_setup_dashboard_embed, build_timetable_embed
from ui_setup import (
    CalibrationModal,
    CalibrationView,
    SetupDashboardView,
    ShareBotView,
    apply_demo_profile,
    can_try_demo,
    build_share_bot_payload,
    resolve_interaction_client_id,
)
from ui_setup_common import (
    _OneShotConfirmation, _OwnerScopedModal, StaleProfileError, error_location, handle_ui_error, is_bot_dm,
    is_interaction_handled, resolve_locale_lang, timetable_revision,
)

TIMETABLE_MENU_OPTIONS: list[tuple[str, str, str, str]] = [
    ("next_school", "下一個上課天（預設）", "🎒", "自動定位最近一個上課日（放學後自動切換下一天）"),
    ("today", "今天", "📅", "查看今天的校曆與個人課表"),
    ("tomorrow", "明天", "🌅", "查看明天的校曆與個人課表"),
    ("day_after", "後天", "🗓️", "查看後天的校曆與個人課表"),
    ("week", "本周（未來 7 天）", "📆", "按天分欄速覽未來 7 天活動與課表"),
    ("refresh", "刷新官網校曆", "🔄", "立即直連學校公開日曆源重新抓取最新數據"),
]

SLASH_EN_TRANSLATIONS: dict[str, str] = {
    # Command descriptions (<= 100 chars)
    "setup_desc": "Open 20s mobile setup wizard: school calendar, PDF/JSON timetable, electives & share codes",
    "timetable_desc": "Live school calendar & timetable card (next school day by default; private in servers)",
    "calibrate_desc": "🌀 Calibrate Cycle Day / Week A-B after typhoon, rainstorm, or special suspension",
    "share_desc": "📣 Share this HK school timetable bot with classmates (1-tap User Install & server invite)",
    "class_desc": "🏫 B2C2B Class Sync Console: manage once, sync timetable & typhoon calibration to all classmates",
    # /timetable parameter names (must be lowercase, <= 32 chars, no spaces)
    "param_option_name": "option",
    "param_custom_name": "date",
    "param_private_name": "private",
    # /timetable parameter descriptions (<= 100 chars)
    "param_option_desc": "Select view (leave empty for Next School Day)",
    "param_custom_desc": "Optional: type Day 3, Mon, 12-07, or 2027-01-05",
    "param_private_desc": "Private in servers by default; set False to preview public lesson times",
    # /timetable choice labels (<= 100 chars)
    "choice_next_school": "🎒 Next School Day (Default)",
    "choice_today": "📅 Today",
    "choice_tomorrow": "🌅 Tomorrow",
    "choice_day_after": "🗓️ Day After Tomorrow",
    "choice_week": "📆 This Week (Next 7 Days)",
    "choice_refresh": "🔄 Refresh Official Calendar",
}


class TimetableTranslator(app_commands.Translator):
    """Native Discord slash-command localizer for zh-TW, zh-CN, and English clients."""

    async def translate(
        self,
        string: app_commands.locale_str,
        locale: discord.Locale,
        context: app_commands.TranslationContextTypes,
    ) -> str | None:
        key = string.extras.get("key") if isinstance(string.extras, dict) else None
        if locale in (discord.Locale.american_english, discord.Locale.british_english):
            if key and key in SLASH_EN_TRANSLATIONS:
                return SLASH_EN_TRANSLATIONS[key]
            return None
        if locale == discord.Locale.chinese:
            return to_zh_hans(string.message)
        if locale == discord.Locale.taiwan_chinese:
            return string.message
        return None


LOG_MAX_BYTES = 2 * 1024 * 1024  # 2 MB cap (rotates in-place safely for systemd O_APPEND)


def rotate_log_file_if_needed(
    log_path: Path | str | None = None,
    *,
    max_bytes: int = LOG_MAX_BYTES,
) -> bool:
    """Copy oversized bot.log to bot.log.1 and truncate in-place (with symlink guard and 0600 perms)."""
    target = Path(log_path) if log_path is not None else (Path(__file__).resolve().parent / "bot.log")
    try:
        if target.is_symlink() or not target.exists() or target.stat().st_size <= max_bytes:
            return False
        backup = target.with_name(f"{target.name}.1")
        if backup.is_symlink():
            return False
        shutil.copyfile(target, backup)
        try:
            os.chmod(backup, 0o600)
        except OSError:
            pass
        with open(target, "r+b") as fh:
            fh.truncate(0)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
        return True
    except OSError:
        return False


def _msg_is_ephemeral(interaction: Any) -> bool:
    """Read message ephemeral flag when present; safely default to private outside bot DMs."""
    msg = getattr(interaction, "message", None)
    if msg is None:
        return not is_bot_dm(interaction)
    flags = getattr(msg, "flags", None)
    if flags is None:
        return not is_bot_dm(interaction)
    return bool(getattr(flags, "ephemeral", False))


def _check_card_owner(interaction: discord.Interaction, fallback_owner_id: str | None = None) -> bool:
    """
    Verify card ownership even after bot restarts (persistent views):
    uses Discord's message.interaction_metadata.user when present, falling back to owner_id.
    """
    msg = getattr(interaction, "message", None)
    meta = getattr(msg, "interaction_metadata", None) if msg is not None else None
    orig_user = getattr(meta, "user", None)
    if orig_user is not None:
        return str(orig_user.id) == str(interaction.user.id)
    if fallback_owner_id:
        return str(interaction.user.id) == str(fallback_owner_id)
    if bool(getattr(getattr(msg, "flags", None), "ephemeral", False)):
        return True
    if is_bot_dm(interaction):
        return True
    return False


def _user_lang(db: TimetableDB, user_id: str | int) -> str:
    user = db.get_user(str(user_id))
    return normalize_lang((user or {}).get("language"))


def _resolve_interaction_lang(db: TimetableDB, interaction: discord.Interaction | Any) -> str:
    """Resolve saved user language, falling back to Discord client locale for first-time users."""
    uid = str(getattr(getattr(interaction, "user", None), "id", "") or "")
    user = db.get_user(uid) if uid else None
    if user and user.get("language"):
        return normalize_lang(user["language"])
    return resolve_locale_lang(interaction)


def _get_timetable_menu_options(lang: str = "zh-Hant") -> list[tuple[str, str, str, str]]:
    return [
        ("next_school", tr(lang, "下一個上課天（預設）", "Next School Day (Default)"), "🎒", tr(lang, "自動定位最近一個上課日（放學後自動切換下一天）", "Auto-focus next active school day")),
        ("today", tr(lang, "今天", "Today"), "📅", tr(lang, "查看今天的校曆與個人課表", "View today's schedule")),
        ("tomorrow", tr(lang, "明天", "Tomorrow"), "🌅", tr(lang, "查看明天的校曆與個人課表", "View tomorrow's schedule")),
        ("day_after", tr(lang, "後天", "In 2 Days"), "🗓️", tr(lang, "查看後天的校曆與個人課表", "View schedule in 2 days")),
        ("week", tr(lang, "本周（未來 7 天）", "Next 7 Days"), "📆", tr(lang, "按天分欄速覽未來 7 天活動與課表", "7-day compact overview")),
        ("refresh", tr(lang, "刷新官網校曆", "Refresh Live .ics"), "🔄", tr(lang, "立即直連學校公開日曆源重新抓取最新數據", "Fetch latest school .ics feed")),
    ]


async def _edit_or_followup_timetable(
    interaction: discord.Interaction,
    *,
    embed: discord.Embed,
    view: discord.ui.View | None,
    ephemeral: bool,
) -> None:
    """Update the timetable card in place, falling back to followup if the original token/message expired."""
    # Never replace an old public card with a newly rendered personal schedule.
    if not ephemeral and not is_bot_dm(interaction):
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)
        return
    try:
        await interaction.edit_original_response(embed=embed, view=view)
    except discord.HTTPException:
        send_kwargs: dict[str, Any] = {"embed": embed, "ephemeral": ephemeral}
        if view is not None:
            send_kwargs["view"] = view
        await interaction.followup.send(**send_kwargs)


class PersistentTimetableSelect(discord.ui.Select):
    """Persistent dropdown select surviving timeouts and bot restarts."""

    def __init__(
        self,
        *,
        db: TimetableDB,
        cooldowns: CooldownManager,
        owner_id: str | None = None,
        active_mode: str = "next_school",
        calendar_mode: str | None = None,
        has_live_ics: bool = False,
        lang: str = "zh-Hant",
    ) -> None:
        self.db = db
        self.cooldowns = cooldowns
        self.owner_id = owner_id
        self.lang = normalize_lang(lang)
        include_refresh = bool(has_live_ics or calendar_mode in (None, "ics", "hybrid"))
        menu_opts = _get_timetable_menu_options(self.lang)
        active_opts = (
            menu_opts
            if include_refresh
            else [opt for opt in menu_opts if opt[0] != "refresh"]
        )
        options = [
            discord.SelectOption(
                label=label,
                value=val,
                emoji=emoji,
                description=desc,
                default=(val == active_mode),
            )
            for val, label, emoji, desc in active_opts
        ]
        placeholder = (
            tr(self.lang, "📋 切換課表視角（預設下一個上課天 / 本周 / 刷新）...", "📋 Switch view (Next Day / 7 Days / Refresh)...")
            if include_refresh
            else tr(self.lang, "📋 切換課表視角（預設下一個上課天 / 本周）...", "📋 Switch view (Next Day / 7 Days)...")
        )
        super().__init__(
            custom_id="hk_tt:mode_select",
            placeholder=placeholder,
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

    async def callback(self, select_interaction: discord.Interaction) -> None:
        uid = str(select_interaction.user.id)
        if not _check_card_owner(select_interaction, self.owner_id):
            lang = _user_lang(self.db, uid)
            await select_interaction.response.send_message(
                tr(
                    lang,
                    "這是另一位同學的課表卡片，自己敲 `/timetable` 就能查你的課表哦！",
                    "This timetable card belongs to another user. Run `/timetable` to view yours!",
                ),
                ephemeral=True,
            )
            return

        chosen = self.values[0]
        if chosen == "refresh":
            wait_s = self.cooldowns.check_and_touch(uid, "ics_refresh", 10.0)
            if wait_s > 0:
                lang = _user_lang(self.db, uid)
                await select_interaction.response.send_message(
                    tr(lang, f"⏳ 剛刷新過校曆啦，請 `{wait_s}` 秒後再試！", f"⏳ Recently refreshed — please wait `{wait_s}`s!"),
                    ephemeral=True,
                )
                return

        await select_interaction.response.defer()
        payload, runtime_cfg = await asyncio.to_thread(
            build_user_schedule_payload,
            self.db,
            uid,
            mode=chosen,
            custom="",
            now_dt=get_local_now(),
        )
        embed = build_timetable_embed(payload, runtime_cfg)
        next_active = "next_school" if chosen == "refresh" else chosen
        is_ephemeral = _msg_is_ephemeral(select_interaction)
        cal_mode = payload.get("calendar_mode")
        user_lang = normalize_lang((runtime_cfg or {}).get("language") or payload.get("language"))
        next_view: discord.ui.View | None = (
            None
            if payload.get("kind") == "unconfigured"
            else PersistentTimetableView(
                db=self.db,
                cooldowns=self.cooldowns,
                owner_id=uid,
                active_mode=next_active,
                calendar_mode=cal_mode,
                has_live_ics=bool(payload.get("has_live_ics")),
                public_card=build_public_schedule(payload, user_lang),
                show_publish=bool(is_ephemeral and not is_bot_dm(select_interaction)),
                show_calibrate=bool(cal_mode and cal_mode not in ("unconfigured", "timetable_only")),
                lang=user_lang,
                timeout=900,
            )
        )
        await _edit_or_followup_timetable(
            select_interaction,
            embed=embed,
            view=next_view,
            ephemeral=is_ephemeral,
        )


def _extract_card_cursor(message: Any) -> tuple[str, Any]:
    """Read current card date, week start, or slot (Day N / Mon..Fri / Week A-B) from embed footer across restarts."""
    embeds = getattr(message, "embeds", None) or []
    if not embeds:
        return "none", None
    footer_txt = str(getattr(getattr(embeds[0], "footer", None), "text", "") or "")
    m_week = re.search(r"📆\s*(\d{4}-\d{2}-\d{2})", footer_txt)
    if m_week:
        try:
            return "week", date.fromisoformat(m_week.group(1))
        except ValueError:
            pass
    m_iso = re.search(r"📅\s*(\d{4}-\d{2}-\d{2})", footer_txt)
    if m_iso:
        try:
            return "date", date.fromisoformat(m_iso.group(1))
        except ValueError:
            pass
    m_day = re.search(r"🏷️\s*Day\s*(\d{1,2})", footer_txt, re.I)
    if m_day:
        return "cycle", int(m_day.group(1))
    wd_slot_map = {
        "mon": 1, "週一": 1, "周一": 1,
        "tue": 2, "週二": 2, "周二": 2,
        "wed": 3, "週三": 3, "周三": 3,
        "thu": 4, "週四": 4, "周四": 4,
        "fri": 5, "週五": 5, "周五": 5,
    }
    m_wk = re.search(r"🏷️\s*Week\s*([AB])\s*[（(]([^）)]+)[）)]", footer_txt, re.I)
    if m_wk:
        wk_base = 0 if m_wk.group(1).upper() == "A" else 5
        wd_val = wd_slot_map.get(m_wk.group(2).strip().lower())
        if wd_val is not None:
            return "cycle", wk_base + wd_val
    m_wd = re.search(r"🏷️\s*(Mon|Tue|Wed|Thu|Fri|[週周][一二三四五])(?:\s|·|$)", footer_txt, re.I)
    if m_wd:
        wd_val = wd_slot_map.get(m_wd.group(1).strip().lower())
        if wd_val is not None:
            return "cycle", wd_val
    return "none", None


class QuickLookupModal(_OwnerScopedModal):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(title=tr(lang, "🔎 查詢指定日期或循環日", "🔎 Lookup Date or Cycle Day")[:45])
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.lang = lang
        self.query_input = discord.ui.TextInput(
            placeholder=tr(
                lang,
                "例如：Day 3、12-25、2027-01-05 或 Week A Mon",
                "e.g. Day 3, 12-25, 2027-01-05, or Week A Mon",
            ),
            required=True,
            max_length=32,
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "輸入想查的日期或循環日", "Enter a date or cycle day")[:45],
                component=self.query_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw_q = self.query_input.value.strip()
        await interaction.response.defer()
        payload, runtime_cfg = await asyncio.to_thread(
            build_user_schedule_payload,
            self.db,
            self.user_id,
            mode="next_school",
            custom=raw_q,
            now_dt=get_local_now(),
        )
        embed = build_timetable_embed(payload, runtime_cfg)
        is_ephemeral = _msg_is_ephemeral(interaction)
        cal_mode = payload.get("calendar_mode")
        user_lang = normalize_lang((runtime_cfg or {}).get("language") or payload.get("language"))
        next_view: discord.ui.View | None = (
            None
            if payload.get("kind") == "unconfigured"
            else PersistentTimetableView(
                db=self.db,
                cooldowns=self.cooldowns,
                owner_id=self.user_id,
                active_mode=("week" if payload.get("kind") == "week" else "custom"),
                calendar_mode=cal_mode,
                has_live_ics=bool(payload.get("has_live_ics")),
                public_card=build_public_schedule(payload, user_lang),
                show_publish=bool(is_ephemeral and not is_bot_dm(interaction)),
                show_calibrate=bool(cal_mode and cal_mode not in ("unconfigured", "timetable_only")),
                lang=user_lang,
                timeout=900,
            )
        )
        await _edit_or_followup_timetable(
            interaction,
            embed=embed,
            view=next_view,
            ephemeral=is_ephemeral,
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="QuickLookupModal")


class _PublishPreview(_OneShotConfirmation):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, uid: str,
                 card: discord.Embed, channel_id: int | None, lang: str) -> None:
        super().__init__(db, cooldowns, uid)
        self.lang = lang
        self.card = card
        self.channel_id = channel_id
        self.revision = timetable_revision(db.get_user(uid))
        self.cancel.label = tr(lang, "取消", "Cancel")
        self.publish.label = tr(lang, "確認公開", "Confirm publish")

    @discord.ui.button(style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await self._claim(interaction):
            await interaction.response.edit_message(
                content=tr(self.lang, "已取消公開。", "Publication cancelled."), embed=None, view=None,
            )

    @discord.ui.button(style=discord.ButtonStyle.primary)
    async def publish(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._claim(interaction):
            return
        if (getattr(interaction, "channel_id", None) != self.channel_id
                or timetable_revision(self.db.get_user(self.user_id)) != self.revision):
            await interaction.response.edit_message(
                content=tr(self.lang, "預覽已過期，請重新輸入 /timetable。", "Preview expired. Run /timetable again."),
                embed=None, view=None,
            )
            return
        await interaction.response.send_message(embed=self.card, ephemeral=False)
        if isinstance(getattr(interaction, "message", None), discord.InteractionMessage):
            try:
                await interaction.message.edit(content=tr(self.lang, "已送出。", "Sent."), embed=None, view=None)
            except discord.HTTPException:
                pass


async def _preview_public_card(
    interaction: discord.Interaction, db: TimetableDB, cooldowns: CooldownManager,
    card: discord.Embed | None, lang: str, *, deferred: bool = False,
) -> None:
    send = interaction.followup.send if deferred else interaction.response.send_message
    uid = str(interaction.user.id)
    if card is None:
        await send(embed=discord.Embed(description=tr(
            lang, "沒有可公開的課節或卡片已過期。請用 /timetable 重新查課。",
            "No lesson times to publish or the card expired. Run /timetable again.",
        )), ephemeral=True)
        return
    wait = cooldowns.check_and_touch(uid, "publish_card", 15.0)
    if wait:
        await send(tr(lang, f"請等 {wait} 秒再試。", f"Please wait {wait}s."), ephemeral=True)
        return
    channel_id = getattr(interaction, "channel_id", None)
    destination = f"<#{channel_id}>" if channel_id else tr(lang, "目前頻道", "this channel")
    await send(
        content=tr(lang, f"🔒 僅你可見的預覽。確認後只會向 {destination} 發送下方的日期與節次時間。",
                   f"🔒 Private preview. Confirm to share only the dates and lesson times below in {destination}."),
        embed=card, view=_PublishPreview(db, cooldowns, uid, card, channel_id, lang), ephemeral=True,
    )


class PersistentTimetableView(discord.ui.View):
    """Persistent timetable card view (fixed custom_ids; timeout=None on global fallback, 900s per-message)."""

    def __init__(
        self,
        *,
        db: TimetableDB,
        cooldowns: CooldownManager,
        owner_id: str | None = None,
        active_mode: str = "next_school",
        calendar_mode: str | None = None,
        has_live_ics: bool = False,
        public_card: discord.Embed | None = None,
        show_publish: bool = True,
        show_calibrate: bool = True,
        lang: str = "zh-Hant",
        timeout: float | None = None,
    ) -> None:
        super().__init__(timeout=timeout)
        self.db = db
        self.cooldowns = cooldowns
        self.owner_id = owner_id
        self.lang = normalize_lang(lang)
        self.add_item(
            PersistentTimetableSelect(
                db=db,
                cooldowns=cooldowns,
                owner_id=owner_id,
                active_mode=active_mode,
                calendar_mode=calendar_mode,
                has_live_ics=has_live_ics,
                lang=self.lang,
            )
        )
        self.quick_lookup_btn.label = tr(self.lang, "🔎 查日期", "🔎 Lookup")
        self.quick_calibrate_btn.label = tr(self.lang, "🌀 校準", "🌀 Calibrate")
        self.public_card = public_card
        self.publish_card_btn.label = tr(self.lang, "📢 公開預覽", "📢 Preview post")
        if calendar_mode == "unconfigured":
            self.remove_item(self.prev_day_btn)
            self.remove_item(self.next_day_btn)
            self.remove_item(self.quick_lookup_btn)
        if not show_calibrate:
            self.remove_item(self.quick_calibrate_btn)
        if not show_publish:
            self.remove_item(self.publish_card_btn)

    async def _step_day(self, interaction: discord.Interaction, delta: int) -> None:
        uid = str(interaction.user.id)
        if not _check_card_owner(interaction, self.owner_id):
            lang = _user_lang(self.db, uid)
            await interaction.response.send_message(
                tr(
                    lang,
                    "這是另一位同學的課表卡片，自己敲 `/timetable` 就能查你的課表哦！",
                    "This timetable card belongs to another user. Run `/timetable` to view yours!",
                ),
                ephemeral=True,
            )
            return
        kind, cur = _extract_card_cursor(interaction.message)
        next_active_mode = "custom"
        if kind == "week" and isinstance(cur, date):
            next_wk_start = cur + timedelta(days=7 * delta)
            query = f"week:{next_wk_start.isoformat()}"
            next_active_mode = "week" if next_wk_start == get_local_now().date() else "custom"
        elif kind == "date" and isinstance(cur, date):
            query = (cur + timedelta(days=delta)).isoformat()
        elif kind == "cycle" and isinstance(cur, int):
            user = self.db.get_user(uid)
            school = self.db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
            cycle_days_map = (user or {}).get("cycle_days") or {}
            populated_days = sorted(
                int(k)
                for k, v in cycle_days_map.items()
                if v and str(k).isdigit() and 1 <= int(k) <= 14
            )
            c_len = int((school or {}).get("cycle_length") or len(populated_days) or 6)
            if len(populated_days) >= 2 and cur in populated_days:
                idx_pos = populated_days.index(cur)
                nxt_day = populated_days[(idx_pos + delta) % len(populated_days)]
            else:
                nxt_day = ((cur - 1 + delta) % max(1, c_len)) + 1
            query = f"Day {nxt_day}"
        else:
            query = (get_local_now().date() + timedelta(days=delta)).isoformat()

        await interaction.response.defer()
        payload, runtime_cfg = await asyncio.to_thread(
            build_user_schedule_payload,
            self.db,
            uid,
            mode="next_school",
            custom=query,
            now_dt=get_local_now(),
        )
        embed = build_timetable_embed(payload, runtime_cfg)
        is_ephemeral = _msg_is_ephemeral(interaction)
        cal_mode = payload.get("calendar_mode")
        user_lang = normalize_lang((runtime_cfg or {}).get("language") or payload.get("language"))
        if payload.get("kind") == "unconfigured":
            await _edit_or_followup_timetable(
                interaction,
                embed=embed,
                view=None,
                ephemeral=is_ephemeral,
            )
            return
        await _edit_or_followup_timetable(
            interaction,
            embed=embed,
            view=PersistentTimetableView(
                db=self.db,
                cooldowns=self.cooldowns,
                owner_id=uid,
                active_mode=next_active_mode,
                calendar_mode=cal_mode,
                has_live_ics=bool(payload.get("has_live_ics")),
                public_card=build_public_schedule(payload, user_lang),
                show_publish=bool(is_ephemeral and not is_bot_dm(interaction)),
                show_calibrate=bool(cal_mode and cal_mode not in ("unconfigured", "timetable_only")),
                lang=user_lang,
                timeout=900,
            ),
            ephemeral=is_ephemeral,
        )

    @discord.ui.button(
        label="◀️",
        style=discord.ButtonStyle.secondary,
        custom_id="hk_tt:prev_day",
        row=1,
    )
    async def prev_day_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._step_day(interaction, -1)

    @discord.ui.button(
        label="▶️",
        style=discord.ButtonStyle.secondary,
        custom_id="hk_tt:next_day",
        row=1,
    )
    async def next_day_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._step_day(interaction, 1)

    @discord.ui.button(
        label="🔎 查日期",
        style=discord.ButtonStyle.secondary,
        custom_id="hk_tt:quick_lookup",
        row=1,
    )
    async def quick_lookup_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        uid = str(interaction.user.id)
        if not _check_card_owner(interaction, self.owner_id):
            lang = _user_lang(self.db, uid)
            await interaction.response.send_message(
                tr(lang, "請自行敲 `/timetable` 查詢你自己的課表哦！", "Run `/timetable` to look up your own schedule!"),
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(QuickLookupModal(self.db, self.cooldowns, uid))

    @discord.ui.button(
        label="🌀 校準",
        style=discord.ButtonStyle.secondary,
        custom_id="hk_tt:quick_calibrate",
        row=1,
    )
    async def quick_calibrate_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        uid = str(interaction.user.id)
        lang = _user_lang(self.db, uid)
        if not _check_card_owner(interaction, self.owner_id):
            await interaction.response.send_message(
                tr(lang, "請自行敲 `/calibrate` 校準你自己的課表哦！", "Run `/calibrate` to calibrate your own schedule!"),
                ephemeral=True,
            )
            return
        user = self.db.get_user(uid)
        school = self.db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
        if school is None:
            await interaction.response.send_message(
                tr(lang, "請先輸入 `/setup` 綁定學校校曆後再校準哦！", "Please run `/setup` to bind a school calendar first!"),
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(CalibrationModal(self.db, uid))

    @discord.ui.button(
        label="📢 公開",
        style=discord.ButtonStyle.secondary,
        custom_id="hk_tt:publish_card",
        row=1,
    )
    async def publish_card_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        uid = str(interaction.user.id)
        lang = _user_lang(self.db, uid)
        if not _check_card_owner(interaction, self.owner_id):
            await interaction.response.send_message(
                tr(lang, "只有卡片本人可以公開分享哦！", "Only the card owner can publish it!"),
                ephemeral=True,
            )
            return
        await _preview_public_card(interaction, self.db, self.cooldowns, self.public_card, lang)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await handle_ui_error(self.db, interaction, error, source="PersistentTimetableView")


class TimetableBotClient(discord.Client):
    """Discord client handling persistent views, idempotent slash sync, and desensitized error codes."""

    def __init__(
        self,
        *,
        db: TimetableDB,
        cooldowns: CooldownManager,
        allowed_channel_ids: set[int] | None = None,
        dev_guild_id: int | None = None,
    ) -> None:
        super().__init__(intents=discord.Intents.default(), allowed_mentions=discord.AllowedMentions.none())
        self.db = db
        self.cooldowns = cooldowns
        self.allowed_channel_ids = allowed_channel_ids or set()
        self.dev_guild_id = dev_guild_id
        self.tree = app_commands.CommandTree(self)
        self.tree.on_error = self._on_app_command_error  # type: ignore[method-assign]
        self._synced = False
        self._views_registered = False
        self._last_backup_ts = self.db.latest_backup_mtime()
        self._last_maint_ts = 0.0
        self._bg_task: asyncio.Task[Any] | None = None
        self._dm_task: asyncio.Task[Any] | None = None
        self._dm_dispatch_lock = asyncio.Lock()
        self._setup_lock = asyncio.Lock()
        self._shutdown_lock = asyncio.Lock()
        self._stopping = False
        self._register_commands()

    def _is_channel_allowed(self, interaction: discord.Interaction) -> bool:
        if not self.allowed_channel_ids or interaction.guild is None:
            return True
        return interaction.channel_id in self.allowed_channel_ids

    async def _on_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> str:
        """Log sanitized stack trace with short tracking ID (never logging user data or tokens)."""
        err_id = f"ERR-{secrets.token_hex(2).upper()}"
        orig = getattr(error, "original", error)
        cmd_name = getattr(getattr(interaction, "command", None), "name", "unknown")
        print(f"[{err_id}] AppCommand error in /{cmd_name} ({type(orig).__name__}) {error_location(orig)}", file=sys.stderr)

        try:
            lang = _resolve_interaction_lang(self.db, interaction)
        except Exception:
            lang = "zh-Hant"
        user_msg = tr(
            lang,
            f"⚠️ 處理指令時遇到未預期錯誤（追蹤碼：`{err_id}`）。\n"
            "請稍後重試；若持續發生，可把這組追蹤碼回報給開發者排查（系統不會記錄你的課表或聊天內容）。",
            f"⚠️ An unexpected error occurred (Tracking ID: `{err_id}`).\n"
            "Please try again later. If it persists, share this tracking ID with the developer (no timetable or chat content is logged).",
        )
        try:
            if interaction.response.is_done():
                await interaction.followup.send(user_msg, ephemeral=True)
            else:
                await interaction.response.send_message(user_msg, ephemeral=True)
        except Exception:
            pass
        return err_id

    def _register_commands(self) -> None:
        db = self.db
        cooldowns = self.cooldowns

        class UnconfiguredView(discord.ui.View):
            def __init__(self, owner_id: str, lang: str = "zh-Hant") -> None:
                super().__init__(timeout=300)
                self.owner_id = str(owner_id)
                self.lang = normalize_lang(lang)
                self.open_setup_btn.label = tr(self.lang, "🛠️ 開啟 20 秒設定精靈", "🛠️ Open 20s Setup")
                self.load_demo_btn.label = tr(self.lang, "✨ 一鍵載入虛構示例體驗", "✨ Try Sample Timetable")

                user = db.get_user(self.owner_id)
                self._revision = timetable_revision(user)
                if not can_try_demo(user):
                    self.remove_item(self.load_demo_btn)

            @discord.ui.button(label="🛠️ 開啟 20 秒設定精靈", style=discord.ButtonStyle.primary)
            async def open_setup_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
                if str(interaction.user.id) != self.owner_id:
                    lang = _user_lang(db, interaction.user.id)
                    await interaction.response.send_message(
                        tr(lang, "請自行敲 `/setup` 開啟設定精靈哦！", "Run `/setup` to open your own setup wizard!"),
                        ephemeral=True,
                    )
                    return
                user = db.get_user(self.owner_id)
                school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
                lang = _resolve_interaction_lang(db, interaction)
                is_msg_ephemeral = _msg_is_ephemeral(interaction)
                embed = build_setup_dashboard_embed(user, school, lang_override=lang)
                view = SetupDashboardView(db, self.owner_id, cooldowns, lang_override=lang)
                if not is_bot_dm(interaction) and not is_msg_ephemeral:
                    await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
                else:
                    await interaction.response.edit_message(content=None, embed=embed, view=view)

            @discord.ui.button(label="✨ 一鍵載入虛構示例體驗", style=discord.ButtonStyle.success)
            async def load_demo_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
                if str(interaction.user.id) != self.owner_id:
                    lang = _user_lang(db, interaction.user.id)
                    await interaction.response.send_message(
                        tr(lang, "請自行點擊體驗哦！", "Run `/timetable` to try it yourself!"),
                        ephemeral=True,
                    )
                    return
                fallback_lang = _resolve_interaction_lang(db, interaction)
                await interaction.response.defer()
                stale_message = tr(
                    fallback_lang, "課表或校曆已變更，請重新執行 `/timetable`。",
                    "Your timetable or calendar changed. Run `/timetable` again.",
                )
                try:
                    demo = await asyncio.to_thread(
                        apply_demo_profile, db, self.owner_id, language=fallback_lang, expected_revision=self._revision,
                    )
                except StaleProfileError:
                    await interaction.followup.send(stale_message, ephemeral=True)
                    return
                payload, runtime_cfg = await asyncio.to_thread(
                    build_user_schedule_payload,
                    db,
                    self.owner_id,
                    mode="next_school",
                    now_dt=get_local_now(),
                )
                if timetable_revision(db.get_user(self.owner_id)) != timetable_revision(demo):
                    await interaction.followup.send(stale_message, ephemeral=True)
                    return
                is_ephemeral = _msg_is_ephemeral(interaction)
                user_lang = normalize_lang((runtime_cfg or {}).get("language") or payload.get("language"))
                demo_view = PersistentTimetableView(
                    db=db,
                    cooldowns=cooldowns,
                    owner_id=self.owner_id,
                    active_mode="next_school",
                    calendar_mode="offline",
                    public_card=build_public_schedule(payload, user_lang),
                    show_publish=bool(not is_bot_dm(interaction) and is_ephemeral),
                    show_calibrate=True,
                    lang=user_lang,
                    timeout=900,
                )
                demo_content = tr(
                    user_lang,
                    "✨ **已載入示例課表！** 隨時可敲 `/setup` 換成你自己的學校與課表。",
                    "✨ **Loaded sample timetable!** Run `/setup` anytime to switch to your own school & timetable.",
                )
                demo_embed = build_timetable_embed(payload, runtime_cfg)
                try:
                    await interaction.edit_original_response(content=demo_content, embed=demo_embed, view=demo_view)
                except discord.HTTPException:
                    await interaction.followup.send(content=demo_content, embed=demo_embed, view=demo_view, ephemeral=is_ephemeral)

            async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
                await handle_ui_error(db, interaction, error, source="UnconfiguredView")

        @self.tree.command(
            name="setup",
            description=app_commands.locale_str(
                "開啟 20 秒手機設定精靈：綁定校曆、上傳課表 PDF／JSON、選修與分享碼全在選單內搞定",
                key="setup_desc",
            ),
        )
        @app_commands.allowed_installs(guilds=True, users=True)
        @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
        async def slash_setup(interaction: discord.Interaction) -> None:
            uid = str(interaction.user.id)
            lang = _resolve_interaction_lang(db, interaction)
            if not self._is_channel_allowed(interaction):
                await interaction.response.send_message(
                    tr(lang, "此頻道未啟用課表指令。", "Timetable commands are not enabled in this channel."),
                    ephemeral=True,
                )
                return

            # In private DMs, keep setup messages persistent so switching apps to ask AI never loses context
            is_ephemeral = not is_bot_dm(interaction)
            user = db.get_user(uid)
            school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
            await interaction.response.send_message(
                embed=build_setup_dashboard_embed(user, school, lang_override=lang),
                view=SetupDashboardView(db, uid, cooldowns, lang_override=lang),
                ephemeral=is_ephemeral,
            )

        @self.tree.command(
            name="timetable",
            description=app_commands.locale_str(
                "即時校曆與循環課表卡片（預設下一個上課天；群組內預設僅自己可見，支援個人直裝）",
                key="timetable_desc",
            ),
        )
        @app_commands.allowed_installs(guilds=True, users=True)
        @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
        @app_commands.rename(
            option=app_commands.locale_str("選項", key="param_option_name"),
            custom=app_commands.locale_str("指定日期", key="param_custom_name"),
            private=app_commands.locale_str("僅自己可見", key="param_private_name"),
        )
        @app_commands.describe(
            option=app_commands.locale_str("下拉選擇視角（留空預設顯示「下一個上課天」）", key="param_option_desc"),
            custom=app_commands.locale_str("可選：手動輸入 Day 3、週一、12-07 或 2027-01-05", key="param_custom_desc"),
            private=app_commands.locale_str("留空時於群組預設僅自己可見（社恐友善）；設為 False 可預覽要公開的上課時間", key="param_private_desc"),
        )
        @app_commands.choices(
            option=[
                app_commands.Choice(name=app_commands.locale_str("🎒 下一個上課天（預設）", key="choice_next_school"), value="next_school"),
                app_commands.Choice(name=app_commands.locale_str("📅 今天", key="choice_today"), value="today"),
                app_commands.Choice(name=app_commands.locale_str("🌅 明天", key="choice_tomorrow"), value="tomorrow"),
                app_commands.Choice(name=app_commands.locale_str("🗓️ 後天", key="choice_day_after"), value="day_after"),
                app_commands.Choice(name=app_commands.locale_str("📆 本周（未來 7 天）", key="choice_week"), value="week"),
                app_commands.Choice(name=app_commands.locale_str("🔄 刷新官網校曆", key="choice_refresh"), value="refresh"),
            ]
        )
        async def slash_timetable(
            interaction: discord.Interaction,
            option: app_commands.Choice[str] | None = None,
            custom: str | None = None,
            private: bool | None = None,
        ) -> None:
            uid = str(interaction.user.id)
            fallback_lang = _resolve_interaction_lang(db, interaction)
            if not self._is_channel_allowed(interaction):
                await interaction.response.send_message(
                    tr(fallback_lang, "此頻道未啟用課表指令。", "Timetable commands are not enabled in this channel."),
                    ephemeral=True,
                )
                return

            mode_val = option.value if option is not None else "next_school"
            in_non_dm = not is_bot_dm(interaction)
            # Even explicit publication starts with a private preview.
            is_ephemeral = in_non_dm or private is True

            if mode_val == "refresh":
                wait_s = cooldowns.check_and_touch(uid, "ics_refresh", 10.0)
                if wait_s > 0:
                    await interaction.response.send_message(
                        tr(fallback_lang, f"⏳ 剛刷新過校曆啦，請 `{wait_s}` 秒後再試！", f"⏳ Recently refreshed — please wait `{wait_s}`s!"),
                        ephemeral=True,
                    )
                    return

            await interaction.response.defer(thinking=True, ephemeral=is_ephemeral)
            payload, runtime_cfg = await asyncio.to_thread(
                build_user_schedule_payload,
                db,
                uid,
                mode=mode_val,
                custom=(custom or "").strip(),
                now_dt=get_local_now(),
            )
            if payload.get("kind") == "unconfigured":
                payload = {**payload, "language": fallback_lang}
                cfg_unconf = dict(runtime_cfg or {})
                cfg_unconf.setdefault("language", fallback_lang)
                embed = build_timetable_embed(payload, cfg_unconf)
                await interaction.followup.send(embed=embed, view=UnconfiguredView(uid, lang=fallback_lang), ephemeral=True)
                return

            embed = build_timetable_embed(payload, runtime_cfg)
            user_lang = normalize_lang((runtime_cfg or {}).get("language") or payload.get("language") or fallback_lang)

            active = "next_school" if payload.get("mode") == "refresh" else payload.get("mode", mode_val)
            cal_mode = payload.get("calendar_mode")
            if private is False and in_non_dm:
                await _preview_public_card(interaction, db, cooldowns, build_public_schedule(payload, user_lang),
                                           user_lang, deferred=True)
                return
            await interaction.followup.send(
                embed=embed,
                view=PersistentTimetableView(
                    db=db,
                    cooldowns=cooldowns,
                    owner_id=uid,
                    active_mode=active,
                    calendar_mode=cal_mode,
                    has_live_ics=bool(payload.get("has_live_ics")),
                    public_card=build_public_schedule(payload, user_lang),
                    show_publish=bool(is_ephemeral and not is_bot_dm(interaction)),
                    show_calibrate=bool(cal_mode and cal_mode not in ("unconfigured", "timetable_only")),
                    lang=user_lang,
                    timeout=900,
                ),
                ephemeral=is_ephemeral,
            )

        @self.tree.command(
            name="calibrate",
            description=app_commands.locale_str(
                "🌀 颱風／黑雨／特別停課後一鍵手動校準今天是 Day X（或恢復跟隨官網）",
                key="calibrate_desc",
            ),
        )
        @app_commands.allowed_installs(guilds=True, users=True)
        @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
        async def slash_calibrate(interaction: discord.Interaction) -> None:
            uid = str(interaction.user.id)
            lang = _resolve_interaction_lang(db, interaction)
            if not self._is_channel_allowed(interaction):
                await interaction.response.send_message(
                    tr(lang, "此頻道未啟用課表指令。", "Timetable commands are not enabled in this channel."),
                    ephemeral=True,
                )
                return
            user = db.get_user(uid)
            school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
            if school is None:
                await interaction.response.send_message(
                    tr(
                        lang,
                        "你還沒有綁定學校校曆哦！請先輸入 `/setup` 綁定校曆後再校準。",
                        "You haven't bound a school calendar yet! Run `/setup` first.",
                    ),
                    ephemeral=True,
                )
                return
            await interaction.response.send_message(
                tr(lang, "🌀 **颱風／黑雨後循環日校準面板**：", "🌀 **Typhoon / Rainstorm Day Calibration Panel**:"),
                view=CalibrationView(db, uid),
                ephemeral=True,
            )

        @self.tree.command(
            name="share",
            description=app_commands.locale_str(
                "📣 分享香港中小學課表機器人給同班同學（附 1 秒個人直裝與邀請進班群連結）",
                key="share_desc",
            ),
        )
        @app_commands.allowed_installs(guilds=True, users=True)
        @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
        async def slash_share(interaction: discord.Interaction) -> None:
            uid = str(interaction.user.id)
            lang = _resolve_interaction_lang(db, interaction)
            if not self._is_channel_allowed(interaction):
                await interaction.response.send_message(
                    tr(lang, "此頻道未啟用課表指令。", "Timetable commands are not enabled in this channel."),
                    ephemeral=True,
                )
                return
            cid = resolve_interaction_client_id(interaction)
            copy_text, embed, _ = build_share_bot_payload(lang=lang, client_id=cid, public_card=False)
            await interaction.response.send_message(
                content=copy_text,
                embed=embed,
                view=ShareBotView(
                    db,
                    cooldowns,
                    uid,
                    client_id=cid,
                    in_guild=(not is_bot_dm(interaction)),
                    from_setup=False,
                    public_card=False,
                    lang_override=lang,
                ),
                ephemeral=(not is_bot_dm(interaction)),
            )

        @self.tree.command(
            name="class",
            description=app_commands.locale_str(
                "🏫 B2C2B 班別同步控制台：一次設定全班同步、停課校準廣播與部署統計",
                key="class_desc",
            ),
        )
        @app_commands.allowed_installs(guilds=True, users=True)
        @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
        async def slash_class(interaction: discord.Interaction) -> None:
            uid = str(interaction.user.id)
            lang = _resolve_interaction_lang(db, interaction)
            if not self._is_channel_allowed(interaction):
                await interaction.response.send_message(
                    tr(lang, "此頻道未啟用課表指令。", "Timetable commands are not enabled in this channel."),
                    ephemeral=True,
                )
                return
            role, metrics = resolve_class_console_state(db, uid)
            embed = build_class_admin_embed(metrics, role=role, lang=lang)
            view = ClassAdminDashboardView(db, cooldowns, uid, lang_override=lang)
            await interaction.response.send_message(
                embed=embed,
                view=view,
                ephemeral=(not is_bot_dm(interaction)),
            )

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        """Gracefully revive expired or post-restart /setup panels & modals instead of 'did not respond'."""
        if interaction.type is discord.InteractionType.modal_submit:
            if interaction.response.is_done():
                return
            data = getattr(interaction, "data", None) or {}
            custom_id = str(data.get("custom_id") or "")
            conn = getattr(self, "_connection", None)
            view_store = getattr(conn, "_view_store", None) if conn is not None else None
            if view_store is not None:
                for map_name in ("_modals", "_recent_modals"):
                    modals_map = getattr(view_store, map_name, None)
                    if isinstance(modals_map, dict) and custom_id in modals_map:
                        return
            lang = _resolve_interaction_lang(self.db, interaction)
            try:
                await interaction.response.send_message(
                    tr(
                        lang,
                        "🔄 **剛才的填表彈窗因機器人剛重啟或超時已失效**，請重新點一次按鈕再送出即可（若還在剪貼簿直接貼上就好）！",
                        "🔄 **That form expired (or the bot just restarted).** Please tap the button again and resubmit!",
                    ),
                    ephemeral=True,
                )
            except discord.HTTPException:
                pass
            return

        if interaction.type is not discord.InteractionType.component:
            return
        if interaction.response.is_done() or is_interaction_handled(interaction):
            return
        data = getattr(interaction, "data", None) or {}
        custom_id = str(data.get("custom_id") or "")
        comp_type = data.get("component_type")
        if not custom_id or custom_id.startswith("hk_tt:"):
            return

        conn = getattr(self, "_connection", None)
        view_store = getattr(conn, "_view_store", None) if conn is not None else None
        if view_store is not None:
            msg = getattr(interaction, "message", None)
            msg_id = getattr(msg, "id", None)
            key = (comp_type, custom_id)
            if (msg_id is not None and key in view_store._views.get(msg_id, {})) or (
                key in view_store._views.get(None, {})
            ):
                return
            for dyn_key in getattr(view_store, "_dynamic_items", ()):
                if isinstance(dyn_key, re.Pattern):
                    if dyn_key.fullmatch(custom_id):
                        return
                elif isinstance(dyn_key, tuple) and len(dyn_key) == 2 and dyn_key[0] == comp_type:
                    pat = dyn_key[1]
                    if hasattr(pat, "fullmatch") and pat.fullmatch(custom_id):
                        return
        msg_obj = getattr(interaction, "message", None)
        if (
            msg_obj is not None
            and hasattr(msg_obj, "components")
            and isinstance(msg_obj.components, list)
            and len(msg_obj.components) == 0
        ):
            # Ignore stray double-click events arriving after a view was already cleared
            return

        uid = str(interaction.user.id)
        lang = _resolve_interaction_lang(self.db, interaction)
        is_msg_ephemeral = _msg_is_ephemeral(interaction)
        is_owner = is_msg_ephemeral or _check_card_owner(interaction)

        if is_owner:
            # Route expired panels back to their own command console instead of hijacking into /setup
            embeds = getattr(msg_obj, "embeds", None) or []
            emb_title = str(getattr(embeds[0], "title", "") or "") if embeds else ""
            msg_content = str(getattr(msg_obj, "content", "") or "") if msg_obj is not None else ""
            if any(k in emb_title for k in ("班別同步", "班别同步", "Class Sync", "Managed Class", "Synced Class")):
                role, metrics = resolve_class_console_state(self.db, uid)
                revive_msg = tr(
                    lang,
                    "🔄 **班別同步控制台剛才已超時，已為你重新整理啦！**",
                    "🔄 **Class Sync Console expired — refreshed automatically!**",
                )
                embed: discord.Embed | None = build_class_admin_embed(metrics, role=role, lang=lang)
                view: discord.ui.View = ClassAdminDashboardView(self.db, self.cooldowns, uid, lang_override=lang)
            elif any(k in emb_title for k in ("分享香港", "Share HK")):
                cid = resolve_interaction_client_id(interaction)
                copy_text, share_emb, _ = build_share_bot_payload(lang=lang, client_id=cid, public_card=False)
                revive_msg = tr(
                    lang,
                    f"🔄 **分享面板已自動重新整理啦！**\n{copy_text}",
                    f"🔄 **Share panel refreshed!**\n{copy_text}",
                )
                embed = share_emb
                view = ShareBotView(
                    self.db,
                    self.cooldowns,
                    uid,
                    client_id=cid,
                    in_guild=(not is_bot_dm(interaction)),
                    from_setup=False,
                    public_card=False,
                    lang_override=lang,
                )
            elif any(k in msg_content for k in ("校準面板", "校准面板", "Calibration Panel")):
                revive_msg = tr(
                    lang,
                    "🔄 **颱風／黑雨校準面板已重新整理啦！**",
                    "🔄 **Calibration panel refreshed!**",
                )
                embed = None
                view = CalibrationView(self.db, uid, self.cooldowns, from_setup=False)
            elif any(k in emb_title for k in ("尚未設定", "未完成設定", "Setup Needed", "尚未设置")):
                revive_msg = tr(
                    lang,
                    "🔄 **面板已過期，請重新輸入 `/timetable` 或點 `/setup` 開始設定哦！**",
                    "🔄 **That panel expired. Please run `/timetable` or `/setup` to start!**",
                )
                embed = embeds[0] if embeds else None
                view = SetupDashboardView(self.db, uid, self.cooldowns, lang_override=lang)
            else:
                user = self.db.get_user(uid)
                school = self.db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
                revive_msg = tr(
                    lang,
                    "🔄 **這個設定面板剛才已超時（或機器人剛重啟），已為你自動重新整理啦！** 請重新點下方按鈕：",
                    "🔄 **This setup panel expired (or the bot just restarted) — refreshed automatically!** Tap a button below:",
                )
                embed = build_setup_dashboard_embed(user, school, lang_override=lang)
                view = SetupDashboardView(self.db, uid, self.cooldowns, lang_override=lang)
            try:
                if is_bot_dm(interaction) or is_msg_ephemeral:
                    await interaction.response.edit_message(content=revive_msg, embed=embed, view=view)
                else:
                    await interaction.response.send_message(
                        content=revive_msg,
                        embed=embed,
                        view=view,
                        ephemeral=True,
                    )
            except discord.HTTPException:
                try:
                    if not interaction.response.is_done():
                        await interaction.response.send_message(
                            content=revive_msg,
                            embed=embed,
                            view=view,
                            ephemeral=(not is_bot_dm(interaction)),
                        )
                except discord.HTTPException:
                    pass
        else:
            try:
                await interaction.response.send_message(
                    tr(
                        lang,
                        "🔄 這個面板按鈕已經過期囉！請自行輸入 `/setup` 或 `/timetable` 開啟你的最新面板～",
                        "🔄 This button has expired! Run `/setup` or `/timetable` to open a fresh panel.",
                    ),
                    ephemeral=True,
                )
            except discord.HTTPException:
                pass

    async def periodic_ics_refresh_loop(self) -> None:
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                schools = await asyncio.to_thread(self.db.list_active_ics_schools)
                for sch in schools:
                    if self.is_closed():
                        break
                    try:
                        await asyncio.to_thread(sync_school_calendar, self.db, sch["school_key"], force=False)
                    except Exception as sch_err:
                        print(
                            f"⚠️ Background sync warning ({type(sch_err).__name__}) {error_location(sch_err)}",
                            file=sys.stderr,
                        )
                    await asyncio.sleep(2)
            except Exception as err:
                print(f"⚠️ Background sync list warning ({type(err).__name__}) {error_location(err)}", file=sys.stderr)

            # Daily maintenance isolated from per-school sync so backups & pruning run reliably
            now_ts = time.time()
            if now_ts - self._last_maint_ts >= 24 * 3600:
                try:
                    await asyncio.to_thread(self.db.prune_expired_share_codes)
                    await asyncio.to_thread(rotate_log_file_if_needed)
                    self._last_maint_ts = now_ts
                except Exception as maint_err:
                    print(f"⚠️ Daily maintenance warning ({type(maint_err).__name__}) {error_location(maint_err)}", file=sys.stderr)
            if now_ts - self._last_backup_ts >= 24 * 3600:
                try:
                    await asyncio.to_thread(self.db.backup_to)
                    self._last_backup_ts = now_ts
                except Exception as bk_err:
                    print(f"⚠️ Daily backup warning ({type(bk_err).__name__}) {error_location(bk_err)}", file=sys.stderr)
            await asyncio.sleep(6 * 3600)

    def _record_unsent_dm(self, profile: dict[str, Any], target_date: str, *, disable: bool) -> bool:
        return record_unsent_dm(self.db, profile, target_date, disable=disable)

    async def dispatch_due_dm_pushes(self, now_dt: datetime | None = None) -> dict[str, int]:
        """Deliver nightly tomorrow-school-day timetable cards to users whose HKT push time is due."""
        async with self._dm_dispatch_lock:
            with self.db.dm_dispatch_slot() as acquired:
                if not acquired:
                    return {"sent": 0, "skipped": 0, "forbidden_disabled": 0, "errors": 0}
                return await self._dispatch_due_dm_pushes(now_dt)

    async def _dispatch_due_dm_pushes(self, now_dt: datetime | None) -> dict[str, int]:
        started = time.perf_counter()
        max_lag_minutes = 0
        current = now_dt or get_local_now()
        if current.tzinfo is not None:
            current = current.astimezone(get_tz())
        local_date_iso = current.date().isoformat()
        current_hm = current.strftime("%H:%M")
        due_users = await asyncio.to_thread(
            self.db.list_due_dm_push_users, local_date_iso, current_hm, lightweight=True,
        )

        stats = {"sent": 0, "skipped": 0, "forbidden_disabled": 0, "errors": 0}
        for u in due_users:
            if self._stopping or self.is_closed():
                break
            uid = str(u["discord_user_id"])
            target_date = str(u.get("_push_target_date") or local_date_iso)
            slot = DeliverySlot(u["dm_push_time"], target_date)
            hour, minute = map(int, slot.time.split(":"))
            lag = current.hour * 60 + current.minute - hour * 60 - minute
            max_lag_minutes = max(max_lag_minutes, lag % 1440)

            fresh = None
            try:
                fresh = await asyncio.to_thread(self.db.get_user, uid)
                if not fresh or not slot.still_due(fresh):
                    stats["skipped"] += 1
                    continue
                if not fresh.get("managed_class_id") and not any((fresh.get("cycle_days") or {}).values()):
                    await asyncio.to_thread(self._record_unsent_dm, fresh, target_date, disable=False)
                    stats["skipped"] += 1
                    continue

                # The receipt belongs to the original slot, but after midnight
                # the recipient sees today's date and today's classes.
                late = target_date != local_date_iso

                async def build_card() -> tuple[dict[str, Any], dict[str, Any] | None]:
                    return await asyncio.to_thread(
                        build_user_schedule_payload, self.db, uid,
                        mode="today" if late else "tomorrow", now_dt=current, track_metrics=False,
                    )

                payload, runtime_cfg = await build_card()
                post_sync = await asyncio.to_thread(self.db.get_user, uid)
                if post_sync is not None and slot.class_advanced(fresh, post_sync):
                    # A version bump may be lazy sync *or* a publication after
                    # the builder read the old profile. Never attach the newer
                    # revision to an older card. Retry once, then rely on the
                    # final profile check (including on the quiet path).
                    fresh = post_sync
                    payload, runtime_cfg = await build_card()
                decision = delivery_decision(payload, fresh)
                if decision == "retry":
                    stats["skipped"] += 1
                    continue
                if decision == "skip":
                    await asyncio.to_thread(self._record_unsent_dm, fresh, target_date, disable=False)
                    stats["skipped"] += 1
                    continue

                try:
                    uid_int = int(uid)
                except ValueError:
                    disabled = await asyncio.to_thread(self._record_unsent_dm, fresh, target_date, disable=True)
                    stats["forbidden_disabled" if disabled else "skipped"] += 1
                    continue
                discord_user = self.get_user(uid_int)
                if discord_user is None:
                    discord_user = await self.fetch_user(uid_int)
                # Both the calendar refresh and Discord lookup may take several
                # seconds. Respect opt-outs, deletions and edits during that time.
                latest = await asyncio.to_thread(self.db.get_user, uid)
                if self._stopping or self.is_closed() or not slot.still_due(latest) or latest != fresh:
                    stats["skipped"] += 1
                    continue
                if now_dt is None and get_local_now().date() != current.date():
                    # A slow lookup crossed midnight. Rebuild on the next tick.
                    stats["skipped"] += 1
                    break
                embed = build_timetable_embed(payload, runtime_cfg)
                user_lang = normalize_lang((runtime_cfg or {}).get("language") or fresh.get("language"))
                info = payload.get("info") or {}
                embed = static_dm_card(embed, payload, user_lang)
                await discord_user.send(
                    content=tr(user_lang, "🌙 **上課提醒：尚缺課表資料**", "🌙 **School reminder: lessons missing**")
                    if info.get("cycle_day") and not info.get("lessons") else tr(
                        user_lang,
                        "🌙 **每晚課表小提醒：今天的課表來啦！**" if late else "🌙 **每晚課表小提醒：明天的課表來啦！**",
                        "🌙 **Nightly Timetable Reminder: Today's classes are ready!**" if late
                        else "🌙 **Nightly Timetable Reminder: Tomorrow's classes are ready!**",
                    ),
                    embed=embed,
                )
                # Once Discord accepted the message, finish the receipt before
                # releasing the batch lock or allowing shutdown to close SQLite.
                receipt = asyncio.create_task(asyncio.to_thread(self.db.record_dm_delivery, fresh, target_date))
                try:
                    await asyncio.shield(receipt)
                except asyncio.CancelledError:
                    try:
                        await receipt
                    except Exception as err:
                        # Keep shutdown cancellation even if SQLite failed too.
                        print(f"⚠️ Nightly DM receipt warning: {type(err).__name__}", file=sys.stderr)
                    raise
                stats["sent"] += 1
            except (discord.Forbidden, discord.NotFound):
                try:
                    disabled = fresh and await asyncio.to_thread(self._record_unsent_dm, fresh, target_date, disable=True)
                    stats["forbidden_disabled" if disabled else "skipped"] += 1
                except Exception as err:
                    print(f"⚠️ Nightly DM disable warning: {type(err).__name__}", file=sys.stderr)
                    stats["errors"] += 1
            except Exception as err:
                print(f"⚠️ Nightly DM push warning: {type(err).__name__}", file=sys.stderr)
                stats["errors"] += 1
        if due_users:
            record_metrics("dm_batch", started, due=len(due_users), max_initial_lag_minutes=max_lag_minutes, **stats)
        return stats

    async def nightly_dm_push_loop(self) -> None:
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                await self.dispatch_due_dm_pushes()
            except Exception as err:
                print(f"⚠️ Nightly DM scheduler warning ({type(err).__name__}) {error_location(err)}", file=sys.stderr)
            await asyncio.sleep(60)

    async def setup_hook(self) -> None:
        async with self._setup_lock:
            if self._stopping or self.is_closed():
                return
            await self._register_discord_resources()
            self._ensure_workers()

    async def _register_discord_resources(self) -> None:
        if self.tree.translator is None:
            await self.tree.set_translator(TimetableTranslator())
        if not self._views_registered:
            self.add_view(PersistentTimetableView(db=self.db, cooldowns=self.cooldowns, timeout=None))
            self._views_registered = True
        if not self._synced:
            if self.dev_guild_id:
                guild_obj = discord.Object(id=self.dev_guild_id)
                self.tree.copy_global_to(guild=guild_obj)
                await self.tree.sync(guild=guild_obj)
            else:
                await self.tree.sync()
            self._synced = True

    def _ensure_workers(self) -> None:
        if not self._synced or self._stopping or self.is_closed():
            return
        if self._bg_task is None or self._bg_task.done():
            self._bg_task = asyncio.create_task(self.periodic_ics_refresh_loop())
        if self._dm_task is None or self._dm_task.done():
            self._dm_task = asyncio.create_task(self.nightly_dm_push_loop())

    async def on_ready(self) -> None:
        if not self._stopping and not self.is_closed():
            self._ensure_workers()
            print(f"✅ HK Cycle Timetable Bot online as {self.user}", flush=True)

    async def on_resumed(self) -> None:
        self._ensure_workers()

    async def close(self) -> None:
        self._stopping = True
        async with self._shutdown_lock:
            workers = [t for t in (self._bg_task, self._dm_task)
                       if t is not None and t is not asyncio.current_task()]
            for worker in workers:
                if not worker.done():
                    worker.cancel()
            try:
                await asyncio.gather(*workers, return_exceptions=True)
            finally:
                await super().close()


def main() -> None:
    load_dotenv(Path(__file__).resolve().parent / ".env")
    rotate_log_file_if_needed()
    discord.utils.setup_logging()
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not token or token == "your_discord_bot_token_here":
        raise SystemExit("請先於 .env 填寫 DISCORD_BOT_TOKEN！（建議以 chmod 600 .env 保護金鑰）")

    raw_channels = os.getenv("ALLOWED_CHANNEL_IDS", "").strip()
    allowed_channel_ids = {int(x.strip()) for x in raw_channels.split(",") if x.strip().isdigit()}

    raw_dev_guild = os.getenv("DEV_GUILD_ID", "").strip()
    dev_guild_id = int(raw_dev_guild) if raw_dev_guild.isdigit() else None

    db = TimetableDB()
    cooldowns = CooldownManager()
    client = TimetableBotClient(
        db=db,
        cooldowns=cooldowns,
        allowed_channel_ids=allowed_channel_ids,
        dev_guild_id=dev_guild_id,
    )

    async def _runner() -> None:
        loop = asyncio.get_running_loop()
        stop_tasks: list[asyncio.Task[Any]] = []

        def _handle_sigterm() -> None:
            if not client.is_closed():
                stop_tasks.append(loop.create_task(client.close()))

        try:
            loop.add_signal_handler(signal.SIGTERM, _handle_sigterm)
        except NotImplementedError:
            pass
        try:
            async with client:
                await client.start(token)
        finally:
            for t in stop_tasks:
                if not t.done():
                    try:
                        await t
                    except Exception:
                        pass

    try:
        asyncio.run(_runner())
    except KeyboardInterrupt:
        pass
    finally:
        db.close()


if __name__ == "__main__":
    main()
