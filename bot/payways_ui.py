from typing import Any, Awaitable, Callable, Dict, Optional
import discord

from bot.anti_alt import (
    format_payways_summary,
    normalize_bank,
    normalize_crypto,
    normalize_upi,
    remove_payway,
    save_payway,
)


def build_payways_embed(user_doc: Optional[dict], member_name: str) -> discord.Embed:
    embed = discord.Embed(
        title="Broker Alliance — Saved Payment Methods",
        description=(
            "Manage your payout details privately below. Every UPI ID, Bank Account, and Crypto "
            "address is globally locked 1-to-1 to prevent alt abuse."
        ),
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name=f"Account: {member_name}",
        value=format_payways_summary(user_doc, masked=False),
        inline=False,
    )
    return embed


class UpiModal(discord.ui.Modal, title="Add / Edit UPI ID"):
    upi_input = discord.ui.TextInput(
        label="UPI ID",
        placeholder="example@okaxis",
        min_length=4,
        max_length=100,
    )

    def __init__(self, parent_view: "PaywaysManagerView"):
        super().__init__()
        self.parent_view = parent_view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        parsed = normalize_upi(self.upi_input.value)
        if not parsed:
            await interaction.response.send_message(
                "Invalid UPI ID format (must contain `@` and no spaces).", ephemeral=True
            )
            return

        res = await save_payway(
            discord_user_id=str(interaction.user.id),
            discord_tag=str(interaction.user),
            method_type="upi",
            display_value=parsed["display"],
            unique_lower=parsed["lower"],
            users_col=self.parent_view.db.users,
            telemetry_cache=self.parent_view.telemetry_cache,
            alert_fn=self.parent_view.alert_fn,
        )
        await self.parent_view.handle_mutation_response(interaction, res)


class BankModal(discord.ui.Modal, title="Add / Edit Bank Details"):
    holder_input = discord.ui.TextInput(
        label="Account Holder Name",
        placeholder="Full legal name",
        min_length=2,
        max_length=80,
    )
    account_input = discord.ui.TextInput(
        label="Account Number",
        placeholder="Digits only",
        min_length=6,
        max_length=30,
    )
    ifsc_input = discord.ui.TextInput(
        label="IFSC / Routing Code",
        placeholder="HDFC0001234",
        min_length=4,
        max_length=20,
    )

    def __init__(self, parent_view: "PaywaysManagerView"):
        super().__init__()
        self.parent_view = parent_view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        parsed = normalize_bank(
            self.holder_input.value, self.account_input.value, self.ifsc_input.value
        )
        if not parsed:
            await interaction.response.send_message(
                "Invalid Bank details. Check holder name, account number, and IFSC.",
                ephemeral=True,
            )
            return

        res = await save_payway(
            discord_user_id=str(interaction.user.id),
            discord_tag=str(interaction.user),
            method_type="bank",
            display_value=parsed["display"],
            unique_lower=parsed["lower"],
            users_col=self.parent_view.db.users,
            telemetry_cache=self.parent_view.telemetry_cache,
            alert_fn=self.parent_view.alert_fn,
        )
        await self.parent_view.handle_mutation_response(interaction, res)


class CryptoModal(discord.ui.Modal, title="Add / Edit Crypto Details"):
    network_input = discord.ui.TextInput(
        label="Network / Platform",
        placeholder="TRC20 / BEP20 / Binance Pay",
        min_length=2,
        max_length=40,
    )
    address_input = discord.ui.TextInput(
        label="Wallet Address or Pay ID",
        placeholder="Paste wallet address or Pay ID",
        min_length=6,
        max_length=120,
    )

    def __init__(self, parent_view: "PaywaysManagerView"):
        super().__init__()
        self.parent_view = parent_view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        parsed = normalize_crypto(self.network_input.value, self.address_input.value)
        if not parsed:
            await interaction.response.send_message(
                "Invalid Crypto details. Ensure network and address/ID have no invalid spaces.",
                ephemeral=True,
            )
            return

        res = await save_payway(
            discord_user_id=str(interaction.user.id),
            discord_tag=str(interaction.user),
            method_type="crypto",
            display_value=parsed["display"],
            unique_lower=parsed["lower"],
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
                "These payment controls belong to another user.", ephemeral=True
            )
            return False
        return True

    async def handle_mutation_response(
        self, interaction: discord.Interaction, res: Dict[str, Any]
    ) -> None:
        if not res.get("ok"):
            await interaction.response.send_message(res["message"], ephemeral=self.ephemeral_mode)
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

    @discord.ui.button(label="Add / Edit UPI", style=discord.ButtonStyle.primary, row=0)
    async def btn_upi(self, interaction: discord.Interaction, _btn: discord.ui.Button):
        await interaction.response.send_modal(UpiModal(self))

    @discord.ui.button(label="Add / Edit Bank", style=discord.ButtonStyle.primary, row=0)
    async def btn_bank(self, interaction: discord.Interaction, _btn: discord.ui.Button):
        await interaction.response.send_modal(BankModal(self))

    @discord.ui.button(label="Add / Edit Crypto", style=discord.ButtonStyle.primary, row=0)
    async def btn_crypto(self, interaction: discord.Interaction, _btn: discord.ui.Button):
        await interaction.response.send_modal(CryptoModal(self))

    @discord.ui.button(label="Remove UPI", style=discord.ButtonStyle.danger, row=1)
    async def btn_rm_upi(self, interaction: discord.Interaction, _btn: discord.ui.Button):
        await self._remove_method(interaction, "upi")

    @discord.ui.button(label="Remove Bank", style=discord.ButtonStyle.danger, row=1)
    async def btn_rm_bank(self, interaction: discord.Interaction, _btn: discord.ui.Button):
        await self._remove_method(interaction, "bank")

    @discord.ui.button(label="Remove Crypto", style=discord.ButtonStyle.danger, row=1)
    async def btn_rm_crypto(self, interaction: discord.Interaction, _btn: discord.ui.Button):
        await self._remove_method(interaction, "crypto")


class PaywaysLauncherView(discord.ui.View):
    """Fallback in-channel button that opens Payways ephemerally when DMs are disabled."""

    def __init__(self, owner_id: int, db: Any, telemetry_cache: Any, alert_fn: Any):
        super().__init__(timeout=180)
        self.owner_id = owner_id
        self.db = db
        self.telemetry_cache = telemetry_cache
        self.alert_fn = alert_fn

    @discord.ui.button(
        label="Open My Payment Methods (Private)", style=discord.ButtonStyle.success
    )
    async def open_private(self, interaction: discord.Interaction, _btn: discord.ui.Button):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Run `,payways` to open your own private payment menu.", ephemeral=True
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
