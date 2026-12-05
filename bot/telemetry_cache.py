import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from pymongo import UpdateOne

from kick_tracker import KickChatTracker, ViewerActivity


@dataclass
class DiscordUserTelemetry:
    discord_user_id: str
    discord_tag: str = ""
    kick_username: Optional[str] = None
    payout_id: Optional[str] = None
    ineligible: bool = False
    ineligible_reason: Optional[str] = None
    message_count: int = 0
    watch_minutes: int = 0
    _watch_ms_carry: int = 0
    first_message_at: Optional[float] = None
    last_message_at: Optional[float] = None
    active_session_id: Optional[str] = None
    dirty: bool = False


class TelemetryCache:
    """In-memory dict cache for Discord + Kick ViewerActivity stats flushed every 30s."""

    def __init__(
        self,
        db: Any,
        flush_interval_seconds: int = 30,
        watch_gap_cap_minutes: int = 5,
    ):
        self.db = db
        self.flush_interval_seconds = flush_interval_seconds
        self.watch_gap_cap_minutes = watch_gap_cap_minutes

        self.cache: Dict[str, DiscordUserTelemetry] = {}
        self._pending_loads: Dict[str, asyncio.Task] = {}
        self._flushed_kick_counts: Dict[str, int] = {}
        self._flush_lock = asyncio.Lock()
        self._flush_task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()

    def start_auto_flush(self, get_session_id, tracker: Optional[KickChatTracker]) -> None:
        if self._flush_task and not self._flush_task.done():
            return
        self._stop_event.clear()

        async def _loop():
            while not self._stop_event.is_set():
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(), timeout=self.flush_interval_seconds
                    )
                except asyncio.TimeoutError:
                    pass
                if self._stop_event.is_set():
                    break
                try:
                    await self.flush_dirty(
                        active_session_id=get_session_id(),
                        tracker=tracker,
                    )
                except Exception as exc:
                    print(f"[TelemetryCache] Periodic flush failed: {exc}")

        self._flush_task = asyncio.create_task(_loop())

    async def shutdown(self, active_session_id: Optional[str], tracker: Optional[KickChatTracker]) -> Dict[str, int]:
        self._stop_event.set()
        if self._flush_task:
            await self._flush_task
        return await self.flush_dirty(active_session_id=active_session_id, tracker=tracker)

    def _doc_to_entry(self, doc: dict) -> DiscordUserTelemetry:
        first_dt = doc.get("firstMessageAt")
        last_dt = doc.get("lastMessageAt")
        return DiscordUserTelemetry(
            discord_user_id=doc["discordUserId"],
            discord_tag=doc.get("discordTag", ""),
            kick_username=doc.get("kickUsername"),
            payout_id=doc.get("payoutId"),
            ineligible=bool(doc.get("ineligible", False)),
            ineligible_reason=doc.get("ineligibleReason"),
            message_count=int(doc.get("messageCount", 0)),
            watch_minutes=int(doc.get("watchMinutes", 0)),
            first_message_at=first_dt.timestamp() if first_dt else None,
            last_message_at=last_dt.timestamp() if last_dt else None,
            active_session_id=doc.get("activeSessionId"),
            dirty=False,
        )

    async def warm_for_session(
        self, active_session_id: Optional[str], tracker: Optional[KickChatTracker] = None
    ) -> Dict[str, int]:
        if not active_session_id:
            return {"discord_users": 0, "kick_viewers": 0}

        discord_loaded = 0
        cursor = self.db.users.find({"activeSessionId": active_session_id})
        async for doc in cursor:
            self.cache[doc["discordUserId"]] = self._doc_to_entry(doc)
            discord_loaded += 1

        kick_loaded = 0
        if tracker is not None:
            k_cursor = self.db.kick_activity.find({"sessionId": active_session_id})
            async for doc in k_cursor:
                uname = doc["kickUsernameLower"]
                activity = ViewerActivity(
                    kick_username_lower=uname,
                    message_count=int(doc.get("messageCount", 0)),
                    first_seen_ts=doc.get("firstSeenTs"),
                    last_seen_ts=doc.get("lastSeenTs"),
                    recent_timestamps=list(doc.get("recentTimestamps") or [])[-120:],
                )
                tracker.viewers[uname] = activity
                self._flushed_kick_counts[uname] = activity.message_count
                kick_loaded += 1

        return {"discord_users": discord_loaded, "kick_viewers": kick_loaded}

    async def get_or_load(self, discord_user_id: str, discord_tag: str = "") -> DiscordUserTelemetry:
        existing = self.cache.get(discord_user_id)
        if existing is not None:
            if discord_tag and existing.discord_tag != discord_tag:
                existing.discord_tag = discord_tag
            return existing

        if discord_user_id in self._pending_loads:
            return await self._pending_loads[discord_user_id]

        async def _load() -> DiscordUserTelemetry:
            doc = await self.db.users.find_one({"discordUserId": discord_user_id})
            if discord_user_id in self.cache:
                return self.cache[discord_user_id]
            entry = (
                self._doc_to_entry(doc)
                if doc
                else DiscordUserTelemetry(discord_user_id=discord_user_id, discord_tag=discord_tag)
            )
            if discord_tag and not entry.discord_tag:
                entry.discord_tag = discord_tag
            self.cache[discord_user_id] = entry
            return entry

        task = asyncio.create_task(_load())
        self._pending_loads[discord_user_id] = task
        try:
            return await task
        finally:
            self._pending_loads.pop(discord_user_id, None)

    def sync_identity(self, discord_user_id: str, **fields) -> None:
        entry = self.cache.get(discord_user_id)
        if not entry:
            return
        if "kick_username" in fields:
            entry.kick_username = fields["kick_username"]
        if "payout_id" in fields:
            entry.payout_id = fields["payout_id"]
        if "ineligible" in fields:
            entry.ineligible = bool(fields["ineligible"])
        if "ineligible_reason" in fields:
            entry.ineligible_reason = fields["ineligible_reason"]
        if "discord_tag" in fields and fields["discord_tag"]:
            entry.discord_tag = fields["discord_tag"]

    async def record_discord_message(
        self,
        discord_user_id: str,
        discord_tag: str,
        active_session_id: Optional[str],
        timestamp_sec: Optional[float] = None,
    ) -> Optional[DiscordUserTelemetry]:
        if not active_session_id:
            return None

        now = timestamp_sec if timestamp_sec is not None else time.time()
        entry = await self.get_or_load(discord_user_id, discord_tag)

        if entry.active_session_id != active_session_id:
            entry.active_session_id = active_session_id
            entry.message_count = 0
            entry.watch_minutes = 0
            entry._watch_ms_carry = 0
            entry.first_message_at = None
            entry.last_message_at = None

        if discord_tag:
            entry.discord_tag = discord_tag

        if entry.first_message_at is None:
            entry.first_message_at = now
            entry.last_message_at = now
            entry.watch_minutes = 1
            entry._watch_ms_carry = 0
        else:
            gap_ms = max(0, int((now - entry.last_message_at) * 1000))
            max_gap_ms = self.watch_gap_cap_minutes * 60_000
            credited_ms = min(gap_ms, max_gap_ms) + entry._watch_ms_carry
            entry.watch_minutes += credited_ms // 60_000
            entry._watch_ms_carry = credited_ms % 60_000
            if now > entry.last_message_at:
                entry.last_message_at = now

        entry.message_count += 1
        entry.dirty = True
        return entry

    async def get_discord_session_stats(
        self, discord_user_id: str, active_session_id: Optional[str]
    ) -> Dict[str, Any]:
        entry = await self.get_or_load(discord_user_id)
        if not active_session_id or entry.active_session_id != active_session_id:
            return {
                "message_count": 0,
                "watch_minutes": 0,
                "spread_minutes": 0.0,
            }
        spread_min = 0.0
        if entry.first_message_at is not None and entry.last_message_at is not None:
            spread_min = max(0.0, (entry.last_message_at - entry.first_message_at) / 60.0)
        return {
            "message_count": entry.message_count,
            "watch_minutes": entry.watch_minutes,
            "spread_minutes": spread_min,
        }

    def reset_session_cache(self, new_session_id: str) -> None:
        self._flushed_kick_counts.clear()
        for entry in self.cache.values():
            entry.active_session_id = new_session_id
            entry.message_count = 0
            entry.watch_minutes = 0
            entry._watch_ms_carry = 0
            entry.first_message_at = None
            entry.last_message_at = None
            entry.dirty = False

    def dirty_count(self) -> int:
        return sum(1 for e in self.cache.values() if e.dirty)

    async def flush_dirty(
        self,
        active_session_id: Optional[str] = None,
        tracker: Optional[KickChatTracker] = None,
    ) -> Dict[str, int]:
        async with self._flush_lock:
            discord_flushed = await self._flush_discord_users()
            kick_flushed = await self._flush_kick_viewers(active_session_id, tracker)
            return {
                "discord_flushed": discord_flushed,
                "kick_flushed": kick_flushed,
            }

    async def _flush_discord_users(self) -> int:
        dirty_entries = []
        for entry in self.cache.values():
            if entry.dirty:
                entry.dirty = False
                dirty_entries.append(
                    (
                        entry,
                        {
                            "discordUserId": entry.discord_user_id,
                            "discordTag": entry.discord_tag,
                            "messageCount": entry.message_count,
                            "watchMinutes": entry.watch_minutes,
                            "firstMessageAt": (
                                datetime.fromtimestamp(entry.first_message_at, tz=timezone.utc)
                                if entry.first_message_at is not None
                                else None
                            ),
                            "lastMessageAt": (
                                datetime.fromtimestamp(entry.last_message_at, tz=timezone.utc)
                                if entry.last_message_at is not None
                                else None
                            ),
                            "activeSessionId": entry.active_session_id,
                        },
                    )
                )

        if not dirty_entries:
            return 0

        ops = [
            UpdateOne(
                {"discordUserId": snap["discordUserId"]},
                {
                    "$set": {
                        "discordTag": snap["discordTag"],
                        "messageCount": snap["messageCount"],
                        "watchMinutes": snap["watchMinutes"],
                        "firstMessageAt": snap["firstMessageAt"],
                        "lastMessageAt": snap["lastMessageAt"],
                        "activeSessionId": snap["activeSessionId"],
                    },
                    "$setOnInsert": {
                        "discordUserId": snap["discordUserId"],
                        "ineligible": False,
                    },
                },
                upsert=True,
            )
            for _, snap in dirty_entries
        ]

        try:
            await self.db.users.bulk_write(ops, ordered=False)
            return len(ops)
        except Exception:
            for entry, _ in dirty_entries:
                entry.dirty = True
            raise

    async def _flush_kick_viewers(
        self, active_session_id: Optional[str], tracker: Optional[KickChatTracker]
    ) -> int:
        if not active_session_id or tracker is None or not tracker.viewers:
            return 0

        now_dt = datetime.now(timezone.utc)
        dirty_viewers = []
        for uname, activity in list(tracker.viewers.items()):
            last_count = self._flushed_kick_counts.get(uname, -1)
            if activity.message_count != last_count:
                dirty_viewers.append((uname, activity, activity.message_count))

        if not dirty_viewers:
            return 0

        kick_ops = []
        user_ops = []
        for uname, activity, count_snap in dirty_viewers:
            span_mins = round(activity.active_span_minutes, 2)
            kick_ops.append(
                UpdateOne(
                    {"sessionId": active_session_id, "kickUsernameLower": uname},
                    {
                        "$set": {
                            "sessionId": active_session_id,
                            "kickUsernameLower": uname,
                            "messageCount": count_snap,
                            "firstSeenTs": activity.first_seen_ts,
                            "lastSeenTs": activity.last_seen_ts,
                            "activeSpanMinutes": span_mins,
                            "recentTimestamps": list(activity.recent_timestamps[-120:]),
                            "updatedAt": now_dt,
                        }
                    },
                    upsert=True,
                )
            )
            user_ops.append(
                UpdateOne(
                    {"kickUsernameLower": uname},
                    {
                        "$set": {
                            "kickMessageCount": count_snap,
                            "kickActiveSpanMinutes": span_mins,
                            "kickFirstSeenAt": (
                                datetime.fromtimestamp(activity.first_seen_ts, tz=timezone.utc)
                                if activity.first_seen_ts
                                else None
                            ),
                            "kickLastSeenAt": (
                                datetime.fromtimestamp(activity.last_seen_ts, tz=timezone.utc)
                                if activity.last_seen_ts
                                else None
                            ),
                            "activeSessionId": active_session_id,
                        }
                    },
                    upsert=False,
                )
            )

        await self.db.kick_activity.bulk_write(kick_ops, ordered=False)
        if user_ops:
            await self.db.users.bulk_write(user_ops, ordered=False)

        for uname, _, count_snap in dirty_viewers:
            self._flushed_kick_counts[uname] = count_snap

        return len(kick_ops)
