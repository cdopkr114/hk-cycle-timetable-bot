#!/usr/bin/env python3
"""
ui_setup.py
Mobile-first ephemeral Discord UI components for /setup and /calibrate:
- Website .ics auto-discovery modal (with SSRF guard & friendly offline fallback)
- Co-primary Offline Cycle Calculator modal (with built-in HK holidays + custom holidays)
- Track B Free-AI Prompt display + Paste JSON modal
- Dynamic Elective Dropdown picker (preserving per-period special room overrides)
- School-specific Regular & Compressed Bell Schedule editor modal (integrated into Timetable hub)
- 10-second Classmate Share Code create & redeem modals
- Typhoon / Black Rainstorm 1-Tap Day Calibration modal & reset
- 2-step Privacy Delete confirmation view
"""

from __future__ import annotations

import asyncio
from types import MappingProxyType
from typing import Any

import discord

from db import CooldownManager, TimetableDB
from i18n import LANGUAGE_LABELS, normalize_lang, tr
from schedule_engine import (
    build_user_schedule_payload,
    discover_school_ics,
    get_local_now,
    sync_school_calendar,
)
from timetable_parser import get_ai_conversion_prompt, parse_timetable_pdf
from timetable_service import (
    _user_has_timetable,
    apply_demo_profile,
    apply_template_to_user,
    can_try_demo,
    load_example_template,
)
from ui_embeds import build_setup_dashboard_embed, build_timetable_embed
from ui_setup_common import (
    _OwnerScopedSubMenu,
    SetupDependencies,
    _dashboard_for_user,
    _finish_deferred_response,
    _localize_modal_err,
    _user_lang,
    StaleProfileError,
    build_bot_share_links,
    build_share_bot_payload,
    handle_ui_error,
    reject_stale_edit,
    resolve_interaction_client_id,
    timetable_revision,
)
import _ui_calendar_menu
from _ui_calendar_menu import (
    _format_bound_school_banner,
)
import _ui_sharing
import _ui_calendar_forms
import _ui_calibration
from _ui_calibration import (
    format_date_ranges_text,
    _truncate_lines_to_limit,
)
import _ui_timetable_import
from _ui_timetable_import import (
    MAX_JSON_BYTES,
    _ElectiveGroupSelect,
    _json_clock_notice,
    _pdf_finished,
    _PDF_SLOT,
)
import _ui_lesson_editor
from _ui_lesson_editor import (
    _timetable_hub_content,
    _build_day_editor_embed,
    _editor_day_list_and_mode,
    _normalize_subject_code,
    build_user_backup_json,
)
import _ui_calendar_library
from _ui_calendar_library import (
    build_snapshot_preview_text,
)


class _SetupEntry:
    """Supply defaults at public entry points, before any controls are created."""

    def __init__(self, *args: Any, setup: SetupDependencies | None = None, **kwargs: Any) -> None:
        self.setup = setup if setup is not None else DEFAULT_SETUP
        super().__init__(*args, **kwargs)


class OfflineCalendarModal(_SetupEntry, _ui_calendar_forms.OfflineCalendarModal):
    pass


class OddEvenCalendarModal(_SetupEntry, _ui_calendar_forms.OddEvenCalendarModal):
    pass


class WeeklyCalendarModal(_SetupEntry, _ui_calendar_forms.WeeklyCalendarModal):
    pass


class CalendarSearchModal(_SetupEntry, _ui_calendar_library.CalendarSearchModal):
    pass


class PasteCalendarJsonModal(_SetupEntry, _ui_calendar_library.PasteCalendarJsonModal):
    pass


class UploadCalendarJsonModal(_SetupEntry, _ui_calendar_library.UploadCalendarJsonModal):
    pass


class CalendarSnapshotPickerView(_SetupEntry, _ui_calendar_library.CalendarSnapshotPickerView):
    pass


class SnapshotPreviewConfirmView(_SetupEntry, _ui_calendar_library.SnapshotPreviewConfirmView):
    pass


class CalendarLibraryView(_SetupEntry, _ui_calendar_library.CalendarLibraryView):
    pass


class WebsiteIcsModal(_SetupEntry, _ui_calendar_menu.WebsiteIcsModal):
    pass


class CalendarMenuView(_SetupEntry, _ui_calendar_menu.CalendarMenuView):
    pass


class CalibrationModal(_SetupEntry, _ui_calibration.CalibrationModal):
    pass


class EditOfflineEventsModal(_SetupEntry, _ui_calibration.EditOfflineEventsModal):
    pass


class CalibrationView(_SetupEntry, _ui_calibration.CalibrationView):
    pass


class EditLessonDetailModal(_SetupEntry, _ui_lesson_editor.EditLessonDetailModal):
    pass


class AddLessonModal(_SetupEntry, _ui_lesson_editor.AddLessonModal):
    pass


class EditDayTipModal(_SetupEntry, _ui_lesson_editor.EditDayTipModal):
    pass


class CustomBellModal(_SetupEntry, _ui_lesson_editor.CustomBellModal):
    pass


class EditTimetableView(_SetupEntry, _ui_lesson_editor.EditTimetableView):
    pass


class ConfirmDeleteView(_SetupEntry, _ui_sharing.ConfirmDeleteView):
    pass


class ShareBotView(_SetupEntry, _ui_sharing.ShareBotView):
    pass


class MoreMenuView(_SetupEntry, _ui_sharing.MoreMenuView):
    pass


class ElectivePickerView(_SetupEntry, _ui_timetable_import.ElectivePickerView):
    pass


class ShareCodeRedeemModal(_SetupEntry, _ui_timetable_import.ShareCodeRedeemModal):
    pass


class PasteAiJsonModal(_SetupEntry, _ui_timetable_import.PasteAiJsonModal):
    pass


class UploadTimetablePdfModal(_SetupEntry, _ui_timetable_import.UploadTimetablePdfModal):
    pass


class AiTrackBView(_SetupEntry, _ui_timetable_import.AiTrackBView):
    pass


DM_TIME_PRESETS = ["20:00", "20:30", "21:00", "21:30", "22:00", "22:30"]


class DmPushSettingsView(discord.ui.View):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str, *, setup: SetupDependencies | None = None) -> None:
        self.setup = setup if setup is not None else DEFAULT_SETUP
        super().__init__(timeout=300)
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        user = db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        self.lang = lang
        enabled = bool(user and user.get("dm_push_enabled"))
        cur_time = (user or {}).get("dm_push_time") or "21:00"

        self._enabled = enabled
        self._time = cur_time
        self._revision = timetable_revision(user)
        self._used = False

        toggle_btn = discord.ui.Button(
            label=(
                tr(lang, "🔕 關閉每晚私訊推送", "🔕 Disable Nightly DM")
                if enabled
                else tr(lang, "🔔 開啟每晚私訊推送", "🔔 Enable Nightly DM")
            ),
            style=discord.ButtonStyle.danger if enabled else discord.ButtonStyle.success,
            row=0,
        )
        toggle_btn.callback = self._on_toggle  # type: ignore[method-assign]
        self.add_item(toggle_btn)

        if enabled:
            test_dm_btn = discord.ui.Button(
                label=tr(lang, "🧪 立即試發一次私訊", "🧪 Send Test DM"),
                style=discord.ButtonStyle.primary,
                row=0,
            )
            test_dm_btn.callback = self._on_test_dm  # type: ignore[method-assign]
            self.add_item(test_dm_btn)

            time_opts = [
                discord.SelectOption(
                    label=tr(lang, f"每晚 {t} HKT 推播", f"Nightly at {t} HKT"),
                    value=t,
                    default=(t == cur_time),
                )
                for t in DM_TIME_PRESETS
            ]
            sel = discord.ui.Select(
                placeholder=tr(lang, f"調整推播時間（目前 {cur_time} HKT）...", f"Change DM time (currently {cur_time} HKT)..."),
                options=time_opts,
                row=1,
            )
            sel.callback = self._on_select_time  # type: ignore[method-assign]
            self.add_item(sel)

            back_btn = discord.ui.Button(label=tr(lang, "⬅️ 返回設定主頁", "⬅️ Back to Home"), style=discord.ButtonStyle.secondary, row=2)
        else:
            back_btn = discord.ui.Button(label=tr(lang, "⬅️ 返回設定主頁", "⬅️ Back to Home"), style=discord.ButtonStyle.secondary, row=0)
        back_btn.callback = self._on_back  # type: ignore[method-assign]
        self.add_item(back_btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(
                tr(self.lang, "只有本人可以修改哦。", "Only the owner can change this."),
                ephemeral=True,
            )
            return False
        return True

    def _matches(self, user: dict[str, Any] | None) -> bool:
        return bool(
            user and not self._used
            and user["dm_push_enabled"] == self._enabled
            and user["dm_push_time"] == self._time
            and timetable_revision(user) == self._revision
        )

    def _stale_message(self) -> str:
        return tr(self.lang, "⚠️ 提醒設定或課表已變更，請從 `/setup` 重新打開提醒設定。",
                  "⚠️ Your reminders or timetable changed. Reopen reminder settings from `/setup`.")

    def _save_settings(self, *, enabled: bool, chosen: str | None = None) -> tuple[dict[str, Any], bool]:
        """Apply the displayed action and its delivery marker in one transaction."""
        with self.db.transaction():
            user = self.db.get_user(self.user_id)
            if not self._matches(user):
                raise StaleProfileError
            updated = self.db.update_user_dm_push(self.user_id, enabled=enabled, push_time=chosen)
            if updated is None:
                raise StaleProfileError
            skip_tonight = False
            if enabled:
                now = self.setup.local_now()
                today = now.date().isoformat()
                slot = updated["dm_push_time"]
                skip_tonight = now.strftime("%H:%M") > slot or (
                    slot == self._time and updated["dm_last_pushed_date"] >= today
                )
                if skip_tonight:
                    self.db.mark_dm_pushed(self.user_id, max(today, updated["dm_last_pushed_date"]))
                elif chosen is not None and slot != self._time:
                    self.db.mark_dm_pushed(self.user_id, "")
        self._used = True
        return updated, skip_tonight

    async def _on_toggle(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        user = self.db.get_user(self.user_id)
        next_state = not self._enabled
        if next_state and (user is None or not any((user.get("cycle_days") or {}).values())):
            await interaction.response.send_message(
                tr(
                    lang,
                    "請先匯入課表（或點示例體驗）後再開啟每晚推送哦！",
                    "Please import a timetable (or try the demo) before enabling nightly DM!",
                ),
                ephemeral=True,
            )
            return
        try:
            updated, skip_tonight = self._save_settings(enabled=next_state)
        except StaleProfileError:
            await interaction.response.send_message(self._stale_message(), ephemeral=True)
            return
        extra_note = ""
        if next_state:
            if skip_tonight:
                extra_note = tr(
                    lang,
                    f"\n💡 今晚 `{updated['dm_push_time']}` 時段已過，將自明晚起自動推送；如需立即預覽可點「🧪 立即試發一次私訊」。",
                    f"\n💡 Tonight's `{updated['dm_push_time']}` slot has passed — pushes start tomorrow night (tap `🧪 Send Test DM` to preview now).",
                )
            if not updated.get("school_key") or self.db.get_school(updated["school_key"]) is None:
                extra_note += tr(
                    lang,
                    "\n⚠️ 你目前尚未綁定學校校曆，請返回主頁點「📅 校曆設定」，每晚推送才能辨識明天是 Day 幾哦！",
                    "\n⚠️ No school calendar bound yet — tap Home → `📅 Calendar` so nightly pushes know tomorrow's Day!",
                )
        state_txt = (
            tr(lang, f"已開啟（每晚 `{updated['dm_push_time']}` HKT）", f"Enabled (nightly at `{updated['dm_push_time']}` HKT)")
            if next_state
            else tr(lang, "已關閉", "Disabled")
        )
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"🔔 **每晚私訊自動推播明天課表：{state_txt}**{extra_note}",
                f"🔔 **Nightly Timetable DM: {state_txt}**{extra_note}",
            ),
            embed=None,
            view=DmPushSettingsView(self.db, self.cooldowns, self.user_id, setup=self.setup),
        )

    async def _on_select_time(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        user = self.db.get_user(self.user_id)
        if user is None or not any((user.get("cycle_days") or {}).values()):
            await interaction.response.send_message(
                tr(
                    lang,
                    "請先匯入課表（或點示例體驗）後再設定時間哦！",
                    "Please import a timetable before setting a DM time!",
                ),
                ephemeral=True,
            )
            return
        values = (interaction.data or {}).get("values", [])
        if not self._enabled or len(values) != 1 or values[0] not in DM_TIME_PRESETS:
            await interaction.response.send_message(self._stale_message(), ephemeral=True)
            return
        chosen = values[0]
        try:
            _, skip_tonight = self._save_settings(enabled=True, chosen=chosen)
        except StaleProfileError:
            await interaction.response.send_message(self._stale_message(), ephemeral=True)
            return
        if skip_tonight:
            note = tr(
                lang,
                f"（今晚 `{chosen}` 時段已過，將自明晚起自動推送；如需立即查看可點「🧪 立即試發一次私訊」）",
                f" (tonight's `{chosen}` slot has passed — starts tomorrow night; tap `🧪 Send Test DM` to preview)",
            )
        else:
            note = tr(
                lang,
                "（今晚就會按新時間推送；建議先點「🧪 立即試發一次私訊」確認 Discord 隱私允許收信）",
                " (will push tonight at the new time; tap `🧪 Send Test DM` to verify your Discord DM settings)",
            )
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"⏰ **已設定每晚 `{chosen}` HKT 自動私訊推送次日課表！**{note}",
                f"⏰ **Nightly DM time set to `{chosen}` HKT!**{note}",
            ),
            embed=None,
            view=DmPushSettingsView(self.db, self.cooldowns, self.user_id, setup=self.setup),
        )

    async def _on_test_dm(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        user = self.db.get_user(self.user_id)
        if user is None or not any((user.get("cycle_days") or {}).values()):
            await interaction.response.send_message(
                tr(lang, "請先匯入課表後再測試私訊哦！", "Please import a timetable before sending a test DM!"),
                ephemeral=True,
            )
            return
        if not self._enabled or not self._matches(user):
            await interaction.response.send_message(self._stale_message(), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        payload, runtime_cfg = await asyncio.to_thread(
            build_user_schedule_payload,
            self.db,
            self.user_id,
            mode="next_school",
            now_dt=self.setup.local_now(),
            track_metrics=False,
        )
        if not self._matches(self.db.get_user(self.user_id)):
            await interaction.followup.send(self._stale_message(), ephemeral=True)
            return
        if payload.get("kind") == "unconfigured":
            await interaction.followup.send(
                tr(lang, "請先匯入課表後再測試私訊哦！", "Please import a timetable before sending a test DM!"),
                ephemeral=True,
            )
            return
        embed = build_timetable_embed(payload, runtime_cfg)
        try:
            await interaction.user.send(
                content=tr(lang, "🔔 **試發測試：次日課表自動提醒**", "🔔 **Test DM: Next School Day Timetable**"),
                embed=embed,
            )
        except discord.Forbidden:
            await interaction.followup.send(
                tr(
                    lang,
                    "⚠️ 無法傳送私訊給你（Discord 隱私設定封鎖了非好友／伺服器成員 DM）。\n"
                    "請在 Discord 的「使用者設定 → 內容與社交 → 允許來自伺服器成員的私人訊息」開啟後再試一次！",
                    "⚠️ Unable to DM you (blocked by Discord privacy settings).\n"
                    "Enable `User Settings → Content & Social → Allow direct messages from server members` and try again!",
                ),
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            tr(lang, "✅ **試發成功！** 請查看你的 Discord 私訊匣～", "✅ **Test DM sent!** Check your Discord Direct Messages."),
            ephemeral=True,
        )

    async def _on_back(self, interaction: discord.Interaction) -> None:
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await handle_ui_error(self.db, interaction, error, source="DmPushSettingsView")


# ==================== Layered 2x2 Mobile Sub-Menus & Main /setup Dashboard ====================


class LanguagePickerView(_OwnerScopedSubMenu):
    """1-tap trilingual switcher (Traditional Chinese / Simplified Chinese / English)."""

    def __init__(self, db: TimetableDB, cooldowns: CooldownManager | None, user_id: str, *, setup: SetupDependencies | None = None) -> None:
        self.setup = setup if setup is not None else DEFAULT_SETUP
        super().__init__(db, cooldowns, user_id)
        cur_lang = _user_lang(db, user_id)
        for code, lbl in (
            ("zh-Hant", "繁體中文"),
            ("zh-Hans", "简体中文"),
            ("en", "English"),
        ):
            btn = discord.ui.Button(
                label=f"✅ {lbl}" if cur_lang == code else lbl,
                style=discord.ButtonStyle.success if cur_lang == code else discord.ButtonStyle.primary,
                row=0,
            )

            async def _make_cb(interaction: discord.Interaction, target_code: str = code) -> None:
                self.db.update_user_language(self.user_id, target_code)
                embed, _ = _dashboard_for_user(self.db, self.user_id)
                await interaction.response.edit_message(
                    content=tr(
                        target_code,
                        f"✅ **介面語言已切換為 `{LANGUAGE_LABELS[target_code]}`！**",
                        f"✅ **Interface language switched to `{LANGUAGE_LABELS[target_code]}`!**",
                    ),
                    embed=embed,
                    view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
                )

            btn.callback = _make_cb  # type: ignore[method-assign]
            self.add_item(btn)

        back_btn = discord.ui.Button(
            label=tr(cur_lang, "⬅️ 返回主頁", "⬅️ Back"),
            style=discord.ButtonStyle.secondary,
            row=1,
        )
        back_btn.callback = self._on_back  # type: ignore[method-assign]
        self.add_item(back_btn)

    async def _on_back(self, interaction: discord.Interaction) -> None:
        await self._go_home(interaction)


class TimetableMenuView(_OwnerScopedSubMenu):
    """Focused context-aware mobile hub for importing a timetable or trying the demo."""

    def __init__(self, db: TimetableDB, cooldowns: CooldownManager | None, user_id: str, *, setup: SetupDependencies | None = None) -> None:
        self.setup = setup if setup is not None else DEFAULT_SETUP
        super().__init__(db, cooldowns, user_id)
        user = db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        self.lang = lang
        self._revision = timetable_revision(user)
        has_timetable = _user_has_timetable(user)

        pdf_btn = discord.ui.Button(label=tr(lang, "📄 上傳 PDF", "📄 Upload PDF"), style=discord.ButtonStyle.primary, row=0)
        pdf_btn.callback = self._on_upload_pdf  # type: ignore[method-assign]
        self.add_item(pdf_btn)

        ai_btn = discord.ui.Button(label="📋 AI Prompt", style=discord.ButtonStyle.secondary, row=0)
        ai_btn.callback = self._on_ai_json  # type: ignore[method-assign]
        self.add_item(ai_btn)

        paste_btn = discord.ui.Button(label=tr(lang, "📥 貼課表 JSON", "📥 Paste JSON"), style=discord.ButtonStyle.success, row=0)
        paste_btn.callback = self._on_paste_json  # type: ignore[method-assign]
        self.add_item(paste_btn)

        if has_timetable:
            bell_btn = discord.ui.Button(label=tr(lang, "⏱️ 編輯鐘點", "⏱️ Bells"), style=discord.ButtonStyle.secondary, row=1)
            bell_btn.callback = self._on_edit_bell  # type: ignore[method-assign]
            self.add_item(bell_btn)

            edit_one_btn = discord.ui.Button(label=tr(lang, "📝 微調單節", "📝 Edit Day"), style=discord.ButtonStyle.secondary, row=1)
            edit_one_btn.callback = self._on_edit_single_lesson  # type: ignore[method-assign]
            self.add_item(edit_one_btn)
        elif can_try_demo(user):
            demo_btn = discord.ui.Button(label=tr(lang, "✨ 體驗示例", "✨ Try Demo"), style=discord.ButtonStyle.secondary, row=1)
            demo_btn.callback = self._on_demo  # type: ignore[method-assign]
            self.add_item(demo_btn)

        back_btn = discord.ui.Button(label=tr(lang, "⬅️ 返回主頁", "⬅️ Back"), style=discord.ButtonStyle.secondary, row=1)
        back_btn.callback = self._on_back  # type: ignore[method-assign]
        self.add_item(back_btn)

    async def _on_upload_pdf(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(UploadTimetablePdfModal(self.db, self.cooldowns, self.user_id, setup=self.setup))

    async def _on_ai_json(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        embed = discord.Embed(
            title=tr(lang, "🤖 Track B — 萬能零 AI 成本匯入步驟", "🤖 Track B — Zero-Cost AI JSON Import"),
            description=tr(
                lang,
                "1️⃣ **長按本訊息 → 點「複製文字」**，只會複製上方純 Prompt（不會夾帶這張說明卡），連同課表截圖或 PDF 丟給任意免費 AI\n"
                "2️⃣ 複製 AI 輸出的 JSON，點下方綠色按鈕貼回匯入（若 JSON 超過 4000 字，也可存成 `.json` 檔點「📄 上傳 PDF」上傳）！\n"
                "💡 切 App 問 AI 回來若群組內的臨時訊息消失，重敲 `/setup` → `📄 課表匯入` → `📥 貼課表 JSON` 就能直接貼（在機器人私訊 DM 用 `/setup` 則永不消失）！",
                "1️⃣ **Long-press this message → Copy Text** (copies ONLY the pure prompt above), then send it with your timetable PDF/photo to any free AI\n"
                "2️⃣ Copy the single-line JSON output and tap the green button below to import (or save as `.json` and upload via `📄 Upload PDF`)!",
            ),
            color=0x5865F2,
        )
        embed.set_footer(
            text=tr(
                lang,
                "💡 支援香港小學／中學 eClass / aSc / WebSAMS / 手機拍照截圖",
                "💡 Supports HK Primary & Secondary eClass / aSc / WebSAMS / Photos",
            )
        )
        await interaction.response.edit_message(
            content=get_ai_conversion_prompt(lang),
            embed=embed,
            view=AiTrackBView(self.db, self.cooldowns, self.user_id, setup=self.setup),
        )

    async def _on_paste_json(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(PasteAiJsonModal(self.db, self.cooldowns, self.user_id, setup=self.setup))

    async def _on_edit_bell(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(CustomBellModal(self.db, self.cooldowns, self.user_id, setup=self.setup))

    async def _on_edit_single_lesson(self, interaction: discord.Interaction) -> None:
        user = self.db.get_user(self.user_id)
        days, _ = _editor_day_list_and_mode(self.db, user)
        first_day = days[0] if days else 1
        embed, _, _ = _build_day_editor_embed(self.db, self.user_id, first_day)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=EditTimetableView(self.db, self.cooldowns, self.user_id, day_num=first_day, setup=self.setup),
        )

    async def _on_demo(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        try:
            apply_demo_profile(self.db, self.user_id, expected_revision=self._revision)
        except StaleProfileError:
            await reject_stale_edit(interaction, lang)
            return
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                "✨ **已載入虛構示例學校與 4A 班課表！** 現在立刻敲 `/timetable` 體驗彩色課表卡片與雙拉表切換吧！",
                "✨ **Loaded sample school & Class 4A timetable!** Run `/timetable` now to preview interactive schedule cards!",
            ),
            embed=embed,
            view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
        )

    async def _on_back(self, interaction: discord.Interaction) -> None:
        await self._go_home(interaction)


class PersonalMenuView(_OwnerScopedSubMenu):
    """Focused context-aware mobile hub for electives and nightly DM push."""

    def __init__(self, db: TimetableDB, cooldowns: CooldownManager | None, user_id: str, *, setup: SetupDependencies | None = None) -> None:
        self.setup = setup if setup is not None else DEFAULT_SETUP
        super().__init__(db, cooldowns, user_id)
        user = db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        self.lang = lang
        has_timetable = bool(user and any((user.get("cycle_days") or {}).values()))
        has_electives = bool(has_timetable and ((user or {}).get("raw_class_template") or {}).get("elective_groups"))

        if has_electives:
            electives_btn = discord.ui.Button(label=tr(lang, "🎯 選修科", "🎯 Electives"), style=discord.ButtonStyle.primary, row=0)
            electives_btn.callback = self._on_electives  # type: ignore[method-assign]
            self.add_item(electives_btn)

        if has_timetable:
            dm_push_btn = discord.ui.Button(label=tr(lang, "🔔 每晚私訊", "🔔 Nightly DM"), style=discord.ButtonStyle.primary, row=0)
            dm_push_btn.callback = self._on_dm_push  # type: ignore[method-assign]
            self.add_item(dm_push_btn)

        back_btn = discord.ui.Button(label=tr(lang, "⬅️ 返回主頁", "⬅️ Back"), style=discord.ButtonStyle.secondary, row=1)
        back_btn.callback = self._on_back  # type: ignore[method-assign]
        self.add_item(back_btn)

    async def _on_electives(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        user = self.db.get_user(self.user_id)
        tpl = (user or {}).get("raw_class_template") or {}
        if not (tpl.get("elective_groups") or {}):
            await interaction.response.send_message(
                tr(
                    lang,
                    "ℹ️ 你目前匯入的課表沒有設定選修分組（或已經是個人完整課表）。",
                    "ℹ️ Your imported timetable has no elective groups (or is already a personal timetable).",
                ),
                ephemeral=True,
            )
            return
        await interaction.response.edit_message(
            content=tr(
                lang,
                "🎯 請在下方下拉選單點選你的個人選修科目（單節特例課室覆蓋會自動保留）：",
                "🎯 Select your personal electives below (per-period special room overrides are preserved):",
            ),
            embed=None,
            view=ElectivePickerView(self.db, self.user_id, tpl, self.cooldowns, source_user=user, setup=self.setup),
        )

    async def _on_dm_push(self, interaction: discord.Interaction) -> None:
        user = self.db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        cur_time = (user or {}).get("dm_push_time") or "21:00"
        enabled = bool(user and user.get("dm_push_enabled"))
        status_s = (
            tr(lang, f"開啟（{cur_time} HKT）", f"Enabled ({cur_time} HKT)")
            if enabled
            else tr(lang, "關閉", "Off")
        )
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"🔔 **每晚定時私訊明天課表**：目前狀態 `{status_s}`。\n"
                "開啟後機器人僅在**明天要上課時**自動私訊提醒（週末與假期前一晚自動靜音不打擾），再也不怕漏帶體育服或書本！",
                f"🔔 **Nightly Next-Day Timetable DM**: Currently `{status_s}`.\n"
                "When enabled, the bot DMs you **only on evenings before a school day** (automatically quiet before weekends & holidays)!",
            ),
            embed=None,
            view=DmPushSettingsView(self.db, self.cooldowns, self.user_id, setup=self.setup),
        )

    async def _on_back(self, interaction: discord.Interaction) -> None:
        await self._go_home(interaction)


class SetupDashboardView(discord.ui.View):
    """Spacious context-aware category hub for mobile Discord — zero button walls, zero dead controls."""

    def __init__(
        self,
        db: TimetableDB,
        user_id: str,
        cooldowns: CooldownManager | None = None,
        *,
        lang_override: str | None = None,
        setup: SetupDependencies | None = None,
    ) -> None:
        self.setup = setup if setup is not None else DEFAULT_SETUP
        super().__init__(timeout=1800)
        self.db = db
        self.user_id = str(user_id)
        self.cooldowns = cooldowns or CooldownManager()
        user = db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language") or lang_override)
        self.lang = lang
        has_school = bool(user and user.get("school_key") and db.get_school(user["school_key"]))
        has_timetable = _user_has_timetable(user)
        has_electives = bool(has_timetable and ((user or {}).get("raw_class_template") or {}).get("elective_groups"))

        self.open_calendar_hub = discord.ui.Button(
            label=tr(lang, "📅 管理校曆", "📅 Manage Cal") if has_school else tr(lang, "📅 校曆設定", "📅 Calendar"),
            style=discord.ButtonStyle.secondary if has_school else discord.ButtonStyle.primary,
            row=0,
        )
        self.open_calendar_hub.callback = self._on_open_calendar_hub  # type: ignore[method-assign]
        self.add_item(self.open_calendar_hub)

        self.open_timetable_hub = discord.ui.Button(
            label=tr(lang, "📄 更新課表", "📄 Update TT") if has_timetable else tr(lang, "📄 課表匯入", "📄 Timetable"),
            style=discord.ButtonStyle.secondary if has_timetable else discord.ButtonStyle.primary,
            row=0,
        )
        self.open_timetable_hub.callback = self._on_open_timetable_hub  # type: ignore[method-assign]
        self.add_item(self.open_timetable_hub)

        if has_timetable:
            if has_electives:
                self.open_personal_hub = discord.ui.Button(
                    label=tr(lang, "⚙️ 個人提醒", "⚙️ Personal"),
                    style=discord.ButtonStyle.secondary,
                    row=1,
                )
                self.open_personal_hub.callback = self._on_open_personal_hub  # type: ignore[method-assign]
            else:
                self.open_personal_hub = discord.ui.Button(
                    label=tr(lang, "🔔 每晚私訊", "🔔 Nightly DM"),
                    style=discord.ButtonStyle.secondary,
                    row=1,
                )
                self.open_personal_hub.callback = self._on_open_dm_direct  # type: ignore[method-assign]
            self.add_item(self.open_personal_hub)

        if user is None:
            redeem_btn = discord.ui.Button(
                label=tr(lang, "🔗 輸分享碼", "🔗 Share Code"),
                style=discord.ButtonStyle.success,
                row=1,
            )
            redeem_btn.callback = self._on_quick_redeem  # type: ignore[method-assign]
            self.add_item(redeem_btn)
        else:
            more_btn = discord.ui.Button(
                label=tr(lang, "🔗 分享更多", "🔗 More"),
                style=discord.ButtonStyle.secondary,
                row=1,
            )
            more_btn.callback = self._on_open_more_hub  # type: ignore[method-assign]
            self.add_item(more_btn)

        lang_btn = discord.ui.Button(
            label=tr(lang, "🌐 語言", "🌐 Language"),
            style=discord.ButtonStyle.secondary,
            row=1,
        )
        lang_btn.callback = self._on_open_language  # type: ignore[method-assign]
        self.add_item(lang_btn)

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

    def _ensure_first_click_lang(self) -> str:
        user = self.db.get_user(self.user_id)
        if user is None and self.lang != "zh-Hant":
            self.db.upsert_user(self.user_id, language=self.lang)
            return self.lang
        return normalize_lang((user or {}).get("language") or self.lang)

    async def _on_open_calendar_hub(self, interaction: discord.Interaction) -> None:
        lang = self._ensure_first_click_lang()
        user = self.db.get_user(self.user_id)
        school = self.db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
        if school is not None:
            content = _format_bound_school_banner(school, lang)
        else:
            content = tr(
                lang,
                "📅 **綁定學校校曆**：小學或固定星期一至五請點 **「🏫 小學固定週」**；"
                "香港中學循環周推薦 **「📆 離線循環」**（10 秒免官網）或 **「🏫 校曆庫」**；"
                "若貴校有公開 Google 日曆／`.ics`，可點 **「🌐 官網/.ics」** 自動抓取：",
                "📅 **Bind School Calendar**: For primary schools or fixed Mon–Fri timetables, tap **`🏫 Weekly`**; "
                "for HK cycle-day schools, tap **`📆 Cycle Day`** (10-sec offline) or **`🏫 Cal Lib`**; "
                "for public Google Calendar / `.ics` feeds, tap **`🌐 Live .ics`**:",
            )
        await interaction.response.edit_message(
            content=content,
            embed=None,
            view=CalendarMenuView(self.db, self.cooldowns, self.user_id, force_bind=False, setup=self.setup),
        )

    async def _on_open_timetable_hub(self, interaction: discord.Interaction) -> None:
        lang = self._ensure_first_click_lang()
        user = self.db.get_user(self.user_id)
        has_school = bool(user and user.get("school_key") and self.db.get_school(user["school_key"]))
        has_timetable = bool(
            user
            and (
                any((user.get("cycle_days") or {}).values())
                or any(((user.get("raw_class_template") or {}).get("grid") or {}).values())
            )
        )
        content = _timetable_hub_content(lang, has_timetable=has_timetable, has_school=has_school)
        await interaction.response.edit_message(
            content=content,
            embed=None,
            view=self.setup.timetable_view(self.db, self.cooldowns, self.user_id, setup=self.setup),
        )

    async def _on_open_personal_hub(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                "⚙️ **個人設定與提醒**：修改你的個人選修科目或設定每晚私訊推播次日課表：",
                "⚙️ **Personal Settings & Reminders**: Change your electives or configure nightly next-day DM pushes:",
            ),
            embed=None,
            view=PersonalMenuView(self.db, self.cooldowns, self.user_id, setup=self.setup),
        )

    async def _on_open_dm_direct(self, interaction: discord.Interaction) -> None:
        user = self.db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        cur_time = (user or {}).get("dm_push_time") or "21:00"
        enabled = bool(user and user.get("dm_push_enabled"))
        status_s = (
            tr(lang, f"開啟（{cur_time} HKT）", f"Enabled ({cur_time} HKT)")
            if enabled
            else tr(lang, "關閉", "Off")
        )
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"🔔 **每晚定時私訊明天課表**：目前狀態 `{status_s}`。\n"
                "開啟後機器人僅在**明天要上課時**自動私訊提醒（週末與假期前一晚自動靜音不打擾），再也不怕漏帶體育服或書本！",
                f"🔔 **Nightly Next-Day Timetable DM**: Currently `{status_s}`.\n"
                "When enabled, the bot DMs you **only on evenings before a school day** (automatically quiet before weekends & holidays)!",
            ),
            embed=None,
            view=DmPushSettingsView(self.db, self.cooldowns, self.user_id, setup=self.setup),
        )

    async def _on_quick_redeem(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            ShareCodeRedeemModal(self.db, self.cooldowns, self.user_id, lang_override=self.lang, setup=self.setup)
        )

    async def _on_open_more_hub(self, interaction: discord.Interaction) -> None:
        user = self.db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        has_timetable = bool(user and any((user.get("cycle_days") or {}).values()))
        content = (
            tr(
                lang,
                "🔗 **同班分享與資料管理**：10 秒輸入／生成同班分享碼、分享本機器人、匯出 JSON 備份，或隨時清除你的個人資料：",
                "🔗 **Share & Data Management**: Redeem/create class share codes, share this bot, export JSON backup, or delete your data:",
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
            view=MoreMenuView(self.db, self.cooldowns, self.user_id, setup=self.setup),
        )

    async def _on_open_language(self, interaction: discord.Interaction) -> None:
        lang = self._ensure_first_click_lang()
        await interaction.response.edit_message(
            content=tr(
                lang,
                "🌐 **切換介面語言 / Switch Interface Language**：\n請選擇你偏好的顯示語言（繁體中文／简体中文／English）：",
                "🌐 **Switch Interface Language / 切換介面語言**:\nChoose your preferred language (繁體中文 / 简体中文 / English):",
            ),
            embed=None,
            view=LanguagePickerView(self.db, self.cooldowns, self.user_id, setup=self.setup),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await handle_ui_error(self.db, interaction, error, source="SetupDashboardView")


# Implementations refer to their sibling types without importing the public entry.
_SCREEN_TYPES = MappingProxyType({
    _ui_lesson_editor.AddLessonModal: AddLessonModal,
    _ui_calendar_library.CalendarLibraryView: CalendarLibraryView,
    _ui_calendar_menu.CalendarMenuView: CalendarMenuView,
    _ui_calendar_library.CalendarSearchModal: CalendarSearchModal,
    _ui_calendar_library.CalendarSnapshotPickerView: CalendarSnapshotPickerView,
    _ui_calibration.CalibrationModal: CalibrationModal,
    _ui_calibration.CalibrationView: CalibrationView,
    _ui_sharing.ConfirmDeleteView: ConfirmDeleteView,
    _ui_lesson_editor.EditDayTipModal: EditDayTipModal,
    _ui_lesson_editor.EditLessonDetailModal: EditLessonDetailModal,
    _ui_calibration.EditOfflineEventsModal: EditOfflineEventsModal,
    _ui_lesson_editor.EditTimetableView: EditTimetableView,
    _ui_timetable_import.ElectivePickerView: ElectivePickerView,
    _ui_sharing.MoreMenuView: MoreMenuView,
    _ui_calendar_forms.OddEvenCalendarModal: OddEvenCalendarModal,
    _ui_calendar_forms.OfflineCalendarModal: OfflineCalendarModal,
    _ui_timetable_import.PasteAiJsonModal: PasteAiJsonModal,
    _ui_calendar_library.PasteCalendarJsonModal: PasteCalendarJsonModal,
    _ui_sharing.ShareBotView: ShareBotView,
    _ui_timetable_import.ShareCodeRedeemModal: ShareCodeRedeemModal,
    _ui_calendar_library.SnapshotPreviewConfirmView: SnapshotPreviewConfirmView,
    _ui_calendar_library.UploadCalendarJsonModal: UploadCalendarJsonModal,
    _ui_calendar_menu.WebsiteIcsModal: WebsiteIcsModal,
    _ui_calendar_forms.WeeklyCalendarModal: WeeklyCalendarModal,
})


def _make_view(view: type, *args: Any, **kwargs: Any) -> Any:
    return _SCREEN_TYPES[view](*args, **kwargs)


DEFAULT_SETUP = SetupDependencies(
    make_view=_make_view,
    dashboard_view=SetupDashboardView,
    timetable_view=TimetableMenuView,
    local_now=lambda: get_local_now(),
    pdf_parser=lambda data: parse_timetable_pdf(data),
    discover=lambda url: discover_school_ics(url),
    refresh=lambda db, key, **options: sync_school_calendar(db, key, **options),
)
