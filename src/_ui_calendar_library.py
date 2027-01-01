#!/usr/bin/env python3
"""
_ui_calendar_library.py
School calendar library & immutable snapshot UI views/modals (extracted from ui_setup.py):
- Searchable HK schools directory (live cycle .ics / events .ics / official web calendars)
- Immutable school calendar snapshots search, preview, weekday cross-check & 1-tap adopt
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

import discord

from calendar_parser import (
    get_calendar_ai_conversion_prompt,
    validate_calendar_json_with_weekday_crosscheck,
)
from calendar_service import adopt_snapshot, publish_snapshot, select_library_calendar
from _ui_network import try_invitation
from db import CooldownManager, TimetableDB, infer_academic_year
from i18n import to_zh_hans, tr
from ui_setup_common import (
    apply_or_confirm_exit,
    _OwnerScopedModal,
    _SetupNavigation,
    StaleProfileError,
    reject_stale_edit,
    timetable_revision,
    _OwnerScopedSubMenu,
    decode_json_attachment,
    read_attachment,
    _dashboard_for_user,
    _user_lang,
    clamp_content,
    edit_or_send_modal_response,
    handle_ui_error,
    is_bot_dm,
)

MAX_CALENDAR_JSON_BYTES = 512 * 1024  # 512 KB


def build_snapshot_preview_text(
    draft: dict[str, Any],
    *,
    warnings: list[str] | None = None,
    checked_weekdays: int = 0,
    lang: str = "zh-Hant",
) -> str:
    """Format the 5-second human confirmation preview card before publishing an immutable snapshot."""
    s = draft.get("summary") or {}
    c_mode = draft.get("calendar_mode")
    if c_mode == "odd_even":
        mode_txt = tr(lang, "單雙周 (Week A/B)", "Odd/Even Week (Week A/B)")
    elif c_mode == "weekly":
        mode_txt = tr(lang, "固定星期一至五", "Fixed Weekly (Mon–Fri)")
    else:
        mode_txt = tr(lang, f"循環周 Day 1–{draft.get('cycle_length', 6)}", f"Cycle Day 1–{draft.get('cycle_length', 6)}")
    src_url = draft.get("source_url") or tr(lang, "未填（僅結構化日曆資料）", "Not provided (structured JSON only)")
    if checked_weekdays > 0:
        check_txt = tr(lang, f"通過 {checked_weekdays} 個跨月星期指紋 ✅", f"Passed {checked_weekdays} weekday cross-checks ✅")
    else:
        check_txt = tr(lang, "未附帶星期指紋 ⚠️（請人工檢查日期）", "No weekday checks provided ⚠️ (verify dates)")
    lines = [
        tr(
            lang,
            "🔍 **請花 5 秒核對校曆摘要（JSON 驗證 · 未核對前不會存入資料庫）：**",
            "🔍 **Please review this calendar summary (5-sec check before saving):**",
        ),
        tr(
            lang,
            f"- 🏫 學校：**{draft['school_name']}**（學年 `{draft['academic_year']}` · {mode_txt}）",
            f"- 🏫 School: **{draft['school_name']}** (`{draft['academic_year']}` · {mode_txt})",
        ),
        tr(lang, f"- 🌐 來源：`{src_url[:140]}`", f"- 🌐 Source: `{src_url[:140]}`"),
        tr(
            lang,
            f"- 📅 已解析：循環日 `{s.get('cycle_days', 0)}` 天 · 假期 `{s.get('holidays', 0)}` 段 · 考試 `{s.get('exams', 0)}` 段 · 壓縮 `{s.get('compressed', 0)}` 段 · 活動 `{s.get('events', 0)}` 條",
            f"- 📅 Parsed: `{s.get('cycle_days', 0)}` cycle days · `{s.get('holidays', 0)}` holidays · `{s.get('exams', 0)}` exams · `{s.get('compressed', 0)}` compressed · `{s.get('events', 0)}` events",
        ),
        tr(lang, f"- 🛡️ 星期交叉指紋校驗：`{check_txt}`", f"- 🛡️ Weekday Cross-Check: `{check_txt}`"),
    ]
    for w in (warnings or [])[:3]:
        lines.append(f"- ⚠️ {to_zh_hans(w) if lang == 'zh-Hans' else w}")
    lines.append(
        tr(
            lang,
            "\n⚠️ 存入共享庫後，其他用戶也可搜尋此校曆。請先移除個人資料和私人連結。快照不可覆寫。",
            "\n⚠️ Other users can find this calendar in the shared library. Remove personal data and private links before publishing. Snapshots cannot be overwritten.",
        )
    )
    return clamp_content("\n".join(lines), 1950)


class CalendarSearchModal(_OwnerScopedModal):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(title=tr(lang, "🔎 搜尋本校現成校曆快照", "🔎 Search School Calendar Library")[:45])
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.lang = lang
        self._revision = timetable_revision(db.get_user(self.user_id))

        self.query_input = discord.ui.TextInput(
            placeholder=tr(
                lang,
                "例如：Example / example.edu.hk / CAL-7F3K9A",
                "e.g. Example / example.edu.hk / CAL-7F3K9A",
            ),
            required=True,
            max_length=320,
            style=discord.TextStyle.paragraph,
        )
        self.year_input = discord.ui.TextInput(
            default=infer_academic_year(),
            placeholder="e.g. 2026-27",
            required=False,
            max_length=9,
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "學校名稱、網域或快照編號 (CAL-XXXXXX)", "School Name, Domain, or Snapshot ID")[:45],
                component=self.query_input,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "學年篩選（選填，留空搜全部學年）", "Academic Year (Optional)")[:45],
                component=self.year_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        q = self.query_input.value.strip()
        if await try_invitation(self, interaction, lang, q, required="CAL"):
            return
        yr = (self.year_input.value or "").strip()
        is_exact_snap_id = bool(re.fullmatch(r"CAL-[A-Z0-9]{6}", q, re.I))
        dir_matches = self.db.search_directory_schools(q, limit=18)
        snaps = self.db.search_calendar_snapshots(q, academic_year=("" if is_exact_snap_id else yr), limit=12)
        other_year_snaps: list[dict[str, Any]] = []
        if not snaps and yr and not is_exact_snap_id:
            other_year_snaps = self.db.search_calendar_snapshots(q, academic_year="", limit=12)
        total_found = len(dir_matches) + len(snaps)
        if total_found == 0:
            if other_year_snaps:
                await edit_or_send_modal_response(
                    interaction,
                    content=tr(
                        lang,
                        f"🔍 暫未找到符合「`{q}`」於學年 `{yr}` 的校曆快照（但其他學年共有 `{len(other_year_snaps)}` 份）。\n"
                        "👇 可點下方按鈕查看其他學年快照，或上傳本學年新校曆 JSON：",
                        f"🔍 No calendar snapshots matched `{q}` for `{yr}` (`{len(other_year_snaps)}` found in other academic years).\n"
                        "👇 Tap below to browse all academic years, or upload this year's calendar JSON:",
                    ),
                    embed=None,
                    view=self._open(CalendarLibraryView,
                        self.db,
                        self.cooldowns,
                        self.user_id,
                        all_years_query=(q, other_year_snaps),
                    ),
                )
                return
            await edit_or_send_modal_response(
                interaction,
                content=tr(
                    lang,
                    f"🔍 資料庫暫未收錄符合「`{q}`」的學校校曆。\n"
                    "👇 可直接點下方 **「📥 貼校曆 JSON」** 或 **「📋 校曆 Prompt」**，成為本校第一位建檔同學！",
                    f"🔍 No saved school calendars found matching `{q}`.\n"
                    "👇 Tap **`📥 Paste Cal JSON`** or **`📋 Cal Prompt`** below to be the first to contribute your school!",
                ),
                embed=None,
                view=self._open(CalendarLibraryView, self.db, self.cooldowns, self.user_id),
            )
            return
        year_note = (
            tr(
                lang,
                f"\n💡 提示：`{yr}` 學年暫無快照，但其他學年尚有 `{len(other_year_snaps)}` 份（留空學年即可搜尋全部）。",
                f"\n💡 Note: No snapshots for `{yr}` (`{len(other_year_snaps)}` in other years — leave year blank to view all).",
            )
            if other_year_snaps
            else ""
        )
        await edit_or_send_modal_response(
            interaction,
            content=clamp_content(
                tr(
                    lang,
                    f"🏫 找到 `{total_found}` 份相關學校校曆（校曆目錄 `{len(dir_matches)}` 間 · 校曆快照 `{len(snaps)}` 份），請從下方下拉選單點選一秒綁定：{year_note}",
                    f"🏫 Found `{total_found}` matching calendar(s) (`{len(dir_matches)}` directory schools · `{len(snaps)}` snapshot(s)) — pick one below to bind instantly:{year_note}",
                )
            ),
            embed=None,
            view=self._open(CalendarSnapshotPickerView,
                self.db,
                self.cooldowns,
                self.user_id,
                snaps,
                ics_schools=dir_matches,
            ),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="CalendarSearchModal")


class PasteCalendarJsonModal(_OwnerScopedModal):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(title=tr(lang, "📥 貼上校曆 AI JSON（含星期交叉校驗）", "📥 Paste Calendar JSON")[:45])
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.lang = lang

        self.json_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            placeholder='{"school_name": "Example School", "academic_year": "2026-27", "weekday_checks": [...]}',
            required=True,
            max_length=4000,
        )
        self.source_url_input = discord.ui.TextInput(
            placeholder="https://www.yourschool.edu.hk/school-calendar.pdf",
            required=False,
            max_length=400,
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "貼上校曆 JSON（支援 ```json 程式碼框）", "Paste Calendar JSON (supports ```json)")[:45],
                component=self.json_input,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "學校官網校曆頁／PDF 連結（選填）", "School Calendar Page / PDF URL (Optional)")[:45],
                component=self.source_url_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        res = validate_calendar_json_with_weekday_crosscheck(
            self.json_input.value,
            default_source_url=self.source_url_input.value,
        )
        if not res["ok"]:
            err_msg = to_zh_hans(res["error"]) if lang == "zh-Hans" else res["error"]
            if len((self.json_input.value or "").strip()) >= 3900:
                err_msg += tr(
                    lang,
                    "\n\n⚠️ **偵測到貼入內容已達 Discord 彈窗 4000 字上限（極可能已被截斷）！**\n"
                    "👉 請二選一解決：\n"
                    "1️⃣ 請 AI 重新輸出成 **「單行緊湊 JSON（無換行無縮進）」** 再貼上；\n"
                    "2️⃣ 存成 `.json` 檔改點 **「📄 傳校曆 JSON」** 直接上傳（無 4000 字上限）！",
                    "\n\n⚠️ **Input reached Discord's 4000-character modal limit (likely truncated)!**\n"
                    "👉 Two fixes:\n"
                    "1️⃣ Ask the AI to output **minified single-line JSON** and paste again; or\n"
                    "2️⃣ Save it as a `.json` file and upload via **`📄 Upload JSON`** (no char limit)!",
                )
            await interaction.response.send_message(clamp_content(err_msg), ephemeral=True)
            return

        draft = res["draft"]
        existing = self.db.find_snapshot_by_exact_source(
            source_url=draft["source_url"],
            academic_year=draft["academic_year"],
        )
        preview = build_snapshot_preview_text(
            draft,
            warnings=res["warnings"],
            checked_weekdays=res["checked_weekdays"],
            lang=lang,
        )
        await edit_or_send_modal_response(
            interaction,
            content=preview,
            embed=None,
            view=self._open(SnapshotPreviewConfirmView,
                self.db,
                self.cooldowns,
                self.user_id,
                draft,
                existing_match=existing,
            ),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="PasteCalendarJsonModal")


class UploadCalendarJsonModal(_OwnerScopedModal):
    """File upload modal for large school calendar JSON files (> 4000 chars)."""

    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(title=tr(lang, "📄 上傳學校校曆 JSON 檔案", "📄 Upload School Calendar JSON")[:45])
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.lang = lang
        self.file_upload = discord.ui.FileUpload(min_values=1, max_values=1, required=True)
        self.source_url_input = discord.ui.TextInput(
            placeholder="https://www.yourschool.edu.hk/school-calendar.pdf",
            required=False,
            max_length=400,
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "選擇校曆 .json 檔案（無 4000 字上限）", "Select Calendar .json File (No 4K limit)")[:45],
                description=tr(lang, "上限 512 KB；匯入前同樣執行日期＋星期交叉指紋校驗", "Max 512 KB; runs date + weekday cross-check before saving")[:100],
                component=self.file_upload,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "學校官網校曆頁／PDF 連結（選填）", "School Calendar Page / PDF URL (Optional)")[:45],
                component=self.source_url_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        files = self.file_upload.values
        if not files:
            await interaction.response.send_message(
                tr(lang, "⚠️ 請先選擇一個校曆 `.json` 檔案再送出哦！", "⚠️ Please select a `.json` calendar file first!"),
                ephemeral=True,
            )
            return
        att = files[0]
        fname = (getattr(att, "filename", "") or "").lower()
        ctype = (getattr(att, "content_type", "") or "").split(";", 1)[0].strip().lower()
        size = int(getattr(att, "size", 0) or 0)
        if not (fname.endswith((".json", ".txt")) or ctype in ("application/json", "text/plain")):
            await interaction.response.send_message(
                tr(lang, "⚠️ 請上傳 `.json`（或含純 JSON 的 `.txt`）校曆檔案哦！", "⚠️ Please upload a `.json` (or JSON `.txt`) file!"),
                ephemeral=True,
            )
            return
        if size > MAX_CALENDAR_JSON_BYTES:
            await interaction.response.send_message(
                tr(lang, "⚠️ 校曆 JSON 檔案超過 `512 KB` 上限。", "⚠️ Calendar JSON file exceeds the `512 KB` limit."),
                ephemeral=True,
            )
            return

        await interaction.response.defer()
        raw_bytes = await read_attachment(interaction, att, lang)
        if raw_bytes is None:
            return
        is_ephemeral = not is_bot_dm(interaction)
        if len(raw_bytes) > MAX_CALENDAR_JSON_BYTES:
            too_big = tr(lang, "⚠️ 校曆 JSON 檔案超過 `512 KB` 上限。", "⚠️ Calendar JSON file exceeds the `512 KB` limit.")
            try:
                await interaction.edit_original_response(
                    content=too_big,
                    embed=None,
                    view=self._open(CalendarLibraryView, self.db, self.cooldowns, self.user_id),
                )
            except discord.HTTPException:
                await interaction.followup.send(too_big, ephemeral=is_ephemeral)
            return
        raw_txt = await decode_json_attachment(interaction, raw_bytes, lang)
        if raw_txt is None:
            return
        file_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        res = validate_calendar_json_with_weekday_crosscheck(
            raw_txt,
            default_source_url=self.source_url_input.value,
        )
        if not res["ok"]:
            err_msg = clamp_content(to_zh_hans(res["error"]) if lang == "zh-Hans" else res["error"])
            try:
                await interaction.edit_original_response(
                    content=err_msg,
                    embed=None,
                    view=self._open(CalendarLibraryView, self.db, self.cooldowns, self.user_id),
                )
            except discord.HTTPException:
                await interaction.followup.send(err_msg, ephemeral=is_ephemeral)
            return

        draft = res["draft"]
        draft["source_sha256"] = file_sha256
        existing = self.db.find_snapshot_by_exact_source(
            source_url=draft["source_url"],
            source_sha256=file_sha256,
            academic_year=draft["academic_year"],
        )
        preview = build_snapshot_preview_text(
            draft,
            warnings=res["warnings"],
            checked_weekdays=res["checked_weekdays"],
            lang=lang,
        )
        confirm_view = self._open(SnapshotPreviewConfirmView,
            self.db,
            self.cooldowns,
            self.user_id,
            draft,
            existing_match=existing,
        )
        try:
            await interaction.edit_original_response(content=preview, embed=None, view=confirm_view)
        except discord.HTTPException:
            await interaction.followup.send(preview, view=confirm_view, ephemeral=is_ephemeral)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="UploadCalendarJsonModal")


class CalendarSnapshotPickerView(_SetupNavigation, discord.ui.View):
    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager,
        user_id: str,
        snapshots: list[dict[str, Any]],
        *,
        ics_schools: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(timeout=300)
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self._revision = timetable_revision(db.get_user(user_id))
        lang = _user_lang(db, self.user_id)
        self.lang = lang
        self.back_lib_btn.label = tr(lang, "⬅️ 返回校曆庫", "⬅️ Cal Library")
        self.home_btn.label = tr(lang, "🏠 返回設定主頁", "🏠 Home")
        dir_options: list[discord.SelectOption] = []
        for sch in (ics_schools or [])[:25]:
            s_name = sch.get("name") or sch.get("short_name") or sch["school_key"]
            c_len = int(sch.get("cycle_length") or 6)
            days_cnt = len(sch.get("cache_cycle_days") or {})
            ev_cnt = len(sch.get("cache_events") or {})
            mode = sch.get("calendar_mode")
            if sch.get("cycle_ics_url"):
                badge = "🌐"
                desc = tr(
                    lang,
                    f"官網即時 .ics · Day 1–{c_len}（已快取 {days_cnt} 天循環日）",
                    f"Live .ics · Day 1–{c_len} ({days_cnt} cached cycle days)",
                )
            elif sch.get("events_ics_url"):
                badge = "📅"
                if mode == "weekly":
                    desc = tr(
                        lang,
                        f"官網活動 .ics · 固定週一至五（已快取 {ev_cnt} 條活動／假期）",
                        f"Events .ics · Mon–Fri ({ev_cnt} cached holidays/events)",
                    )
                else:
                    desc = tr(
                        lang,
                        f"官網活動 .ics · 循環周＋官方假期（已快取 {ev_cnt} 條活動）",
                        f"Events .ics · Cycle + official holidays ({ev_cnt} events)",
                    )
            else:
                badge = "🔗"
                if mode == "weekly":
                    desc = tr(
                        lang,
                        "官網動態校曆 · 固定週一至五（附官網校曆連結）",
                        "Web Calendar · Mon–Fri (with official calendar URL)",
                    )
                else:
                    desc = tr(
                        lang,
                        "官網動態校曆 · 離線循環（綁定後點校準設 Day X）",
                        "Web Calendar · Cycle (tap Calibrate for Day X)",
                    )
            dir_options.append(
                discord.SelectOption(
                    label=f"{badge} {s_name}"[:100],
                    value=f"ics:{sch['school_key']}",
                    description=desc[:100],
                )
            )
        snap_options: list[discord.SelectOption] = []
        for s in snapshots[:25]:
            snap_options.append(
                discord.SelectOption(
                    label=f"🏫 {s['school_name']} ({s['academic_year']})"[:100],
                    value=s["snapshot_id"],
                    description=tr(
                        lang,
                        f"編號 {s['snapshot_id']} · 已被 {s['adopt_count']} 位同校同學採用",
                        f"ID {s['snapshot_id']} · Adopted by {s['adopt_count']} student(s)",
                    )[:100],
                )
            )
        self._options: dict[str, str] = {}

        def _register_options(opts: list[discord.SelectOption], prefix: str) -> None:
            for index, option in enumerate(opts):
                original = option.value
                if len(original) > 100:
                    option.value = f"{prefix}:{index}"
                self._options[option.value] = original

        if dir_options and snap_options and len(dir_options) + len(snap_options) > 25:
            _register_options(dir_options, "dir")
            _register_options(snap_options, "snap")
            # Move row-1 buttons to row 2 before adding the second full-width Select on row 1
            self.remove_item(self.back_lib_btn)
            self.remove_item(self.home_btn)
            dir_sel = discord.ui.Select(
                placeholder=tr(lang, "🌐 選擇官網校曆目錄一秒綁定...", "🌐 Choose a school directory entry..."),
                options=dir_options,
                row=0,
            )
            dir_sel.callback = self._on_select  # type: ignore[method-assign]
            self.add_item(dir_sel)
            snap_sel = discord.ui.Select(
                placeholder=tr(lang, "🏫 選擇校曆快照一秒套用...", "🏫 Choose a community snapshot..."),
                options=snap_options,
                row=1,
            )
            snap_sel.callback = self._on_select  # type: ignore[method-assign]
            self.add_item(snap_sel)
            self.back_lib_btn.row = 2
            self.home_btn.row = 2
            self.add_item(self.back_lib_btn)
            self.add_item(self.home_btn)
        else:
            combined = dir_options + snap_options
            _register_options(combined, "entry")
            sel = discord.ui.Select(
                placeholder=tr(lang, "選擇貴校已收錄的校曆一秒綁定...", "Choose a school calendar to bind instantly..."),
                options=combined,
                row=0,
            )
            sel.callback = self._on_select  # type: ignore[method-assign]
            self.add_item(sel)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(tr(lang, "只有本人可以操作哦。", "Only the owner can use this."), ephemeral=True)
            return
        values = (interaction.data or {}).get("values") or []
        if len(values) != 1 or values[0] not in self._options:
            await reject_stale_edit(interaction, lang)
            return
        picked = self._options[values[0]]
        async def apply(interaction: discord.Interaction) -> None:
            try:
                directory = picked.startswith("ics:")
                bound, adopted, self._revision = select_library_calendar(
                    self.db, self.user_id, self._revision, picked[4:] if directory else picked, directory=directory,
                )
            except StaleProfileError:
                await reject_stale_edit(interaction, lang)
                return
            if picked.startswith("ics:"):
                if bound is None:
                    await interaction.response.send_message(
                        tr(lang, "⚠️ 找不到該學校校曆。", "⚠️ School calendar not found."),
                        ephemeral=True,
                    )
                    return
                embed, _ = _dashboard_for_user(self.db, self.user_id)
                days_cnt = len(bound.get("cache_cycle_days") or {})
                ev_cnt = len(bound.get("cache_events") or {})
                mode = bound.get("calendar_mode")
                page_url = bound.get("calendar_page_url") or ""
                if bound.get("cycle_ics_url"):
                    msg = tr(
                        lang,
                        f"✅ **已一鍵綁定官網即時校曆！**（**{bound['name']}** · Day 1–{bound['cycle_length']} · 已快取 `{days_cnt}` 天循環日）",
                        f"✅ **Bound live `.ics` school calendar!** (**{bound['name']}** · Day 1–{bound['cycle_length']} · `{days_cnt}` cached cycle days)",
                    )
                elif bound.get("events_ics_url"):
                    if mode == "weekly":
                        msg = tr(
                            lang,
                            f"✅ **已綁定官網活動 `.ics`（固定週一至五）！**（**{bound['name']}** · 已載入 `{ev_cnt}` 條官方假期與活動，立即生效！）",
                            f"✅ **Bound official events `.ics` (Fixed Mon–Fri)!** (**{bound['name']}** · `{ev_cnt}` official holidays & events loaded!)",
                        )
                    else:
                        msg = tr(
                            lang,
                            f"✅ **已綁定官網活動 `.ics`！**（**{bound['name']}** · 已載入 `{ev_cnt}` 條官方假期與活動）\n"
                            "💡 因貴校 `.ics` 未標註 Day 1–N，點 **「📅 管理校曆 → 🌀 颱風校準」** 設定今天是 Day X 即可自動推算循環日！",
                            f"✅ **Bound official events `.ics`!** (**{bound['name']}** · `{ev_cnt}` official holidays & events loaded)\n"
                            "💡 Tap **`📅 Manage Cal → 🌀 Calibrate`** once to set today's Day X for cycle calculation!",
                        )
                else:
                    url_note = f"\n🌐 {page_url}" if page_url else ""
                    if mode == "weekly":
                        msg = tr(
                            lang,
                            f"✅ **已綁定學校（固定週一至五）！**（**{bound['name']}** · 已套用香港公眾假期）{url_note}",
                            f"✅ **Bound school (Fixed Mon–Fri)!** (**{bound['name']}** · HK public holidays enabled){url_note}",
                        )
                    else:
                        msg = tr(
                            lang,
                            f"✅ **已綁定學校官網校曆目錄！**（**{bound['name']}**）{url_note}\n"
                            "💡 點 **「📅 管理校曆 → 🌀 颱風校準」** 設定今天是 Day X 即可自動推算循環日（亦可點「✏️ 假期與考試」補充校假）！",
                            f"✅ **Bound school from directory!** (**{bound['name']}**){url_note}\n"
                            "💡 Tap **`📅 Manage Cal → 🌀 Calibrate`** once to set today's Day X (or **`✏️ Holidays`** to add school holidays)!",
                        )
                await interaction.response.edit_message(
                    content=msg,
                    embed=embed,
                    view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
                )
                return
            if adopted is None:
                await interaction.response.send_message(
                    tr(lang, "⚠️ 找不到該校曆快照。", "⚠️ Calendar snapshot not found."),
                    ephemeral=True,
                )
                return
            snap, _ = adopted
            embed, _ = _dashboard_for_user(self.db, self.user_id)
            await interaction.response.edit_message(
                content=tr(
                    lang,
                    f"✅ **已套用同校校曆快照 `{snap['snapshot_id']}`！**（{snap['school_name']} · {snap['academic_year']} · 共 `{snap['adopt_count']}` 位同學採用）",
                    f"✅ **Adopted calendar snapshot `{snap['snapshot_id']}`!** ({snap['school_name']} · {snap['academic_year']} · `{snap['adopt_count']}` user(s))",
                ),
                embed=embed,
                view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
            )

        await apply_or_confirm_exit(self, interaction, tr(lang, "新校曆", "new calendar"), apply)

    @discord.ui.button(label="⬅️ 返回校曆庫", style=discord.ButtonStyle.secondary, row=1)
    async def back_lib_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        lang = _user_lang(self.db, self.user_id)
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(tr(lang, "只有本人可以操作哦。", "Only the owner can use this."), ephemeral=True)
            return
        await interaction.response.edit_message(
            content=tr(
                lang,
                "🏫 **校級校曆快照庫（一人建檔、全校秒共用）**：",
                "🏫 **School Calendar Library (built once, shared by the whole school)**:",
            ),
            embed=None,
            view=self._open(CalendarLibraryView, self.db, self.cooldowns, self.user_id),
        )

    @discord.ui.button(label="🏠 返回設定主頁", style=discord.ButtonStyle.secondary, row=1)
    async def home_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        lang = _user_lang(self.db, self.user_id)
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(tr(lang, "只有本人可以操作哦。", "Only the owner can use this."), ephemeral=True)
            return
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await handle_ui_error(self.db, interaction, error, source="CalendarSnapshotPickerView")


class SnapshotPreviewConfirmView(_SetupNavigation, discord.ui.View):
    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager,
        user_id: str,
        draft: dict[str, Any],
        *,
        existing_match: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(timeout=600)
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self._revision = timetable_revision(db.get_user(user_id))
        self.draft = draft
        self.existing_match = existing_match
        self._consumed = False
        lang = _user_lang(db, self.user_id)
        self.lang = lang
        self.confirm_publish_btn.label = tr(lang, "✅ 存入共享校曆庫並套用", "✅ Publish & Apply")
        self.cancel_btn.label = tr(lang, "⬅️ 取消返回", "⬅️ Cancel")
        if existing_match is not None:
            adopt_btn = discord.ui.Button(
                label=tr(
                    lang,
                    f"🔗 直接套用同源快照 ({existing_match['snapshot_id']})",
                    f"🔗 Adopt Existing ({existing_match['snapshot_id']})",
                )[:80],
                style=discord.ButtonStyle.primary,
                row=0,
            )
            adopt_btn.callback = self._adopt_existing  # type: ignore[method-assign]
            self.add_item(adopt_btn)

    async def _adopt_existing(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        if str(interaction.user.id) != self.user_id or self.existing_match is None:
            await interaction.response.send_message(tr(lang, "只有本人可以確認哦。", "Only the owner can confirm."), ephemeral=True)
            return
        if self._consumed:
            await reject_stale_edit(interaction, lang)
            return
        async def apply(interaction: discord.Interaction) -> None:
            try:
                adopted = adopt_snapshot(
                    self.db, self.user_id, self._revision, self.existing_match["snapshot_id"],
                )
            except StaleProfileError:
                await reject_stale_edit(interaction, lang)
                return
            if adopted is None:
                await interaction.response.send_message(
                    tr(
                        lang,
                        "⚠️ 該校曆快照剛才已被移除，請改點綠色按鈕存入新快照！",
                        "⚠️ That snapshot is no longer available — tap the green button to save a fresh snapshot!",
                    ),
                    ephemeral=True,
                )
                return
            self._consumed = True
            snap, _ = adopted
            embed, _ = _dashboard_for_user(self.db, self.user_id)
            await interaction.response.edit_message(
                content=tr(
                    lang,
                    f"✅ **已套用同校同源快照 `{snap['snapshot_id']}`！**",
                    f"✅ **Adopted matching school snapshot `{snap['snapshot_id']}`!**",
                ),
                embed=embed,
                view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
            )

        await apply_or_confirm_exit(self, interaction, tr(lang, "現有校曆快照", "saved calendar"), apply)

    @discord.ui.button(label="✅ 存入共享校曆庫並套用", style=discord.ButtonStyle.success, row=0)
    async def confirm_publish_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        lang = _user_lang(self.db, self.user_id)
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(tr(lang, "只有本人可以確認哦。", "Only the owner can confirm."), ephemeral=True)
            return
        if self._consumed:
            await reject_stale_edit(interaction, lang)
            return
        async def apply(interaction: discord.Interaction) -> None:
            try:
                adopted = publish_snapshot(self.db, self.user_id, self._revision, self.draft)
            except StaleProfileError:
                await reject_stale_edit(interaction, lang)
                return
            self._consumed = True
            snap, _ = adopted
            embed, _ = _dashboard_for_user(self.db, self.user_id)
            await interaction.response.edit_message(
                content=tr(
                    lang,
                    f"🎉 **校曆快照 `{snap['snapshot_id']}` 已建立並套用！**\n"
                    f"以後同校同學只要搜尋 **{snap['school_name']}** 或輸入 `{snap['snapshot_id']}` 就能 1 秒直接使用啦！",
                    f"🎉 **Calendar snapshot `{snap['snapshot_id']}` published & applied!**\n"
                    f"Your schoolmates can now search **{snap['school_name']}** or `{snap['snapshot_id']}` to apply it in 1 second!",
                ),
                embed=embed,
                view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
            )

        await apply_or_confirm_exit(self, interaction, tr(lang, "新校曆快照", "new calendar snapshot"), apply)

    @discord.ui.button(label="⬅️ 取消返回", style=discord.ButtonStyle.secondary, row=1)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        lang = _user_lang(self.db, self.user_id)
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(tr(lang, "只有本人可以操作哦。", "Only the owner can use this."), ephemeral=True)
            return
        if self._consumed:
            await reject_stale_edit(interaction, lang)
            return
        self._consumed = True
        await interaction.response.edit_message(
            content=tr(lang, "已取消儲存校曆草稿。", "Cancelled saving calendar draft."),
            embed=None,
            view=self._open(CalendarLibraryView, self.db, self.cooldowns, self.user_id),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await handle_ui_error(self.db, interaction, error, source="SnapshotPreviewConfirmView")


class CalendarLibraryView(_OwnerScopedSubMenu):
    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager | None,
        user_id: str,
        *,
        show_prompt_btn: bool = True,
        all_years_query: tuple[str, list[dict[str, Any]]] | None = None,
    ) -> None:
        super().__init__(db, cooldowns, user_id)
        lang = _user_lang(db, self.user_id)
        self.lang = lang
        self._all_years_query = all_years_query
        snap_count = db.count_calendar_snapshots()
        dir_counts = db.count_directory_schools()

        if all_years_query is not None:
            _, other_snaps = all_years_query
            all_yr_btn = discord.ui.Button(
                label=tr(lang, f"🔎 查看全部學年 ({len(other_snaps)})", f"🔎 Search All Years ({len(other_snaps)})")[:80],
                style=discord.ButtonStyle.primary,
                row=0,
            )
            all_yr_btn.callback = self._on_search_all_years  # type: ignore[method-assign]
            self.add_item(all_yr_btn)

        if snap_count + dir_counts["total"] > 0:
            search_btn = discord.ui.Button(label=tr(lang, "🔎 搜尋校曆庫", "🔎 Search"), style=discord.ButtonStyle.primary, row=0)
            search_btn.callback = self._on_search  # type: ignore[method-assign]
            self.add_item(search_btn)

        paste_btn = discord.ui.Button(label=tr(lang, "📥 貼校曆 JSON", "📥 Paste Cal JSON"), style=discord.ButtonStyle.success, row=0)
        paste_btn.callback = self._on_paste_cal_json  # type: ignore[method-assign]
        self.add_item(paste_btn)

        upload_btn = discord.ui.Button(label=tr(lang, "📄 傳校曆 JSON", "📄 Upload JSON"), style=discord.ButtonStyle.success, row=0)
        upload_btn.callback = self._on_upload_cal_json  # type: ignore[method-assign]
        self.add_item(upload_btn)

        if show_prompt_btn:
            prompt_btn = discord.ui.Button(label=tr(lang, "📋 校曆 Prompt", "📋 Cal Prompt"), style=discord.ButtonStyle.secondary, row=1)
            prompt_btn.callback = self._on_prompt  # type: ignore[method-assign]
            self.add_item(prompt_btn)

        back_btn = discord.ui.Button(label=tr(lang, "⬅️ 返回主頁", "⬅️ Back"), style=discord.ButtonStyle.secondary, row=1)
        back_btn.callback = self._on_back  # type: ignore[method-assign]
        self.add_item(back_btn)

    async def _on_search_all_years(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        if not self._all_years_query:
            await self._on_search(interaction)
            return
        q, _ = self._all_years_query
        snaps = self.db.search_calendar_snapshots(q, academic_year="", limit=12)
        if not snaps:
            await interaction.response.edit_message(
                content=tr(lang, f"🔍 找不到符合「`{q}`」的校曆快照。", f"🔍 No snapshots found for `{q}`."),
                embed=None,
                view=self._open(CalendarLibraryView, self.db, self.cooldowns, self.user_id),
            )
            return
        await interaction.response.edit_message(
            content=tr(
                lang,
                f"🏫 在全部學年找到 `{len(snaps)}` 份符合「`{q}`」的校曆快照，請核對學年後點選套用：",
                f"🏫 Found `{len(snaps)}` snapshot(s) for `{q}` across all years — check the year before adopting:",
            ),
            embed=None,
            view=self._open(CalendarSnapshotPickerView, self.db, self.cooldowns, self.user_id, snaps),
        )

    async def _on_search(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(self._open(CalendarSearchModal, self.db, self.cooldowns, self.user_id))

    async def _on_paste_cal_json(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(self._open(PasteCalendarJsonModal, self.db, self.cooldowns, self.user_id))

    async def _on_upload_cal_json(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(self._open(UploadCalendarJsonModal, self.db, self.cooldowns, self.user_id))

    async def _on_prompt(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        desc = tr(
            lang,
            "1️⃣ 先遮蓋姓名、學號、私人連結等資料，再把校曆 PDF 或截圖交給你信任的 AI。長按本訊息可複製提示詞。\n"
            "2️⃣ 把產生的 JSON 貼到「貼校曆 JSON」，或上傳 JSON 檔案。保存前可先核對。\n"
            "💡 按鈕閒置約 30 分鐘會失效，私訊也一樣。保留 JSON，重開 `/setup` → 校曆設定（或管理校曆 → 更換校曆）→ 校曆庫。",
            "1️⃣ Hide names, student IDs and private links before sending the PDF or image to a trusted AI. Long-press to copy the prompt.\n"
            "2️⃣ Paste or upload the resulting calendar JSON. Review before publishing.\n"
            "💡 Buttons time out after about 30 idle minutes, even in DMs. Keep your JSON. Reopen `/setup` → Calendar (or Manage → Change) → Cal Lib.",
        )
        embed = discord.Embed(
            title=tr(lang, "📋 校曆轉 JSON 操作步驟", "📋 School Calendar JSON Import Steps"),
            description=desc,
            color=0x5865F2,
        )
        embed.set_footer(
            text=tr(
                lang,
                "🛡️ 內含日期＋星期交叉指紋校驗，防止 AI 讀表串列",
                "🛡️ Built-in date + weekday cross-check prevents AI column-shift hallucinations",
            )
        )
        await interaction.response.edit_message(
            content=get_calendar_ai_conversion_prompt(lang),
            embed=embed,
            view=self._open(CalendarLibraryView, self.db, self.cooldowns, self.user_id, show_prompt_btn=False),
        )

    async def _on_back(self, interaction: discord.Interaction) -> None:
        await self._go_home(interaction)
