"""Elective group identity, section selection and personal lesson resolution."""

from __future__ import annotations

import re
from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from hk_holidays import build_auto_day_reminders, get_default_bell_schedule, merge_subject_metadata


def _normalize_group_key(name: str) -> str:
    s = re.sub(r"[\s_\-]+", "", (name or "").strip().lower())
    zh_map = {"一": "1", "二": "2", "三": "3", "四": "4", "五": "5"}
    for k, v in zh_map.items():
        s = s.replace(k, v)
    m = re.fullmatch(r"(?:elective|elec|block|opt|x|e|選修組|选修组|選修科|选修科|選修|选修)(\d+)", s)
    if m:
        return f"elective{m.group(1)}"
    return s


def _canonical_group_label(raw: str) -> str:
    norm = _normalize_group_key(raw)
    m = re.fullmatch(r"elective(\d+)", norm)
    if m:
        return f"Elective {m.group(1)}"
    return raw.strip() or "Elective 1"


def build_elective_option_entries(options_list: list[dict[str, str]]) -> list[dict[str, str]]:
    """
    Build unique SelectOption-ready entries for an elective group.
    When multiple classes of the same subject exist in one block (e.g. two CHEM classes),
    assigns unique option_id ('CHEM#1', 'CHEM#2') while keeping clean subject metadata.
    """
    counts: dict[str, int] = {}
    for opt in options_list:
        subj = str(opt.get("subject") or "").strip().upper()
        if subj:
            counts[subj] = counts.get(subj, 0) + 1

    used_ids: set[str] = set()
    seen_idx: dict[str, int] = {}
    entries: list[dict[str, str]] = []
    for opt in options_list:
        subj = str(opt.get("subject") or "").strip().upper()
        if not subj:
            continue
        teacher = str(opt.get("teacher") or "").strip()
        room = str(opt.get("room") or "").strip()
        if counts[subj] == 1:
            option_id = subj[:100]
            label = subj[:100]
        else:
            seen_idx[subj] = seen_idx.get(subj, 0) + 1
            suffix = f"#{seen_idx[subj]}"
            option_id = f"{subj[: max(1, 100 - len(suffix))]}{suffix}"
            tag = room or teacher or f"組別{seen_idx[subj]}"
            label = f"{subj} ({tag})"[:100]
        # Truncation or a literal name like CHEM#1 may collide with an existing ID.
        if option_id in used_ids:
            suffix = f"#{len(entries) + 1}"
            while f"{subj[:100 - len(suffix)]}{suffix}" in used_ids:
                suffix = f"#{int(suffix[1:]) + 1}"
            option_id = f"{subj[:100 - len(suffix)]}{suffix}"
        used_ids.add(option_id)
        entries.append(
            {
                "option_id": option_id,
                "label": label,
                "subject": subj,
                "teacher": teacher,
                "room": room,
            }
        )
    return entries


def match_elective_choices(
    elective_groups: dict[str, list[dict[str, str]]],
    existing_user: Mapping[str, Any] | None,
    *, unconfirmed: set[str] | None = None,
) -> dict[str, str]:
    """Preserve a student's chosen elective options across class template version updates."""
    if not elective_groups:
        return {}
    prior_raw: dict[str, str] = {}
    prior_norm: dict[str, str] = {}
    prior_tokens: list[str] = []
    if existing_user:
        raw_sel = ((existing_user.get("raw_class_template") or {}).get("selected_electives")) or {}
        if isinstance(raw_sel, dict):
            for pk, pv in raw_sel.items():
                if str(pk).strip() and str(pv).strip():
                    v_up = str(pv).strip().upper()
                    prior_raw[str(pk).strip()] = v_up
                    prior_norm[_normalize_group_key(str(pk))] = v_up
        prior_tokens = [
            t.strip().upper()
            for t in str(existing_user.get("electives_summary") or "").split("/")
            if t.strip()
        ]
    prior_groups = {
        _normalize_group_key(group): opts
        for group, opts in (((existing_user or {}).get("raw_class_template") or {}).get("elective_groups") or {}).items()
    }
    chosen: dict[str, str] = {}
    for g_idx, (g_name, opts) in enumerate(elective_groups.items()):
        entries = build_elective_option_entries(opts)
        if not entries:
            continue
        valid_ids = {e["option_id"].upper(): e["option_id"] for e in entries}
        subj_map: dict[str, str] = {}
        for e in entries:
            subj_map.setdefault(e["subject"].upper(), e["option_id"])
        picked = ""
        cand = prior_raw.get(g_name) or prior_norm.get(_normalize_group_key(g_name), "")
        if cand:
            old_entries = build_elective_option_entries(prior_groups.get(_normalize_group_key(g_name), []))
            old = next((e for e in old_entries if e["option_id"].upper() == cand), None)
            if old:
                # Duplicate subjects get positional IDs. Match the actual class before its old index.
                same_subject = [e for e in entries if e["subject"] == old["subject"]]
                for keys in (("teacher", "room"), ("teacher",), ("room",)):
                    if not any(old[k] for k in keys):
                        continue
                    matches = [e for e in same_subject if all(e[k] == old[k] for k in keys)]
                    if len(matches) == 1:
                        picked = matches[0]["option_id"]
                        break
                if not picked and old_entries == entries:
                    picked = old["option_id"]
                if not picked and len(same_subject) == 1 and sum(
                    e["subject"] == old["subject"] for e in old_entries
                ) == 1:
                    picked = same_subject[0]["option_id"]
                if not picked:
                    # An index can suggest a default, but cannot confirm a replacement section.
                    if unconfirmed is not None:
                        unconfirmed.add(g_name)
                    cand_entry = next((e for e in entries if e["option_id"].upper() == cand), None)
                    if cand_entry is not None and cand_entry["subject"] == old["subject"]:
                        picked = cand_entry["option_id"]
                    elif same_subject:
                        picked = same_subject[0]["option_id"]
            else:
                picked = valid_ids.get(cand) or subj_map.get(cand.split("#", 1)[0], "")
        # A summary or a default is useful for preview, but is not consent.
        if unconfirmed is not None and (not picked or
                ((existing_user or {}).get("raw_class_template") or {}).get("electives_pending")):
            unconfirmed.add(g_name)
        if not picked and g_idx < len(prior_tokens):
            tok = prior_tokens[g_idx]
            picked = valid_ids.get(tok) or subj_map.get(tok, "")
        chosen[g_name] = picked or entries[0]["option_id"]
    return chosen


def elective_slot_defaults(
    slot: dict[str, Any], option_id: str, option: dict[str, str],
) -> tuple[str, str, bool]:
    """Return inherited teacher, room and whether a slot-specific room applies."""
    subject = option.get("subject") or option_id.split("#", 1)[0]
    overrides = {str(k).upper(): str(v).upper() for k, v in (slot.get("room_override") or {}).items()}
    special = overrides.get(option_id.upper()) or overrides.get(subject.upper())
    return (
        option.get("teacher") or str(slot.get("teacher") or ""),
        special or option.get("room") or str(slot.get("room") or ""),
        bool(special),
    )


def resolve_template_with_electives(
    template: dict[str, Any],
    selected_electives: dict[str, str],
) -> dict[str, Any]:
    """
    Resolve a ClassTimetableTemplate + student's chosen electives into a personal
    cycle_days dictionary. Supports multi-class same-subject blocks ('CHEM#2') and
    preserves single-period special room overrides!
    """
    elective_groups: dict[str, list[dict[str, str]]] = template.get("elective_groups") or {}
    norm_group_lookup: dict[str, dict[str, dict[str, str]]] = {}
    for g_name, options in elective_groups.items():
        g_key = _normalize_group_key(g_name)
        g_map: dict[str, dict[str, str]] = {}
        for entry in build_elective_option_entries(options):
            g_map[entry["option_id"].upper()] = entry
            if entry["subject"] not in g_map:
                g_map[entry["subject"]] = entry
        norm_group_lookup[g_key] = g_map

    norm_selected: dict[str, str] = {
        _normalize_group_key(k): str(v).strip().upper()
        for k, v in (selected_electives or {}).items()
        if str(v).strip()
    }

    source_grid: dict[str, list[dict[str, Any]]] = template.get("grid") or template.get("cycle_days") or {}
    resolved_days: dict[str, list[dict[str, Any]]] = {}
    auto_tips: dict[str, str] = deepcopy(template.get("day_tips") or {})

    for day_key, items in source_grid.items():
        day_lessons: list[dict[str, Any]] = []
        special_notes: list[str] = []

        for item in sorted(items, key=lambda x: int(x["period"])):
            p = int(item["period"])
            raw_subj = str(item["subject"]).strip()
            norm_subj_key = _normalize_group_key(raw_subj)
            teacher = str(item.get("teacher") or "")
            room = str(item.get("room") or "")
            note = str(item.get("note") or "")
            if norm_subj_key in norm_selected:
                chosen_tok = norm_selected[norm_subj_key]
                opt_meta = (norm_group_lookup.get(norm_subj_key) or {}).get(chosen_tok, {})
                subj = opt_meta.get("subject") or chosen_tok.split("#", 1)[0]
                teacher, room, special = elective_slot_defaults(item, chosen_tok, opt_meta)
                personal = (template.get("personal_lesson_edits") or {}).get(f"{day_key}:{p}")
                if isinstance(personal, dict) and personal.get("option") == chosen_tok:
                    if personal.get("inherit") != "teacher":
                        teacher = personal["teacher"]
                    if personal.get("inherit") != "room":
                        room = personal["room"]
                        special = False
                if special:
                    note = f"特例課室 {room}"
                    special_notes.append(f"第 {p} 節 **{subj}** 改於 **`{room}`** 上課（非平時課室）")
                elif note == "選修組別" or note.startswith(("含特例課室覆蓋(", "特例課室 ")):
                    note = ""
            else:
                subj = raw_subj.upper() if len(raw_subj) <= 10 else raw_subj
                overrides = {str(k).upper(): str(v).upper() for k, v in (item.get("room_override") or {}).items()}
                ov_room = overrides.get(subj.upper())
                if ov_room:
                    room = ov_room
                    note = f"特例課室 {room}"
                    special_notes.append(f"第 {p} 節 **{subj}** 改於 **`{room}`** 上課（非平時課室）")

            day_lessons.append(
                {
                    "period": p,
                    "time": str(item.get("time") or ""),
                    "subject": subj,
                    "teacher": teacher,
                    "room": room,
                    "note": note,
                }
            )

        day_lessons.sort(key=lambda x: x["period"])
        resolved_days[str(day_key)] = day_lessons

        if str(day_key) not in auto_tips:
            built_tip = build_auto_day_reminders(day_lessons, special_notes=special_notes)
            if built_tip:
                auto_tips[str(day_key)] = built_tip

    chosen_list: list[str] = []
    for g in elective_groups.keys():
        g_key = _normalize_group_key(g)
        if g_key in norm_selected:
            tok = norm_selected[g_key]
            meta = (norm_group_lookup.get(g_key) or {}).get(tok, {})
            chosen_list.append(meta.get("subject") or tok.split("#", 1)[0])
    electives_summary = " / ".join(chosen_list) if chosen_list else str(template.get("electives_summary", ""))

    return {
        "class_name": template.get("class_name", ""),
        "homeroom": template.get("homeroom", ""),
        "cycle_length": int(template["cycle_length"]) if template.get("cycle_length") else max(map(int, resolved_days), default=6),
        "electives_summary": electives_summary,
        "bell_schedule": template.get("bell_schedule") or get_default_bell_schedule("hk_7p"),
        "subjects": merge_subject_metadata(template.get("subjects")),
        "cycle_days": resolved_days,
        "day_tips": auto_tips,
    }


def _import_electives(data: dict[str, Any]) -> tuple[dict[str, list[dict[str, str]]], dict[str, str]]:
    """Use the same group identities as the resolver before saving any options."""
    raw_groups = data.get("elective_groups")
    if raw_groups is None:
        return {}, {}
    if not isinstance(raw_groups, dict):
        raise ValueError("`elective_groups` 必須為物件。")
    groups: dict[str, list[dict[str, str]]] = {}
    labels: dict[str, str] = {}
    for raw_name, options in raw_groups.items():
        name = raw_name.strip()
        key = _normalize_group_key(name)
        if not key or not isinstance(options, list) or not options:
            raise ValueError("選修組別必須有名稱及至少一個有效選項。")
        if key in labels:
            raise ValueError(f"選修組別重複：`{labels[key]}` 和 `{name}` 對應到同一組。")
        labels[key] = name
        groups[name] = []
        for option in options:
            subject = option.get("subject") if isinstance(option, dict) else None
            if not isinstance(subject, str) or not subject.strip():
                raise ValueError(f"選修組別 `{name}` 的選項缺少有效的 `subject`。")
            groups[name].append({
                "subject": subject.strip().upper(),
                "teacher": str(option.get("teacher") or "").strip(),
                "room": str(option.get("room") or "").strip(),
            })

    selected: dict[str, str] = {}
    saved = data.get("selected_electives")
    if isinstance(saved, dict):
        for alias, value in saved.items():
            group = labels.get(_normalize_group_key(alias))
            if group is None:
                continue
            if group in selected:
                raise ValueError(f"選修組別 `{group}` 有重複的選擇。")
            pick = value.strip().upper() if isinstance(value, str) else ""
            if pick not in {e["option_id"] for e in build_elective_option_entries(groups[group])}:
                raise ValueError(f"選修組別 `{group}` 的選擇無效，請檢查 `selected_electives`。")
            selected[group] = pick
    return groups, selected
