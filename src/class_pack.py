"""Validate portable class packs without holding SQLite locks."""
from __future__ import annotations

from domain_errors import AccessError, ErrorCode, InputError

import json
import re
import secrets
from copy import deepcopy
from dataclasses import dataclass
from datetime import date
from typing import Any

from calendar_rules import calibration_cycle_length
from class_members import sync_member_to_class
from class_templates import shared_template
from db import TimetableDB, atomic
from hk_holidays import DEFAULT_SUBJECTS
from json_import import load_import_json
from models import School
from profile_guard import STALE_FORM, StaleProfileError, timetable_revision
from ssrf_guard import SSRFBlockedError, validate_public_https_url
from timetable_parser import parse_ai_json_timetable

CLASS_PACK_SCHEMA_VERSION = "b2c2b_class_pack_v1"
_MAX_CLASS_PACK_BYTES = 512 * 1024


def _minimal_custom_subjects(subjects: dict[str, Any] | None) -> dict[str, Any]:
    """Keep only subject metadata that adds to or customizes DEFAULT_SUBJECTS (prevents pack size bloat)."""
    if not isinstance(subjects, dict):
        return {}
    custom: dict[str, Any] = {}
    for k, v in subjects.items():
        if not isinstance(v, dict):
            continue
        default = DEFAULT_SUBJECTS.get(str(k).upper())
        if default is None or v.get("name") != default.get("name") or v.get("emoji") != default.get("emoji"):
            custom[str(k)] = deepcopy(v)
    return custom


def _serialize_class_pack_bounded(pack: dict[str, Any]) -> str:
    """Serialize portable class pack JSON (pretty when small, compact if needed, strictly <= 512 KB)."""
    pretty = json.dumps(pack, ensure_ascii=False, indent=2)
    if len(pretty.encode("utf-8")) <= _MAX_CLASS_PACK_BYTES:
        return pretty
    compact = json.dumps(pack, ensure_ascii=False, separators=(",", ":"))
    if len(compact.encode("utf-8")) > _MAX_CLASS_PACK_BYTES:
        raise InputError(ErrorCode.PACK_SIZE, "班別部署包超過 512 KB 上限，請先精簡備註或欄位後再匯出。")
    return compact


@atomic
def _export_snapshot(
    db: TimetableDB, class_id: str, manager_user_id: str | int,
) -> tuple[dict[str, Any], School | None]:
    uid = str(manager_user_id)
    cls = db.get_managed_class(class_id)
    if cls is None:
        raise InputError(ErrorCode.NO_CLASS, "找不到指定的託管班別。")
    if str(cls["manager_user_id"]) != uid:
        raise AccessError(ErrorCode.EXPORT_DENIED, "只有班別管理者可以匯出班別部署包。")

    school_key = str(cls.get("school_key") or "").strip()
    school = db.get_school(school_key) if school_key else None
    if school_key and school is None:
        raise InputError(ErrorCode.SCHOOL, "班別綁定的學校校曆已不存在，請重新連結校曆後再匯出部署包。")
    return cls, school


def export_class_pack_json(db: TimetableDB, class_id: str, manager_user_id: str | int) -> str:
    cls, school = _export_snapshot(db, class_id, manager_user_id)
    tpl = shared_template(cls.get("template") or {})
    tpl["subjects"] = _minimal_custom_subjects(tpl.get("subjects"))
    school_payload: dict[str, Any] = {}
    if school is not None:
        off_cfg = _validate_offline_config(school.get("offline_config") or {})
        s_mode = school.get("calendar_mode") or "offline"
        eff_cycle_len = calibration_cycle_length(school, tpl.get("grid") or {}, tpl)
        if "cycle_length" in off_cfg:
            off_cfg["cycle_length"] = eff_cycle_len
        school_payload = {
            "name": school.get("name") or "",
            "short_name": school.get("short_name") or "",
            "calendar_mode": s_mode,
            "cycle_length": eff_cycle_len,
            "calendar_page_url": school.get("calendar_page_url") or "",
            "cycle_ics_url": school.get("cycle_ics_url") or "",
            "events_ics_url": school.get("events_ics_url") or "",
            "offline_config": off_cfg,
        }
        # Preserve cached snapshot / static school calendar data across export/import
        if s_mode == "snapshot" or (
            not school.get("cycle_ics_url") and (
                school.get("cache_cycle_days") or (school.get("cache_events") and not school.get("events_ics_url"))
            )
        ):
            # Apply the same structural and size limits in both directions.
            # A truncated pack could silently omit an exam or a suspension.
            dates, ranges = _validate_snapshot_cache(
                {"cycle_days": school["cache_cycle_days"], "event_ranges": school["cache_events"]},
                calendar_mode=s_mode,
                cycle_length=eff_cycle_len,
            )
            school_payload["snapshot_cache"] = {"cycle_days": dates, "event_ranges": ranges}

    pack = {
        "schema_version": CLASS_PACK_SCHEMA_VERSION,
        "school": school_payload,
        "template": tpl,
        "class_calibration": deepcopy(cls.get("class_calibration")),
    }
    return _serialize_class_pack_bounded(pack)


def _parse_iso_date_strict(raw_val: Any, field_name: str) -> str:
    if not isinstance(raw_val, str):
        raise InputError(ErrorCode.PACK_FIELDS, f"`{field_name}` 必須是 YYYY-MM-DD 字串。")
    s = raw_val.strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        raise InputError(ErrorCode.PACK_FIELDS, f"`{field_name}` 日期格式必須為 YYYY-MM-DD。")
    try:
        date.fromisoformat(s)
    except ValueError as err:
        raise InputError(ErrorCode.PACK_FIELDS, f"`{field_name}` 包含無效日期：{s}") from err
    return s


def _validate_class_calibration(
    raw_cal: Any,
    *,
    default_length: int = 6,
    calendar_mode: str | None = None,
    has_anchor_week: bool = False,
) -> dict[str, Any] | None:
    if raw_cal is None:
        return None
    if not isinstance(raw_cal, dict):
        raise InputError(ErrorCode.CALIBRATION, "`class_calibration` 必須是 JSON 物件或 null。")
    out: dict[str, Any] = {}
    raw_ad = raw_cal.get("anchor_date", "")
    if raw_ad in (None, ""):
        out["anchor_date"] = ""
    else:
        out["anchor_date"] = _parse_iso_date_strict(raw_ad, "class_calibration.anchor_date")

    raw_day = raw_cal.get("anchor_day")
    if raw_day is None:
        out["anchor_day"] = None
    elif isinstance(raw_day, bool) or not isinstance(raw_day, int) or not (1 <= raw_day <= 14):
        raise InputError(ErrorCode.CALIBRATION, "`class_calibration.anchor_day` 必須是 1 到 14 的整數或 null。")
    else:
        out["anchor_day"] = raw_day

    raw_week = raw_cal.get("anchor_week")
    if raw_week is not None and raw_week != "":
        if not isinstance(raw_week, str) or raw_week.strip().upper() not in ("A", "B"):
            raise InputError(ErrorCode.CALIBRATION, "`class_calibration.anchor_week` 只接受 'A' 或 'B'。")
        out["anchor_week"] = raw_week.strip().upper()

    raw_clen = raw_cal.get("cycle_length", default_length)
    if isinstance(raw_clen, bool) or not isinstance(raw_clen, int) or not (1 <= raw_clen <= 14):
        raise InputError(ErrorCode.CALIBRATION, "`class_calibration.cycle_length` 必須是 1 到 14 的整數。")
    out["cycle_length"] = raw_clen

    raw_susp = raw_cal.get("suspended_dates", [])
    if not isinstance(raw_susp, list):
        raise InputError(ErrorCode.CALIBRATION, "`class_calibration.suspended_dates` 必須是日期陣列。")
    dedup_susp = sorted({_parse_iso_date_strict(d, "suspended_dates[]") for d in raw_susp})
    if len(dedup_susp) > 366:
        raise InputError(ErrorCode.CALIBRATION, "`class_calibration.suspended_dates` 不可超過 366 天。")
    out["suspended_dates"] = dedup_susp
    if raw_day and raw_day > raw_clen:
        raise InputError(ErrorCode.CALIBRATION, "`class_calibration.anchor_day` 不可大於循環天數。")
    if bool(out["anchor_date"]) != bool(raw_day or out.get("anchor_week")):
        raise InputError(ErrorCode.CALIBRATION, "`class_calibration` 必須同時提供基準日與循環日或單雙周。")
    if out["anchor_date"] in out["suspended_dates"]:
        raise InputError(ErrorCode.CALIBRATION, "`class_calibration.anchor_date` 不可同時為停課日。")

    if calendar_mode == "weekly":
        if out["anchor_date"] or raw_day is not None or out.get("anchor_week"):
            raise InputError(ErrorCode.CALIBRATION, "`class_calibration` 在固定星期制模式僅支援停課日期，不可設循環基準日。")
    elif calendar_mode in ("ics", "hybrid", "offline", "snapshot") and not has_anchor_week:
        if out.get("anchor_week"):
            raise InputError(ErrorCode.CALIBRATION, "`class_calibration.anchor_week` 僅適用於單雙周校曆模式。")
    elif calendar_mode == "odd_even" or has_anchor_week:
        if raw_day is not None and not (1 <= raw_day <= 10):
            raise InputError(ErrorCode.CALIBRATION, "`class_calibration.anchor_day` 在單雙周模式下必須為 1 到 10。")
        if raw_day is not None and out.get("anchor_week"):
            expected_wk = "A" if raw_day <= 5 else "B"
            if expected_wk != out["anchor_week"]:
                raise InputError(ErrorCode.CALIBRATION, "`class_calibration.anchor_day` 與 `anchor_week` 單雙周不一致。")

    raw_note = raw_cal.get("note", "")
    if raw_note is not None and not isinstance(raw_note, str):
        raise InputError(ErrorCode.CALIBRATION, "`class_calibration.note` 必須是字串。")
    out["note"] = (raw_note or "").strip()[:120]
    return out


def _validate_range_list(raw_list: Any, field_name: str, *, max_items: int = 200) -> list[dict[str, str]]:
    if raw_list is None:
        return []
    if not isinstance(raw_list, list):
        raise InputError(ErrorCode.OFFLINE_CONFIG, f"`offline_config.{field_name}` 必須是陣列。")
    if len(raw_list) > max_items:
        raise InputError(ErrorCode.OFFLINE_CONFIG, f"`offline_config.{field_name}` 不可超過 {max_items} 筆。")
    cleaned: list[dict[str, str]] = []
    for item in raw_list:
        if not isinstance(item, dict):
            raise InputError(ErrorCode.OFFLINE_CONFIG, f"`offline_config.{field_name}[]` 必須是物件。")
        s_iso = _parse_iso_date_strict(item.get("start"), f"{field_name}.start")
        e_iso = _parse_iso_date_strict(item.get("end", s_iso), f"{field_name}.end")
        sd, ed = date.fromisoformat(s_iso), date.fromisoformat(e_iso)
        if ed < sd or (ed - sd).days > 400:
            raise InputError(ErrorCode.OFFLINE_CONFIG, f"`offline_config.{field_name}` 日期區間無效（{s_iso}..{e_iso}）。")
        entry: dict[str, str] = {"start": s_iso, "end": e_iso}
        if "summary" in item or "label" in item:
            lbl = item.get("label") if "label" in item else item.get("summary")
            if lbl is not None and not isinstance(lbl, str):
                raise InputError(ErrorCode.OFFLINE_CONFIG, f"`offline_config.{field_name}` 標題必須是字串。")
            entry["label"] = (lbl or "").strip()[:100]
        cleaned.append(entry)
    return cleaned


def _validate_offline_config(raw_off: Any) -> dict[str, Any]:
    if raw_off is None:
        return {}
    if not isinstance(raw_off, dict):
        raise InputError(ErrorCode.OFFLINE_CONFIG, "`school.offline_config` 必須是 JSON 物件。")
    out: dict[str, Any] = {}
    if "calendar_mode" in raw_off:
        cm = str(raw_off.get("calendar_mode") or "").strip().lower()
        if cm and cm not in ("offline", "weekly", "odd_even", "ics", "hybrid", "snapshot"):
            raise InputError(ErrorCode.OFFLINE_CONFIG, "`offline_config.calendar_mode` 無效。")
        if cm:
            out["calendar_mode"] = cm
    if "cycle_length" in raw_off:
        cl = raw_off["cycle_length"]
        if isinstance(cl, bool) or not isinstance(cl, int) or not (1 <= cl <= 14):
            raise InputError(ErrorCode.OFFLINE_CONFIG, "`offline_config.cycle_length` 必須是 1 到 14 的整數。")
        out["cycle_length"] = cl
    if "anchor_date" in raw_off:
        ad = raw_off["anchor_date"]
        out["anchor_date"] = "" if ad in (None, "") else _parse_iso_date_strict(ad, "offline_config.anchor_date")
    if "anchor_day" in raw_off:
        aday = raw_off["anchor_day"]
        if aday is None:
            out["anchor_day"] = None
        elif isinstance(aday, bool) or not isinstance(aday, int) or not (1 <= aday <= 14):
            raise InputError(ErrorCode.OFFLINE_CONFIG, "`offline_config.anchor_day` 必須是 1 到 14 的整數或 null。")
        else:
            out["anchor_day"] = aday
    if "anchor_week" in raw_off and raw_off["anchor_week"] not in (None, ""):
        aw = str(raw_off["anchor_week"]).strip().upper()
        if aw not in ("A", "B"):
            raise InputError(ErrorCode.OFFLINE_CONFIG, "`offline_config.anchor_week` 只接受 'A' 或 'B'。")
        out["anchor_week"] = aw
    if "use_hk_holidays" in raw_off:
        if not isinstance(raw_off["use_hk_holidays"], bool):
            raise InputError(ErrorCode.OFFLINE_CONFIG, "`offline_config.use_hk_holidays` 必須是布林值。")
        out["use_hk_holidays"] = raw_off["use_hk_holidays"]
    if "school_weekdays" in raw_off:
        wds = raw_off["school_weekdays"]
        if not isinstance(wds, list) or not wds or len(wds) > 7:
            raise InputError(ErrorCode.OFFLINE_CONFIG, "`offline_config.school_weekdays` 必須是 1 到 7 個星期索引（0–6）的陣列。")
        clean_wds: list[int] = []
        for wd in wds:
            if isinstance(wd, bool) or not isinstance(wd, int) or not (0 <= wd <= 6):
                raise InputError(ErrorCode.OFFLINE_CONFIG, "`offline_config.school_weekdays` 元素必須是 0 到 6 的整數。")
            if wd not in clean_wds:
                clean_wds.append(wd)
        out["school_weekdays"] = sorted(clean_wds)
    for rk in ("holidays", "exams", "compressed"):
        if rk in raw_off:
            out[rk] = _validate_range_list(raw_off[rk], rk)
    if "school_level" in raw_off and isinstance(raw_off["school_level"], str):
        lvl = raw_off["school_level"].strip().upper()
        if lvl in ("PRIMARY", "SECONDARY", ""):
            out["school_level"] = lvl
    if "term_start" in raw_off and raw_off["term_start"] not in (None, ""):
        out["term_start"] = _parse_iso_date_strict(raw_off["term_start"], "offline_config.term_start")
    if "term_end" in raw_off and raw_off["term_end"] not in (None, ""):
        out["term_end"] = _parse_iso_date_strict(raw_off["term_end"], "offline_config.term_end")
    if out.get("term_start") and out.get("term_end") and out["term_start"] > out["term_end"]:
        raise InputError(ErrorCode.OFFLINE_CONFIG, "`offline_config.term_start` 不可晚於 `term_end`。")
    if (
        out.get("anchor_day") is not None
        and out.get("cycle_length") is not None
        and out["anchor_day"] > out["cycle_length"]
    ):
        raise InputError(ErrorCode.OFFLINE_CONFIG, "`offline_config.anchor_day` 不可大於 `cycle_length`。")
    return out


def _validate_snapshot_cache(
    raw_cache: Any,
    *,
    calendar_mode: str = "snapshot",
    cycle_length: int = 14,
) -> tuple[dict[str, int], list[dict[str, Any]]]:
    if not isinstance(raw_cache, dict):
        raise InputError(ErrorCode.SNAPSHOT, "`school.snapshot_cache` 必須是 JSON 物件。")
    clean_days: dict[str, int] = {}
    raw_days = raw_cache.get("cycle_days", {})
    if not isinstance(raw_days, dict) or len(raw_days) > 1000:
        raise InputError(ErrorCode.CACHE_SIZE, "`school.snapshot_cache.cycle_days` 格式無效或超過 1000 筆。")
    max_slot = 5 if calendar_mode == "weekly" else (10 if calendar_mode == "odd_even" else max(1, min(14, int(cycle_length or 14))))
    for k, v in raw_days.items():
        ds = _parse_iso_date_strict(k, "snapshot_cache.cycle_days")
        if ds in clean_days:
            raise InputError(ErrorCode.SNAPSHOT, f"`school.snapshot_cache.cycle_days` 含有重複日期：{ds}。")
        if isinstance(v, bool) or not isinstance(v, int) or not (1 <= v <= max_slot):
            raise InputError(ErrorCode.SNAPSHOT, f"`school.snapshot_cache.cycle_days` 日數必須為 1 到 {max_slot}。")
        if calendar_mode in ("weekly", "odd_even"):
            wd = date.fromisoformat(ds).weekday()
            if wd >= 5 or (v - 1) % 5 != wd:
                raise InputError(ErrorCode.SNAPSHOT, f"`school.snapshot_cache.cycle_days[{ds}]` 的星期槽位 `{v}` 與實際星期不符。")
        clean_days[ds] = v
    clean_events: list[dict[str, Any]] = []
    raw_evs = raw_cache.get("event_ranges", [])
    if not isinstance(raw_evs, list) or len(raw_evs) > 1000:
        raise InputError(ErrorCode.CACHE_SIZE, "`school.snapshot_cache.event_ranges` 格式無效或超過 1000 筆。")
    for ev in raw_evs:
        if not isinstance(ev, dict):
            raise InputError(ErrorCode.SNAPSHOT, "`school.snapshot_cache.event_ranges[]` 必須是物件。")
        s_iso = _parse_iso_date_strict(ev.get("start"), "snapshot_cache.event_ranges.start")
        e_iso = _parse_iso_date_strict(ev.get("end", s_iso), "snapshot_cache.event_ranges.end")
        if date.fromisoformat(e_iso) < date.fromisoformat(s_iso):
            raise InputError(ErrorCode.SNAPSHOT, "`school.snapshot_cache.event_ranges` 結束日不可早於開始日。")
        tags = ev.get("tags", [])
        if (not isinstance(tags, list) or len(tags) > 6
                or any(not isinstance(t, str) or len(t) > 24 for t in tags)):
            raise InputError(ErrorCode.SNAPSHOT, "`school.snapshot_cache.event_ranges[].tags` 必須是最多 6 個標籤的陣列，每個標籤最多 24 字。")
        clean_events.append({
            "start": s_iso,
            "end": e_iso,
            "summary": str(ev.get("summary") or "")[:160],
            "tags": list(tags),
        })
    return clean_days, clean_events


def _sanitize_pack_url(raw_url: Any, *, allow_http_upgrade: bool = False) -> str:
    u = str(raw_url or "").strip()
    if not u:
        return ""
    if allow_http_upgrade and u.lower().startswith("http://"):
        from ics_utils import _upgrade_http_to_https

        u = _upgrade_http_to_https(u)
    return validate_public_https_url(u, resolve_dns=False)


@dataclass(frozen=True)
class _PreparedPack:
    template: dict[str, Any]
    school: dict[str, Any]
    calibration: dict[str, Any] | None


def _prepare_pack(raw_json_text: str, *, calendar_only: bool = False) -> _PreparedPack:
    cleaned = (raw_json_text or "").strip().lstrip("\ufeff")
    if not cleaned:
        raise InputError(ErrorCode.EMPTY_PACK, "班別部署包 JSON 是空的。")
    if len(cleaned.encode("utf-8")) > _MAX_CLASS_PACK_BYTES:
        raise InputError(ErrorCode.PACK_SIZE, "班別部署包超過 512 KB 上限。")

    try:
        data = load_import_json(cleaned)
    except json.JSONDecodeError as err:
        raise InputError(ErrorCode.JSON_FORMAT, f"JSON 格式有誤（第 {err.lineno} 行第 {err.colno} 字）：{err.msg}") from err

    if not isinstance(data, dict):
        raise InputError(ErrorCode.PACK_ROOT, "班別部署包最外層必須是 JSON 物件。")
    if data.get("schema_version") != CLASS_PACK_SCHEMA_VERSION:
        raise InputError(ErrorCode.PACK_VERSION, f"不支援的部署包格式版本（需要 `{CLASS_PACK_SCHEMA_VERSION}`）。")

    raw_tpl = data.get("template")
    if not isinstance(raw_tpl, dict):
        raise InputError(ErrorCode.MISSING_TEMPLATE, "班別部署包缺少有效的 `template` 欄位。")
    if calendar_only:
        if raw_tpl or not data.get("school") or data.get("class_calibration") is not None:
            raise InputError(ErrorCode.SCHOOL, "校曆分享只接受學校校曆。")
        template: dict[str, Any] = {}
    else:
        parsed_tpl = parse_ai_json_timetable(json.dumps(raw_tpl, ensure_ascii=False), strict_periods=True)
        if not parsed_tpl["ok"]:
            raise InputError(ErrorCode.BAD_TEMPLATE, f"課表範本驗證失敗：{parsed_tpl['error']}")
        template = shared_template(parsed_tpl["template"])

    raw_sch = data.get("school")
    if raw_sch is not None and not isinstance(raw_sch, dict):
        raise InputError(ErrorCode.SCHOOL, "`school` 必須是 JSON 物件。")
    school: dict[str, Any] = {}
    cycle_len = int(template.get("cycle_length") or 6)
    if raw_sch:
        school_name = str(raw_sch.get("name") or raw_sch.get("short_name") or "").strip()[:80]
        short_name = str(raw_sch.get("short_name") or school_name[:18]).strip()[:30]
        cal_mode = str(raw_sch.get("calendar_mode") or "offline").strip().lower()
        if cal_mode not in ("ics", "offline", "weekly", "odd_even", "hybrid", "snapshot"):
            cal_mode = "offline"
        c_len = raw_sch.get("cycle_length")
        tpl_max_day = max(
            (int(k) for k in (template.get("grid") or {}).keys() if str(k).isdigit()),
            default=1,
        )
        try:
            cycle_len = int(c_len) if not isinstance(c_len, bool) and c_len is not None else int(template.get("cycle_length") or 6)
        except (TypeError, ValueError):
            cycle_len = int(template.get("cycle_length") or 6)
        cycle_len = max(1, min(14, max(cycle_len, int(template.get("cycle_length") or 1), tpl_max_day)))

        try:
            page_url = _sanitize_pack_url(raw_sch.get("calendar_page_url"), allow_http_upgrade=True)
            cycle_url = _sanitize_pack_url(raw_sch.get("cycle_ics_url"))
            events_url = _sanitize_pack_url(raw_sch.get("events_ics_url"))
        except SSRFBlockedError as err:
            raise InputError(ErrorCode.BAD_URL, f"部署包內的校曆網址未通過安全檢查：{err}") from err

        off_cfg = _validate_offline_config(raw_sch.get("offline_config"))
        if "cycle_length" in off_cfg:
            off_cfg["cycle_length"] = cycle_len
        if cal_mode == "weekly":
            cycle_len = 5
            if "cycle_length" in off_cfg:
                off_cfg["cycle_length"] = 5
        elif cal_mode == "odd_even":
            cycle_len = 10
            if "cycle_length" in off_cfg:
                off_cfg["cycle_length"] = 10
        if off_cfg.get("anchor_day") is not None and off_cfg["anchor_day"] > cycle_len:
            raise InputError(ErrorCode.OFFLINE_CONFIG, f"`offline_config.anchor_day`（{off_cfg['anchor_day']}）超出學校循環天數（{cycle_len}）。")
        snap_cache = (
            _validate_snapshot_cache(
                raw_sch.get("snapshot_cache"),
                calendar_mode=cal_mode,
                cycle_length=cycle_len,
            )
            if raw_sch.get("snapshot_cache") is not None
            else None
        )
        if cal_mode == "snapshot" and snap_cache is None:
            cal_mode = "offline"

        cls_cal = _validate_class_calibration(
            data.get("class_calibration"),
            default_length=cycle_len,
            calendar_mode=cal_mode,
            has_anchor_week=bool(off_cfg.get("anchor_week")),
        )
        school = {
            "name": school_name,
            "short_name": short_name,
            "calendar_mode": cal_mode,
            "cycle_length": cycle_len,
            "calendar_page_url": page_url,
            "cycle_ics_url": cycle_url,
            "events_ics_url": events_url,
            "offline_config": off_cfg,
        }
        if snap_cache is not None:
            school["snapshot_cache"] = {"cycle_days": snap_cache[0], "event_ranges": snap_cache[1]}
    else:
        cls_cal = _validate_class_calibration(data.get("class_calibration"), default_length=cycle_len)

    # A validated import must still fit the portable format when exported.
    public = shared_template(template)
    public["subjects"] = _minimal_custom_subjects(public.get("subjects"))
    canonical = json.dumps({
        "schema_version": CLASS_PACK_SCHEMA_VERSION, "school": school,
        "template": public, "class_calibration": cls_cal,
    }, ensure_ascii=False, separators=(",", ":"))
    if len(canonical.encode("utf-8")) > _MAX_CLASS_PACK_BYTES:
        raise InputError(ErrorCode.PACK_SIZE, "班別部署包正規化後超過 512 KB 上限，請精簡備註或欄位後再試。")
    return _PreparedPack(template, school, cls_cal)


def _check_import_target(db: TimetableDB, uid: str, revision: bytes | None) -> None:
    if revision is not None and timetable_revision(db.get_user(uid)) != revision:
        raise StaleProfileError(STALE_FORM)
    if db.list_managed_classes_by_manager(uid):
        raise InputError(ErrorCode.IMPORT_CONFLICT, "你目前已管理一個託管班別，請先在 `/class` 解散現有班別後再匯入新的部署包。")


def import_class_pack_json(
    db: TimetableDB, manager_user_id: str | int, raw_json_text: str, *,
    default_language: str | None = None, expected_revision: bytes | None = None,
) -> dict[str, Any]:
    uid = str(manager_user_id)
    _check_import_target(db, uid, expected_revision)
    pack = _prepare_pack(raw_json_text)
    return _save_pack(db, uid, pack, default_language, expected_revision)


@atomic
def _save_pack(
    db: TimetableDB, uid: str, pack: _PreparedPack, default_language: str | None,
    expected_revision: bytes | None,
) -> dict[str, Any]:
    _check_import_target(db, uid, expected_revision)
    school_key = None
    if pack.school:
        school = pack.school.copy()
        cache = school.pop("snapshot_cache", None)
        short_name = school["short_name"]
        slug = re.sub(r"[^a-z0-9]+", "-", (short_name or "pack").lower()).strip("-")[:18] or "school"
        school_key = ""
        for _ in range(16):
            cand_key = f"pack-{slug}-{secrets.token_hex(6)}"
            if db.get_school(cand_key) is None:
                school_key = cand_key
                break
        if not school_key:
            raise RuntimeError("無法產生唯一部署包學校識別碼，請稍後再試。")
        db.upsert_school(school_key=school_key, **school)
        if cache is not None:
            db.update_school_cache(
                school_key, cycle_days=cache["cycle_days"], event_ranges=cache["event_ranges"],
                synced_at_ts=0.0, synced_at_local="pack-import", last_error="",
            )
    template = pack.template
    cls = db.create_managed_class(
        uid,
        school_key=school_key,
        school_name=pack.school.get("name", ""),
        class_name=template.get("class_name", ""),
        homeroom=template.get("homeroom", ""),
        template=template,
        class_calibration=pack.calibration,
        last_change_note="由班別部署包匯入建立",
    )
    if sync_member_to_class(
        db,
        uid,
        cls,
        force_apply_calibration=True,
        bump_join_count=True,
        default_language=default_language,
    ) is None:
        raise RuntimeError("Could not bind the class manager")
    return {
        "class": db.get_managed_class(cls["class_id"]) or cls,
        "school_key": school_key,
    }
