import io
import json
import time
import unittest
from types import SimpleNamespace

import aiohttp
from PIL import Image
from pymongo.errors import DuplicateKeyError

from bot.anti_alt import link_kick_username, link_payout_id
from bot.config import BotConfig
from bot.health_server import HealthServer
from bot.image_utils import (
    compute_image_hashes,
    find_duplicate_proof,
    hamming_distance_hex,
    verify_ocr_requirements,
)
from bot.proof_verifier import detect_rapid_fire_burst, process_proof_submission
from bot.session_service import SessionService
from bot.telemetry_cache import TelemetryCache
from kick_tracker import KickChatTracker


class FakeCursor:
    def __init__(self, items):
        self._items = list(items)
        self._idx = 0

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._idx >= len(self._items):
            raise StopAsyncIteration
        item = self._items[self._idx]
        self._idx += 1
        return item


class FakeCollection:
    def __init__(self, unique_fields=()):
        self.docs = []
        self.unique_fields = unique_fields
        self.fail_next_bulk = False
        self._id_seq = 1

    def _matches(self, doc, filt):
        for k, v in filt.items():
            if isinstance(v, dict) and "$ne" in v:
                if doc.get(k) == v["$ne"]:
                    return False
            elif doc.get(k) != v:
                return False
        return True

    async def find_one(self, filt=None, sort=None):
        filt = filt or {}
        matches = [dict(d) for d in self.docs if self._matches(d, filt)]
        if not matches:
            return None
        if sort:
            key, direction = sort[0]
            matches.sort(key=lambda d: d.get(key) or 0, reverse=(direction < 0))
        return matches[0]

    def find(self, filt=None, projection=None):
        filt = filt or {}
        return FakeCursor([dict(d) for d in self.docs if self._matches(d, filt)])

    async def count_documents(self, filt=None):
        filt = filt or {}
        return sum(1 for d in self.docs if self._matches(d, filt))

    async def insert_one(self, doc):
        new_doc = dict(doc)
        if "_id" not in new_doc:
            new_doc["_id"] = f"id_{self._id_seq}"
            self._id_seq += 1
        for uf in self.unique_fields:
            if isinstance(uf, tuple):
                vals = tuple(new_doc.get(f) for f in uf)
                if all(v is not None for v in vals):
                    for existing in self.docs:
                        if tuple(existing.get(f) for f in uf) == vals:
                            raise DuplicateKeyError("Duplicate compound key")
            else:
                val = new_doc.get(uf)
                if val is not None and any(d.get(uf) == val for d in self.docs):
                    raise DuplicateKeyError(f"Duplicate key {uf}")
        self.docs.append(new_doc)
        return SimpleNamespace(inserted_id=new_doc["_id"])

    async def update_one(self, filt, update, upsert=False):
        target = None
        for d in self.docs:
            if self._matches(d, filt):
                target = d
                break
        if target is None and not upsert:
            return SimpleNamespace(matched_count=0)
        if target is None:
            target = dict(filt)
            target.update(update.get("$setOnInsert", {}))
            target["_id"] = f"id_{self._id_seq}"
            self._id_seq += 1
            self.docs.append(target)
        for k, v in update.get("$set", {}).items():
            target[k] = v
        for k, v in update.get("$addToSet", {}).items():
            arr = target.setdefault(k, [])
            if v not in arr:
                arr.append(v)
        return SimpleNamespace(matched_count=1)

    async def update_many(self, filt, update):
        for d in self.docs:
            if self._matches(d, filt):
                for k, v in update.get("$set", {}).items():
                    d[k] = v

    async def find_one_and_update(self, filt, update, upsert=False, return_document=None):
        await self.update_one(filt, update, upsert=upsert)
        return await self.find_one(filt)

    async def bulk_write(self, ops, ordered=False):
        if self.fail_next_bulk:
            self.fail_next_bulk = False
            raise RuntimeError("Simulated DB error")
        for op in ops:
            await self.update_one(op._filter, op._doc, upsert=op._upsert)


class FakeDB:
    def __init__(self):
        self.connected = True
        self.users = FakeCollection(
            unique_fields=("discordUserId", "kickUsernameLower", "payoutIdLower")
        )
        self.stream_sessions = FakeCollection(unique_fields=("sessionId",))
        self.kick_activity = FakeCollection(unique_fields=(("sessionId", "kickUsernameLower"),))
        self.screenshot_proofs = FakeCollection(unique_fields=("sha256",))
        self.payout_claims = FakeCollection(unique_fields=(("sessionId", "discordUserId"),))
        self.session_summaries = FakeCollection(unique_fields=("sessionId",))


def make_test_image(width=120, height=80, invert=False, fmt="PNG") -> bytes:
    img = Image.new("RGB", (width, height))
    px = img.load()
    for y in range(height):
        for x in range(width):
            val = 255 - int((x / width) * 255) if invert else int((x / width) * 255)
            px[x, y] = (val, int((y / height) * 200), 120)
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


class KickBotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cfg = BotConfig(
            discord_token="test",
            db_uri="mongodb://localhost:27017/test",
            kick_channel_slug="teststreamer",
            proof_channel_id=1001,
            payout_log_channel_id=1002,
            min_messages=100,
            min_spread_minutes=45,
            duplicate_dhash_threshold=6,
            burst_window_seconds=60,
            burst_max_messages=25,
        )

    async def test_kick_tracker_parses_frames_and_flushes_every_30s(self):
        db = FakeDB()
        tracker = KickChatTracker("TestStreamer")
        frame = json.dumps(
            {
                "channel": "chatrooms.1.v2",
                "data": {
                    "data": json.dumps({"sender": {"username": "KickViewer_1"}, "content": "hi"})
                },
            }
        )
        tracker._handle_raw_frame(frame)
        tracker.viewers["kickviewer_1"].first_seen_ts = time.time() - (50 * 60)
        tracker.viewers["kickviewer_1"].message_count = 105

        cache = TelemetryCache(db=db, flush_interval_seconds=30)
        await cache.record_discord_message("d_1", "user#1", "sess_1", timestamp_sec=1000.0)
        res = await cache.flush_dirty(active_session_id="sess_1", tracker=tracker)
        self.assertEqual(res["discord_flushed"], 1)
        self.assertEqual(res["kick_flushed"], 1)

        stored_kick = await db.kick_activity.find_one(
            {"sessionId": "sess_1", "kickUsernameLower": "kickviewer_1"}
        )
        self.assertIsNotNone(stored_kick)
        self.assertEqual(stored_kick["messageCount"], 105)
        self.assertGreaterEqual(stored_kick["activeSpanMinutes"], 49.0)

    async def test_resetstream_saves_summary_and_resets_tracker(self):
        db = FakeDB()
        tracker = KickChatTracker("teststreamer")
        cache = TelemetryCache(db=db)
        svc = SessionService(db=db)

        s1 = await svc.start_new_session("CODE1", "admin_1")
        v = tracker.get_stats("viewer_a")
        tracker.viewers["viewer_a"] = v
        v.first_seen_ts = time.time() - (50 * 60)
        v.last_seen_ts = time.time()
        v.message_count = 120

        res = await svc.reset_stream(
            new_code="CODE2",
            admin_id="admin_1",
            tracker=tracker,
            telemetry_cache=cache,
        )
        self.assertIsNotNone(res["previous_summary"])
        self.assertEqual(res["previous_summary"]["sessionId"], s1["sessionId"])
        self.assertEqual(res["previous_summary"]["totalKickViewers"], 1)
        self.assertEqual(res["previous_summary"]["eligibleKickViewers"], 1)
        self.assertEqual(len(tracker.viewers), 0)
        self.assertEqual(svc.get_active_session()["code"], "CODE2")

    async def test_anti_alt_flags_both_discord_ids_on_conflict(self):
        db = FakeDB()
        alerts = []

        async def alert_fn(payload):
            alerts.append(payload)

        r1 = await link_kick_username("111", "a#1", "HeroKick", db.users, alert_fn=alert_fn)
        self.assertTrue(r1["ok"])
        p1 = await link_payout_id("111", "a#1", "hero@upi", db.users, alert_fn=alert_fn)
        self.assertTrue(p1["ok"])

        r2 = await link_kick_username("222", "b#2", "herokick", db.users, alert_fn=alert_fn)
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["code"], "ALT_CONFLICT")
        u1 = await db.users.find_one({"discordUserId": "111"})
        u2 = await db.users.find_one({"discordUserId": "222"})
        self.assertTrue(u1["ineligible"])
        self.assertTrue(u2["ineligible"])
        self.assertEqual(len(alerts), 1)

    async def test_perceptual_dhash_and_ocr_verification(self):
        db = FakeDB()
        png_bytes = make_test_image(invert=False, fmt="PNG")
        jpg_bytes = make_test_image(invert=False, fmt="JPEG")
        diff_bytes = make_test_image(invert=True, fmt="PNG")

        sha_p, dhash_p = compute_image_hashes(png_bytes)
        sha_j, dhash_j = compute_image_hashes(jpg_bytes)
        _, dhash_d = compute_image_hashes(diff_bytes)

        self.assertNotEqual(sha_p, sha_j)
        self.assertLessEqual(hamming_distance_hex(dhash_p, dhash_j), 4)
        self.assertGreater(hamming_distance_hex(dhash_p, dhash_d), 10)

        await db.screenshot_proofs.insert_one(
            {
                "sha256": sha_p,
                "dhash": dhash_p,
                "discordUserId": "111",
                "sessionId": "sess_1",
            }
        )
        dup = await find_duplicate_proof(sha_j, dhash_j, db.screenshot_proofs, dhash_threshold=6)
        self.assertTrue(dup["duplicate"])
        self.assertEqual(dup["match_type"], "perceptual-dhash")

        ocr_ok = verify_ocr_requirements("HeroKick: !watchtime CODE99", "herokick", "CODE99")
        self.assertTrue(ocr_ok["passed"])

    async def test_proof_verifier_checks_kick_activity_and_auto_flags_bursts(self):
        db = FakeDB()
        tracker = KickChatTracker("teststreamer")
        cache = TelemetryCache(db=db)
        svc = SessionService(db=db)
        active = await svc.start_new_session("LIVE55", "mod")

        await link_kick_username("u_ok", "ok#1", "GoodViewer", db.users)
        await link_payout_id("u_ok", "ok#1", "good@upi", db.users)
        now = time.time()
        v_ok = tracker.get_stats("GoodViewer")
        tracker.viewers["goodviewer"] = v_ok
        v_ok.first_seen_ts = now - (50 * 60)
        v_ok.last_seen_ts = now
        v_ok.message_count = 110
        v_ok.recent_timestamps = [now - i * 30 for i in range(110)]

        fake_ocr = SimpleNamespace(
            extract_text=lambda _b: self._async_return("GoodViewer: !watchtime LIVE55")
        )
        logged = []
        flags = []
        fake_log = SimpleNamespace(
            log_eligible_payout=lambda **kw: self._async_append(logged, kw),
            alert_suspicious_activity=lambda **kw: self._async_append(flags, kw),
            alert_duplicate_screenshot=lambda **kw: self._async_append(flags, kw),
        )

        res_ok = await process_proof_submission(
            discord_user_id="u_ok",
            discord_tag="ok#1",
            message_id="m1",
            message_url="https://discord.com/1",
            image_bytes=make_test_image(),
            active_session=active,
            tracker=tracker,
            telemetry_cache=cache,
            ocr_service=fake_ocr,
            payout_log_service=fake_log,
            db=db,
            config=self.cfg,
        )
        self.assertTrue(res_ok["ok"])
        self.assertEqual(len(logged), 1)

        # Rapid-fire burst detection -> auto-flag & mark ineligible
        await link_kick_username("u_bot", "bot#1", "BurstSpammer", db.users)
        v_bot = tracker.get_stats("BurstSpammer")
        tracker.viewers["burstspammer"] = v_bot
        v_bot.first_seen_ts = now - (50 * 60)
        v_bot.last_seen_ts = now
        v_bot.message_count = 105
        v_bot.recent_timestamps = [now - i * 0.5 for i in range(30)]  # 30 msgs in 15s!

        fake_ocr_bot = SimpleNamespace(
            extract_text=lambda _b: self._async_return("BurstSpammer: !watchtime LIVE55")
        )
        res_bot = await process_proof_submission(
            discord_user_id="u_bot",
            discord_tag="bot#1",
            message_id="m2",
            message_url="https://discord.com/2",
            image_bytes=make_test_image(invert=True),
            active_session=active,
            tracker=tracker,
            telemetry_cache=cache,
            ocr_service=fake_ocr_bot,
            payout_log_service=fake_log,
            db=db,
            config=self.cfg,
        )
        self.assertFalse(res_bot["ok"])
        self.assertTrue(any("rapid-fire" in r.lower() for r in res_bot["reasons"]))
        bot_doc = await db.users.find_one({"discordUserId": "u_bot"})
        self.assertTrue(bot_doc["ineligible"])
        self.assertEqual(flags[-1]["flag_type"], "Rapid-Fire Burst")

        burst_check = detect_rapid_fire_burst([now - i * 1.0 for i in range(26)], 60, 25)
        self.assertTrue(burst_check["is_burst"])

    async def test_health_server_port_8080(self):
        db = FakeDB()
        tracker = KickChatTracker("teststreamer")
        cache = TelemetryCache(db=db)
        svc = SessionService(db=db)
        srv = HealthServer(
            port=8080,
            db=db,
            telemetry_cache=cache,
            session_service=svc,
            tracker=tracker,
            is_discord_ready=lambda: True,
        )
        bound = await srv.start()
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(f"http://127.0.0.1:{bound}/health") as resp:
                    self.assertEqual(resp.status, 200)
                    data = await resp.json()
                    self.assertEqual(data["status"], "ok")
                    self.assertEqual(data["kickChannelSlug"], "teststreamer")
        finally:
            await srv.stop()

    async def _async_return(self, val):
        return val

    async def _async_append(self, target, val):
        target.append(val)


if __name__ == "__main__":
    unittest.main()
