"""Shared ◀ ▶ buttons for messages with more than one page."""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional

import discord

from musicbot.slash.responses import report_error, schedule_delete

if TYPE_CHECKING:
    from musicbot.bot import MusicBot


class PagedView(discord.ui.View):
    """
    Adds ◀ ▶ buttons to a message. Subclasses show the page in `show_page`.
    The message is deleted when nobody used it for `timeout` seconds.
    """

    def __init__(
        self, bot: "MusicBot", page: int, pages_total: int, *, timeout: float
    ) -> None:
        super().__init__(timeout=timeout)
        self.bot = bot
        self.page = page
        self.pages_total = pages_total
        self.message: Optional[discord.Message] = None

    async def show_page(self, interaction: discord.Interaction) -> None:
        """Change the message to show the page `self.page`, counted from 0."""
        raise NotImplementedError

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        await report_error(interaction, error)

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True  # type: ignore[attr-defined]
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass
            schedule_delete(self.bot, self.message)

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary, row=1)
    async def prev_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self.page = (self.page - 1) % self.pages_total
        await self.show_page(interaction)

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary, row=1)
    async def next_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self.page = (self.page + 1) % self.pages_total
        await self.show_page(interaction)
