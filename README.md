# Broker Alliance Bot

Python `discord.py` bot (`,` command prefix, `message_content` intent) for live Kick chat tracking (`kick_tracker.py`), strict 1-to-1 anti-alt locks across Kick/UPI/Bank/Crypto, batched MongoDB persistence, and automated ticket screenshot payout verification (`₹50`).

## Commands
- `,help [command]` — Show the Broker Alliance Bot help embed or per-command details
- `,payways` — Private DM / ephemeral interactive menu to Add, Edit, or Remove UPI, Bank & Crypto (globally unique across all Discord users)
- `,mykick <kick_username>` — Link your Kick username 1-to-1 (changes require admin `,unlinkkick @user`)
- `,kk` — Top 10 registered members ranked by live Kick chat messages
- `,kk <discord_username>` — Target user's Kick stats, active span, burst-spam flag status & payways (masked for non-staff)
- `,newstream [secret_code]` *(Staff)* — Archive completed stream leaderboard/stats, reset counters, and optionally set a verification code
- `,unlinkkick @user` *(Staff)* — Unlink a user's Kick username
- `,unflag @user` *(Staff)* — Clear anti-alt/burst flag
- `,exportpayouts [session_id]` *(Staff)* — Export verified payout claims as CSV

## Automated Ticket Checker
Any image uploaded in a channel under `TICKET_CATEGORY_ID` or named `ticket-*` automatically runs:
1. Perceptual `dHash` + `aHash` + exact `SHA-256` deduplication across all historical proofs
2. `pytesseract` OCR verification (`kick_username`, `!watchtime`, and active `,newstream` code if set)
3. Live `KickChatTracker` check (`>= 100` messages, `>= 45` min active span, no rapid-fire macro burst)
4. Replies in-ticket with a **Payout Verification Summary** embed (✅/❌ per check, `,kk` stats, and saved `,payways` for immediate `₹50` payout).
