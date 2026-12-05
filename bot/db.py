from typing import Any, Optional
from pymongo import ASCENDING, AsyncMongoClient, IndexModel


class Database:
    """Async MongoDB wrapper enforcing strict global uniqueness across Discord, Kick, and Payways."""

    def __init__(self, uri: str, db_name: Optional[str] = None):
        self.uri = uri
        self.client: Optional[AsyncMongoClient] = None
        self.db_name = db_name
        self.db: Any = None
        self.connected: bool = False

    async def connect(self) -> None:
        self.client = AsyncMongoClient(
            self.uri,
            maxPoolSize=10,
            minPoolSize=1,
            serverSelectionTimeoutMS=10_000,
            socketTimeoutMS=45_000,
        )
        default_db = self.client.get_default_database(default="broker_alliance")
        self.db = self.client[self.db_name] if self.db_name else default_db
        await self.client.admin.command("ping")
        await self._ensure_indexes()
        self.connected = True

    async def _ensure_indexes(self) -> None:
        await self.users.create_indexes(
            [
                IndexModel([("discordUserId", ASCENDING)], unique=True),
                IndexModel(
                    [("kickUsernameLower", ASCENDING)],
                    unique=True,
                    partialFilterExpression={"kickUsernameLower": {"$type": "string"}},
                ),
                IndexModel(
                    [("upiLower", ASCENDING)],
                    unique=True,
                    partialFilterExpression={"upiLower": {"$type": "string"}},
                ),
                IndexModel(
                    [("bankKeyLower", ASCENDING)],
                    unique=True,
                    partialFilterExpression={"bankKeyLower": {"$type": "string"}},
                ),
                IndexModel(
                    [("cryptoLower", ASCENDING)],
                    unique=True,
                    partialFilterExpression={"cryptoLower": {"$type": "string"}},
                ),
                IndexModel([("activeSessionId", ASCENDING)]),
                IndexModel([("ineligible", ASCENDING)]),
            ]
        )

        await self.stream_sessions.create_indexes(
            [
                IndexModel([("sessionId", ASCENDING)], unique=True),
                IndexModel([("active", ASCENDING)]),
            ]
        )

        await self.kick_activity.create_indexes(
            [
                IndexModel(
                    [("sessionId", ASCENDING), ("kickUsernameLower", ASCENDING)],
                    unique=True,
                ),
                IndexModel([("kickUsernameLower", ASCENDING)]),
            ]
        )

        await self.screenshot_proofs.create_indexes(
            [
                IndexModel([("sha256", ASCENDING)], unique=True),
                IndexModel([("dhash", ASCENDING)]),
                IndexModel([("ahash", ASCENDING)]),
                IndexModel([("sessionId", ASCENDING)]),
            ]
        )

        await self.payout_claims.create_indexes(
            [
                IndexModel(
                    [("sessionId", ASCENDING), ("discordUserId", ASCENDING)],
                    unique=True,
                ),
            ]
        )

        await self.session_summaries.create_indexes(
            [
                IndexModel([("sessionId", ASCENDING)], unique=True),
            ]
        )

    @property
    def users(self):
        return self.db["users"]

    @property
    def stream_sessions(self):
        return self.db["stream_sessions"]

    @property
    def kick_activity(self):
        return self.db["kick_activity"]

    @property
    def screenshot_proofs(self):
        return self.db["screenshot_proofs"]

    @property
    def payout_claims(self):
        return self.db["payout_claims"]

    @property
    def session_summaries(self):
        return self.db["session_summaries"]

    async def close(self) -> None:
        if self.client is not None:
            await self.client.close()
        self.connected = False
