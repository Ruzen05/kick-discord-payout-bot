import asyncio
import csv
import io
import re
import signal
from typing import Optional

import aiohttp
import discord
from discord.ext import commands

from bot.anti_alt import format_payways_summary, link_kick_username
from bot.config import BotConfig, load_config
from bot.db import create_database
from bot.health_server import HealthServer
from bot.image_utils import OcrService
from bot.payout_log import PayoutLogService
from bot.payways_ui import (
    PaywaysLauncherView,
    PaywaysManagerView,
    build_payways_embed,
)
from bot.proof_verifier import (
    build_verification_summary_embed,
    detect_rapid_fire_burst,
    verify_ticket_screenshot,
)
from bot.session_service import SessionService
from bot.telemetry_cache import TelemetryCache
from kick_tracker import KickChatTracker

IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")

COMMAND_HELP_DETAILS = {
    "help": {
        "usage": ",help [command]",
        "description": "Displays the Broker Alliance Bot command guide or detailed usage for a specific command.",
    },
    "payways": {
        "usage": ",payways",
        "description": (
            "View, add, edit, or remove your `USDT_POLYGON` (EVM `0x...` address) and `C_WALLET` ID/address "
            "privately via interactive buttons/modals. Duplicate addresses/IDs across accounts are blocked and flagged."
        ),
    },
    "mykick": {
        "usage": ",mykick <kick_username>",
        "description": (
            "Links your Kick username 1-to-1 with your Discord user ID (case-insensitive uniqueness). "
            "Changes require staff approval via `,unlinkkick @user`."
        ),
    },
    "kk": {
        "usage": ",kk [discord_username | @mention | user_id]",
        "description": (
            "With no arguments, shows the top 10 registered members by live Kick chat message count. "
            "With a target member, shows their linked Kick handle, message count, active chat span, "
            "burst-spam status, and `USDT_POLYGON` / `C_WALLET` details (masked for non-staff)."
        ),
    },
    "newstream": {
        "usage": ",newstream [secret_code]",
        "description": "Admin command: archives completed stream stats, resets live Kick counters, and optionally sets a stream verification code.",
    },
    "unlinkkick": {
        "usage": ",unlinkkick <@user | user_id>",
        "description": "Admin command: unlinks a member's Kick username so they can link a new one.",
    },
    "unflag": {
        "usage": ",unflag <@user | user_id>",
        "description": "Admin command: clears alt-suspect / burst flags on a member.",
    },
    "exportpayouts": {
        "usage": ",exportpayouts [session_id]",
        "description": "Admin command: exports verified payout claims (with `USDT_POLYGON` and `C_WALLET`) as CSV.",
    },
}


def extract_discord_id(arg: Optional[str]) -> Optional[str]:
    if not arg:
        return None
    m = re.match(r"^(?:<@!?)?(\d{15,22})>?$", arg.strip())
    return m.group(1) if m else None


def is_staff_member(member: discord.abc.User, staff_role_id: Optional[int]) -> bool:
    if not isinstance(member, discord.Member):
        return False
    perms = member.guild_permissions
    if perms.administrator or perms.manage_guild or perms.moderate_members:
        return True
    if staff_role_id and any(role.id == staff_role_id for role in member.roles):
        return True
    return False


def is_ticket_channel(channel: discord.abc.GuildChannel, config: BotConfig) -> bool:
    name = (getattr(channel, "name", "") or "").lower()
    category_id = getattr(channel, "category_id", None)
    if config.ticket_category_id is not None and category_id == config.ticket_category_id:
        return True
    if name.startswith("ticket-"):
        return True
    if config.proof_channel_id is not None and channel.id == config.proof_channel_id:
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


def build_help_embed(command_name: Optional[str] = None) -> discord.Embed:
    if command_name:
        key = command_name.strip().lstrip(",").lower()
        info = COMMAND_HELP_DETAILS.get(key)
        if not info:
            return discord.Embed(
                title="Broker Alliance Bot — Help",
                description=f"No help entry found for `{command_name}`. Run `,help` to view all commands.",
                color=discord.Color.red(),
            )
        embed = discord.Embed(
            title=f"Broker Alliance Bot — ,{key}",
            description=info["description"],
            color=discord.Color.blurple(),
        )
        embed.add_field(name="Usage", value=f"`{info['usage']}`", inline=False)
        return embed

    embed = discord.Embed(
        title="Broker Alliance Bot — Help",
        description=(
            "Official Kick watchtime, anti-alt, and **USDT (Polygon) + C Wallet** payout bot.\n"
            "Use `,help <command>` for detailed info on any command."
        ),
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name="Public Commands",
        value=(
            "**`,help [command]`** — Show this help menu or command details\n"
            "**`,payways`** — Manage your `USDT_POLYGON` & `C_WALLET` payout details privately\n"
            "**`,mykick <kick_username>`** — Link your Kick username 1-to-1 to your Discord\n"
            "**`,kk`** — Top 10 registered members ranked by live Kick chat messages\n"
            "**`,kk <discord_username>`** — View a member's Kick stats, burst status & payout info"
        ),
        inline=False,
    )
    embed.add_field(
        name="Ticket Payout Verification",
        value=(
            "Upload your `!watchtime` Kick chat screenshot inside a `ticket-*` channel. "
            "The bot checks image uniqueness (perceptual + SHA-256), OCR (`kick_username`, `!watchtime`, stream code), "
            "`100+` Kick messages, `>= 45m` active span, and rapid-fire burst protection."
        ),
        inline=False,
    )
    embed.add_field(
        name="Staff / Admin Commands",
        value=(
            "`,newstream [secret_code]` • `,unlinkkick @user` • `,unflag @user` • `,exportpayouts`"
        ),
        inline=False,
    )
    return embed


class BrokerAllianceBot(commands.Bot):
    def __init__(self, config: BotConfig):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        intents.guilds = True
        intents.messages = True

        super().__init__(
            command_prefix=config.command_prefix,
            intents=intents,
            help_command=None,
        )
        self.cfg = config
        self.db = create_database(config.db_uri)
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
        print("[DB] Connected to database and ensured unique indexes.")

        active_session = await self.session_service.load_or_create_active_session()
        warmed = await self.telemetry_cache.warm_for_session(
            active_session["sessionId"], tracker=self.tracker
        )
        print(
            f"[Session] Active stream session {active_session['sessionId']} "
            f"(warmed {warmed['discord_users']} Discord, {warmed['kick_viewers']} Kick viewers)"
        )

        self.tracker.start()
        print(f"[KickTracker] Live tracker started for '{self.cfg.kick_channel_slug}'.")

        self.telemetry_cache.start_auto_flush(
            get_session_id=self.session_service.get_active_session_id,
            tracker=self.tracker,
        )
        bound_port = await self.health_server.start()
        print(f"[HTTP] Health check server listening on port {bound_port} (/health)")

    async def on_ready(self) -> None:
        self.tracker.start()
        print(f"[Discord] Broker Alliance Bot logged in as {self.user} (ID: {self.user.id})")

    async def close(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        print("[Shutdown] Flushing telemetry cache and stopping services...")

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
            print(f"[Shutdown] Flush error: {exc}")

        for closer in (self.tracker.stop, self.health_server.stop, self.db.close):
            try:
                await closer()
            except Exception:
                pass

        await super().close()

    def _is_tracked_discord_channel(self, message: discord.Message) -> bool:
        if not message.guild:
            return False
        if (
            self.cfg.payout_log_channel_id is not None
            and message.channel.id == self.cfg.payout_log_channel_id
        ):
            return False
        if is_ticket_channel(message.channel, self.cfg):
            return False
        if self.cfg.tracked_channel_ids:
            return message.channel.id in self.cfg.tracked_channel_ids
        return True

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or not message.guild:
            return

        # Process commands first (even inside tickets)
        ctx = await self.get_context(message)
        if ctx.valid:
            await self.invoke(ctx)
            return

        # Automated ticket screenshot checker
        if is_ticket_channel(message.channel, self.cfg):
            attachment = find_image_attachment(message.attachments)
            if attachment:
                try:
                    image_bytes = await download_attachment(
                        attachment.url, self.cfg.max_image_bytes
                    )
                    result = await verify_ticket_screenshot(
                        discord_user_id=str(message.author.id),
                        discord_tag=str(message.author),
                        channel_id=str(message.channel.id),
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
                    embed = build_verification_summary_embed(
                        result=result,
                        member_mention=message.author.mention,
                        config=self.cfg,
                    )
                    await message.reply(embed=embed)
                except Exception as exc:
                    print(f"[TicketVerifier] Error verifying screenshot: {exc}")
                    await message.reply(f"Could not verify screenshot: {exc}")
            return

        # Passive Discord chat activity counter
        active_session_id = self.session_service.get_active_session_id()
        if active_session_id and self._is_tracked_discord_channel(message):
            await self.telemetry_cache.record_discord_message(
                discord_user_id=str(message.author.id),
                discord_tag=str(message.author),
                active_session_id=active_session_id,
                timestamp_sec=message.created_at.timestamp(),
            )


async def resolve_target_user(
    ctx: commands.Context, raw_target: str, users_col
) -> tuple[Optional[str], Optional[discord.Member], Optional[dict]]:
    uid = extract_discord_id(raw_target)
    member = None

    if uid and ctx.guild:
        member = ctx.guild.get_member(int(uid))
    elif ctx.guild:
        cleaned = raw_target.strip().lstrip("@")
        member = ctx.guild.get_member_named(cleaned)
        if member is None:
            lowered = cleaned.lower()
            for m in ctx.guild.members:
                if m.name.lower() == lowered or m.display_name.lower() == lowered:
                    member = m
                    break
        if member:
            uid = str(member.id)

    user_doc = None
    if uid:
        user_doc = await users_col.find_one({"discordUserId": uid})
    else:
        lowered = raw_target.strip().lstrip("@").lower()
        user_doc = await users_col.find_one(
            {"$or": [{"kickUsernameLower": lowered}, {"discordTag": raw_target.strip()}]}
        )
        if user_doc:
            uid = user_doc["discordUserId"]
            if ctx.guild:
                member = ctx.guild.get_member(int(uid))

    return uid, member, user_doc


def register_commands(bot: BrokerAllianceBot) -> None:
    @bot.command(name="help")
    async def cmd_help(ctx: commands.Context, command_name: Optional[str] = None):
        await ctx.reply(embed=build_help_embed(command_name))

    @bot.command(name="payways")
    async def cmd_payways(ctx: commands.Context):
        uid = str(ctx.author.id)
        user_doc = await bot.db.users.find_one({"discordUserId": uid})
        embed = build_payways_embed(user_doc, str(ctx.author))
        dm_view = PaywaysManagerView(
            owner_id=ctx.author.id,
            db=bot.db,
            telemetry_cache=bot.telemetry_cache,
            alert_fn=bot.payout_log.alert_anti_alt_conflict,
            ephemeral_mode=False,
        )
        try:
            await ctx.author.send(embed=embed, view=dm_view)
            await ctx.reply("Sent your private `,payways` manager to your DMs.")
        except discord.Forbidden:
            launcher = PaywaysLauncherView(
                owner_id=ctx.author.id,
                db=bot.db,
                telemetry_cache=bot.telemetry_cache,
                alert_fn=bot.payout_log.alert_anti_alt_conflict,
            )
            await ctx.reply(
                "Your DMs are closed. Click below to manage `USDT_POLYGON` & `C_WALLET` privately (ephemeral):",
                view=launcher,
            )

    @bot.command(name="mykick")
    async def cmd_mykick(ctx: commands.Context, kick_username: Optional[str] = None):
        if not kick_username:
            await ctx.reply("Usage: `,mykick <kick_username>`")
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
                f"Your Kick username is already linked to `{res['kick_username']}`. "
                "Changes require staff approval (`,unlinkkick @user`)."
                if res.get("already_linked")
                else f"Linked your Discord account 1-to-1 to Kick username `{res['kick_username']}`."
            )
            await ctx.reply(msg)
        else:
            await ctx.reply(res["message"])

    @bot.command(name="kk")
    async def cmd_kk(ctx: commands.Context, *, target: Optional[str] = None):
        if not target:
            rows = []
            cursor = bot.db.users.find(
                {"kickUsernameLower": {"$type": "string"}},
                {"discordUserId": 1, "kickUsername": 1, "kickUsernameLower": 1},
            )
            async for doc in cursor:
                stats = bot.tracker.get_stats(doc["kickUsernameLower"])
                rows.append(
                    (
                        stats.message_count,
                        stats.active_span_minutes,
                        doc["discordUserId"],
                        doc["kickUsername"],
                    )
                )

            rows.sort(key=lambda item: (item[0], item[1]), reverse=True)
            top_10 = rows[:10]

            embed = discord.Embed(
                title=f"Live Kick Leaderboard — Top 10 ({bot.cfg.kick_channel_slug})",
                color=discord.Color.green(),
            )
            if not top_10:
                embed.description = "No registered Kick members tracked in the current session yet."
            else:
                lines = [
                    f"**#{idx}** <@{uid}> (`{kname}`) — **{msgs}** msgs (`{span:.1f}m` span)"
                    for idx, (msgs, span, uid, kname) in enumerate(top_10, start=1)
                ]
                embed.description = "\n".join(lines)

            active = bot.session_service.get_active_session()
            if active:
                embed.set_footer(text=f"Session: {active['sessionId']}")
            await ctx.reply(embed=embed)
            return

        uid, member, user_doc = await resolve_target_user(ctx, target, bot.db.users)
        if not uid and not user_doc:
            await ctx.reply(f"Could not find member `{target}`.")
            return

        kick_username = user_doc.get("kickUsername") if user_doc else None
        if kick_username:
            stats = bot.tracker.get_stats(kick_username)
            msg_count = stats.message_count
            span_min = stats.active_span_minutes
            burst = detect_rapid_fire_burst(
                stats.recent_timestamps,
                window_seconds=bot.cfg.burst_window_seconds,
                max_messages=bot.cfg.burst_max_messages,
            )
        else:
            msg_count = 0
            span_min = 0.0
            burst = {"is_burst": False, "reason": None}

        is_flagged = bool(user_doc.get("ineligible") or user_doc.get("altSuspect")) if user_doc else False
        if is_flagged:
            burst_status = f"Flagged ({user_doc.get('ineligibleReason') or 'Alt-Suspect / Ineligible'})"
        elif burst["is_burst"]:
            burst_status = f"Burst Warning ({burst['reason']})"
        else:
            burst_status = "Clean (No burst spam)"

        caller_is_staff = is_staff_member(ctx.author, bot.cfg.staff_role_id)
        payways_text = format_payways_summary(user_doc, masked=not caller_is_staff)

        display_name = str(member) if member else (user_doc.get("discordTag") if user_doc else uid)
        embed = discord.Embed(
            title=f"Member Kick Stats — {display_name}",
            color=discord.Color.red() if (is_flagged or burst["is_burst"]) else discord.Color.blurple(),
        )
        embed.add_field(
            name="Linked Kick",
            value=f"`{kick_username}`" if kick_username else "Not linked (`,mykick <name>`)",
            inline=True,
        )
        embed.add_field(name="Kick Messages", value=str(msg_count), inline=True)
        embed.add_field(name="Active Chat Span", value=f"{span_min:.1f}m", inline=True)
        embed.add_field(name="Burst / Alt Status", value=burst_status, inline=False)
        embed.add_field(
            name="Payout Details" + ("" if caller_is_staff else " (Masked)"),
            value=payways_text,
            inline=False,
        )
        await ctx.reply(embed=embed)

    @bot.command(name="newstream", aliases=["resetstream", "sessioncode"])
    async def cmd_newstream(ctx: commands.Context, secret_code: Optional[str] = None):
        if not is_staff_member(ctx.author, bot.cfg.staff_role_id):
            await ctx.reply("Only staff/admins can start a new stream session.")
            return

        res = await bot.session_service.new_stream(
            secret_code=secret_code,
            admin_id=str(ctx.author.id),
            tracker=bot.tracker,
            telemetry_cache=bot.telemetry_cache,
            min_messages=bot.cfg.min_messages,
            min_spread_minutes=bot.cfg.min_spread_minutes,
        )
        prev = res["previous_summary"]
        new_sess = res["new_session"]

        lines = []
        if prev:
            lines.append(
                f"**Archived Previous Stream:** `{prev['sessionId']}` "
                f"(Kick viewers: {prev['totalKickViewers']}, Kick msgs: {prev['totalKickMessages']}, "
                f"Eligible: {prev['eligibleKickViewers']}, Claims: {prev['totalVerifiedClaims']})"
            )
        lines.append(f"**New Stream Session:** `{new_sess['sessionId']}`")
        lines.append(
            f"**Stream Verification Code:** `{new_sess['code']}`"
            if new_sess.get("code")
            else "**Stream Verification Code:** None (optional)"
        )
        lines.append("Live `KickChatTracker` counters reset for the new day.")

        await bot.payout_log.log_admin_action(
            title="New Stream Session Started",
            description=f"Triggered by <@{ctx.author.id}>\n" + "\n".join(lines),
        )
        await ctx.reply("\n".join(lines))

    @bot.command(name="unlinkkick", aliases=["unlink"])
    async def cmd_unlinkkick(ctx: commands.Context, target: Optional[str] = None):
        if not is_staff_member(ctx.author, bot.cfg.staff_role_id):
            await ctx.reply("Only staff/admins can run `,unlinkkick`.")
            return
        target_id = extract_discord_id(target)
        if not target_id:
            await ctx.reply("Usage: `,unlinkkick <@user | user_id>`")
            return

        res = await bot.db.users.update_one(
            {"discordUserId": target_id},
            {"$set": {"kickUsername": None}, "$unset": {"kickUsernameLower": ""}},
        )
        bot.telemetry_cache.sync_identity(target_id, kick_username=None)
        if res.matched_count:
            await bot.payout_log.log_admin_action(
                title="Kick Username Unlinked",
                description=f"Staff <@{ctx.author.id}> unlinked Kick account for <@{target_id}> (`{target_id}`).",
            )
            await ctx.reply(f"Unlinked Kick username for <@{target_id}>. They can now run `,mykick` again.")
        else:
            await ctx.reply(f"No user record found for `{target_id}`.")

    @bot.command(name="unflag")
    async def cmd_unflag(ctx: commands.Context, target: Optional[str] = None):
        if not is_staff_member(ctx.author, bot.cfg.staff_role_id):
            await ctx.reply("Only staff/admins can run `,unflag`.")
            return
        target_id = extract_discord_id(target)
        if not target_id:
            await ctx.reply("Usage: `,unflag <@user | user_id>`")
            return
        res = await bot.db.users.update_one(
            {"discordUserId": target_id},
            {
                "$set": {
                    "ineligible": False,
                    "altSuspect": False,
                    "ineligibleReason": None,
                    "flaggedAt": None,
                }
            },
        )
        bot.telemetry_cache.sync_identity(target_id, ineligible=False, ineligible_reason=None)
        await ctx.reply(
            f"Cleared alt-suspect / ineligible flags for <@{target_id}>."
            if res.matched_count
            else f"No record found for `{target_id}`."
        )

    @bot.command(name="exportpayouts", aliases=["payouts"])
    async def cmd_exportpayouts(ctx: commands.Context, session_id: Optional[str] = None):
        if not is_staff_member(ctx.author, bot.cfg.staff_role_id):
            await ctx.reply("Only staff/admins can export payouts.")
            return
        target_sid = session_id or bot.session_service.get_active_session_id()
        if not target_sid:
            await ctx.reply("No active session found.")
            return

        claims = [
            c
            async for c in bot.db.payout_claims.find({"sessionId": target_sid}).sort(
                "verifiedAt", 1
            )
        ]
        if not claims:
            await ctx.reply(f"No verified payout claims found for `{target_sid}`.")
            return

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "discordUserId",
                "kickUsername",
                "USDT_POLYGON",
                "C_WALLET",
                "kickMessageCount",
                "kickActiveSpanMinutes",
                "verifiedAt",
            ]
        )
        for c in claims:
            writer.writerow(
                [
                    c["discordUserId"],
                    c["kickUsername"],
                    c.get("usdtPolygon") or "",
                    c.get("cWallet") or "",
                    c.get("kickMessageCount", 0),
                    c.get("kickActiveSpanMinutes", 0),
                    c["verifiedAt"].isoformat() if c.get("verifiedAt") else "",
                ]
            )

        file = discord.File(
            fp=io.BytesIO(buf.getvalue().encode("utf-8")),
            filename=f"payouts-{target_sid}.csv",
        )
        await ctx.reply(f"Verified claims for `{target_sid}`: **{len(claims)}**", file=file)


async def run_bot() -> None:
    cfg = load_config(validate=True)
    bot = BrokerAllianceBot(cfg)
    register_commands(bot)

    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, lambda: asyncio.create_task(bot.close()))
            except NotImplementedError:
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
