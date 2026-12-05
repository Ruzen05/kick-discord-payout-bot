# Broker Alliance Bot

Python `discord.py` bot (`message_content` and `members` intents, `,` command prefix) with live Kick tracking (`kick_tracker.py`), 30-second batched database persistence (`DATABASE_URL`), **USDT (Polygon)** + **C Wallet** payout management, strict anti-alt locks, and automated ticket screenshot verification.

## Commands
- `,help [command]` — Show Broker Alliance Bot help or per-command details
- `,payways` — View, add, edit, or remove `USDT_POLYGON` (`0x...`) and `C_WALLET` payout methods privately via buttons/modals (globally unique across all Discord users; duplicates flag both accounts as alt-suspects in `PAYOUT_LOG_CHANNEL_ID`)
- `,mykick <kick_username>` — Link Kick username 1-to-1 (changes require staff `,unlinkkick @user`)
- `,kk` — Top 10 registered members by live Kick chat message count
- `,kk <discord_username>` — Target user's Kick handle, message count, active chat span, burst-spam warning, and `USDT_POLYGON` / `C_WALLET` details (masked for non-staff, unmasked for staff)
- `,newstream [secret_code]` *(Admin)* — Archive completed stream stats, reset live counters, and set optional stream code
- `,unlinkkick @user` *(Admin)* — Unlink a member's Kick username
- `,unflag @user` *(Admin)* — Clear alt-suspect / burst flags
- `,exportpayouts [session_id]` *(Admin)* — Export verified payout claims CSV

## Automated Ticket Verification
When an image is posted in a ticket channel (`TICKET_CATEGORY_ID` or channel name starting with `ticket-`):
1. Perceptual (`dHash` + `aHash`) + `SHA-256` deduplication against all prior uploads
2. `pytesseract` OCR check for linked `kick_username`, `!watchtime`, and active stream code
3. Live `KickChatTracker` check (`>= 100` messages, `>= 45` min active span, no rapid-fire bursts)
4. Replies inside the ticket with a **Payout Verification Summary** embed (✅/❌ per check) plus `USDT_POLYGON` / `C_WALLET` details.
