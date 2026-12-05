from typing import Any, Awaitable, Callable, Dict, Optional
import discord

from bot.anti_alt import format_payways_summary, remove_payway, save_payway


def build_payways_embed(user_doc: Optional[dict], member_name: str) -> discord.Embed:
    embed = discord.Embed(
        title="Broker Alliance — Saved Payout Methods",
        description=(
            "Manage your **USDT_POLYGON** and **C_WALLET** payout details privately below.\n"
            "All addresses and wallet IDs are strictly locked 1-to-1 across Discord accounts."
        ),
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name=f"Account: {member_name}",
        value=format_payways_summary(user_doc, masked=False),
        inline=False,
    )
    return embed


class UsdtPolygonModal(discord.ui.Modal, title="Add / Edit USDT (Polygon)"):
    address_input = discord.ui.TextInput(
        label="USDT Polygon EVM Address",
        placeholder="0x1234567890abcdef1234567890abcdef12345678",
        min_length=42,
        max_length=42,
    )

    def __init__(self, parent_view: "PaywaysManagerView"):
        super().__init__()
        self.parent_view = parent_view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        res = await save_payway(
            discord_user_id=str(interaction.user.id),
            discord_tag=str(interaction.user),
            method_type="USDT_POLYGON",
            raw_value=self.address_input.value,
            users_col=self.parent_view.db.users,
            telemetry_cache=self.parent_view.telemetry_cache,
            alert_fn=self.parent_view.alert_fn,
        )
        await self.parent_view.handle_mutation_response(interaction, res)


class CWalletModal(discord.ui.Modal, title="Add / Edit C Wallet"):
    cwallet_input = discord.ui.TextInput(
        label="C Wallet ID / Handle / Address",
        placeholder="Enter your C Wallet ID or address",
        min_length=2,
        max_length=120,
    )

    def __init__(self, parent_view: "PaywaysManagerView"):
        super().__init__()
        self.parent_view = parent_view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        res = await save_payway(
            discord_user_id=str(interaction.user.id),
            discord_tag=str(interaction.user),
            method_type="C_WALLET",
            raw_value=self.cwallet_input.value,
            users_col=self.parent_view.db.users,
            telemetry_cache=self.parent_view.telemetry_cache,
            alert_fn=self.parent_view.alert_fn,
        )
        await self.parent_view.handle_mutation_response(interaction, res)


class PaywaysManagerView(discord.ui.View):
    def __init__(
        self,
        owner_id: int,
        db: Any,
        telemetry_cache: Any,
        alert_fn: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
        ephemeral_mode: bool = False,
    ):
        super().__init__(timeout=300)
        self.owner_id = owner_id
        self.db = db
        self.telemetry_cache = telemetry_cache
        self.alert_fn = alert_fn
        self.ephemeral_mode = ephemeral_mode

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "These payout controls belong to another member.", ephemeral=True
            )
            return False
        return True

    async def handle_mutation_response(
        self, interaction: discord.Interaction, res: Dict[str, Any]
    ) -> None:
        if not res.get("ok"):
            await interaction.response.send_message(res["message"], ephemeral=True)
            return

        user_doc = await self.db.users.find_one({"discordUserId": str(self.owner_id)})
        embed = build_payways_embed(user_doc, str(interaction.user))
        await interaction.response.edit_message(
            content=f"Saved **{res['label']}**.", embed=embed, view=self
        )

    async def _remove_method(self, interaction: discord.Interaction, method_type: str) -> None:
        res = await remove_payway(
            discord_user_id=str(self.owner_id),
            method_type=method_type,
            users_col=self.db.users,
            telemetry_cache=self.telemetry_cache,
        )
        user_doc = await self.db.users.find_one({"discordUserId": str(self.owner_id)})
        embed = build_payways_embed(user_doc, str(interaction.user))
        await interaction.response.edit_message(
            content=f"Removed **{res['label']}**.", embed=embed, view=self
        )

    @discord.ui.button(label="Add / Edit USDT (Polygon)", style=discord.ButtonStyle.primary, row=0)
    async def btn_usdt(self, interaction: discord.Interaction, _btn: discord.ui.Button):
        await interaction.response.send_modal(UsdtPolygonModal(self))

    @discord.ui.button(label="Add / Edit C Wallet", style=discord.ButtonStyle.primary, row=0)
    async def btn_cwallet(self, interaction: discord.Interaction, _btn: discord.ui.Button):
        await interaction.response.send_modal(CWalletModal(self))

    @discord.ui.button(label="Remove USDT (Polygon)", style=discord.ButtonStyle.danger, row=1)
    async def btn_rm_usdt(self, interaction: discord.Interaction, _btn: discord.ui.Button):
        await self._remove_method(interaction, "USDT_POLYGON")

    @discord.ui.button(label="Remove C Wallet", style=discord.ButtonStyle.danger, row=1)
    async def btn_rm_cwallet(self, interaction: discord.Interaction, _btn: discord.ui.Button):
        await self._remove_method(interaction, "C_WALLET")


class PaywaysLauncherView(discord.ui.View):
    """Fallback in-channel button that opens Payways ephemerally when DMs are disabled."""

    def __init__(self, owner_id: int, db: Any, telemetry_cache: Any, alert_fn: Any):
        super().__init__(timeout=180)
        self.owner_id = owner_id
        self.db = db
        self.telemetry_cache = telemetry_cache
        self.alert_fn = alert_fn

    @discord.ui.button(
        label="Open My Payout Methods (Private)", style=discord.ButtonStyle.success
    )
    async def open_private(self, interaction: discord.Interaction, _btn: discord.ui.Button):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Run `,payways` to open your own private payout menu.", ephemeral=True
            )
            return
        user_doc = await self.db.users.find_one({"discordUserId": str(self.owner_id)})
        view = PaywaysManagerView(
            owner_id=self.owner_id,
            db=self.db,
            telemetry_cache=self.telemetry_cache,
            alert_fn=self.alert_fn,
            ephemeral_mode=True,
        )
        await interaction.response.send_message(
            embed=build_payways_embed(user_doc, str(interaction.user)),
            view=view,
            ephemeral=True,
        )
