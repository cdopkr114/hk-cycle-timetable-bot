"""Calibrate cycle anchors and edit offline events."""

from __future__ import annotations

import re
import secrets
from typing import Any

import discord

from db import CooldownManager, TimetableDB
from i18n import normalize_lang, tr
from schedule_engine import (
    calibration_cycle_length,
    expand_date_ranges,
    format_date_spans,
    normalize_week_parity,
    parse_date_ranges_text,
    parse_flexible_date,
)
from timetable_service import calibration_revision, reset_calibration, save_calibration
from ui_setup_common import (
    _OwnerScopedModal,
    _SetupNavigation,
    StaleProfileError,
    timetable_revision,
    _dashboard_for_user,
    _user_lang,
    edit_or_send_modal_response,
    editor_context,
    handle_ui_error,
    reject_stale_edit,
)
from ui_setup_common import _localize_modal_err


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
        self._source = calibration_revision(user)
        today_iso = self.setup.local_now().date().isoformat()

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
        if self._source != calibration_revision(user):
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
            updated = save_calibration(self.db, self.user_id, self._source, cal_payload_wk)
            if updated is None:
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
                    view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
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
        updated = save_calibration(self.db, self.user_id, self._source, cal_payload)
        if updated is None:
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
                view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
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
            view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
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


class CalibrationView(_SetupNavigation, discord.ui.View):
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
            view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
        )

    async def _on_set_day(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            self._open(CalibrationModal, self.db, self.user_id, cooldowns=self.cooldowns, from_setup=self.from_setup)
        )

    async def _on_reset(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        try:
            reset_calibration(self.db, self.user_id, self._revision)
        except StaleProfileError:
            await reject_stale_edit(interaction, lang)
            return
        msg = tr(lang, "✅ 已清除手動覆蓋，恢復跟隨學校原校曆！", "✅ Manual calibration cleared — back to original school calendar!")
        if self.from_setup:
            embed, _ = _dashboard_for_user(self.db, self.user_id)
            await interaction.response.edit_message(
                content=msg,
                embed=embed,
                view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
            )
        else:
            await interaction.response.edit_message(
                content=msg,
                embed=None,
                view=self._open(CalibrationView, self.db, self.user_id, self.cooldowns, from_setup=False),
            )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await handle_ui_error(self.db, interaction, error, source="CalibrationView")
