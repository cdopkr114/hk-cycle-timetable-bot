#!/usr/bin/env python3
"""
ui_setup_common.py
Shared lightweight UI helpers and owner-scoped base view for the /setup wizard submodules.
"""

from __future__ import annotations

from typing import Any

import discord

from db import CooldownManager, TimetableDB
from i18n import normalize_lang, tr
from ui_embeds import build_setup_dashboard_embed


def _user_lang(db: TimetableDB, user_id: str) -> str:
    user = db.get_user(str(user_id))
    return normalize_lang((user or {}).get("language"))


def _dashboard_for_user(db: TimetableDB, user_id: str) -> tuple[discord.Embed, dict[str, Any] | None]:
    user = db.get_user(user_id)
    school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
    return build_setup_dashboard_embed(user, school), user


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
        from ui_setup import SetupDashboardView

        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )
