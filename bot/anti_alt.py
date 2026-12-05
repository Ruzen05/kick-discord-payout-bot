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


def normalize_upi(raw: str) -> Optional[Dict[str, str]]:
    cleaned = (raw or "").strip()
    if len(cleaned) < 4 or len(cleaned) > 100 or "@" not in cleaned or any(c.isspace() for c in cleaned):
        return None
    return {"display": cleaned, "lower": cleaned.lower()}


def normalize_bank(account_holder: str, account_number: str, ifsc: str) -> Optional[Dict[str, str]]:
    holder = re.sub(r"\s+", " ", (account_holder or "").strip())
    acct = re.sub(r"\s+", "", (account_number or "").strip())
    code = re.sub(r"\s+", "", (ifsc or "").strip()).upper()
    if len(holder) < 2 or len(acct) < 6 or len(code) < 4:
        return None
    display = f"{holder} | Acct: {acct} | IFSC: {code}"
    key_lower = f"{acct.lower()}|{code.lower()}"
    return {"display": display, "lower": key_lower}


def normalize_crypto(network: str, address: str) -> Optional[Dict[str, str]]:
    net = re.sub(r"\s+", " ", (network or "").strip())
    addr = (address or "").strip()
    if len(net) < 2 or len(addr) < 6 or any(c.isspace() for c in addr):
        return None
    display = f"{net}: {addr}"
    return {"display": display, "lower": addr.lower()}


def mask_secret_string(value: Optional[str]) -> str:
    if not value:
        return "Not set"
    s = str(value).strip()
    if len(s) <= 6:
        return "***"
    return f"{s[:3]}***{s[-3:]}"


def format_payways_summary(user_doc: Optional[dict], masked: bool = True) -> str:
    if not user_doc:
        return "No payment methods saved."
    payways = user_doc.get("payways") or {}
    upi = payways.get("upi") or user_doc.get("payoutId")
    bank = payways.get("bank")
    crypto = payways.get("crypto")

    lines = []
    if upi:
        lines.append(f"**UPI:** `{mask_secret_string(upi) if masked else upi}`")
    if bank:
        lines.append(f"**Bank:** `{mask_secret_string(bank) if masked else bank}`")
    if crypto:
        lines.append(f"**Crypto:** `{mask_secret_string(crypto) if masked else crypto}`")

    return "\n".join(lines) if lines else "No payment methods saved."


async def flag_conflict(
    users_col: Any,
    telemetry_cache: Any,
    offender_id: str,
    offender_tag: str,
    owner_id: str,
    field_label: str,
    value_display: str,
    mark_ineligible: bool = True,
    alert_fn: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
) -> None:
    now = datetime.now(timezone.utc)
    reason = f'Anti-alt conflict on {field_label}: "{value_display}" ({offender_id} vs {owner_id})'

    if mark_ineligible:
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
            "message": f"Your account is flagged **ineligible** ({current_user.get('ineligibleReason') or 'alt conflict'}).",
        }

    if current_user and current_user.get("kickUsernameLower"):
        if current_user["kickUsernameLower"] != parsed["lower"]:
            return {
                "ok": False,
                "code": "ALREADY_LOCKED",
                "message": (
                    f"Your Discord account is already linked 1-to-1 to Kick username `{current_user['kickUsername']}`. "
                    "Changes require admin approval (ask staff to run `,unlinkkick @user`)."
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
        await flag_conflict(
            users_col=users_col,
            telemetry_cache=telemetry_cache,
            offender_id=discord_user_id,
            offender_tag=discord_tag,
            owner_id=conflict["discordUserId"],
            field_label="Kick username",
            value_display=parsed["display"],
            mark_ineligible=True,
            alert_fn=alert_fn,
        )
        return {
            "ok": False,
            "code": "ALT_CONFLICT",
            "conflict_owner_id": conflict["discordUserId"],
            "message": (
                f"Blocked: Kick username `{parsed['display']}` is already linked to another Discord account. "
                "Both accounts have been flagged in the admin log."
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
            await flag_conflict(
                users_col=users_col,
                telemetry_cache=telemetry_cache,
                offender_id=discord_user_id,
                offender_tag=discord_tag,
                owner_id=race_owner["discordUserId"],
                field_label="Kick username",
                value_display=parsed["display"],
                mark_ineligible=True,
                alert_fn=alert_fn,
            )
        return {
            "ok": False,
            "code": "ALT_CONFLICT",
            "conflict_owner_id": race_owner["discordUserId"] if race_owner else None,
            "message": (
                f"Blocked: Kick username `{parsed['display']}` is already linked to another Discord account. "
                "Both accounts have been flagged in the admin log."
            ),
        }


async def save_payway(
    discord_user_id: str,
    discord_tag: str,
    method_type: str,
    display_value: str,
    unique_lower: str,
    users_col: Any,
    telemetry_cache: Any = None,
    alert_fn: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
) -> Dict[str, Any]:
    """
    Save UPI, Bank, or Crypto payment details under a strict global unique constraint.
    If used by any other Discord user ID, reject and alert ADMIN_LOG_CHANNEL_ID.
    """
    field_map = {
        "upi": ("payways.upi", "upiLower", "UPI ID"),
        "bank": ("payways.bank", "bankKeyLower", "Bank Account"),
        "crypto": ("payways.crypto", "cryptoLower", "Crypto Address"),
    }
    if method_type not in field_map:
        return {"ok": False, "code": "INVALID_TYPE", "message": "Unsupported payment method type."}

    payway_path, index_field, label = field_map[method_type]

    conflict = await users_col.find_one(
        {index_field: unique_lower, "discordUserId": {"$ne": discord_user_id}}
    )
    if conflict:
        await flag_conflict(
            users_col=users_col,
            telemetry_cache=telemetry_cache,
            offender_id=discord_user_id,
            offender_tag=discord_tag,
            owner_id=conflict["discordUserId"],
            field_label=label,
            value_display=display_value,
            mark_ineligible=True,
            alert_fn=alert_fn,
        )
        return {
            "ok": False,
            "code": "ALT_CONFLICT",
            "conflict_owner_id": conflict["discordUserId"],
            "message": (
                f"Rejected: That **{label}** is already registered to another Discord user. "
                "An anti-alt alert has been sent to staff."
            ),
        }

    set_doc = {
        "discordTag": discord_tag,
        payway_path: display_value,
        index_field: unique_lower,
    }
    if method_type == "upi":
        set_doc["payoutId"] = display_value

    try:
        await users_col.find_one_and_update(
            {"discordUserId": discord_user_id},
            {
                "$set": set_doc,
                "$setOnInsert": {"discordUserId": discord_user_id, "ineligible": False},
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        if telemetry_cache and method_type == "upi":
            telemetry_cache.sync_identity(
                discord_user_id, payout_id=display_value, discord_tag=discord_tag
            )
        return {"ok": True, "label": label, "value": display_value}
    except DuplicateKeyError:
        race_owner = await users_col.find_one(
            {index_field: unique_lower, "discordUserId": {"$ne": discord_user_id}}
        )
        if race_owner:
            await flag_conflict(
                users_col=users_col,
                telemetry_cache=telemetry_cache,
                offender_id=discord_user_id,
                offender_tag=discord_tag,
                owner_id=race_owner["discordUserId"],
                field_label=label,
                value_display=display_value,
                mark_ineligible=True,
                alert_fn=alert_fn,
            )
        return {
            "ok": False,
            "code": "ALT_CONFLICT",
            "conflict_owner_id": race_owner["discordUserId"] if race_owner else None,
            "message": (
                f"Rejected: That **{label}** is already registered to another Discord user. "
                "An anti-alt alert has been sent to staff."
            ),
        }


async def remove_payway(
    discord_user_id: str,
    method_type: str,
    users_col: Any,
    telemetry_cache: Any = None,
) -> Dict[str, Any]:
    field_map = {
        "upi": ("payways.upi", "upiLower", "UPI ID"),
        "bank": ("payways.bank", "bankKeyLower", "Bank Account"),
        "crypto": ("payways.crypto", "cryptoLower", "Crypto Address"),
    }
    if method_type not in field_map:
        return {"ok": False, "message": "Invalid payment method."}

    payway_path, index_field, label = field_map[method_type]
    unset_doc = {payway_path: "", index_field: ""}
    if method_type == "upi":
        unset_doc["payoutId"] = ""

    await users_col.update_one({"discordUserId": discord_user_id}, {"$unset": unset_doc})
    if telemetry_cache and method_type == "upi":
        telemetry_cache.sync_identity(discord_user_id, payout_id=None)

    return {"ok": True, "label": label}
