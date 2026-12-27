#!/usr/bin/env python3
"""
_ui_lesson_editor.py
Visual interactive timetable editor, pre-filled single-lesson / day-tip modals,
custom bell schedule editor, and personal JSON backup exporter (extracted from ui_setup.py).
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any

import discord

from db import CooldownManager, TimetableDB
from hk_holidays import (
    DEFAULT_SUBJECTS,
    build_auto_day_reminders,
    lookup_subject_meta,
    merge_subject_metadata,
    matches_auto_tip,
)
from i18n import normalize_lang, to_zh_hans, tr
from schedule_engine import format_cycle_slot_label
from timetable_parser import (
    _normalize_group_key,
    build_bell_schedule_from_periods,
    build_elective_option_entries,
    elective_slot_defaults,
    format_bell_periods_text,
    guard_partial_regular_bell,
    parse_bell_periods_text,
)
from ui_setup_common import (
    _OwnerScopedModal,
    _OwnerScopedSubMenu,
    _dashboard_for_user,
    _user_lang,
    edit_or_send_modal_response,
    editor_context,
    handle_ui_error,
    reject_stale_edit,
)


def _sync_raw_template_lesson(
    user: dict[str, Any],
    day_key: str,
    period_num: int,
    new_entry: dict[str, Any] | None,
    *,
    is_manager: bool = False,
) -> dict[str, Any] | None:
    """Keep raw_class_template['grid'] in sync with manual edits (including elective slots replaced by a manager or cleared)."""
    raw_tpl = user.get("raw_class_template")
    if not isinstance(raw_tpl, dict) or not isinstance(raw_tpl.get("grid"), dict):
        return None
    tpl_copy = dict(raw_tpl)
    grid_copy = {str(k): list(v) for k, v in raw_tpl["grid"].items()}
    elec_groups = raw_tpl.get("elective_groups") or {}
    elec_keys = {_normalize_group_key(k) for k in elec_groups.keys()}
    day_rows = [dict(it) for it in grid_copy.get(day_key, [])]
    idx = next((i for i, it in enumerate(day_rows) if int(it.get("period", -1)) == period_num), None)
    is_elec_slot = idx is not None and _normalize_group_key(str(day_rows[idx].get("subject") or "")) in elec_keys
    if is_elec_slot and new_entry is not None:
        # Preserve the elective placeholder whenever the user (including a class manager!)
        # only tweaks room/teacher on their chosen elective without replacing the subject itself.
        sel_map = raw_tpl.get("selected_electives") or {}
        slot_gk = _normalize_group_key(str(day_rows[idx].get("subject") or ""))
        matched_sel = next((str(v) for k, v in sel_map.items() if _normalize_group_key(k) == slot_gk), "")
        raw_group_opts = next(
            (opts for k, opts in elec_groups.items() if _normalize_group_key(k) == slot_gk),
            [],
        )
        matched_entry = next(
            (e for e in build_elective_option_entries(raw_group_opts) if e["option_id"].upper() == matched_sel.upper()),
            None,
        )
        sel_subj = (
            matched_entry["subject"].strip().upper()
            if matched_entry is not None
            else matched_sel.split("#", 1)[0].strip().upper()
        )
        if sel_subj and str(new_entry.get("subject") or "").strip().upper() == sel_subj:
            edits = dict(raw_tpl.get("personal_lesson_edits") or {})
            teacher, room, special = elective_slot_defaults(day_rows[idx], matched_sel, matched_entry or {})
            # Keep the displayed row in sync immediately when the user restores
            # the inherited special room, even before the next class publication.
            if special and new_entry.get("room") == room:
                new_entry["note"] = f"特例課室 {room}"
            # Keep both values for older readers. Only the marked field follows
            # the class, so an explicitly cleared value can remain empty.
            actual = {field: new_entry.get(field) or "" for field in ("teacher", "room")}
            same_teacher = actual["teacher"] == teacher
            same_room = actual["room"] == room
            key = f"{day_key}:{period_num}"
            if same_teacher and same_room:
                edits.pop(key, None)
            else:
                edits[key] = {"option": matched_sel, **actual}
                if same_teacher or same_room:
                    edits[key]["inherit"] = "teacher" if same_teacher else "room"
            if edits:
                tpl_copy["personal_lesson_edits"] = edits
            else:
                tpl_copy.pop("personal_lesson_edits", None)
            return tpl_copy
    if raw_tpl.get("personal_lesson_edits"):
        edits = dict(raw_tpl["personal_lesson_edits"])
        edits.pop(f"{day_key}:{period_num}", None)
        tpl_copy["personal_lesson_edits"] = edits
    if new_entry is None:
        if idx is None:
            return None
        day_rows.pop(idx)
        if day_rows:
            grid_copy[day_key] = day_rows
        else:
            grid_copy.pop(day_key, None)
    else:
        entry_copy = dict(new_entry)
        if idx is not None:
            day_rows[idx] = entry_copy
        else:
            day_rows.append(entry_copy)
        day_rows.sort(key=lambda x: int(x.get("period", 0)))
        grid_copy[day_key] = day_rows
    if new_entry is not None:
        tpl_copy["cycle_length"] = max(int(tpl_copy.get("cycle_length") or 0), int(day_key),
                                       max((int(k) for k in grid_copy if k.isdecimal()), default=1))
    tpl_copy["grid"] = grid_copy
    return tpl_copy


def _editor_day_list_and_mode(db: TimetableDB, user: dict[str, Any] | None) -> tuple[list[int], str]:
    school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
    cal_mode = (school or {}).get("calendar_mode", "offline")
    cycle_days = (user or {}).get("cycle_days") or {}
    day_nums = {int(k) for k in cycle_days.keys() if str(k).isdigit() and 1 <= int(k) <= 14}
    raw_tpl = (user or {}).get("raw_class_template") or {}
    tpl_len = int(raw_tpl.get("cycle_length") or 0) if isinstance(raw_tpl, dict) else 0
    default_len = (
        5 if cal_mode == "weekly"
        else (10 if cal_mode == "odd_even" else (max(max(day_nums, default=0), tpl_len) or 6))
    )
    c_len = int((school or {}).get("cycle_length") or default_len)
    if school is not None and (
        ((school.get("offline_config") or {}).get("cycle_length_placeholder"))
        or ((school.get("offline_config") or {}).get("directory_source") in ("ics_events", "web_calendar", "ics_events_only", "web_calendar_only"))
    ):
        c_len = max(c_len, tpl_len)
    elif school is None:
        c_len = default_len
    day_nums.update(range(1, min(max(c_len, 1), 14) + 1))
    return sorted(day_nums), cal_mode


def _lesson_source(
    user: dict[str, Any] | None, day_num: int, period_num: int, lesson: dict[str, Any],
) -> tuple[Any, ...]:
    # Two sections can share the same displayed room and teacher for one day.
    # Bind this editor to its own section, leaving unrelated lessons editable.
    raw = (user or {}).get("raw_class_template") or {}
    rows = (raw.get("grid") or {}).get(str(day_num)) or []
    slot = next((it for it in rows if int(it.get("period", -1)) == period_num), {})
    group = _normalize_group_key(str(slot.get("subject") or ""))
    selected = raw.get("selected_electives") or {}
    choice = next((v for k, v in selected.items() if _normalize_group_key(k) == group), None)
    return editor_context(user), lesson, slot, choice


def _build_day_editor_embed(
    db: TimetableDB,
    user_id: str,
    day_num: int,
) -> tuple[discord.Embed, list[int], str]:
    """Build live visual preview embed for a single Day inside EditTimetableView."""
    user = db.get_user(user_id)
    lang = normalize_lang((user or {}).get("language"))
    days, cal_mode = _editor_day_list_and_mode(db, user)
    if day_num not in days and days:
        day_num = days[0]

    slot_label = format_cycle_slot_label(day_num, cal_mode, lang=lang) or f"Day {day_num}"
    cycle_days = (user or {}).get("cycle_days") or {}
    lessons = sorted(
        (dict(it) for it in (cycle_days.get(str(day_num)) or [])),
        key=lambda x: int(x.get("period", 0)),
    )
    subjects_cfg = merge_subject_metadata((user or {}).get("subjects"))
    bell_reg = (((user or {}).get("bell_schedule") or {}).get("regular") or {}).get("periods") or {}
    homeroom = str((user or {}).get("homeroom") or "")

    lines: list[str] = []
    for item in lessons:
        p = int(item.get("period", 0))
        t_str = str(bell_reg.get(str(p)) or item.get("time") or "")
        subj = str(item.get("subject") or "")
        disp_subj = to_zh_hans(subj) if lang == "zh-Hans" else subj
        meta = lookup_subject_meta(subj, subjects_cfg, lang=lang)
        zh = str(meta.get("name") or "")
        emoji = str(meta.get("emoji") or "📘")
        room = str(item.get("room") or "")
        teacher = str(item.get("teacher") or "")
        p_badge = f"P{p} {t_str}" if t_str else f"P{p}"
        zh_part = f" {zh}" if zh and to_zh_hans(zh).upper() != to_zh_hans(disp_subj).upper() else ""
        room_badge = f" · **`📍{room}`**" if (room and homeroom and room != homeroom) else (f" · `{room}`" if room else "")
        teacher_part = f" · {teacher}" if teacher else ""
        lines.append(f"`{p_badge}` {emoji} **{disp_subj}**{zh_part}{room_badge}{teacher_part}")

    tip_txt = str(((user or {}).get("day_tips") or {}).get(str(day_num)) or "").strip()
    is_custom_tip = bool(tip_txt and not matches_auto_tip(tip_txt, lessons))
    auto_tip_txt = build_auto_day_reminders(lessons, lang=lang)
    body = "\n".join(lines) if lines else tr(
        lang,
        "*(這一天目前尚未排課，可點下方「➕ 新增節次」加入課堂)*",
        "*(No lessons yet — tap `➕ Add` below to add a period)*",
    )
    if is_custom_tip:
        tip_s = to_zh_hans(tip_txt) if lang == "zh-Hans" else tip_txt
        tip_block = tr(lang, f"\n\n💡 **本日自訂小提醒**：{tip_s}", f"\n\n💡 **Custom Reminder**: {tip_s}")
    elif auto_tip_txt:
        tip_block = tr(lang, f"\n\n💡 **系統自動提醒**：\n{auto_tip_txt}", f"\n\n💡 **Auto Reminders**:\n{auto_tip_txt}")
    else:
        tip_block = tr(
            lang,
            "\n\n💡 **本日小提醒**：*（未設定，點下方「💡 本日提醒」新增）*",
            "\n\n💡 **Reminder**: *(Not set — tap `💡 Day Tip` below)*",
        )

    if user and user.get("managed_class_id"):
        group = db.get_managed_class(user["managed_class_id"])
        if group and group["manager_user_id"] == str(user_id):
            version = group["version"]
            hint = tr(lang, f"個人草稿。全班仍使用 v{version}，請到 `/class` 推送課表更新。",
                      f"Personal draft. The class still uses v{version}. Push updates from `/class`.")
        else:
            hint = tr(lang, "⚠️ 班別同步會覆蓋普通課的個人修改。", "⚠️ Class sync overwrites personal changes to regular lessons.")
        body = hint + "\n\n" + body

    embed = discord.Embed(
        title=tr(lang, f"📝 課表微調 — {slot_label}（共 {len(lessons)} 節）", f"📝 Edit Timetable — {slot_label} ({len(lessons)} periods)"),
        description=f"{body}{tip_block}"[:3500],
        color=0x5865F2,
    )
    embed.set_footer(
        text=tr(
            lang,
            "👆 第 1 排切 Day · 第 2 排點任一節即預填修改（連續改多節不跳離）",
            "👆 Row 1 switches Day · Row 2 taps any period to pre-fill & edit in place",
        )
    )
    return embed, days, cal_mode


def _normalize_subject_code(raw: str) -> str:
    txt = (raw or "").strip()
    if re.fullmatch(r"[A-Za-z0-9._/-]{1,12}", txt):
        return txt.upper()
    return txt


class EditLessonDetailModal(_OwnerScopedModal):
    """Pre-filled modal for editing or deleting a single selected lesson period."""

    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager,
        user_id: str,
        *,
        day_num: int,
        period_num: int,
    ) -> None:
        user = db.get_user(str(user_id))
        lang = normalize_lang((user or {}).get("language"))
        _, cal_mode = _editor_day_list_and_mode(db, user)
        slot_label = format_cycle_slot_label(day_num, cal_mode, lang=lang) or f"Day {day_num}"
        super().__init__(
            title=tr(lang, f"✏️ 修改 {slot_label} P{period_num}", f"✏️ Edit {slot_label} P{period_num}")[:45]
        )
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.day_num = int(day_num)
        self.period_num = int(period_num)
        self.slot_label = slot_label
        self.lang = lang

        day_list = ((user or {}).get("cycle_days") or {}).get(str(self.day_num)) or []
        cur = next((it for it in day_list if int(it.get("period", -1)) == self.period_num), {})
        self._source = _lesson_source(user, self.day_num, self.period_num, cur)
        self._orig_subject = str(cur.get("subject") or "")
        self._orig_teacher = str(cur.get("teacher") or "")
        self._orig_room = str(cur.get("room") or "")
        self._prefill_subject = self._orig_subject[:32]
        self._prefill_teacher = self._orig_teacher[:24]
        self._prefill_room = self._orig_room[:24]

        self.subject_input = discord.ui.TextInput(
            default=self._prefill_subject,
            placeholder=tr(lang, "例如：CHEM、ENG 或 中文（留空＝刪除此節）", "e.g. CHEM, ENG, or MATH (leave blank to delete)"),
            required=False,
            max_length=32,
        )
        self.teacher_input = discord.ui.TextInput(
            default=self._prefill_teacher,
            placeholder=tr(lang, "例如：T05（選填，留空則不顯示老師）", "e.g. T05 (optional)"),
            required=False,
            max_length=24,
        )
        self.room_input = discord.ui.TextInput(
            default=self._prefill_room,
            placeholder=tr(lang, "例如：C.LAB 或 R301（選填，留空則不顯示課室）", "e.g. C.LAB or R301 (optional)"),
            required=False,
            max_length=24,
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "科目代碼或名稱", "Subject Code or Name")[:45],
                description=tr(lang, "留空並按送出即可刪除此節（設為空堂）", "Leave blank and submit to delete this period")[:100],
                component=self.subject_input,
            )
        )
        self.add_item(discord.ui.Label(text=tr(lang, "任教老師（選填）", "Teacher (Optional)")[:45], component=self.teacher_input))
        self.add_item(discord.ui.Label(text=tr(lang, "上課課室（選填）", "Room (Optional)")[:45], component=self.room_input))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        subj_val = self.subject_input.value
        teacher_val = self.teacher_input.value
        room_val = self.room_input.value
        subj_raw = self._orig_subject if subj_val == self._prefill_subject else subj_val.strip()
        teacher_clean = self._orig_teacher if teacher_val == self._prefill_teacher else teacher_val.strip()
        room_clean = self._orig_room if room_val == self._prefill_room else room_val.strip()

        status = "ok"
        msg = ""
        with self.db.transaction():
            user = self.db.get_user(self.user_id)
            if user is None:
                status = "missing"
            else:
                day_key = str(self.day_num)
                cycle_days = {str(k): list(v) for k, v in (user.get("cycle_days") or {}).items()}
                old_day_list = [dict(it) for it in cycle_days.get(day_key, [])]
                day_list = [dict(it) for it in old_day_list]
                existing_idx = next((i for i, it in enumerate(day_list) if int(it.get("period", -1)) == self.period_num), None)
                existing_item = day_list[existing_idx] if existing_idx is not None else {}
                cur_state = _lesson_source(user, self.day_num, self.period_num, existing_item)
                if self._source != cur_state:
                    status = "stale"
                elif existing_idx is not None and (subj_raw, teacher_clean, room_clean) == (
                    self._orig_subject, self._orig_teacher, self._orig_room,
                ):
                    # Confirming the preview must not turn inherited values
                    # into permanent personal overrides or strip the raw slot.
                    msg = tr(lang, "✅ 課堂資料沒有變更。", "✅ No lesson changes.")
                else:
                    day_tips = dict(user.get("day_tips") or {})
                    cur_tip = str(day_tips.get(day_key) or "").strip()
                    was_auto_tip = matches_auto_tip(cur_tip, old_day_list)

                    if not subj_raw:
                        if existing_idx is not None:
                            day_list.pop(existing_idx)
                            if day_list:
                                cycle_days[day_key] = day_list
                            else:
                                cycle_days.pop(day_key, None)
                            upd_kwargs: dict[str, Any] = {"cycle_days": cycle_days}
                            if was_auto_tip:
                                day_tips.pop(day_key, None)
                                upd_kwargs["day_tips"] = day_tips
                            is_mgr = bool(self.db.list_managed_classes_by_manager(self.user_id))
                            synced_tpl = _sync_raw_template_lesson(user, day_key, self.period_num, None, is_manager=is_mgr)
                            if synced_tpl is not None:
                                upd_kwargs["raw_class_template"] = synced_tpl
                            self.db.upsert_user(self.user_id, **upd_kwargs)
                            msg = tr(
                                lang,
                                f"🗑️ **已刪除 `{self.slot_label} P{self.period_num}`**（設為空堂）。",
                                f"🗑️ **Deleted `{self.slot_label} P{self.period_num}`** (now a free period).",
                            )
                        else:
                            msg = tr(
                                lang,
                                f"ℹ️ `{self.slot_label} P{self.period_num}` 本來就沒有排課哦。",
                                f"ℹ️ `{self.slot_label} P{self.period_num}` was already empty.",
                            )
                    else:
                        bell_reg = ((user.get("bell_schedule") or {}).get("regular") or {}).get("periods") or {}
                        time_str = str(bell_reg.get(str(self.period_num)) or existing_item.get("time") or "")
                        new_subj = _normalize_subject_code(subj_raw)
                        new_room = room_clean
                        old_note = str(existing_item.get("note") or "")
                        if (old_note.startswith("特例課室 ") or old_note.startswith("特例课室 ")) and (
                            new_subj != str(existing_item.get("subject") or "")
                            or new_room != str(existing_item.get("room") or "")
                        ):
                            old_note = ""
                        new_entry = {
                            "period": self.period_num,
                            "time": time_str,
                            "subject": new_subj,
                            "teacher": teacher_clean,
                            "room": new_room,
                            "note": old_note,
                        }
                        if existing_idx is not None:
                            day_list[existing_idx] = new_entry
                        else:
                            day_list.append(new_entry)
                        day_list.sort(key=lambda x: int(x["period"]))
                        cycle_days[day_key] = day_list
                        upd_kwargs = {"cycle_days": cycle_days}
                        if was_auto_tip:
                            day_tips.pop(day_key, None)
                            upd_kwargs["day_tips"] = day_tips
                        is_mgr = bool(self.db.list_managed_classes_by_manager(self.user_id))
                        synced_tpl = _sync_raw_template_lesson(user, day_key, self.period_num, new_entry, is_manager=is_mgr)
                        if synced_tpl is not None:
                            upd_kwargs["raw_class_template"] = synced_tpl
                        self.db.upsert_user(self.user_id, **upd_kwargs)
                        detail_parts = [p for p in (new_entry["teacher"], new_entry["room"]) if p]
                        if lang == "en":
                            detail_s = f" ({' · '.join(detail_parts)})" if detail_parts else ""
                        else:
                            detail_s = f"（{' · '.join(detail_parts)}）" if detail_parts else ""
                        msg = tr(
                            lang,
                            f"✅ **已更新 `{self.slot_label} P{self.period_num}`**：**{new_entry['subject']}**{detail_s}",
                            f"✅ **Updated `{self.slot_label} P{self.period_num}`**: **{new_entry['subject']}**{detail_s}",
                        )

        if status == "missing":
            await interaction.response.send_message(
                tr(lang, "請先匯入課表後再微調哦！", "Please import your timetable first!"),
                ephemeral=True,
            )
            return
        if status == "stale":
            await reject_stale_edit(interaction, lang)
            return

        embed, _, _ = _build_day_editor_embed(self.db, self.user_id, self.day_num)
        await edit_or_send_modal_response(
            interaction,
            content=msg,
            embed=embed,
            view=self._open(EditTimetableView, self.db, self.cooldowns, self.user_id, day_num=self.day_num),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="EditLessonDetailModal")


class AddLessonModal(_OwnerScopedModal):
    """Modal for adding a new period to the currently viewed Day."""

    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager,
        user_id: str,
        *,
        day_num: int,
    ) -> None:
        user = db.get_user(str(user_id))
        lang = normalize_lang((user or {}).get("language"))
        _, cal_mode = _editor_day_list_and_mode(db, user)
        slot_label = format_cycle_slot_label(day_num, cal_mode, lang=lang) or f"Day {day_num}"
        super().__init__(
            title=tr(lang, f"➕ 在 {slot_label} 新增節次", f"➕ Add Period on {slot_label}")[:45]
        )
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.day_num = int(day_num)
        self.slot_label = slot_label
        self.lang = lang

        day_list = ((user or {}).get("cycle_days") or {}).get(str(self.day_num)) or []
        used_p = {int(it.get("period", 0)) for it in day_list}
        self._source = editor_context(user)
        suggested_p = next((p for p in range(1, 17) if p not in used_p), 1)

        self.period_input = discord.ui.TextInput(
            default=str(suggested_p),
            placeholder=tr(lang, "填數字 1–16（例如 3）", "Number 1–16 (e.g. 3)"),
            required=True,
            max_length=8,
        )
        self.subject_input = discord.ui.TextInput(
            placeholder=tr(lang, "例如：CHEM、ENG、MATH 或 自修", "e.g. CHEM, ENG, MATH, or PE"),
            required=True,
            max_length=32,
        )
        self.teacher_input = discord.ui.TextInput(
            placeholder=tr(lang, "例如：T05（選填）", "e.g. T05 (optional)"),
            required=False,
            max_length=24,
        )
        self.room_input = discord.ui.TextInput(
            default=str((user or {}).get("homeroom") or "")[:24],
            placeholder=tr(lang, "例如：C.LAB 或班房（選填）", "e.g. C.LAB or Homeroom (optional)"),
            required=False,
            max_length=24,
        )
        self.add_item(discord.ui.Label(text=tr(lang, "節次編號（1–16）", "Period Number (1–16)")[:45], component=self.period_input))
        self.add_item(discord.ui.Label(text=tr(lang, "科目代碼或名稱", "Subject Code or Name")[:45], component=self.subject_input))
        self.add_item(discord.ui.Label(text=tr(lang, "任教老師（選填）", "Teacher (Optional)")[:45], component=self.teacher_input))
        self.add_item(discord.ui.Label(text=tr(lang, "上課課室（選填）", "Room (Optional)")[:45], component=self.room_input))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        raw_p = re.sub(r"^(?:period\s*|[pP第]\s*)|\s*[節节]$", "", self.period_input.value.strip(), flags=re.I)
        if not raw_p.isdecimal() or not (1 <= int(raw_p) <= 16):
            await interaction.response.send_message(
                tr(lang, "⚠️ 節次編號請填 1 到 16 之間的數字哦。", "⚠️ Period number must be between 1 and 16."),
                ephemeral=True,
            )
            return
        p_num = int(raw_p)
        subj = _normalize_subject_code(self.subject_input.value)
        if not subj:
            await interaction.response.send_message(
                tr(lang, "⚠️ 請填寫科目代碼或名稱哦。", "⚠️ Please enter a subject code or name."),
                ephemeral=True,
            )
            return

        status = "ok"
        new_entry: dict[str, Any] = {}
        with self.db.transaction():
            user = self.db.get_user(self.user_id)
            if user is None:
                status = "missing"
            elif editor_context(user) != self._source:
                status = "stale"
            else:
                day_key = str(self.day_num)
                cycle_days = {str(k): list(v) for k, v in (user.get("cycle_days") or {}).items()}
                old_day_list = [dict(it) for it in cycle_days.get(day_key, [])]
                day_list = [dict(it) for it in old_day_list]
                day_tips = dict(user.get("day_tips") or {})
                cur_tip = str(day_tips.get(day_key) or "").strip()
                was_auto_tip = matches_auto_tip(cur_tip, old_day_list)
                existing_idx = next((i for i, it in enumerate(day_list) if int(it.get("period", -1)) == p_num), None)
                if existing_idx is not None:
                    status = "occupied"
                else:
                    bell_reg = ((user.get("bell_schedule") or {}).get("regular") or {}).get("periods") or {}
                    time_str = str(bell_reg.get(str(p_num)) or "")
                    new_entry = {
                        "period": p_num,
                        "time": time_str,
                        "subject": subj,
                        "teacher": self.teacher_input.value.strip(),
                        "room": self.room_input.value.strip(),
                        "note": "",
                    }
                    day_list.append(new_entry)
                    day_list.sort(key=lambda x: int(x["period"]))
                    cycle_days[day_key] = day_list
                    upd_kwargs: dict[str, Any] = {"cycle_days": cycle_days}
                    if was_auto_tip:
                        day_tips.pop(day_key, None)
                        upd_kwargs["day_tips"] = day_tips
                    is_mgr = bool(self.db.list_managed_classes_by_manager(self.user_id))
                    synced_tpl = _sync_raw_template_lesson(user, day_key, p_num, new_entry, is_manager=is_mgr)
                    if synced_tpl is not None:
                        upd_kwargs["raw_class_template"] = synced_tpl
                    self.db.upsert_user(self.user_id, **upd_kwargs)

        if status == "missing":
            await interaction.response.send_message(
                tr(lang, "請先匯入課表後再新增節次哦！", "Please import your timetable first!"),
                ephemeral=True,
            )
            return
        if status == "stale":
            await reject_stale_edit(interaction, lang)
            return
        if status == "occupied":
            await interaction.response.send_message(
                tr(lang, f"第 {p_num} 節已有課堂，請直接點選該節修改。",
                   f"Period {p_num} already has a lesson. Select it to edit."),
                ephemeral=True,
            )
            return

        detail_parts = [p for p in (new_entry["teacher"], new_entry["room"]) if p]
        if lang == "en":
            detail_s = f" ({' · '.join(detail_parts)})" if detail_parts else ""
        else:
            detail_s = f"（{' · '.join(detail_parts)}）" if detail_parts else ""
        embed, _, _ = _build_day_editor_embed(self.db, self.user_id, self.day_num)
        await edit_or_send_modal_response(
            interaction,
            content=tr(
                lang,
                f"✅ **已新增 `{self.slot_label} P{p_num}`**：**{subj}**{detail_s}",
                f"✅ **Added `{self.slot_label} P{p_num}`**: **{subj}**{detail_s}",
            ),
            embed=embed,
            view=self._open(EditTimetableView, self.db, self.cooldowns, self.user_id, day_num=self.day_num),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="AddLessonModal")


class EditDayTipModal(_OwnerScopedModal):
    """Pre-filled modal for editing or clearing the daily reminder tip of a selected Day."""

    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager,
        user_id: str,
        *,
        day_num: int,
    ) -> None:
        user = db.get_user(str(user_id))
        lang = normalize_lang((user or {}).get("language"))
        _, cal_mode = _editor_day_list_and_mode(db, user)
        slot_label = format_cycle_slot_label(day_num, cal_mode, lang=lang) or f"Day {day_num}"
        super().__init__(
            title=tr(lang, f"💡 編輯 {slot_label} 小提醒", f"💡 Edit {slot_label} Reminder")[:45]
        )
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.day_num = int(day_num)
        self.slot_label = slot_label
        self.lang = lang

        cur_tip = str(((user or {}).get("day_tips") or {}).get(str(self.day_num)) or "")
        self._source = (editor_context(user), cur_tip)
        day_lessons = list(((user or {}).get("cycle_days") or {}).get(str(self.day_num)) or [])
        if cur_tip and matches_auto_tip(cur_tip, day_lessons):
            cur_tip = ""
        self._orig_tip = cur_tip
        self._prefill_tip = cur_tip[:200]
        self.tip_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            default=self._prefill_tip,
            placeholder=tr(
                lang,
                "例如：記得帶體育服、實驗袍或計算機（留空送出即清除）",
                "e.g. Bring PE kit, lab coat, or calculator (leave blank to clear)",
            ),
            required=False,
            max_length=200,
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, f"{slot_label} 課表小提醒", f"{slot_label} Custom Reminder")[:45],
                description=tr(lang, f"每個 {slot_label} 都會重複顯示，留空送出即可清除。", f"Repeats on every {slot_label} until cleared. Submit blank to clear.")[:100],
                component=self.tip_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        raw_val = self.tip_input.value
        val_txt = self._orig_tip if raw_val == self._prefill_tip else raw_val.strip()
        status = "ok"
        msg = ""
        with self.db.transaction():
            user = self.db.get_user(self.user_id)
            if user is None:
                status = "missing"
            else:
                tips = dict(user.get("day_tips") or {})
                if self._source != (editor_context(user), str(tips.get(str(self.day_num)) or "")):
                    status = "stale"
                else:
                    if val_txt:
                        tips[str(self.day_num)] = val_txt
                        msg = tr(
                            lang,
                            f"✅ **已更新 `{self.slot_label}` 課表小提醒**：`{val_txt[:200]}`",
                            f"✅ **Updated `{self.slot_label}` reminder**: `{val_txt[:200]}`",
                        )
                    else:
                        tips.pop(str(self.day_num), None)
                        msg = tr(
                            lang,
                            f"🗑️ **已清除 `{self.slot_label}` 的課表小提醒**。",
                            f"🗑️ **Cleared custom reminder for `{self.slot_label}`**.",
                        )
                    self.db.upsert_user(self.user_id, day_tips=tips)
        if status == "missing":
            await interaction.response.send_message(
                tr(lang, "請先匯入課表後再設定提醒哦！", "Please import your timetable first!"),
                ephemeral=True,
            )
            return
        if status == "stale":
            await reject_stale_edit(interaction, lang)
            return
        embed, _, _ = _build_day_editor_embed(self.db, self.user_id, self.day_num)
        await edit_or_send_modal_response(
            interaction,
            content=msg,
            embed=embed,
            view=self._open(EditTimetableView, self.db, self.cooldowns, self.user_id, day_num=self.day_num),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="EditDayTipModal")


_MAX_BACKUP_JSON_BYTES = 512 * 1024


def build_user_backup_json(user: dict[str, Any]) -> str:
    """Serialize a user's timetable, custom bell schedule, and day tips as re-importable JSON (<= 512 KB)."""
    cycle_days = user.get("cycle_days") or {}
    day_nums = [int(k) for k in cycle_days.keys() if str(k).isdigit()]
    tpl_len = int(((user.get("raw_class_template") or {}).get("cycle_length")) or 0)
    inferred_len = max(max(day_nums, default=0), tpl_len) or 6
    payload: dict[str, Any] = {
        "class_name": user.get("class_name") or "",
        "homeroom": user.get("homeroom") or "",
        "electives_summary": user.get("electives_summary") or "",
        "cycle_length": inferred_len,
        "bell_schedule": user.get("bell_schedule") or {},
        "subjects": user.get("subjects") or {},
        "cycle_days": cycle_days,
        "day_tips": user.get("day_tips") or {},
    }
    template = user.get("raw_class_template") or {}
    has_elective_grid = bool(template.get("elective_groups") and template.get("grid"))
    if has_elective_grid:
        # Keep the editable class grid as well as the resolved timetable for older readers.
        payload["grid"] = template["grid"]
        payload["elective_groups"] = template["elective_groups"]
        payload["selected_electives"] = template.get("selected_electives") or {}
        if template.get("electives_pending"):
            payload["electives_pending"] = True
        if template.get("personal_lesson_edits"):
            payload["personal_lesson_edits"] = template["personal_lesson_edits"]
        payload["day_tips"] = {
            k: v for k, v in payload["day_tips"].items()
            if not matches_auto_tip(v, cycle_days.get(k) or [])
        }
    pretty = json.dumps(payload, ensure_ascii=False, indent=2)
    if len(pretty.encode("utf-8")) <= _MAX_BACKUP_JSON_BYTES:
        return pretty
    # Strip unchanged default subjects and fall back to compact JSON to preserve 512 KB re-importability
    compact_payload = dict(payload)
    custom_subjects = {
        k: v
        for k, v in (payload.get("subjects") or {}).items()
        if not isinstance(v, dict)
        or DEFAULT_SUBJECTS.get(str(k).upper()) is None
        or v.get("name") != DEFAULT_SUBJECTS[str(k).upper()].get("name")
        or v.get("emoji") != DEFAULT_SUBJECTS[str(k).upper()].get("emoji")
    }
    compact_payload["subjects"] = custom_subjects
    compact = json.dumps(compact_payload, ensure_ascii=False, separators=(",", ":"))
    if len(compact.encode("utf-8")) <= _MAX_BACKUP_JSON_BYTES:
        return compact
    if has_elective_grid:
        # grid + elective_groups + selected_electives + personal_lesson_edits reconstructs cycle_days losslessly
        compact_payload.pop("cycle_days", None)
        compact = json.dumps(compact_payload, ensure_ascii=False, separators=(",", ":"))
    if len(compact.encode("utf-8")) > _MAX_BACKUP_JSON_BYTES:
        raise ValueError("個人課表備份超過 512 KB 上限，請先精簡備註或欄位後再匯出。")
    return compact


class CustomBellModal(_OwnerScopedModal):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(
            title=tr(lang, "⏱️ 編輯貴校常規與壓縮鐘點", "⏱️ Edit Regular & Compressed Bells")[:45]
        )
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.lang = lang
        user = db.get_user(self.user_id)
        bell = (user or {}).get("bell_schedule") or {}
        self._source = (editor_context(user), bell)
        reg_periods = (bell.get("regular") or {}).get("periods") or {}
        cmp_periods = (bell.get("compressed") or {}).get("periods") or {}

        self.regular_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            default=format_bell_periods_text(reg_periods)[:600] if reg_periods else "",
            placeholder="08:30-09:15\n09:30-10:15\n10:20-11:05...",
            required=True,
            max_length=600,
        )
        self.compressed_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            default=format_bell_periods_text(cmp_periods)[:600] if cmp_periods else "",
            placeholder="08:15-08:50\n08:50-09:25...",
            required=False,
            max_length=600,
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "常規每節時間（按順序，每行或逗號分隔）", "Regular Period Times (one per line)")[:45],
                component=self.regular_input,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "壓縮每節時間（選填，留空則不設）", "Compressed Period Times (Optional)")[:45],
                component=self.compressed_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        try:
            reg_map = parse_bell_periods_text(self.regular_input.value, lang=lang)
            if not reg_map:
                raise ValueError(
                    tr(
                        lang,
                        "請至少填寫一節常規時間（例如 `08:30-09:15`）。",
                        "Please enter at least one regular period time (e.g. `08:30-09:15`).",
                    )
                )
            cmp_map = parse_bell_periods_text(self.compressed_input.value, lang=lang)
        except ValueError as err:
            await interaction.response.send_message(
                tr(lang, f"⚠️ 時間格式有誤：{err}", f"⚠️ Invalid time format: {err}"),
                ephemeral=True,
            )
            return

        status = "ok"
        bell: dict[str, Any] = {}
        partial = False
        with self.db.transaction():
            user = self.db.get_user(self.user_id)
            if user is None:
                status = "missing"
            elif self._source != (editor_context(user), user.get("bell_schedule") or {}):
                status = "stale"
            else:
                old_bell = user.get("bell_schedule") or {}
                bell = build_bell_schedule_from_periods(reg_map, cmp_map or None)
                # Preserve unchanged regular/compressed extra metadata (dismissal_hm, sections, labels, summary_note)
                old_reg = old_bell.get("regular") if isinstance(old_bell.get("regular"), dict) else {}
                old_reg_p = {str(k): str(v) for k, v in (old_reg.get("periods") or {}).items()}
                if old_reg_p and old_reg_p == reg_map:
                    bell["regular"] = copy.deepcopy(old_reg)
                else:
                    last_period = max(
                        (int(item["period"]) for day in (user.get("cycle_days") or {}).values() for item in day),
                        default=0,
                    )
                    partial = guard_partial_regular_bell(
                        bell["regular"], last_period, previous_cutoff=old_reg.get("dismissal_hm"),
                    )
                old_cmp = old_bell.get("compressed") if isinstance(old_bell.get("compressed"), dict) else {}
                old_cmp_p = {str(k): str(v) for k, v in (old_cmp.get("periods") or {}).items()}
                if cmp_map and old_cmp_p and old_cmp_p == cmp_map:
                    bell["compressed"] = copy.deepcopy(old_cmp)
                raw_tpl = dict(user.get("raw_class_template") or {})
                if raw_tpl:
                    raw_tpl["bell_schedule"] = bell
                    raw_tpl["bell_from_source"] = True
                    self.db.upsert_user(self.user_id, bell_schedule=bell, raw_class_template=raw_tpl)
                else:
                    self.db.upsert_user(self.user_id, bell_schedule=bell)

        if status == "missing":
            await interaction.response.send_message(
                tr(lang, "請先匯入課表後再設定鐘點哦！", "Please import your timetable before editing bell times!"),
                ephemeral=True,
            )
            return
        if status == "stale":
            await reject_stale_edit(interaction, lang)
            return

        reg_p = bell["regular"]["periods"]
        sorted_reg = sorted(reg_p.items(), key=lambda x: int(x[0]))
        reg_span = f"{sorted_reg[0][1].split('-')[0]}–{sorted_reg[-1][1].split('-')[1]}"
        cmp_p = (bell.get("compressed") or {}).get("periods") or {}
        if cmp_p:
            sorted_cmp = sorted(cmp_p.items(), key=lambda x: int(x[0]))
            cmp_span = tr(
                lang,
                f" · 壓縮 `{sorted_cmp[0][1].split('-')[0]}–{sorted_cmp[-1][1].split('-')[1]}`",
                f" · Compressed `{sorted_cmp[0][1].split('-')[0]}–{sorted_cmp[-1][1].split('-')[1]}`",
            )
        else:
            cmp_span = ""

        notice = ""
        if partial:
            h, m = bell["regular"]["dismissal_hm"]
            notice = tr(
                lang, f"\n⚠️ 未填寫末節鐘點，暫用 `{h:02d}:{m:02d}` 作放學時間，請核對。",
                f"\n⚠️ The last period is missing. Please check the assumed dismissal time of `{h:02d}:{m:02d}`.",
            )
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await edit_or_send_modal_response(
            interaction,
            content=tr(
                lang,
                f"⏱️ **已更新貴校鐘點時間表！**（共 `{len(sorted_reg)}` 節 · 常規 `{reg_span}`{cmp_span}）",
                f"⏱️ **Bell schedule updated!** (`{len(sorted_reg)}` periods · Regular `{reg_span}`{cmp_span})",
            ) + notice,
            embed=embed,
            view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="CustomBellModal")


def _timetable_hub_content(lang: str, *, has_timetable: bool, has_school: bool) -> str:
    if has_timetable:
        return tr(
            lang,
            "📄 **課表匯入／更新**：\n"
            "• **PDF／檔案匯入**：點 **「📄上傳 PDF/JSON」** 直接在彈窗選檔上傳（本地解析，PDF 2 MB、JSON 512 KB）\n"
            "• **外部 AI**：先遮蓋姓名及學號。點 **「📋 AI Prompt」** 取得指令，若已經拿到 JSON 就直接點 **「📥 貼課表 JSON」**\n"
            "• **日常微調**：點 **「⏱️ 編輯鐘點」** 改上下課時間，或點 **「📝 微調單節」** 視覺化改單節／加提醒：",
            "📄 **Timetable Import & Editor**:\n"
            "• **PDF / File**: Tap **`📄 PDF/JSON`** for local import (PDF 2 MB, JSON 512 KB)\n"
            "• **External AI**: Hide names and student IDs first. Tap **`📋 AI Prompt`** to copy the prompt, or tap **`📥 Paste JSON`** if you already have JSON\n"
            "• **Quick Edit**: Tap **`⏱️ Bells`** to edit period times, or **`📝 Edit Day`** to edit individual lessons & reminders:",
        )
    if not has_school:
        return tr(
            lang,
            "📄 **課表匯入**：\n"
            "• **PDF／檔案匯入**：點 **「📄上傳 PDF/JSON」** 直接在彈窗選檔上傳（本地解析，PDF 2 MB、JSON 512 KB）\n"
            "• **外部 AI**：先遮蓋姓名及學號。點 **「📋 AI Prompt」** 取得指令，若已經拿到 JSON 就直接點 **「📥 貼課表 JSON」**（或先點「✨ 體驗示例」試玩）：",
            "📄 **Timetable Import**:\n"
            "• **PDF / File**: Tap **`📄 PDF/JSON`** for local import (PDF 2 MB, JSON 512 KB)\n"
            "• **External AI**: Hide names and student IDs first. Tap **`📋 AI Prompt`** to copy the prompt, **`📥 Paste JSON`** to import, or **`✨ Try Demo`** to preview:",
        )
    return tr(
        lang,
        "📄 **課表匯入／更新**：\n"
        "• **PDF／檔案匯入**：點 **「📄上傳 PDF/JSON」** 直接在彈窗選檔上傳（本地解析，PDF 2 MB、JSON 512 KB）\n"
        "• **外部 AI**：先遮蓋姓名及學號。點 **「📋 AI Prompt」** 取得指令，若已經拿到 JSON 就直接點 **「📥 貼課表 JSON」**：",
        "📄 **Timetable Import / Update**:\n"
        "• **PDF / File**: Tap **`📄 PDF/JSON`** for local import (PDF 2 MB, JSON 512 KB)\n"
        "• **External AI**: Hide names and student IDs first. Tap **`📋 AI Prompt`** to copy the prompt, or tap **`📥 Paste JSON`** if you already have JSON:",
    )


class EditTimetableView(_OwnerScopedSubMenu):
    """Visual interactive day/period editor with pre-filled modals and live in-place preview."""

    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager | None,
        user_id: str,
        *,
        day_num: int = 1,
    ) -> None:
        super().__init__(db, cooldowns, user_id)
        user = db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        self.lang = lang
        days, cal_mode = _editor_day_list_and_mode(db, user)
        if day_num not in days and days:
            day_num = days[0]
        self.day_num = int(day_num)
        self.cal_mode = cal_mode

        cycle_days = (user or {}).get("cycle_days") or {}
        day_tips = (user or {}).get("day_tips") or {}
        subjects_cfg = merge_subject_metadata((user or {}).get("subjects"))
        bell_reg = (((user or {}).get("bell_schedule") or {}).get("regular") or {}).get("periods") or {}

        # Row 0: Day switcher dropdown
        day_opts: list[discord.SelectOption] = []
        for d in days[:25]:
            lbl = format_cycle_slot_label(d, cal_mode, lang=lang) or f"Day {d}"
            cnt = len(cycle_days.get(str(d)) or [])
            tip_tag = tr(lang, " · 含提醒", " · Has Tip") if str(day_tips.get(str(d)) or "").strip() else ""
            day_opts.append(
                discord.SelectOption(
                    label=lbl[:100],
                    value=str(d),
                    description=tr(lang, f"共 {cnt} 節課{tip_tag}", f"{cnt} period(s){tip_tag}")[:100],
                    default=(d == self.day_num),
                )
            )
        day_sel = discord.ui.Select(
            placeholder=tr(lang, "📅 選擇要查看／修改的循環日...", "📅 Choose a day to view or edit..."),
            options=day_opts,
            row=0,
        )
        day_sel.callback = self._on_select_day  # type: ignore[method-assign]
        self.add_item(day_sel)

        # Row 1: Period picker dropdown (selecting any period opens pre-filled EditLessonDetailModal)
        cur_lessons = sorted(
            (dict(it) for it in (cycle_days.get(str(self.day_num)) or [])),
            key=lambda x: int(x.get("period", 0)),
        )
        period_opts: list[discord.SelectOption] = []
        seen_periods: set[int] = set()
        for item in cur_lessons:
            p = int(item.get("period", 0))
            if p in seen_periods:
                continue
            seen_periods.add(p)
            if len(period_opts) >= 24:
                break
            subj = str(item.get("subject") or "")
            disp_subj = to_zh_hans(subj) if lang == "zh-Hans" else subj
            meta = lookup_subject_meta(subj, subjects_cfg, lang=lang)
            zh = str(meta.get("name") or "")
            diff_zh = bool(zh and to_zh_hans(zh).upper() != to_zh_hans(disp_subj).upper())
            if lang == "en":
                zh_s = f" ({zh})" if diff_zh else ""
            else:
                zh_s = f"（{zh}）" if diff_zh else ""
            t_str = str(bell_reg.get(str(p)) or item.get("time") or "")
            desc_parts = [x for x in (t_str, str(item.get("teacher") or ""), str(item.get("room") or "")) if x]
            period_opts.append(
                discord.SelectOption(
                    label=f"P{p} · {disp_subj}{zh_s}"[:100],
                    value=f"p:{p}",
                    description=(
                        " · ".join(desc_parts)
                        if desc_parts
                        else tr(lang, "點擊修改此節科目／老師／課室", "Tap to edit subject / teacher / room")
                    )[:100],
                )
            )
        period_opts.append(
            discord.SelectOption(
                label=tr(lang, "➕ 新增其他節次（空堂補課）", "➕ Add Another Period"),
                value="add",
                description=tr(lang, "為這一天新增一節新課堂", "Add a new period to this day"),
            )
        )
        period_sel = discord.ui.Select(
            placeholder=tr(
                lang,
                "✏️ 點選要修改的節次（將預填原科目／老師／課室）...",
                "✏️ Tap a period to pre-fill & edit...",
            ),
            options=period_opts,
            row=1,
        )
        period_sel.callback = self._on_select_period  # type: ignore[method-assign]
        self.add_item(period_sel)

        # Row 2: Action buttons
        tip_btn = discord.ui.Button(label=tr(lang, "💡 本日提醒", "💡 Day Tip"), style=discord.ButtonStyle.primary, row=2)
        tip_btn.callback = self._on_edit_tip  # type: ignore[method-assign]
        self.add_item(tip_btn)

        add_btn = discord.ui.Button(label=tr(lang, "➕ 新增節次", "➕ Add"), style=discord.ButtonStyle.success, row=2)
        add_btn.callback = self._on_add_lesson  # type: ignore[method-assign]
        self.add_item(add_btn)

        back_tt_btn = discord.ui.Button(label=tr(lang, "⬅️ 返回課表", "⬅️ Timetable"), style=discord.ButtonStyle.secondary, row=2)
        back_tt_btn.callback = self._on_back_timetable  # type: ignore[method-assign]
        self.add_item(back_tt_btn)

        home_btn = discord.ui.Button(label=tr(lang, "🏠 主頁", "🏠 Home"), style=discord.ButtonStyle.secondary, row=2)
        home_btn.callback = self._on_back_home  # type: ignore[method-assign]
        self.add_item(home_btn)

    async def _on_select_day(self, interaction: discord.Interaction) -> None:
        chosen = int(interaction.data["values"][0])  # type: ignore[index]
        embed, _, _ = _build_day_editor_embed(self.db, self.user_id, chosen)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=self._open(EditTimetableView, self.db, self.cooldowns, self.user_id, day_num=chosen),
        )

    async def _on_select_period(self, interaction: discord.Interaction) -> None:
        val = str(interaction.data["values"][0])  # type: ignore[index]
        if val == "add":
            await interaction.response.send_modal(
                self._open(AddLessonModal, self.db, self.cooldowns, self.user_id, day_num=self.day_num)
            )
            return
        p_num = int(val.split(":", 1)[1])
        await interaction.response.send_modal(
            self._open(EditLessonDetailModal,
                self.db,
                self.cooldowns,
                self.user_id,
                day_num=self.day_num,
                period_num=p_num,
            )
        )

    async def _on_edit_tip(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            self._open(EditDayTipModal, self.db, self.cooldowns, self.user_id, day_num=self.day_num)
        )

    async def _on_add_lesson(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            self._open(AddLessonModal, self.db, self.cooldowns, self.user_id, day_num=self.day_num)
        )

    async def _on_back_timetable(self, interaction: discord.Interaction) -> None:
        user = self.db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        has_school = bool(user and user.get("school_key") and self.db.get_school(user["school_key"]))
        has_timetable = bool(
            user
            and (
                any((user.get("cycle_days") or {}).values())
                or any(((user.get("raw_class_template") or {}).get("grid") or {}).values())
            )
        )
        await interaction.response.edit_message(
            content=_timetable_hub_content(lang, has_timetable=has_timetable, has_school=has_school),
            embed=None,
            view=self.setup.timetable_view(self.db, self.cooldowns, self.user_id, setup=self.setup),
        )

    async def _on_back_home(self, interaction: discord.Interaction) -> None:
        await self._go_home(interaction)
