from typing import Any, Dict, Optional
import discord


class PayoutLogService:
    """Sends structured embeds to PAYOUT_LOG_CHANNEL_ID for payouts, anti-alt, and flags."""

    def __init__(self, bot: discord.Client, payout_log_channel_id: int):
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
            return
        embed = discord.Embed(
            title="Anti-Alt Violation Flagged",
            description=(
                f"Duplicate **{payload['field_label']}** submission blocked. "
                "Both Discord accounts have been marked **ineligible**."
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
        embed.add_field(name="Details", value=payload.get("reason", "1-to-1-to-1 conflict"), inline=False)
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
            return
        embed = discord.Embed(
            title="Duplicate / Reused Screenshot Rejected",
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
        embed.add_field(name="Rejected Message", value=message_url or "N/A", inline=False)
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
            return
        embed = discord.Embed(
            title=f"Auto-Flagged Proof Submission: {flag_type}",
            color=discord.Color.dark_gold(),
        )
        embed.add_field(
            name="Discord User",
            value=f"<@{discord_user_id}> (`{discord_user_id}` {discord_tag})".strip(),
            inline=True,
        )
        embed.add_field(name="Kick Username", value=f"`{kick_username}`", inline=True)
        embed.add_field(name="Details", value=details, inline=False)
        embed.add_field(name="Proof Link", value=message_url or "N/A", inline=False)
        await channel.send(embed=embed)

    async def log_eligible_payout(self, claim: Dict[str, Any], message_url: str) -> None:
        channel = await self._get_channel()
        if not channel:
            return
        embed = discord.Embed(
            title="Eligible Payout Verified",
            color=discord.Color.green(),
        )
        embed.add_field(
            name="Discord User",
            value=f"<@{claim['discordUserId']}> (`{claim['discordUserId']}`)",
            inline=True,
        )
        embed.add_field(name="Kick Username", value=f"`{claim['kickUsername']}`", inline=True)
        embed.add_field(
            name="Payout ID",
            value=f"`{claim.get('payoutId') or 'NOT_SET (!setpayout)'}`",
            inline=True,
        )
        embed.add_field(name="Kick Messages", value=str(claim["kickMessageCount"]), inline=True)
        embed.add_field(
            name="Kick Active Span", value=f"{claim['kickActiveSpanMinutes']:.1f}m", inline=True
        )
        embed.add_field(name="Discord Messages", value=str(claim.get("discordMessageCount", 0)), inline=True)
        embed.add_field(
            name="Session",
            value=f"`{claim['sessionId']}` (code: `{claim['sessionCode']}`)",
            inline=False,
        )
        embed.add_field(name="Proof Link", value=message_url or "N/A", inline=False)
        await channel.send(embed=embed)
