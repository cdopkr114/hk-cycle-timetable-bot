"""Golden Embed dictionaries captured before splitting the renderer at 148db0c."""

import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from ui_embeds import build_timetable_embed


class _Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 9, 7, 1, tzinfo=timezone.utc).astimezone(tz)


def _cases():
    lessons = [
        {"period": 1, "subject": "MATH", "room": "201", "time": "08:00", "teacher": "Lee"},
        {"period": 6, "subject": "PE", "room": "Gym", "time": "13:45"},
    ]
    cfg = {
        "school": {"short_name": "Demo", "school_key": "demo", "calendar_mode": "offline"},
        "student": {"class_name": "2A", "homeroom": "201", "electives_summary": "ICT"},
        "bell_schedule": {"regular": {"afternoon_start_period": 6}},
    }
    empty = {
        "date": "2026-09-07", "weekday": "Mon", "cycle_day": None, "events": [], "lessons": [],
        "is_exam": False, "is_holiday": False, "is_weekend": False, "is_compressed": False,
    }
    regular = dict(empty, cycle_day=2, lessons=lessons, tip="帶備體育服", synced_at_local="08:30")
    special = dict(regular, is_compressed=True, calibration_applied=True, events=["Open Day"])
    holiday = dict(empty, date="2026-09-08", weekday="Tue", is_holiday=True)
    exam = dict(empty, date="2026-09-09", weekday="Wed", is_exam=True)
    weekend = dict(empty, date="2026-09-12", weekday="Sat", is_weekend=True, events=["Club"])
    for lang in ("zh-Hant", "zh-Hans", "en"):
        config = dict(cfg, language=lang)
        for kind in ("unconfigured", "error"):
            yield f"{lang}-{kind}", {"kind": kind}, config
        yield f"{lang}-cycle", {"kind": "cycle", "cycle_day": 2, "lessons": lessons, "tip": "帶備體育服"}, config
        yield f"{lang}-week", {
            "kind": "week", "days": [special, holiday, exam, weekend],
            "today_iso": holiday["date"], "start_date": regular["date"], "end_date": "2026-09-13",
        }, config
        yield f"{lang}-live", {
            "info": regular, "relative_label": "Today",
            "live_status": {"active_period": 1, "banner": "08:15"},
            "sync_banner": {"live_ok": True, "cycle_days_count": 40, "event_ranges_count": 2},
        }, config
        yield f"{lang}-compressed", {
            "info": special,
            "class_sync": {"version": 2, "calibration_from_class": True,
                           "last_change_note": "班別課表已更新至 v2", "updated_at": "2026-09-06T00:00:00Z"},
            "sync_banner": {"calendar_mode": "snapshot"},
            "intervening_events": [{"short_date": "09-06", "weekday": "Sun", "events": ["Club"]}],
        }, dict(config, bell_schedule={"compressed": {
            "summary_note": "壓縮時間表", "sections": [{"periods": [1], "label": "早課"}],
        }})
        yield f"{lang}-missing", {"info": empty, "not_found": True}, config
    for name, info in (("holiday", holiday), ("exam", exam), ("weekend", weekend),
                       ("fallback", special), ("no-import", dict(regular, lessons=[]))):
        yield name, {"info": info}, cfg
    yield "cycle-empty", {"kind": "cycle", "cycle_day": 1}, None
    yield "expired", {
        "info": regular, "sync_banner": {"last_error": "timeout"},
        "class_sync": {"version": 2, "last_change_note": "Expired", "updated_at": "2026-08-29"},
    }, cfg
    yield "oversized", {
        "info": dict(regular, events=["x" * 250] * 10, lessons=lessons * 100, tip="z" * 1200),
        "heading_prefix": "Title" * 100, "live_status": {"banner": "!" * 3500},
    }, cfg


class TimetableSnapshots(unittest.TestCase):
    @patch("ui_embeds.datetime", _Clock)
    def test_embed_dicts(self):
        path = Path(__file__).with_name("fixtures") / "timetable_embeds.json"
        expected = json.loads(path.read_text(encoding="utf-8"))
        for name, payload, config in _cases():
            with self.subTest(case=name):
                self.assertEqual(build_timetable_embed(payload, config).to_dict(), expected.pop(name))
        self.assertEqual(expected, {})
