import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


class SessionService:
    """Manages active stream sessions, optional secret codes, and leaderboard archiving."""

    def __init__(self, db: Any):
        self.db = db
        self.active_session: Optional[Dict[str, Any]] = None

    async def load_or_create_active_session(self) -> Dict[str, Any]:
        doc = await self.db.stream_sessions.find_one(
            {"active": True}, sort=[("startedAt", -1)]
        )
        if doc:
            self.active_session = doc
            return doc
        return await self.start_new_session(code=None, started_by="system")

    def get_active_session(self) -> Optional[Dict[str, Any]]:
        return self.active_session

    def get_active_session_id(self) -> Optional[str]:
        return self.active_session["sessionId"] if self.active_session else None

    async def start_new_session(
        self, code: Optional[str], started_by: str
    ) -> Dict[str, Any]:
        cleaned_code: Optional[str] = None
        if code is not None and code.strip():
            cleaned_code = code.strip()
            if len(cleaned_code) < 2 or len(cleaned_code) > 64:
                raise ValueError("Stream secret code must be between 2 and 64 characters.")

        now = datetime.now(timezone.utc)
        session_id = f"sess_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}"

        await self.db.stream_sessions.update_many(
            {"active": True}, {"$set": {"active": False, "endedAt": now}}
        )
        doc = {
            "sessionId": session_id,
            "code": cleaned_code,
            "startedAt": now,
            "startedBy": started_by,
            "active": True,
        }
        await self.db.stream_sessions.insert_one(doc)
        self.active_session = doc
        return doc

    async def new_stream(
        self,
        secret_code: Optional[str],
        admin_id: str,
        tracker: Any,
        telemetry_cache: Any,
        min_messages: int = 100,
        min_spread_minutes: int = 45,
    ) -> Dict[str, Any]:
        """Archive completed stream leaderboard/stats, reset live counters, and start new session."""
        previous = self.active_session
        summary = None

        if previous is not None:
            prev_id = previous["sessionId"]
            if telemetry_cache is not None:
                await telemetry_cache.flush_dirty(active_session_id=prev_id, tracker=tracker)

            # Build registered leaderboard snapshot for archive
            leaderboard: List[Dict[str, Any]] = []
            if tracker is not None:
                registered_cursor = self.db.users.find(
                    {"kickUsernameLower": {"$type": "string"}},
                    {"discordUserId": 1, "discordTag": 1, "kickUsername": 1, "kickUsernameLower": 1},
                )
                async for user_doc in registered_cursor:
                    k_lower = user_doc["kickUsernameLower"]
                    stats = tracker.get_stats(k_lower)
                    if stats.message_count > 0:
                        leaderboard.append(
                            {
                                "discordUserId": user_doc["discordUserId"],
                                "discordTag": user_doc.get("discordTag", ""),
                                "kickUsername": user_doc.get("kickUsername", k_lower),
                                "messageCount": stats.message_count,
                                "activeSpanMinutes": round(stats.active_span_minutes, 2),
                            }
                        )
                leaderboard.sort(
                    key=lambda r: (r["messageCount"], r["activeSpanMinutes"]), reverse=True
                )

            total_kick_viewers = len(tracker.viewers) if tracker else 0
            total_kick_messages = (
                sum(v.message_count for v in tracker.viewers.values()) if tracker else 0
            )
            eligible_kick_viewers = (
                sum(
                    1
                    for v in tracker.viewers.values()
                    if v.message_count >= min_messages
                    and v.active_span_minutes >= min_spread_minutes
                )
                if tracker
                else 0
            )
            total_verified_claims = await self.db.payout_claims.count_documents(
                {"sessionId": prev_id}
            )
            total_discord_chatters = await self.db.users.count_documents(
                {"activeSessionId": prev_id}
            )

            summary = {
                "sessionId": prev_id,
                "code": previous.get("code"),
                "startedAt": previous.get("startedAt"),
                "endedAt": datetime.now(timezone.utc),
                "endedBy": admin_id,
                "totalKickViewers": total_kick_viewers,
                "totalKickMessages": total_kick_messages,
                "eligibleKickViewers": eligible_kick_viewers,
                "totalDiscordChatters": total_discord_chatters,
                "totalVerifiedClaims": total_verified_claims,
                "topLeaderboard": leaderboard[:25],
            }
            await self.db.session_summaries.update_one(
                {"sessionId": prev_id}, {"$set": summary}, upsert=True
            )

        if tracker is not None:
            tracker.reset_session()

        new_session = await self.start_new_session(code=secret_code, started_by=admin_id)
        if telemetry_cache is not None:
            telemetry_cache.reset_session_cache(new_session["sessionId"])

        return {"previous_summary": summary, "new_session": new_session}
