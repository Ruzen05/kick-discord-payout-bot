import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional


class SessionService:
    """Manages active stream verification sessions and session summary resets."""

    def __init__(self, db: Any):
        self.db = db
        self.active_session: Optional[Dict[str, Any]] = None

    async def load_active_session(self) -> Optional[Dict[str, Any]]:
        doc = await self.db.stream_sessions.find_one(
            {"active": True}, sort=[("startedAt", -1)]
        )
        self.active_session = doc
        return doc

    def get_active_session(self) -> Optional[Dict[str, Any]]:
        return self.active_session

    def get_active_session_id(self) -> Optional[str]:
        return self.active_session["sessionId"] if self.active_session else None

    async def start_new_session(self, code: str, started_by: str) -> Dict[str, Any]:
        cleaned_code = (code or "").strip()
        if len(cleaned_code) < 2 or len(cleaned_code) > 64:
            raise ValueError("Session code must be between 2 and 64 characters.")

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

    async def reset_stream(
        self,
        new_code: str,
        admin_id: str,
        tracker: Any,
        telemetry_cache: Any,
        min_messages: int = 100,
        min_spread_minutes: int = 45,
    ) -> Dict[str, Any]:
        """Save current session summary, reset KickChatTracker + cache, and start new session."""
        previous = self.active_session
        summary = None

        if previous is not None:
            prev_id = previous["sessionId"]
            if telemetry_cache is not None:
                await telemetry_cache.flush_dirty(active_session_id=prev_id, tracker=tracker)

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
                "code": previous["code"],
                "startedAt": previous.get("startedAt"),
                "endedAt": datetime.now(timezone.utc),
                "endedBy": admin_id,
                "totalKickViewers": total_kick_viewers,
                "totalKickMessages": total_kick_messages,
                "eligibleKickViewers": eligible_kick_viewers,
                "totalDiscordChatters": total_discord_chatters,
                "totalVerifiedClaims": total_verified_claims,
            }
            await self.db.session_summaries.update_one(
                {"sessionId": prev_id}, {"$set": summary}, upsert=True
            )

        if tracker is not None:
            tracker.reset_session()

        new_session = await self.start_new_session(code=new_code, started_by=admin_id)
        if telemetry_cache is not None:
            telemetry_cache.reset_session_cache(new_session["sessionId"])

        return {"previous_summary": summary, "new_session": new_session}
