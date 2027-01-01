"""Timetable imports, file uploads, share codes and elective selection."""

from __future__ import annotations

import asyncio
import re
import threading
from typing import Any

import discord

from class_sync_service import shared_template
from _ui_network import try_invitation
from db import CooldownManager, TimetableDB
from i18n import to_zh_hans, tr
from timetable_parser import (
    MAX_PDF_BYTES,
    build_elective_option_entries,
    match_elective_choices,
    parse_ai_json_timetable,
)
from timetable_service import apply_template_to_user, elective_revision, save_electives
from ui_setup_common import (
    apply_or_confirm_exit,
    preview_class_invite,
    safe_label,
    class_calendar_hint,
    _ActionConfirmation,
    _SetupNavigation,
    _finish_deferred_response,
    _ProfileChangeModal,
    StaleProfileError,
    decode_json_attachment,
    read_attachment,
    _dashboard_for_user,
    _user_lang,
    clamp_content,
    edit_or_send_modal_response,
    handle_ui_error,
    reject_stale_edit,
)


MAX_JSON_BYTES = 512 * 1024  # 512 KB


# ==================== Elective Picker ====================


class _ElectiveGroupSelect(discord.ui.Select):
    def __init__(
        self,
        group_name: str,
        entries: list[dict[str, str]],
        parent_view: "ElectivePickerView",
        *,
        default_option_id: str | None = None,
    ) -> None:
        self.group_name = group_name
        self.parent_view = parent_view
        lang = parent_view.lang
        chosen_default = default_option_id
        select_options: list[discord.SelectOption] = []
        seen_vals: set[str] = set()
        for entry in entries:
            val_id = str(entry["option_id"])[:100]
            if not val_id or val_id in seen_vals:
                continue
            seen_vals.add(val_id)
            desc_parts = [p for p in (entry.get("teacher"), entry.get("room")) if p]
            select_options.append(
                discord.SelectOption(
                    label=str(entry["label"])[:100],
                    value=val_id,
                    description=(
                        " · ".join(desc_parts)
                        if desc_parts
                        else tr(lang, "點擊選擇此科目", "Tap to select this subject")
                    )[:100],
                    default=(entry["option_id"] == chosen_default),
                )
            )
        super().__init__(
            placeholder=tr(lang, f"選擇 {group_name} 科目...", f"Select {group_name} subject...")[:150],
            min_values=1,
            max_values=1,
            options=select_options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if str(interaction.user.id) != self.parent_view.user_id:
            await interaction.response.send_message(
                tr(self.parent_view.lang, "只有本人可以選擇個人選修哦。", "Only the owner can choose electives."),
                ephemeral=True,
            )
            return
        self.parent_view.selected[self.group_name] = self.values[0]
        picker = self.parent_view
        picker.changed.add(self.group_name)
        if len(picker.pages) > 1:
            picker._show_page()
            await interaction.response.edit_message(embed=picker._summary(), view=picker)
        else:
            await interaction.response.defer()


class ElectivePickerView(_SetupNavigation, discord.ui.View):
    def __init__(
        self,
        db: TimetableDB,
        user_id: str,
        template: dict[str, Any],
        cooldowns: CooldownManager | None = None,
        *,
        source_user: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(timeout=1800)
        self.db = db
        self.user_id = str(user_id)
        self.template = template
        self.cooldowns = cooldowns or CooldownManager()
        self.lang = _user_lang(db, self.user_id)
        self.selected: dict[str, str] = {}
        self.confirm_btn.label = tr(self.lang, "✅ 確認選修並生成個人課表", "✅ Confirm Electives & Save")
        self.back_btn.label = tr(self.lang, "⬅️ 返回設定主頁", "⬅️ Back to Home")
        user_rec = source_user if source_user is not None else db.get_user(self.user_id)
        self._source = self._profile_state(user_rec)
        groups = template.get("elective_groups") or {}
        self.selected = match_elective_choices(groups, user_rec or {"raw_class_template": template})
        # A view has five rows. Reserve the last for confirmation and page controls.
        # Build IDs before chunking so option 26 never aliases option 1.
        self.pages: list[list[tuple[str, list[dict[str, str]]]]] = [[]]
        for group_name, opts in groups.items():
            entries = build_elective_option_entries(opts)
            for offset in range(0, len(entries), 25):
                if offset or len(self.pages[-1]) == 4:
                    self.pages.append([])
                self.pages[-1].append((group_name, entries[offset:offset + 25]))
        self.changed: set[str] = set()
        self.page = 0
        if len(self.pages) == 1:
            self.remove_item(self.prev_btn)
            self.remove_item(self.next_btn)
        self._show_page()

    def _show_page(self) -> None:
        for item in list(self.children):
            if isinstance(item, _ElectiveGroupSelect):
                self.remove_item(item)
        for group, entries in self.pages[self.page]:
            self.add_item(_ElectiveGroupSelect(group, entries, self, default_option_id=self.selected[group]))
        self.prev_btn.disabled = self.page == 0
        self.next_btn.disabled = self.page == len(self.pages) - 1
        self.next_btn.label = f"{self.page + 1}/{len(self.pages)} ▶"
        if len(self.pages) > 1:
            self.confirm_btn.disabled = not self.next_btn.disabled
            self.confirm_btn.label = (
                tr(self.lang, "請先看下一頁", "Review next page first")
                if self.confirm_btn.disabled else tr(self.lang, "✅ 確認全部選修", "✅ Save all electives")
            )

    def _summary(self) -> discord.Embed:
        title = tr(self.lang, "核對全部選修", "Review all electives")
        unchanged = tr(self.lang, "（沿用）", " (unchanged)")
        lines = [f"{safe_label(group)} · {safe_label(choice)}{'' if group in self.changed else unchanged}"
                 for group, choice in self.selected.items()]
        hint = tr(self.lang, "未改的組別會沿用原選項或預設值，按 ◀ 可返回修改。",
                  "Unchanged groups keep the previous or default choice. Use ◀ to review.")
        return discord.Embed(title=title, description=clamp_content(hint + "\n" + "\n".join(lines), 4000))

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary, row=4)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.page = max(0, self.page - 1)
        self._show_page()
        await interaction.response.edit_message(embed=self._summary(), view=self)

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary, row=4)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.page = min(len(self.pages) - 1, self.page + 1)
        self._show_page()
        await interaction.response.edit_message(embed=self._summary(), view=self)

    _profile_state = staticmethod(elective_revision)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(
                tr(self.lang, "只有本人可以操作選修設定哦。", "Only the owner can edit elective settings."),
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="✅ 確認選修並生成個人課表", style=discord.ButtonStyle.success, row=4)
    async def confirm_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        lang = _user_lang(self.db, self.user_id)
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(
                tr(lang, "只有本人可以確認設定哦。", "Only the owner can confirm this."),
                ephemeral=True,
            )
            return
        if self.page != len(self.pages) - 1:
            await interaction.response.send_message(
                tr(lang, "請按 ▶ 核對餘下選修後再確認。", "Use ▶ to review the remaining electives first."),
                ephemeral=True,
            )
            return
        resolved = save_electives(self.db, self.user_id, self.template, self.selected, self._source)
        if resolved is None:
            await interaction.response.send_message(
                tr(lang, "⚠️ 課表已變更，請重新開啟 `/setup` 選擇選修科。",
                   "⚠️ Your timetable changed. Reopen `/setup` to choose electives."),
                ephemeral=True,
            )
            return
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=clamp_content(
                tr(
                    lang,
                    f"🎉 **個人選修已綁定完成！** 你的選修組合：`{resolved['electives_summary']}`\n現在隨時敲 `/timetable` 就可以查課表啦！",
                    f"🎉 **Electives saved!** Your electives: `{resolved['electives_summary']}`\nRun `/timetable` anytime to view your schedule!",
                )
            ),
            embed=embed,
            view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
        )

    @discord.ui.button(label="⬅️ 返回設定主頁", style=discord.ButtonStyle.secondary, row=4)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        lang = _user_lang(self.db, self.user_id)
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(
                tr(lang, "只有本人可以操作哦。", "Only the owner can use this."),
                ephemeral=True,
            )
            return
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await handle_ui_error(self.db, interaction, error, source="ElectivePickerView")


def _read_share_code(value: str) -> str | None:
    """Accept bare codes or one HKTT invitation, never guess from arbitrary text."""
    text = value.strip()
    lines = text.splitlines()
    codes = re.findall(r"\b(?:HK|CLS)-[A-Z0-9]{6}\b", text.upper(), re.ASCII)
    if len(codes) > 1:
        return None
    if len(lines) <= 1:
        return text
    # Invitations end with a standalone HK code. Never join a managed class
    # from a forwarded message or pick one of several pasted codes.
    code = lines[-1].strip().upper()
    if lines[0].startswith("📅 HKTT ") and code.startswith("HK-") and codes == [code]:
        return code
    return None


class ShareCodeRedeemModal(_ProfileChangeModal):
    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager,
        user_id: str,
        *,
        lang_override: str | None = None,
    ) -> None:
        lang = _user_lang(db, user_id, fallback_lang=lang_override)
        super().__init__(db=db, user_id=user_id, title=tr(lang, "🔗 輸入同班 10 秒分享碼", "🔗 Redeem Classmate Share Code")[:45])
        self.cooldowns = cooldowns
        self.lang = lang

        self.code_input = discord.ui.TextInput(
            placeholder=tr(lang, "例如：HK-7F3K9A 或 CLS-7F3K9A", "e.g. HK-7F3K9A or CLS-7F3K9A"),
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=2000,
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "貼上分享碼、班別加入碼或整段 HKTT 邀請", "Paste a code or the full HKTT invitation"),
                component=self.code_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id, fallback_lang=self.lang)
        if await try_invitation(self, interaction, lang, self.code_input.value):
            return
        if await preview_class_invite(self, interaction, lang, self._join_class):
            return
        raw_code = _read_share_code(self.code_input.value)
        if raw_code is None:
            await interaction.response.send_message(
                tr(lang, "請只貼上一個分享碼、班別加入碼或一段完整的 HKTT 邀請。",
                   "Paste a single code or one complete HKTT invitation."),
                ephemeral=True,
            )
            return
        if raw_code.upper().startswith("CLS-"):
            await self._join_class(interaction, raw_code, None)
            return

        preview = None

        def redeem(db: TimetableDB, uid: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], bool] | None:
            code = db.redeem_share_code(raw_code, require_valid_template=True)
            if code is None:
                return None
            if preview and any(code[k] != preview[k] for k in ("created_at", "school_key", "payload")):
                raise StaleProfileError
            tpl = shared_template(code["payload"].get("template") or {})
            user_rec, picker = apply_template_to_user(
                db, uid, tpl, school_key=code["school_key"] or None, default_language=lang
            )
            return code, tpl, user_rec, picker

        async def apply(interaction: discord.Interaction) -> None:
            try:
                redeemed = self._apply_if_current(redeem)
            except StaleProfileError:
                await reject_stale_edit(interaction, lang)
                return
            except ValueError as err:
                await interaction.response.send_message(
                    tr(lang, f"⚠️ {err}", f"⚠️ Invalid or corrupted share code template."),
                    ephemeral=True,
                )
                return
            if redeemed is None:
                await interaction.response.send_message(
                    tr(
                        lang,
                        "⚠️ 找不到這個分享碼，或該分享碼已過期／已被刪除。",
                        "⚠️ Share code not found, expired, or revoked.",
                    ),
                    ephemeral=True,
                )
                return

            redeemed, template, user_rec, needs_picker = redeemed

            if needs_picker:
                await edit_or_send_modal_response(
                    interaction,
                    content=tr(
                        lang,
                        f"✅ **成功套用分享碼 `{redeemed['code']}`**！\n"
                        "👇 請在下方下拉選單點選**你自己的選修科目**，按確認就 10 秒完工啦：",
                        f"✅ **Share code `{redeemed['code']}` applied!**\n"
                        "👇 Choose **your own electives** below and tap Confirm:",
                    ) + tr(lang, "\n這是一次複製，不會自動更新。", "\nOne-time copy. No automatic updates.")
                    + _calendar_result(user_rec, lang, redeemed.get("school_key")),
                    embed=None,
                    view=self._open(ElectivePickerView, self.db, self.user_id, template, self.cooldowns, source_user=user_rec),
                )
            else:
                embed, _ = _dashboard_for_user(self.db, self.user_id)
                await edit_or_send_modal_response(
                    interaction,
                    content=tr(
                        lang,
                        f"✅ **成功套用分享碼 `{redeemed['code']}`**！",
                        f"✅ **Share code `{redeemed['code']}` applied!**",
                    ) + tr(lang, "\n這是一次複製，不會自動更新。", "\nOne-time copy. No automatic updates.")
                    + _calendar_result(user_rec, lang, redeemed.get("school_key")),
                    embed=embed,
                    view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
                )

        user = self.db.get_user(self.user_id) or {}
        if user.get("cycle_days") or user.get("managed_class_id"):
            try:
                preview = self.db.redeem_share_code(raw_code, require_valid_template=True, preview=True)
            except ValueError:
                preview = None  # The normal path reports invalid templates without consuming the code.
            if preview:
                current = safe_label(user.get("class_name"))
                target = safe_label(preview["payload"]["template"].get("class_name"))
                group = self.db.get_managed_class(user["managed_class_id"]) if user.get("managed_class_id") else None
                leaving = bool(group and str(group["manager_user_id"]) != self.user_id)
                text = tr(lang, f"個人課表 {current} → {target}。只複製一次，不會自動更新。",
                          f"Replace {current} with {target}? One-time copy, no automatic updates.")
                if leaving:
                    text += tr(lang, "\n⚠️ 將退出原班同步，需有效加入碼才能重新加入。",
                               "\n⚠️ You will leave your current class. A valid code is needed to rejoin.")
                if preview["school_key"]:
                    school = self.db.get_school(preview["school_key"])
                    name = safe_label((school or {}).get("name"))
                    text += tr(lang, f"\n套用校曆 {name}", f"\nApply calendar {name}")
                await edit_or_send_modal_response(
                    interaction, content=text, embed=None,
                    view=_ActionConfirmation(self, tr(lang, "確認複製", "Confirm copy"), apply))
                return
        await apply(interaction)

    async def _join_class(self, interaction: discord.Interaction, raw_code: str,
                          expected: tuple[str, int] | None) -> None:
        lang = _user_lang(self.db, self.user_id, fallback_lang=self.lang)
        from class_sync_service import join_managed_class

        try:
            joined = self._apply_if_current(join_managed_class, raw_code, default_language=lang, expected_class=expected)
        except StaleProfileError:
            await reject_stale_edit(interaction, lang)
            return
        except ValueError as err:
            err_s = (
                "You already manage a class. Please disband it in `/class` before joining another."
                if lang == "en"
                else (to_zh_hans(str(err)) if lang == "zh-Hans" else str(err))
            )
            await interaction.response.send_message(f"⚠️ {err_s}", ephemeral=True)
            return
        if joined is None:
            await interaction.response.send_message(
                tr(
                    lang,
                    "⚠️ 找不到這個班別同步代碼，或該代碼已輪換／班別已解散。",
                    "⚠️ Class join code not found, rotated, or class disbanded.",
                ),
                ephemeral=True,
            )
            return
        cls = joined["class"]
        if joined["needs_elective_picker"]:
            await edit_or_send_modal_response(
                interaction,
                content=tr(
                    lang,
                    f"🏫 **已加入班別 `{cls['class_id']}`（`v{cls['version']}`）！**\n"
                    "👇 請點選**你自己的選修科目**，日後班別更新會自動保留你的選擇：",
                    f"🏫 **Joined managed class `{cls['class_id']}` (`v{cls['version']}`)!**\n"
                    "👇 Pick **your own electives** (preserved automatically across future updates):",
                ) + class_calendar_hint(joined["user"], lang),
                embed=None,
                view=self._open(ElectivePickerView,
                    self.db,
                    self.user_id,
                    joined["template"],
                    self.cooldowns,
                    source_user=joined["user"],
                ),
            )
        else:
            embed, _ = _dashboard_for_user(self.db, self.user_id)
            await edit_or_send_modal_response(
                interaction,
                content=tr(
                    lang,
                    f"🏫 **已加入班別 `{cls['class_id']}`（`v{cls['version']}`）！** 日後課表與停課校準會自動同步。",
                    f"🏫 **Joined managed class `{cls['class_id']}` (`v{cls['version']}`)!** Future timetable & calibration updates sync automatically.",
                ) + class_calendar_hint(joined["user"], lang),
                embed=embed,
                view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
            )
        return

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="ShareCodeRedeemModal")


def _calendar_result(user: dict[str, Any], lang: str, shared_key: str | None = None) -> str:
    if not user.get("school_key"):
        return tr(lang, "\n📅 尚未綁定校曆。請到 `/setup` → 校曆設定，或在 `/timetable` 查 `Day 1`。",
                  "\n📅 No calendar yet. Use `/setup` → Calendar or look up `Day 1` in `/timetable`.")
    if user["school_key"] == shared_key:
        return tr(lang, "\n📅 已複製學校校曆。", "\n📅 School calendar copied.")
    return tr(lang, "\n📅 沿用原有校曆。", "\n📅 Kept your existing calendar.")


def _json_clock_notice(parsed: dict[str, Any], lang: str) -> str:
    backup = tr(lang, "\n💾 只還原個人課表。請到 `/setup` 檢查校曆、校準及私訊，班別關係需在 `/class` 另行設定。",
                "\n💾 Personal timetable only. Check calendar, calibration and DMs in `/setup`. Set up class sync separately in `/class`.") if parsed.get("personal_backup") else ""
    # Interactive imports use strict_periods. The only non-fatal notices are
    # incomplete or inconsistent clocks that need a manual check.
    if not parsed.get("warnings"):
        return backup
    return backup + tr(
        lang,
        "\n⚠️ 部分鐘點缺漏或不一致，請核對每節時間及放學時間。",
        "\n⚠️ Some lesson times are missing or inconsistent. Check the bells and dismissal time.",
    )


def _json_error(parsed: dict[str, Any], lang: str) -> str:
    if parsed.get("calendar_file"):
        return tr(lang, str(parsed["error"]),
                  "This is a school calendar. Use `/setup` → Calendar → Cal Lib → Paste Cal JSON.")
    location = parsed.get("error_position")
    if parsed.get("duplicate_period"):
        day, period = parsed["duplicate_period"]
        reason = tr(lang, str(parsed["error"]), f"Day {day}, period {period} appears twice. Check the period numbers.")
    elif location:
        line, column = location
        reason = tr(lang, f"第 {line} 行第 {column} 字附近格式有誤，請檢查引號、括號和逗號。",
                    f"Invalid JSON near line {line}, column {column}. Check quotes, brackets and commas.")
    else:
        reason = tr(lang, str(parsed["error"]), "Check the timetable grid, periods and subjects. Use a timetable JSON file.")
    return tr(lang, f"⚠️ **JSON 匯入失敗**：{reason} 修正後點「📥 貼課表 JSON」或「📄上傳 PDF/JSON」。",
              f"⚠️ **JSON import failed**: {reason} Then use 📥 Paste JSON or 📄 PDF/JSON.")


class PasteAiJsonModal(_ProfileChangeModal):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(db=db, user_id=user_id, title=tr(lang, "📥 貼上 AI 轉換後的課表 JSON", "📥 Paste Timetable JSON")[:45])
        self.cooldowns = cooldowns
        self.lang = lang

        self.json_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            placeholder='{"class_name": "4A", "cycle_length": 6, "grid": {...}}',
            required=True,
            max_length=4000,
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "貼上 JSON（支援直接貼入 ```json 程式碼框）", "Paste JSON (supports ```json code blocks)")[:45],
                component=self.json_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        parsed = parse_ai_json_timetable(self.json_input.value, strict_periods=True)
        if not parsed["ok"]:
            err_msg = _json_error(parsed, lang)
            if len((self.json_input.value or "").strip()) >= 3900:
                err_msg += tr(
                    lang,
                    "\n接近 4000 字上限，內容可能不完整。可改用單行無換行格式，或上傳 .json 檔。",
                    "\nNear the 4000-character limit. The text may be incomplete. Try compact JSON or upload a file.",
                )
            await interaction.response.send_message(
                clamp_content(err_msg),
                ephemeral=True,
            )
            return

        template = parsed["template"]
        async def apply(interaction: discord.Interaction) -> None:
            try:
                user_rec, needs_picker = self._apply_if_current(apply_template_to_user, template)
            except StaleProfileError:
                await reject_stale_edit(interaction, lang)
                return
            if needs_picker:
                await edit_or_send_modal_response(
                    interaction,
                    content=tr(
                        lang,
                        "✅ **JSON 課表格式驗證成功！**\n👇 偵測到選修組別，請點選你的個人選修科目：",
                        "✅ **Timetable JSON validated!**\n👇 Elective groups detected — pick your personal electives below:",
                    ) + _json_clock_notice(parsed, lang) + _calendar_result(user_rec, lang),
                    embed=None,
                    view=self._open(ElectivePickerView, self.db, self.user_id, template, self.cooldowns, source_user=user_rec),
                )
            else:
                embed, _ = _dashboard_for_user(self.db, self.user_id)
                await edit_or_send_modal_response(
                    interaction,
                    content=tr(
                        lang,
                        "✅ **個人 JSON 課表匯入成功！**",
                        "✅ **Timetable JSON imported!**",
                    ) + _json_clock_notice(parsed, lang) + _calendar_result(user_rec, lang),
                    embed=embed,
                    view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
                )

        await apply_or_confirm_exit(self, interaction, template.get("class_name") or tr(lang, "個人課表", "personal timetable"), apply)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="PasteAiJsonModal")


# Bound downloads as well as pdfplumber's working set. Never block the event loop
# or queue attachments behind another user's parse.
_PDF_SLOT = threading.Lock()


def _pdf_finished(worker: asyncio.Future[Any]) -> None:
    _PDF_SLOT.release()
    # The interaction may have been cancelled while its worker was running.
    if not worker.cancelled():
        worker.exception()


class UploadTimetablePdfModal(_ProfileChangeModal):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(
            db=db, user_id=user_id,
            title=tr(lang, "📄上傳 PDF/JSON", "📄 Upload Timetable PDF / JSON")[:45]
        )
        self.cooldowns = cooldowns
        self.lang = lang
        self.pdf_upload = discord.ui.FileUpload(min_values=1, max_values=1, required=True)
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "選擇班別課表 PDF（亦支援 .json 檔案）", "Select Timetable PDF (also accepts .json)")[:45],
                description=tr(
                    lang,
                    "PDF 上限 2 MB，JSON 上限 512 KB。檔案由機器人本地解析。",
                    "PDF up to 2 MB · JSON up to 512 KB. Parsed locally by the bot.",
                )[:100],
                component=self.pdf_upload,
            )
        )

    async def _save_upload(
        self, interaction: discord.Interaction, template: dict[str, Any]
    ) -> tuple[dict[str, Any], bool] | None:
        try:
            user_rec, needs_picker = self._apply_if_current(apply_template_to_user, template)
            return user_rec, needs_picker
        except StaleProfileError:
            await _finish_deferred_response(
                interaction,
                content=tr(self.lang, "⚠️ 課表已變更，請重新開啟 `/setup` 再匯入。",
                           "⚠️ Timetable changed. Reopen `/setup` before importing."),
                view=self.setup.timetable_view(self.db, self.cooldowns, self.user_id, setup=self.setup),
            )
            return None

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        files = self.pdf_upload.values
        if not files:
            await interaction.response.send_message(
                tr(
                    lang,
                    "⚠️ 請先選擇一個課表 `.pdf`（或 `.json`）檔案再送出哦！",
                    "⚠️ Please select a `.pdf` (or `.json`) timetable file first!",
                ),
                ephemeral=True,
            )
            return

        att = files[0]
        fname = (getattr(att, "filename", "") or "").lower()
        ctype = (getattr(att, "content_type", "") or "").split(";", 1)[0].strip().lower()
        size = int(getattr(att, "size", 0) or 0)

        if fname.endswith((".json", ".txt")) or ctype == "application/json":
            if size > MAX_JSON_BYTES:
                await interaction.response.send_message(
                    tr(
                        lang,
                        "⚠️ JSON 檔案超過 `512 KB` 上限，請確認沒有貼入多餘內容。",
                        "⚠️ JSON file exceeds the `512 KB` limit.",
                    ),
                    ephemeral=True,
                )
                return
            await interaction.response.defer()
            raw_bytes = await read_attachment(interaction, att, lang)
            if raw_bytes is None:
                return
            if len(raw_bytes) > MAX_JSON_BYTES:
                await _finish_deferred_response(
                    interaction,
                    content=tr(
                        lang,
                        "⚠️ JSON 檔案超過 `512 KB` 上限，請確認沒有貼入多餘內容。",
                        "⚠️ JSON file exceeds the `512 KB` limit.",
                    ),
                    embed=None,
                    view=self.setup.timetable_view(self.db, self.cooldowns, self.user_id, setup=self.setup),
                )
                return
            raw_txt = await decode_json_attachment(interaction, raw_bytes, lang)
            if raw_txt is None:
                return
            if fname.endswith(".txt") and "{" not in raw_txt:
                await _finish_deferred_response(
                    interaction,
                    content=tr(
                        lang,
                        "⚠️ 這份 `.txt` 檔案沒有找到 JSON 課表內容（需包含 `{...}`）。",
                        "⚠️ No JSON timetable object (`{...}`) found in this `.txt` file.",
                    ),
                    embed=None,
                    view=self.setup.timetable_view(self.db, self.cooldowns, self.user_id, setup=self.setup),
                )
                return
            parsed = parse_ai_json_timetable(raw_txt, strict_periods=True)
            if not parsed["ok"]:
                await _finish_deferred_response(
                    interaction,
                    content=_json_error(parsed, lang),
                    embed=None,
                    view=self.setup.timetable_view(self.db, self.cooldowns, self.user_id, setup=self.setup),
                )
                return
            tpl = parsed["template"]
            async def apply(interaction: discord.Interaction) -> None:
                saved_upload = await self._save_upload(interaction, tpl)
                if saved_upload is None:
                    return
                user_rec, needs_picker = saved_upload
                if needs_picker:
                    await _finish_deferred_response(
                        interaction,
                        content=tr(
                            lang,
                            "✅ **JSON 課表匯入成功！**\n👇 偵測到選修組別，請點選你的個人選修科目：",
                            "✅ **Timetable JSON imported!**\n👇 Elective groups detected — pick your personal electives below:",
                        ) + _json_clock_notice(parsed, lang) + _calendar_result(user_rec, lang),
                        embed=None,
                        view=self._open(ElectivePickerView, self.db, self.user_id, tpl, self.cooldowns, source_user=user_rec),
                    )
                else:
                    embed, _ = _dashboard_for_user(self.db, self.user_id)
                    await _finish_deferred_response(
                        interaction,
                        content=tr(
                            lang,
                            "✅ **個人 JSON 課表匯入成功！**",
                            "✅ **Timetable JSON imported!**",
                        ) + _json_clock_notice(parsed, lang) + _calendar_result(user_rec, lang),
                        embed=embed,
                        view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
                    )
                return

            await apply_or_confirm_exit(self, interaction, tpl.get("class_name") or tr(lang, "個人課表", "personal timetable"), apply, deferred=True)
            return

        if fname.endswith((".png", ".jpg", ".jpeg", ".webp", ".heic", ".gif")) or ctype.startswith("image/"):
            await interaction.response.send_message(
                tr(
                    lang,
                    "ℹ️ **截圖／照片無法由本地 `pdfplumber` 直接讀表哦！**\n"
                    "👉 若使用外部 AI，請先遮蓋姓名及學號，只提供課表區域與 **「📋 AI Prompt」**，再點 **「📥 貼課表 JSON」** 貼回匯入！",
                    "ℹ️ **Screenshots/photos cannot be read by local `pdfplumber`.**\n"
                    "👉 Tap **`📋 AI Prompt`**, hide names and student IDs before sharing the cropped timetable with any AI, then tap **`📥 Paste JSON`** to import!",
                ),
                ephemeral=True,
            )
            return

        if not (fname.endswith(".pdf") or ctype == "application/pdf"):
            await interaction.response.send_message(
                tr(
                    lang,
                    "⚠️ 請上傳 `.pdf` 或 `.json`（亦可含純 JSON 的 `.txt`）課表檔案哦！",
                    "⚠️ Please upload a `.pdf`, `.json`, or JSON `.txt` timetable file!",
                ),
                ephemeral=True,
            )
            return
        if size > MAX_PDF_BYTES:
            await interaction.response.send_message(
                tr(
                    lang,
                    "⚠️ PDF 檔案超過 `2 MB` 上限，請只匯出課表那一頁再上傳！",
                    "⚠️ PDF exceeds the `2 MB` limit. Please export only the timetable page.",
                ),
                ephemeral=True,
            )
            return
        parsed = await self._read_pdf(interaction, att, lang)
        if parsed is None:
            return
        if not parsed["ok"]:
            err_s = to_zh_hans(parsed["error"]) if lang == "zh-Hans" else parsed["error"]
            await _finish_deferred_response(
                interaction,
                content=tr(lang, f"⚠️ **PDF 解析未完整**：\n{err_s}", f"⚠️ **PDF parsing incomplete**:\n{err_s}"),
                embed=None,
                view=self.setup.timetable_view(self.db, self.cooldowns, self.user_id, setup=self.setup),
            )
            return

        tpl = parsed["template"]
        async def apply(interaction: discord.Interaction) -> None:
            saved_upload = await self._save_upload(interaction, tpl)
            if saved_upload is None:
                return
            user_rec, needs_picker = saved_upload
            warns = [to_zh_hans(w) if lang == "zh-Hans" else w for w in (parsed.get("warnings") or [])]
            warn_txt = ("\n⚠️ " + "\n⚠️ ".join(warns)) if warns else ""
            if needs_picker:
                await _finish_deferred_response(
                    interaction,
                    content=tr(
                        lang,
                        f"✅ **PDF 課表解析成功！**（識別出 `{len(tpl['grid'])}` 個循環日、共 `{len(tpl['elective_groups'])}` 組選修）{warn_txt}\n"
                        "👇 請點選你的個人選修科目：",
                        f"✅ **PDF parsed!** (Detected `{len(tpl['grid'])}` days & `{len(tpl['elective_groups'])}` elective groups){warn_txt}\n"
                        "👇 Pick your personal electives below:",
                    ) + _calendar_result(user_rec, lang),
                    embed=None,
                    view=self._open(ElectivePickerView, self.db, self.user_id, tpl, self.cooldowns, source_user=user_rec),
                )
            else:
                embed, _ = _dashboard_for_user(self.db, self.user_id)
                await _finish_deferred_response(
                    interaction,
                    content=tr(
                        lang,
                        f"✅ **PDF 課表匯入成功！**（識別出 `{len(tpl['grid'])}` 個循環日）{warn_txt}",
                        f"✅ **PDF timetable imported!** (Detected `{len(tpl['grid'])}` timetable days){warn_txt}",
                    ) + _calendar_result(user_rec, lang),
                    embed=embed,
                    view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
                )

        await apply_or_confirm_exit(self, interaction, tpl.get("class_name") or tr(lang, "個人課表", "personal timetable"), apply, deferred=True)

    async def _read_pdf(
        self, interaction: discord.Interaction, att: discord.Attachment, lang: str,
    ) -> dict[str, Any] | None:
        if not _PDF_SLOT.acquire(blocking=False):
            await interaction.response.send_message(
                tr(lang, "⏳ 正在處理另一份 PDF，請稍後再試。你的檔案尚未下載。",
                   "⏳ Another PDF is being processed. Please retry shortly. Your file was not downloaded."),
                ephemeral=True,
            )
            return None

        worker = None
        try:
            wait_s = self.cooldowns.check_and_touch(self.user_id, "pdf_parse", 12.0)
            if wait_s > 0:
                await interaction.response.send_message(
                    tr(lang, f"⏳ 請 `{wait_s}` 秒後再上傳 PDF。", f"⏳ Please wait `{wait_s}`s before uploading another PDF."),
                    ephemeral=True,
                )
                return None

            await interaction.response.defer()
            raw_bytes = await read_attachment(
                interaction, att, lang,
                retry_view=lambda: self.setup.timetable_view(self.db, self.cooldowns, self.user_id, setup=self.setup),
            )
            if raw_bytes is None:
                return None
            if len(raw_bytes) > MAX_PDF_BYTES:
                await _finish_deferred_response(
                    interaction,
                    content=tr(
                        lang,
                        "⚠️ PDF 檔案超過 `2 MB` 上限，請只匯出課表那一頁再上傳！",
                        "⚠️ PDF exceeds the `2 MB` limit. Please export only the timetable page.",
                    ),
                    view=self.setup.timetable_view(self.db, self.cooldowns, self.user_id, setup=self.setup),
                )
                return None

            worker = asyncio.get_running_loop().run_in_executor(None, self.setup.pdf_parser, raw_bytes)
            worker.add_done_callback(_pdf_finished)
            # Cancelling the interaction cannot interrupt a running parser thread.
            return await asyncio.shield(worker)
        finally:
            if worker is None:
                _PDF_SLOT.release()

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="UploadTimetablePdfModal")


class AiTrackBView(_SetupNavigation, discord.ui.View):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        super().__init__(timeout=1800)
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.lang = _user_lang(db, self.user_id)
        self.paste_json_btn.label = tr(self.lang, "📥 貼上 AI 轉好的 JSON 匯入", "📥 Paste AI JSON")
        self.back_btn.label = tr(self.lang, "⬅️ 返回設定主頁", "⬅️ Back to Home")

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(
                tr(
                    self.lang,
                    "這是另一位同學的私人設定精靈，請自行輸入 `/setup` 開啟哦！",
                    "This setup wizard belongs to another user. Run `/setup` to open yours!",
                ),
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="📥 貼上 AI 轉好的 JSON 匯入", style=discord.ButtonStyle.success)
    async def paste_json_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(self._open(PasteAiJsonModal, self.db, self.cooldowns, self.user_id))

    @discord.ui.button(label="⬅️ 返回設定主頁", style=discord.ButtonStyle.secondary)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await handle_ui_error(self.db, interaction, error, source="AiTrackBView")
