import re
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, Optional

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

KICK_USERNAME_RE = re.compile(r"^[a-zA-Z0-9_-]{2,30}$")
EVM_ADDRESS_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")


def normalize_kick_username(raw: str) -> Optional[Dict[str, str]]:
    cleaned = (raw or "").strip().lstrip("@")
    if not KICK_USERNAME_RE.match(cleaned):
        return None
    return {"display": cleaned, "lower": cleaned.lower()}


def normalize_usdt_polygon(raw: str) -> Optional[Dict[str, str]]:
    cleaned = (raw or "").strip()
    if not EVM_ADDRESS_RE.match(cleaned):
        return None
    return {"display": cleaned, "lower": cleaned.lower()}


def normalize_c_wallet(raw: str) -> Optional[Dict[str, str]]:
    cleaned = (raw or "").strip()
    if len(cleaned) < 2 or len(cleaned) > 120 or any(ch.isspace() for ch in cleaned):
        return None
    return {"display": cleaned, "lower": cleaned.lower()}


def mask_wallet_string(value: Optional[str]) -> str:
    if not value:
        return "Not set"
    s = str(value).strip()
    if len(s) <= 8:
        return f"{s[:2]}***" if len(s) > 2 else "***"
    return f"{s[:6]}...{s[-4:]}"


def format_payways_summary(user_doc: Optional[dict], masked: bool = True) -> str:
    if not user_doc:
        return "No payout methods saved."
    payways = user_doc.get("payways") or {}
    usdt_polygon = payways.get("USDT_POLYGON")
    c_wallet = payways.get("C_WALLET")

    lines = []
    if usdt_polygon:
        val = mask_wallet_string(usdt_polygon) if masked else usdt_polygon
        lines.append(f"**USDT_POLYGON:** `{val}`")
    if c_wallet:
        val = mask_wallet_string(c_wallet) if masked else c_wallet
        lines.append(f"**C_WALLET:** `{val}`")

    return "\n".join(lines) if lines else "No payout methods saved."


async def flag_alt_suspects(
    users_col: Any,
    telemetry_cache: Any,
    offender_id: str,
    offender_tag: str,
    owner_id: str,
    field_label: str,
    value_display: str,
    alert_fn: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
) -> None:
    now = datetime.now(timezone.utc)
    reason = f'Alt-suspect conflict on {field_label}: "{value_display}" ({offender_id} vs {owner_id})'

    await users_col.update_one(
        {"discordUserId": offender_id},
        {
            "$set": {
                "discordTag": offender_tag,
                "altSuspect": True,
                "ineligible": True,
                "ineligibleReason": reason,
                "flaggedAt": now,
            },
            "$addToSet": {"flaggedWithIds": owner_id},
            "$setOnInsert": {"discordUserId": offender_id},
        },
        upsert=True,
    )
    await users_col.update_one(
        {"discordUserId": owner_id},
        {
            "$set": {
                "altSuspect": True,
                "ineligible": True,
                "ineligibleReason": reason,
                "flaggedAt": now,
            },
            "$addToSet": {"flaggedWithIds": offender_id},
        },
    )

    if telemetry_cache:
        telemetry_cache.sync_identity(
            offender_id, ineligible=True, ineligible_reason=reason, discord_tag=offender_tag
        )
        telemetry_cache.sync_identity(owner_id, ineligible=True, ineligible_reason=reason)

    if alert_fn:
        await alert_fn(
            {
                "offender_id": offender_id,
                "owner_id": owner_id,
                "field_label": field_label,
                "value_display": value_display,
                "reason": reason,
            }
        )


async def link_kick_username(
    discord_user_id: str,
    discord_tag: str,
    raw_kick_username: str,
    users_col: Any,
    telemetry_cache: Any = None,
    alert_fn: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
) -> Dict[str, Any]:
    parsed = normalize_kick_username(raw_kick_username)
    if not parsed:
        return {
            "ok": False,
            "code": "INVALID_FORMAT",
            "message": "Invalid Kick username. Use 2-30 characters (`a-z`, `0-9`, `_`, `-`).",
        }

    current_user = await users_col.find_one({"discordUserId": discord_user_id})
    if current_user and (current_user.get("ineligible") or current_user.get("altSuspect")):
        return {
            "ok": False,
            "code": "INELIGIBLE",
            "message": f"Your account is flagged as an alt-suspect / ineligible ({current_user.get('ineligibleReason') or 'flagged'}).",
        }

    if current_user and current_user.get("kickUsernameLower"):
        if current_user["kickUsernameLower"] != parsed["lower"]:
            return {
                "ok": False,
                "code": "ALREADY_LOCKED",
                "message": (
                    f"Your Discord account is already locked 1-to-1 to Kick username `{current_user['kickUsername']}`. "
                    "Changes require staff approval (`,unlinkkick @user`)."
                ),
            }
        return {
            "ok": True,
            "already_linked": True,
            "kick_username": current_user["kickUsername"],
        }

    conflict = await users_col.find_one(
        {"kickUsernameLower": parsed["lower"], "discordUserId": {"$ne": discord_user_id}}
    )
    if conflict:
        await flag_alt_suspects(
            users_col=users_col,
            telemetry_cache=telemetry_cache,
            offender_id=discord_user_id,
            offender_tag=discord_tag,
            owner_id=conflict["discordUserId"],
            field_label="Kick username",
            value_display=parsed["display"],
            alert_fn=alert_fn,
        )
        return {
            "ok": False,
            "code": "ALT_CONFLICT",
            "conflict_owner_id": conflict["discordUserId"],
            "message": (
                f"Blocked: Kick username `{parsed['display']}` is already linked to another Discord account. "
                "Both accounts have been flagged as alt-suspects."
            ),
        }

    try:
        updated = await users_col.find_one_and_update(
            {"discordUserId": discord_user_id},
            {
                "$set": {
                    "discordTag": discord_tag,
                    "kickUsername": parsed["display"],
                    "kickUsernameLower": parsed["lower"],
                },
                "$setOnInsert": {
                    "discordUserId": discord_user_id,
                    "ineligible": False,
                    "altSuspect": False,
                },
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        if telemetry_cache:
            telemetry_cache.sync_identity(
                discord_user_id, kick_username=updated["kickUsername"], discord_tag=discord_tag
            )
        return {"ok": True, "already_linked": False, "kick_username": updated["kickUsername"]}
    except DuplicateKeyError:
        race_owner = await users_col.find_one(
            {"kickUsernameLower": parsed["lower"], "discordUserId": {"$ne": discord_user_id}}
        )
        if race_owner:
            await flag_alt_suspects(
                users_col=users_col,
                telemetry_cache=telemetry_cache,
                offender_id=discord_user_id,
                offender_tag=discord_tag,
                owner_id=race_owner["discordUserId"],
                field_label="Kick username",
                value_display=parsed["display"],
                alert_fn=alert_fn,
            )
        return {
            "ok": False,
            "code": "ALT_CONFLICT",
            "conflict_owner_id": race_owner["discordUserId"] if race_owner else None,
            "message": (
                f"Blocked: Kick username `{parsed['display']}` is already linked to another Discord account. "
                "Both accounts have been flagged as alt-suspects."
            ),
        }


async def save_payway(
    discord_user_id: str,
    discord_tag: str,
    method_type: str,
    raw_value: str,
    users_col: Any,
    telemetry_cache: Any = None,
    alert_fn: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
) -> Dict[str, Any]:
    """
    Save USDT_POLYGON or C_WALLET under strict global uniqueness.
    If used by another Discord user, reject save, flag BOTH accounts as alt-suspects,
    and alert PAYOUT_LOG_CHANNEL_ID.
    """
    if method_type == "USDT_POLYGON":
        parsed = normalize_usdt_polygon(raw_value)
        if not parsed:
            return {
                "ok": False,
                "code": "INVALID_FORMAT",
                "message": "Invalid `USDT_POLYGON` address. Must match EVM format `0x` + 40 hex characters.",
            }
        payway_path, index_field, label = "payways.USDT_POLYGON", "usdtPolygonLower", "USDT_POLYGON"
    elif method_type == "C_WALLET":
        parsed = normalize_c_wallet(raw_value)
        if not parsed:
            return {
                "ok": False,
                "code": "INVALID_FORMAT",
                "message": "Invalid `C_WALLET` ID/address. Must be 2-120 characters with no spaces.",
            }
        payway_path, index_field, label = "payways.C_WALLET", "cWalletLower", "C_WALLET"
    else:
        return {"ok": False, "code": "INVALID_TYPE", "message": "Unsupported payout method type."}

    conflict = await users_col.find_one(
        {index_field: parsed["lower"], "discordUserId": {"$ne": discord_user_id}}
    )
    if conflict:
        await flag_alt_suspects(
            users_col=users_col,
            telemetry_cache=telemetry_cache,
            offender_id=discord_user_id,
            offender_tag=discord_tag,
            owner_id=conflict["discordUserId"],
            field_label=label,
            value_display=parsed["display"],
            alert_fn=alert_fn,
        )
        return {
            "ok": False,
            "code": "ALT_CONFLICT",
            "conflict_owner_id": conflict["discordUserId"],
            "message": (
                f"Rejected: That **{label}** address/ID is already registered to another Discord user. "
                "Both accounts have been flagged as alt-suspects and logged to staff."
            ),
        }

    try:
        await users_col.find_one_and_update(
            {"discordUserId": discord_user_id},
            {
                "$set": {
                    "discordTag": discord_tag,
                    payway_path: parsed["display"],
                    index_field: parsed["lower"],
                },
                "$setOnInsert": {
                    "discordUserId": discord_user_id,
                    "ineligible": False,
                    "altSuspect": False,
                },
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        if telemetry_cache:
            telemetry_cache.sync_identity(
                discord_user_id, payout_id=parsed["display"], discord_tag=discord_tag
            )
        return {"ok": True, "label": label, "value": parsed["display"]}
    except DuplicateKeyError:
        race_owner = await users_col.find_one(
            {index_field: parsed["lower"], "discordUserId": {"$ne": discord_user_id}}
        )
        if race_owner:
            await flag_alt_suspects(
                users_col=users_col,
                telemetry_cache=telemetry_cache,
                offender_id=discord_user_id,
                offender_tag=discord_tag,
                owner_id=race_owner["discordUserId"],
                field_label=label,
                value_display=parsed["display"],
                alert_fn=alert_fn,
            )
        return {
            "ok": False,
            "code": "ALT_CONFLICT",
            "conflict_owner_id": race_owner["discordUserId"] if race_owner else None,
            "message": (
                f"Rejected: That **{label}** address/ID is already registered to another Discord user. "
                "Both accounts have been flagged as alt-suspects and logged to staff."
            ),
        }


async def remove_payway(
    discord_user_id: str,
    method_type: str,
    users_col: Any,
    telemetry_cache: Any = None,
) -> Dict[str, Any]:
    if method_type == "USDT_POLYGON":
        payway_path, index_field, label = "payways.USDT_POLYGON", "usdtPolygonLower", "USDT_POLYGON"
    elif method_type == "C_WALLET":
        payway_path, index_field, label = "payways.C_WALLET", "cWalletLower", "C_WALLET"
    else:
        return {"ok": False, "message": "Invalid payout method."}

    await users_col.update_one(
        {"discordUserId": discord_user_id}, {"$unset": {payway_path: "", index_field: ""}}
    )
    if telemetry_cache:
        telemetry_cache.sync_identity(discord_user_id, payout_id=None)

    return {"ok": True, "label": label}
