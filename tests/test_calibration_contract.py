"""Both forms apply the same constraints, including translated error codes."""
import unittest

from calibration import parse_calibration
from domain_errors import ErrorCode, InputError, localized_error


class CalibrationContractTests(unittest.TestCase):
    def parse(self, for_class, **kwargs):
        values = dict(mode="offline", cycle_len=7, has_anchor_week=False, actual="Day 3",
                      anchor="2026-09-10", suspended="2026-09-02..2026-09-03")
        return parse_calibration(**{**values, **kwargs}, for_class=for_class)

    def test_match_across_modes(self):
        for mode, value, expected in (("weekly", "", None), ("offline", "第7天", 7),
                                      ("odd_even", "Week B", 6), ("odd_even", "8", 8)):
            opts = dict(mode=mode, actual=value, cycle_len=10 if mode == "odd_even" else 7)
            personal, shared = (self.parse(flag, **opts) for flag in (False, True))
            self.assertEqual(personal["anchor_day"], expected)
            self.assertNotEqual(personal.pop("note"), shared.pop("note"))
            self.assertEqual(personal, shared)

    def test_error_codes_do_not_depend_on_the_translation(self):
        for flag in (True, False):
            with self.assertRaises(InputError) as caught:
                self.parse(flag, anchor="2026-09-02")
            self.assertEqual(caught.exception.code, ErrorCode.ANCHOR_CLOSED)
            self.assertIn("2026-09-02", localized_error(caught.exception, "en"))
            self.assertIn("不能同时", localized_error(caught.exception, "zh-Hans"))
        self.assertIn("between 1 and 7", localized_error(InputError(ErrorCode.DAY_LIMIT, "changed", limit=7), "en"))

    def test_clearing_is_explicitly_a_class_operation(self):
        self.assertIsNone(self.parse(True, actual="", suspended=""))
        self.assertIsNone(self.parse(True, actual="")["anchor_day"])
        with self.assertRaises(InputError):
            self.parse(False, actual="", suspended="")
