"""Timetable navigation, private publication previews and sample cards."""
from __future__ import annotations

import asyncio
import re
import discord
from datetime import date, timedelta
from typing import Any
from bot_commands import resolve_interaction_lang as _resolve_interaction_lang
from db import CooldownManager, TimetableDB
from i18n import normalize_lang, tr
from schedule_engine import build_user_schedule_payload, get_local_now
from ui_embeds import build_public_schedule, build_setup_dashboard_embed, build_timetable_embed
from ui_setup import CalibrationModal, SetupDashboardView, apply_demo_profile, can_try_demo
from ui_setup_common import (
    _OneShotConfirmation,
    _OwnerScopedModal,
    StaleProfileError,
    handle_ui_error,
    is_bot_dm,
    timetable_revision,
)
from panel_routes import Panel, mark_panel


TIMETABLE_MENU_OPTIONS: list[tuple[str, str, str, str]] = [
    ("next_school", "下一個上課天（預設）", "🎒", "自動定位最近一個上課日（放學後自動切換下一天）"),
    ("today", "今天", "📅", "查看今天的校曆與個人課表"),
    ("tomorrow", "明天", "🌅", "查看明天的校曆與個人課表"),
    ("day_after", "後天", "🗓️", "查看後天的校曆與個人課表"),
    ("week", "本周（未來 7 天）", "📆", "按天分欄速覽未來 7 天活動與課表"),
    ("refresh", "刷新官網校曆", "🔄", "立即直連學校公開日曆源重新抓取最新數據"),
]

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
        if kind in ("week", "date") and isinstance(cur, date):
            step = 7 * delta if kind == "week" else delta
            ordinal = cur.toordinal() + step
            if not date.min.toordinal() <= ordinal <= date.max.toordinal():
                await interaction.response.send_message(
                    tr(_user_lang(self.db, uid), "已到可查詢的日期邊界。", "No further dates are available."),
                    ephemeral=True,
                )
                return
            target = date.fromordinal(ordinal)
            query = target.isoformat()
            if kind == "week":
                query = f"week:{query}"
                next_active_mode = "week" if target == get_local_now().date() else "custom"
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


class UnconfiguredView(discord.ui.View):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, owner_id: str, lang: str = "zh-Hant") -> None:
        super().__init__(timeout=300)
        self.db = db
        self.cooldowns = cooldowns
        self.owner_id = str(owner_id)
        self.lang = normalize_lang(lang)
        self.open_setup_btn.label = tr(self.lang, "🛠️ 開啟 20 秒設定精靈", "🛠️ Open 20s Setup")
        self.load_demo_btn.label = tr(self.lang, "✨ 一鍵載入虛構示例體驗", "✨ Try Sample Timetable")

        user = db.get_user(self.owner_id)
        self._revision = timetable_revision(user)
        if not can_try_demo(user):
            self.remove_item(self.load_demo_btn)
        mark_panel(self, Panel.UNCONFIGURED)

    @discord.ui.button(label="🛠️ 開啟 20 秒設定精靈", style=discord.ButtonStyle.primary)
    async def open_setup_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        db, cooldowns = self.db, self.cooldowns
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
        db, cooldowns = self.db, self.cooldowns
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
        await handle_ui_error(self.db, interaction, error, source="UnconfiguredView")
