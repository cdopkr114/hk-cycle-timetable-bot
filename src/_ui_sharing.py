"""Sharing, backup export and account deletion views."""

from __future__ import annotations

import io
import re
from typing import Any

import discord

from panel_routes import Panel, mark_panel

from _ui_lesson_editor import build_user_backup_json
from _ui_timetable_import import ShareCodeRedeemModal
from class_sync_service import strip_personal_template_fields
from db import CooldownManager, TimetableDB
from i18n import normalize_lang, to_zh_hans, tr
from network_publish import invitations
from timetable_service import delete_current_profile
from ui_setup_common import (
    _OneShotConfirmation,
    _SetupNavigation,
    _OwnerScopedSubMenu,
    _dashboard_for_user,
    _user_lang,
    build_bot_share_links,
    build_share_bot_payload,
    handle_ui_error,
    is_bot_dm,
    resolve_interaction_client_id,
)


class ConfirmDeleteView(_OneShotConfirmation):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        super().__init__(db, cooldowns, user_id)
        self._revision = db.deletion_revision(self.user_id)
        self.confirm_delete_btn.label = tr(self.lang, "⚠️ 確認刪除個人資料", "⚠️ Delete My Profile")
        self.cancel_btn.label = tr(self.lang, "取消", "Cancel")

    @discord.ui.button(label="⚠️ 確認刪除個人資料", style=discord.ButtonStyle.danger)
    async def confirm_delete_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._claim(interaction):
            return
        lang = _user_lang(self.db, self.user_id)
        stats = delete_current_profile(self.db, self.user_id, self._revision)
        if stats is None:
            await interaction.response.send_message(
                tr(lang, "⚠️ 資料已變更，未刪除任何內容。請從 `/setup` 重新確認。",
                   "⚠️ Your data changed. Nothing was deleted. Confirm again from `/setup`."),
                ephemeral=True,
            )
            return
        mc_line_zh = f"\n- 已解散你管理的託管班別：`{stats['deleted_managed_classes']}` 個（同學課表均保留）" if stats.get("deleted_managed_classes") else ""
        mc_line_en = f"\n- Disbanded managed class(es): `{stats['deleted_managed_classes']}` (classmates' data kept)" if stats.get("deleted_managed_classes") else ""
        if stats.get("queued_withdrawals"):
            mc_line_zh += "\n- 跨服邀請已排隊撤銷，節點處理前仍可能有效。"
            mc_line_en += "\n- Network withdrawal queued. Codes may still work until the nodes respond."
        await interaction.response.edit_message(
            content=tr(
                lang,
                "🗑️ **已從機器人的資料庫刪除你的個人資料。**\n"
                f"- 已移除個人課表：`{stats['deleted_users']}` 筆\n"
                f"- 已撤銷你建立的分享碼：`{stats['deleted_share_codes']}` 個{mc_line_zh}\n"
                f"- 已清理孤立學校快取：`{stats['cleaned_orphan_schools']}` 間\n\n"
                "舊備份會按主機的保留設定輪替。輸入 `/setup` 可重新開始。",
                "🗑️ **Your profile has been removed from the live database.**\n"
                f"- Removed timetable profile: `{stats['deleted_users']}`\n"
                f"- Revoked share codes: `{stats['deleted_share_codes']}`{mc_line_en}\n"
                f"- Cleaned orphan school caches: `{stats['cleaned_orphan_schools']}`\n\n"
                "Earlier backups expire on the host's rotation schedule. Use `/setup` to start fresh.",
            ),
            embed=None,
            view=None,
        )

    @discord.ui.button(label="取消", style=discord.ButtonStyle.secondary)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._claim(interaction):
            return
        lang = _user_lang(self.db, self.user_id)
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(lang, "已取消刪除操作，你的資料完好無損。", "Deletion cancelled — your data is safe."),
            embed=embed,
            view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await handle_ui_error(self.db, interaction, error, source="ConfirmDeleteView")


class ShareBotView(_SetupNavigation, discord.ui.View):
    """Interactive share-this-bot view with static 1-tap OAuth2 link buttons & optional channel post."""

    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager | None,
        user_id: str,
        *,
        client_id: str | int | None = None,
        in_guild: bool = False,
        from_setup: bool = False,
        public_card: bool = False,
        lang_override: str | None = None,
    ) -> None:
        super().__init__(timeout=None if public_card else 600)
        self.db = db
        self.cooldowns = cooldowns or CooldownManager()
        self.user_id = str(user_id)
        self.client_id = str(client_id or "")
        self.in_guild = in_guild
        self.from_setup = from_setup
        self.public_card = public_card
        lang = _user_lang(db, self.user_id, fallback_lang=lang_override)
        self.lang = lang

        links = build_bot_share_links(client_id)
        if links["user_install_url"]:
            self.add_item(
                discord.ui.Button(
                    label=tr(lang, "➕ 個人直裝（免加群）", "➕ Add to My Apps"),
                    style=discord.ButtonStyle.link,
                    url=links["user_install_url"],
                    row=0,
                )
            )
        if links["guild_invite_url"] and links["guild_invite_url"] != links["user_install_url"]:
            self.add_item(
                discord.ui.Button(
                    label=tr(lang, "🏫 邀請進班群", "🏫 Add to Server"),
                    style=discord.ButtonStyle.link,
                    url=links["guild_invite_url"],
                    row=0,
                )
            )

        if not public_card:
            if in_guild:
                post_btn = discord.ui.Button(
                    label=tr(lang, "📢 發到本頻道安利", "📢 Post to Channel"),
                    style=discord.ButtonStyle.success,
                    row=1,
                )
                post_btn.callback = self._on_post_public  # type: ignore[method-assign]
                self.add_item(post_btn)
            if from_setup:
                back_btn = discord.ui.Button(
                    label=tr(lang, "⬅️ 返回分享更多", "⬅️ Back"),
                    style=discord.ButtonStyle.secondary,
                    row=1,
                )
                back_btn.callback = self._on_back_more  # type: ignore[method-assign]
                self.add_item(back_btn)
        mark_panel(self, Panel.SHARE)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.public_card:
            return True
        if str(interaction.user.id) != self.user_id:
            lang = _user_lang(self.db, str(interaction.user.id))
            await interaction.response.send_message(
                tr(lang, "請自行敲 `/share` 取得分享卡片哦！", "Run `/share` to open your own share card!"),
                ephemeral=True,
            )
            return False
        return True

    async def _on_post_public(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id, fallback_lang=self.lang)
        wait_s = self.cooldowns.check_and_touch(self.user_id, "bot_share_post", 30.0)
        if wait_s > 0:
            await interaction.response.send_message(
                tr(lang, f"⏳ 剛分享過卡片啦，請 `{wait_s}` 秒後再發！", f"⏳ Recently shared — please wait `{wait_s}`s!"),
                ephemeral=True,
            )
            return
        cid = self.client_id or resolve_interaction_client_id(interaction)
        _, pub_embed, _ = build_share_bot_payload(lang=lang, client_id=cid, public_card=True)
        pub_view = self._open(ShareBotView,
            self.db,
            self.cooldowns,
            self.user_id,
            client_id=cid,
            in_guild=True,
            from_setup=False,
            public_card=True,
            lang_override=lang,
        )
        await interaction.response.send_message(embed=pub_embed, view=pub_view, ephemeral=False)

    async def _on_back_more(self, interaction: discord.Interaction) -> None:
        user = self.db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        has_timetable = bool(user and any((user.get("cycle_days") or {}).values()))
        content = (
            tr(
                lang,
                "🔗 **同班分享與資料管理**：10 秒輸入／生成同班分享碼、分享本機器人、匯出 JSON 備份，或隨時清除你的個人資料：",
                "🔗 **Share & Data Management**: Redeem/create share codes, share this bot, export JSON backup, or delete your data:",
            )
            if has_timetable
            else tr(
                lang,
                "🔗 **同班分享與資料管理**：輸入同班 10 秒分享碼、分享本機器人給同學，或清除你已綁定的資料：",
                "🔗 **Share & Data Management**: Redeem a class share code, share this bot with classmates, or delete your data:",
            )
        )
        await interaction.response.edit_message(
            content=content,
            embed=None,
            view=self._open(MoreMenuView, self.db, self.cooldowns, self.user_id),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await handle_ui_error(self.db, interaction, error, source="ShareBotView")


def _classmate_invite(lang: str, code: str, install_url: str) -> tuple[str, discord.Embed]:
    """Keep the entire invitation in copyable text and sender tips in the embed."""
    if install_url:
        content = tr(
            lang,
            "📅 HKTT 同班課表（一次複製，不會自動更新）\n"
            "➕ 安裝到個人帳號（已安裝可跳過）\n{url}\n"
            "在 Discord 輸入 /setup →「輸分享碼」。若看到「分享更多」，先點進去。\n"
            "貼上整段邀請或以下分享碼\n{code}",
            "📅 HKTT Class Timetable · One-time copy, no automatic updates\n"
            "➕ Add to My Apps (skip if already installed)\n{url}\n"
            "In Discord, run /setup → Enter Code. If you see More, choose More → Enter Code.\n"
            "Paste this whole invitation or just the code below\n{code}",
        ).format(url=install_url, code=code)
        guide = tr(
            lang,
            "長按本訊息 → **複製文字**，把安裝連結、操作步驟和分享碼一起傳給同學。",
            "Long-press this message → **Copy Text** to share the install link, steps and code together.",
        )
    else:
        content = code
        guide = tr(
            lang,
            "暫時無法取得安裝連結。已安裝的同學可在 `/setup` →「輸分享碼」貼上上方代碼。",
            "Install link unavailable. Classmates with HKTT can paste the code in `/setup` → Enter Code.",
        )
    tips = tr(
        lang,
        "分享碼不含你的個人選修與備註。需要全班自動同步更新？請用 `/class` 建立託管班別。",
        "Your electives and personal notes stay private. Use `/class` for automatic class updates.",
    )
    return content, discord.Embed(
        title=tr(lang, "🔗 同班分享碼已產生", "🔗 Class Share Code Ready"),
        description=f"{guide}\n{tips}",
        color=0x22C55E,
    )


class MoreMenuView(_OwnerScopedSubMenu):
    """Focused context-aware mobile hub for class share codes, sharing the bot, and account data deletion."""

    def __init__(self, db: TimetableDB, cooldowns: CooldownManager | None, user_id: str) -> None:
        super().__init__(db, cooldowns, user_id)
        user = db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        self.lang = lang
        has_timetable = bool(user and any((user.get("cycle_days") or {}).values()))

        redeem_btn = discord.ui.Button(label=tr(lang, "🔗 輸分享碼", "🔗 Enter Code"), style=discord.ButtonStyle.success, row=0)
        redeem_btn.callback = self._on_redeem  # type: ignore[method-assign]
        self.add_item(redeem_btn)

        if has_timetable:
            create_share_btn = discord.ui.Button(label=tr(lang, "📤 生分享碼", "📤 New Code"), style=discord.ButtonStyle.success, row=0)
            create_share_btn.callback = self._on_create_share  # type: ignore[method-assign]
            self.add_item(create_share_btn)

        share_bot_btn = discord.ui.Button(label=tr(lang, "📣 分享機器人", "📣 Share Bot"), style=discord.ButtonStyle.primary, row=0)
        share_bot_btn.callback = self._on_share_bot  # type: ignore[method-assign]
        self.add_item(share_bot_btn)

        if has_timetable:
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
        lang = _user_lang(self.db, self.user_id, fallback_lang=self.lang)
        await interaction.response.send_modal(
            self._open(ShareCodeRedeemModal, self.db, self.cooldowns, self.user_id, lang_override=lang)
        )

    async def _on_share_bot(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        cid = resolve_interaction_client_id(interaction)
        copy_text, embed, _ = build_share_bot_payload(lang=lang, client_id=cid, public_card=False)
        await interaction.response.edit_message(
            content=copy_text,
            embed=embed,
            view=self._open(ShareBotView,
                self.db,
                self.cooldowns,
                self.user_id,
                client_id=cid,
                in_guild=(not is_bot_dm(interaction)),
                from_setup=True,
                public_card=False,
            ),
        )

    async def _on_create_share(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        wait_s = self.cooldowns.check_and_touch(self.user_id, "share_create", 10.0)
        if wait_s > 0:
            await interaction.response.send_message(
                tr(lang, f"⏳ 請 `{wait_s}` 秒後再產生分享碼。", f"⏳ Please wait `{wait_s}`s before generating another code."),
                ephemeral=True,
            )
            return

        try:
            with self.db.transaction():
                user = self.db.get_user(self.user_id)
                if not user or not any((user.get("cycle_days") or {}).values()):
                    code = ""
                else:
                    school_key = user.get("school_key") or ""
                    tpl = strip_personal_template_fields(user)
                    code = self.db.create_share_code(
                        self.user_id,
                        school_key,
                        {"template": tpl},
                        require_school_exists=True,
                    )
        except ValueError as err:
            await interaction.response.send_message(
                tr(lang, f"⚠️ {err}", f"⚠️ Could not create share code: {err}"),
                ephemeral=True,
            )
            return
        if not code:
            await interaction.response.send_message(
                tr(lang, "⚠️ 請先匯入班別課表後再產生分享碼哦！", "⚠️ Please import a timetable before creating a share code!"),
                ephemeral=True,
            )
            return
        links = build_bot_share_links(resolve_interaction_client_id(interaction))
        content, embed = _classmate_invite(lang, code, links["user_install_url"])
        await interaction.response.send_message(
            content=content, embed=embed, ephemeral=not is_bot_dm(interaction),
        )

    async def _on_export_backup(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        user = self.db.get_user(self.user_id)
        if not user or not any((user.get("cycle_days") or {}).values()):
            await interaction.response.send_message(
                tr(lang, "⚠️ 你尚未匯入課表，暫無可匯出的備份哦。", "⚠️ No timetable imported yet to export."),
                ephemeral=True,
            )
            return
        try:
            raw_json = build_user_backup_json(user)
        except ValueError as err:
            err_s = to_zh_hans(str(err)) if lang == "zh-Hans" else str(err)
            await interaction.response.send_message(
                tr(
                    lang,
                    f"⚠️ 無法匯出備份：{err_s}",
                    "⚠️ Cannot export backup: the timetable backup exceeds the `512 KB` import limit. Please shorten overly long notes first.",
                ),
                ephemeral=True,
            )
            return
        safe_cls = re.sub(r"[^A-Za-z0-9_-]+", "_", str(user.get("class_name") or "my"))[:20] or "my"
        buf = io.BytesIO(raw_json.encode("utf-8"))
        await interaction.response.send_message(
            content=tr(
                lang,
                "💾 **已匯出你的個人課表 JSON 備份檔**（含每節課表、上下課鐘點與 Day 提醒）！\n"
                "以後升班或重設時，點 `/setup` → `📄 課表匯入` → `📄上傳 PDF/JSON` 上傳檔案。只還原個人課表，不含校曆綁定、校準、私訊設定或班別關係。",
                "💾 **Exported your personal timetable JSON backup** (lessons, bell times & day reminders)!\n"
                "To restore later, run `/setup` → `📄 Timetable` → `📄 PDF/JSON` and upload the file. Calendar binding, calibration, DMs and class membership or ownership are excluded.",
            ),
            file=discord.File(buf, filename=f"timetable_{safe_cls}_backup.json"),
            ephemeral=(not is_bot_dm(interaction)),
        )

    async def _on_delete(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        managed_cnt = len(self.db.list_managed_classes_by_manager(self.user_id))
        warn_zh = (
            f"\n⚠️ 你目前管理的 `{managed_cnt}` 個託管班別也會一併解散（已加入同學的個人課表會完整保留）。"
            if managed_cnt
            else ""
        )
        warn_en = (
            f"\n⚠️ Your `{managed_cnt}` managed class(es) will also be disbanded (members keep their own timetables)."
            if managed_cnt
            else ""
        )
        if invitations(self.db, self.user_id):
            warn_zh += "\n跨服邀請將排隊撤銷，節點處理前仍可能有效。"
            warn_en += "\nNetwork withdrawals will be queued. Codes may work until the nodes respond."
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"⚠️ **確定刪除你的個人課表、校準和分享碼嗎？** 此操作無法復原。{warn_zh}\n"
                "舊備份會保留至輪替。其他人已取得的副本會保留，仍有人使用的校曆會移除建立者 ID。\n"
                "個人課表匯出檔不會還原校曆、校準、私訊設定或班別關係。",
                f"⚠️ **Delete your profile, calibration and share codes?** This cannot be undone.{warn_en}\n"
                "Earlier backups remain until rotation. Others keep their copies. Shared calendars still in use lose your creator ID.\n"
                "Timetable exports do not restore calendars, calibration, DM settings or class relationships.",
            ),
            embed=None,
            view=self._open(ConfirmDeleteView, self.db, self.cooldowns, self.user_id),
        )

    async def _on_back(self, interaction: discord.Interaction) -> None:
        await self._go_home(interaction)
