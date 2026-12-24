"""One cycle label must mean the same thing on import, lookup and a persistent card."""
from types import SimpleNamespace
import unittest

from bot import _extract_card_cursor
from calendar_parser import _parse_cycle_day_value
from ics_utils import _build_event_ranges, _extract_cycle_days_from_events
from schedule_engine import _build_payload_with_cal
from timetable_parser import _parse_timetable_day_key
from ui_embeds import build_timetable_embed


class CycleLabelTests(unittest.TestCase):
    def event(self, summary):
        return {"summary": summary, "start": "2026-09-01", "end": "2026-09-01"}

    def test_long_cycle_round_trip_in_three_languages(self):
        for day, roman, chinese in ((11, "XI", "十一"), (12, "XII", "十二"),
                                    (13, "XIII", "十三"), (14, "XIV", "十四")):
            for label in (f"Day {roman}", f"第{chinese}日"):
                with self.subTest(label=label):
                    self.assertEqual(_parse_timetable_day_key(label), day)
                    self.assertEqual(_parse_cycle_day_value(label), day)
                    events = [self.event(label)]
                    self.assertEqual(_extract_cycle_days_from_events(events), {"2026-09-01": day})
                    self.assertEqual(_build_event_ranges(events, exclude_pure_cycle_markers=True), [])
                    for lang in ("zh-Hant", "zh-Hans", "en"):
                        config = {"language": lang, "cycle_days": {str(day): [{"period": 1, "subject": "ENG"}]}}
                        payload = _build_payload_with_cal(config, {}, custom=label)
                        self.assertEqual(payload["kind"], "cycle")
                        embed = build_timetable_embed(payload, config)
                        self.assertEqual(_extract_card_cursor(SimpleNamespace(embeds=[embed])), ("cycle", day))

    def test_range_titles_and_other_events_are_not_cycle_markers(self):
        for label in ("Day X–XIV", "Day XI - Day XII", "Day XIV of Sports Day",
                      "第十一日至第十四日", "考試第十一日", "Day XV", "Day IIII"):
            with self.subTest(label=label):
                self.assertEqual(_extract_cycle_days_from_events([self.event(label)]), {})

    def test_roman_cycle_prefix_and_lowercase(self):
        for label in ("C1-XIV", "2/xiV", "Cycle 1 Day XIV"):
            self.assertEqual(_extract_cycle_days_from_events([self.event(label)]), {"2026-09-01": 14})
            self.assertEqual(_build_event_ranges([self.event(label)], exclude_pure_cycle_markers=True), [])
