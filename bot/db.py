import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import parse_qs, urlparse

import asyncpg
from pymongo import ASCENDING, AsyncMongoClient, IndexModel
from pymongo.errors import DuplicateKeyError


def _parse_pg_ssl(uri: str):
    parsed = urlparse(uri)
    params = parse_qs(parsed.query)
    sslmode = (params.get("sslmode") or [""])[0].lower()
    if sslmode == "disable":
        return False
    return "require"


class PostgresCursor:
    """Async cursor supporting `async for` and `.sort(field, direction)`."""

    def __init__(self, collection: "PostgresCollection", filt: dict, sort_spec: Optional[Tuple[str, int]] = None):
        self._collection = collection
        self._filt = filt
        self._sort_spec = sort_spec
        self._rows: Optional[List[dict]] = None
        self._idx = 0

    def sort(self, field: str, direction: int = 1) -> "PostgresCursor":
        self._sort_spec = (field, direction)
        return self

    def __aiter__(self):
        return self

    async def __anext__(self) -> dict:
        if self._rows is None:
            self._rows = await self._collection._find_many(self._filt, self._sort_spec)
        if self._idx >= len(self._rows):
            raise StopAsyncIteration
        item = self._rows[self._idx]
        self._idx += 1
        return item


class PostgresCollection:
    """Maps Broker Alliance Bot document operations to normalized PostgreSQL tables via asyncpg."""

    def __init__(
        self,
        pool: asyncpg.Pool,
        table: str,
        field_to_col: Dict[str, str],
        col_to_field: Dict[str, str],
        jsonb_fields: Sequence[str] = (),
        conflict_keys: Sequence[str] = (),
        nested_payways: bool = False,
    ):
        self.pool = pool
        self.table = table
        self.field_to_col = field_to_col
        self.col_to_field = col_to_field
        self.jsonb_fields = set(jsonb_fields)
        self.conflict_keys = list(conflict_keys)
        self.nested_payways = nested_payways

    def _map_field(self, field: str) -> str:
        if field in self.field_to_col:
            return self.field_to_col[field]
        raise ValueError(f"Unsupported field '{field}' on table '{self.table}'")

    def _encode_value(self, field: str, val: Any) -> Any:
        if field in self.jsonb_fields:
            return json.dumps(val if val is not None else [])
        return val

    def _row_to_doc(self, row: asyncpg.Record) -> dict:
        doc: Dict[str, Any] = {}
        for col, val in dict(row).items():
            field = self.col_to_field.get(col, col)
            if field in self.jsonb_fields and isinstance(val, str):
                val = json.loads(val)
            doc[field] = val

        if self.nested_payways:
            payways: Dict[str, str] = {}
            if doc.get("usdtPolygon"):
                payways["USDT_POLYGON"] = doc["usdtPolygon"]
            if doc.get("cWallet"):
                payways["C_WALLET"] = doc["cWallet"]
            doc["payways"] = payways
            doc["_id"] = doc.get("discordUserId")
        elif "sha256" in doc:
            doc["_id"] = doc["sha256"]
        elif "sessionId" in doc:
            doc["_id"] = doc["sessionId"]
        return doc

    def _build_where(self, filt: Optional[dict], start_idx: int = 1) -> Tuple[str, List[Any]]:
        if not filt:
            return "", []
        clauses: List[str] = []
        params: List[Any] = []
        idx = start_idx

        for key, val in filt.items():
            if key == "$or":
                or_parts = []
                for sub in val:
                    sub_sql, sub_params = self._build_where(sub, idx)
                    if sub_sql:
                        or_parts.append(f"({sub_sql.removeprefix('WHERE ')})")
                        params.extend(sub_params)
                        idx += len(sub_params)
                if or_parts:
                    clauses.append(f"({' OR '.join(or_parts)})")
                continue

            col = self._map_field(key)
            if isinstance(val, dict):
                if "$ne" in val:
                    clauses.append(f"{col} IS DISTINCT FROM ${idx}")
                    params.append(val["$ne"])
                    idx += 1
                elif "$type" in val and val["$type"] == "string":
                    clauses.append(f"{col} IS NOT NULL")
                else:
                    raise ValueError(f"Unsupported filter operator on '{key}': {val}")
            elif val is None:
                clauses.append(f"{col} IS NULL")
            else:
                clauses.append(f"{col} = ${idx}")
                params.append(val)
                idx += 1

        if not clauses:
            return "", []
        return "WHERE " + " AND ".join(clauses), params

    async def _find_many(
        self, filt: Optional[dict], sort_spec: Optional[Tuple[str, int]] = None
    ) -> List[dict]:
        where_sql, params = self._build_where(filt)
        order_sql = ""
        if sort_spec:
            col = self._map_field(sort_spec[0])
            direction = "DESC" if sort_spec[1] < 0 else "ASC"
            order_sql = f"ORDER BY {col} {direction}"
        sql = f"SELECT * FROM {self.table} {where_sql} {order_sql}".strip()
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)
        return [self._row_to_doc(r) for r in rows]

    def find(self, filt: Optional[dict] = None, projection: Optional[dict] = None) -> PostgresCursor:
        return PostgresCursor(self, filt or {})

    async def find_one(
        self, filt: Optional[dict] = None, sort: Optional[List[Tuple[str, int]]] = None
    ) -> Optional[dict]:
        where_sql, params = self._build_where(filt)
        order_sql = ""
        if sort:
            col = self._map_field(sort[0][0])
            direction = "DESC" if sort[0][1] < 0 else "ASC"
            order_sql = f"ORDER BY {col} {direction}"
        sql = f"SELECT * FROM {self.table} {where_sql} {order_sql} LIMIT 1".strip()
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(sql, *params)
        return self._row_to_doc(row) if row else None

    async def count_documents(self, filt: Optional[dict] = None) -> int:
        where_sql, params = self._build_where(filt)
        sql = f"SELECT COUNT(*) FROM {self.table} {where_sql}".strip()
        async with self.pool.acquire() as conn:
            return int(await conn.fetchval(sql, *params))

    async def insert_one(self, doc: dict) -> SimpleNamespace:
        cols: List[str] = []
        placeholders: List[str] = []
        params: List[Any] = []
        idx = 1
        for field, val in doc.items():
            if field == "_id":
                continue
            col = self._map_field(field)
            cols.append(col)
            if field in self.jsonb_fields:
                placeholders.append(f"${idx}::jsonb")
            else:
                placeholders.append(f"${idx}")
            params.append(self._encode_value(field, val))
            idx += 1

        sql = f"INSERT INTO {self.table} ({', '.join(cols)}) VALUES ({', '.join(placeholders)})"
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(sql, *params)
        except asyncpg.UniqueViolationError as exc:
            raise DuplicateKeyError(str(exc)) from exc

        inserted_id = doc.get("sha256") or doc.get("sessionId") or doc.get("discordUserId")
        return SimpleNamespace(inserted_id=inserted_id)

    def _build_update_parts(
        self, filt: dict, update: dict, upsert: bool
    ) -> Tuple[str, List[Any]]:
        set_map = dict(update.get("$set", {}))
        unset_map = dict(update.get("$unset", {}))
        add_to_set = dict(update.get("$addToSet", {}))
        on_insert = dict(update.get("$setOnInsert", {}))

        # Apply $unset as NULL assignments
        for field in unset_map:
            set_map[field] = None

        if upsert and self.conflict_keys:
            insert_doc: Dict[str, Any] = {}
            for k, v in filt.items():
                if not isinstance(v, dict):
                    insert_doc[k] = v
            insert_doc.update(on_insert)
            insert_doc.update(set_map)
            for k, v in add_to_set.items():
                insert_doc[k] = [v]

            cols: List[str] = []
            placeholders: List[str] = []
            params: List[Any] = []
            idx = 1
            for field, val in insert_doc.items():
                col = self._map_field(field)
                cols.append(col)
                placeholders.append(f"${idx}::jsonb" if field in self.jsonb_fields else f"${idx}")
                params.append(self._encode_value(field, val))
                idx += 1

            conflict_cols = [self._map_field(k) for k in self.conflict_keys]
            update_assignments: List[str] = []
            for field in set_map:
                col = self._map_field(field)
                if col not in conflict_cols:
                    update_assignments.append(f"{col} = EXCLUDED.{col}")
            for field, val in add_to_set.items():
                col = self._map_field(field)
                update_assignments.append(
                    f"{col} = CASE WHEN {self.table}.{col} @> ${idx}::jsonb "
                    f"THEN {self.table}.{col} ELSE {self.table}.{col} || ${idx}::jsonb END"
                )
                params.append(json.dumps([val]))
                idx += 1

            if not update_assignments:
                conflict_sql = "DO NOTHING"
            else:
                conflict_sql = f"DO UPDATE SET {', '.join(update_assignments)}"

            sql = (
                f"INSERT INTO {self.table} ({', '.join(cols)}) "
                f"VALUES ({', '.join(placeholders)}) "
                f"ON CONFLICT ({', '.join(conflict_cols)}) {conflict_sql}"
            )
            return sql, params

        # Standard non-upsert UPDATE
        assignments: List[str] = []
        params = []
        idx = 1
        for field, val in set_map.items():
            col = self._map_field(field)
            if field in self.jsonb_fields:
                assignments.append(f"{col} = ${idx}::jsonb")
            else:
                assignments.append(f"{col} = ${idx}")
            params.append(self._encode_value(field, val))
            idx += 1

        for field, val in add_to_set.items():
            col = self._map_field(field)
            assignments.append(
                f"{col} = CASE WHEN {col} @> ${idx}::jsonb "
                f"THEN {col} ELSE {col} || ${idx}::jsonb END"
            )
            params.append(json.dumps([val]))
            idx += 1

        where_sql, where_params = self._build_where(filt, idx)
        params.extend(where_params)
        sql = f"UPDATE {self.table} SET {', '.join(assignments)} {where_sql}".strip()
        return sql, params

    async def update_one(self, filt: dict, update: dict, upsert: bool = False) -> SimpleNamespace:
        sql, params = self._build_update_parts(filt, update, upsert=upsert)
        try:
            async with self.pool.acquire() as conn:
                status = await conn.execute(sql, *params)
        except asyncpg.UniqueViolationError as exc:
            raise DuplicateKeyError(str(exc)) from exc

        affected = 0
        parts = str(status).split()
        if parts and parts[-1].isdigit():
            affected = int(parts[-1])
        return SimpleNamespace(matched_count=affected)

    async def update_many(self, filt: dict, update: dict) -> SimpleNamespace:
        return await self.update_one(filt, update, upsert=False)

    async def find_one_and_update(
        self, filt: dict, update: dict, upsert: bool = False, return_document: Any = None
    ) -> Optional[dict]:
        await self.update_one(filt, update, upsert=upsert)
        return await self.find_one(filt)

    async def bulk_write(self, ops: Sequence[Any], ordered: bool = False) -> SimpleNamespace:
        if not ops:
            return SimpleNamespace(matched_count=0)
        try:
            async with self.pool.acquire() as conn:
                async with conn.transaction():
                    for op in ops:
                        sql, params = self._build_update_parts(
                            op._filter, op._doc, upsert=bool(op._upsert)
                        )
                        await conn.execute(sql, *params)
        except asyncpg.UniqueViolationError as exc:
            raise DuplicateKeyError(str(exc)) from exc
        return SimpleNamespace(matched_count=len(ops))


class PostgresDatabase:
    """Async PostgreSQL (Supabase Session Pooler + SSL) database backend."""

    def __init__(self, uri: str):
        self.uri = uri.replace("postgres://", "postgresql://", 1) if uri.startswith("postgres://") else uri
        self.pool: Optional[asyncpg.Pool] = None
        self.connected: bool = False
        self._users: Optional[PostgresCollection] = None
        self._stream_sessions: Optional[PostgresCollection] = None
        self._kick_activity: Optional[PostgresCollection] = None
        self._screenshot_proofs: Optional[PostgresCollection] = None
        self._payout_claims: Optional[PostgresCollection] = None
        self._session_summaries: Optional[PostgresCollection] = None

    async def connect(self) -> None:
        ssl_mode = _parse_pg_ssl(self.uri)
        self.pool = await asyncpg.create_pool(
            dsn=self.uri,
            min_size=1,
            max_size=10,
            timeout=15,
            command_timeout=30,
            ssl=ssl_mode,
            statement_cache_size=0,  # Required for Supabase / PgBouncer poolers
        )
        await self._ensure_schema()
        self._init_collections()
        self.connected = True

    async def _ensure_schema(self) -> None:
        ddl = """
        CREATE TABLE IF NOT EXISTS users (
            discord_user_id TEXT PRIMARY KEY,
            discord_tag TEXT NOT NULL DEFAULT '',
            kick_username TEXT,
            kick_username_lower TEXT UNIQUE,
            usdt_polygon TEXT,
            usdt_polygon_lower TEXT UNIQUE,
            c_wallet TEXT,
            c_wallet_lower TEXT UNIQUE,
            payout_id TEXT,
            alt_suspect BOOLEAN NOT NULL DEFAULT FALSE,
            ineligible BOOLEAN NOT NULL DEFAULT FALSE,
            ineligible_reason TEXT,
            flagged_with_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
            flagged_at TIMESTAMPTZ,
            message_count INTEGER NOT NULL DEFAULT 0,
            watch_minutes INTEGER NOT NULL DEFAULT 0,
            first_message_at TIMESTAMPTZ,
            last_message_at TIMESTAMPTZ,
            active_session_id TEXT,
            kick_message_count INTEGER NOT NULL DEFAULT 0,
            kick_active_span_minutes DOUBLE PRECISION NOT NULL DEFAULT 0,
            kick_first_seen_at TIMESTAMPTZ,
            kick_last_seen_at TIMESTAMPTZ
        );
        CREATE INDEX IF NOT EXISTS idx_users_active_session ON users (active_session_id);

        CREATE TABLE IF NOT EXISTS stream_sessions (
            session_id TEXT PRIMARY KEY,
            code TEXT,
            started_at TIMESTAMPTZ NOT NULL,
            ended_at TIMESTAMPTZ,
            started_by TEXT NOT NULL,
            active BOOLEAN NOT NULL DEFAULT TRUE
        );
        CREATE INDEX IF NOT EXISTS idx_stream_sessions_active ON stream_sessions (active);

        CREATE TABLE IF NOT EXISTS kick_activity (
            session_id TEXT NOT NULL,
            kick_username_lower TEXT NOT NULL,
            message_count INTEGER NOT NULL DEFAULT 0,
            first_seen_ts DOUBLE PRECISION,
            last_seen_ts DOUBLE PRECISION,
            active_span_minutes DOUBLE PRECISION NOT NULL DEFAULT 0,
            recent_timestamps JSONB NOT NULL DEFAULT '[]'::jsonb,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (session_id, kick_username_lower)
        );

        CREATE TABLE IF NOT EXISTS screenshot_proofs (
            sha256 TEXT PRIMARY KEY,
            dhash TEXT NOT NULL,
            ahash TEXT NOT NULL,
            discord_user_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            channel_id TEXT NOT NULL DEFAULT '',
            message_id TEXT NOT NULL DEFAULT '',
            passed BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_proofs_dhash ON screenshot_proofs (dhash);
        CREATE INDEX IF NOT EXISTS idx_proofs_ahash ON screenshot_proofs (ahash);

        CREATE TABLE IF NOT EXISTS payout_claims (
            session_id TEXT NOT NULL,
            session_code TEXT,
            discord_user_id TEXT NOT NULL,
            kick_username TEXT NOT NULL,
            usdt_polygon TEXT,
            c_wallet TEXT,
            kick_message_count INTEGER NOT NULL DEFAULT 0,
            kick_active_span_minutes DOUBLE PRECISION NOT NULL DEFAULT 0,
            proof_message_id TEXT NOT NULL,
            proof_url TEXT NOT NULL DEFAULT '',
            sha256 TEXT NOT NULL,
            paid BOOLEAN NOT NULL DEFAULT FALSE,
            verified_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (session_id, discord_user_id)
        );

        CREATE TABLE IF NOT EXISTS session_summaries (
            session_id TEXT PRIMARY KEY,
            code TEXT,
            started_at TIMESTAMPTZ,
            ended_at TIMESTAMPTZ,
            ended_by TEXT,
            total_kick_viewers INTEGER NOT NULL DEFAULT 0,
            total_kick_messages INTEGER NOT NULL DEFAULT 0,
            eligible_kick_viewers INTEGER NOT NULL DEFAULT 0,
            total_discord_chatters INTEGER NOT NULL DEFAULT 0,
            total_verified_claims INTEGER NOT NULL DEFAULT 0,
            top_leaderboard JSONB NOT NULL DEFAULT '[]'::jsonb
        );
        """
        async with self.pool.acquire() as conn:
            await conn.execute(ddl)

    def _init_collections(self) -> None:
        users_map = {
            "discordUserId": "discord_user_id",
            "discordTag": "discord_tag",
            "kickUsername": "kick_username",
            "kickUsernameLower": "kick_username_lower",
            "payways.USDT_POLYGON": "usdt_polygon",
            "usdtPolygon": "usdt_polygon",
            "usdtPolygonLower": "usdt_polygon_lower",
            "payways.C_WALLET": "c_wallet",
            "cWallet": "c_wallet",
            "cWalletLower": "c_wallet_lower",
            "payoutId": "payout_id",
            "altSuspect": "alt_suspect",
            "ineligible": "ineligible",
            "ineligibleReason": "ineligible_reason",
            "flaggedWithIds": "flagged_with_ids",
            "flaggedAt": "flagged_at",
            "messageCount": "message_count",
            "watchMinutes": "watch_minutes",
            "firstMessageAt": "first_message_at",
            "lastMessageAt": "last_message_at",
            "activeSessionId": "active_session_id",
            "kickMessageCount": "kick_message_count",
            "kickActiveSpanMinutes": "kick_active_span_minutes",
            "kickFirstSeenAt": "kick_first_seen_at",
            "kickLastSeenAt": "kick_last_seen_at",
        }
        users_rev = {
            "discord_user_id": "discordUserId",
            "discord_tag": "discordTag",
            "kick_username": "kickUsername",
            "kick_username_lower": "kickUsernameLower",
            "usdt_polygon": "usdtPolygon",
            "usdt_polygon_lower": "usdtPolygonLower",
            "c_wallet": "cWallet",
            "c_wallet_lower": "cWalletLower",
            "payout_id": "payoutId",
            "alt_suspect": "altSuspect",
            "ineligible": "ineligible",
            "ineligible_reason": "ineligibleReason",
            "flagged_with_ids": "flaggedWithIds",
            "flagged_at": "flaggedAt",
            "message_count": "messageCount",
            "watch_minutes": "watchMinutes",
            "first_message_at": "firstMessageAt",
            "last_message_at": "lastMessageAt",
            "active_session_id": "activeSessionId",
            "kick_message_count": "kickMessageCount",
            "kick_active_span_minutes": "kickActiveSpanMinutes",
            "kick_first_seen_at": "kickFirstSeenAt",
            "kick_last_seen_at": "kickLastSeenAt",
        }
        self._users = PostgresCollection(
            self.pool,
            "users",
            users_map,
            users_rev,
            jsonb_fields=("flaggedWithIds",),
            conflict_keys=("discordUserId",),
            nested_payways=True,
        )

        sess_map = {
            "sessionId": "session_id",
            "code": "code",
            "startedAt": "started_at",
            "endedAt": "ended_at",
            "startedBy": "started_by",
            "active": "active",
        }
        self._stream_sessions = PostgresCollection(
            self.pool,
            "stream_sessions",
            sess_map,
            {v: k for k, v in sess_map.items()},
            conflict_keys=("sessionId",),
        )

        kick_map = {
            "sessionId": "session_id",
            "kickUsernameLower": "kick_username_lower",
            "messageCount": "message_count",
            "firstSeenTs": "first_seen_ts",
            "lastSeenTs": "last_seen_ts",
            "activeSpanMinutes": "active_span_minutes",
            "recentTimestamps": "recent_timestamps",
            "updatedAt": "updated_at",
        }
        self._kick_activity = PostgresCollection(
            self.pool,
            "kick_activity",
            kick_map,
            {v: k for k, v in kick_map.items()},
            jsonb_fields=("recentTimestamps",),
            conflict_keys=("sessionId", "kickUsernameLower"),
        )

        proof_map = {
            "sha256": "sha256",
            "dhash": "dhash",
            "ahash": "ahash",
            "discordUserId": "discord_user_id",
            "sessionId": "session_id",
            "channelId": "channel_id",
            "messageId": "message_id",
            "passed": "passed",
            "createdAt": "created_at",
        }
        self._screenshot_proofs = PostgresCollection(
            self.pool,
            "screenshot_proofs",
            proof_map,
            {v: k for k, v in proof_map.items()},
            conflict_keys=("sha256",),
        )

        claim_map = {
            "sessionId": "session_id",
            "sessionCode": "session_code",
            "discordUserId": "discord_user_id",
            "kickUsername": "kick_username",
            "usdtPolygon": "usdt_polygon",
            "cWallet": "c_wallet",
            "kickMessageCount": "kick_message_count",
            "kickActiveSpanMinutes": "kick_active_span_minutes",
            "proofMessageId": "proof_message_id",
            "proofUrl": "proof_url",
            "sha256": "sha256",
            "paid": "paid",
            "verifiedAt": "verified_at",
        }
        self._payout_claims = PostgresCollection(
            self.pool,
            "payout_claims",
            claim_map,
            {v: k for k, v in claim_map.items()},
            conflict_keys=("sessionId", "discordUserId"),
        )

        sum_map = {
            "sessionId": "session_id",
            "code": "code",
            "startedAt": "started_at",
            "endedAt": "ended_at",
            "endedBy": "ended_by",
            "totalKickViewers": "total_kick_viewers",
            "totalKickMessages": "total_kick_messages",
            "eligibleKickViewers": "eligible_kick_viewers",
            "totalDiscordChatters": "total_discord_chatters",
            "totalVerifiedClaims": "total_verified_claims",
            "topLeaderboard": "top_leaderboard",
        }
        self._session_summaries = PostgresCollection(
            self.pool,
            "session_summaries",
            sum_map,
            {v: k for k, v in sum_map.items()},
            jsonb_fields=("topLeaderboard",),
            conflict_keys=("sessionId",),
        )

    @property
    def users(self):
        return self._users

    @property
    def stream_sessions(self):
        return self._stream_sessions

    @property
    def kick_activity(self):
        return self._kick_activity

    @property
    def screenshot_proofs(self):
        return self._screenshot_proofs

    @property
    def payout_claims(self):
        return self._payout_claims

    @property
    def session_summaries(self):
        return self._session_summaries

    async def close(self) -> None:
        if self.pool is not None:
            await self.pool.close()
        self.connected = False


class MongoDatabase:
    """Async MongoDB wrapper enforcing strict global uniqueness across Discord, Kick, USDT_POLYGON, and C_WALLET."""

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
                    [("usdtPolygonLower", ASCENDING)],
                    unique=True,
                    partialFilterExpression={"usdtPolygonLower": {"$type": "string"}},
                ),
                IndexModel(
                    [("cWalletLower", ASCENDING)],
                    unique=True,
                    partialFilterExpression={"cWalletLower": {"$type": "string"}},
                ),
                IndexModel([("activeSessionId", ASCENDING)]),
                IndexModel([("altSuspect", ASCENDING)]),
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


Database = MongoDatabase


def create_database(uri: str):
    cleaned = (uri or "").strip().lower()
    if cleaned.startswith(("postgresql://", "postgres://")):
        return PostgresDatabase(uri)
    if cleaned.startswith(("mongodb://", "mongodb+srv://")):
        return MongoDatabase(uri)
    raise ValueError(
        "Unsupported DATABASE_URL scheme. Expected 'postgresql://', 'postgres://', 'mongodb://', or 'mongodb+srv://'."
    )
