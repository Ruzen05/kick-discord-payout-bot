from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from pymongo.errors import DuplicateKeyError

from bot.image_utils import compute_image_hashes, find_duplicate_proof, verify_ocr_requirements


def detect_rapid_fire_burst(
    recent_timestamps: List[float],
    window_seconds: int = 60,
    max_messages: int = 25,
) -> Dict[str, Any]:
    """
    Detect rapid-fire spam bursts in recent Kick chat timestamps.
    Triggers if >= max_messages occur within window_seconds, or >= 15 within 15s.
    """
    if not recent_timestamps:
        return {"is_burst": False, "max_in_window": 0}

    ts_sorted = sorted(float(t) for t in recent_timestamps)
    n = len(ts_sorted)

    # Check primary sliding window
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
            "reason": f"{max_in_win} Kick messages sent within {window_seconds}s",
        }

    # Check ultra-dense micro-burst (>=15 messages within 15s)
    micro_left = 0
    for right in range(n):
        while ts_sorted[right] - ts_sorted[micro_left] > 15.0:
            micro_left += 1
        if right - micro_left + 1 >= 15:
            count = right - micro_left + 1
            return {
                "is_burst": True,
                "max_in_window": count,
                "reason": f"{count} Kick messages sent within 15s",
            }

    return {"is_burst": False, "max_in_window": max_in_win}


async def process_proof_submission(
    discord_user_id: str,
    discord_tag: str,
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
    if not active_session:
        return {
            "ok": False,
            "reasons": [
                "No active stream session is running. Wait for a mod to run `!sessioncode <code>` or `!resetstream <code>`."
            ],
        }

    user = await db.users.find_one({"discordUserId": discord_user_id})
    if user and user.get("ineligible"):
        return {
            "ok": False,
            "reasons": [
                f"Account marked ineligible: {user.get('ineligibleReason') or 'Flagged account'}"
            ],
        }

    if not user or not user.get("kickUsername"):
        return {
            "ok": False,
            "reasons": ["Kick account not linked. Run `!linkkick <your_kick_username>` first."],
        }

    session_id = active_session["sessionId"]
    existing_claim = await db.payout_claims.find_one(
        {"sessionId": session_id, "discordUserId": discord_user_id}
    )
    if existing_claim:
        return {
            "ok": False,
            "reasons": ["You have already been verified for the current stream session."],
        }

    # 1. Perceptual + exact image hash deduplication
    sha256, dhash = hash_fn(image_bytes)
    dup = await duplicate_fn(
        sha256=sha256,
        dhash=dhash,
        proofs_collection=db.screenshot_proofs,
        dhash_threshold=config.duplicate_dhash_threshold,
    )
    if dup.get("duplicate"):
        if payout_log_service:
            await payout_log_service.alert_duplicate_screenshot(
                submitter_id=discord_user_id,
                submitter_tag=discord_tag,
                existing_proof=dup["existing"],
                match_type=dup["match_type"],
                distance=dup["distance"],
                message_url=message_url,
            )
        return {
            "ok": False,
            "duplicate": True,
            "reasons": [
                f"Duplicate/reused screenshot rejected ({dup['match_type']}, distance={dup['distance']}). Incident logged."
            ],
        }

    try:
        proof_insert = await db.screenshot_proofs.insert_one(
            {
                "sha256": sha256,
                "dhash": dhash,
                "discordUserId": discord_user_id,
                "sessionId": session_id,
                "messageId": message_id,
                "passed": False,
                "createdAt": datetime.now(timezone.utc),
            }
        )
    except DuplicateKeyError:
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
        return {
            "ok": False,
            "duplicate": True,
            "reasons": ["Duplicate image detected. Incident logged."],
        }

    # 2. OCR verification
    ocr_text = await ocr_service.extract_text(image_bytes)
    ocr_check = verify_ocr_requirements(
        text=ocr_text,
        kick_username=user["kickUsername"],
        session_code=active_session["code"],
    )

    # 3. Cross-check live KickChatTracker stats + rapid-fire burst detection
    kick_stats = tracker.get_stats(user["kickUsername"])
    kick_msg_count = kick_stats.message_count
    kick_span_min = kick_stats.active_span_minutes
    burst = detect_rapid_fire_burst(
        kick_stats.recent_timestamps,
        window_seconds=config.burst_window_seconds,
        max_messages=config.burst_max_messages,
    )

    if burst["is_burst"]:
        burst_reason = f"Suspicious rapid-fire Kick chat burst ({burst['reason']})"
        await db.users.update_one(
            {"discordUserId": discord_user_id},
            {
                "$set": {
                    "ineligible": True,
                    "ineligibleReason": burst_reason,
                    "flaggedAt": datetime.now(timezone.utc),
                }
            },
        )
        if telemetry_cache:
            telemetry_cache.sync_identity(
                discord_user_id, ineligible=True, ineligible_reason=burst_reason
            )
        if payout_log_service:
            await payout_log_service.alert_suspicious_activity(
                discord_user_id=discord_user_id,
                discord_tag=discord_tag,
                kick_username=user["kickUsername"],
                flag_type="Rapid-Fire Burst",
                details=(
                    f"{burst['reason']} | Total Kick messages: {kick_msg_count}, "
                    f"Active span: {kick_span_min:.1f}m. Account marked ineligible."
                ),
                message_url=message_url,
            )
    elif kick_msg_count < config.min_messages:
        if payout_log_service:
            await payout_log_service.alert_suspicious_activity(
                discord_user_id=discord_user_id,
                discord_tag=discord_tag,
                kick_username=user["kickUsername"],
                flag_type="Insufficient Kick Messages",
                details=(
                    f"Submitted proof with only {kick_msg_count}/{config.min_messages} "
                    f"live Kick messages (active span: {kick_span_min:.1f}m)."
                ),
                message_url=message_url,
            )

    failed_checks: List[str] = []
    if not ocr_check["has_kick_username"]:
        failed_checks.append(
            f"Linked Kick username `{user['kickUsername']}` not detected in screenshot"
        )
    if not ocr_check["has_watchtime_cmd"]:
        failed_checks.append("Missing `!watchtime` text in screenshot")
    if not ocr_check["has_session_code"]:
        failed_checks.append(
            f"Missing current session code `{active_session['code']}` in screenshot"
        )
    if burst["is_burst"]:
        failed_checks.append(
            f"Auto-flagged for suspicious rapid-fire Kick chat burst ({burst['reason']})"
        )
    if kick_msg_count < config.min_messages:
        failed_checks.append(
            f"Insufficient tracked Kick messages: <{config.min_messages} messages (currently {kick_msg_count}/{config.min_messages})"
        )
    if kick_span_min < config.min_spread_minutes:
        failed_checks.append(
            f"Insufficient Kick active span: <{config.min_spread_minutes} minutes (currently {kick_span_min:.1f}m/{config.min_spread_minutes}m)"
        )

    if failed_checks:
        return {
            "ok": False,
            "reasons": failed_checks,
            "ocr_check": ocr_check,
            "kick_message_count": kick_msg_count,
            "kick_active_span_minutes": kick_span_min,
            "burst": burst,
        }

    discord_stats = (
        await telemetry_cache.get_discord_session_stats(discord_user_id, session_id)
        if telemetry_cache
        else {"message_count": 0, "watch_minutes": 0}
    )

    await db.screenshot_proofs.update_one(
        {"_id": proof_insert.inserted_id}, {"$set": {"passed": True}}
    )

    claim = {
        "sessionId": session_id,
        "sessionCode": active_session["code"],
        "discordUserId": discord_user_id,
        "kickUsername": user["kickUsername"],
        "payoutId": user.get("payoutId"),
        "kickMessageCount": kick_msg_count,
        "kickActiveSpanMinutes": round(kick_span_min, 2),
        "discordMessageCount": discord_stats["message_count"],
        "discordWatchMinutes": discord_stats["watch_minutes"],
        "proofMessageId": message_id,
        "proofUrl": message_url,
        "sha256": sha256,
        "paid": False,
        "verifiedAt": datetime.now(timezone.utc),
    }

    try:
        await db.payout_claims.insert_one(claim)
    except DuplicateKeyError:
        return {
            "ok": False,
            "reasons": ["You have already been verified for the current stream session."],
        }

    if payout_log_service:
        await payout_log_service.log_eligible_payout(claim=claim, message_url=message_url)

    return {"ok": True, "claim": claim}
