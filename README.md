# Kick Watchtime & Anti-Alt Discord Bot

High-concurrency Discord bot designed for **400–500+ concurrent viewers** on a **zero-cost cloud stack**:
- **Runtime:** Node.js 22 + `discord.js` v14 + `express` (`/health`)
- **Database:** MongoDB Atlas Free M0 (512 MB, no 30-day expiration unlike Render free Postgres)
- **Hosting:** Render Free Web Service (Docker) + external cron ping (UptimeRobot / cron-job.org) on `/health`

## Architecture Highlights
1. **In-Memory Telemetry Cache + 30s Batched DB Writes:** Tracks `messageCount`, `watchMinutes`, `firstMessageAt`, `lastMessageAt`, and `activeSessionId` in a `Map` and flushes dirty records via `bulkWrite` every 30 seconds and on `SIGINT`/`SIGTERM`.
2. **Strict 1-to-1-to-1 Anti-Alt Locks:** Unique MongoDB partial indexes across `discordUserId`, `kickUsername` (case-insensitive), and `payoutId`. Any cross-account collision blocks the submission, flags both Discord IDs in `PAYOUT_LOG_CHANNEL_ID`, and marks both ineligible.
3. **Automated Screenshot Verification (`PROOF_CHANNEL_ID`):**
   - Computes exact SHA-256 + 64-bit perceptual dHash (`sharp`) to block reused/cropped screenshots across all users and dates.
   - Serializes `tesseract.js` OCR (`OCR_CONCURRENCY=1`) with dark-mode preprocessing so memory stays well within Render's 512 MB limit.
   - Verifies linked `kickUsername`, `!watchtime`, active `!sessioncode`, `>= 100` messages, and `>= 45` minutes spread between `firstMessageAt` and `lastMessageAt`.

## Commands
- `!linkkick <kick_username>` — Bind Kick username (1-to-1 lock)
- `!setpayout <payout_id>` — Bind UPI / payout handle (1-to-1 lock)
- `!watchtime` — View linked status and live session stats
- `!sessioncode <code>` *(Mod)* — Start a new stream session & set verification code
- `!payouts [sessionId]` *(Mod)* — Export verified payout claims as CSV
- `!markpaid <@user>` *(Mod)* — Mark a verified claim as paid
- `!unflag <@user>` *(Mod)* — Clear ineligible flag
- `!unlink <@user> [kick|payout|all]` *(Mod)* — Reset user bindings

## Zero-Cost Deployment (Render + MongoDB Atlas)
1. Create a free **MongoDB Atlas M0** cluster and copy the connection string into `MONGO_URI`.
2. Enable **Message Content Intent** for your bot in the Discord Developer Portal.
3. Deploy this repo as a **Render Web Service** (uses `render.yaml` + `Dockerfile`).
4. Set an external free uptime monitor (e.g., UptimeRobot or cron-job.org) to GET `https://<your-service>.onrender.com/health` every 5–10 minutes so Render stays awake 24/7.
