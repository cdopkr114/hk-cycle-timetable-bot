"""Round 5 regression tests: CDC-01..CDC-11 (db, schedule_engine, class_sync_service)."""

from __future__ import annotations

import json
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from unittest.mock import patch

from class_sync_service import (
    export_class_pack_json,
    import_class_pack_json,
    join_managed_class,
    publish_class_calibration,
    publish_class_from_manager,
    strip_personal_template_fields,
)
from db import TimetableDB
from schedule_engine import (
    _localize_synced_label,
    build_runtime_user_config,
    discover_school_ics,
    get_day_info,
    sync_school_calendar,
)
from ssrf_guard import SafeFetchResult
from ui_setup import apply_template_to_user


def _tpl(days: int = 5) -> dict:
    return {
        "class_name": "4A",
        "homeroom": "401",
        "cycle_length": days,
        "bell_schedule": {"regular": {"periods": [{"period": 1, "start": "08:15", "end": "08:55"}]}},
        "subjects": {"CHIN": {"name": "中文", "emoji": "📖"}},
        "elective_groups": {},
        "grid": {str(i): [{"period": 1, "subject": "CHIN", "room": "401", "teacher": "Mr Ho"}] for i in range(1, days + 1)},
    }


def _ics(*summaries: str) -> SafeFetchResult:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0"]
    for idx, s in enumerate(summaries, 1):
        lines.extend(["BEGIN:VEVENT", f"UID:u{idx}", f"DTSTART;VALUE=DATE:2026090{idx}", f"SUMMARY:{s}", "END:VEVENT"])
    lines.append("END:VCALENDAR")
    return SafeFetchResult("https://example.edu.hk/c.ics", 200, "text/calendar", "\r\n".join(lines))


class Round5EngineDbSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)

    def test_cdc01_pack_export_import_preserves_sub6_placeholder_directory_cycle_length(self) -> None:
        self.db.upsert_school(
            school_key="dir-sub5", name="Sub5 Sec", short_name="S5", calendar_mode="offline", cycle_length=6,
            offline_config={
                "directory_source": "web_calendar", "cycle_length_placeholder": True,
                "cycle_length": 6, "anchor_date": "2026-09-07", "anchor_day": 1,
                "use_hk_holidays": False, "school_weekdays": [0, 1, 2, 3, 4],
            },
        )
        apply_template_to_user(self.db, "mgr1", _tpl(5), school_key="dir-sub5")
        cls = publish_class_from_manager(self.db, "mgr1")["class"]
        pack_raw = export_class_pack_json(self.db, cls["class_id"], "mgr1")

        db2 = TimetableDB(":memory:")
        self.addCleanup(db2.close)
        imp = import_class_pack_json(db2, "mgr2", pack_raw)
        cfg = build_runtime_user_config(db2.get_user("mgr2"), db2.get_school(imp["class"]["school_key"]))
        info = get_day_info(cfg, date(2026, 9, 14), {"cycle_days": {}, "event_ranges": []})
        self.assertEqual(info["cycle_day"], 1)
        self.assertEqual(len(info["lessons"]), 1)

    def test_cdc02_concurrent_force_refresh_and_mid_fetch_url_rotation(self) -> None:
        self.db.upsert_school(school_key="s", calendar_mode="ics", cycle_ics_url="https://example.edu.hk/old.ics")
        self.db.update_school_cache(
            "s", cycle_days={"2026-09-01": 1}, event_ranges=[],
            synced_at_ts=time.time() - 10, synced_at_local="cached",
        )
        # Case (a): Thread 2 force=True waits behind Thread 1 (force=False, no fetch) -> Thread 2 MUST fetch
        held = threading.Event()
        release = threading.Event()
        orig_get = self.db.get_school
        once = {"hit": False}

        def slow_get(sk: str):
            res = orig_get(sk)
            if not once["hit"]:
                once["hit"] = True
                held.set()
                release.wait(2)
            return res

        with patch.object(self.db, "get_school", side_effect=slow_get), \
             patch("schedule_engine.safe_fetch_text", return_value=_ics("Day 4")) as fetch, \
             ThreadPoolExecutor(2) as pool:
            f1 = pool.submit(sync_school_calendar, self.db, "s", force=False)
            self.assertTrue(held.wait(2))
            f2 = pool.submit(sync_school_calendar, self.db, "s", force=True)
            time.sleep(0.05)
            release.set()
            f1.result()
            res2 = f2.result()
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(res2["cycle_days"], {"2026-09-01": 4})

        # Case (b): URL rotates mid-fetch -> waiting thread fetches new URL instead of returning empty cache
        started = threading.Event()
        release2 = threading.Event()

        def mock_fetch(url: str, **kw):
            if "old.ics" in url:
                started.set()
                self.db.upsert_school(school_key="s", calendar_mode="ics", cycle_ics_url="https://example.edu.hk/new.ics")
                release2.wait(2)
                return _ics("Day 1")
            return _ics("Day 5")

        self.db.upsert_school(school_key="s", calendar_mode="ics", cycle_ics_url="https://example.edu.hk/old.ics")
        with patch("schedule_engine.safe_fetch_text", side_effect=mock_fetch), ThreadPoolExecutor(2) as pool:
            fa = pool.submit(sync_school_calendar, self.db, "s", force=True)
            self.assertTrue(started.wait(2))
            fb = pool.submit(sync_school_calendar, self.db, "s", force=True)
            time.sleep(0.05)
            release2.set()
            fa.result()
            res_b = fb.result()
        self.assertEqual(res_b["cycle_days"], {"2026-09-01": 5})

    def test_cdc03_hybrid_mode_honors_offline_config_and_fallback_calibration_applied(self) -> None:
        cfg = {
            "school": {"calendar_mode": "hybrid", "cycle_length": 6},
            "offline_config": {
                "anchor_date": "2026-09-07", "anchor_day": 1, "cycle_length": 6,
                "use_hk_holidays": False, "term_end": "2026-09-10",
                "holidays": [{"start": "2026-09-08", "end": "2026-09-08", "label": "Custom Holiday"}],
                "compressed": [{"start": "2026-09-09", "end": "2026-09-09", "label": "Half Day"}],
            },
            "calibration": {"anchor_date": "", "anchor_day": None, "cycle_length": 6, "suspended_dates": ["2026-09-07"]},
            "cycle_days": {str(i): [{"period": 1, "subject": "CHIN"}] for i in range(1, 7)},
        }
        cal = {"cycle_days": {"2026-09-08": 2, "2026-09-09": 3, "2026-09-11": 5}, "event_ranges": []}
        i8 = get_day_info(cfg, date(2026, 9, 8), cal)
        i9 = get_day_info(cfg, date(2026, 9, 9), cal)
        i10 = get_day_info(cfg, date(2026, 9, 10), cal)
        i11 = get_day_info(cfg, date(2026, 9, 11), cal)
        self.assertIsNone(i8["cycle_day"])
        self.assertTrue(i8["is_holiday"])
        self.assertTrue(i9["is_compressed"])
        self.assertTrue(i10["calibration_applied"])
        self.assertIsNone(i11["cycle_day"])

    def test_cdc04_clearing_class_calibration_resets_member_personal_cleared(self) -> None:
        self.db.upsert_school(school_key="off1", name="S", calendar_mode="offline", cycle_length=6)
        apply_template_to_user(self.db, "mgr", _tpl(6), school_key="off1")
        cls = publish_class_from_manager(self.db, "mgr")["class"]
        join_managed_class(self.db, "stu", cls["join_code"])
        publish_class_calibration(self.db, "mgr", cls["class_id"], {"anchor_date": "2026-09-07", "anchor_day": 2, "cycle_length": 6})
        # Member explicitly clears calibration -> personal_cleared
        self.db.update_user_calibration("stu", None, source="personal_cleared")
        # Manager resets class calibration to None -> MUST clear personal_cleared
        reset_res = publish_class_calibration(self.db, "mgr", cls["class_id"], None)
        self.assertEqual(reset_res["preserved_personal_cal"], 0)
        self.assertEqual(self.db.get_user("stu")["calibration_source"], "personal")
        # Next typhoon broadcast reaches the member
        cal2 = {"anchor_date": "2026-09-14", "anchor_day": 4, "cycle_length": 6}
        publish_class_calibration(self.db, "mgr", cls["class_id"], cal2)
        self.assertEqual(self.db.get_user("stu")["calibration"], cal2)

    def test_cdc05_publish_class_calibration_uses_effective_length_and_normalizes_dict(self) -> None:
        self.db.upsert_school(
            school_key="dir-p6", name="7DayDir", calendar_mode="offline", cycle_length=6,
            offline_config={"directory_source": "web_calendar", "cycle_length_placeholder": True, "cycle_length": 6},
        )
        apply_template_to_user(self.db, "mgr7", _tpl(7), school_key="dir-p6")
        cls = publish_class_from_manager(self.db, "mgr7")["class"]
        publish_class_calibration(self.db, "mgr7", cls["class_id"], {"anchor_date": " 2026-09-07 ", "anchor_day": 7, "note": "N" * 300, "rogue_key": "bad"})
        stored = self.db.get_managed_class(cls["class_id"])["class_calibration"]
        self.assertEqual(stored["anchor_date"], "2026-09-07")
        self.assertEqual(stored["anchor_day"], 7)
        self.assertEqual(stored["cycle_length"], 7)
        self.assertEqual(len(stored["note"]), 120)
        self.assertNotIn("rogue_key", stored)

    def test_cdc06_strip_personal_template_fields_syncs_cycle_length_with_cycle_days(self) -> None:
        self.db.upsert_school(school_key="off7", name="S7", calendar_mode="offline", cycle_length=7)
        apply_template_to_user(self.db, "u7", _tpl(6), school_key="off7")
        u = self.db.get_user("u7")
        days = dict(u["cycle_days"])
        days["7"] = [{"period": 1, "subject": "CHIN", "room": "401", "teacher": "Mr Ho"}]
        self.db.upsert_user("u7", cycle_days=days)
        stripped = strip_personal_template_fields(self.db.get_user("u7"))
        self.assertEqual(stripped["cycle_length"], 7)

    def test_cdc07_delete_user_data_scrubs_preserved_share_code_creator_id(self) -> None:
        code = self.db.create_share_code("u_gdpr", "off1", {"template": _tpl(6)})
        self.db.delete_user_data("u_gdpr", delete_created_share_codes=False)
        row = self.db._conn.execute("SELECT creator_user_id FROM share_codes WHERE code = ?", (code,)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["creator_user_id"], "")

    def test_cdc08_import_class_pack_rejects_anchor_day_gt_cycle_len_and_inverted_term(self) -> None:
        base_pack = {
            "schema_version": "b2c2b_class_pack_v1",
            "school": {"name": "Bad", "short_name": "B", "calendar_mode": "offline", "cycle_length": 6, "offline_config": {}},
            "template": _tpl(6),
            "class_calibration": None,
        }
        p1 = json.loads(json.dumps(base_pack))
        p1["school"]["offline_config"] = {"cycle_length": 6, "anchor_date": "2026-09-07", "anchor_day": 9}
        with self.assertRaises(ValueError):
            import_class_pack_json(self.db, "u1", json.dumps(p1))

        p2 = json.loads(json.dumps(base_pack))
        p2["school"]["offline_config"] = {"cycle_length": 6, "anchor_date": "2026-09-07", "anchor_day": 1, "term_start": "2027-07-01", "term_end": "2026-09-01"}
        with self.assertRaises(ValueError):
            import_class_pack_json(self.db, "u2", json.dumps(p2))

    def test_cdc09_discover_school_ics_excludes_pure_cycle_markers_from_secondary_feed(self) -> None:
        html_page = "<html><title>Two Feeds</title><a href='https://two.edu.hk/a.ics'>a</a><a href='https://two.edu.hk/b.ics'>b</a></html>"
        with patch("schedule_engine.validate_public_https_url", side_effect=lambda u, **kw: u), \
             patch(
                 "schedule_engine.safe_fetch_text",
                 side_effect=[
                     SafeFetchResult("https://two.edu.hk/cal", 200, "text/html", html_page),
                     _ics("Day 1", "Day 2", "Day 3"),
                     _ics("Day 1", "Day 2"),
                 ],
             ):
            info = discover_school_ics("https://two.edu.hk/cal")
        self.assertEqual(info["event_ranges"], [])
        self.assertEqual(info["external_events"], [])

    def test_cdc10_anchorless_school_marks_calibration_applied_before_cal_anchor(self) -> None:
        cfg_off = {
            "school": {"calendar_mode": "offline", "cycle_length": 6},
            "offline_config": {"use_hk_holidays": False, "cycle_length": 6},
            "calibration": {"anchor_date": "2026-09-14", "anchor_day": 3, "cycle_length": 6, "suspended_dates": []},
            "cycle_days": {str(i): [{"period": 1, "subject": "CHIN"}] for i in range(1, 7)},
        }
        info_off = get_day_info(cfg_off, date(2026, 9, 11), {"cycle_days": {}, "event_ranges": []})
        self.assertEqual(info_off["cycle_day"], 2)
        self.assertTrue(info_off["calibration_applied"])

        cfg_oe = {
            "school": {"calendar_mode": "odd_even", "cycle_length": 10},
            "offline_config": {"use_hk_holidays": False, "cycle_length": 10},
            "calibration": {"anchor_date": "2026-09-14", "anchor_week": "B", "cycle_length": 10, "suspended_dates": []},
            "cycle_days": {str(i): [{"period": 1, "subject": "CHIN"}] for i in range(1, 11)},
        }
        info_oe = get_day_info(cfg_oe, date(2026, 9, 11), {"cycle_days": {}, "event_ranges": []})
        self.assertEqual(info_oe["cycle_day"], 5)
        self.assertTrue(info_oe["calibration_applied"])

    def test_cdc11_localize_synced_label_preserves_traditional_chinese_offline_cache(self) -> None:
        self.assertEqual(_localize_synced_label("離線快取", "zh-Hant"), "離線快取")
        self.assertEqual(_localize_synced_label("离线缓存", "zh-Hant"), "離線快取")
        self.assertEqual(_localize_synced_label("離線快取", "zh-Hans"), "离线缓存")
        self.assertEqual(_localize_synced_label("離線快取", "en"), "Offline Cache")


if __name__ == "__main__":
    unittest.main()
