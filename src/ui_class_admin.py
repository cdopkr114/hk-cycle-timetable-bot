#!/usr/bin/env python3
"""
ui_class_admin.py
Discord delivery adapter for the B2C2B /class management console:
- Manager: publish v1 / push vN+1 updates, broadcast class-wide typhoon calibration,
  rotate CLS-XXXXXX join code, export/import zero-PII b2c2b_class_pack_v1 bundles,
  view anonymous aggregate metrics, or safely disband without deleting members' data.
- Member: inspect synced version & latest change note, force refresh sync, or leave cleanly.
- New / unbound: publish own setup as a managed class, join by CLS-XXXXXX code, or import pack.
"""

from __future__ import annotations

import asyncio
import io
import re
from typing import Any

import discord

from panel_routes import Panel, mark_panel

from class_sync_service import (
    export_class_pack_json,
    get_class_deployment_metrics,
    import_class_pack_json,
    join_managed_class,
    leave_managed_class_keep_personal,
    publish_current_calibration,
    publish_current_draft,
    strip_personal_template_fields,
    sync_member_to_class,
)
from calendar_rules import format_date_spans
from db import CooldownManager, TimetableDB
from i18n import normalize_lang, tr
from domain_errors import localized_error as _localize_sync_error
from calendar_rules import calibration_cycle_length
from calibration import parse_calibration
from schedule_clock import get_local_now
from ui_embeds import build_class_admin_embed, build_class_publish_preview
from ui_setup import DEFAULT_SETUP, ElectivePickerView, SetupDependencies, ShareCodeRedeemModal
from _ui_network import add_network_button, try_invitation, sync_remote_member
from network_publish import invitations
from profile_guard import calendar_revision
from ui_setup_common import _OwnerScopedSubMenu
from ui_setup_common import (
    _OneShotConfirmation,
    _ActionConfirmation,
    _finish_deferred_response,
    preview_class_invite,
    class_calendar_hint,
    safe_label,
    build_bot_share_links,
    resolve_interaction_client_id,
    _OwnerScopedModal,
    _ProfileChangeModal,
    StaleProfileError,
    current_profile,
    decode_json_attachment,
    read_attachment,
    timetable_revision,
    _user_lang,
    clamp_content,
    edit_or_send_modal_response,
    handle_ui_error,
    is_bot_dm,
)

MAX_CLASS_PACK_BYTES = 512 * 1024

def _check_class_cooldown(
    cooldowns: CooldownManager | None,
    user_id: str,
    action: str,
    seconds: float,
    lang: str,
) -> str | None:
    if cooldowns is None:
        return None
    wait_s = cooldowns.check_and_touch(user_id, action, seconds)
    if wait_s > 0:
        return tr(
            lang,
            f"⏳ 操作太快啦，請等 `{wait_s:.0f}` 秒再試！",
            f"⏳ Please wait `{wait_s:.0f}s` before trying again!",
        )
    return None


def resolve_class_console_state(
    db: TimetableDB,
    user_id: str | int,
) -> tuple[str, dict[str, Any] | None]:
    """Return (role, aggregate_metrics) where role is 'manager', 'member', or 'none'."""
    uid = str(user_id)
    managed_list = db.list_managed_classes_by_manager(uid)
    if managed_list:
        metrics = get_class_deployment_metrics(db, managed_list[0]["class_id"])
        return "manager", metrics
    user = db.get_user(uid)
    if user and user.get("managed_class_id"):
        metrics = get_class_deployment_metrics(db, str(user["managed_class_id"]))
        if metrics is not None:
            metrics["personal_calibration"] = bool(user.get("calibration") and user.get("calibration_source") != "class")
            metrics["opted_out"] = user.get("calibration_source") == "personal_cleared"
            return "member", metrics
    return "none", None


class ConfirmPublishClassView(_OneShotConfirmation):
    """Create the reviewed timetable once, without asking for an update note."""

    def __init__(self, owner: ClassAdminDashboardView, revision: bytes, lang: str) -> None:
        super().__init__(owner.db, owner.cooldowns, owner.user_id)
        self.setup = owner.setup
        self._draft = revision
        self.lang = lang
        self.confirm_btn.label = tr(lang, "確認發布", "Publish")
        self.cancel_btn.label = tr(lang, "取消", "Cancel")

    async def _finish(self, interaction: discord.Interaction, message: str) -> None:
        lang = _user_lang(self.db, self.user_id, fallback_lang=self.lang)
        role, metrics = resolve_class_console_state(self.db, self.user_id)
        await _finish_deferred_response(
            interaction,
            content=message,
            embed=build_class_admin_embed(metrics, role=role, lang=lang),
            view=ClassAdminDashboardView(self.db, self.cooldowns, self.user_id, lang_override=lang, setup=self.setup),
        )

    @discord.ui.button(style=discord.ButtonStyle.secondary)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._claim(interaction):
            return
        await interaction.response.defer()
        await self._finish(interaction, tr(self.lang, "已取消發布。", "Publication cancelled."))

    @discord.ui.button(style=discord.ButtonStyle.success)
    async def confirm_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._claim(interaction):
            return
        await interaction.response.defer()
        lang = _user_lang(self.db, self.user_id, fallback_lang=self.lang)
        wait = _check_class_cooldown(self.cooldowns, self.user_id, "class_publish", 8.0, lang)
        if wait:
            await self._finish(interaction, wait)
            return
        try:
            result = await asyncio.to_thread(
                publish_current_draft, self.db, self.user_id, None, self._draft, "",
            )
        except (ValueError, PermissionError) as err:
            await self._finish(interaction, f"⚠️ {_localize_sync_error(err, lang)}")
            return
        code = result["class"]["join_code"]
        await self._finish(interaction, tr(
            lang,
            f"🎉 **班別已發布！** 加入碼 `{code}`。點「📨 複製邀請」轉發給同學。",
            f"🎉 **Class published!** Join code `{code}`. Tap 📨 Invite to share it with classmates.",
        ))

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await handle_ui_error(self.db, interaction, error, source="ConfirmPublishClassView")


class ClassPublishNoteModal(_OwnerScopedModal):
    """Add an optional note to an existing class update."""

    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager,
        user_id: str,
        *,
        class_id: str,
        lang_override: str | None = None,
    ) -> None:
        lang = _user_lang(db, user_id, fallback_lang=lang_override)
        if not class_id:
            raise StaleProfileError()
        title = tr(lang, "📢 推送班別課表更新給全班", "📢 Push Class Timetable Update")
        super().__init__(title=title[:45])
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.class_id = class_id
        self.lang = lang

        self.setup = DEFAULT_SETUP
        user = self.db.get_user(self.user_id) or {}
        self._draft = timetable_revision(user)
        cls = self.db.get_managed_class(class_id) or {}
        self._version = cls.get("version")
        src = user.get("class_name") or (user.get("raw_class_template") or {}).get("class_name")
        dest = cls.get("class_name")
        self._changed_target = ((src or "") != (dest or "") or
                                (user.get("school_key") or "") != (cls.get("school_key") or ""))
        source = safe_label(src)
        target = safe_label(dest)
        self._route = tr(lang, f"個人課表 {source} → 現有班別 {target}",
                         f"Personal {source} → current class {target}")

        self.note_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            placeholder=tr(
                lang,
                "例如 Day 3 第 4 節改為 MATH（最多 120 字）",
                "e.g. Day 3 P4 changed to MATH (up to 120 characters)",
            ),
            required=False,
            max_length=120,
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "變更說明（選填，同學可見）", "Change note (optional, shown to classmates)"),
                description=self._preview(lang)[:100],
                component=self.note_input,
            )
        )

    def _preview(self, lang: str) -> str:
        students = max(0, self.db.count_managed_class_members(self.class_id) - 1)
        return self._route + tr(lang, f"（{students} 位同學）", f" ({students} students)")

    def _publish(self, note: str) -> dict[str, Any]:
        return publish_current_draft(self.db, self.user_id, self.class_id, self._draft, note,
                                     expected_version=self._version)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id, fallback_lang=self.lang)
        user = self.db.get_user(self.user_id)
        cls = self.db.get_managed_class(self.class_id)
        if (not cls or cls["manager_user_id"] != self.user_id or cls["version"] != self._version
                or self._draft != timetable_revision(user)):
            await interaction.response.send_message(_localize_sync_error(StaleProfileError(), lang), ephemeral=True)
            return
        note = self.note_input.value.strip()
        if self._changed_target:
            school = self.db.get_school(user["school_key"]) if user and user.get("school_key") else None
            before = safe_label(cls.get("school_name"))
            after = safe_label((school or {}).get("name"))
            message = self._preview(lang) + tr(
                lang, f"\n⚠️ 班別或校曆不同，將覆蓋原班課表。校曆 {before} → {after}。原班同學會收到更新。",
                f"\n⚠️ Class or calendar differs. Replace the original class timetable? Calendar {before} → {after}. The original students will receive this update.")
            if not school:
                message += tr(lang, "\n新課表沒有校曆，將無法按日期查課。",
                              "\nNo new calendar. Date lookup will be unavailable.")
            await edit_or_send_modal_response(
                interaction, content=message, embed=None,
                view=_ActionConfirmation(self, tr(lang, "確認覆蓋原班", "Replace timetable"),
                                         lambda click: self._push(click, lang, note)))
            return
        await self._push(interaction, lang, note)

    async def _push(self, interaction: discord.Interaction, lang: str, note: str) -> None:
        cd_msg = _check_class_cooldown(self.cooldowns, self.user_id, "class_publish", 8.0, lang)
        if cd_msg:
            await interaction.response.send_message(cd_msg, ephemeral=True)
            return
        try:
            res = await asyncio.to_thread(self._publish, note)
        except (ValueError, PermissionError) as err:
            await interaction.response.send_message(
                f"⚠️ {_localize_sync_error(err, lang)}",
                ephemeral=True,
            )
            return

        cls = res["class"]
        if res.get("unchanged"):
            await interaction.response.send_message(
                tr(lang, f"與已發布的 v{cls['version']} 相同，沒有推送。",
                   f"Already published as v{cls['version']}. No update sent."), ephemeral=True)
            return
        pres_note = (
            tr(lang, f"（保留 {res['preserved_personal_cal']} 位同學的個人校準覆蓋）", f" ({res['preserved_personal_cal']} personal override(s) preserved)")
            if res["preserved_personal_cal"] > 0
            else ""
        )
        msg = tr(
            lang,
            f"✅ **已推送 `v{cls['version']}` 並即時同步給 `{res['synced_students']}` 位同學！**{pres_note}",
            f"✅ **Pushed `v{cls['version']}` and synced `{res['synced_students']}` student(s)!**{pres_note}",
        )
        role, metrics = resolve_class_console_state(self.db, self.user_id)
        await edit_or_send_modal_response(
            interaction,
            content=clamp_content(msg),
            embed=build_class_admin_embed(metrics, role=role, lang=lang),
            view=ClassAdminDashboardView(self.db, self.cooldowns, self.user_id),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="ClassPublishNoteModal")


class ClassCalibrationModal(_OwnerScopedModal):
    """Broadcast a class-wide typhoon/rainstorm calibration (or leave blank to reset)."""

    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager,
        user_id: str,
        class_id: str,
    ) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(
            title=tr(lang, "🌀 發布全班統一停課校準", "🌀 Broadcast Class Calibration")[:45]
        )
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.class_id = class_id
        self.lang = lang

        cls = db.get_managed_class(class_id)
        self.setup = DEFAULT_SETUP
        self._version = (cls or {}).get("version")
        self._previous = (cls or {}).get("class_calibration") or {}
        school = db.get_school(cls["school_key"]) if (cls and cls.get("school_key")) else None
        self.cal_mode = (school or {}).get("calendar_mode", "offline")
        self.is_odd_even = (self.cal_mode == "odd_even") or bool(((school or {}).get("offline_config") or {}).get("anchor_week"))
        old = self._previous
        anchor = old.get("anchor_week") if self.is_odd_even else old.get("anchor_day")
        effective = old.get("anchor_date") or get_local_now().date().isoformat()
        self.actual_input = discord.ui.TextInput(default=str(anchor or ""), required=False, max_length=12)
        self.anchor_date = discord.ui.TextInput(default=effective, required=False, max_length=10)
        if self.cal_mode != "weekly":
            label = (tr(lang, "實際週次 Week A / B（留空取消基準）", "Week A/B (blank removes anchor)")
                     if self.is_odd_even else tr(lang, "實際 Day X（留空取消基準）", "Day X (blank removes anchor)"))
            self.add_item(discord.ui.Label(text=label, component=self.actual_input))
            self.add_item(discord.ui.Label(text=tr(lang, "生效日期（YYYY-MM-DD）", "Effective Date (YYYY-MM-DD)"),
                                           component=self.anchor_date))

        # In the worst case 366 disjoint dates do not fit a single Discord field.
        dates = sorted(set(old.get("suspended_dates") or []))
        self.current_fields: list[discord.ui.TextInput] = []
        for offset in range(0, len(dates), 320):
            field = discord.ui.TextInput(style=discord.TextStyle.paragraph, required=False, max_length=4000,
                                         default=format_date_spans(dates[offset:offset + 320]))
            self.current_fields.append(field)
            part = f" ({offset // 320 + 1})" if len(dates) > 320 else ""
            self.add_item(discord.ui.Label(
                text=tr(lang, "已設停課日期（刪除需確認）", "Existing dates (confirm removals)") + part,
                component=field))
        self.suspended_input = discord.ui.TextInput(
            placeholder=tr(lang, "例如 2026-09-02 或 2026-09-02..2026-09-04", "2026-09-02 or 2026-09-02..2026-09-04"),
            required=False, max_length=1000, style=discord.TextStyle.paragraph)
        self.add_item(discord.ui.Label(
            text=tr(lang, "新增停課日期（留空不新增）", "Add suspended dates (optional)"),
            component=self.suspended_input))

    def _publish(self, calibration: dict[str, Any] | None) -> dict[str, Any]:
        return publish_current_calibration(self.db, self.user_id, self.class_id, self._version, calibration)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id, fallback_lang=self.lang)
        cls = self.db.get_managed_class(self.class_id)
        if cls is None:
            await interaction.response.send_message(
                tr(lang, "⚠️ 找不到該託管班別。", "⚠️ Managed class not found."),
                ephemeral=True,
            )
            return
        school = self.db.get_school(cls["school_key"]) if cls.get("school_key") else None
        cal_mode = (school or {}).get("calendar_mode", "offline")
        tpl_grid = (cls.get("template") or {}).get("grid") or {}
        cycle_len = calibration_cycle_length(school, tpl_grid, cls.get("template"))

        calibration: dict[str, Any] | None = None
        try:
            raw_susp = ", ".join(field.value.strip() for field in [*self.current_fields, self.suspended_input]
                                 if field.value.strip())
            calibration = parse_calibration(
                mode=cal_mode, cycle_len=cycle_len, has_anchor_week=bool(((school or {}).get("offline_config") or {}).get("anchor_week")),
                actual=self.actual_input.value, anchor=self.anchor_date.value.strip() or get_local_now().date().isoformat(),
                suspended=raw_susp, for_class=True,
            )
        except ValueError as err:
            await interaction.response.send_message(
                tr(lang, f"⚠️ 格式有誤：{_localize_sync_error(err, lang)}", f"⚠️ Invalid format: {_localize_sync_error(err, lang)}"),
                ephemeral=True,
            )
            return

        before = self._previous
        after = calibration or {}
        removed = sorted(set(before.get("suspended_dates") or []) - set(after.get("suspended_dates") or []))
        cleared = bool(before.get("anchor_day") or before.get("anchor_week")) and not after.get("anchor_day")
        if removed or cleared:
            changes = [tr(lang, "⚠️ 請核對即將移除的全班設定", "⚠️ Review class settings to remove")]
            if cleared:
                anchor = ("Week " + str(before["anchor_week"]) if before.get("anchor_week")
                          else "Day " + str(before["anchor_day"]))
                changes.append(f"{before.get('anchor_date')} · {anchor}")
            if removed:
                span = format_date_spans(removed)
                changes.append(tr(lang, f"取消停課（{len(removed)} 天）{span}",
                                   f"Remove {len(removed)} suspended day(s) · {span}"))
            preview = discord.Embed(title=changes[0], color=0xD97706)
            summary = "\n".join(changes[1:])
            preview.description = summary[:4000]
            if len(summary) > 4000:
                preview.add_field(name="…", value=summary[4000:], inline=False)
            await edit_or_send_modal_response(
                interaction, content=None, embed=preview,
                view=_ActionConfirmation(self, tr(lang, "確認移除並發布", "Remove and publish"),
                                         lambda click: self._broadcast(click, calibration, lang)))
            return
        await self._broadcast(interaction, calibration, lang)

    async def _broadcast(self, interaction: discord.Interaction, calibration: dict[str, Any] | None, lang: str) -> None:
        cd_msg = _check_class_cooldown(self.cooldowns, self.user_id, "class_calibrate", 8.0, lang)
        if cd_msg:
            await interaction.response.send_message(cd_msg, ephemeral=True)
            return

        try:
            res = await asyncio.to_thread(self._publish, calibration)
        except (ValueError, PermissionError) as err:
            await interaction.response.send_message(
                f"⚠️ {_localize_sync_error(err, lang)}",
                ephemeral=True,
            )
            return

        updated_cls = res["class"]
        pres_note = (
            tr(lang, f"（保留 {res['preserved_personal_cal']} 位同學的個人校準）", f" ({res['preserved_personal_cal']} personal override(s) preserved)")
            if res["preserved_personal_cal"] > 0
            else ""
        )
        msg = (
            tr(
                lang,
                f"🌀 **已發布全班校準 `v{updated_cls['version']}`，即時同步 `{res['synced_students']}` 位同學！**{pres_note}",
                f"🌀 **Class calibration `v{updated_cls['version']}` broadcast to `{res['synced_students']}` student(s)!**{pres_note}",
            )
            if calibration is not None
            else tr(
                lang,
                f"🔄 **已清除全班校準（`v{updated_cls['version']}`）。**{pres_note}",
                f"🔄 **Cleared class calibration (`v{updated_cls['version']}`).**{pres_note}",
            )
        )
        role, metrics = resolve_class_console_state(self.db, self.user_id)
        await edit_or_send_modal_response(
            interaction,
            content=clamp_content(msg),
            embed=build_class_admin_embed(metrics, role=role, lang=lang),
            view=ClassAdminDashboardView(self.db, self.cooldowns, self.user_id),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="ClassCalibrationModal")


class JoinClassCodeModal(_ProfileChangeModal):
    """Redeem a CLS-XXXXXX join code directly from the /class console."""

    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager,
        user_id: str,
        *,
        lang_override: str | None = None,
    ) -> None:
        lang = _user_lang(db, user_id, fallback_lang=lang_override)
        super().__init__(db=db, user_id=user_id, title=tr(lang, "🔑 輸入班別同步代碼 (CLS-XXXXXX)", "🔑 Join Managed Class")[:45])
        self.cooldowns = cooldowns
        self.lang = lang
        self._lang_override = lang_override
        self.code_input = discord.ui.TextInput(
            placeholder="CLS-7F3K9A",
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=2000,
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "班別加入碼或整段邀請", "Class code or full invitation")[:45],
                component=self.code_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id, fallback_lang=self._lang_override)
        cd_msg = _check_class_cooldown(self.cooldowns, self.user_id, "class_join", 5.0, lang)
        if cd_msg:
            await interaction.response.send_message(cd_msg, ephemeral=True)
            return
        self.setup = DEFAULT_SETUP
        if await try_invitation(self, interaction, lang, self.code_input.value, required="CLS"):
            return
        if await preview_class_invite(self, interaction, lang, self._join_class, class_only=True):
            return
        await self._join_class(interaction, self.code_input.value, None)

    async def _join_class(self, interaction: discord.Interaction, raw_code: str,
                          expected: tuple[str, int] | None) -> None:
        lang = _user_lang(self.db, self.user_id, fallback_lang=self._lang_override)
        try:
            res = await asyncio.to_thread(
                self._apply_if_current,
                join_managed_class,
                raw_code,
                expected_class=expected,
                default_language=lang,
            )
        except ValueError as err:
            await interaction.response.send_message(
                f"⚠️ {_localize_sync_error(err, lang)}",
                ephemeral=True,
            )
            return
        if res is None:
            await interaction.response.send_message(
                tr(lang, "⚠️ 找不到該班別加入碼，或該加入碼已輪換／班別已解散。", "⚠️ Join code not found, rotated, or class disbanded."),
                ephemeral=True,
            )
            return
        cls = res["class"]
        if res["needs_elective_picker"]:
            await edit_or_send_modal_response(
                interaction,
                content=tr(
                    lang,
                    f"🏫 **已加入班別 `{cls['class_id']}`（`v{cls['version']}`）！**\n👇 請點選你的個人選修科（日後管理者更新課表會自動保留你的選擇）：",
                    f"🏫 **Joined managed class `{cls['class_id']}` (`v{cls['version']}`)!**\n👇 Pick your own electives (preserved automatically across future updates):",
                ) + class_calendar_hint(res["user"], lang),
                embed=None,
                view=ElectivePickerView(
                    self.db,
                    self.user_id,
                    res["template"],
                    self.cooldowns,
                    source_user=res["user"],
                ),
            )
            return
        role, metrics = resolve_class_console_state(self.db, self.user_id)
        await edit_or_send_modal_response(
            interaction,
            content=tr(
                lang,
                f"🏫 **已加入班別 `{cls['class_id']}`（`v{cls['version']}`）！** 課表會自動同步。",
                f"🏫 **Joined managed class `{cls['class_id']}` (`v{cls['version']}`)!** Updates sync automatically.",
            ) + class_calendar_hint(res["user"], lang),
            embed=build_class_admin_embed(metrics, role=role, lang=lang),
            view=ClassAdminDashboardView(self.db, self.cooldowns, self.user_id, lang_override=lang),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="JoinClassCodeModal")


class ImportClassPackModal(_ProfileChangeModal):
    """Upload a zero-PII b2c2b_class_pack_v1 .json file to deploy a managed class immediately."""

    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager,
        user_id: str,
        *,
        lang_override: str | None = None,
    ) -> None:
        lang = _user_lang(db, user_id, fallback_lang=lang_override)
        super().__init__(db=db, user_id=user_id, title=tr(lang, "📦 匯入班別部署包 (.json)", "📦 Import Class Pack (.json)")[:45])
        self.cooldowns = cooldowns
        self.lang = lang
        self._lang_override = lang_override
        self.file_upload = discord.ui.FileUpload(min_values=1, max_values=1, required=True)
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "選擇 b2c2b_class_pack_v1 .json 檔案", "Select Class Pack .json (Max 512 KB)")[:45],
                component=self.file_upload,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id, fallback_lang=self._lang_override)
        files = self.file_upload.values
        if not files:
            await interaction.response.send_message(
                tr(lang, "⚠️ 請先選擇 `.json` 部署包檔案。", "⚠️ Please select a `.json` class pack file first."),
                ephemeral=True,
            )
            return
        att = files[0]
        fname = (getattr(att, "filename", "") or "").lower()
        size = int(getattr(att, "size", 0) or 0)
        if not fname.endswith((".json", ".txt")):
            await interaction.response.send_message(
                tr(lang, "⚠️ 僅支援 `.json` 格式的班別部署包。", "⚠️ Only `.json` class pack files are supported."),
                ephemeral=True,
            )
            return
        if size > MAX_CLASS_PACK_BYTES:
            await interaction.response.send_message(
                tr(lang, "⚠️ 部署包檔案超過 `512 KB` 上限。", "⚠️ Class pack file exceeds `512 KB` limit."),
                ephemeral=True,
            )
            return
        cd_msg = _check_class_cooldown(self.cooldowns, self.user_id, "class_import_pack", 15.0, lang)
        if cd_msg:
            await interaction.response.send_message(cd_msg, ephemeral=True)
            return
        await interaction.response.defer()
        raw_bytes = await read_attachment(interaction, att, lang)
        if raw_bytes is None:
            return
        is_ephemeral = not is_bot_dm(interaction)
        if len(raw_bytes) > MAX_CLASS_PACK_BYTES:
            limit_msg = tr(lang, "⚠️ 部署包檔案超過 `512 KB` 上限。", "⚠️ Class pack file exceeds `512 KB` limit.")
            try:
                await interaction.edit_original_response(content=limit_msg)
            except discord.HTTPException:
                await interaction.followup.send(content=limit_msg, ephemeral=is_ephemeral)
            return
        raw_txt = await decode_json_attachment(interaction, raw_bytes, lang)
        if raw_txt is None:
            return
        try:
            res = await asyncio.to_thread(
                import_class_pack_json, self.db, self.user_id, raw_txt,
                expected_revision=self._revision,
                default_language=lang,
            )
        except ValueError as err:
            err_msg = clamp_content(f"⚠️ {_localize_sync_error(err, lang)}")
            try:
                await interaction.edit_original_response(content=err_msg)
            except discord.HTTPException:
                await interaction.followup.send(content=err_msg, ephemeral=is_ephemeral)
            return
        cls = res["class"]
        role, metrics = resolve_class_console_state(self.db, self.user_id)
        ok_msg = tr(
            lang,
            f"🎉 **已從部署包建立託管班別 `{cls['join_code']}`！**",
            f"🎉 **Deployed managed class `{cls['join_code']}` from class pack!**",
        )
        ok_embed = build_class_admin_embed(metrics, role=role, lang=lang)
        ok_view = ClassAdminDashboardView(self.db, self.cooldowns, self.user_id, lang_override=lang)
        try:
            await interaction.edit_original_response(content=ok_msg, embed=ok_embed, view=ok_view)
        except discord.HTTPException:
            await interaction.followup.send(content=ok_msg, embed=ok_embed, view=ok_view, ephemeral=is_ephemeral)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="ImportClassPackModal")


class ConfirmDisbandClassView(_OneShotConfirmation):
    """Two-step confirmation before disbanding a managed class (members keep personal timetables)."""

    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str, class_id: str) -> None:
        super().__init__(db, cooldowns, user_id)
        self.class_id = class_id
        self._revision = self._class_revision(db.get_managed_class(class_id))
        self.confirm_btn.label = tr(self.lang, "⚠️ 確認解散同步（保留同學課表）", "⚠️ Confirm Disband (Keep Data)")
        self.cancel_btn.label = tr(self.lang, "取消", "Cancel")

    @staticmethod
    def _class_revision(cls: dict[str, Any] | None) -> tuple[Any, ...]:
        return tuple((cls or {}).get(key) for key in ("version", "join_code", "join_count"))

    @discord.ui.button(label="⚠️ 確認解散同步（保留同學課表）", style=discord.ButtonStyle.danger)
    async def confirm_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._claim(interaction):
            return
        lang = _user_lang(self.db, self.user_id)
        with self.db.transaction():
            current = self.db.get_managed_class(self.class_id)
            stale = current is None or self._class_revision(current) != self._revision
            res = None if stale else self.db.disband_managed_class(self.class_id, self.user_id)
        if stale:
            await interaction.response.send_message(_localize_sync_error(StaleProfileError(), lang), ephemeral=True)
            return
        if res is None:
            await interaction.response.send_message(
                tr(lang, "⚠️ 找不到該班別或無權解散。", "⚠️ Class not found or unauthorized."),
                ephemeral=True,
            )
            return
        role, metrics = resolve_class_console_state(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"🗑️ **已解散班別同步 `{self.class_id}`**（已安全解除 `{res['detached_members']}` 位成員連結；所有同學的個人課表皆完整保留）。",
                f"🗑️ **Disbanded `{self.class_id}`** (safely detached `{res['detached_members']}` member(s); all personal timetables preserved).",
            ),
            embed=build_class_admin_embed(metrics, role=role, lang=lang),
            view=ClassAdminDashboardView(self.db, self.cooldowns, self.user_id),
        )

    @discord.ui.button(label="取消", style=discord.ButtonStyle.secondary)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._claim(interaction):
            return
        lang = _user_lang(self.db, self.user_id)
        role, metrics = resolve_class_console_state(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(lang, "已取消解散班別。", "Disband cancelled."),
            embed=build_class_admin_embed(metrics, role=role, lang=lang),
            view=ClassAdminDashboardView(self.db, self.cooldowns, self.user_id),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await handle_ui_error(self.db, interaction, error, source="ConfirmDisbandClassView")


class ClassAdminDashboardView(_OwnerScopedSubMenu):
    """Role-aware B2C2B /class console view for managers, synced students, and unbound users."""

    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager | None,
        user_id: str,
        *,
        lang_override: str | None = None,
        setup: SetupDependencies | None = None,
    ) -> None:
        self.setup = setup if setup is not None else DEFAULT_SETUP
        super().__init__(db, cooldowns, user_id)
        lang = _user_lang(db, self.user_id, fallback_lang=lang_override)
        self.lang = lang
        role, metrics = resolve_class_console_state(db, self.user_id)
        self.role = role
        self.class_id = metrics["class_id"] if metrics else ""

        self._member_revision = timetable_revision(db.get_user(self.user_id)) if role == "member" else None
        self._join_code = metrics["join_code"] if role == "manager" and metrics else None

        if role == "manager" and metrics is not None:
            push_btn = discord.ui.Button(label=tr(lang, "📢 推送課表更新", "📢 Push Update"), style=discord.ButtonStyle.success, row=0)
            push_btn.callback = self._on_push_update  # type: ignore[method-assign]
            self.add_item(push_btn)

            cal_btn = discord.ui.Button(label=tr(lang, "🌀 全班停課校準", "🌀 Class Calibrate"), style=discord.ButtonStyle.primary, row=0)
            cal_btn.callback = self._on_class_calibrate  # type: ignore[method-assign]
            self.add_item(cal_btn)

            code_btn = discord.ui.Button(label=tr(lang, "🔑 複製加入碼", "🔑 Copy Code"), style=discord.ButtonStyle.primary, row=0)
            code_btn.callback = self._on_copy_code  # type: ignore[method-assign]
            self.add_item(code_btn)

            invite = discord.ui.Button(label=tr(lang, "📨 複製邀請", "📨 Invite"), style=discord.ButtonStyle.success, row=2)
            invite.callback = self._on_copy_invite  # type: ignore[method-assign]
            self.add_item(invite)

            rotate_btn = discord.ui.Button(label=tr(lang, "🔄 輪換加入碼", "🔄 Rotate Code"), style=discord.ButtonStyle.secondary, row=1)
            rotate_btn.callback = self._on_rotate_code  # type: ignore[method-assign]
            self.add_item(rotate_btn)

            export_btn = discord.ui.Button(label=tr(lang, "📦 匯出部署包", "📦 Export Pack"), style=discord.ButtonStyle.secondary, row=1)
            export_btn.callback = self._on_export_pack  # type: ignore[method-assign]
            self.add_item(export_btn)

            disband_btn = discord.ui.Button(label=tr(lang, "🗑️ 解散班別", "🗑️ Disband"), style=discord.ButtonStyle.danger, row=1)
            disband_btn.callback = self._on_disband  # type: ignore[method-assign]
            self.add_item(disband_btn)
        elif role == "member" and metrics is not None:
            sync_btn = discord.ui.Button(label=tr(lang, "🔄 立即重新同步", "🔄 Sync Now"), style=discord.ButtonStyle.primary, row=0)
            sync_btn.callback = self._on_member_sync  # type: ignore[method-assign]
            self.add_item(sync_btn)

            leave_btn = discord.ui.Button(label=tr(lang, "🚪 退出同步（保留課表）", "🚪 Leave (Keep Data)"), style=discord.ButtonStyle.secondary, row=0)
            leave_btn.callback = self._on_member_leave  # type: ignore[method-assign]
            self.add_item(leave_btn)
        else:
            pub_btn = discord.ui.Button(label=tr(lang, "🚀 發布託管班別", "🚀 Publish Class"), style=discord.ButtonStyle.success, row=0)
            pub_btn.callback = self._on_create_class  # type: ignore[method-assign]
            self.add_item(pub_btn)

            join_btn = discord.ui.Button(label=tr(lang, "🔑 加入班別同步", "🔑 Join Class"), style=discord.ButtonStyle.primary, row=0)
            join_btn.callback = self._on_join_class  # type: ignore[method-assign]
            self.add_item(join_btn)

            imp_btn = discord.ui.Button(label=tr(lang, "📦 匯入部署包", "📦 Import Pack"), style=discord.ButtonStyle.secondary, row=0)
            imp_btn.callback = self._on_import_pack  # type: ignore[method-assign]
            self.add_item(imp_btn)

        home_btn = discord.ui.Button(label=tr(lang, "🏠 返回 /setup", "🏠 Back to /setup"), style=discord.ButtonStyle.secondary, row=2)
        home_btn.callback = self._on_home  # type: ignore[method-assign]
        self.add_item(home_btn)
        add_network_button(self, lang, ShareCodeRedeemModal)
        mark_panel(self, Panel.CLASS)

    async def _on_create_class(self, interaction: discord.Interaction) -> None:
        user = self.db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language") or self.lang)
        if (user or {}).get("managed_class_id") or self.db.list_managed_classes_by_manager(self.user_id):
            await interaction.response.send_message(_localize_sync_error(StaleProfileError(), lang), ephemeral=True)
            return
        try:
            template = strip_personal_template_fields(user or {})
        except ValueError:
            await interaction.response.send_message(
                tr(lang, "請先用 `/setup` 匯入課表，再回來發布班別。",
                   "Import a timetable in `/setup` before publishing a class."),
                ephemeral=True,
            )
            return
        school_key = (user or {}).get("school_key")
        school = self.db.get_school(school_key) if school_key else None
        await interaction.response.edit_message(
            content=None,
            embed=build_class_publish_preview(template.get("class_name"), school, lang=lang),
            view=ConfirmPublishClassView(self, timetable_revision(user), lang),
        )

    async def _on_push_update(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            ClassPublishNoteModal(self.db, self.cooldowns, self.user_id, class_id=self.class_id, lang_override=self.lang)
        )

    async def _on_class_calibrate(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(ClassCalibrationModal(self.db, self.cooldowns, self.user_id, self.class_id))

    async def _on_copy_code(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        cls = self.db.get_managed_class(self.class_id)
        if cls is None or cls["manager_user_id"] != self.user_id:
            await interaction.response.send_message(tr(lang, "⚠️ 找不到該班別。", "⚠️ Class not found."), ephemeral=True)
            return
        await interaction.response.send_message(
            content=cls["join_code"],
            embed=discord.Embed(
                title=tr(lang, f"🔑 班別同步加入碼：{cls['join_code']}", f"🔑 Class Join Code: {cls['join_code']}"),
                description=tr(
                    lang,
                    "**長按上方純文字代碼即可複製傳給同學**！\n同學在 `/setup` → `🔗 輸分享碼` 或 `/class` → `🔑 加入班別同步` 輸入即可自動同步（保留個人選修科）。",
                    "**Long-press the code above to copy for classmates!**\nThey can paste it in `/setup` → `🔗 Share Code` or `/class` → `🔑 Join Class`.",
                ),
                color=0x22C55E,
            ),
            ephemeral=(not is_bot_dm(interaction)),
        )

    async def _on_copy_invite(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        cls = self.db.get_managed_class(self.class_id)
        if not cls or cls["manager_user_id"] != self.user_id:
            await interaction.response.send_message(_localize_sync_error(StaleProfileError(), lang), ephemeral=True)
            return
        url = build_bot_share_links(resolve_interaction_client_id(interaction))["user_install_url"]
        install = f"{url}\n" if url and len(url) <= 1500 else ""
        steps = tr(lang, "安裝後用 /class → 加入班別同步，貼上整段邀請，核對班別後確認。課表會持續同步。",
                   "Use /class → Join Class. Paste this invitation, check the class and confirm to receive ongoing updates.")
        await interaction.response.send_message(
            content=f"📅 HKTT CLASS\n{install}{steps}\n{cls['join_code']}",
            ephemeral=not is_bot_dm(interaction),
        )

    async def _on_rotate_code(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        cls = self.db.get_managed_class(self.class_id)
        if not cls or cls["manager_user_id"] != self.user_id or cls["join_code"] != self._join_code:
            await interaction.response.send_message(_localize_sync_error(StaleProfileError(), lang), ephemeral=True)
            return
        network = invitations(self.db, self.user_id).get("CLS")
        notice = tr(lang, "輪換後，舊碼立即失效。本機同學繼續同步。",
                    "The old code stops working immediately. Local members stay synced.")
        if network:
            notice += tr(lang, "\n⚠️ 跨服碼將排隊撤銷。跨服同學保留課表，但需用新邀請重新加入。",
                        "\n⚠️ The network code will be queued for withdrawal. Remote members keep their timetables and need a new invite to rejoin.")
        await interaction.response.edit_message(
            content=notice, embed=None, view=_ActionConfirmation(self, tr(lang, "確認輪換", "Rotate code"),
                lambda click: self._rotate_confirmed(click, network.code if network else "")),
        )

    async def _rotate_confirmed(self, interaction: discord.Interaction, network_code: str = "") -> None:
        lang = _user_lang(self.db, self.user_id)
        cd_msg = _check_class_cooldown(self.cooldowns, self.user_id, "class_rotate", 5.0, lang)
        if cd_msg:
            await interaction.response.send_message(cd_msg, ephemeral=True)
            return
        with self.db.transaction():
            cls = self.db.get_managed_class(self.class_id)
            updated = None
            active = invitations(self.db, self.user_id).get("CLS")
            if cls and self._join_code == cls["join_code"] and network_code == (active.code if active else ""):
                updated = self.db.rotate_managed_class_join_code(self.class_id, self.user_id)
        if updated is None:
            await interaction.response.send_message(_localize_sync_error(StaleProfileError(), lang), ephemeral=True)
            return
        role, metrics = resolve_class_console_state(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"🔄 **加入碼已輪換為 `{updated['join_code']}`**。舊碼已失效，本機同學繼續同步。",
                f"🔄 **Join code rotated to `{updated['join_code']}`**. Local members stay synced.",
            ) + (tr(lang, "\n跨服碼已排隊撤銷，請重新發出跨服邀請。",
                    "\nNetwork withdrawal queued. Issue a new network invitation.") if network_code else ""),
            embed=build_class_admin_embed(metrics, role=role, lang=lang),
            view=ClassAdminDashboardView(self.db, self.cooldowns, self.user_id),
        )

    async def _on_export_pack(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        cd_msg = _check_class_cooldown(self.cooldowns, self.user_id, "class_export", 5.0, lang)
        if cd_msg:
            await interaction.response.send_message(cd_msg, ephemeral=True)
            return
        try:
            raw_json = await asyncio.to_thread(export_class_pack_json, self.db, self.class_id, self.user_id)
        except (ValueError, PermissionError) as err:
            await interaction.response.send_message(
                f"⚠️ {_localize_sync_error(err, lang)}",
                ephemeral=True,
            )
            return
        cls = self.db.get_managed_class(self.class_id)
        safe_cls = re.sub(r"[^A-Za-z0-9_-]+", "_", str((cls or {}).get("class_name") or "class"))[:20] or "class"
        buf = io.BytesIO(raw_json.encode("utf-8"))
        await interaction.response.send_message(
            content=tr(
                lang,
                "📦 **已匯出零個人資料班別部署包**（`b2c2b_class_pack_v1`），可直接交給其他自建實例或學校伺服器匯入重用！",
                "📦 **Exported zero-PII class deployment pack** (`b2c2b_class_pack_v1`) ready for self-hosted school instances!",
            ),
            file=discord.File(buf, filename=f"class_pack_{safe_cls}.json"),
            ephemeral=(not is_bot_dm(interaction)),
        )

    async def _on_disband(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"⚠️ **確定要解散託管班別 `{self.class_id}` 嗎？**\n所有已加入的同學都會安全轉為個人課表，不會遺失任何資料。",
                f"⚠️ **Disband managed class `{self.class_id}`?**\nAll synced students safely keep their personal timetables.",
            ),
            embed=None,
            view=ConfirmDisbandClassView(self.db, self.cooldowns, self.user_id, self.class_id),
        )

    def _sync_current_member(self, confirmed_version: int | None = None,
                             calendar_at_preview: bytes | None = None) -> dict[str, Any] | None:
        if self._member_revision is None:
            return None
        try:
            with current_profile(self.db, self.user_id, self._member_revision):
                cls = self.db.get_managed_class(self.class_id)
                if not cls or (confirmed_version is not None and confirmed_version != cls["version"]):
                    return None
                if confirmed_version is not None:
                    user = self.db.get_user(self.user_id)
                    if not user or calendar_revision(self.db, user["school_key"]) != calendar_at_preview:
                        return None
                return sync_member_to_class(
                    self.db, self.user_id, cls, preview_changes=confirmed_version is None,
                    reset_personal=confirmed_version is not None,
                )
        except StaleProfileError:
            return None

    async def _on_member_sync(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        cd_msg = _check_class_cooldown(self.cooldowns, self.user_id, "class_member_sync", 5.0, lang)
        if cd_msg:
            await interaction.response.send_message(cd_msg, ephemeral=True)
            return
        if not await sync_remote_member(self, interaction, lang):
            await self._refresh_member(interaction, lang)

    async def _refresh_member(self, interaction: discord.Interaction, lang: str,
                              confirmed_version: int | None = None, calendar_at_preview: bytes | None = None) -> None:
        result = await asyncio.to_thread(self._sync_current_member, confirmed_version, calendar_at_preview)
        if result and (result.get("conflicts") or result.get("settings")):
            changes = result["conflicts"]
            labels = {"school_key": tr(lang, "個人校曆", "Personal calendar"),
                      "bell_schedule": tr(lang, "自訂鐘點", "Custom bell times")}
            affected = [labels[key] for key in result["settings"]] + changes[:30]
            details = ", ".join(affected) + (" …" if len(changes) > 30 else "")
            await interaction.response.edit_message(
                content=tr(lang, f"⚠️ 重新同步會用班別資料覆蓋以下個人修改。\n{details}",
                           f"⚠️ Sync will replace the following personal settings and edits.\n{details}"),
                embed=None, view=_ActionConfirmation(
                    self, tr(lang, "確認重新同步", "Confirm resync"),
                    lambda click: self._refresh_member(click, lang, result["version"], result["calendar_revision"])))
            return
        if result is None:
            await interaction.response.send_message(_localize_sync_error(StaleProfileError(), lang), ephemeral=True)
            return
        version = result["user"]["synced_class_version"]
        role, metrics = resolve_class_console_state(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"✅ **已同步至最新版本 `v{version}`**（個人選修與提醒已完整保留）。",
                f"✅ **Synced to latest version `v{version}`** (personal electives & reminders preserved).",
            ),
            embed=build_class_admin_embed(metrics, role=role, lang=lang),
            view=ClassAdminDashboardView(self.db, self.cooldowns, self.user_id),
        )

    async def _on_member_leave(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        left = False
        if self._member_revision is not None:
            try:
                with current_profile(self.db, self.user_id, self._member_revision):
                    left = leave_managed_class_keep_personal(self.db, self.user_id, expected_class_id=self.class_id)
            except StaleProfileError:
                await interaction.response.send_message(_localize_sync_error(StaleProfileError(), lang), ephemeral=True)
                return
        if not left:
            await interaction.response.send_message(
                tr(lang, "⚠️ 班別已變更或你是管理者，請重新開啟 `/class`。", "⚠️ Membership changed or you manage this class. Please reopen `/class`."),
                ephemeral=True,
            )
            return
        role, metrics = resolve_class_console_state(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                "🚪 **已退出班別自動同步**，你目前的個人課表與校曆設定已完整保留！",
                "🚪 **Left class sync** — your current personal timetable and calendar remain intact!",
            ),
            embed=build_class_admin_embed(metrics, role=role, lang=lang),
            view=ClassAdminDashboardView(self.db, self.cooldowns, self.user_id),
        )

    async def _on_join_class(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            JoinClassCodeModal(self.db, self.cooldowns, self.user_id, lang_override=self.lang)
        )

    async def _on_import_pack(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            ImportClassPackModal(self.db, self.cooldowns, self.user_id, lang_override=self.lang)
        )

    async def _on_home(self, interaction: discord.Interaction) -> None:
        await self._go_home(interaction)
