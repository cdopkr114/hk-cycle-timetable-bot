"""Independent HKTT databases connected only through loopback node HTTP requests."""
from __future__ import annotations

import asyncio
import http.client
import json
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestServer

from bot import TimetableBotClient
from class_sync_service import publish_class_calibration, publish_class_from_manager
from db import CooldownManager, TimetableDB, _MIGRATIONS
from network_node import Node, create_app
from network_packs import fingerprint, make_pack, validate_pack
from network_protocol import (
    PUBLICATION_TTL, Config, NetworkError, Unavailable, Withdrawn,
    configured, new_code, origin, parse_invite,
)
from network_publish import invitations, publish, revoke
from network_service import accept, lookup, maintenance, refresh_subscription
from profile_guard import StaleProfileError, timetable_revision
from schedule_engine import build_user_schedule_payload
from tests.test_b2c2b_sync import _MockInter
from timetable_service import apply_demo_profile
from ui_class_admin import ClassAdminDashboardView, JoinClassCodeModal
from ui_setup import CalendarSearchModal, SetupDashboardView, ShareCodeRedeemModal

HUB = "https://hub.example.org"
SOURCE = "https://school.example.org"
MANAGER = "fictional-manager"
PEER = Config("federation", peers=frozenset({SOURCE}))
READER = Config("hub", hub=HUB, peers=PEER.peers)



class NetworkProtocolTests(unittest.TestCase):
    def test_existing_database_migration_is_local_only(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "timetable.db"
            with patch("db._MIGRATIONS", _MIGRATIONS[:2]):
                db = TimetableDB(path)
                try:
                    apply_demo_profile(db, MANAGER)
                    cls = publish_class_from_manager(db, MANAGER)["class"]
                    code = db.create_share_code(MANAGER, cls["school_key"], cls["template"])
                finally:
                    db.close()
            db = TimetableDB(path)
            try:
                self.assertTrue(db.redeem_share_code(code))
                self.assertEqual(db.get_managed_class_by_join_code(cls["join_code"])["class_name"], "4A")
                self.assertFalse(invitations(db, MANAGER))
                with patch("network_protocol.post_network_json") as transport:
                    self.assertEqual(maintenance(db, READER), 0)
                    transport.assert_not_called()
            finally:
                db.close()

    def test_strict_code_formats_and_local_default(self):
        for kind in ("HK", "CAL", "CLS"):
            code = new_code(kind)
            self.assertEqual(parse_invite(code.lower()), (code, ""))
            self.assertEqual(parse_invite(f"{SOURCE}/join/{code}"), (code, SOURCE))
            self.assertEqual(parse_invite(f"📅 HKTT NETWORK\r\n{code}@school.example.org"), (code, SOURCE))
            for invalid in (kind + "-ABCD23", code + "\n" + code, "prefix " + code, code + "@fake/path"):
                self.assertIsNone(parse_invite(invalid))
        for bad in ("http://example.org", "https://127.0.0.1", "https://localhost",
                    "https://school.example.org:8443", "https://example.org/a", "https://example.org#x"):
            with self.assertRaises(ValueError):
                origin(bad)
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(configured(), Config())
            os.environ.update(HKTT_NETWORK_MODE="hybrid", HKTT_HUB_URL=HUB, HKTT_PUBLIC_URL=SOURCE,
                              HKTT_PEERS="https://peer.example.org")
            self.assertFalse(configured().mirror)
            self.assertFalse(configured().can_publish)
            os.environ["HKTT_ALLOW_MIRROR"] = "true"
            self.assertTrue(configured().mirror)
            os.environ["HKTT_PUBLIC_URL"] = "https://127.0.0.1"
            self.assertEqual(configured(), Config())

    def test_publisher_does_not_send_discord_credentials(self):
        secret = secrets.token_hex(32)
        with patch.dict(os.environ, {"DISCORD_BOT_TOKEN": secret}):
            cfg = Config("hub", hub=HUB, hub_token=secret)
            self.assertFalse(cfg.can_publish)
            with self.assertRaises(NetworkError):
                cfg.writer(HUB)
            self.assertNotIn(secret, repr(cfg))

    def test_node_ownership_leases_and_readers(self):
        token = secrets.token_hex(32)
        node = Node(SOURCE, token, ":memory:")
        self.addCleanup(node.close)
        code, owner, reader = new_code("CLS"), secrets.token_hex(32), secrets.token_hex(32)
        message = dict(v=1, code=code, op="put", revision=1, source=SOURCE, mirror="", reader=reader,
                       owner=owner, data=dict(school={}, template={}, class_calibration=None, schema_version="test"))
        with self.assertRaises(NetworkError):
            node.handle(message)
        node.handle(message, token)
        with self.assertRaises(NetworkError):
            node.handle(dict(message, op="revoke", owner=secrets.token_hex(32)), token)
        with self.assertRaises(NetworkError):
            node.handle(dict(message, op="sync", reader=secrets.token_hex(32)))
        self.assertTrue(node.handle(dict(message, op="sync"))["unchanged"])
        with self.assertRaises(NetworkError):
            node.handle(dict(message, data=dict(message["data"], template={"x": "y"})), token)
        with patch("network_node.time.time", return_value=2**34):
            self.assertEqual(node.handle(dict(message, op="lookup"))["status"], "missing")
        node.handle(message, token)
        node.handle(dict(message, op="revoke"), token)
        self.assertEqual(node.handle(dict(message, op="lookup"))["status"], "revoked")
        with self.assertRaises(NetworkError):
            node.handle(message, token)
        row = node.db.execute("SELECT reader,payload FROM shares").fetchone()
        self.assertEqual(tuple(row), ("", None))

    def test_school_calendar_is_a_snapshot_without_urls_or_private_fields(self):
        db = TimetableDB(":memory:")
        self.addCleanup(db.close)
        apply_demo_profile(db, MANAGER)
        db.upsert_school(school_key="school", name="School", short_name="S", calendar_mode="ics",
                         cycle_length=6, cycle_ics_url="https://example.org/secret.ics",
                         offline_config={"personal": "hidden"})
        db.update_school_cache("school", cycle_days={"2026-09-01": 1},
                               event_ranges=[{"start": "2026-09-02", "summary": "Holiday", "url": "private"}],
                               synced_at_ts=1, synced_at_local="test", last_error="")
        db.upsert_user(MANAGER, school_key="school", day_tips={"1": "PrivateReminder"})
        cls = publish_class_from_manager(db, MANAGER)["class"]
        publish_class_calibration(db, MANAGER, cls["class_id"],
                                  {"cycle_length": 6, "suspended_dates": ["2026-09-03"], "note": "hide-note"})
        for kind in ("HK", "CAL", "CLS"):
            data, _ = make_pack(db, MANAGER, kind)
            parsed = validate_pack(kind, data)
            self.assertEqual(parsed.school["calendar_mode"], "snapshot")
            self.assertEqual(parsed.school["snapshot_cache"]["cycle_days"], {"2026-09-01": 1})
            for bad in ("PrivateReminder", MANAGER, "secret.ics", "hidden", "private", "hide-note",
                        "selected_electives", "import_nonce", "discord_user_id"):
                self.assertNotIn(bad, json.dumps(data))
            data["school"]["events_ics_url"] = "https://example.org/feed"
            with self.assertRaises(NetworkError):
                validate_pack(kind, data)


class NetworkIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sender = TimetableDB(":memory:")
        self.recipient = TimetableDB(":memory:")
        self.third = TimetableDB(":memory:")
        for db in (self.sender, self.recipient, self.third):
            self.addCleanup(db.close)
        apply_demo_profile(self.sender, MANAGER, language="en")
        self.cls = publish_class_from_manager(self.sender, MANAGER)["class"]
        self.publisher = Config("hybrid", hub=HUB, public=SOURCE, mirror=True,
                                hub_token=secrets.token_hex(32), publish_token=secrets.token_hex(32))
        self.ports, self.nodes = {}, {}
        self.down = set()
        self.attempts = []
        for url in (HUB, SOURCE):
            node = Node(url, self.publisher.writer(url), ":memory:")
            server = TestServer(create_app(node), host="127.0.0.1")
            await server.start_server()
            self.addAsyncCleanup(server.close)
            self.ports[url], self.nodes[url] = server.port, node

        def connect(host, port, timeout, deadline):
            self.assertEqual(port, 443)
            url = "https://" + host
            self.attempts.append(url)
            if url in self.down:
                raise ConnectionError
            # Only replace the TLS socket. The real POST, JSON framing, request
            # handler, publisher credentials and SQLite writes all run normally.
            return http.client.HTTPConnection("127.0.0.1", self.ports[url], timeout=timeout)

        self.enterContext(patch("ssrf_guard._PinnedHTTPSConnection", side_effect=connect))
        self.enterContext(patch.dict(os.environ, {"HKTT_NETWORK_MODE": "local"}))

    async def share(self, kind, *, mirror=False, cfg=None):
        data, _ = make_pack(self.sender, MANAGER, kind)
        return await asyncio.to_thread(publish, self.sender, cfg or self.publisher, MANAGER,
                                       kind, fingerprint(data), mirror=mirror)

    async def join(self, db, cfg, uid, text):
        offer = await asyncio.to_thread(lookup, cfg, text)
        await asyncio.to_thread(accept, db, cfg, uid, timetable_revision(db.get_user(uid)), offer, "en")
        return db.get_user(uid)

    async def refresh(self, db, cfg, expected=0):
        self.assertEqual(await asyncio.to_thread(maintenance, db, cfg), expected)

    def update_class(self, name):
        self.sender.upsert_user(MANAGER, class_name=name)
        publish_class_from_manager(self.sender, MANAGER, class_id=self.cls["class_id"])

    def assert_same_schedule(self, day):
        def display(db, uid):
            result, _ = build_user_schedule_payload(db, uid, mode="custom", custom=day)
            info = result["info"]
            return {k: info[k] for k in ("cycle_day", "cycle_label", "lessons", "events", "is_holiday",
                                          "is_exam", "is_compressed", "calibration_applied")}

        self.assertEqual(display(self.recipient, "student"), display(self.sender, MANAGER), day)

    async def test_daily_results_typhoon_calibration_and_former_members(self):
        inv = await self.share("CLS")
        await self.join(self.recipient, READER, "student", inv.text)
        former = await self.join(self.recipient, READER, "former", inv.text)
        self.recipient.leave_managed_class("former")
        for day in ("01", "02", "03", "04", "07", "08"):
            self.assert_same_schedule("2026-09-" + day)
        school = self.sender.get_school(self.cls["school_key"])
        off = dict(school["offline_config"], compressed=[{"start": "2026-09-04", "end": "2026-09-04"}])
        self.sender.upsert_school(school_key=school["school_key"], name=school["name"],
                                  calendar_mode="offline", cycle_length=6, offline_config=off)
        publish_class_calibration(self.sender, MANAGER, self.cls["class_id"],
                                  {"cycle_length": 6, "suspended_dates": ["2026-09-02"],
                                   "anchor_date": "2026-09-03", "anchor_day": 2})
        await self.refresh(self.sender, self.publisher)
        await self.refresh(self.recipient, READER)
        for day in ("02", "03", "04", "07"):
            self.assert_same_schedule("2026-09-" + day)
        student = self.recipient.get_user("student")
        self.assertNotEqual(student["school_key"], former["school_key"])
        self.assertEqual(self.recipient.get_user("former")["school_key"], former["school_key"])
        self.assertEqual(self.recipient.get_school(former["school_key"])["offline_config"]["compressed"], [])

    async def test_calendar_modes_keep_the_same_classes_and_events(self):
        for mode, length, anchors, days in (
            ("weekly", 5, {}, {}),
            ("odd_even", 10, {"anchor_date": "2026-09-01", "anchor_week": "A"}, {}),
            ("hybrid", 6, {"anchor_date": "2026-09-01", "anchor_day": 1}, {"2026-09-02": 4}),
            ("ics", 6, {}, {"2026-09-01": 1, "2026-09-02": 2, "2026-09-05": 3}),
        ):
            with self.subTest(mode=mode):
                self.sender.upsert_school(school_key=mode, name="Test", calendar_mode=mode,
                    cycle_length=length, offline_config={"cycle_length": length, **anchors})
                self.sender.update_school_cache(mode, cycle_days=days, synced_at_ts=1, synced_at_local="test",
                    event_ranges=[{"start": "2026-09-03", "end": "2026-09-03",
                                   "summary": "S4 Exam", "tags": ["exam"]}])
                self.sender.upsert_user(MANAGER, school_key=mode)
                inv = await self.share("HK")
                await self.join(self.recipient, READER, "student", inv.code)
                for day in ("01", "02", "03", "05", "08"):
                    self.assert_same_schedule("2026-09-" + day)
                await asyncio.to_thread(revoke, self.sender, self.publisher, MANAGER, inv.code)

    async def test_same_bot_uses_existing_class_and_background_worker_runs_once(self):
        inv = await self.share("CLS")
        local = await self.join(self.sender, self.publisher, "local", inv.text)
        self.assertEqual(local["managed_class_id"], self.cls["class_id"])
        await self.join(self.recipient, READER, "student", inv.text)
        self.update_class("4F")
        await self.refresh(self.sender, self.publisher)
        client = TimetableBotClient(db=self.recipient, cooldowns=CooldownManager())
        self.addAsyncCleanup(client.close)
        client.tree.sync = AsyncMock()
        client.wait_until_ready = AsyncMock()
        blocker = asyncio.Event()
        client.periodic_ics_refresh_loop = blocker.wait
        client.nightly_dm_push_loop = blocker.wait
        with patch("bot.configured", return_value=READER):
            await client.setup_hook()
            worker = client._network_task
            await client.on_resumed()
            self.assertIs(client._network_task, worker)
            for _ in range(150):
                if self.recipient.get_user("student")["class_name"] == "4F":
                    break
                await asyncio.sleep(.02)
            self.assertEqual(self.recipient.get_user("student")["class_name"], "4F")
            await client.close()
            self.assertTrue(worker.done())

    async def test_hub_snapshots_across_three_instances(self):
        cfg = Config("hub", hub=HUB, hub_token=self.publisher.hub_token)
        tt = await self.share("HK", cfg=cfg)
        cal = await self.share("CAL", cfg=cfg)
        student = await self.join(self.recipient, READER, "student", tt.code)
        self.assertEqual(student["class_name"], "4A")
        self.assertFalse(student["managed_class_id"])
        self.assertEqual(student["language"], "en")
        self.assertEqual((await self.join(self.third, READER, "student", cal.text))["cycle_days"], {})
        self.assertIsNotNone(self.third.get_user("student")["school_key"])
        self.update_class("4B")
        await self.refresh(self.sender, cfg)
        await self.refresh(self.recipient, READER)
        self.assertEqual(self.recipient.get_user("student")["class_name"], "4A")
        self.assertNotIn(SOURCE, self.attempts)
        with patch("network_node.time.time", return_value=tt.expires + PUBLICATION_TTL):
            with self.assertRaises(NetworkError):
                await asyncio.to_thread(lookup, READER, tt.code)

    async def test_federation_without_hub_and_student_departure(self):
        cfg = Config("federation", public=SOURCE, publish_token=self.publisher.publish_token)
        inv = await self.share("CLS", cfg=cfg)
        with self.assertRaises(NetworkError):
            await asyncio.to_thread(lookup, PEER, inv.code)
        a = await self.join(self.recipient, PEER, "a", inv.text)
        b = await self.join(self.recipient, PEER, "b", inv.text)
        cid = a["managed_class_id"]
        self.assertEqual(cid, b["managed_class_id"])
        self.assertIsNone(self.recipient.get_managed_class_by_join_code(cid))
        self.assertEqual(self.recipient.count_managed_class_members(cid), 2)
        self.recipient.upsert_user("a", day_tips={"1": "private"})
        self.recipient.leave_managed_class("b")
        self.sender.upsert_user(MANAGER, class_name="Draft")
        await self.refresh(self.sender, cfg)
        await self.refresh(self.recipient, PEER)
        self.assertEqual(self.recipient.get_user("a")["class_name"], "4A")
        self.update_class("4E")
        await self.refresh(self.sender, cfg)
        before = len(self.attempts)
        await self.refresh(self.recipient, PEER)
        self.assertEqual(len(self.attempts) - before, 1)
        self.assertEqual(self.recipient.get_user("a")["class_name"], "4E")
        self.assertEqual(self.recipient.get_user("a")["day_tips"]["1"], "private")
        self.assertEqual(self.recipient.get_user("b")["class_name"], "4A")
        self.assertNotIn(HUB, self.attempts)
        self.recipient.delete_user_data("a")
        await self.refresh(self.recipient, PEER)
        self.assertIsNone(self.recipient.get_managed_class(cid))
        self.assertIsNone(self.recipient.get_user("a"))

    async def test_hybrid_directory_only_one_trusted_hop(self):
        inv = await self.share("CLS")
        row = self.nodes[HUB].db.execute("SELECT payload,reader FROM shares").fetchone()
        self.assertEqual(tuple(row), (None, ""))
        self.attempts.clear()
        with self.assertRaises(NetworkError):
            await asyncio.to_thread(lookup, Config("hub", hub=HUB), inv.code)
        self.assertEqual(self.attempts, [HUB])
        await self.join(self.recipient, READER, "a", inv.code)
        self.assertEqual(self.attempts[1:], [HUB, SOURCE, SOURCE])
        self.down.add(HUB)
        await self.join(self.third, PEER, "a", inv.text)
        self.assertEqual(self.third.get_user("a")["class_name"], "4A")
        self.down.clear()
        self.down.add(SOURCE)
        await self.refresh(self.recipient, READER, 1)
        self.assertEqual(self.attempts[-1], SOURCE)
        self.assertEqual(self.recipient.get_user("a")["class_name"], "4A")

    async def test_hybrid_hub_outage_at_publication_recovers_without_reissuing(self):
        self.down.add(HUB)
        inv = await self.share("HK")
        self.assertFalse(inv.registered)
        await self.join(self.third, PEER, "b", inv.text)
        self.down.clear()
        await self.refresh(self.sender, self.publisher)
        self.assertTrue(invitations(self.sender, MANAGER)["HK"].registered)
        await self.join(self.recipient, READER, "a", inv.code)
        self.assertEqual(self.recipient.get_user("a")["class_name"], "4A")

    async def test_mirror_only_for_existing_readers_and_never_rollback(self):
        inv = await self.share("CLS", mirror=True)
        a = await self.join(self.recipient, READER, "a", inv.code)
        cid = a["managed_class_id"]
        self.update_class("4B")
        await self.refresh(self.sender, self.publisher)
        self.down.add(SOURCE)
        with self.assertRaises(Unavailable):
            await self.join(self.third, READER, "new", inv.code)
        status = await asyncio.to_thread(refresh_subscription, self.recipient, READER, cid)
        self.assertEqual(status, "mirror")
        self.assertEqual(self.recipient.get_user("a")["class_name"], "4B")
        self.assertIsNone(self.third.get_user("new"))
        self.down.clear()
        self.down.add(HUB)
        self.update_class("4C")
        await self.refresh(self.sender, self.publisher, 1)
        await self.refresh(self.recipient, READER)
        self.down.clear()
        self.down.add(SOURCE)
        await self.refresh(self.recipient, READER, 1)
        self.assertEqual(self.recipient.get_user("a")["class_name"], "4C")

    async def test_class_rep_can_update_existing_subscribers_during_origin_outage(self):
        inv = await self.share("CLS", mirror=True)
        await self.join(self.recipient, READER, "student", inv.text)
        self.down.add(SOURCE)
        self.update_class("4G")
        await self.refresh(self.sender, self.publisher, 1)
        await self.refresh(self.recipient, READER)
        self.assertEqual(self.recipient.get_user("student")["class_name"], "4G")
        with self.assertRaises(Unavailable):
            await self.join(self.third, READER, "student", inv.code)
        self.down.clear()
        await self.refresh(self.sender, self.publisher)
        direct = await self.join(self.third, PEER, "student", inv.text)
        self.assertEqual(direct["class_name"], "4G")

    async def test_withdrawal_retry_and_disband_preserve_local_lessons(self):
        inv = await self.share("CLS", mirror=True)
        await self.join(self.recipient, READER, "a", inv.text)
        self.down.add(SOURCE)
        self.assertFalse(await asyncio.to_thread(revoke, self.sender, self.publisher, MANAGER, inv.code))
        self.assertFalse(invitations(self.sender, MANAGER))
        self.down.clear()
        await self.refresh(self.sender, self.publisher)
        with self.assertRaises(Withdrawn):
            await asyncio.to_thread(lookup, READER, inv.text)
        await self.refresh(self.recipient, READER)
        self.assertFalse(self.recipient.get_user("a")["managed_class_id"])
        self.assertEqual(self.recipient.get_user("a")["class_name"], "4A")
        again = await self.share("CLS")
        self.sender.disband_managed_class(self.cls["class_id"], MANAGER)
        await self.refresh(self.sender, self.publisher)
        with self.assertRaises(Withdrawn):
            await asyncio.to_thread(lookup, READER, again.code)

    async def test_profile_deletion_and_code_rotation_queue_withdrawal(self):
        inv = await self.share("CLS")
        self.sender.rotate_managed_class_join_code(self.cls["class_id"], MANAGER)
        await self.refresh(self.sender, self.publisher)
        with self.assertRaises(Withdrawn):
            await asyncio.to_thread(lookup, PEER, inv.text)
        await self.share("HK")
        await self.share("CAL")
        self.sender.delete_user_data(MANAGER)
        with self.sender.transaction() as cur:
            queued = cur.execute("SELECT uid,reader,class_id,cancelled FROM network_exports").fetchall()
        self.assertEqual([tuple(r) for r in queued], [("", "", None, 1)] * 2)
        await self.refresh(self.sender, self.publisher)
        for node in self.nodes.values():
            self.assertEqual(node.db.execute("SELECT count(*) FROM shares WHERE revoked=0").fetchone()[0], 0)

    async def test_stale_preview_and_manager_conflict(self):
        inv = await self.share("CLS")
        preview = await asyncio.to_thread(lookup, READER, inv.text)
        rev = timetable_revision(None)
        apply_demo_profile(self.recipient, "a")
        with self.assertRaises(StaleProfileError):
            await asyncio.to_thread(accept, self.recipient, READER, "a", rev, preview, "en")
        publish_class_from_manager(self.recipient, "a")
        with self.assertRaises(NetworkError):
            await self.join(self.recipient, READER, "a", inv.text)
        self.update_class("4C")
        await self.refresh(self.sender, self.publisher)
        with self.assertRaises(NetworkError):
            await asyncio.to_thread(accept, self.third, READER, "b", rev, preview, "en")
        self.assertIsNone(self.third.get_user("b"))
        await asyncio.to_thread(revoke, self.sender, self.publisher, MANAGER, inv.code)
        with self.assertRaises(Withdrawn):
            await asyncio.to_thread(accept, self.third, READER, "b", rev, preview, "en")

    async def test_local_and_untrusted_codes_do_not_connect(self):
        for value in ("HK-ABC234", "CAL-ABC234", "CLS-ABC234", "HK-ABC234@school.example.org"):
            with self.assertRaises(NetworkError):
                await asyncio.to_thread(lookup, READER, value)
        with self.assertRaises(NetworkError):
            await asyncio.to_thread(lookup, READER, new_code("HK") + "@foreign.example.org")
        modal = ShareCodeRedeemModal(self.recipient, CooldownManager(), "a")
        modal.code_input._value = new_code("HK")
        click = _MockInter("a")
        await modal.on_submit(click)
        self.assertTrue(click.response.sent[0]["ephemeral"])
        await self.refresh(self.sender, Config())
        self.assertEqual(self.attempts, [])

    async def test_real_discord_views_with_loopback_network(self):
        with patch.dict(os.environ, dict(HKTT_NETWORK_MODE="hybrid", HKTT_PUBLIC_URL=SOURCE,
                HKTT_HUB_URL=HUB, HKTT_HUB_TOKEN=self.publisher.hub_token,
                HKTT_PUBLISH_TOKEN=self.publisher.publish_token, HKTT_ALLOW_MIRROR="true")):
            dashboard = SetupDashboardView(self.sender, MANAGER)
            click = _MockInter(MANAGER)
            await next(b for b in dashboard.children if "Network" in b.label).callback(click)
            menu = click.response.sent[0]["view"]
            self.assertTrue(click.response.sent[0]["ephemeral"])
            preview = _MockInter(MANAGER)
            await next(b for b in menu.children if b.label == "Share class").callback(preview)
            item = preview.response.edits[0]
            self.assertEqual(self.attempts, [])
            self.assertNotIn(MANAGER, item["attachments"][0].fp.read().decode())
            publish_click = _MockInter(MANAGER)
            await item["view"].confirm.callback(publish_click)
            text = publish_click.response.edits[0]["content"]
            self.assertEqual(parse_invite(text)[1], SOURCE)
        cal = await self.share("CAL")
        with patch.dict(os.environ, {"HKTT_NETWORK_MODE": "hub", "HKTT_HUB_URL": HUB, "HKTT_PEERS": SOURCE}):
            for lang, modal_type in (("en", JoinClassCodeModal), ("zh-Hans", ShareCodeRedeemModal),
                                     ("zh-Hant", CalendarSearchModal)):
                kwargs = {} if modal_type == CalendarSearchModal else {"lang_override": lang}
                modal = modal_type(self.recipient, CooldownManager(), lang, **kwargs)
                if modal_type == CalendarSearchModal:
                    modal.query_input._value = cal.text
                else:
                    modal.code_input._value = text
                view_click = _MockInter(lang)
                await modal.on_submit(view_click)
                self.assertIsNone(self.recipient.get_user(lang))
                confirmation = view_click.response.edits[0]
                self.assertIn(SOURCE, confirmation["content"])
                self.assertIn({"en": "Join and replace", "zh-Hans": "加入班别", "zh-Hant": "一次替換校曆"}[lang],
                              confirmation["content"])
                await confirmation["view"].confirm.callback(_MockInter("other"))
                self.assertIsNone(self.recipient.get_user(lang))
                await confirmation["view"].confirm.callback(_MockInter(lang))
                self.assertIsNotNone(self.recipient.get_user(lang)["school_key"])
            self.update_class("4C")
            await self.refresh(self.sender, self.publisher)
            dashboard = ClassAdminDashboardView(self.recipient, CooldownManager(), "en")
            await dashboard._on_member_sync(_MockInter("en"))
            self.assertEqual(self.recipient.get_user("en")["class_name"], "4C")
