#!/usr/bin/env python3
"""Application assembly, Discord client and command lifecycle."""
from __future__ import annotations

import asyncio
import os
import secrets
import sys
import discord
from datetime import datetime
from pathlib import Path
from typing import Any
from discord import app_commands
from dotenv import load_dotenv
from bot_commands import SlashCommands, resolve_interaction_lang as _resolve_interaction_lang
from db import CooldownManager, TimetableDB
from i18n import normalize_lang, to_zh_hans, tr
from schedule_engine import build_user_schedule_payload, get_local_now
from ui_embeds import build_public_schedule, build_timetable_embed
from ui_setup_common import error_location, is_bot_dm
from bot_lifecycle import run_client
from background_tasks import CalendarMaintenance, nightly_dm_push_loop, rotate_log_file_if_needed
from interaction_router import InteractionRouter
from network_protocol import Config, configured
from network_service import maintenance as network_maintenance
from reminder_dispatcher import ReminderDispatcher
from ui_timetable_views import (
    PersistentTimetableView, UnconfiguredView, _preview_public_card,
    PersistentTimetableSelect, QuickLookupModal, _check_card_owner,
    _edit_or_followup_timetable, _extract_card_cursor, _msg_is_ephemeral,
)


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
        @self.tree.error
        async def report_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
            await self._on_app_command_error(interaction, error)

        self._synced = False
        self._views_registered = False
        self._maintenance = CalendarMaintenance(self, db, db.latest_backup_mtime())
        self._router = InteractionRouter(self, db, cooldowns)
        self._bg_task: asyncio.Task[Any] | None = None
        self._dm_task: asyncio.Task[Any] | None = None
        self._network_task: asyncio.Task[Any] | None = None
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
        SlashCommands(self.db, self.cooldowns, self._is_channel_allowed, self._send_timetable).register(self.tree)

    async def _send_timetable(
        self, interaction: discord.Interaction, fallback_lang: str, mode_val: str, custom: str, private: bool | None,
    ) -> None:
        db, cooldowns = self.db, self.cooldowns
        uid = str(interaction.user.id)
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
        result, runtime_cfg = await asyncio.to_thread(
            build_user_schedule_payload,
            db,
            uid,
            mode=mode_val,
            custom=custom,
            now_dt=get_local_now(),
        )
        payload: dict[str, Any] = dict(result)
        if payload.get("kind") == "unconfigured":
            payload = {**payload, "language": fallback_lang}
            cfg_unconf = dict(runtime_cfg or {})
            cfg_unconf.setdefault("language", fallback_lang)
            embed = build_timetable_embed(payload, cfg_unconf)
            await interaction.followup.send(embed=embed, view=UnconfiguredView(db, cooldowns, uid, lang=fallback_lang), ephemeral=True)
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

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        await self._router.on_interaction(interaction)

    @property
    def _last_backup_ts(self) -> float:
        return self._maintenance.last_backup_ts

    @property
    def _last_maint_ts(self) -> float:
        return self._maintenance.last_maint_ts

    async def periodic_ics_refresh_loop(self) -> None:
        await self._maintenance.run()

    async def dispatch_due_dm_pushes(self, now_dt: datetime | None = None) -> dict[str, int]:
        """Deliver nightly tomorrow-school-day timetable cards to users whose HKT push time is due."""
        async with self._dm_dispatch_lock:
            with self.db.dm_dispatch_slot() as acquired:
                if not acquired:
                    return {"sent": 0, "skipped": 0, "forbidden_disabled": 0, "errors": 0}
                dispatcher = ReminderDispatcher(
                    self, self.db, lambda: self._stopping, get_local_now, build_user_schedule_payload,
                )
                return await dispatcher.dispatch(now_dt)

    async def nightly_dm_push_loop(self) -> None:
        await nightly_dm_push_loop(self, self.dispatch_due_dm_pushes)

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
        network = configured()
        if network.mode != "local" and (self._network_task is None or self._network_task.done()):
            self._network_task = asyncio.create_task(self._network_loop(network))

    async def _network_loop(self, network: Config) -> None:
        await self.wait_until_ready()
        while not self._stopping and not self.is_closed():
            work = asyncio.create_task(asyncio.to_thread(
                network_maintenance, self.db, network, lambda: self._stopping,
            ))
            try:
                failed = await asyncio.shield(work)
                if failed:
                    print(f"HKTT network: {failed} pending, retrying next cycle.", flush=True)
            except asyncio.CancelledError:
                # Let the current request release SQLite before the client closes it.
                await asyncio.gather(work, return_exceptions=True)
                raise
            except Exception as error:
                print(f"HKTT network: {type(error).__name__}, retrying next cycle.", flush=True)
            await asyncio.sleep(network.interval)

    async def on_ready(self) -> None:
        if not self._stopping and not self.is_closed():
            self._ensure_workers()
            print(f"✅ HK Cycle Timetable Bot online as {self.user}", flush=True)

    async def on_resumed(self) -> None:
        self._ensure_workers()

    async def close(self) -> None:
        self._stopping = True
        async with self._shutdown_lock:
            workers = [t for t in (self._bg_task, self._dm_task, getattr(self, "_network_task", None))
                       if t is not None and t is not asyncio.current_task()]
            for worker in workers:
                if not worker.done():
                    worker.cancel()
            try:
                await asyncio.gather(*workers, return_exceptions=True)
            finally:
                await super().close()


def main() -> None:
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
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

    try:
        run_client(client, token)
    finally:
        db.close()


if __name__ == "__main__":
    main()
