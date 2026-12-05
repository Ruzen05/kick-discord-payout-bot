import os
from dataclasses import dataclass, field
from typing import Set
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
    admin_log_channel_id: int
    ticket_category_id: int = 0
    proof_channel_id: int = 0
    tracked_channel_ids: Set[int] = field(default_factory=set)
    staff_role_id: int = 0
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
    payout_amount_label: str = "₹50"


def load_config(validate: bool = True) -> BotConfig:
    load_dotenv()

    discord_token = os.getenv("DISCORD_TOKEN", "").strip()
    db_uri = (os.getenv("MONGO_URI") or os.getenv("DATABASE_URL") or "").strip()
    kick_channel_slug = os.getenv("KICK_CHANNEL_SLUG", "").strip().lower()

    admin_log_channel_id = _parse_int("ADMIN_LOG_CHANNEL_ID", 0, minimum=0) or _parse_int(
        "PAYOUT_LOG_CHANNEL_ID", 0, minimum=0
    )
    ticket_category_id = _parse_int("TICKET_CATEGORY_ID", 0, minimum=0)
    proof_channel_id = _parse_int("PROOF_CHANNEL_ID", 0, minimum=0)
    staff_role_id = _parse_int("STAFF_ROLE_ID", 0, minimum=0) or _parse_int(
        "MOD_ROLE_ID", 0, minimum=0
    )

    cfg = BotConfig(
        discord_token=discord_token,
        db_uri=db_uri,
        kick_channel_slug=kick_channel_slug,
        admin_log_channel_id=admin_log_channel_id,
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
        payout_amount_label=os.getenv("PAYOUT_AMOUNT_LABEL", "₹50").strip() or "₹50",
    )

    if validate:
        missing = []
        if not cfg.discord_token:
            missing.append("DISCORD_TOKEN")
        if not cfg.db_uri:
            missing.append("MONGO_URI (or DATABASE_URL)")
        if not cfg.kick_channel_slug:
            missing.append("KICK_CHANNEL_SLUG")
        if not cfg.admin_log_channel_id:
            missing.append("ADMIN_LOG_CHANNEL_ID")
        if missing:
            raise ValueError(f"Missing required environment variables: {', '.join(missing)}")

    return cfg
