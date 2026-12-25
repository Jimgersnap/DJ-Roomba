"""
Slash commands — Phase 2: core playback.
/play  /pause  /resume  /stop  /skip  /volume
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Optional

import discord
from discord import app_commands

from musicbot.slash.context import SlashContext
from musicbot.slash.responses import invoke_response

if TYPE_CHECKING:
    from musicbot.bot import MusicBot

log = logging.getLogger(__name__)


def register(bot: "MusicBot") -> None:
    """Register all playback slash commands with the bot's CommandTree."""

    # ------------------------------------------------------------------ #
    #  /play                                                               #
    # ------------------------------------------------------------------ #

    @bot.tree.command(
        name="play",
        description="Add a song or playlist to the queue. Accepts URLs or search terms.",
    )
    @app_commands.describe(query="Song name, URL, or playlist link")
    async def slash_play(interaction: discord.Interaction, query: str) -> None:
        await SlashContext(interaction, bot).play(query, head=False)

    # ------------------------------------------------------------------ #
    #  /pause                                                              #
    # ------------------------------------------------------------------ #

    @bot.tree.command(name="pause", description="Pause the currently playing song.")
    async def slash_pause(interaction: discord.Interaction) -> None:
        ctx = SlashContext(interaction, bot)
        player = await ctx.get_player()
        response = await bot.cmd_pause(ssd_=ctx.ssd, player=player)
        await invoke_response(interaction, response)

    # ------------------------------------------------------------------ #
    #  /resume                                                             #
    # ------------------------------------------------------------------ #

    @bot.tree.command(name="resume", description="Resume paused playback.")
    async def slash_resume(interaction: discord.Interaction) -> None:
        ctx = SlashContext(interaction, bot)
        player = await ctx.get_player()
        response = await bot.cmd_resume(ssd_=ctx.ssd, player=player)
        await invoke_response(interaction, response)

    # ------------------------------------------------------------------ #
    #  /stop                                                               #
    # ------------------------------------------------------------------ #

    @bot.tree.command(
        name="stop",
        description="Stop playback and clear the entire queue.",
    )
    async def slash_stop(interaction: discord.Interaction) -> None:
        ctx = SlashContext(interaction, bot)
        player = await ctx.get_player()
        response = await bot.cmd_stop(ssd_=ctx.ssd, player=player, author=ctx.author)
        await invoke_response(interaction, response)

    # ------------------------------------------------------------------ #
    #  /skip                                                               #
    # ------------------------------------------------------------------ #

    @bot.tree.command(
        name="skip",
        description="Skip or vote to skip the current song.",
    )
    @app_commands.describe(force="Force skip without a vote (requires InstaSkip permission).")
    async def slash_skip(
        interaction: discord.Interaction, force: bool = False
    ) -> None:
        ctx = SlashContext(interaction, bot)
        player = await ctx.get_player()
        response = await bot.cmd_skip(
            ssd_=ctx.ssd,
            guild=ctx.require_guild(),
            player=player,
            author=ctx.author,
            message=None,
            permissions=ctx.permissions,
            voice_channel=player.voice_client.channel,
            param="force" if force else "",
        )
        await invoke_response(interaction, response)

    # ------------------------------------------------------------------ #
    #  /volume                                                             #
    # ------------------------------------------------------------------ #

    @bot.tree.command(
        name="volume",
        description="Set the playback volume (1–100), or check the current level.",
    )
    @app_commands.describe(level="Volume level from 1 to 100. Leave blank to check.")
    async def slash_volume(
        interaction: discord.Interaction, level: Optional[int] = None
    ) -> None:
        ctx = SlashContext(interaction, bot)
        player = await ctx.get_player()

        new_volume = "" if level is None else str(level)
        response = await bot.cmd_volume(
            ssd_=ctx.ssd, player=player, new_volume=new_volume
        )
        await invoke_response(interaction, response)
