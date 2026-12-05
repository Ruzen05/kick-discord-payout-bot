from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import discord
from pymongo.errors import DuplicateKeyError

from bot.anti_alt import format_payways_summary
from bot.image_utils import compute_image_hashes, find_duplicate_proof, verify_ocr_requirements


def detect_rapid_fire_burst(
    recent_timestamps: List[float],
    window_seconds: int = 60,
    max_messages: int = 25,
) -> Dict[str, Any]:
    """Detect rapid-fire macro bursts in recent Kick chat timestamps."""
    if not recent_timestamps:
        return {"is_burst": False, "max_in_window": 0, "reason": None}

    ts_sorted = sorted(float(t) for t in recent_timestamps)
    n = len(ts_sorted)

    max_in_win = 0
    left = 0
    for right in range(n):
        while ts_sorted[right] - ts_sorted[left] > window_seconds:
            left += 1
        count = right - left + 1
        if count > max_in_win:
            max_in_win = count

    if max_in_win >= max_messages:
        return {
            "is_burst": True,
            "max_in_window": max_in_win,
            "reason": f"{max_in_win} Kick messages within {window_seconds}s",
        }

    micro_left = 0
    for right in range(n):
        while ts_sorted[right] - ts_sorted[micro_left] > 15.0:
            micro_left += 1
        if right - micro_left + 1 >= 15:
            count = right - micro_left + 1
            return {
                "is_burst": True,
                "max_in_window": count,
                "reason": f"{count} Kick messages within 15s",
            }

    return {"is_burst": False, "max_in_window": max_in_win, "reason": None}


async def verify_ticket_screenshot(
    discord_user_id: str,
    discord_tag: str,
    channel_id: str,
    message_id: str,
    message_url: str,
    image_bytes: bytes,
    active_session: Optional[Dict[str, Any]],
    tracker: Any,
    telemetry_cache: Any,
    ocr_service: Any,
    payout_log_service: Any,
    db: Any,
    config: Any,
    hash_fn=compute_image_hashes,
    duplicate_fn=find_duplicate_proof,
) -> Dict[str, Any]:
    """Run all ticket screenshot, OCR, anti-alt, and live KickChatTracker checks."""
    user_doc = await db.users.find_one({"discordUserId": discord_user_id})
    kick_username = user_doc.get("kickUsername") if user_doc else None
    ineligible = bool(user_doc.get("ineligible")) if user_doc else False
    ineligible_reason = user_doc.get("ineligibleReason") if user_doc else None

    session_id = active_session["sessionId"] if active_session else "default"
    session_code = active_session.get("code") if active_session else None

    # 1. Perceptual (aHash + dHash) + SHA-256 duplicate check
    sha256, dhash, ahash = hash_fn(image_bytes)
    dup = await duplicate_fn(
        sha256=sha256,
        dhash=dhash,
        ahash=ahash,
        proofs_collection=db.screenshot_proofs,
        threshold=config.duplicate_hash_threshold,
    )

    is_unique_image = not dup.get("duplicate", False)
    if not is_unique_image:
        if payout_log_service:
            await payout_log_service.alert_duplicate_screenshot(
                submitter_id=discord_user_id,
                submitter_tag=discord_tag,
                existing_proof=dup["existing"],
                match_type=dup["match_type"],
                distance=dup["distance"],
                message_url=message_url,
            )
    else:
        try:
            await db.screenshot_proofs.insert_one(
                {
                    "sha256": sha256,
                    "dhash": dhash,
                    "ahash": ahash,
                    "discordUserId": discord_user_id,
                    "sessionId": session_id,
                    "channelId": channel_id,
                    "messageId": message_id,
                    "passed": False,
                    "createdAt": datetime.now(timezone.utc),
                }
            )
        except DuplicateKeyError:
            is_unique_image = False
            existing = await db.screenshot_proofs.find_one({"sha256": sha256})
            if existing and payout_log_service:
                await payout_log_service.alert_duplicate_screenshot(
                    submitter_id=discord_user_id,
                    submitter_tag=discord_tag,
                    existing_proof=existing,
                    match_type="exact-sha256",
                    distance=0,
                    message_url=message_url,
                )

    # 2. OCR check
    ocr_text = await ocr_service.extract_text(image_bytes)
    ocr_check = verify_ocr_requirements(
        text=ocr_text,
        kick_username=kick_username or "",
        session_code=session_code,
    )

    # 3. Live KickChatTracker cross-check + burst detection
    if kick_username and tracker is not None:
        kick_stats = tracker.get_stats(kick_username)
        kick_msg_count = kick_stats.message_count
        kick_span_min = kick_stats.active_span_minutes
        burst = detect_rapid_fire_burst(
            kick_stats.recent_timestamps,
            window_seconds=config.burst_window_seconds,
            max_messages=config.burst_max_messages,
        )
    else:
        kick_msg_count = 0
        kick_span_min = 0.0
        burst = {"is_burst": False, "max_in_window": 0, "reason": None}

    if burst["is_burst"]:
        burst_reason = f"Suspicious rapid-fire Kick macro burst ({burst['reason']})"
        await db.users.update_one(
            {"discordUserId": discord_user_id},
            {
                "$set": {
                    "ineligible": True,
                    "ineligibleReason": burst_reason,
                    "flaggedAt": datetime.now(timezone.utc),
                },
                "$setOnInsert": {"discordUserId": discord_user_id},
            },
            upsert=True,
        )
        ineligible = True
        ineligible_reason = burst_reason
        if telemetry_cache:
            telemetry_cache.sync_identity(
                discord_user_id, ineligible=True, ineligible_reason=burst_reason
            )
        if payout_log_service:
            await payout_log_service.alert_suspicious_activity(
                discord_user_id=discord_user_id,
                discord_tag=discord_tag,
                kick_username=kick_username or "unlinked",
                flag_type="Rapid-Fire Macro Burst",
                details=f"{burst['reason']} | Total Kick msgs: {kick_msg_count}, Span: {kick_span_min:.1f}m",
                message_url=message_url,
            )
    elif kick_username and kick_msg_count < config.min_messages and payout_log_service:
        await payout_log_service.alert_suspicious_activity(
            discord_user_id=discord_user_id,
            discord_tag=discord_tag,
            kick_username=kick_username,
            flag_type="Insufficient Kick Messages",
            details=f"Ticket proof submitted with {kick_msg_count}/{config.min_messages} Kick messages ({kick_span_min:.1f}m span).",
            message_url=message_url,
        )

    existing_claim = await db.payout_claims.find_one(
        {"sessionId": session_id, "discordUserId": discord_user_id}
    )

    checks = {
        "kick_linked": bool(kick_username),
        "account_eligible": not ineligible,
        "unique_image": is_unique_image,
        "ocr_username": ocr_check["has_kick_username"],
        "ocr_watchtime": ocr_check["has_watchtime_cmd"],
        "ocr_session_code": ocr_check["has_session_code"],
        "code_required": ocr_check["code_required"],
        "kick_messages": kick_msg_count >= config.min_messages,
        "kick_span": kick_span_min >= config.min_spread_minutes,
        "no_burst": not burst["is_burst"],
        "not_already_claimed": existing_claim is None,
    }

    all_passed = all(
        checks[k]
        for k in (
            "kick_linked",
            "account_eligible",
            "unique_image",
            "ocr_username",
            "ocr_watchtime",
            "ocr_session_code",
            "kick_messages",
            "kick_span",
            "no_burst",
            "not_already_claimed",
        )
    )

    if all_passed:
        await db.screenshot_proofs.update_one({"sha256": sha256}, {"$set": {"passed": True}})
        payways = (user_doc or {}).get("payways") or {}
        primary_payout = payways.get("upi") or payways.get("bank") or payways.get("crypto")
        claim = {
            "sessionId": session_id,
            "sessionCode": session_code,
            "discordUserId": discord_user_id,
            "kickUsername": kick_username,
            "payoutId": primary_payout,
            "kickMessageCount": kick_msg_count,
            "kickActiveSpanMinutes": round(kick_span_min, 2),
            "proofMessageId": message_id,
            "proofUrl": message_url,
            "sha256": sha256,
            "paid": False,
            "verifiedAt": datetime.now(timezone.utc),
        }
        try:
            await db.payout_claims.insert_one(claim)
            if payout_log_service:
                await payout_log_service.log_eligible_payout(claim=claim, message_url=message_url)
        except DuplicateKeyError:
            checks["not_already_claimed"] = False
            all_passed = False

    return {
        "all_passed": all_passed,
        "checks": checks,
        "kick_username": kick_username,
        "kick_message_count": kick_msg_count,
        "kick_active_span_minutes": kick_span_min,
        "burst": burst,
        "dup": dup,
        "ineligible_reason": ineligible_reason,
        "session_code": session_code,
        "user_doc": user_doc,
    }


def build_verification_summary_embed(
    result: Dict[str, Any],
    member_mention: str,
    config: Any,
) -> discord.Embed:
    """Render the Payout Verification Summary embed inside the ticket channel."""
    checks = result["checks"]
    passed = result["all_passed"]
    mark = lambda ok: "✅" if ok else "❌"

    embed = discord.Embed(
        title="Payout Verification Summary",
        description=(
            f"Verification **PASSED** — Ready for **{config.payout_amount_label}** payout!"
            if passed
            else "Verification **FAILED** — Review the failed checks below."
        ),
        color=discord.Color.green() if passed else discord.Color.red(),
    )

    code_line = (
        f"{mark(checks['ocr_session_code'])} Stream Code (`{result['session_code']}`)"
        if checks["code_required"]
        else "✅ Stream Code (No code set)"
    )

    dup_note = (
        f"({result['dup'].get('match_type')}, dist={result['dup'].get('distance')})"
        if not checks["unique_image"] and result.get("dup")
        else ""
    )

    checklist = "\n".join(
        [
            f"{mark(checks['kick_linked'])} Kick Linked (`{result['kick_username'] or 'Not linked'}`)",
            f"{mark(checks['account_eligible'])} Anti-Alt / Account Eligible",
            f"{mark(checks['unique_image'])} Unique Screenshot {dup_note}".strip(),
            f"{mark(checks['ocr_username'])} OCR: Kick Username",
            f"{mark(checks['ocr_watchtime'])} OCR: `!watchtime`",
            code_line,
            f"{mark(checks['kick_messages'])} Kick Messages (`{result['kick_message_count']} / {config.min_messages}`)",
            f"{mark(checks['kick_span'])} Active Chat Span (`{result['kick_active_span_minutes']:.1f}m / {config.min_spread_minutes}m`)",
            f"{mark(checks['no_burst'])} Anti-Burst Check",
            f"{mark(checks['not_already_claimed'])} Single Claim This Stream",
        ]
    )

    embed.add_field(name=f"Member: {member_mention}", value=checklist, inline=False)
    embed.add_field(
        name="Live `,kk` Stats",
        value=(
            f"**Kick:** `{result['kick_username'] or 'Unlinked'}`\n"
            f"**Messages:** `{result['kick_message_count']}`\n"
            f"**Active Span:** `{result['kick_active_span_minutes']:.1f}m`"
        ),
        inline=True,
    )
    embed.add_field(
        name=f"Saved `,payways` ({config.payout_amount_label})",
        value=format_payways_summary(result.get("user_doc"), masked=False),
        inline=True,
    )
    return embed
