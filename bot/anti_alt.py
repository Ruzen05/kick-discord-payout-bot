import re
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, Optional

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

KICK_USERNAME_RE = re.compile(r"^[a-zA-Z0-9_-]{2,30}$")


def normalize_kick_username(raw: str) -> Optional[Dict[str, str]]:
    cleaned = (raw or "").strip().lstrip("@")
    if not KICK_USERNAME_RE.match(cleaned):
        return None
    return {"display": cleaned, "lower": cleaned.lower()}


def normalize_payout_id(raw: str) -> Optional[Dict[str, str]]:
    cleaned = (raw or "").strip()
    if len(cleaned) < 3 or len(cleaned) > 100 or any(ch.isspace() for ch in cleaned):
        return None
    return {"display": cleaned, "lower": cleaned.lower()}


async def flag_both_accounts(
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
    reason = f'Anti-alt conflict on {field_label}: "{value_display}" ({offender_id} vs {owner_id})'

    await users_col.update_one(
        {"discordUserId": offender_id},
        {
            "$set": {
                "discordTag": offender_tag,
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
    if current_user and current_user.get("ineligible"):
        return {
            "ok": False,
            "code": "INELIGIBLE",
            "message": f"Your account is marked **ineligible** ({current_user.get('ineligibleReason') or 'flagged'}).",
        }

    if current_user and current_user.get("kickUsernameLower"):
        if current_user["kickUsernameLower"] != parsed["lower"]:
            return {
                "ok": False,
                "code": "ALREADY_LOCKED",
                "message": f"Your Discord account is already locked to Kick username `{current_user['kickUsername']}`. Ask a mod to unlink it first.",
            }
        return {"ok": True, "already_linked": True, "kick_username": current_user["kickUsername"]}

    conflict = await users_col.find_one(
        {"kickUsernameLower": parsed["lower"], "discordUserId": {"$ne": discord_user_id}}
    )
    if conflict:
        await flag_both_accounts(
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
                f"Submission blocked: Kick username `{parsed['display']}` is already tied to another Discord account. "
                "Both Discord accounts have been flagged and marked **ineligible**."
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
                "$setOnInsert": {"discordUserId": discord_user_id, "ineligible": False},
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
            await flag_both_accounts(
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
                f"Submission blocked: Kick username `{parsed['display']}` is already tied to another Discord account. "
                "Both Discord accounts have been flagged and marked **ineligible**."
            ),
        }


async def link_payout_id(
    discord_user_id: str,
    discord_tag: str,
    raw_payout_id: str,
    users_col: Any,
    telemetry_cache: Any = None,
    alert_fn: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
) -> Dict[str, Any]:
    parsed = normalize_payout_id(raw_payout_id)
    if not parsed:
        return {
            "ok": False,
            "code": "INVALID_FORMAT",
            "message": "Invalid payout ID. Must be 3-100 characters with no spaces (e.g. `name@upi`).",
        }

    current_user = await users_col.find_one({"discordUserId": discord_user_id})
    if current_user and current_user.get("ineligible"):
        return {
            "ok": False,
            "code": "INELIGIBLE",
            "message": f"Your account is marked **ineligible** ({current_user.get('ineligibleReason') or 'flagged'}).",
        }

    if current_user and current_user.get("payoutIdLower"):
        if current_user["payoutIdLower"] != parsed["lower"]:
            return {
                "ok": False,
                "code": "ALREADY_LOCKED",
                "message": f"Your Discord account is already locked to a payout ID (`{current_user['payoutId']}`). Ask a mod to unlink it first.",
            }
        return {"ok": True, "already_linked": True, "payout_id": current_user["payoutId"]}

    conflict = await users_col.find_one(
        {"payoutIdLower": parsed["lower"], "discordUserId": {"$ne": discord_user_id}}
    )
    if conflict:
        await flag_both_accounts(
            users_col=users_col,
            telemetry_cache=telemetry_cache,
            offender_id=discord_user_id,
            offender_tag=discord_tag,
            owner_id=conflict["discordUserId"],
            field_label="Payout ID",
            value_display=parsed["display"],
            alert_fn=alert_fn,
        )
        return {
            "ok": False,
            "code": "ALT_CONFLICT",
            "conflict_owner_id": conflict["discordUserId"],
            "message": (
                f"Submission blocked: Payout ID `{parsed['display']}` is already tied to another Discord account. "
                "Both Discord accounts have been flagged and marked **ineligible**."
            ),
        }

    try:
        updated = await users_col.find_one_and_update(
            {"discordUserId": discord_user_id},
            {
                "$set": {
                    "discordTag": discord_tag,
                    "payoutId": parsed["display"],
                    "payoutIdLower": parsed["lower"],
                },
                "$setOnInsert": {"discordUserId": discord_user_id, "ineligible": False},
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        if telemetry_cache:
            telemetry_cache.sync_identity(
                discord_user_id, payout_id=updated["payoutId"], discord_tag=discord_tag
            )
        return {"ok": True, "already_linked": False, "payout_id": updated["payoutId"]}
    except DuplicateKeyError:
        race_owner = await users_col.find_one(
            {"payoutIdLower": parsed["lower"], "discordUserId": {"$ne": discord_user_id}}
        )
        if race_owner:
            await flag_both_accounts(
                users_col=users_col,
                telemetry_cache=telemetry_cache,
                offender_id=discord_user_id,
                offender_tag=discord_tag,
                owner_id=race_owner["discordUserId"],
                field_label="Payout ID",
                value_display=parsed["display"],
                alert_fn=alert_fn,
            )
        return {
            "ok": False,
            "code": "ALT_CONFLICT",
            "conflict_owner_id": race_owner["discordUserId"] if race_owner else None,
            "message": (
                f"Submission blocked: Payout ID `{parsed['display']}` is already tied to another Discord account. "
                "Both Discord accounts have been flagged and marked **ineligible**."
            ),
        }
