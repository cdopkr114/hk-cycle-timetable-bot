"""The five public Discord commands and their shared channel policy."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import discord
from discord import app_commands

from db import CooldownManager, TimetableDB
from i18n import normalize_lang, tr
from models import UserProfile
from ui_class_admin import ClassAdminDashboardView, resolve_class_console_state
from ui_embeds import build_class_admin_embed, build_setup_dashboard_embed
from ui_setup import (
    CalibrationView, SetupDashboardView, ShareBotView, build_share_bot_payload, resolve_interaction_client_id,
)
from ui_setup_common import is_bot_dm, resolve_locale_lang


def resolve_interaction_lang(db: TimetableDB, interaction: discord.Interaction | Any) -> str:
    """Resolve saved user language, falling back to Discord client locale for first-time users."""
    uid = str(getattr(getattr(interaction, "user", None), "id", "") or "")
    user = db.get_user(uid) if uid else None
    return _preferred_language(interaction, user)


def _preferred_language(interaction: discord.Interaction, user: UserProfile | None) -> str:
    if user and user.get("language"):
        return normalize_lang(user["language"])
    return resolve_locale_lang(interaction)


@dataclass(frozen=True)
class SlashCommands:
    db: TimetableDB
    cooldowns: CooldownManager
    channel_allowed: Callable[[discord.Interaction], bool]
    show_timetable: Callable[[discord.Interaction, str, str, str, bool | None], Awaitable[None]]

    def register(self, tree: app_commands.CommandTree) -> None:
        self._setup(tree)
        self._timetable(tree)
        self._calibrate(tree)
        self._share(tree)
        self._class_console(tree)

    async def _context(self, interaction: discord.Interaction) -> tuple[str, UserProfile | None] | None:
        user = self.db.get_user(str(interaction.user.id))
        lang = _preferred_language(interaction, user)
        if self.channel_allowed(interaction):
            return lang, user
        await interaction.response.send_message(
            tr(lang, "此頻道未啟用課表指令。", "Timetable commands are not enabled in this channel."),
            ephemeral=True,
        )
        return None

    def _setup(self, tree: app_commands.CommandTree) -> None:
        @tree.command(
            name="setup",
            description=app_commands.locale_str(
                "開啟 20 秒手機設定精靈：綁定校曆、上傳課表 PDF／JSON、選修與分享碼全在選單內搞定",
                key="setup_desc",
            ),
        )
        @app_commands.allowed_installs(guilds=True, users=True)
        @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
        async def slash_setup(interaction: discord.Interaction) -> None:
            ctx = await self._context(interaction)
            if ctx is None:
                return
            lang, user = ctx
            uid = str(interaction.user.id)

            # In private DMs, keep setup messages persistent so switching apps to ask AI never loses context
            is_ephemeral = not is_bot_dm(interaction)
            key = user.get("school_key") if user else None
            school = self.db.get_school(key) if key else None
            await interaction.response.send_message(
                embed=build_setup_dashboard_embed(user, school, lang_override=lang),
                view=SetupDashboardView(self.db, uid, self.cooldowns, lang_override=lang),
                ephemeral=is_ephemeral,
            )

    def _timetable(self, tree: app_commands.CommandTree) -> None:
        @tree.command(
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
            ctx = await self._context(interaction)
            if ctx is None:
                return
            lang, _ = ctx
            mode = option.value if option is not None else "next_school"
            await self.show_timetable(interaction, lang, mode, (custom or "").strip(), private)

    def _calibrate(self, tree: app_commands.CommandTree) -> None:
        @tree.command(
            name="calibrate",
            description=app_commands.locale_str(
                "🌀 颱風／黑雨／特別停課後一鍵手動校準今天是 Day X（或恢復跟隨官網）",
                key="calibrate_desc",
            ),
        )
        @app_commands.allowed_installs(guilds=True, users=True)
        @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
        async def slash_calibrate(interaction: discord.Interaction) -> None:
            ctx = await self._context(interaction)
            if ctx is None:
                return
            lang, user = ctx
            uid = str(interaction.user.id)
            key = user.get("school_key") if user else None
            school = self.db.get_school(key) if key else None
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
                view=CalibrationView(self.db, uid),
                ephemeral=True,
            )

    def _share(self, tree: app_commands.CommandTree) -> None:
        @tree.command(
            name="share",
            description=app_commands.locale_str(
                "📣 分享香港中小學課表機器人給同班同學（附 1 秒個人直裝與邀請進班群連結）",
                key="share_desc",
            ),
        )
        @app_commands.allowed_installs(guilds=True, users=True)
        @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
        async def slash_share(interaction: discord.Interaction) -> None:
            ctx = await self._context(interaction)
            if ctx is None:
                return
            lang, _ = ctx
            uid = str(interaction.user.id)
            cid = resolve_interaction_client_id(interaction)
            copy_text, embed, _ = build_share_bot_payload(lang=lang, client_id=cid, public_card=False)
            await interaction.response.send_message(
                content=copy_text,
                embed=embed,
                view=ShareBotView(
                    self.db,
                    self.cooldowns,
                    uid,
                    client_id=cid,
                    in_guild=(not is_bot_dm(interaction)),
                    from_setup=False,
                    public_card=False,
                    lang_override=lang,
                ),
                ephemeral=(not is_bot_dm(interaction)),
            )

    def _class_console(self, tree: app_commands.CommandTree) -> None:
        @tree.command(
            name="class",
            description=app_commands.locale_str(
                "🏫 B2C2B 班別同步控制台：一次設定全班同步、停課校準廣播與部署統計",
                key="class_desc",
            ),
        )
        @app_commands.allowed_installs(guilds=True, users=True)
        @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
        async def slash_class(interaction: discord.Interaction) -> None:
            ctx = await self._context(interaction)
            if ctx is None:
                return
            lang, _ = ctx
            uid = str(interaction.user.id)
            role, metrics = resolve_class_console_state(self.db, uid)
            embed = build_class_admin_embed(metrics, role=role, lang=lang)
            view = ClassAdminDashboardView(self.db, self.cooldowns, uid, lang_override=lang)
            await interaction.response.send_message(
                embed=embed,
                view=view,
                ephemeral=(not is_bot_dm(interaction)),
            )
