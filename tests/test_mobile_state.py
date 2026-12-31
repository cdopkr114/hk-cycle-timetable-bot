import os
import unittest
from unittest.mock import patch

from db import TimetableDB, CooldownManager
from class_sync_service import join_managed_class, publish_class_from_manager
from schedule_engine import build_user_schedule_payload
from tests.test_b2c2b_sync import _MockInter, _sample_template
from timetable_parser import parse_ai_json_timetable
from timetable_service import apply_demo_profile, apply_template_to_user, elective_revision, save_electives
from ui_embeds import build_setup_dashboard_embed, build_timetable_embed
from ui_setup import ShareCodeRedeemModal, SetupDashboardView, build_user_backup_json


class ProfileStates(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)

    @patch.dict(os.environ, PRIVACY_POLICY_URL="", TERMS_OF_SERVICE_URL="")
    def test_setup_shows_policy_links_before_upload_and_after_setup(self):
        base = "https://github.com/cdopkr114/hk-cycle-timetable-bot/blob/main"
        for lang, privacy, terms in (("zh-Hant", "私隱政策", "使用條款"),
                                     ("zh-Hans", "隐私政策", "使用条款"),
                                     ("en", "Privacy policy", "Terms of service")):
            with self.subTest(lang=lang):
                initial = build_setup_dashboard_embed(None, None, lang_override=lang)
                apply_demo_profile(self.db, lang, language=lang)
                user = self.db.get_user(lang)
                configured = build_setup_dashboard_embed(user, self.db.get_school(user["school_key"]))
                for card in (initial, configured):
                    self.assertIn(f"[{privacy}]({base}/PRIVACY.md)", card.description)
                    self.assertIn(f"[{terms}]({base}/TERMS.md)", card.description)
                    self.assertLessEqual(len(card.description), 3500)

    def test_instance_policy_links_and_independent_fallback(self):
        with patch.dict(os.environ, PRIVACY_POLICY_URL="https://example.org/privacy(2027)",
                        TERMS_OF_SERVICE_URL="https://example.org/terms"):
            card = build_setup_dashboard_embed(None, None, lang_override="en")
            self.assertIn("[Privacy policy](https://example.org/privacy%282027%29)", card.description)
            self.assertIn("[Terms of service](https://example.org/terms)", card.description)
            os.environ["PRIVACY_POLICY_URL"] = "https://user@example.org/invalid"
            card = build_setup_dashboard_embed(None, None, lang_override="en")
            self.assertIn("/blob/main/PRIVACY.md)", card.description)
            self.assertNotIn("user@", card.description)
            self.assertIn("[Terms of service](https://example.org/terms)", card.description)

    async def test_demo_and_real_calendar(self):
        apply_demo_profile(self.db, "a")
        user, _ = apply_template_to_user(self.db, "a", _sample_template())
        self.assertIsNone(user["school_key"])
        payload, cfg = build_user_schedule_payload(self.db, "a")
        self.assertIn("Day 1", build_timetable_embed(payload, cfg).description)
        self.db.upsert_school(school_key="s", name="School", short_name="S", calendar_mode="offline", cycle_length=6)
        self.db.upsert_user("a", school_key="s")
        self.assertEqual(apply_template_to_user(self.db, "a", _sample_template())[0]["school_key"], "s")

    async def test_confirm_reimport_and_backup(self):
        tpl = _sample_template()
        user, _ = apply_template_to_user(self.db, "a", tpl, default_language="en")
        self.assertIn("Pending", build_setup_dashboard_embed(user, None).description)
        view = SetupDashboardView(self.db, "a")
        button = next(item for item in view.children if "🎯 Electives" in item.label)
        x = _MockInter("a")
        await button.callback(x)
        self.assertIn("electives", x.response.edits[-1]["content"])
        payload, cfg = build_user_schedule_payload(self.db, "a", mode="custom", custom="Day 1")
        self.assertIn("provisional", build_timetable_embed(payload, cfg).description)
        parsed = parse_ai_json_timetable(build_user_backup_json(user))
        self.assertTrue(parsed["template"]["electives_pending"])
        save_electives(self.db, "a", tpl, {"Elective 1": "PHY"}, elective_revision(user))
        user, _ = apply_template_to_user(self.db, "a", tpl)
        self.assertNotIn("electives_pending", user["raw_class_template"])
        self.assertEqual(user["electives_summary"], "PHY")
        cls = publish_class_from_manager(self.db, "a")["class"]
        join_managed_class(self.db, "b", cls["join_code"])
        self.assertTrue(self.db.get_user("b")["raw_class_template"]["electives_pending"])

    async def test_share_without_calendar(self):
        for lang in ("zh-Hant", "zh-Hans", "en"):
            self.db.upsert_user(lang, language=lang)
            self.assertTrue(any("🔗" in item.label and item.style.name == "success"
                                for item in SetupDashboardView(self.db, lang).children))
            code = self.db.create_share_code("mgr", "", {"template": _sample_template()})
            modal = ShareCodeRedeemModal(self.db, CooldownManager(), lang)
            modal.code_input._value = code
            x = _MockInter(lang)
            await modal.on_submit(x)
            self.assertIn("/setup", x.response.edits[-1]["content"])

    async def test_invalid_json_and_file_limits(self):
        from ui_setup import PasteAiJsonModal, UploadTimetablePdfModal
        for lang in ("zh-Hant", "zh-Hans", "en"):
            self.db.upsert_user(lang, language=lang)
            args = (self.db, CooldownManager(), lang)
            label = UploadTimetablePdfModal(*args).children[0]
            self.assertIn("512 KB", label.description)
            self.assertIn("2 MB", label.description)
            modal = PasteAiJsonModal(*args)
            modal.json_input._value = "{\n!" + "x" * 3900
            x = _MockInter(lang)
            await modal.on_submit(x)
            msg = str(x.response.sent)
            self.assertIn("4000", msg)
            self.assertNotIn("Expecting", msg)
            if lang == "en":
                self.assertIn("line 2, column 1", msg)
                self.assertNotIn("truncated", msg)
