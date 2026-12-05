from typing import Any, Dict, Optional
import discord


class PayoutLogService:
    """Sends structured embeds to PAYOUT_LOG_CHANNEL_ID for alt-suspects, flags, and payouts."""

    def __init__(self, bot: discord.Client, payout_log_channel_id: Optional[int]):
        self.bot = bot
        self.payout_log_channel_id = payout_log_channel_id
        self._cached_channel: Optional[discord.abc.Messageable] = None

    async def _get_channel(self) -> Optional[discord.abc.Messageable]:
        if self._cached_channel is not None:
            return self._cached_channel
        if not self.payout_log_channel_id:
            return None

        channel = self.bot.get_channel(self.payout_log_channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(self.payout_log_channel_id)
            except Exception as exc:
                print(f"[PayoutLog] Failed to fetch PAYOUT_LOG_CHANNEL_ID: {exc}")
                return None

        if isinstance(channel, discord.abc.Messageable):
            self._cached_channel = channel
            return channel
        return None

    async def alert_anti_alt_conflict(self, payload: Dict[str, Any]) -> None:
        channel = await self._get_channel()
        if not channel:
            print(
                f"[PayoutLog] Alt-Suspect Conflict: {payload['field_label']} "
                f"{payload['value_display']} ({payload['offender_id']} vs {payload['owner_id']})"
            )
            return
        embed = discord.Embed(
            title="Alt-Suspect Conflict Flagged",
            description=(
                f"Duplicate **{payload['field_label']}** submission rejected. "
                "Both Discord accounts have been flagged as **alt-suspects**."
            ),
            color=discord.Color.red(),
        )
        embed.add_field(
            name="Attempted By",
            value=f"<@{payload['offender_id']}> (`{payload['offender_id']}`)",
            inline=True,
        )
        embed.add_field(
            name="Existing Owner",
            value=f"<@{payload['owner_id']}> (`{payload['owner_id']}`)",
            inline=True,
        )
        embed.add_field(
            name="Conflicting Value", value=f"`{payload['value_display']}`", inline=False
        )
        embed.add_field(
            name="Details", value=payload.get("reason", "Unique constraint violation"), inline=False
        )
        await channel.send(embed=embed)

    async def alert_duplicate_screenshot(
        self,
        submitter_id: str,
        submitter_tag: str,
        existing_proof: Dict[str, Any],
        match_type: str,
        distance: int,
        message_url: str,
    ) -> None:
        channel = await self._get_channel()
        if not channel:
            print(
                f"[PayoutLog] Duplicate Screenshot: {submitter_id} reused image from "
                f"{existing_proof.get('discordUserId')} ({match_type}, dist={distance})"
            )
            return
        embed = discord.Embed(
            title="Duplicate / Reused Ticket Screenshot Flagged",
            color=discord.Color.orange(),
        )
        embed.add_field(
            name="Submitted By",
            value=f"<@{submitter_id}> (`{submitter_id}` {submitter_tag})".strip(),
            inline=True,
        )
        embed.add_field(
            name="Original Submitter",
            value=f"<@{existing_proof.get('discordUserId')}> (`{existing_proof.get('discordUserId')}`)",
            inline=True,
        )
        embed.add_field(
            name="Match Type", value=f"{match_type} (distance: {distance})", inline=True
        )
        embed.add_field(
            name="Original Session",
            value=f"`{existing_proof.get('sessionId', 'unknown')}`",
            inline=True,
        )
        embed.add_field(name="Ticket Message", value=message_url or "N/A", inline=False)
        await channel.send(embed=embed)

    async def alert_suspicious_activity(
        self,
        discord_user_id: str,
        discord_tag: str,
        kick_username: str,
        flag_type: str,
        details: str,
        message_url: str,
    ) -> None:
        channel = await self._get_channel()
        if not channel:
            print(
                f"[PayoutLog] Auto-Flag ({flag_type}): {discord_user_id} ({kick_username}) - {details}"
            )
            return
        embed = discord.Embed(
            title=f"Ticket Auto-Flag: {flag_type}",
            color=discord.Color.dark_gold(),
        )
        embed.add_field(
            name="Discord User",
            value=f"<@{discord_user_id}> (`{discord_user_id}` {discord_tag})".strip(),
            inline=True,
        )
        embed.add_field(name="Kick Username", value=f"`{kick_username}`", inline=True)
        embed.add_field(name="Details", value=details, inline=False)
        embed.add_field(name="Ticket Link", value=message_url or "N/A", inline=False)
        await channel.send(embed=embed)

    async def log_admin_action(self, title: str, description: str) -> None:
        channel = await self._get_channel()
        if not channel:
            return
        embed = discord.Embed(
            title=title,
            description=description,
            color=discord.Color.blurple(),
        )
        await channel.send(embed=embed)

    async def log_eligible_payout(self, claim: Dict[str, Any], message_url: str) -> None:
        channel = await self._get_channel()
        if not channel:
            print(
                f"[PayoutLog] Verified Payout: {claim['discordUserId']} ({claim['kickUsername']}) "
                f"USDT={claim.get('usdtPolygon')} C_WALLET={claim.get('cWallet')}"
            )
            return
        embed = discord.Embed(
            title="Ticket Payout Verification Passed",
            color=discord.Color.green(),
        )
        embed.add_field(
            name="Discord User",
            value=f"<@{claim['discordUserId']}> (`{claim['discordUserId']}`)",
            inline=True,
        )
        embed.add_field(name="Kick Username", value=f"`{claim['kickUsername']}`", inline=True)
        embed.add_field(
            name="USDT_POLYGON",
            value=f"`{claim.get('usdtPolygon') or 'Not set'}`",
            inline=False,
        )
        embed.add_field(
            name="C_WALLET",
            value=f"`{claim.get('cWallet') or 'Not set'}`",
            inline=False,
        )
        embed.add_field(name="Kick Messages", value=str(claim["kickMessageCount"]), inline=True)
        embed.add_field(
            name="Kick Active Span", value=f"{claim['kickActiveSpanMinutes']:.1f}m", inline=True
        )
        embed.add_field(name="Session", value=f"`{claim['sessionId']}`", inline=True)
        embed.add_field(name="Ticket Link", value=message_url or "N/A", inline=False)
        await channel.send(embed=embed)
