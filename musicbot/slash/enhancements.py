"""
Slash commands — Phase 8: enhancements and remaining commands.
"Add to Queue" message context menu, /stream, /autoplaylist group.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Optional

import discord
from discord import app_commands

from musicbot.i18n import _D
from musicbot.slash.context import SlashContext
from musicbot.slash.responses import defer, invoke_response

if TYPE_CHECKING:
    from musicbot.bot import MusicBot

log = logging.getLogger(__name__)

# people write <link> to hide the preview.
_URL_RE = re.compile(r"https?://[^\s<>]+")


# ------------------------------------------------------------------ #
#  Registration                                                        #
# ------------------------------------------------------------------ #


def register(bot: "MusicBot") -> None:
    """Register Phase 8 enhancements with the bot's CommandTree."""

    # ---------------------------------------------------------------- #
    #  "Add to Queue" message context menu                              #
    # ---------------------------------------------------------------- #

    @bot.tree.context_menu(name="Add to Queue")
    async def add_to_queue_ctx(
        interaction: discord.Interaction, message: discord.Message
    ) -> None:
        """Right-click any message → Apps → Add to Queue."""
        ctx = SlashContext(interaction, bot)
        # Extract the first URL from the message.
        match = _URL_RE.search(message.content)
        if not match:
            await interaction.response.send_message(
                _D("No URL found in that message.", ctx.ssd), ephemeral=True
            )
            return

        url = match.group(0).rstrip(".,;!?)*|")  # strip punctuation and Markdown
        await ctx.play(url, head=False)

    # ---------------------------------------------------------------- #
    #  /stream                                                           #
    # ---------------------------------------------------------------- #

    @bot.tree.command(
        name="stream",
        description="Stream a live URL directly without downloading (Twitch, radio, etc.).",
    )
    @app_commands.describe(url="Stream URL to add to the queue.")
    async def slash_stream(interaction: discord.Interaction, url: str) -> None:
        ctx = SlashContext(interaction, bot)
        await defer(interaction)
        player = await ctx.get_player(adds_songs=True)
        response = await bot.cmd_stream(
            ssd_=ctx.ssd,
            player=player,
            channel=interaction.channel,
            author=ctx.author,
            permissions=ctx.permissions,
            message=None,
            song_url=url,
        )
        await invoke_response(interaction, response)

    # ---------------------------------------------------------------- #
    #  /autoplaylist                                                     #
    # ---------------------------------------------------------------- #

    apl_group = app_commands.Group(
        name="autoplaylist",
        description="Manage the auto playlist that plays when the queue is empty.",
    )

    async def run_autoplaylist(
        interaction: discord.Interaction, option: str, url: str = ""
    ) -> None:
        ctx = SlashContext(interaction, bot)
        response = await bot.cmd_autoplaylist(
            ssd_=ctx.ssd,
            guild=ctx.require_guild(),
            author=ctx.author,
            channel=interaction.channel,
            message=None,
            _player=ctx.get_player_in(),
            option=option,
            opt_url=url,
        )
        await invoke_response(interaction, response)

    @apl_group.command(
        name="add",
        description="Add a URL to the auto playlist. Omit to add the current song.",
    )
    @app_commands.describe(
        url="URL to add. Leave blank to add the currently playing song."
    )
    async def apl_add(
        interaction: discord.Interaction, url: Optional[str] = None
    ) -> None:
        await run_autoplaylist(interaction, "add", url or "")

    @apl_group.command(
        name="remove",
        description="Remove a URL from the auto playlist. Omit to remove the current song.",
    )
    @app_commands.describe(
        url="URL to remove. Leave blank to remove the currently playing song."
    )
    async def apl_remove(
        interaction: discord.Interaction, url: Optional[str] = None
    ) -> None:
        await run_autoplaylist(interaction, "remove", url or "")

    @apl_group.command(
        name="show",
        description="Show the current auto playlist and all available playlists.",
    )
    async def apl_show(interaction: discord.Interaction) -> None:
        await run_autoplaylist(interaction, "show")

    @apl_group.command(
        name="restart",
        description="Reload the auto playlist from disk and refresh the player queue.",
    )
    async def apl_restart(interaction: discord.Interaction) -> None:
        await run_autoplaylist(interaction, "restart")

    bot.tree.add_command(apl_group)
