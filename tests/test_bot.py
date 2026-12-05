import contextlib
import io
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import aiohttp
import asyncpg
from PIL import Image
from pymongo import UpdateOne
from pymongo.errors import DuplicateKeyError

from bot.anti_alt import (
    format_payways_summary,
    link_kick_username,
    normalize_c_wallet,
    normalize_usdt_polygon,
    remove_payway,
    save_payway,
)
from bot.config import BotConfig, load_config
from bot.db import PostgresDatabase, create_database
from bot.health_server import HealthServer
from bot.image_utils import (
    compute_image_hashes,
    hamming_distance_hex,
)
from bot.proof_verifier import (
    build_verification_summary_embed,
    detect_rapid_fire_burst,
    verify_ticket_screenshot,
)
from bot.session_service import SessionService
from bot.telemetry_cache import TelemetryCache
from kick_tracker import KickChatTracker
from main import build_help_embed, is_ticket_channel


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
        self._id_seq = 1

    def _get_nested(self, doc, dotted_key):
        cur = doc
        for part in dotted_key.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return None
            cur = cur[part]
        return cur

    def _set_nested(self, doc, dotted_key, value):
        parts = dotted_key.split(".")
        cur = doc
        for part in parts[:-1]:
            if part not in cur or not isinstance(cur[part], dict):
                cur[part] = {}
            cur = cur[part]
        cur[parts[-1]] = value

    def _unset_nested(self, doc, dotted_key):
        parts = dotted_key.split(".")
        cur = doc
        for part in parts[:-1]:
            if not isinstance(cur, dict) or part not in cur:
                return
            cur = cur[part]
        cur.pop(parts[-1], None)

    def _matches(self, doc, filt):
        for k, v in filt.items():
            if isinstance(v, dict) and "$ne" in v:
                if self._get_nested(doc, k) == v["$ne"]:
                    return False
            elif isinstance(v, dict) and "$type" in v:
                val = self._get_nested(doc, k)
                if v["$type"] == "string" and not isinstance(val, str):
                    return False
            elif self._get_nested(doc, k) != v:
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
            self._set_nested(target, k, v)
        for k in update.get("$unset", {}).keys():
            self._unset_nested(target, k)
        for k, v in update.get("$addToSet", {}).items():
            arr = target.setdefault(k, [])
            if v not in arr:
                arr.append(v)
        return SimpleNamespace(matched_count=1)

    async def update_many(self, filt, update):
        for d in self.docs:
            if self._matches(d, filt):
                for k, v in update.get("$set", {}).items():
                    self._set_nested(d, k, v)

    async def find_one_and_update(self, filt, update, upsert=False, return_document=None):
        await self.update_one(filt, update, upsert=upsert)
        return await self.find_one(filt)

    async def bulk_write(self, ops, ordered=False):
        for op in ops:
            await self.update_one(op._filter, op._doc, upsert=op._upsert)


class FakeDB:
    def __init__(self):
        self.connected = True
        self.users = FakeCollection(
            unique_fields=("discordUserId", "kickUsernameLower", "usdtPolygonLower", "cWalletLower")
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


class BrokerAllianceBotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cfg = BotConfig(
            discord_token="test",
            db_uri="mongodb://localhost:27017/test",
            kick_channel_slug="brokerstreamer",
            payout_log_channel_id=1002,
            ticket_category_id=5000,
            command_prefix=",",
            min_messages=100,
            min_spread_minutes=45,
            duplicate_hash_threshold=6,
            burst_window_seconds=60,
            burst_max_messages=25,
        )

    def test_help_embed_and_ticket_channel_matching(self):
        main_help = build_help_embed()
        self.assertIn("Broker Alliance Bot", main_help.title)
        self.assertIn(",payways", main_help.fields[0].value)
        self.assertIn(",mykick", main_help.fields[0].value)
        self.assertIn(",kk", main_help.fields[0].value)

        cmd_help = build_help_embed("payways")
        self.assertIn("USDT_POLYGON", cmd_help.description)
        self.assertIn("C_WALLET", cmd_help.description)

        cat_chan = SimpleNamespace(id=1, name="claim-01", category_id=5000)
        name_chan = SimpleNamespace(id=2, name="ticket-raju", category_id=9999)
        general_chan = SimpleNamespace(id=3, name="general", category_id=9999)
        self.assertTrue(is_ticket_channel(cat_chan, self.cfg))
        self.assertTrue(is_ticket_channel(name_chan, self.cfg))
        self.assertFalse(is_ticket_channel(general_chan, self.cfg))

    async def test_usdt_polygon_and_cwallet_validation_uniqueness_and_alt_flagging(self):
        db = FakeDB()
        alerts = []

        async def alert_fn(payload):
            alerts.append(payload)

        # Invalid EVM address rejected
        self.assertIsNone(normalize_usdt_polygon("0x12345"))
        bad_save = await save_payway("u1", "u1#1", "USDT_POLYGON", "not_an_evm", db.users)
        self.assertFalse(bad_save["ok"])
        self.assertEqual(bad_save["code"], "INVALID_FORMAT")

        valid_evm = "0xAbCdEf1234567890abcdef1234567890ABCDEF12"
        self.assertIsNotNone(normalize_usdt_polygon(valid_evm))
        self.assertIsNotNone(normalize_c_wallet("CW_998877"))

        r1 = await save_payway("u1", "u1#1", "USDT_POLYGON", valid_evm, db.users, alert_fn=alert_fn)
        r2 = await save_payway("u1", "u1#1", "C_WALLET", "CW_998877", db.users, alert_fn=alert_fn)
        self.assertTrue(r1["ok"] and r2["ok"])

        # Alt user submits same EVM address with different casing -> rejected + both flagged altSuspect!
        alt_res = await save_payway(
            "u2",
            "alt#2",
            "USDT_POLYGON",
            valid_evm.lower(),
            db.users,
            alert_fn=alert_fn,
        )
        self.assertFalse(alt_res["ok"])
        self.assertEqual(alt_res["code"], "ALT_CONFLICT")
        self.assertEqual(len(alerts), 1)

        u1_doc = await db.users.find_one({"discordUserId": "u1"})
        u2_doc = await db.users.find_one({"discordUserId": "u2"})
        self.assertTrue(u1_doc["altSuspect"] and u1_doc["ineligible"])
        self.assertTrue(u2_doc["altSuspect"] and u2_doc["ineligible"])

        # Alt user tries same C_WALLET lowercase -> rejected & flagged
        alt_cw = await save_payway("u3", "alt#3", "C_WALLET", "cw_998877", db.users, alert_fn=alert_fn)
        self.assertFalse(alt_cw["ok"])
        self.assertEqual(len(alerts), 2)

        masked_text = format_payways_summary(u1_doc, masked=True)
        unmasked_text = format_payways_summary(u1_doc, masked=False)
        self.assertNotIn(valid_evm, masked_text)
        self.assertIn(valid_evm, unmasked_text)
        self.assertIn("CW_998877", unmasked_text)

        await remove_payway("u1", "C_WALLET", db.users)
        u1_after = await db.users.find_one({"discordUserId": "u1"})
        self.assertNotIn("C_WALLET", u1_after.get("payways", {}))

    async def test_mykick_lock_and_already_linked_notice(self):
        db = FakeDB()
        alerts = []
        r1 = await link_kick_username(
            "u1", "u1#1", "BrokerFan", db.users, alert_fn=lambda p: self._async_append(alerts, p)
        )
        self.assertTrue(r1["ok"])

        r_change = await link_kick_username("u1", "u1#1", "OtherKick", db.users)
        self.assertFalse(r_change["ok"])
        self.assertEqual(r_change["code"], "ALREADY_LOCKED")
        self.assertIn(",unlinkkick", r_change["message"])

        r_dup = await link_kick_username(
            "u2", "u2#2", "brokerfan", db.users, alert_fn=lambda p: self._async_append(alerts, p)
        )
        self.assertFalse(r_dup["ok"])
        self.assertEqual(len(alerts), 1)

    async def test_newstream_archives_leaderboard_and_resets_tracker(self):
        db = FakeDB()
        tracker = KickChatTracker("brokerstreamer")
        cache = TelemetryCache(db=db)
        svc = SessionService(db=db)
        await svc.load_or_create_active_session()

        await link_kick_username("u1", "u1#1", "TopViewer", db.users)
        v = tracker.get_stats("TopViewer")
        tracker.viewers["topviewer"] = v
        v.first_seen_ts = time.time() - (50 * 60)
        v.last_seen_ts = time.time()
        v.message_count = 140

        res = await svc.new_stream(
            secret_code="DAY2CODE",
            admin_id="staff_1",
            tracker=tracker,
            telemetry_cache=cache,
        )
        prev = res["previous_summary"]
        self.assertEqual(prev["totalKickMessages"], 140)
        self.assertEqual(prev["topLeaderboard"][0]["kickUsername"], "TopViewer")
        self.assertEqual(len(tracker.viewers), 0)
        self.assertEqual(svc.get_active_session()["code"], "DAY2CODE")

    async def test_perceptual_ahash_dhash_and_ticket_verification_summary(self):
        db = FakeDB()
        tracker = KickChatTracker("brokerstreamer")
        cache = TelemetryCache(db=db)
        svc = SessionService(db=db)
        session = await svc.start_new_session("ALLIANCE99", "staff_1")

        png_bytes = make_test_image(invert=False, fmt="PNG")
        jpg_bytes = make_test_image(invert=False, fmt="JPEG")
        sha_p, d_p, a_p = compute_image_hashes(png_bytes)
        sha_j, d_j, a_j = compute_image_hashes(jpg_bytes)
        self.assertNotEqual(sha_p, sha_j)
        self.assertLessEqual(min(hamming_distance_hex(d_p, d_j), hamming_distance_hex(a_p, a_j)), 4)

        evm = "0x1111111111111111111111111111111111111111"
        await link_kick_username("u_ok", "ok#1", "AllianceFan", db.users)
        await save_payway("u_ok", "ok#1", "USDT_POLYGON", evm, db.users)
        await save_payway("u_ok", "ok#1", "C_WALLET", "cwallet_ok_1", db.users)

        now = time.time()
        v_ok = tracker.get_stats("AllianceFan")
        tracker.viewers["alliancefan"] = v_ok
        v_ok.first_seen_ts = now - (48 * 60)
        v_ok.last_seen_ts = now
        v_ok.message_count = 112
        v_ok.recent_timestamps = [now - i * 25 for i in range(112)]

        fake_ocr = SimpleNamespace(
            extract_text=lambda _b: self._async_return("AllianceFan: !watchtime ALLIANCE99")
        )
        logged = []
        fake_log = SimpleNamespace(
            log_eligible_payout=lambda **kw: self._async_append(logged, kw),
            alert_suspicious_activity=lambda **kw: self._async_append(logged, kw),
            alert_duplicate_screenshot=lambda **kw: self._async_append(logged, kw),
        )

        res = await verify_ticket_screenshot(
            discord_user_id="u_ok",
            discord_tag="ok#1",
            channel_id="5001",
            message_id="9001",
            message_url="https://discord.com/channels/1/5001/9001",
            image_bytes=png_bytes,
            active_session=session,
            tracker=tracker,
            telemetry_cache=cache,
            ocr_service=fake_ocr,
            payout_log_service=fake_log,
            db=db,
            config=self.cfg,
        )
        self.assertTrue(res["all_passed"])
        embed = build_verification_summary_embed(res, "<@u_ok>", self.cfg)
        self.assertEqual(embed.title, "Payout Verification Summary")
        self.assertIn(evm, embed.fields[2].value)
        self.assertIn("cwallet_ok_1", embed.fields[2].value)

        res_dup = await verify_ticket_screenshot(
            discord_user_id="u_other",
            discord_tag="other#2",
            channel_id="5002",
            message_id="9002",
            message_url="https://discord.com/channels/1/5002/9002",
            image_bytes=jpg_bytes,
            active_session=session,
            tracker=tracker,
            telemetry_cache=cache,
            ocr_service=fake_ocr,
            payout_log_service=fake_log,
            db=db,
            config=self.cfg,
        )
        self.assertFalse(res_dup["all_passed"])
        self.assertFalse(res_dup["checks"]["unique_image"])

        burst = detect_rapid_fire_burst([now - i * 0.5 for i in range(26)], 60, 25)
        self.assertTrue(burst["is_burst"])

    async def test_health_server_port_8080(self):
        db = FakeDB()
        tracker = KickChatTracker("brokerstreamer")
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
        finally:
            await srv.stop()

    async def _async_return(self, val):
        return val

    async def _async_append(self, target, val):
        target.append(val)

    def test_optional_channel_ids_and_warning_in_load_config(self):
        env_vars = {
            "DISCORD_TOKEN": "tok_123",
            "DATABASE_URL": "postgresql://user:pass@aws-0-us-east-1.pooler.supabase.com:5432/postgres",
            "KICK_CHANNEL_SLUG": "testslug",
        }
        buf = io.StringIO()
        with patch.dict(os.environ, env_vars, clear=True):
            with patch("bot.config.load_dotenv"):
                with contextlib.redirect_stdout(buf):
                    cfg = load_config(validate=True)

        self.assertIsNone(cfg.payout_log_channel_id)
        self.assertIsNone(cfg.proof_channel_id)
        self.assertIsNone(cfg.ticket_category_id)
        self.assertIn("PAYOUT_LOG_CHANNEL_ID is not set", buf.getvalue())

    async def test_postgres_database_factory_and_sql_generation(self):
        pg = create_database(
            "postgresql://postgres.ref:secret@aws-0-ap-south-1.pooler.supabase.com:5432/postgres"
        )
        self.assertIsInstance(pg, PostgresDatabase)

        executed = []

        class FakeConn:
            async def execute(self, sql, *params):
                executed.append((sql, params))
                return "UPDATE 1"

            async def fetchrow(self, sql, *params):
                executed.append((sql, params))
                return {
                    "discord_user_id": "u1",
                    "discord_tag": "u1#1",
                    "kick_username": "Fan1",
                    "kick_username_lower": "fan1",
                    "usdt_polygon": "0x1111111111111111111111111111111111111111",
                    "c_wallet": "cw_1",
                    "alt_suspect": False,
                    "ineligible": False,
                    "flagged_with_ids": "[]",
                }

            @contextlib.asynccontextmanager
            async def transaction(self):
                yield

        class FakePool:
            @contextlib.asynccontextmanager
            async def acquire(self):
                yield FakeConn()

        pg.pool = FakePool()
        pg._init_collections()

        doc = await pg.users.find_one({"discordUserId": "u1"})
        self.assertEqual(doc["payways"]["USDT_POLYGON"], "0x1111111111111111111111111111111111111111")
        self.assertEqual(doc["payways"]["C_WALLET"], "cw_1")

        await pg.users.bulk_write(
            [
                UpdateOne(
                    {"discordUserId": "u1"},
                    {"$set": {"messageCount": 12}, "$setOnInsert": {"discordUserId": "u1"}},
                    upsert=True,
                )
            ]
        )
        self.assertTrue(any("ON CONFLICT (discord_user_id) DO UPDATE" in sql for sql, _ in executed))

        # UniqueViolationError maps to DuplicateKeyError
        class ConflictConn(FakeConn):
            async def execute(self, sql, *params):
                raise asyncpg.UniqueViolationError("duplicate key")

        class ConflictPool:
            @contextlib.asynccontextmanager
            async def acquire(self):
                yield ConflictConn()

        pg.pool = ConflictPool()
        pg._init_collections()
        with self.assertRaises(DuplicateKeyError):
            await pg.screenshot_proofs.insert_one(
                {"sha256": "abc", "dhash": "0" * 16, "ahash": "0" * 16, "discordUserId": "u1", "sessionId": "s1"}
            )


if __name__ == "__main__":
    unittest.main()
