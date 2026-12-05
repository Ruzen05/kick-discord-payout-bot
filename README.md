# Kick Watchtime & Anti-Alt Discord Bot (Python)

High-concurrency Discord bot with live Kick WebSocket chat tracking (`kick_tracker.py`), strict 1-to-1-to-1 anti-alt locks, perceptual screenshot deduplication, OCR verification, and batched MongoDB telemetry designed for **400–500+ concurrent viewers** on a **zero-cost cloud stack** (Render Free Docker Web Service + MongoDB Atlas M0 + UptimeRobot `/health` ping).

## Features
- **Live Kick Chat Tracking (`kick_tracker.py`):** Starts `KickChatTracker` on bot startup (`setup_hook` / `on_ready`), monitors `KICK_CHANNEL_SLUG`, and flushes active `ViewerActivity` stats alongside cached Discord telemetry to MongoDB every 30 seconds and on graceful shutdown.
- **Strict 1-to-1-to-1 Anti-Alt Locks:** Unique partial indexes across `discordUserId`, `kickUsernameLower`, and `payoutIdLower`. Any cross-account collision blocks the submission, flags both Discord IDs in `PAYOUT_LOG_CHANNEL_ID`, and marks both ineligible.
- **Automated `!watchtime` Proof Verification (`PROOF_CHANNEL_ID`):**
  - SHA-256 + 64-bit perceptual dHash (`Pillow`) deduplication across all users and dates.
  - `pytesseract` OCR check verifying linked `kickUsername`, `!watchtime`, and active session code.
  - Live `KickChatTracker` cross-check verifying `100+` messages, `>= 45` min `active_span_minutes`, and rapid-fire burst detection (auto-flagging bursts and `<100` tracked Kick messages in `PAYOUT_LOG_CHANNEL_ID`).

## Commands
- `!linkkick <username>` — Link Kick username (1-to-1 lock)
- `!setpayout <payout_id>` — Link UPI / payout handle (1-to-1 lock)
- `!mystats` (aliases: `!watchtime`, `!stats`, `!profile`) — Live Kick message count, active window in minutes, and eligibility status
- `!sessioncode <code>` *(Mod/Admin)* — Start a new stream session & verification code
- `!resetstream <new_code>` *(Mod/Admin)* — Save previous session summary, call `tracker.reset_session()`, and start the new stream session
- `!payouts [sessionId]` *(Mod/Admin)* — Export verified payout claims CSV
- `!markpaid <@user>` *(Mod/Admin)* — Mark verified claim as paid
- `!unflag <@user>` *(Mod/Admin)* — Clear ineligible flag
- `!unlink <@user> [kick|payout|all]` *(Mod/Admin)* — Reset account links
