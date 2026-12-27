"""Mobile copy and paste across two independent Discord accounts."""

import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import discord

from db import CooldownManager, TimetableDB
from tests.test_b2c2b_sync import _MockInter, _sample_template
from ui_setup import MoreMenuView, ShareCodeRedeemModal, apply_template_to_user


class ShareInvitationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        apply_template_to_user(self.db, "sender", _sample_template())
        self.db.upsert_user("sender", day_tips={"1": "PrivateReminder"})
        env = patch.dict(os.environ, {"BOT_APPLICATION_ID": "", "BOT_SHARE_URL": ""})
        env.start()
        self.addCleanup(env.stop)

    async def _share(self, lang="zh-Hant", *, app_id=123456, context="guild"):
        self.db.update_user_language("sender", lang)
        inter = _MockInter("sender")
        inter.context = SimpleNamespace(name=context)
        inter.client = SimpleNamespace(application_id=app_id)
        await MoreMenuView(self.db, CooldownManager(), "sender")._on_create_share(inter)
        self.assertEqual(len(inter.response.sent), 1)
        return inter.response.sent[0]

    async def test_copy_text_alone_installs_and_redeems_across_languages(self):
        for lang, entry, more in (("zh-Hant", "輸分享碼", "分享更多"),
                                  ("zh-Hans", "输分享码", "分享更多"),
                                  ("en", "Share Code", "More")):
            with self.subTest(lang=lang):
                reply = await self._share(lang)
                self.assertTrue(reply["ephemeral"])
                self.assertIsNone(reply.get("view"))
                text = reply["content"]
                self.assertIn("https://discord.com/oauth2/authorize?client_id=123456"
                              "&integration_type=1&scope=applications.commands", text.splitlines())
                self.assertNotIn("integration_type=0", text)
                self.assertIn("/setup", text)
                self.assertIn(entry, text)
                self.assertIn(more, text)
                self.assertRegex(text.splitlines()[-1], r"^HK-[A-Z0-9]{6}$")
                self.assertEqual(text.count("HK-"), 1)
                for private in ("PrivateReminder", "sender", "R301", "CHEM"):
                    self.assertNotIn(private, text)

                # Only the plain text survives a mobile forward. The recipient
                # may use a different UI language and paste with CRLF endings.
                uid = f"recipient-{lang}"
                modal = ShareCodeRedeemModal(self.db, CooldownManager(), uid, lang_override="en")
                self.assertEqual(modal.code_input.style, discord.TextStyle.paragraph)
                self.assertLessEqual(len(text), modal.code_input.max_length)
                modal.code_input._value = text.replace("\n", "\r\n")
                await modal.on_submit(_MockInter(uid))
                user = self.db.get_user(uid)
                self.assertEqual(user["class_name"], "4A")
                self.assertNotIn("PrivateReminder", str(user))

    async def test_dm_group_and_missing_link(self):
        with patch.dict(os.environ, {"BOT_SHARE_URL": "https://example.org/get-app"}):
            dm = await self._share(app_id=None, context="bot_dm")
        self.assertFalse(dm["ephemeral"])
        self.assertIn("https://example.org/get-app", dm["content"].splitlines())
        group = await self._share(context="private_channel")
        self.assertTrue(group["ephemeral"])
        fallback = await self._share(app_id=None)
        self.assertRegex(fallback["content"], r"^HK-[A-Z0-9]{6}$")
        self.assertIn("/setup", fallback["embed"].description)
        self.assertIsNone(fallback.get("view"))

    async def test_mixed_codes_and_unrelated_text_do_not_import(self):
        text = (await self._share())["content"]
        code = text.splitlines()[-1]
        for bad in (text + "\nHK-ABC234", "CLS-ABC234\n" + text,
                    "Unrelated message\n" + code, code + " CLS-ABC234",
                    "📅 HKTT\nhttps://example.org/" + code):
            with self.subTest(value=bad):
                modal = ShareCodeRedeemModal(self.db, CooldownManager(), "other", lang_override="en")
                modal.code_input._value = bad
                inter = _MockInter("other", guild=object())
                await modal.on_submit(inter)
                self.assertIsNone(self.db.get_user("other"))
                self.assertTrue(inter.response.sent[0]["ephemeral"])
                self.assertIn("single code", inter.response.sent[0]["content"])
