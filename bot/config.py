import os
from dataclasses import dataclass, field
from typing import Optional, Set
from dotenv import load_dotenv


def _parse_int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val >= minimum else default
    except ValueError:
        return default


def _parse_optional_int(name: str) -> Optional[int]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        val = int(raw)
        return val if val > 0 else None
    except ValueError:
        return None


def _parse_id_set(raw: str) -> Set[int]:
    result: Set[int] = set()
    for part in (raw or "").split(","):
        cleaned = part.strip()
        if cleaned.isdigit():
            result.add(int(cleaned))
    return result


@dataclass(frozen=True)
class BotConfig:
    discord_token: str
    db_uri: str
    kick_channel_slug: str
    payout_log_channel_id: Optional[int] = None
    ticket_category_id: Optional[int] = None
    proof_channel_id: Optional[int] = None
    tracked_channel_ids: Set[int] = field(default_factory=set)
    staff_role_id: Optional[int] = None
    command_prefix: str = ","
    port: int = 8080
    flush_interval_seconds: int = 30
    min_messages: int = 100
    min_spread_minutes: int = 45
    duplicate_hash_threshold: int = 6
    burst_window_seconds: int = 60
    burst_max_messages: int = 25
    watch_gap_cap_minutes: int = 5
    max_image_bytes: int = 10 * 1024 * 1024


def load_config(validate: bool = True) -> BotConfig:
    load_dotenv()

    discord_token = os.getenv("DISCORD_TOKEN", "").strip()
    db_uri = (os.getenv("DATABASE_URL") or os.getenv("MONGO_URI") or "").strip()
    kick_channel_slug = os.getenv("KICK_CHANNEL_SLUG", "").strip().lower()

    payout_log_channel_id = _parse_optional_int("PAYOUT_LOG_CHANNEL_ID") or _parse_optional_int(
        "ADMIN_LOG_CHANNEL_ID"
    )
    ticket_category_id = _parse_optional_int("TICKET_CATEGORY_ID")
    proof_channel_id = _parse_optional_int("PROOF_CHANNEL_ID")
    staff_role_id = _parse_optional_int("STAFF_ROLE_ID") or _parse_optional_int("MOD_ROLE_ID")

    cfg = BotConfig(
        discord_token=discord_token,
        db_uri=db_uri,
        kick_channel_slug=kick_channel_slug,
        payout_log_channel_id=payout_log_channel_id,
        ticket_category_id=ticket_category_id,
        proof_channel_id=proof_channel_id,
        tracked_channel_ids=_parse_id_set(os.getenv("TRACKED_CHANNEL_IDS", "")),
        staff_role_id=staff_role_id,
        command_prefix=os.getenv("COMMAND_PREFIX", ",").strip() or ",",
        port=_parse_int("PORT", 8080, minimum=1),
        flush_interval_seconds=_parse_int("FLUSH_INTERVAL_SECONDS", 30, minimum=5),
        min_messages=_parse_int("MIN_MESSAGES", 100, minimum=1),
        min_spread_minutes=_parse_int("MIN_SPREAD_MINUTES", 45, minimum=1),
        duplicate_hash_threshold=_parse_int("DUPLICATE_HASH_THRESHOLD", 6, minimum=0),
        burst_window_seconds=_parse_int("BURST_WINDOW_SECONDS", 60, minimum=5),
        burst_max_messages=_parse_int("BURST_MAX_MESSAGES", 25, minimum=5),
        watch_gap_cap_minutes=_parse_int("WATCH_GAP_CAP_MINUTES", 5, minimum=1),
        max_image_bytes=_parse_int("MAX_IMAGE_BYTES", 10 * 1024 * 1024, minimum=1024),
    )

    if validate:
        missing = []
        if not cfg.discord_token:
            missing.append("DISCORD_TOKEN")
        if not cfg.db_uri:
            missing.append("DATABASE_URL (or MONGO_URI)")
        if not cfg.kick_channel_slug:
            missing.append("KICK_CHANNEL_SLUG")
        if missing:
            raise ValueError(f"Missing required environment variables: {', '.join(missing)}")

        if cfg.payout_log_channel_id is None:
            print(
                "[Config] Warning: PAYOUT_LOG_CHANNEL_ID is not set. "
                "Anti-alt alerts and payout logs will only be printed to console."
            )

    return cfg
