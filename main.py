import asyncio
import csv
import io
import os
import re
import signal
from typing import Optional

import aiohttp
import discord
from discord.ext import commands

from bot.anti_alt import link_kick_username, link_payout_id
from bot.config import BotConfig, load_config
from bot.db import Database
from bot.health_server import HealthServer
from bot.image_utils import OcrService
from bot.payout_log import PayoutLogService
from bot.proof_verifier import process_proof_submission
from bot.session_service import SessionService
from bot.telemetry_cache import TelemetryCache
from kick_tracker import KickChatTracker

IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")


def mask_payout_id(payout_id: Optional[str]) -> str:
    if not payout_id:
        return "Not set (`!setpayout <id>`)"
    if len(payout_id) <= 6:
        return "***"
    return f"{payout_id[:3]}***{payout_id[-3:]}"


def extract_discord_id(arg: Optional[str]) -> Optional[str]:
    if not arg:
        return None
    m = re.match(r"^(?:<@!?)?(\d{15,22})>?$", arg.strip())
    return m.group(1) if m else None


def is_mod_member(member: discord.abc.User, mod_role_id: int) -> bool:
    if not isinstance(member, discord.Member):
        return False
    perms = member.guild_permissions
    if perms.administrator or perms.manage_guild or perms.moderate_members:
        return True
    if mod_role_id and any(role.id == mod_role_id for role in member.roles):
        return True
    return False


def find_image_attachment(attachments) -> Optional[discord.Attachment]:
    for att in attachments or []:
        ctype = (att.content_type or "").lower()
        fname = (att.filename or "").lower()
        if ctype.startswith("image/") or fname.endswith(IMAGE_EXTENSIONS):
            return att
    return None


async def download_attachment(url: str, max_bytes: int) -> bytes:
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Failed to download screenshot (HTTP {resp.status})")
            if resp.content_length and resp.content_length > max_bytes:
                raise ValueError(f"Image exceeds max size ({max_bytes // (1024 * 1024)}MB).")
            data = await resp.read()
            if len(data) > max_bytes:
                raise ValueError(f"Image exceeds max size ({max_bytes // (1024 * 1024)}MB).")
            return data


class KickPayoutBot(commands.Bot):
    def __init__(self, config: BotConfig):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.guilds = True
        intents.messages = True

        super().__init__(
            command_prefix=config.command_prefix,
            intents=intents,
            help_command=None,
        )
        self.cfg = config
        self.db = Database(config.db_uri)
        self.session_service = SessionService(self.db)
        self.tracker = KickChatTracker(config.kick_channel_slug)
        self.telemetry_cache = TelemetryCache(
            db=self.db,
            flush_interval_seconds=config.flush_interval_seconds,
            watch_gap_cap_minutes=config.watch_gap_cap_minutes,
        )
        self.ocr_service = OcrService(concurrency=1)
        self.payout_log = PayoutLogService(self, config.payout_log_channel_id)
        self.health_server = HealthServer(
            port=config.port,
            db=self.db,
            telemetry_cache=self.telemetry_cache,
            session_service=self.session_service,
            tracker=self.tracker,
            is_discord_ready=lambda: self.is_ready(),
        )
        self._shutting_down = False

    async def setup_hook(self) -> None:
        await self.db.connect()
        print("[DB] Connected to MongoDB and ensured indexes.")

        active_session = await self.session_service.load_active_session()
        if active_session:
            warmed = await self.telemetry_cache.warm_for_session(
                active_session["sessionId"], tracker=self.tracker
            )
            print(
                f"[Session] Resumed {active_session['sessionId']} "
                f"(warmed {warmed['discord_users']} Discord, {warmed['kick_viewers']} Kick viewers)"
            )
        else:
            print("[Session] No active session yet (waiting for !sessioncode or !resetstream).")

        # Start KickChatTracker + 30s batched DB flusher + HTTP /health server
        self.tracker.start()
        print(f"[KickTracker] Started live chat tracker for channel '{self.cfg.kick_channel_slug}'.")

        self.telemetry_cache.start_auto_flush(
            get_session_id=self.session_service.get_active_session_id,
            tracker=self.tracker,
        )
        bound_port = await self.health_server.start()
        print(f"[HTTP] Health check server listening on port {bound_port} (/health)")

    async def on_ready(self) -> None:
        # Ensure KickChatTracker stays alive after reconnects
        self.tracker.start()
        print(f"[Discord] Logged in as {self.user} (ID: {self.user.id})")

    async def close(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        print("[Shutdown] Flushing dirty telemetry and closing services...")

        try:
            res = await self.telemetry_cache.shutdown(
                active_session_id=self.session_service.get_active_session_id(),
                tracker=self.tracker,
            )
            print(
                f"[Shutdown] Flushed {res['discord_flushed']} Discord + "
                f"{res['kick_flushed']} Kick activity records."
            )
        except Exception as exc:
            print(f"[Shutdown] Error flushing cache: {exc}")

        try:
            await self.tracker.stop()
        except Exception:
            pass
        try:
            await self.health_server.stop()
        except Exception:
            pass
        try:
            await self.db.close()
        except Exception:
            pass

        await super().close()

    def _is_tracked_discord_channel(self, message: discord.Message) -> bool:
        if not message.guild:
            return False
        if message.channel.id in (self.cfg.proof_channel_id, self.cfg.payout_log_channel_id):
            return False
        if self.cfg.tracked_channel_ids:
            return message.channel.id in self.cfg.tracked_channel_ids
        return True

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or not message.guild:
            return

        # 1. Automated proof verification in PROOF_CHANNEL_ID
        if message.channel.id == self.cfg.proof_channel_id:
            attachment = find_image_attachment(message.attachments)
            if not attachment:
                return
            try:
                image_bytes = await download_attachment(attachment.url, self.cfg.max_image_bytes)
                result = await process_proof_submission(
                    discord_user_id=str(message.author.id),
                    discord_tag=str(message.author),
                    message_id=str(message.id),
                    message_url=message.jump_url,
                    image_bytes=image_bytes,
                    active_session=self.session_service.get_active_session(),
                    tracker=self.tracker,
                    telemetry_cache=self.telemetry_cache,
                    ocr_service=self.ocr_service,
                    payout_log_service=self.payout_log,
                    db=self.db,
                    config=self.cfg,
                )
                if result["ok"]:
                    await message.add_reaction("✅")
                else:
                    reasons_text = "\n".join(f"- {r}" for r in result["reasons"])
                    await message.reply(f"Verification failed:\n{reasons_text}")
            except Exception as exc:
                print(f"[ProofHandler] Error verifying proof: {exc}")
                await message.reply(f"Could not process screenshot: {exc}")
            return

        # 2. Process bot commands
        ctx = await self.get_context(message)
        if ctx.valid:
            await self.invoke(ctx)
            return

        # 3. Track passive Discord chat activity in memory
        active_session_id = self.session_service.get_active_session_id()
        if active_session_id and self._is_tracked_discord_channel(message):
            await self.telemetry_cache.record_discord_message(
                discord_user_id=str(message.author.id),
                discord_tag=str(message.author),
                active_session_id=active_session_id,
                timestamp_sec=message.created_at.timestamp(),
            )


def register_commands(bot: KickPayoutBot) -> None:
    @bot.command(name="linkkick", aliases=["link", "kick"])
    async def cmd_linkkick(ctx: commands.Context, kick_username: Optional[str] = None):
        if not kick_username:
            await ctx.reply(f"Usage: `{bot.cfg.command_prefix}linkkick <kick_username>`")
            return
        res = await link_kick_username(
            discord_user_id=str(ctx.author.id),
            discord_tag=str(ctx.author),
            raw_kick_username=kick_username,
            users_col=bot.db.users,
            telemetry_cache=bot.telemetry_cache,
            alert_fn=bot.payout_log.alert_anti_alt_conflict,
        )
        if res["ok"]:
            msg = (
                f"Your Discord is already linked to Kick user `{res['kick_username']}`."
                if res.get("already_linked")
                else f"Linked your Discord to Kick user `{res['kick_username']}` (1-to-1 lock active)."
            )
            await ctx.reply(msg)
        else:
            await ctx.reply(res["message"])

    @bot.command(name="setpayout", aliases=["payout", "upi", "linkpayout"])
    async def cmd_setpayout(ctx: commands.Context, payout_id: Optional[str] = None):
        if not payout_id:
            await ctx.reply(f"Usage: `{bot.cfg.command_prefix}setpayout <upi_or_payout_id>`")
            return
        res = await link_payout_id(
            discord_user_id=str(ctx.author.id),
            discord_tag=str(ctx.author),
            raw_payout_id=payout_id,
            users_col=bot.db.users,
            telemetry_cache=bot.telemetry_cache,
            alert_fn=bot.payout_log.alert_anti_alt_conflict,
        )
        if res["ok"]:
            masked = mask_payout_id(res["payout_id"])
            msg = (
                f"Your payout ID is already locked to `{masked}`."
                if res.get("already_linked")
                else f"Locked your payout ID (`{masked}`)."
            )
            await ctx.reply(msg)
        else:
            await ctx.reply(res["message"])

    @bot.command(name="mystats", aliases=["watchtime", "stats", "profile", "me"])
    async def cmd_mystats(ctx: commands.Context):
        uid = str(ctx.author.id)
        user_doc = await bot.db.users.find_one({"discordUserId": uid})
        active_session = bot.session_service.get_active_session()

        kick_username = user_doc.get("kickUsername") if user_doc else None
        payout_id = user_doc.get("payoutId") if user_doc else None
        ineligible = bool(user_doc.get("ineligible")) if user_doc else False
        ineligible_reason = user_doc.get("ineligibleReason") if user_doc else None

        if kick_username:
            kick_stats = bot.tracker.get_stats(kick_username)
            kick_msgs = kick_stats.message_count
            kick_span = kick_stats.active_span_minutes
        else:
            kick_msgs = 0
            kick_span = 0.0

        meets_msg = kick_msgs >= bot.cfg.min_messages
        meets_span = kick_span >= bot.cfg.min_spread_minutes

        if ineligible:
            eligibility_str = f"Ineligible ({ineligible_reason or 'Flagged'})"
        elif not kick_username:
            eligibility_str = f"Not eligible yet (link Kick via `{bot.cfg.command_prefix}linkkick <username>`)"
        elif meets_msg and meets_span:
            eligibility_str = "Eligible for `!watchtime` screenshot verification"
        else:
            missing_parts = []
            if not meets_msg:
                missing_parts.append(f"{bot.cfg.min_messages - kick_msgs} more Kick messages")
            if not meets_span:
                missing_parts.append(
                    f"{max(0.0, bot.cfg.min_spread_minutes - kick_span):.1f}m more active span"
                )
            eligibility_str = f"In progress (need {', '.join(missing_parts)})"

        discord_stats = await bot.telemetry_cache.get_discord_session_stats(
            uid, active_session["sessionId"] if active_session else None
        )

        lines = [
            f"**Linked Kick Account:** {f'`{kick_username}`' if kick_username else f'Not linked (`{bot.cfg.command_prefix}linkkick <name>`)'}",
            f"**Payout ID:** {mask_payout_id(payout_id)}",
            f"**Live Kick Messages (`{bot.cfg.kick_channel_slug}`):** {kick_msgs} / {bot.cfg.min_messages}",
            f"**Live Kick Active Window:** {kick_span:.1f}m / {bot.cfg.min_spread_minutes}m",
            f"**Discord Session Messages:** {discord_stats['message_count']} ({discord_stats['watch_minutes']}m)",
            f"**Eligibility Status:** {eligibility_str}",
        ]
        if active_session:
            lines.append(f"**Active Stream Session:** `{active_session['sessionId']}`")
        else:
            lines.append("**Active Stream Session:** None (waiting for mod `!sessioncode` / `!resetstream`)")

        await ctx.reply("\n".join(lines))

    @bot.command(name="sessioncode")
    async def cmd_sessioncode(ctx: commands.Context, code: Optional[str] = None):
        if not is_mod_member(ctx.author, bot.cfg.mod_role_id):
            await ctx.reply("Only moderators/admins can set the stream session code.")
            return
        if not code:
            await ctx.reply(f"Usage: `{bot.cfg.command_prefix}sessioncode <code>`")
            return
        session = await bot.session_service.start_new_session(
            code=code, started_by=str(ctx.author.id)
        )
        await ctx.reply(
            f"Active stream session started!\n"
            f"**Session ID:** `{session['sessionId']}`\n"
            f"**Code:** `{session['code']}`"
        )

    @bot.command(name="resetstream")
    async def cmd_resetstream(ctx: commands.Context, code: Optional[str] = None):
        if not is_mod_member(ctx.author, bot.cfg.mod_role_id):
            await ctx.reply("Only moderators/admins can run `!resetstream`.")
            return
        if not code:
            await ctx.reply(f"Usage: `{bot.cfg.command_prefix}resetstream <new_code>`")
            return

        result = await bot.session_service.reset_stream(
            new_code=code,
            admin_id=str(ctx.author.id),
            tracker=bot.tracker,
            telemetry_cache=bot.telemetry_cache,
            min_messages=bot.cfg.min_messages,
            min_spread_minutes=bot.cfg.min_spread_minutes,
        )
        prev = result["previous_summary"]
        new_sess = result["new_session"]

        parts = []
        if prev:
            parts.append(
                f"**Previous Session Archived:** `{prev['sessionId']}` "
                f"(Kick viewers: {prev['totalKickViewers']}, Kick msgs: {prev['totalKickMessages']}, "
                f"Eligible Kick viewers: {prev['eligibleKickViewers']}, Verified claims: {prev['totalVerifiedClaims']})"
            )
        parts.append(
            f"**New Stream Session Started:** `{new_sess['sessionId']}`\n"
            f"**New Verification Code:** `{new_sess['code']}`\n"
            f"Live `KickChatTracker` counters have been reset."
        )
        await ctx.reply("\n".join(parts))

    @bot.command(name="payouts", aliases=["exportpayouts"])
    async def cmd_payouts(ctx: commands.Context, session_id: Optional[str] = None):
        if not is_mod_member(ctx.author, bot.cfg.mod_role_id):
            await ctx.reply("Only moderators/admins can export payouts.")
            return
        target_sid = session_id or bot.session_service.get_active_session_id()
        if not target_sid:
            await ctx.reply("No active session and no session ID provided.")
            return

        claims = [c async for c in bot.db.payout_claims.find({"sessionId": target_sid}).sort("verifiedAt", 1)]
        if not claims:
            await ctx.reply(f"No verified payout claims found for session `{target_sid}`.")
            return

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "discordUserId",
                "kickUsername",
                "payoutId",
                "kickMessageCount",
                "kickActiveSpanMinutes",
                "discordMessageCount",
                "paid",
                "verifiedAt",
            ]
        )
        for c in claims:
            writer.writerow(
                [
                    c["discordUserId"],
                    c["kickUsername"],
                    c.get("payoutId") or "",
                    c.get("kickMessageCount", 0),
                    c.get("kickActiveSpanMinutes", 0),
                    c.get("discordMessageCount", 0),
                    c.get("paid", False),
                    c["verifiedAt"].isoformat() if c.get("verifiedAt") else "",
                ]
            )

        file = discord.File(
            fp=io.BytesIO(buf.getvalue().encode("utf-8")),
            filename=f"payouts-{target_sid}.csv",
        )
        await ctx.reply(f"Verified claims for `{target_sid}`: **{len(claims)}**", file=file)

    @bot.command(name="markpaid")
    async def cmd_markpaid(ctx: commands.Context, target: Optional[str] = None):
        if not is_mod_member(ctx.author, bot.cfg.mod_role_id):
            await ctx.reply("Only moderators/admins can mark payouts as paid.")
            return
        target_id = extract_discord_id(target)
        sid = bot.session_service.get_active_session_id()
        if not target_id or not sid:
            await ctx.reply(f"Usage: `{bot.cfg.command_prefix}markpaid <@user|discordId>` (requires active session)")
            return
        updated = await bot.db.payout_claims.find_one_and_update(
            {"sessionId": sid, "discordUserId": target_id},
            {"$set": {"paid": True}},
        )
        if not updated:
            await ctx.reply(f"No verified claim found for <@{target_id}> in `{sid}`.")
            return
        await ctx.reply(f"Marked <@{target_id}> (`{updated.get('payoutId') or 'N/A'}`) as paid.")

    @bot.command(name="unflag")
    async def cmd_unflag(ctx: commands.Context, target: Optional[str] = None):
        if not is_mod_member(ctx.author, bot.cfg.mod_role_id):
            await ctx.reply("Only moderators/admins can unflag accounts.")
            return
        target_id = extract_discord_id(target)
        if not target_id:
            await ctx.reply(f"Usage: `{bot.cfg.command_prefix}unflag <@user|discordId>`")
            return
        res = await bot.db.users.update_one(
            {"discordUserId": target_id},
            {"$set": {"ineligible": False, "ineligibleReason": None, "flaggedAt": None}},
        )
        bot.telemetry_cache.sync_identity(target_id, ineligible=False, ineligible_reason=None)
        if res.matched_count:
            await ctx.reply(f"Cleared ineligible flag for <@{target_id}>.")
        else:
            await ctx.reply(f"No record found for `{target_id}`.")

    @bot.command(name="unlink")
    async def cmd_unlink(ctx: commands.Context, target: Optional[str] = None, mode: str = "all"):
        if not is_mod_member(ctx.author, bot.cfg.mod_role_id):
            await ctx.reply("Only moderators/admins can unlink accounts.")
            return
        target_id = extract_discord_id(target)
        mode_lower = mode.lower()
        if not target_id or mode_lower not in ("kick", "payout", "all"):
            await ctx.reply(f"Usage: `{bot.cfg.command_prefix}unlink <@user|discordId> [kick|payout|all]`")
            return
        set_fields = {}
        unset_fields = {}
        sync_fields = {}
        if mode_lower in ("kick", "all"):
            set_fields["kickUsername"] = None
            unset_fields["kickUsernameLower"] = ""
            sync_fields["kick_username"] = None
        if mode_lower in ("payout", "all"):
            set_fields["payoutId"] = None
            unset_fields["payoutIdLower"] = ""
            sync_fields["payout_id"] = None

        await bot.db.users.update_one(
            {"discordUserId": target_id},
            {"$set": set_fields, "$unset": unset_fields},
        )
        bot.telemetry_cache.sync_identity(target_id, **sync_fields)
        await ctx.reply(f"Unlinked `{mode_lower}` bindings for <@{target_id}>.")

    @bot.command(name="help")
    async def cmd_help(ctx: commands.Context):
        p = bot.cfg.command_prefix
        await ctx.reply(
            "\n".join(
                [
                    "**User Commands:**",
                    f"- `{p}linkkick <username>` — Link your Kick username (1-to-1 lock)",
                    f"- `{p}setpayout <payout_id>` — Set your UPI / payout handle (1-to-1 lock)",
                    f"- `{p}mystats` (or `{p}watchtime`) — View linked Kick account, live Kick messages, active window & eligibility",
                    f"**Proof Submission:** Post your Kick `!watchtime` screenshot (with Kick username, `!watchtime`, and active code) in <#{bot.cfg.proof_channel_id}> once you have {bot.cfg.min_messages}+ Kick messages over {bot.cfg.min_spread_minutes}+ minutes.",
                    f"**Admin/Mod Commands:** `{p}sessioncode <code>`, `{p}resetstream <code>`, `{p}payouts`, `{p}markpaid <@user>`, `{p}unflag <@user>`, `{p}unlink <@user> [kick|payout|all]`",
                ]
            )
        )


async def run_bot() -> None:
    cfg = load_config(validate=True)
    bot = KickPayoutBot(cfg)
    register_commands(bot)

    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, lambda: asyncio.create_task(bot.close()))
            except NotImplementedError:
                # Windows event loops do not support add_signal_handler for SIGTERM
                pass

    try:
        await bot.start(cfg.discord_token)
    finally:
        await bot.close()


if __name__ == "__main__":
    try:
        asyncio.run(run_bot())
    except KeyboardInterrupt:
        pass
