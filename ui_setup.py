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
import hashlib
import io
import json
import logging
import re
import secrets
import threading
from datetime import date
from typing import Any

import discord

_LOGGER = logging.getLogger(__name__)

from calendar_parser import (
    CALENDAR_AI_CONVERSION_PROMPT,
    get_calendar_ai_conversion_prompt,
    validate_calendar_json_with_weekday_crosscheck,
)
from class_sync_service import _migrate_personal_lesson_edits, strip_personal_template_fields
from db import CooldownManager, TimetableDB, atomic, infer_academic_year
from hk_holidays import (
    build_auto_day_reminders,
    get_default_bell_schedule,
    lookup_subject_meta,
    merge_subject_metadata,
    matches_auto_tip,
)
from i18n import LANGUAGE_LABELS, normalize_lang, to_zh_hans, tr
from schedule_engine import (
    calibration_cycle_length,
    DEFAULT_CONFIG_PATH,
    build_user_schedule_payload,
    discover_school_ics,
    expand_date_ranges,
    format_date_spans,
    format_cycle_slot_label,
    get_local_now,
    make_school_key,
    normalize_week_parity,
    parse_date_ranges_text,
    parse_flexible_date,
    sync_school_calendar,
)
from ssrf_guard import FetchBlockedError, SSRFBlockedError
from timetable_parser import (
    AI_CONVERSION_PROMPT,
    MAX_PDF_BYTES,
    _normalize_group_key,
    build_bell_schedule_from_periods,
    build_elective_option_entries,
    format_bell_periods_text,
    get_ai_conversion_prompt,
    match_elective_choices,
    parse_ai_json_timetable,
    parse_bell_periods_text,
    parse_timetable_pdf,
    resolve_template_with_electives,
)
from ui_embeds import build_setup_dashboard_embed, build_timetable_embed
from ui_setup_common import (
    _OneShotConfirmation,
    _OwnerScopedModal,
    _OwnerScopedSubMenu,
    _ProfileChangeModal,
    StaleProfileError,
    current_profile,
    timetable_revision,
    decode_json_attachment,
    _dashboard_for_user,
    _user_lang,
    build_bot_share_links,
    build_share_bot_payload,
    clamp_content,
    edit_or_send_modal_response,
    editor_context,
    error_location,
    handle_ui_error,
    is_bot_dm,
    reject_stale_edit,
    resolve_interaction_client_id,
)
from ui_setup_editors import (
    AddLessonModal,
    CustomBellModal,
    EditDayTipModal,
    EditLessonDetailModal,
    EditTimetableView,
    _build_day_editor_embed,
    _editor_day_list_and_mode,
    _normalize_subject_code,
    build_user_backup_json,
)
from ui_setup_library import (
    CalendarLibraryView,
    CalendarSearchModal,
    CalendarSnapshotPickerView,
    PasteCalendarJsonModal,
    SnapshotPreviewConfirmView,
    UploadCalendarJsonModal,
    build_snapshot_preview_text,
)

MAX_JSON_BYTES = 512 * 1024  # 512 KB


def load_example_template() -> dict[str, Any]:
    raw = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
    school = raw.get("school") or {}
    student = raw.get("student") or {}
    return {
        "school": school,
        "class_name": student.get("class_name", "4A"),
        "homeroom": student.get("homeroom", "R301"),
        "electives_summary": student.get("electives_summary", ""),
        "cycle_length": len(raw.get("cycle_days") or {}) or 6,
        "bell_schedule": raw.get("bell_schedule") or get_default_bell_schedule("hk_7p"),
        "subjects": raw.get("subjects") or {},
        "elective_groups": raw.get("elective_groups") or {},
        "grid": raw.get("grid") or raw.get("cycle_days") or {},
        "day_tips": {},
        "source_track": "demo",
    }


def _user_has_timetable(user: dict[str, Any] | None) -> bool:
    return bool(
        user
        and (
            any((user.get("cycle_days") or {}).values())
            or any(((user.get("raw_class_template") or {}).get("grid") or {}).values())
        )
    )


def _localize_modal_err(err_msg: str, lang: str) -> str:
    s = str(err_msg or "")
    norm = normalize_lang(lang)
    if norm == "en":
        if "超過 180 天" in s:
            return "Date range exceeds 180 days — please check the year."
        if "日期區間" in s:
            return "Invalid date range (use `YYYY-MM-DD..YYYY-MM-DD`)."
        if "未能識別日期格式" in s:
            return "Unrecognized date format (use `YYYY-MM-DD` or `YYYY-MM-DD..YYYY-MM-DD`)."
        if "單雙周" in s or "Week A" in s and any("\u4e00" <= ch <= "\u9fff" for ch in s):
            return "Please enter `Week A`, `Week B`, `Odd`, or `Even`."
        if any("\u4e00" <= ch <= "\u9fff" for ch in s):
            return "Invalid input format. Please use `YYYY-MM-DD` (or `YYYY-MM-DD..YYYY-MM-DD`) and valid day numbers."
        return s
    if norm == "zh-Hans":
        return to_zh_hans(s)
    return s


def can_try_demo(user: dict[str, Any] | None) -> bool:
    return not user or not (
        user.get("school_key") or user.get("managed_class_id") or user.get("calibration")
        or _user_has_timetable(user)
    )


@atomic
def apply_demo_profile(
    db: TimetableDB, user_id: str, *, language: str | None = None, expected_revision: bytes | None = None,
) -> dict[str, Any]:
    """Only load a trial into an unconfigured profile, even after a delayed click."""
    user = db.get_user(user_id)
    if not can_try_demo(user) or (expected_revision is not None and timetable_revision(user) != expected_revision):
        raise StaleProfileError
    if user and user.get("language"):
        language = None
    demo = load_example_template()
    school_key = "demo-example-school"
    # Keep the shared demo school anchored stably instead of shifting it on every trial click
    if db.get_school(school_key) is None:
        db.upsert_school(
            school_key=school_key,
            name=demo["school"].get("name", "Example Secondary School"),
            short_name=demo["school"].get("short_name", "ESS"),
            calendar_mode="offline",
            cycle_length=demo["cycle_length"],
            offline_config={
                "cycle_length": demo["cycle_length"],
                "anchor_date": "2026-09-01",
                "anchor_day": 1,
                "use_hk_holidays": True,
                "school_weekdays": [0, 1, 2, 3, 4],
                "holidays": [],
                "exams": [],
                "compressed": [],
            },
        )
    resolved = resolve_template_with_electives(
        demo,
        (
            demo_sel := {
                g: entries[0]["option_id"]
                for g, opts in (demo.get("elective_groups") or {}).items()
                if (entries := build_elective_option_entries(opts))
            }
        ),
    )
    return db.upsert_user(
        user_id,
        school_key=school_key,
        class_name=resolved["class_name"],
        homeroom=resolved["homeroom"],
        electives_summary=resolved["electives_summary"],
        bell_schedule=resolved["bell_schedule"],
        subjects=resolved["subjects"],
        cycle_days=resolved["cycle_days"],
        raw_class_template={**demo, "selected_electives": demo_sel},
        day_tips=resolved["day_tips"],
        clear_calibration=True,
        language=language,
    )


@atomic
def apply_template_to_user(
    db: TimetableDB,
    user_id: str,
    template: dict[str, Any],
    *,
    school_key: str | None = None,
    default_language: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """
    Save an imported template to user profile.
    If template contains elective_groups, pre-selects first options cleanly and
    returns (user_record, needs_elective_picker=True).
    """
    existing = db.get_user(user_id)
    if existing and existing.get("managed_class_id"):
        # A fresh personal import replaces a subscription. Managers keep their
        # membership so they can preview their draft and publish it separately.
        db.leave_managed_class(user_id)
    existing_school = (existing or {}).get("school_key")
    target_school = school_key if school_key is not None else existing_school
    school_changed = (target_school or None) != existing_school
    elective_groups: dict[str, list[dict[str, str]]] = template.get("elective_groups") or {}

    if elective_groups:
        default_sel = match_elective_choices(elective_groups, None if school_changed else existing)
        for group, value in (template.get("selected_electives") or {}).items():
            if group in elective_groups and value in {
                e["option_id"] for e in build_elective_option_entries(elective_groups[group])
            }:
                default_sel[group] = value
        resolved = resolve_template_with_electives(template, default_sel)
        stored_template = {**template, "selected_electives": default_sel, "import_nonce": secrets.token_hex(6)}
        needs_picker = bool(default_sel)
    else:
        resolved = resolve_template_with_electives(template, {})
        stored_template = {**template, "import_nonce": secrets.token_hex(6)}
        needs_picker = False

    merged_tips = dict(resolved["day_tips"])
    if existing and not school_changed:
        explicit_tpl_tips = {
            str(k): str(v).strip()
            for k, v in (template.get("day_tips") or {}).items()
            if str(v or "").strip()
        }
        old_days = existing.get("cycle_days") or {}
        for dk, old_tip in (existing.get("day_tips") or {}).items():
            dk_s = str(dk)
            tip_clean = str(old_tip or "").strip()
            if not tip_clean or dk_s in explicit_tpl_tips:
                continue
            if not matches_auto_tip(tip_clean, old_days.get(dk_s) or []):
                merged_tips[dk_s] = tip_clean

    existing_bell = (existing or {}).get("bell_schedule") or {}
    new_bell = resolved["bell_schedule"]
    if template.get("bell_from_source") or not existing_bell or school_changed:
        keep_bell = dict(new_bell)
        if (
            not school_changed and not template.get("clear_compressed")
            and not (keep_bell.get("compressed") or {}).get("periods")
            and (existing_bell.get("compressed") or {}).get("periods")
        ):
            keep_bell["compressed"] = existing_bell["compressed"]
    else:
        keep_bell = existing_bell

    user_rec = db.upsert_user(
        user_id,
        school_key=target_school,
        class_name=resolved["class_name"],
        homeroom=resolved["homeroom"],
        electives_summary=resolved["electives_summary"],
        bell_schedule=keep_bell,
        subjects=resolved["subjects"],
        cycle_days=resolved["cycle_days"],
        raw_class_template=stored_template,
        day_tips=merged_tips,
        clear_calibration=school_changed,
        language=(default_language if (existing is None and default_language) else None),
    )
    return user_rec, needs_picker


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
        await interaction.response.defer()


class ElectivePickerView(discord.ui.View):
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

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary, row=4)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.page = max(0, self.page - 1)
        self._show_page()
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary, row=4)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.page = min(len(self.pages) - 1, self.page + 1)
        self._show_page()
        await interaction.response.edit_message(view=self)

    @staticmethod
    def _profile_state(user: dict[str, Any] | None) -> tuple[Any, ...]:
        # Language, reminders and notification settings may safely change while the picker is open.
        return tuple((user or {}).get(k) for k in (
            "school_key", "managed_class_id", "synced_class_version", "raw_class_template", "cycle_days"
        ))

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
        with self.db.transaction():
            existing = self.db.get_user(self.user_id)
            stale = existing is None or self._profile_state(existing) != self._source
            if not stale:
                resolved = self._save_selection(existing)
        if stale:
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
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )

    def _save_selection(self, existing: dict[str, Any]) -> dict[str, Any]:
        # Preserve import_nonce and still-valid personal_lesson_edits from the verified stored template
        existing_tpl = (existing or {}).get("raw_class_template") or {}
        base_tpl = dict(self.template)
        if existing_tpl.get("import_nonce") and "import_nonce" not in base_tpl:
            base_tpl["import_nonce"] = existing_tpl["import_nonce"]
        filtered_edits = _migrate_personal_lesson_edits(existing, base_tpl, self.selected)
        if filtered_edits:
            base_tpl["personal_lesson_edits"] = filtered_edits
        else:
            base_tpl.pop("personal_lesson_edits", None)
        # A reminder cleared since import must not come back from the old grid.
        resolved = resolve_template_with_electives({**base_tpl, "day_tips": {}}, self.selected)
        keep_bell = (existing or {}).get("bell_schedule") or resolved["bell_schedule"]
        merged_tips = dict(resolved["day_tips"])
        if existing:
            old_days = existing.get("cycle_days") or {}
            for dk, old_tip in (existing.get("day_tips") or {}).items():
                tip_clean = str(old_tip or "").strip()
                if not tip_clean:
                    continue
                if not matches_auto_tip(tip_clean, old_days.get(str(dk)) or []):
                    merged_tips[str(dk)] = tip_clean
        stored_tpl = {**base_tpl, "selected_electives": dict(self.selected)}
        self.db.upsert_user(
            self.user_id,
            class_name=resolved["class_name"],
            homeroom=resolved["homeroom"],
            electives_summary=resolved["electives_summary"],
            bell_schedule=keep_bell,
            subjects=resolved["subjects"],
            cycle_days=resolved["cycle_days"],
            raw_class_template=stored_tpl,
            day_tips=merged_tips,
        )
        return resolved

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
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await handle_ui_error(self.db, interaction, error, source="ElectivePickerView")


async def _finish_deferred_response(
    interaction: discord.Interaction,
    *,
    content: str | None = None,
    embed: discord.Embed | None = None,
    view: discord.ui.View | None = None,
) -> None:
    """Complete a deferred interaction in-place, falling back to followup on HTTPException."""
    safe_content = clamp_content(content) if content is not None else None
    try:
        await interaction.edit_original_response(content=safe_content, embed=embed, view=view)
    except discord.HTTPException:
        kwargs: dict[str, Any] = {
            "content": safe_content or "",
            "ephemeral": not is_bot_dm(interaction),
        }
        if embed is not None:
            kwargs["embed"] = embed
        if view is not None:
            kwargs["view"] = view
        await interaction.followup.send(**kwargs)


# ==================== Modals ====================


class WebsiteIcsModal(_ProfileChangeModal):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(
            db=db, user_id=user_id,
            title=tr(lang, "🌐 自動探測學校官網校曆 (.ics)", "🌐 Auto-Detect School Calendar (.ics)")[:45]
        )
        self.cooldowns = cooldowns
        self.lang = lang

        self.url_input = discord.ui.TextInput(
            placeholder=tr(
                lang,
                "例如：yourschool.edu.hk 或 https://www.yourschool.edu.hk/calendar",
                "e.g. yourschool.edu.hk or https://www.yourschool.edu.hk/calendar",
            ),
            required=True,
            max_length=500,
        )
        self.school_name_input = discord.ui.TextInput(
            placeholder=tr(
                lang,
                "例如：ABCSS（留空自動從網頁讀取）",
                "e.g. ABCSS (leave blank to auto-detect)",
            ),
            required=False,
            max_length=40,
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "學校官網網址或公開 .ics（可省略 https://）", "School Website URL or Public .ics Feed")[:45],
                component=self.url_input,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "學校簡稱（選填，顯示在卡片頂部）", "School Short Name (Optional)")[:45],
                component=self.school_name_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        wait_s = self.cooldowns.check_and_touch(self.user_id, "ics_discover", 15.0)
        if wait_s > 0:
            await interaction.response.send_message(
                tr(
                    lang,
                    f"⏳ 請稍候 `{wait_s}` 秒後再探測網址（保護學校官網流量）。",
                    f"⏳ Please wait `{wait_s}`s before probing again.",
                ),
                ephemeral=True,
            )
            return

        await interaction.response.defer()
        raw_url = self.url_input.value.strip()
        custom_name = self.school_name_input.value.strip()
        try:
            info = await asyncio.to_thread(discover_school_ics, raw_url)
        except (SSRFBlockedError, FetchBlockedError, ValueError) as err:
            err_txt = str(err)
            if err_txt.startswith("已找到貴校官網的 PDF 校曆"):
                header = tr(lang, "📄 **已找到貴校官網的 PDF 校曆**", "📄 **Found School PDF Calendar**")
            elif err_txt.startswith("已找到貴校校曆網頁"):
                header = tr(lang, "🌐 **已找到貴校校曆網頁（非 `.ics` 訂閱源）**", "🌐 **Found Calendar Webpage (Not an `.ics` feed)**")
            elif err_txt.startswith("已成功讀取"):
                header = tr(lang, "ℹ️ **已連線貴校日曆，但未能自動辨識循環周**", "ℹ️ **Connected to calendar, but no cycle days detected**")
            else:
                header = tr(lang, "⚠️ **未能自動綁定該校曆源**", "⚠️ **Could not auto-bind this calendar source**")
            disp_err = to_zh_hans(err_txt) if lang == "zh-Hans" else err_txt
            await _finish_deferred_response(
                interaction,
                content=tr(
                    lang,
                    f"{header}：\n{disp_err}\n\n👇 可點下方 **「📆 離線循環」**、**「🏫 小學固定週」**、**「🗓️ 單雙周」** 或 **「🏫 校曆庫」** 繼續設定：",
                    f"{header}:\n{disp_err}\n\n👇 Tap **`📆 Cycle Day`**, **`🏫 Weekly`**, **`🗓️ Odd/Even`**, or **`🏫 Cal Lib`** below to continue:",
                ),
                embed=None,
                view=CalendarMenuView(self.db, self.cooldowns, self.user_id, force_bind=True),
            )
            return
        except Exception as err:
            err_id = f"ERR-{secrets.token_hex(2).upper()}"
            _LOGGER.error("[%s] WebsiteIcsModal probe failed (%s) %s", err_id, type(err).__name__, error_location(err))
            await _finish_deferred_response(
                interaction,
                content=tr(
                    lang,
                    f"⚠️ **探測校曆時發生暫時性錯誤**（追蹤碼 `{err_id}`），請稍後重試。\n👇 建議點下方 **「📆 離線循環」** 或 **「🏫 校曆庫」**：",
                    f"⚠️ **Temporary error probing calendar** (Ref `{err_id}`).\n👇 Try **`📆 Cycle Day`**, **`🏫 Weekly`**, or **`🏫 Cal Lib`** below:",
                ),
                embed=None,
                view=CalendarMenuView(self.db, self.cooldowns, self.user_id, force_bind=True),
            )
            return

        try:
            with current_profile(self.db, self.user_id, self._revision):
                self._bind_school(info, custom_name)
        except StaleProfileError:
            await _finish_deferred_response(
                interaction, content=tr(lang, "⚠️ 課表已變更，請重新開啟 `/setup` 再綁定。",
                                        "⚠️ Timetable changed. Reopen `/setup` to bind the calendar."),
                view=CalendarMenuView(self.db, self.cooldowns, self.user_id),
            )
            return
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await _finish_deferred_response(
            interaction,
            content=tr(
                lang,
                f"✅ **成功綁定學校公開校曆！** 已自動抓回 `{info['cycle_days_count']}` 天循環日（Day 1–{info['cycle_length']}）與 `{info['events_count']}` 條活動。",
                f"✅ **School `.ics` calendar bound!** Fetched `{info['cycle_days_count']}` cycle days (Day 1–{info['cycle_length']}) & `{info['events_count']}` events.",
            ),
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )

    def _bind_school(self, info: dict[str, Any], custom_name: str) -> None:
        target_key = info["school_key"]
        existing_sch = self.db.get_school(target_key)
        # Never let a user binding overwrite or re-mode a shared/directory school with changed feed URLs
        failed_urls = set(info.get("failed_probe_urls") or [])
        empty_urls = set(info.get("empty_probe_urls") or [])
        if existing_sch is not None:
            ex_cyc = (existing_sch.get("cycle_ics_url") or "").strip()
            ex_ev = (existing_sch.get("events_ics_url") or "").strip()
            ex_mode_chk = existing_sch.get("calendar_mode") or "ics"
            new_cyc = (info.get("cycle_ics_url") or "").strip()
            new_ev = (info.get("events_ics_url") or "").strip()
            prev_ev_failed_chk = bool(
                ex_ev
                and new_cyc == ex_cyc
                and (ex_ev in failed_urls or (not new_ev and info.get("events_probe_failed")))
            )
            effective_cyc = new_cyc or ex_cyc
            effective_ev = ex_ev if prev_ev_failed_chk else (new_ev or ex_ev)
            cycle_conflict = bool(ex_cyc and new_cyc and ex_cyc != new_cyc)
            is_shared = self.db.is_school_shared_or_directory(target_key, exclude_user_id=self.user_id)
            shared_feed_change = is_shared and (
                (effective_cyc, effective_ev) != (ex_cyc, ex_ev)
                or (bool(new_cyc) and ex_mode_chk not in ("ics", "hybrid"))
            )
            if cycle_conflict or shared_feed_change:
                pair_digest = hashlib.sha256(
                    json.dumps([new_cyc, new_ev], ensure_ascii=False).encode("utf-8")
                ).hexdigest()[:12]
                target_key = "usr-" + pair_digest
                existing_sch = self.db.get_school(target_key)
                if existing_sch is not None and (
                    (existing_sch.get("cycle_ics_url") or "").strip() != new_cyc
                    or (existing_sch.get("events_ics_url") or "").strip() != new_ev
                ):
                    target_key = f"usr-{secrets.token_hex(6)}"
                    existing_sch = None

        next_ext_events: Any
        last_err = "partial_rrule_unsupported" if info.get("has_incomplete_rrule") else ""
        if existing_sch is not None:
            display_name = existing_sch.get("name") or custom_name or info["name_hint"]
            short_name = existing_sch.get("short_name") or custom_name or display_name[:18]
            off_cfg_to_save = dict(existing_sch.get("offline_config") or {})
            cal_page_url = existing_sch.get("calendar_page_url") or info["calendar_page_url"]
            ex_cyc_cur = (existing_sch.get("cycle_ics_url") or "").strip()
            ex_ev_cur = (existing_sch.get("events_ics_url") or "").strip()
            cyc_url = info["cycle_ics_url"] or ex_cyc_cur
            prev_ev_failed = bool(
                ex_ev_cur
                and cyc_url == ex_cyc_cur
                and (ex_ev_cur in failed_urls or (not info["events_ics_url"] and info.get("events_probe_failed")))
            )
            prev_ev_confirmed_empty = bool(
                ex_ev_cur and cyc_url == ex_cyc_cur and ex_ev_cur in empty_urls
            )
            ev_url = (
                ex_ev_cur
                if (prev_ev_failed or prev_ev_confirmed_empty)
                else (info["events_ics_url"] or ex_ev_cur)
            )
            saved_cycle_len = max(int(info["cycle_length"] or 0), int(existing_sch.get("cycle_length") or 0)) or 6
            ex_mode = existing_sch.get("calendar_mode") or "ics"
            if ex_mode == "hybrid":
                saved_mode = "hybrid"
            elif not info["cycle_ics_url"] and ex_mode in ("offline", "odd_even", "weekly"):
                saved_mode = ex_mode
            else:
                saved_mode = "ics" if cyc_url else ex_mode
            # Prefer isolated external events cache when retaining an existing events_ics_url
            new_evs = list(info["event_ranges"] or [])
            inline_evs = list(
                info["inline_event_ranges"] if "inline_event_ranges" in info else new_evs
            )
            if prev_ev_confirmed_empty:
                merged_events = inline_evs
                next_ext_events = []
            elif prev_ev_failed or (
                ex_ev_cur and not info["events_ics_url"] and cyc_url == ex_cyc_cur
            ):
                cached_ext = existing_sch.get("cache_external_events")
                existing_evs = list(cached_ext) if cached_ext is not None else []
                seen_ev_keys = {(e.get("start"), e.get("end"), e.get("summary")) for e in existing_evs}
                base_cycle_evs = inline_evs if prev_ev_failed else new_evs
                merged_events = existing_evs + [
                    e for e in base_cycle_evs if (e.get("start"), e.get("end"), e.get("summary")) not in seen_ev_keys
                ]
                next_ext_events = cached_ext
                if prev_ev_failed or info.get("events_probe_failed") or cached_ext is None:
                    last_err = "events_feed_unavailable"
            else:
                merged_events = new_evs
                next_ext_events = (
                    list(info["external_events"])
                    if "external_events" in info
                    else (None if ev_url else [])
                )
        else:
            display_name = custom_name or info["name_hint"]
            short_name = custom_name or display_name[:18]
            off_cfg_to_save = {"user_submitted_ics": True}
            cal_page_url = info["calendar_page_url"]
            cyc_url = info["cycle_ics_url"]
            ev_url = info["events_ics_url"]
            saved_cycle_len = info["cycle_length"]
            saved_mode = "ics"
            merged_events = info["event_ranges"]
            next_ext_events = (
                list(info["external_events"])
                if "external_events" in info
                else (None if ev_url else [])
            )
        school = self.db.upsert_school(
            school_key=target_key,
            name=display_name,
            short_name=short_name,
            calendar_mode=saved_mode,
            calendar_page_url=cal_page_url,
            cycle_ics_url=cyc_url,
            events_ics_url=ev_url,
            cycle_length=saved_cycle_len,
            offline_config=off_cfg_to_save,
        )
        self.db.update_school_cache(
            target_key,
            cycle_days=info["cycle_days"] or (existing_sch.get("cache_cycle_days") if existing_sch else {}) or {},
            event_ranges=merged_events,
            synced_at_ts=get_local_now().timestamp(),
            synced_at_local=get_local_now().strftime("%Y-%m-%d %H:%M HKT"),
            last_error=last_err,
            external_events=next_ext_events,
        )
        self.db.leave_managed_class(self.user_id)
        self.db.upsert_user(self.user_id, school_key=school["school_key"], clear_calibration=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="WebsiteIcsModal")


class OfflineCalendarModal(_ProfileChangeModal):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(
            db=db, user_id=user_id,
            title=tr(lang, "📆 離線循環周設定（無需官網 .ics）", "📆 Offline Cycle Day Setup")[:45]
        )
        self.cooldowns = cooldowns
        self.lang = lang
        today_iso = get_local_now().date().isoformat()

        self.school_name = discord.ui.TextInput(
            placeholder=tr(lang, "例如：My Secondary School / MSS", "e.g. My Secondary School / MSS"),
            required=True,
            max_length=50,
        )
        self.cycle_len = discord.ui.TextInput(
            default="6",
            required=True,
            max_length=10,
        )
        self.anchor_info = discord.ui.TextInput(
            placeholder=tr(
                lang,
                f"例如：{today_iso} Day 1  或只填  Day 3",
                f"e.g. {today_iso} Day 1  or just  Day 3",
            ),
            required=True,
            max_length=30,
        )
        self.hk_holidays = discord.ui.TextInput(
            default=tr(lang, "是", "Yes"),
            required=True,
            max_length=5,
        )
        self.custom_holidays = discord.ui.TextInput(
            placeholder=tr(
                lang,
                "例如：2026-12-21..2027-01-01 聖誕假期, 2027-02-02 旅行日",
                "e.g. 2026-12-21..2027-01-01 Christmas, 2027-02-02 School Picnic",
            ),
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=500,
        )
        self.add_item(discord.ui.Label(text=tr(lang, "學校名稱或簡稱", "School Name / Short Name")[:45], component=self.school_name))
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "循環總天數（如 Day 1–6 填 6，1–7 填 7）", "Cycle Length (e.g. 6 for Day 1–6)")[:45],
                component=self.cycle_len,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "校準基準（YYYY-MM-DD DayX 或 Day X）", "Anchor Date (YYYY-MM-DD DayX or Day X)")[:45],
                component=self.anchor_info,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "自動套用香港法定公眾假期？（是／否）", "Apply HK Public Holidays? (Yes / No)")[:45],
                component=self.hk_holidays,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "額外學校假期／考試日（選填，逗號分隔）", "Extra School Holidays (Optional)")[:45],
                component=self.custom_holidays,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        try:
            m_cl = re.fullmatch(r"(?:day\s*1\s*[-–~至]\s*)?(\d{1,2})\s*[天日]?", self.cycle_len.value.strip(), re.I)
            if not m_cl:
                raise ValueError(
                    tr(
                        lang,
                        "循環天數請填 2 到 14 之間的數字（例如 `6`）。",
                        "Cycle length must be an integer between 2 and 14 (e.g. `6`).",
                    )
                )
            c_len = int(m_cl.group(1))
            if not (2 <= c_len <= 14):
                raise ValueError(tr(lang, "循環天數必須介於 2 到 14 之間。", "Cycle length must be between 2 and 14."))

            raw_anchor = self.anchor_info.value.strip()
            m_full = re.match(r"^(\d{4}[-/]\d{1,2}[-/]\d{1,2})\s*(?:cycle\s*day\s*|day\s*|d\s*|第)?(\d{1,2})\s*[日天]?$", raw_anchor, re.I)
            m_day_only = re.match(r"^(?:cycle\s*day\s*|day\s*|d\s*|第)?(\d{1,2})\s*[日天]?$", raw_anchor, re.I)
            if m_full:
                anchor_d = parse_flexible_date(m_full.group(1)).isoformat()
                anchor_day = int(m_full.group(2))
            elif m_day_only:
                anchor_d = get_local_now().date().isoformat()
                anchor_day = int(m_day_only.group(1))
            else:
                raise ValueError(
                    tr(
                        lang,
                        "校準基準格式請填 `YYYY-MM-DD DayX` 或只填 `Day X`（例如 `Day 3`）。",
                        "Use `YYYY-MM-DD DayX` or just `Day X` (e.g. `Day 3`).",
                    )
                )

            if not (1 <= anchor_day <= c_len):
                raise ValueError(
                    tr(lang, f"基準 Day 必須介於 1 到 {c_len} 之間。", f"Anchor Day must be between 1 and {c_len}.")
                )

            holidays_list = parse_date_ranges_text(
                self.custom_holidays.value,
                default_label=tr(lang, "學校假期", "School Holiday"),
                strict=True,
            )
        except ValueError as err:
            err_l = _localize_modal_err(str(err), lang)
            await interaction.response.send_message(
                tr(lang, f"⚠️ 輸入格式有誤：{err_l}", f"⚠️ Invalid input: {err_l}"),
                ephemeral=True,
            )
            return

        use_hk = self.hk_holidays.value.strip().lower() in ("是", "y", "yes", "true", "1", "對", "对")
        s_name = self.school_name.value.strip()
        try:
            with current_profile(self.db, self.user_id, self._revision):
                school_key = f"offline-{secrets.token_hex(6)}"

                self.db.upsert_school(
                    school_key=school_key,
                    name=s_name,
                    short_name=s_name[:18],
                    calendar_mode="offline",
                    cycle_length=c_len,
                    offline_config={
                        "cycle_length": c_len,
                        "anchor_date": anchor_d,
                        "anchor_day": anchor_day,
                        "use_hk_holidays": use_hk,
                        "school_weekdays": [0, 1, 2, 3, 4],
                        "holidays": holidays_list,
                        "exams": [],
                        "compressed": [],
                    },
                )
                self.db.leave_managed_class(self.user_id)
                self.db.upsert_user(self.user_id, school_key=school_key, clear_calibration=True)
        except StaleProfileError:
            await reject_stale_edit(interaction, lang)
            return
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await edit_or_send_modal_response(
            interaction,
            content=tr(
                lang,
                f"✅ **離線循環周已設定完成！**（{s_name} · Day 1–{c_len} · 基準 `{anchor_d} = Day {anchor_day}`）",
                f"✅ **Offline Cycle Calendar saved!** ({s_name} · Day 1–{c_len} · Anchor `{anchor_d} = Day {anchor_day}`)",
            ),
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="OfflineCalendarModal")


class OddEvenCalendarModal(_ProfileChangeModal):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(
            db=db, user_id=user_id,
            title=tr(lang, "🗓️ 固定單雙周設定（Week A / Week B）", "🗓️ Fixed Odd/Even Week (Week A / B)")[:45]
        )
        self.cooldowns = cooldowns
        self.lang = lang
        today_iso = get_local_now().date().isoformat()

        self.school_name = discord.ui.TextInput(
            placeholder=tr(lang, "例如：Example Secondary School / ESS", "e.g. Example Secondary School / ESS"),
            required=True,
            max_length=50,
        )
        self.anchor_info = discord.ui.TextInput(
            placeholder=tr(
                lang,
                f"例如：{today_iso} Week A  或只填  Week B",
                f"e.g. {today_iso} Week A  or just  Week B",
            ),
            required=True,
            max_length=30,
        )
        self.hk_holidays = discord.ui.TextInput(
            default=tr(lang, "是", "Yes"),
            required=True,
            max_length=5,
        )
        self.custom_holidays = discord.ui.TextInput(
            placeholder=tr(
                lang,
                "例如：2026-12-21..2027-01-01 聖誕假期",
                "e.g. 2026-12-21..2027-01-01 Christmas Holiday",
            ),
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=500,
        )
        self.add_item(discord.ui.Label(text=tr(lang, "學校名稱或簡稱", "School Name / Short Name")[:45], component=self.school_name))
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "單雙周基準（YYYY-MM-DD Week A 或 Week A）", "Anchor Week (YYYY-MM-DD Week A or Week A)")[:45],
                component=self.anchor_info,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "自動套用香港法定公眾假期？（是／否）", "Apply HK Public Holidays? (Yes / No)")[:45],
                component=self.hk_holidays,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "額外學校假期／考試日（選填，逗號分隔）", "Extra School Holidays (Optional)")[:45],
                component=self.custom_holidays,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        try:
            raw_anchor = self.anchor_info.value.strip()
            m_full = re.match(
                r"^(\d{4}[-/]\d{1,2}[-/]\d{1,2})\s*(.+)$",
                raw_anchor,
                re.I,
            )
            if m_full:
                anchor_d = parse_flexible_date(m_full.group(1)).isoformat()
                anchor_week = normalize_week_parity(m_full.group(2))
            else:
                anchor_d = get_local_now().date().isoformat()
                anchor_week = normalize_week_parity(raw_anchor)

            holidays_list = parse_date_ranges_text(
                self.custom_holidays.value,
                default_label=tr(lang, "學校假期", "School Holiday"),
                strict=True,
            )
        except ValueError as err:
            err_l = _localize_modal_err(str(err), lang)
            await interaction.response.send_message(
                tr(lang, f"⚠️ 輸入格式有誤：{err_l}", f"⚠️ Invalid input: {err_l}"),
                ephemeral=True,
            )
            return

        use_hk = self.hk_holidays.value.strip().lower() in ("是", "y", "yes", "true", "1", "對", "对")
        s_name = self.school_name.value.strip()
        try:
            with current_profile(self.db, self.user_id, self._revision):
                school_key = f"oddeven-{secrets.token_hex(6)}"

                self.db.upsert_school(
                    school_key=school_key,
                    name=s_name,
                    short_name=s_name[:18],
                    calendar_mode="odd_even",
                    cycle_length=10,
                    offline_config={
                        "calendar_mode": "odd_even",
                        "cycle_length": 10,
                        "anchor_date": anchor_d,
                        "anchor_week": anchor_week,
                        "use_hk_holidays": use_hk,
                        "school_weekdays": [0, 1, 2, 3, 4],
                        "holidays": holidays_list,
                        "exams": [],
                        "compressed": [],
                    },
                )
                self.db.leave_managed_class(self.user_id)
                self.db.upsert_user(self.user_id, school_key=school_key, clear_calibration=True)
        except StaleProfileError:
            await reject_stale_edit(interaction, lang)
            return
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await edit_or_send_modal_response(
            interaction,
            content=tr(
                lang,
                f"✅ **固定單雙周已設定完成！**（{s_name} · 基準 `{anchor_d} = Week {anchor_week}` · 假期不順延）\n"
                "💡 匯入課表時請以 **Week A = `1–5`（週一至五）**、**Week B = `6–10`（週一至五）** 填寫節次即可。",
                f"✅ **Fixed Odd/Even Week saved!** ({s_name} · Anchor `{anchor_d} = Week {anchor_week}` · holidays do not shift)\n"
                "💡 When importing, map **Week A Mon–Fri to `1–5`** and **Week B Mon–Fri to `6–10`**.",
            ),
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="OddEvenCalendarModal")


class WeeklyCalendarModal(_ProfileChangeModal):
    """Fixed Monday-Friday calendar setup (ideal for HK primary schools & fixed-week secondary schools)."""

    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(db=db, user_id=user_id, title=tr(lang, "🏫 固定星期一至五（小學／固定週）", "🏫 Fixed Weekly (Primary Mon–Fri)")[:45])
        self.cooldowns = cooldowns
        self.lang = lang

        self.school_name = discord.ui.TextInput(
            placeholder=tr(lang, "例如：示例小學 / Example Primary School", "e.g. Example Primary School / EPS"),
            required=True,
            max_length=50,
        )
        self.hk_holidays = discord.ui.TextInput(
            default=tr(lang, "是", "Yes"),
            placeholder=tr(lang, "填 是 或 否", "Yes or No"),
            required=True,
            max_length=5,
        )
        self.custom_holidays = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            placeholder=tr(
                lang,
                "例如：2026-12-21..2027-01-01 聖誕假期, 2027-02-02 學校旅行",
                "e.g. 2026-12-21..2027-01-01 Christmas, 2027-02-02 School Picnic",
            ),
            required=False,
            max_length=500,
        )
        self.add_item(discord.ui.Label(text=tr(lang, "學校名稱或簡稱", "School Name / Short Name"), component=self.school_name))
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "自動套用香港法定公眾假期？（是／否）", "Apply HK Public Holidays? (Yes / No)"),
                component=self.hk_holidays,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "額外學校假期／旅行日（選填，逗號分隔）", "Extra School Holidays (Optional)"),
                component=self.custom_holidays,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        try:
            holidays_list = parse_date_ranges_text(
                self.custom_holidays.value,
                default_label=tr(lang, "學校假期", "School Holiday"),
                strict=True,
            )
        except ValueError as err:
            err_l = _localize_modal_err(str(err), lang)
            await interaction.response.send_message(
                tr(lang, f"⚠️ 輸入格式有誤：{err_l}", f"⚠️ Invalid date format: {err_l}"),
                ephemeral=True,
            )
            return

        use_hk = self.hk_holidays.value.strip().lower() in ("是", "y", "yes", "true", "1", "對", "对")
        s_name = self.school_name.value.strip()
        try:
            with current_profile(self.db, self.user_id, self._revision):
                school_key = f"weekly-{secrets.token_hex(6)}"

                self.db.upsert_school(
                    school_key=school_key,
                    name=s_name,
                    short_name=s_name[:18],
                    calendar_mode="weekly",
                    cycle_length=5,
                    offline_config={
                        "calendar_mode": "weekly",
                        "cycle_length": 5,
                        "use_hk_holidays": use_hk,
                        "school_weekdays": [0, 1, 2, 3, 4],
                        "holidays": holidays_list,
                        "exams": [],
                        "compressed": [],
                    },
                )
                self.db.leave_managed_class(self.user_id)
                self.db.upsert_user(self.user_id, school_key=school_key, clear_calibration=True)
        except StaleProfileError:
            await reject_stale_edit(interaction, lang)
            return
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await edit_or_send_modal_response(
            interaction,
            content=tr(
                lang,
                f"✅ **固定星期一至五校曆已設定完成！**（{s_name} · 週一至週五固定對應 `1–5` · 假期不順延）",
                f"✅ **Fixed Weekly (Mon–Fri) calendar saved!** ({s_name} · Mon–Fri map to slots `1–5` · holidays never shift weekdays)",
            ),
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="WeeklyCalendarModal")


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
            required=True,
            max_length=20,
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "貼上同班同學分享給你的代碼", "Paste the share code from your classmate")[:45],
                component=self.code_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id, fallback_lang=self.lang)
        raw_code = self.code_input.value.strip()
        if raw_code.upper().startswith("CLS-"):
            from class_sync_service import join_managed_class

            try:
                joined = self._apply_if_current(join_managed_class, raw_code, default_language=lang)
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
                    ),
                    embed=None,
                    view=ElectivePickerView(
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
                        f"🏫 **已加入班別 `{cls['class_id']}`（`v{cls['version']}`）！** 日後課表與停課校準會自動同步，隨時敲 `/timetable` 查課表！",
                        f"🏫 **Joined managed class `{cls['class_id']}` (`v{cls['version']}`)!** Future timetable & calibration updates sync automatically.",
                    ),
                    embed=embed,
                    view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
                )
            return

        def redeem(db: TimetableDB, uid: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], bool] | None:
            code = db.redeem_share_code(raw_code, require_valid_template=True)
            if code is None:
                return None
            tpl = code["payload"].get("template") or {}
            user_rec, picker = apply_template_to_user(
                db, uid, tpl, school_key=code["school_key"] or None, default_language=lang
            )
            return code, tpl, user_rec, picker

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
                    f"✅ **成功套用分享碼 `{redeemed['code']}`**（已複製學校校曆＋全班課表框架）！\n"
                    "👇 請在下方下拉選單點選**你自己的選修科目**，按確認就 10 秒完工啦：",
                    f"✅ **Share code `{redeemed['code']}` applied!** (Copied school calendar & class template)\n"
                    "👇 Choose **your own electives** below and tap Confirm:",
                ),
                embed=None,
                view=ElectivePickerView(self.db, self.user_id, template, self.cooldowns, source_user=user_rec),
            )
        else:
            embed, _ = _dashboard_for_user(self.db, self.user_id)
            await edit_or_send_modal_response(
                interaction,
                content=tr(
                    lang,
                    f"✅ **成功套用分享碼 `{redeemed['code']}`**！現在隨時可敲 `/timetable` 查課表啦！",
                    f"✅ **Share code `{redeemed['code']}` applied!** Run `/timetable` anytime to view your schedule!",
                ),
                embed=embed,
                view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
            )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="ShareCodeRedeemModal")


def _json_clock_notice(parsed: dict[str, Any], lang: str) -> str:
    # Interactive imports use strict_periods. The only non-fatal notices are
    # incomplete or inconsistent clocks that need a manual check.
    if not parsed.get("warnings"):
        return ""
    return tr(
        lang,
        "\n⚠️ 部分鐘點缺漏或不一致，請核對每節時間及放學時間。",
        "\n⚠️ Some lesson times are missing or inconsistent. Check the bells and dismissal time.",
    )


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
            raw_err = to_zh_hans(parsed["error"]) if lang == "zh-Hans" else parsed["error"]
            err_msg = tr(lang, f"⚠️ **JSON 匯入失敗**：{raw_err}", f"⚠️ **JSON import failed**: {raw_err}")
            if len((self.json_input.value or "").strip()) >= 3900:
                err_msg += tr(
                    lang,
                    "\n\n⚠️ **偵測到貼入內容已達 Discord 彈窗 4000 字上限（後半段已被截斷）！**\n"
                    "👉 請二選一解決：\n"
                    "1️⃣ 請 AI 將這份 JSON **壓縮成單行無換行格式** 再貼入（可省約 1/3 字數）；\n"
                    "2️⃣ 存成 `.json` 檔改點 **「📄 上傳 PDF」** 在彈窗直接上傳（同時支援 `.pdf` 與 `.json`，無 4000 字限制）！",
                    "\n\n⚠️ **Input hit Discord's 4000-character limit (truncated)!**\n"
                    "👉 Two easy fixes:\n"
                    "1️⃣ Ask the AI to output **minified single-line JSON** and paste again; or\n"
                    "2️⃣ Save it as a `.json` file and upload it via **`📄 Upload PDF`** (no character limit)!",
                )
            await interaction.response.send_message(
                clamp_content(err_msg),
                ephemeral=True,
            )
            return

        template = parsed["template"]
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
                ) + _json_clock_notice(parsed, lang),
                embed=None,
                view=ElectivePickerView(self.db, self.user_id, template, self.cooldowns, source_user=user_rec),
            )
        else:
            embed, _ = _dashboard_for_user(self.db, self.user_id)
            await edit_or_send_modal_response(
                interaction,
                content=tr(
                    lang,
                    "✅ **個人 JSON 課表匯入成功！** 隨時敲 `/timetable` 即可使用。",
                    "✅ **Timetable JSON imported!** Run `/timetable` anytime.",
                ) + _json_clock_notice(parsed, lang),
                embed=embed,
                view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
            )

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
            title=tr(lang, "📄 上傳班別課表 PDF（本地免費解析）", "📄 Upload Timetable PDF / JSON")[:45]
        )
        self.cooldowns = cooldowns
        self.lang = lang
        self.pdf_upload = discord.ui.FileUpload(min_values=1, max_values=1, required=True)
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "選擇班別課表 PDF（亦支援 .json 檔案）", "Select Timetable PDF (also accepts .json)")[:45],
                description=tr(
                    lang,
                    "上限 2 MB；PDF 採本地 pdfplumber 零 AI 費用自動辨識每節時間與選修組別",
                    "Max 2 MB; local pdfplumber extracts periods, bell times & electives at zero AI cost",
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
                view=TimetableMenuView(self.db, self.cooldowns, self.user_id),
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
            raw_bytes = await att.read()
            if len(raw_bytes) > MAX_JSON_BYTES:
                await _finish_deferred_response(
                    interaction,
                    content=tr(
                        lang,
                        "⚠️ JSON 檔案超過 `512 KB` 上限，請確認沒有貼入多餘內容。",
                        "⚠️ JSON file exceeds the `512 KB` limit.",
                    ),
                    embed=None,
                    view=TimetableMenuView(self.db, self.cooldowns, self.user_id),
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
                    view=TimetableMenuView(self.db, self.cooldowns, self.user_id),
                )
                return
            parsed = parse_ai_json_timetable(raw_txt, strict_periods=True)
            if not parsed["ok"]:
                err_s = to_zh_hans(parsed["error"]) if lang == "zh-Hans" else parsed["error"]
                await _finish_deferred_response(
                    interaction,
                    content=tr(lang, f"⚠️ **JSON 匯入失敗**：{err_s}", f"⚠️ **JSON import failed**: {err_s}"),
                    embed=None,
                    view=TimetableMenuView(self.db, self.cooldowns, self.user_id),
                )
                return
            tpl = parsed["template"]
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
                    ) + _json_clock_notice(parsed, lang),
                    embed=None,
                    view=ElectivePickerView(self.db, self.user_id, tpl, self.cooldowns, source_user=user_rec),
                )
            else:
                embed, _ = _dashboard_for_user(self.db, self.user_id)
                await _finish_deferred_response(
                    interaction,
                    content=tr(
                        lang,
                        "✅ **個人 JSON 課表匯入成功！** 隨時敲 `/timetable` 即可使用。",
                        "✅ **Timetable JSON imported!** Run `/timetable` anytime.",
                    ) + _json_clock_notice(parsed, lang),
                    embed=embed,
                    view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
                )
            return

        if fname.endswith((".png", ".jpg", ".jpeg", ".webp", ".heic", ".gif")) or ctype.startswith("image/"):
            await interaction.response.send_message(
                tr(
                    lang,
                    "ℹ️ **截圖／照片無法由本地 `pdfplumber` 直接讀表哦！**\n"
                    "👉 請點 **「📋 AI Prompt」** 複製指令連同課表圖片丟給任意免費 AI，再點 **「📥 貼課表 JSON」** 貼回匯入！",
                    "ℹ️ **Screenshots/photos cannot be read by local `pdfplumber`.**\n"
                    "👉 Tap **`📋 AI Prompt`**, send the prompt + photo to any free AI, then tap **`📥 Paste JSON`** to import!",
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
                view=TimetableMenuView(self.db, self.cooldowns, self.user_id),
            )
            return

        tpl = parsed["template"]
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
                ),
                embed=None,
                view=ElectivePickerView(self.db, self.user_id, tpl, self.cooldowns, source_user=user_rec),
            )
        else:
            embed, _ = _dashboard_for_user(self.db, self.user_id)
            await _finish_deferred_response(
                interaction,
                content=tr(
                    lang,
                    f"✅ **PDF 課表匯入成功！**（識別出 `{len(tpl['grid'])}` 個循環日）{warn_txt}",
                    f"✅ **PDF timetable imported!** (Detected `{len(tpl['grid'])}` timetable days){warn_txt}",
                ),
                embed=embed,
                view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
            )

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
            try:
                raw_bytes = await asyncio.wait_for(att.read(), timeout=30)
            except asyncio.TimeoutError:
                await _finish_deferred_response(
                    interaction,
                    content=tr(lang, "⚠️ PDF 下載逾時，請稍後再試。", "⚠️ PDF download timed out. Please try again."),
                    view=TimetableMenuView(self.db, self.cooldowns, self.user_id),
                )
                return None
            if len(raw_bytes) > MAX_PDF_BYTES:
                await _finish_deferred_response(
                    interaction,
                    content=tr(
                        lang,
                        "⚠️ PDF 檔案超過 `2 MB` 上限，請只匯出課表那一頁再上傳！",
                        "⚠️ PDF exceeds the `2 MB` limit. Please export only the timetable page.",
                    ),
                    view=TimetableMenuView(self.db, self.cooldowns, self.user_id),
                )
                return None

            worker = asyncio.get_running_loop().run_in_executor(None, parse_timetable_pdf, raw_bytes)
            worker.add_done_callback(_pdf_finished)
            # Cancelling the interaction cannot interrupt a running parser thread.
            return await asyncio.shield(worker)
        finally:
            if worker is None:
                _PDF_SLOT.release()

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="UploadTimetablePdfModal")


class CalibrationModal(_OwnerScopedModal):
    def __init__(
        self,
        db: TimetableDB,
        user_id: str,
        *,
        cooldowns: CooldownManager | None = None,
        from_setup: bool = False,
    ) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(
            title=tr(lang, "🌀 颱風 / 黑雨後手動校準 Day", "🌀 Typhoon / Rainstorm Calibration")[:45]
        )
        self.db = db
        self.user_id = str(user_id)
        self.cooldowns = cooldowns or CooldownManager()
        self.from_setup = from_setup
        self.lang = lang
        user = db.get_user(self.user_id)
        school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
        cal_mode = (school or {}).get("calendar_mode", "offline")
        off_cfg_init = (school or {}).get("offline_config") or {}
        is_odd_even = (cal_mode == "odd_even") or bool(off_cfg_init.get("anchor_week"))
        self.cal_mode = cal_mode
        self.is_odd_even = is_odd_even
        self._source = (editor_context(user), (user or {}).get("calibration"))
        today_iso = get_local_now().date().isoformat()

        if cal_mode == "weekly":
            self.title = tr(lang, "🌀 標記颱風 / 黑雨特別停課日", "🌀 Mark Typhoon / Suspended Days")[:45]
            self.actual_day = discord.ui.TextInput(required=False, max_length=12)
            self.anchor_date = discord.ui.TextInput(default=today_iso, required=False, max_length=10)
            self.suspended_dates = discord.ui.TextInput(
                default=today_iso,
                placeholder=tr(lang, "例如：2026-09-02 或 2026-09-02..2026-09-03", "e.g. 2026-09-02 or 2026-09-02..2026-09-03"),
                required=True,
                max_length=120,
            )
            self.add_item(
                discord.ui.Label(
                    text=tr(lang, "停課／八號風球日期（固定週一至五不順延）", "Suspended / Typhoon Dates (Mon-Fri Fixed)")[:45],
                    description=tr(
                        lang,
                        "標記後該日自動顯示停課且前晚私訊自動靜音，後續星期維持不變",
                        "Marks date(s) as suspended & mutes eve DM without shifting weekdays",
                    )[:100],
                    component=self.suspended_dates,
                )
            )
            return

        if is_odd_even:
            actual_label = tr(lang, "指定日期實際上是哪一週？（Week A / B）", "Actual Week on Date (Week A / B)")[:45]
            actual_placeholder = tr(lang, "例如：Week A 或 Week B（單周 / 雙周）", "e.g. Week A or Week B")
        else:
            actual_label = tr(lang, "指定日期實際上是 Day 幾？（填數字或 Day X）", "Actual Cycle Day (e.g. 3 or Day 3)")[:45]
            actual_placeholder = tr(lang, "例如：3 或 Day 3", "e.g. 3 or Day 3")

        self.actual_day = discord.ui.TextInput(
            placeholder=actual_placeholder,
            required=True,
            max_length=12,
        )
        self.anchor_date = discord.ui.TextInput(
            default=today_iso,
            placeholder=tr(lang, "YYYY-MM-DD（預設今天）", "YYYY-MM-DD (default today)"),
            required=True,
            max_length=10,
        )
        self.suspended_dates = discord.ui.TextInput(
            placeholder=tr(lang, "例如：2026-09-02 或 2026-09-02..2026-09-03", "e.g. 2026-09-02 or 2026-09-02..2026-09-03"),
            required=False,
            max_length=120,
        )
        self.add_item(discord.ui.Label(text=actual_label, component=self.actual_day))
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "校準生效日期（預設今天，YYYY-MM-DD）", "Effective Date (default today, YYYY-MM-DD)")[:45],
                component=self.anchor_date,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "停課／八號風球日期（選填，支援區間）", "Suspended / Typhoon Dates (Optional)")[:45],
                component=self.suspended_dates,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        user = self.db.get_user(self.user_id)
        if user is None:
            await interaction.response.send_message(
                tr(lang, "請先執行 `/setup` 建立課表後再校準哦！", "Please run `/setup` first before calibrating!"),
                ephemeral=True,
            )
            return
        if self._source != (editor_context(user), user.get("calibration")):
            await reject_stale_edit(interaction, lang)
            return
        school = self.db.get_school(user["school_key"]) if user.get("school_key") else None
        cal_mode = (school or {}).get("calendar_mode", "offline")
        cycle_len = calibration_cycle_length(school, user.get("cycle_days") or {}, user.get("raw_class_template"))

        if cal_mode == "weekly":
            try:
                susp_ranges = parse_date_ranges_text(self.suspended_dates.value, strict=True)
                susp_dates = expand_date_ranges(susp_ranges)
                if not susp_dates:
                    raise ValueError(
                        tr(lang, "請填寫至少一個停課日期（例如 2026-09-02）。", "Please enter at least one suspended date (YYYY-MM-DD).")
                    )
                if len(susp_dates) > 366:
                    raise ValueError(
                        tr(lang, "停課日期總數不可超過 366 天。", "Total suspended dates cannot exceed 366 days.")
                    )
            except ValueError as err:
                err_l = _localize_modal_err(str(err), lang)
                await interaction.response.send_message(
                    tr(lang, f"⚠️ 格式有誤：{err_l}", f"⚠️ Invalid format: {err_l}"),
                    ephemeral=True,
                )
                return
            cal_payload_wk: dict[str, Any] = {
                "anchor_date": "",
                "anchor_day": None,
                "cycle_length": 5,
                "suspended_dates": susp_dates,
                "note": "weekly_suspension",
            }
            with self.db.transaction():
                cur = self.db.get_user(self.user_id)
                stale = cur is None or self._source != (editor_context(cur), cur.get("calibration"))
                updated = None if stale else self.db.update_user_calibration(self.user_id, cal_payload_wk)
            if stale or updated is None:
                await reject_stale_edit(interaction, lang)
                return
            span_s = format_date_spans(susp_dates)
            if self.from_setup:
                embed, _ = _dashboard_for_user(self.db, self.user_id)
                await edit_or_send_modal_response(
                    interaction,
                    content=tr(
                        lang,
                        f"🌀 **已標記停課日 `{span_s}`（共 {len(susp_dates)} 天）！** 固定星期一至五不會順延。",
                        f"🌀 **Marked `{span_s}` ({len(susp_dates)} day(s)) as suspended!** Fixed Mon–Fri weekdays will not shift.",
                    ),
                    embed=embed,
                    view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
                )
                return
            await interaction.response.send_message(
                tr(
                    lang,
                    f"🌀 **已標記停課日 `{span_s}`（共 {len(susp_dates)} 天）！**（固定星期一至五不順延；隨時可用 `/calibrate` 點「清除停課標記」還原）",
                    f"🌀 **Marked `{span_s}` ({len(susp_dates)} day(s)) as suspended!** (Run `/calibrate` anytime to clear)",
                ),
                ephemeral=True,
            )
            return

        try:
            raw_val = self.actual_day.value.strip()
            a_date = parse_flexible_date(self.anchor_date.value.strip()).isoformat()
            susp_ranges = parse_date_ranges_text(self.suspended_dates.value, strict=True)
            susp_dates = expand_date_ranges(susp_ranges)
            if len(susp_dates) > 366:
                raise ValueError(
                    tr(lang, "停課日期總數不可超過 366 天。", "Total suspended dates cannot exceed 366 days.")
                )
            if a_date in susp_dates:
                raise ValueError(
                    tr(
                        lang,
                        f"校準生效日 {a_date} 不能同時列為停課日哦（請將校準生效日設為復課當天）！",
                        f"Effective date {a_date} cannot also be in suspended dates (use the day classes resume)!",
                    )
                )

            anchor_week = ""
            is_odd_even = (cal_mode == "odd_even") or bool(((school or {}).get("offline_config") or {}).get("anchor_week"))
            if is_odd_even:
                try:
                    anchor_week = normalize_week_parity(raw_val)
                    d_val = 1 if anchor_week == "A" else 6
                except ValueError:
                    if raw_val.isdigit() and 3 <= int(raw_val) <= 10:
                        d_val = int(raw_val)
                        anchor_week = "A" if d_val <= 5 else "B"
                    else:
                        raise
            else:
                m_day = re.fullmatch(r"(?:cycle\s*day|day|d|第)?\s*(\d{1,2})\s*[日天]?", raw_val, re.I)
                if not m_day:
                    raise ValueError(
                        tr(
                            lang,
                            f"請填 1 到 {cycle_len} 之間的數字或 `Day X`（例如 `3` 或 `Day 3`）。",
                            f"Please enter a number 1–{cycle_len} or `Day X` (e.g. `3` or `Day 3`).",
                        )
                    )
                d_val = int(m_day.group(1))
                if not (1 <= d_val <= cycle_len):
                    raise ValueError(
                        tr(lang, f"Day 必須介於 1 到 {cycle_len} 之間。", f"Day must be between 1 and {cycle_len}.")
                    )
        except ValueError as err:
            err_l = _localize_modal_err(str(err), lang)
            await interaction.response.send_message(
                tr(lang, f"⚠️ 格式有誤：{err_l}", f"⚠️ Invalid format: {err_l}"),
                ephemeral=True,
            )
            return

        cal_payload: dict[str, Any] = {
            "anchor_date": a_date,
            "anchor_day": d_val,
            "cycle_length": cycle_len,
            "suspended_dates": susp_dates,
            "note": "manual_calibration",
        }
        if anchor_week:
            cal_payload["anchor_week"] = anchor_week
        with self.db.transaction():
            cur = self.db.get_user(self.user_id)
            stale = cur is None or self._source != (editor_context(cur), cur.get("calibration"))
            updated = None if stale else self.db.update_user_calibration(self.user_id, cal_payload)
        if stale or updated is None:
            await reject_stale_edit(interaction, lang)
            return
        label_txt = f"Week {anchor_week}" if anchor_week else f"Day {d_val}"
        if self.from_setup:
            embed, _ = _dashboard_for_user(self.db, self.user_id)
            await edit_or_send_modal_response(
                interaction,
                content=tr(
                    lang,
                    f"🌀 **已校準完成！** 自 `{a_date}` 起按 `{label_txt}` 推算。",
                    f"🌀 **Calibration saved!** Counting from `{a_date}` as `{label_txt}`.",
                ),
                embed=embed,
                view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
            )
            return
        reset_label = (
            tr(lang, "恢復跟隨官網校曆", "Reset to Live .ics")
            if cal_mode == "ics"
            else tr(lang, "恢復原始基準", "Reset to Original Anchor")
        )
        await interaction.response.send_message(
            tr(
                lang,
                f"🌀 **已校準完成！** 自 `{a_date}` 起按 `{label_txt}` 推算。\n💡 以後隨時可用 `/calibrate` 點「{reset_label}」還原！",
                f"🌀 **Calibration saved!** Counting from `{a_date}` as `{label_txt}`.\n💡 Run `/calibrate` → `{reset_label}` anytime to revert!",
            ),
            ephemeral=True,
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="CalibrationModal")


# ==================== Secondary Views ====================


class AiTrackBView(discord.ui.View):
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
        await interaction.response.send_modal(PasteAiJsonModal(self.db, self.cooldowns, self.user_id))

    @discord.ui.button(label="⬅️ 返回設定主頁", style=discord.ButtonStyle.secondary)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await handle_ui_error(self.db, interaction, error, source="AiTrackBView")


def format_date_ranges_text(ranges: list[dict[str, str]] | None) -> str:
    """Format stored [{start, end, label}] ranges back into editable modal text lines."""
    lines: list[str] = []
    for r in ranges or []:
        s = str(r.get("start") or "").strip()
        e = str(r.get("end") or s).strip()
        lbl = re.sub(r"[\r\n]+", " ", str(r.get("label") or "")).strip()
        if not s:
            continue
        span = f"{s}..{e}" if (e and e != s) else s
        lines.append(f"{span} {lbl}".strip())
    return "\n".join(lines)


def _truncate_lines_to_limit(text: str, limit: int = 2000) -> str:
    """Keep whole lines only so modal defaults never slice a date range mid-line."""
    if len(text) <= limit:
        return text
    kept: list[str] = []
    total = 0
    for ln in text.splitlines():
        add_len = len(ln) + (1 if kept else 0)
        if total + add_len > limit:
            break
        kept.append(ln)
        total += add_len
    return "\n".join(kept)


class EditOfflineEventsModal(_OwnerScopedModal):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(title=tr(lang, "✏️ 編輯學校假期・考試・壓縮日", "✏️ Edit Holidays, Exams & Compressed")[:45])
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.lang = lang
        user = db.get_user(self.user_id)
        school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
        off_cfg = (school or {}).get("offline_config") or {}

        self._source = (editor_context(user), off_cfg)
        self._hidden = {}
        defaults = {}
        for key in ("holidays", "exams", "compressed"):
            ranges = [r for r in (off_cfg.get(key) or []) if str(r.get("start") or "").strip()]
            visible = _truncate_lines_to_limit(format_date_ranges_text(ranges), 2000)
            defaults[key] = visible
            shown_count = len(visible.splitlines()) if visible else 0
            self._hidden[key] = ranges[shown_count:]

        def overflow_hint(key: str) -> str | None:
            count = len(self._hidden[key])
            if not count:
                return None
            return tr(lang, f"另有 {count} 段未顯示，儲存時會保留。",
                      f"{count} more ranges will be kept when you save.")

        self.holidays_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            default=defaults["holidays"],
            placeholder=tr(
                lang,
                "例如：2026-12-21..2027-01-01 聖誕假期\n2027-02-02 旅行日",
                "e.g. 2026-12-21..2027-01-01 Christmas\n2027-02-02 School Picnic",
            ),
            required=False,
            max_length=2000,
        )
        self.exams_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            default=defaults["exams"],
            placeholder=tr(
                lang,
                "例如：2027-01-04..2027-01-15 上學期考試",
                "e.g. 2027-01-04..2027-01-15 First Term Exam",
            ),
            required=False,
            max_length=2000,
        )
        self.compressed_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            default=defaults["compressed"],
            placeholder=tr(
                lang,
                "例如：2026-12-18 聖誕聯歡壓縮課表",
                "e.g. 2026-12-18 Christmas Party Half-Day",
            ),
            required=False,
            max_length=2000,
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "學校假期／陸運會等停課日（換行或逗號分隔）", "School Holidays / Sports Days")[:45],
                description=overflow_hint("holidays"),
                component=self.holidays_input,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "考試周日期（選填；考試期間不順延循環日）", "Exam Dates (Optional; pauses cycle)")[:45],
                description=overflow_hint("exams"),
                component=self.exams_input,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "壓縮時間表日期（選填；套用壓縮鐘點）", "Compressed Timetable Dates (Optional)")[:45],
                description=overflow_hint("compressed"),
                component=self.compressed_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        user = self.db.get_user(self.user_id)
        school = self.db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
        if school is None or school.get("calendar_mode") not in ("offline", "odd_even", "weekly"):
            await interaction.response.send_message(
                tr(
                    lang,
                    "⚠️ 僅離線循環、單雙周或小學固定週校曆支援直接編輯假期與考試日哦。",
                    "⚠️ Direct holiday/exam editing is only for Cycle Day, Odd/Even, or Weekly calendars.",
                ),
                ephemeral=True,
            )
            return
        try:
            holidays_list = parse_date_ranges_text(
                self.holidays_input.value, default_label=tr(lang, "學校假期", "School Holiday"), strict=True
            )
            exams_list = parse_date_ranges_text(
                self.exams_input.value, default_label=tr(lang, "考試日", "Exam Day"), strict=True
            )
            compressed_list = parse_date_ranges_text(
                self.compressed_input.value, default_label=tr(lang, "壓縮時間表", "Compressed Timetable"), strict=True
            )
        except ValueError as err:
            err_l = _localize_modal_err(str(err), lang)
            await interaction.response.send_message(
                tr(lang, f"⚠️ 日期格式有誤：{err_l}", f"⚠️ Invalid date format: {err_l}"),
                ephemeral=True,
            )
            return

        holidays_list.extend(self._hidden["holidays"])
        exams_list.extend(self._hidden["exams"])
        compressed_list.extend(self._hidden["compressed"])
        with self.db.transaction():
            user = self.db.get_user(self.user_id)
            latest = self.db.get_school(user["school_key"]) if user and user.get("school_key") else None
            stale = not latest or self._source != (editor_context(user), latest.get("offline_config") or {})
            if not stale and latest is not None:
                self._save_ranges(latest, holidays_list, exams_list, compressed_list)
        if stale:
            await reject_stale_edit(interaction, lang)
            return
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await edit_or_send_modal_response(
            interaction,
            content=tr(
                lang,
                f"✅ **校曆特別日程已更新！**（學校假期 `{len(holidays_list)}` 段 · 考試 `{len(exams_list)}` 段 · 壓縮時間表 `{len(compressed_list)}` 段）",
                f"✅ **Special dates updated!** (`{len(holidays_list)}` holidays · `{len(exams_list)}` exams · `{len(compressed_list)}` compressed)",
            ),
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )

    def _save_ranges(
        self, school: dict[str, Any], holidays_list: list[dict[str, str]],
        exams_list: list[dict[str, str]], compressed_list: list[dict[str, str]],
    ) -> None:
        off_cfg = dict(school.get("offline_config") or {})
        off_cfg["holidays"] = holidays_list
        off_cfg["exams"] = exams_list
        off_cfg["compressed"] = compressed_list

        has_live_ev_ics = bool((school.get("events_ics_url") or "").strip())
        raw_cached_ev = list(school.get("cache_events") or [])
        next_cached_ev = (
            raw_cached_ev
            if has_live_ev_ics
            else [
                ev
                for ev in raw_cached_ev
                if not (set(ev.get("tags") or []) & {"holiday", "exam", "compressed"})
            ]
        )

        # Copy-on-write isolation: never mutate a shared HK directory school, snapshot, demo, or another user's school in place!
        if self.db.is_school_shared_or_directory(school["school_key"], exclude_user_id=self.user_id):
            if off_cfg.get("directory_source") in ("ics_events", "web_calendar", "ics_events_only", "web_calendar_only"):
                off_cfg["cycle_length_placeholder"] = True
            off_cfg.pop("directory_source", None)
            off_cfg.pop("directory_site", None)
            off_cfg.setdefault("_calendar_origin", school["school_key"])
            target_key = f"fork-{secrets.token_hex(6)}"
            self.db.upsert_school(
                school_key=target_key,
                name=school["name"],
                short_name=school["short_name"],
                calendar_mode=school["calendar_mode"],
                calendar_page_url=school.get("calendar_page_url", ""),
                cycle_ics_url=school.get("cycle_ics_url", ""),
                events_ics_url=school.get("events_ics_url", ""),
                cycle_length=int(school["cycle_length"]),
                offline_config=off_cfg,
            )
            if school.get("cache_cycle_days") or next_cached_ev or has_live_ev_ics:
                self.db.update_school_cache(
                    target_key,
                    cycle_days=school.get("cache_cycle_days") or {},
                    event_ranges=next_cached_ev,
                    synced_at_ts=float(school.get("synced_at_ts") or 0.0) if has_live_ev_ics else 0.0,
                    synced_at_local=(school.get("synced_at_local", "") if has_live_ev_ics else ""),
                    last_error="",
                )
            else:
                self.db.update_school_cache(
                    target_key,
                    cycle_days={},
                    event_ranges=[],
                    synced_at_ts=0.0,
                    synced_at_local="",
                    last_error="",
                )
            self.db.upsert_user(self.user_id, school_key=target_key, clear_calibration=False)
        else:
            self.db.upsert_school(
                school_key=school["school_key"],
                name=school["name"],
                short_name=school["short_name"],
                calendar_mode=school["calendar_mode"],
                calendar_page_url=school.get("calendar_page_url", ""),
                cycle_ics_url=school.get("cycle_ics_url", ""),
                events_ics_url=school.get("events_ics_url", ""),
                cycle_length=int(school["cycle_length"]),
                offline_config=off_cfg,
            )
            if not has_live_ev_ics and len(next_cached_ev) != len(raw_cached_ev):
                self.db.update_school_cache(
                    school["school_key"],
                    cycle_days=school.get("cache_cycle_days") or {},
                    event_ranges=next_cached_ev,
                    synced_at_ts=0.0,
                    synced_at_local="",
                    last_error="",
                )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="EditOfflineEventsModal")


class CalibrationView(discord.ui.View):
    def __init__(
        self,
        db: TimetableDB,
        user_id: str,
        cooldowns: CooldownManager | None = None,
        *,
        from_setup: bool = False,
    ) -> None:
        super().__init__(timeout=300)
        self.db = db
        self.user_id = str(user_id)
        self.cooldowns = cooldowns or CooldownManager()
        self.from_setup = from_setup

        user = db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        self.lang = lang
        school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
        cal_mode = (school or {}).get("calendar_mode", "offline")
        is_odd_even = (cal_mode == "odd_even") or bool(((school or {}).get("offline_config") or {}).get("anchor_week"))
        self._revision = timetable_revision(user)
        has_calibration = bool(user and user.get("calibration"))

        set_day_btn = discord.ui.Button(
            label=(
                tr(lang, "🌀 標記颱風／特別停課日", "🌀 Mark Suspended Day")
                if cal_mode == "weekly"
                else (
                    tr(lang, "🌀 設定 Week A / B", "🌀 Set Week A / B")
                    if is_odd_even
                    else tr(lang, "🌀 設定今日為 Day X", "🌀 Set Today's Day X")
                )
            ),
            style=discord.ButtonStyle.primary,
            row=0,
        )
        set_day_btn.callback = self._on_set_day  # type: ignore[method-assign]
        self.add_item(set_day_btn)

        if has_calibration:
            reset_btn = discord.ui.Button(
                label=(
                    tr(lang, "🔄 清除停課標記", "🔄 Clear Suspended Days")
                    if cal_mode == "weekly"
                    else (
                        tr(lang, "🔄 恢復跟隨官網校曆", "🔄 Reset to Live .ics")
                        if cal_mode == "ics"
                        else tr(lang, "🔄 恢復原始基準", "🔄 Reset Anchor")
                    )
                ),
                style=discord.ButtonStyle.secondary,
                row=0,
            )
            reset_btn.callback = self._on_reset  # type: ignore[method-assign]
            self.add_item(reset_btn)

        if from_setup:
            back_btn = discord.ui.Button(
                label=tr(lang, "⬅️ 返回設定主頁", "⬅️ Back to Home"),
                style=discord.ButtonStyle.secondary,
                row=1,
            )
            back_btn.callback = self._back_to_setup  # type: ignore[method-assign]
            self.add_item(back_btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(
                tr(self.lang, "只有本人可以操作哦。", "Only the owner can use this."),
                ephemeral=True,
            )
            return False
        return True

    async def _back_to_setup(self, interaction: discord.Interaction) -> None:
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )

    async def _on_set_day(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            CalibrationModal(self.db, self.user_id, cooldowns=self.cooldowns, from_setup=self.from_setup)
        )

    async def _on_reset(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        try:
            with current_profile(self.db, self.user_id, self._revision):
                cur_user = self.db.get_user(self.user_id)
                reset_src = "personal_cleared" if (cur_user and cur_user.get("managed_class_id")) else "personal"
                self.db.update_user_calibration(self.user_id, None, source=reset_src)
        except StaleProfileError:
            await reject_stale_edit(interaction, lang)
            return
        msg = tr(lang, "✅ 已清除手動覆蓋，恢復跟隨學校原校曆！", "✅ Manual calibration cleared — back to original school calendar!")
        if self.from_setup:
            embed, _ = _dashboard_for_user(self.db, self.user_id)
            await interaction.response.edit_message(
                content=msg,
                embed=embed,
                view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
            )
        else:
            await interaction.response.edit_message(
                content=msg,
                embed=None,
                view=CalibrationView(self.db, self.user_id, self.cooldowns, from_setup=False),
            )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await handle_ui_error(self.db, interaction, error, source="CalibrationView")


class ConfirmDeleteView(_OneShotConfirmation):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        super().__init__(db, cooldowns, user_id)
        self._revision = db.deletion_revision(self.user_id)
        self.confirm_delete_btn.label = tr(self.lang, "⚠️ 確認徹底刪除我的全部資料", "⚠️ Permanently Delete All My Data")
        self.cancel_btn.label = tr(self.lang, "取消", "Cancel")

    @discord.ui.button(label="⚠️ 確認徹底刪除我的全部資料", style=discord.ButtonStyle.danger)
    async def confirm_delete_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._claim(interaction):
            return
        lang = _user_lang(self.db, self.user_id)
        with self.db.transaction():
            stale = self.db.deletion_revision(self.user_id) != self._revision
            if not stale:
                stats = self.db.delete_user_data(self.user_id, delete_created_share_codes=True)
        if stale:
            await interaction.response.send_message(
                tr(lang, "⚠️ 資料已變更，未刪除任何內容。請從 `/setup` 重新確認。",
                   "⚠️ Your data changed. Nothing was deleted. Confirm again from `/setup`."),
                ephemeral=True,
            )
            return
        mc_line_zh = f"\n- 已解散你管理的託管班別：`{stats['deleted_managed_classes']}` 個（同學課表均保留）" if stats.get("deleted_managed_classes") else ""
        mc_line_en = f"\n- Disbanded managed class(es): `{stats['deleted_managed_classes']}` (classmates' data kept)" if stats.get("deleted_managed_classes") else ""
        await interaction.response.edit_message(
            content=tr(
                lang,
                "🗑️ **你的全部個人資料已從資料庫徹底清除！**\n"
                f"- 已移除個人課表：`{stats['deleted_users']}` 筆\n"
                f"- 已撤銷你建立的分享碼：`{stats['deleted_share_codes']}` 個{mc_line_zh}\n"
                f"- 已清理孤立學校快取：`{stats['cleaned_orphan_schools']}` 間\n\n"
                "隨時想重新使用，再敲 `/setup` 就好！",
                "🗑️ **All your personal data has been permanently deleted!**\n"
                f"- Removed timetable profile: `{stats['deleted_users']}`\n"
                f"- Revoked share codes: `{stats['deleted_share_codes']}`{mc_line_en}\n"
                f"- Cleaned orphan school caches: `{stats['cleaned_orphan_schools']}`\n\n"
                "Run `/setup` anytime if you want to start fresh!",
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
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await handle_ui_error(self.db, interaction, error, source="ConfirmDeleteView")


DM_TIME_PRESETS = ["20:00", "20:30", "21:00", "21:30", "22:00", "22:30"]


class DmPushSettingsView(discord.ui.View):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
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
                now = get_local_now()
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
            view=DmPushSettingsView(self.db, self.cooldowns, self.user_id),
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
            view=DmPushSettingsView(self.db, self.cooldowns, self.user_id),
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
            now_dt=get_local_now(),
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
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await handle_ui_error(self.db, interaction, error, source="DmPushSettingsView")


# ==================== Layered 2x2 Mobile Sub-Menus & Main /setup Dashboard ====================


def _format_bound_school_banner(school: dict[str, Any], lang: str = "zh-Hant") -> str:
    mode = school.get("calendar_mode")
    has_ev_ics = bool(school.get("events_ics_url"))
    if mode == "weekly":
        mode_desc = (
            tr(lang, "固定星期一至五＋官網活動 .ics", "Fixed Weekly (Mon–Fri) + Live Events .ics")
            if has_ev_ics
            else tr(lang, "固定星期一至五（小學／固定週）", "Fixed Weekly (Primary Mon–Fri)")
        )
    elif mode == "odd_even":
        mode_desc = tr(lang, "固定單雙周 (Week A/B)", "Fixed Odd/Even (Week A/B)")
    elif mode == "snapshot":
        mode_desc = tr(lang, f"校曆快照 · Day 1–{school['cycle_length']}", f"Snapshot · Day 1–{school['cycle_length']}")
    elif mode == "offline":
        mode_desc = (
            tr(lang, f"離線循環周 · Day 1–{school['cycle_length']}＋官網活動 .ics", f"Cycle Day 1–{school['cycle_length']} + Live Events .ics")
            if has_ev_ics
            else tr(lang, f"離線循環周 · Day 1–{school['cycle_length']}", f"Offline Cycle · Day 1–{school['cycle_length']}")
        )
    else:
        mode_desc = tr(lang, f"官網 .ics · Day 1–{school['cycle_length']}", f"Live .ics · Day 1–{school['cycle_length']}")
    name = school.get("name") or school.get("short_name") or tr(lang, "已綁定學校", "Bound School")
    page_url = (school.get("calendar_page_url") or "").strip()
    url_line = f"\n🌐 {page_url}" if (page_url and mode in ("weekly", "offline")) else ""
    return tr(
        lang,
        f"📅 **目前已綁定校曆**：**{name}**（{mode_desc}）{url_line}\n"
        "如需刷新、颱風停課後手動校準，或更換其他學校校曆，請點下方按鈕：",
        f"📅 **Bound Calendar**: **{name}** ({mode_desc}){url_line}\n"
        "Use the buttons below to refresh, calibrate after typhoon suspensions, edit holidays, or switch calendars:",
    )


def _timetable_hub_content(lang: str, *, has_timetable: bool, has_school: bool) -> str:
    if has_timetable:
        return tr(
            lang,
            "📄 **課表匯入／更新**：\n"
            "• **PDF／檔案匯入**：點 **「📄 上傳 PDF」** 直接在彈窗選檔上傳（本地 `pdfplumber` 自動抓每節時間，亦支援 `.json`）\n"
            "• **免費 AI 轉換**：點 **「📋 AI Prompt」** 取得指令，若已經拿到 JSON 就直接點 **「📥 貼課表 JSON」**\n"
            "• **日常微調**：點 **「⏱️ 編輯鐘點」** 改上下課時間，或點 **「📝 微調單節」** 視覺化改單節／加提醒：",
            "📄 **Timetable Import & Editor**:\n"
            "• **PDF / File**: Tap **`📄 Upload PDF`** to upload a `.pdf` (local `pdfplumber` auto-extracts periods & bells) or `.json`\n"
            "• **Free AI Convert**: Tap **`📋 AI Prompt`** to copy the prompt, or tap **`📥 Paste JSON`** if you already have JSON\n"
            "• **Quick Edit**: Tap **`⏱️ Bells`** to edit period times, or **`📝 Edit Day`** to edit individual lessons & reminders:",
        )
    if not has_school:
        return tr(
            lang,
            "📄 **課表匯入**：\n"
            "• **PDF／檔案匯入**：點 **「📄 上傳 PDF」** 直接在彈窗選檔上傳（本地 `pdfplumber` 自動抓每節時間，亦支援 `.json`）\n"
            "• **免費 AI 轉換**：點 **「📋 AI Prompt」** 取得指令，若已經拿到 JSON 就直接點 **「📥 貼課表 JSON」**（或先點「✨ 體驗示例」試玩）：",
            "📄 **Timetable Import**:\n"
            "• **PDF / File**: Tap **`📄 Upload PDF`** to upload a `.pdf` (local `pdfplumber` auto-extracts periods & bells) or `.json`\n"
            "• **Free AI Convert**: Tap **`📋 AI Prompt`** to copy the prompt, **`📥 Paste JSON`** to import, or **`✨ Try Demo`** to preview:",
        )
    return tr(
        lang,
        "📄 **課表匯入／更新**：\n"
        "• **PDF／檔案匯入**：點 **「📄 上傳 PDF」** 直接在彈窗選檔上傳（本地 `pdfplumber` 自動抓每節時間，亦支援 `.json`）\n"
        "• **免費 AI 轉換**：點 **「📋 AI Prompt」** 取得指令，若已經拿到 JSON 就直接點 **「📥 貼課表 JSON」**：",
        "📄 **Timetable Import / Update**:\n"
        "• **PDF / File**: Tap **`📄 Upload PDF`** to upload a `.pdf` (local `pdfplumber` auto-extracts periods & bells) or `.json`\n"
        "• **Free AI Convert**: Tap **`📋 AI Prompt`** to copy the prompt, or tap **`📥 Paste JSON`** if you already have JSON:",
    )


class LanguagePickerView(_OwnerScopedSubMenu):
    """1-tap trilingual switcher (Traditional Chinese / Simplified Chinese / English)."""

    def __init__(self, db: TimetableDB, cooldowns: CooldownManager | None, user_id: str) -> None:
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
                    view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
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


class CalendarMenuView(_OwnerScopedSubMenu):
    """Context-aware mobile calendar hub: shows bind options when unbound, or clean manage actions once bound."""

    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager | None,
        user_id: str,
        *,
        force_bind: bool = False,
    ) -> None:
        super().__init__(db, cooldowns, user_id)
        user = db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        self.lang = lang
        school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
        self.bound_school = school
        self.is_manage_mode = bool(school is not None and not force_bind)

        if self.is_manage_mode:
            assert school is not None
            if school.get("calendar_mode") == "ics":
                refresh_btn = discord.ui.Button(label=tr(lang, "🔄 刷新校曆", "🔄 Refresh"), style=discord.ButtonStyle.primary, row=0)
                refresh_btn.callback = self._on_refresh  # type: ignore[method-assign]
                self.add_item(refresh_btn)

                cal_btn = discord.ui.Button(label=tr(lang, "🌀 颱風校準", "🌀 Calibrate"), style=discord.ButtonStyle.primary, row=0)
                cal_btn.callback = self._on_calibrate  # type: ignore[method-assign]
                self.add_item(cal_btn)

                switch_btn = discord.ui.Button(label=tr(lang, "🔀 更換校曆", "🔀 Switch"), style=discord.ButtonStyle.secondary, row=1)
                switch_btn.callback = self._on_switch_calendar  # type: ignore[method-assign]
                self.add_item(switch_btn)

                back_btn = discord.ui.Button(label=tr(lang, "⬅️ 返回主頁", "⬅️ Back"), style=discord.ButtonStyle.secondary, row=1)
                back_btn.callback = self._on_back  # type: ignore[method-assign]
                self.add_item(back_btn)
            else:
                if school.get("events_ics_url") or (
                    school.get("calendar_mode") == "hybrid" and school.get("cycle_ics_url")
                ):
                    refresh_btn = discord.ui.Button(label=tr(lang, "🔄 刷新校曆", "🔄 Refresh"), style=discord.ButtonStyle.primary, row=0)
                    refresh_btn.callback = self._on_refresh  # type: ignore[method-assign]
                    self.add_item(refresh_btn)

                cal_btn = discord.ui.Button(label=tr(lang, "🌀 颱風校準", "🌀 Calibrate"), style=discord.ButtonStyle.primary, row=0)
                cal_btn.callback = self._on_calibrate  # type: ignore[method-assign]
                self.add_item(cal_btn)

                if school.get("calendar_mode") in ("offline", "odd_even", "weekly"):
                    edit_ev_btn = discord.ui.Button(label=tr(lang, "✏️ 假期與考試", "✏️ Holidays"), style=discord.ButtonStyle.primary, row=0)
                    edit_ev_btn.callback = self._on_edit_offline_events  # type: ignore[method-assign]
                    self.add_item(edit_ev_btn)

                switch_btn = discord.ui.Button(label=tr(lang, "🔀 更換校曆", "🔀 Switch"), style=discord.ButtonStyle.secondary, row=1)
                switch_btn.callback = self._on_switch_calendar  # type: ignore[method-assign]
                self.add_item(switch_btn)

                back_btn = discord.ui.Button(label=tr(lang, "⬅️ 返回主頁", "⬅️ Back"), style=discord.ButtonStyle.secondary, row=1)
                back_btn.callback = self._on_back  # type: ignore[method-assign]
                self.add_item(back_btn)
        else:
            web_btn = discord.ui.Button(label=tr(lang, "🌐 官網/.ics", "🌐 Live .ics"), style=discord.ButtonStyle.primary, row=0)
            web_btn.callback = self._on_web_ics  # type: ignore[method-assign]
            self.add_item(web_btn)

            off_btn = discord.ui.Button(label=tr(lang, "📆 離線循環", "📆 Cycle Day"), style=discord.ButtonStyle.primary, row=0)
            off_btn.callback = self._on_offline  # type: ignore[method-assign]
            self.add_item(off_btn)

            wk_btn = discord.ui.Button(label=tr(lang, "🏫 小學固定週", "🏫 Weekly"), style=discord.ButtonStyle.primary, row=0)
            wk_btn.callback = self._on_weekly  # type: ignore[method-assign]
            self.add_item(wk_btn)

            oe_btn = discord.ui.Button(label=tr(lang, "🗓️ 單雙周", "🗓️ Odd/Even"), style=discord.ButtonStyle.primary, row=1)
            oe_btn.callback = self._on_odd_even  # type: ignore[method-assign]
            self.add_item(oe_btn)

            lib_btn = discord.ui.Button(label=tr(lang, "🏫 校曆庫", "🏫 Cal Lib"), style=discord.ButtonStyle.success, row=1)
            lib_btn.callback = self._on_cal_library  # type: ignore[method-assign]
            self.add_item(lib_btn)

            back_btn = discord.ui.Button(label=tr(lang, "⬅️ 返回主頁", "⬅️ Back"), style=discord.ButtonStyle.secondary, row=2)
            back_btn.callback = self._on_back  # type: ignore[method-assign]
            self.add_item(back_btn)

    async def _on_web_ics(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(WebsiteIcsModal(self.db, self.cooldowns, self.user_id))

    async def _on_offline(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(OfflineCalendarModal(self.db, self.cooldowns, self.user_id))

    async def _on_weekly(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(WeeklyCalendarModal(self.db, self.cooldowns, self.user_id))

    async def _on_odd_even(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(OddEvenCalendarModal(self.db, self.cooldowns, self.user_id))

    async def _on_cal_library(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        snap_count = self.db.count_calendar_snapshots()
        dir_counts = self.db.count_directory_schools()
        if snap_count + dir_counts["total"] == 0:
            lib_content = tr(
                lang,
                "🏫 **校級校曆庫**：目前尚未收錄校曆，請點「📋 校曆 Prompt」用免費 AI 轉 JSON，成為本校第一位建檔同學！",
                "🏫 **School Calendar Library**: No calendars saved yet — tap **`📋 Cal Prompt`** to convert your school calendar with any free AI!",
            )
        else:
            lib_content = tr(
                lang,
                f"🏫 **校級校曆庫**（已收錄循環 `.ics` `{dir_counts['ics_cycle']}` 間 · 活動 `.ics` `{dir_counts['ics_events']}` 間 · 官網動態校曆 `{dir_counts['web_calendar']}` 間 · 校曆快照 `{snap_count}` 份；點「🔎 搜尋校曆庫」輸入校名或網址即可 1 秒綁定）：",
                f"🏫 **School Calendar Library** (`{dir_counts['ics_cycle']}` live `.ics` · `{dir_counts['ics_events']}` events `.ics` · `{dir_counts['web_calendar']}` web calendars · `{snap_count}` snapshot(s) — tap **`🔎 Search`** to find and bind your school in 1 second):",
            )
        await interaction.response.edit_message(
            content=lib_content,
            embed=None,
            view=CalendarLibraryView(self.db, self.cooldowns, self.user_id),
        )

    async def _on_calibrate(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                "🌀 **颱風／黑雨／特別停課後手動校準**：可手動指定某日起實際為 Day X（或單雙周 Week A/B），或一鍵恢復跟隨官網。",
                "🌀 **Typhoon / Rainstorm Calibration**: Override what Day X (or Week A/B) applies from a given date, or reset to the original calendar.",
            ),
            embed=None,
            view=CalibrationView(self.db, self.user_id, self.cooldowns, from_setup=True),
        )

    async def _on_edit_offline_events(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(EditOfflineEventsModal(self.db, self.cooldowns, self.user_id))

    async def _on_switch_calendar(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                "🔀 **更換學校校曆**：請選擇新的校曆來源（切換後會自動覆蓋舊校曆綁定）：",
                "🔀 **Switch School Calendar**: Choose a new calendar mode (replaces your current binding):",
            ),
            embed=None,
            view=CalendarMenuView(self.db, self.cooldowns, self.user_id, force_bind=True),
        )

    async def _on_refresh(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        wait_s = self.cooldowns.check_and_touch(self.user_id, "ics_refresh", 10.0)
        if wait_s > 0:
            await interaction.response.send_message(
                tr(lang, f"⏳ 剛刷新過校曆啦，請 `{wait_s}` 秒後再試！", f"⏳ Recently refreshed — please wait `{wait_s}`s!"),
                ephemeral=True,
            )
            return
        cur_user = self.db.get_user(self.user_id)
        cur_school = self.db.get_school(cur_user["school_key"]) if (cur_user and cur_user.get("school_key")) else None
        if not cur_school:
            await self._go_home(interaction)
            return
        old_key = (self.bound_school or {}).get("school_key")
        has_live = bool(
            (cur_school.get("calendar_mode") in ("ics", "hybrid") and cur_school.get("cycle_ics_url"))
            or cur_school.get("events_ics_url")
        )
        if (old_key and cur_school["school_key"] != old_key) or not has_live:
            banner = _format_bound_school_banner(cur_school, lang)
            await interaction.response.edit_message(
                content=tr(
                    lang,
                    f"ℹ️ 你的學校校曆已變更，已為你更新面板：\n\n{banner}",
                    f"ℹ️ Your bound school calendar changed — panel updated:\n\n{banner}",
                ),
                embed=None,
                view=CalendarMenuView(self.db, self.cooldowns, self.user_id, force_bind=False),
            )
            return
        await interaction.response.defer()
        res = await asyncio.to_thread(sync_school_calendar, self.db, cur_school["school_key"], force=True, lang=lang)
        fresh_school = self.db.get_school(cur_school["school_key"]) or cur_school
        banner = _format_bound_school_banner(fresh_school, lang)
        if res.get("live_ok") and res.get("last_error"):
            status_line = f"⚠️ {res['last_error']}"
        elif res.get("live_ok"):
            if fresh_school.get("calendar_mode") not in ("ics", "hybrid") and int(res.get("cycle_days_count") or 0) == 0:
                status_line = tr(
                    lang,
                    f"✅ **已刷新官網活動 `.ics`！**（共 `{res['event_ranges_count']}` 條官方假期與活動 · `{res['synced_at_local']}`）",
                    f"✅ **Live events `.ics` refreshed!** (`{res['event_ranges_count']}` official holidays/events · `{res['synced_at_local']}`)",
                )
            else:
                status_line = tr(
                    lang,
                    f"✅ **已刷新官網校曆！**（共 `{res['cycle_days_count']}` 天循環日 · `{res['event_ranges_count']}` 條活動 · `{res['synced_at_local']}`）",
                    f"✅ **Live `.ics` calendar refreshed!** (`{res['cycle_days_count']}` cycle days · `{res['event_ranges_count']}` events · `{res['synced_at_local']}`)",
                )
        else:
            err_s = res.get("last_error") or tr(lang, "暫時無法存取", "temporarily unreachable")
            status_line = tr(
                lang,
                f"⚠️ 本次刷新未能連線官網（`{err_s}`），已自動沿用本地快取。",
                f"⚠️ Could not reach school server (`{err_s}`); using cached calendar.",
            )
        await _finish_deferred_response(
            interaction,
            content=f"{status_line}\n\n{banner}",
            embed=None,
            view=CalendarMenuView(self.db, self.cooldowns, self.user_id, force_bind=False),
        )

    async def _on_back(self, interaction: discord.Interaction) -> None:
        await self._go_home(interaction)


class TimetableMenuView(_OwnerScopedSubMenu):
    """Focused context-aware mobile hub for importing a timetable or trying the demo."""

    def __init__(self, db: TimetableDB, cooldowns: CooldownManager | None, user_id: str) -> None:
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
        await interaction.response.send_modal(UploadTimetablePdfModal(self.db, self.cooldowns, self.user_id))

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
            view=AiTrackBView(self.db, self.cooldowns, self.user_id),
        )

    async def _on_paste_json(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(PasteAiJsonModal(self.db, self.cooldowns, self.user_id))

    async def _on_edit_bell(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(CustomBellModal(self.db, self.cooldowns, self.user_id))

    async def _on_edit_single_lesson(self, interaction: discord.Interaction) -> None:
        user = self.db.get_user(self.user_id)
        days, _ = _editor_day_list_and_mode(self.db, user)
        first_day = days[0] if days else 1
        embed, _, _ = _build_day_editor_embed(self.db, self.user_id, first_day)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=EditTimetableView(self.db, self.cooldowns, self.user_id, day_num=first_day),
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
            view=SetupDashboardView(self.db, self.user_id, self.cooldowns),
        )

    async def _on_back(self, interaction: discord.Interaction) -> None:
        await self._go_home(interaction)


class PersonalMenuView(_OwnerScopedSubMenu):
    """Focused context-aware mobile hub for electives and nightly DM push."""

    def __init__(self, db: TimetableDB, cooldowns: CooldownManager | None, user_id: str) -> None:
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
            view=ElectivePickerView(self.db, self.user_id, tpl, self.cooldowns, source_user=user),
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
            view=DmPushSettingsView(self.db, self.cooldowns, self.user_id),
        )

    async def _on_back(self, interaction: discord.Interaction) -> None:
        await self._go_home(interaction)


class ShareBotView(discord.ui.View):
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
        pub_view = ShareBotView(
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
            view=MoreMenuView(self.db, self.cooldowns, self.user_id),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await handle_ui_error(self.db, interaction, error, source="ShareBotView")


class MoreMenuView(_OwnerScopedSubMenu):
    """Focused context-aware mobile hub for class share codes, sharing the bot, and account data deletion."""

    def __init__(self, db: TimetableDB, cooldowns: CooldownManager | None, user_id: str) -> None:
        super().__init__(db, cooldowns, user_id)
        user = db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        self.lang = lang
        has_timetable = bool(user and any((user.get("cycle_days") or {}).values()))

        redeem_btn = discord.ui.Button(label=tr(lang, "🔗 輸分享碼", "🔗 Redeem"), style=discord.ButtonStyle.success, row=0)
        redeem_btn.callback = self._on_redeem  # type: ignore[method-assign]
        self.add_item(redeem_btn)

        if has_timetable:
            create_share_btn = discord.ui.Button(label=tr(lang, "📤 生分享碼", "📤 Share Code"), style=discord.ButtonStyle.success, row=0)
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
            ShareCodeRedeemModal(self.db, self.cooldowns, self.user_id, lang_override=lang)
        )

    async def _on_share_bot(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        cid = resolve_interaction_client_id(interaction)
        copy_text, embed, _ = build_share_bot_payload(lang=lang, client_id=cid, public_card=False)
        await interaction.response.edit_message(
            content=copy_text,
            embed=embed,
            view=ShareBotView(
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
        embed = discord.Embed(
            title=tr(lang, f"🔗 同班 10 秒分享碼已產生：{code}", f"🔗 Classmate Share Code Ready: {code}"),
            description=tr(
                lang,
                "**長按本訊息 → 點「複製文字」**，即可只複製上方純分享碼傳給同班同學（**不含你個人的選修或隱私**）！\n"
                f"同學收到後敲 `/setup` → 點 **「🔗 輸分享碼」** 貼上 `{code}` 即可 10 秒套用。\n"
                "💡 想之後改課表或颱風校準自動同步給全班？改用 **`/class`** 發布託管班別加入碼（`CLS-XXXXXX`）！",
                "**Long-press this message → Copy Text** to copy ONLY the code above for your classmates (**never includes your personal electives or private info**).\n"
                f"They can run `/setup` → **`🔗 Share Code`** and paste `{code}` to apply in 10 seconds!\n"
                "💡 Want future timetable or typhoon calibration updates to auto-sync? Use **`/class`** to publish a managed class (`CLS-XXXXXX`)!",
            ),
            color=0x22C55E,
        )
        install_links = build_bot_share_links(resolve_interaction_client_id(interaction))
        install_view: discord.ui.View | None = None
        if install_links["user_install_url"]:
            install_view = discord.ui.View(timeout=None)
            install_view.add_item(
                discord.ui.Button(
                    label=tr(lang, "➕ 同學未裝機器人？點此 1 秒安裝", "➕ Classmate new? Install Bot"),
                    style=discord.ButtonStyle.link,
                    url=install_links["user_install_url"],
                )
            )
        send_kwargs: dict[str, Any] = {
            "content": code,
            "embed": embed,
            "ephemeral": (not is_bot_dm(interaction)),
        }
        if install_view is not None:
            send_kwargs["view"] = install_view
        await interaction.response.send_message(**send_kwargs)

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
                "以後升班或重設時，點 `/setup` → `📄 課表匯入` → `📄 上傳 PDF` 直接上傳這份 `.json` 檔就能秒還原哦！",
                "💾 **Exported your personal timetable JSON backup** (lessons, bell times & day reminders)!\n"
                "To restore later, run `/setup` → `📄 Timetable` → `📄 Upload PDF` and upload this `.json` file.",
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
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"⚠️ **確定要刪除你在本機器人內的全部個人課表、校準與分享碼嗎？**（此操作無法復原）{warn_zh}",
                f"⚠️ **Permanently delete all your timetable, calibration, and share-code data?** (Cannot be undone){warn_en}",
            ),
            embed=None,
            view=ConfirmDeleteView(self.db, self.cooldowns, self.user_id),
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
    ) -> None:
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
            view=CalendarMenuView(self.db, self.cooldowns, self.user_id, force_bind=False),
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
            view=TimetableMenuView(self.db, self.cooldowns, self.user_id),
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
            view=PersonalMenuView(self.db, self.cooldowns, self.user_id),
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
            view=DmPushSettingsView(self.db, self.cooldowns, self.user_id),
        )

    async def _on_quick_redeem(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            ShareCodeRedeemModal(self.db, self.cooldowns, self.user_id, lang_override=self.lang)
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
            view=MoreMenuView(self.db, self.cooldowns, self.user_id),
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
            view=LanguagePickerView(self.db, self.cooldowns, self.user_id),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await handle_ui_error(self.db, interaction, error, source="SetupDashboardView")
