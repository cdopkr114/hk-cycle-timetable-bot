"""Opt-in, private Discord controls for cross-instance invitations."""
from __future__ import annotations

import asyncio
import io
from typing import Any

import discord

from i18n import tr
from network_packs import fingerprint, make_pack
from network_protocol import Config, Unavailable, configured, encode, parse_invite
from network_publish import Invitation, invitations, publish, revoke
from network_service import accept, lookup, refresh_subscription, subscribed
from ui_setup_common import (
    _ActionConfirmation, _OwnerScopedSubMenu, _dashboard_for_user, safe_label,
)


def _problem(lang: str) -> str:
    return tr(lang, "⚠️ 邀請無效、已變更或來源未獲信任。請核對網址及最新邀請，原有資料未變。",
              "⚠️ Invalid, changed or untrusted invitation. Check the source and request a fresh code. No changes made.")


def _offline(lang: str) -> str:
    return tr(lang, "⚠️ 暫時連不上跨服節點，已保留原有課表。請稍後再試。",
              "⚠️ Network node unavailable. Your current timetable is safe. Try again later.")


async def _home(owner: Any, click: discord.Interaction, lang: str, message: str) -> None:
    embed, _ = _dashboard_for_user(owner.db, owner.user_id, lang_override=lang)
    await click.edit_original_response(content=message, embed=embed, attachments=[],
        view=owner.setup.dashboard_view(owner.db, owner.user_id, owner.cooldowns, lang_override=lang, setup=owner.setup))


async def try_invitation(owner: Any, interaction: discord.Interaction, lang: str, raw: str,
                         *, required: str = "") -> bool:
    """Return False for all existing local inputs without performing any external request."""
    try:
        parsed = parse_invite(raw)
    except ValueError:
        await interaction.response.send_message(_problem(lang), ephemeral=True)
        return True
    if not parsed:
        return False
    config = configured()
    if config.mode == "local":
        await interaction.response.send_message(
            tr(lang, "這是跨服邀請。這台機器人未開啟跨服功能，請在已連接的機器人使用。",
               "This bot has cross-instance sharing disabled. Use a connected bot for this invitation."),
            ephemeral=True)
        return True
    code, target = parsed
    if required and not code.startswith(required + "-"):
        await interaction.response.send_message(
            tr(lang, "請改用 /setup → 跨服邀請 → 輸入邀請。", "Use /setup → Network → Enter Invite."),
            ephemeral=True)
        return True
    if not config.trusted(target or config.hub):
        await interaction.response.send_message(
            tr(lang, "這台機器人未連接邀請的來源。請貼上含 @網域 的完整邀請，或聯絡管理員。",
               "Source not connected. Paste the full invitation with @domain or contact the operator."),
            ephemeral=True)
        return True
    if owner.cooldowns.check_and_touch(owner.user_id, "network_lookup", 3.0):
        await interaction.response.send_message(tr(lang, "請稍等幾秒再試。", "Try again in a few seconds."), ephemeral=True)
        return True
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        offer = await asyncio.to_thread(lookup, config, raw)
    except ValueError as error:
        await interaction.edit_original_response(content=_offline(lang) if isinstance(error, Unavailable) else _problem(lang))
        return True
    if offer.kind == "CLS" and owner.db.list_managed_classes_by_manager(owner.user_id):
        await interaction.edit_original_response(content=tr(
            lang, "你正在管理班別，無法加入其他班別。", "Class managers cannot join another class."))
        return True
    detail = {
        "CLS": tr(lang, "加入班別並取代現有課表和校曆。之後自動同步班別更新，隨時可在 /class 退出並保留課表。",
                  "Join and replace your timetable and calendar. Updates sync automatically. Leave via /class to keep a copy."),
        "HK": tr(lang, "一次複製課表及所附校曆，取代原有資料。", "Copy the timetable and any attached calendar once, replacing yours."),
        "CAL": tr(lang, "一次替換校曆並清除舊校準，保留課表。", "Replace the calendar and reset calibration once. Keep your lessons."),
    }[offer.kind]
    user = owner.db.get_user(owner.user_id)
    if user and (user.get("school_key") or user.get("class_name")):
        current = owner.db.get_school(user["school_key"]) if user.get("school_key") else None
        previous = " · ".join(safe_label(s) for s in (
            (current or {}).get("name"), user.get("class_name"),
        ) if s)
        if previous:
            detail += tr(lang, f"\n目前使用 **{previous}**。", f"\nCurrently using **{previous}**.")
    if offer.kind == "CLS" and not offer.school:
        detail += tr(lang, "\n⚠️ 班別未附校曆，加入後會移除原有校曆，暫時只可按 Day 查課。",
                     "\n⚠️ No class calendar. Joining removes your current calendar. Look up lessons by Day.")
    if user and user.get("managed_class_id"):
        detail += tr(lang, "\n⚠️ 這會取代目前的班別同步或管理員草稿。",
                     "\n⚠️ This replaces your current class sync or manager draft.")
    if offer.mirror and offer.mirror == config.hub:
        detail += tr(lang, "\n來源暫時離線時會向已配置的中轉站查詢班別更新。",
                     "\nWhen the source is offline, your configured hub can supply updates.")
    title = " · ".join(safe_label(s) for s in (offer.school, offer.class_name) if s) or offer.kind
    text = f"**{title}** · {offer.kind} v{offer.revision}\n<{offer.source}>\n\n{detail}"

    async def confirm(click: discord.Interaction) -> None:
        try:
            await asyncio.to_thread(accept, owner.db, config, owner.user_id, owner._revision, offer, lang)
        except ValueError as error:
            await _home(owner, click, lang, _offline(lang) if isinstance(error, Unavailable) else _problem(lang))
            return
        await _home(owner, click, lang, tr(lang, "✅ 已套用邀請。若有選修科，請核對選擇。",
                                           "✅ Invitation applied. Check your elective choices if applicable."))

    view = _ActionConfirmation(owner, tr(lang, "確認套用", "Confirm"), confirm, deferred=True, lang=lang)
    await interaction.edit_original_response(content=text, view=view)
    return True


async def sync_remote_member(owner: Any, interaction: discord.Interaction, lang: str) -> bool:
    if not subscribed(owner.db, owner.class_id):
        return False
    user = owner.db.get_user(owner.user_id)
    if not user or user["managed_class_id"] != owner.class_id:
        await interaction.response.send_message(_problem(lang), ephemeral=True)
        return True
    await interaction.response.defer()
    try:
        status = await asyncio.to_thread(refresh_subscription, owner.db, configured(), owner.class_id)
        if status in ("withdrawn", "gone"):
            message = tr(lang, "這個跨服班別已停止同步，保留最後的課表。",
                         "Sync ended. Your last timetable is still available.")
        elif status == "mirror":
            message = tr(lang, "來源離線，已核對中轉站副本。", "Source offline. Checked the hub copy.")
        else:
            message = tr(lang, "✅ 已核對跨服班別的最新版本。", "✅ Checked the latest class version with the source.")
    except ValueError:
        message = _offline(lang)
    await _home(owner, interaction, lang, message)
    return True


def add_network_button(owner: Any, lang: str, redeem: type) -> None:
    config = configured()
    if config.mode == "local":
        return

    async def open_menu(interaction: discord.Interaction) -> None:
        menu = NetworkMenu(owner, config, lang, redeem)
        await interaction.response.send_message(content=menu.description(), view=menu, ephemeral=True)

    button: discord.ui.Button[Any] = discord.ui.Button(label=tr(lang, "🌍 跨服邀請", "🌍 Network"), row=2)
    button.callback = open_menu  # type: ignore[method-assign]
    owner.add_item(button)


class NetworkMenu(_OwnerScopedSubMenu):
    def __init__(self, owner: Any, config: Config, lang: str, redeem: type) -> None:
        super().__init__(owner.db, owner.cooldowns, owner.user_id)
        self.setup = owner.setup
        self.config = config
        self.lang = lang
        self.redeem = redeem
        self.existing = invitations(self.db, self.user_id)
        self._button(tr(lang, "🔗 輸入邀請", "🔗 Enter Invite"), self._enter, 0)
        self._button(tr(lang, "返回設定", "Back to setup"), self._go_home, 0)
        user = self.db.get_user(self.user_id)
        kinds = []
        if config.can_publish and user:
            if any(user["cycle_days"].values()):
                kinds.append("HK")
            if user["school_key"]:
                kinds.append("CAL")
            if self.db.list_managed_classes_by_manager(self.user_id):
                kinds.append("CLS")
        labels = {"HK": tr(lang, "分享課表", "Share timetable"), "CAL": tr(lang, "分享校曆", "Share calendar"),
                  "CLS": tr(lang, "分享班別", "Share class")}
        for kind in kinds:
            if kind not in self.existing:
                self._button(labels[kind], self._create(kind), 1, discord.ButtonStyle.primary)
                if kind == "CLS" and config.mirror:
                    self._button(tr(lang, "分享班別並存副本", "Share class with mirror"),
                                 self._create(kind, mirror=True), 2)
        for kind, invite in self.existing.items():
            self._button(tr(lang, f"複製 {kind}", f"Copy {kind}"), self._copy(invite), 2)
            self._button(tr(lang, f"撤銷 {kind}", f"Revoke {kind}"), self._revoke(invite), 3, discord.ButtonStyle.danger)

    def _button(self, label: str, callback: Any, row: int,
                style: discord.ButtonStyle = discord.ButtonStyle.secondary) -> None:
        button: discord.ui.Button[Any] = discord.ui.Button(label=label, style=style, row=row)
        button.callback = callback  # type: ignore[method-assign]
        self.add_item(button)

    async def _enter(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(self.redeem(
            self.db, self.cooldowns, self.user_id, lang_override=self.lang, setup=self.setup))

    def _copy(self, invite: Invitation) -> Any:
        async def copy(interaction: discord.Interaction) -> None:
            current = invitations(self.db, self.user_id).get(invite.code.split("-")[0])
            if not current or current.code != invite.code:
                await interaction.response.send_message(_problem(self.lang), ephemeral=True)
                return
            await interaction.response.send_message(current.text, ephemeral=True)
        return copy

    def description(self) -> str:
        lang = self.lang
        text = tr(lang, "🌍 **跨服邀請**\n貼上完整邀請即可預覽。六位短碼只在原機器人有效。請私下轉交邀請。",
                  "🌍 **Network**\nPaste a full invitation to preview it. Six-character codes stay local. Share invites privately.")
        if not self.config.can_publish:
            text += tr(lang, "\n這台機器人只接收邀請。", "\nThis bot accepts invitations only.")
        for item in self.existing.values():
            text += "\n\n" + item.text
            if item.expires:
                text += f"\n<t:{item.expires}:R>"
        if any(item.registered for item in self.existing.values()):
            text += tr(lang, "\n\n共用中轉站時也可只貼 @ 前面的代碼。", "\n\nOn the same hub you can also paste just the code before @.")
        return text

    def _create(self, kind: str, *, mirror: bool = False) -> Any:
        lang, config = self.lang, self.config

        async def preview(interaction: discord.Interaction) -> None:
            await interaction.response.defer()
            try:
                pack, _ = await asyncio.to_thread(make_pack, self.db, self.user_id, kind)
                digest = fingerprint(pack)
            except ValueError:
                await interaction.edit_original_response(content=tr(
                    lang, "無法建立分享。請先核對課表，或更新校曆後再試。",
                    "Unable to prepare a share. Check the timetable or refresh the calendar first."))
                return
            text = tr(lang, f"確認把附件發佈到 <{config.primary}>？任何持碼人都可讀取。請先檢查老師、課室和活動名稱。",
                      f"Publish the attached data to <{config.primary}>? Anyone with the code can read it. Check teacher, room and event names first.")
            if kind == "CLS":
                text += tr(lang, "\n班別已發佈的課表、校曆與全班校準將持續同步，直至撤銷。",
                           "\nPublished lessons, calendar and class calibration will keep syncing until revoked.")
            else:
                text += tr(lang, "\n這份副本有效七天。", "\nThis snapshot expires in seven days.")
            if config.mode == "hybrid":
                if mirror:
                    text += tr(lang, f"\n⚠️ 同意在 <{config.hub}> 持續備存班別副本。", f"\n⚠️ Also keep an updated class copy at <{config.hub}>.")
                else:
                    text += tr(lang, f"\n<{config.hub}> 登記代碼和來源，營運者也能憑碼讀取。",
                               f"\n<{config.hub}> records the code and source. Its operator can redeem the code.")

            async def confirm(click: discord.Interaction) -> None:
                try:
                    invite = await asyncio.to_thread(publish, self.db, config, self.user_id, kind, digest, mirror=mirror)
                except ValueError as error:
                    message = _offline(lang) if isinstance(error, Unavailable) else tr(
                        lang, "發佈失敗。請重新打開跨服邀請，核對最新內容與節點設定。",
                        "Publication failed. Reopen Network and check the content and node settings.")
                else:
                    message = tr(lang, "✅ 已發佈。複製上方邀請私下交給同學。", "✅ Published. Send the invitation above privately.")
                    if invite.registered:
                        message += tr(lang, "\n\n共用中轉站時可只貼 @ 前面的代碼。", "\n\nOn the same hub the code before @ also works.")
                    elif config.mode == "hybrid":
                        message += tr(lang, "\n\n中轉站登記待重試，請使用完整邀請。", "\n\nHub registration pending. Use the full invite.")
                    await click.edit_original_response(content=invite.text, attachments=[],
                        embed=discord.Embed(description=message), view=NetworkMenu(self, config, lang, self.redeem))
                    return
                await _home(self, click, lang, message)

            view = _ActionConfirmation(self, tr(lang, "確認發佈", "Publish"), confirm, deferred=True, lang=lang)
            file = discord.File(io.BytesIO(encode(pack)), filename=f"HKTT-{kind}.json")
            await interaction.edit_original_response(content=text, attachments=[file], view=view, embed=None)
        return preview

    def _revoke(self, invite: Invitation) -> Any:
        lang = self.lang

        async def preview(interaction: discord.Interaction) -> None:
            async def confirm(click: discord.Interaction) -> None:
                try:
                    done = await asyncio.to_thread(revoke, self.db, self.config, self.user_id, invite.code)
                    message = (tr(lang, "已撤銷跨服邀請。", "Network invitation revoked.") if done else tr(
                        lang, "撤銷已排隊，節點恢復後會重試。期間代碼可能仍有效。",
                        "Withdrawal queued. The code may still work until the node responds."))
                except ValueError:
                    message = _problem(lang)
                await _home(self, click, lang, message)

            await interaction.response.edit_message(
                content=tr(lang, f"撤銷 {invite.code}？跨服同步將停止，同學保留已有的副本。",
                           f"Revoke {invite.code}? Network sync will stop. Existing copies stay with their recipients."),
                view=_ActionConfirmation(self, tr(lang, "確認撤銷", "Revoke"), confirm, deferred=True, lang=lang))
        return preview
