"""Recover expired forms and panels while preserving owner and private-message checks."""
from __future__ import annotations

import re
import discord
from bot_commands import resolve_interaction_lang as _resolve_interaction_lang
from db import CooldownManager, TimetableDB
from i18n import tr
from ui_class_admin import ClassAdminDashboardView, resolve_class_console_state
from ui_embeds import build_class_admin_embed, build_setup_dashboard_embed
from ui_setup import (
    CalibrationView,
    SetupDashboardView,
    ShareBotView,
    build_share_bot_payload,
    resolve_interaction_client_id,
)
from ui_setup_common import is_bot_dm, is_interaction_handled
from dataclasses import dataclass
from panel_routes import Panel, panel_for
from ui_timetable_views import _check_card_owner, _msg_is_ephemeral


def _already_registered(client: discord.Client, interaction: discord.Interaction, custom_id: str) -> bool:
    """Isolate discord.py internal registries used only for pre-existing live handlers."""
    store = getattr(getattr(client, "_connection", None), "_view_store", None)
    if store is None:
        return False
    if interaction.type is discord.InteractionType.modal_submit:
        for name in ("_modals", "_recent_modals"):
            registry = getattr(store, name, None)
            if isinstance(registry, dict) and custom_id in registry:
                return True
        return False
    data = getattr(interaction, "data", None) or {}
    comp_type = data.get("component_type")
    msg_id = getattr(getattr(interaction, "message", None), "id", None)
    key = (comp_type, custom_id)
    views = getattr(store, "_views", {})
    if any(key in views.get(mid, {}) for mid in (msg_id, None)):
        return True
    for dyn_key in getattr(store, "_dynamic_items", ()):
        if isinstance(dyn_key, re.Pattern) and dyn_key.fullmatch(custom_id):
            return True
        if isinstance(dyn_key, tuple) and len(dyn_key) == 2 and dyn_key[0] == comp_type:
            pat = dyn_key[1]
            if hasattr(pat, "fullmatch") and pat.fullmatch(custom_id):
                return True
    return False


@dataclass(frozen=True)
class InteractionRouter:
    client: discord.Client
    db: TimetableDB
    cooldowns: CooldownManager

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        """Gracefully revive expired or post-restart /setup panels & modals instead of 'did not respond'."""
        if interaction.type is discord.InteractionType.modal_submit:
            if interaction.response.is_done():
                return
            data = getattr(interaction, "data", None) or {}
            custom_id = str(data.get("custom_id") or "")
            if _already_registered(self.client, interaction, custom_id):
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
        if not custom_id or custom_id.startswith("hk_tt:"):
            return
        if _already_registered(self.client, interaction, custom_id):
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
            panel = panel_for(custom_id, msg_obj)
            embeds = getattr(msg_obj, "embeds", None) or []
            if panel == Panel.CLASS:
                role, metrics = resolve_class_console_state(self.db, uid)
                revive_msg = tr(
                    lang,
                    "🔄 **班別同步控制台剛才已超時，已為你重新整理啦！**",
                    "🔄 **Class Sync Console expired — refreshed automatically!**",
                )
                embed: discord.Embed | None = build_class_admin_embed(metrics, role=role, lang=lang)
                view: discord.ui.View = ClassAdminDashboardView(self.db, self.cooldowns, uid, lang_override=lang)
            elif panel == Panel.SHARE:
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
            elif panel == Panel.CALIBRATE:
                revive_msg = tr(
                    lang,
                    "🔄 **颱風／黑雨校準面板已重新整理啦！**",
                    "🔄 **Calibration panel refreshed!**",
                )
                embed = None
                view = CalibrationView(self.db, uid, self.cooldowns, from_setup=False)
            elif panel == Panel.UNCONFIGURED:
                revive_msg = tr(
                    lang,
                    "🔄 **面板已過期，請重新輸入 `/timetable` 或點 `/setup` 開始設定哦！**",
                    "🔄 **That panel expired. Please run `/timetable` or `/setup` to start!**",
                )
                embed = embeds[0] if embeds else None
                view = SetupDashboardView(self.db, uid, self.cooldowns, lang_override=lang)
            else:
                user = self.db.get_user(uid)
                key = user["school_key"] if user else None
                school = self.db.get_school(key) if key else None
                revive_msg = tr(
                    lang,
                    "🔄 **這個設定面板剛才已超時（或機器人剛重啟），已為你自動重新整理啦！** 請重新點下方按鈕：",
                    "🔄 **This setup panel expired (or the bot just restarted) — refreshed automatically!** Tap a button below:",
                )
                embed = build_setup_dashboard_embed(user, school, lang_override=lang)
                view = SetupDashboardView(self.db, uid, self.cooldowns, lang_override=lang)
            async def send_panel(private: bool) -> None:
                if embed is None:
                    await interaction.response.send_message(content=revive_msg, view=view, ephemeral=private)
                else:
                    await interaction.response.send_message(content=revive_msg, view=view, embed=embed, ephemeral=private)

            try:
                if is_bot_dm(interaction) or is_msg_ephemeral:
                    await interaction.response.edit_message(content=revive_msg, embed=embed, view=view)
                else:
                    await send_panel(True)
            except discord.HTTPException:
                try:
                    if not interaction.response.is_done():
                        await send_panel(not is_bot_dm(interaction))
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
