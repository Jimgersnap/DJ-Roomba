"""
Slash commands — Phase 6: utility.
/np  /botinfo  /botversion  /uptime  /latency  /perms
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Optional

import discord
from discord import app_commands

from musicbot import exceptions
from musicbot.constants import VERSION as BOTVERSION
from musicbot.i18n import _D
from musicbot.slash.context import SlashContext
from musicbot.slash.responses import (
    invoke_response,
    report_error,
    respond,
)

if TYPE_CHECKING:
    from musicbot.bot import MusicBot
    from musicbot.player import MusicPlayer

log = logging.getLogger(__name__)


# ------------------------------------------------------------------ #
#  Now Playing view with control buttons                               #
# ------------------------------------------------------------------ #


class NowPlayingView(discord.ui.View):
    """
    Attaches ⏸/▶ · ⏭ · 🔁 buttons to the now-playing embed.
    Each button follows the same rules as the command it stands for.
    """

    def __init__(self, bot: "MusicBot", player: "MusicPlayer") -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self._player = player
        self.message: Optional[discord.Message] = None
        self._refresh_pause_label()
        self._refresh_repeat_label()

    @property
    def player(self) -> "MusicPlayer":
        """A reconnect makes a new player, while this message stays."""
        guild = self._player.voice_client.guild
        return self.bot.get_player_in(guild) or self._player

    @classmethod
    async def replace_last(
        cls, bot: "MusicBot", player: "MusicPlayer"
    ) -> "NowPlayingView":
        """
        Create a view, and take the buttons off the last one in this server.
        These views have no timeout, so discord.py keeps each one until it is stopped.
        """
        ssd = bot.server_data[player.voice_client.guild.id]
        old, ssd.last_np_view = ssd.last_np_view, cls(bot, player)
        if old:
            old.stop()
            if old.message:
                try:
                    await old.message.edit(view=None)
                except discord.HTTPException:
                    pass  # most likely it was deleted.
        return ssd.last_np_view

    def _refresh_pause_label(self) -> None:
        if self.player.is_paused:
            self.pause_resume_btn.label = "▶ Resume"
            self.pause_resume_btn.style = discord.ButtonStyle.green
        else:
            self.pause_resume_btn.label = "⏸ Pause"
            self.pause_resume_btn.style = discord.ButtonStyle.secondary

    def _refresh_repeat_label(self) -> None:
        if self.player.repeatsong:
            self.repeat_btn.label = "🔁 Song (on)"
            self.repeat_btn.style = discord.ButtonStyle.blurple
        else:
            self.repeat_btn.label = "🔁 Repeat"
            self.repeat_btn.style = discord.ButtonStyle.secondary

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        await report_error(interaction, error)

    async def _check(
        self, interaction: discord.Interaction, command: str
    ) -> SlashContext:
        """Raise an error unless the user could use `command` right now."""
        ctx = SlashContext(interaction, self.bot)
        ctx.check_allowed(command)
        if not ctx.get_player_in():
            raise exceptions.CommandError("Nothing is playing right now.")
        # this raises if the user is not in a voice channel.
        await ctx.get_player()
        return ctx

    @discord.ui.button(label="⏸ Pause", style=discord.ButtonStyle.secondary)
    async def pause_resume_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        command = "resume" if self.player.is_paused else "pause"
        ctx = await self._check(interaction, command)
        if self.player.is_paused:
            self.player.resume()
        elif self.player.is_playing:
            self.player.pause()
        else:
            await interaction.response.send_message(
                _D("Nothing is playing right now.", ctx.ssd), ephemeral=True
            )
            return
        self._refresh_pause_label()
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="⏭ Skip", style=discord.ButtonStyle.secondary)
    async def skip_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        ctx = await self._check(interaction, "skip")
        response = await self.bot.cmd_skip(
            ssd_=ctx.ssd,
            guild=ctx.guild,
            player=self.player,
            author=ctx.author,
            permissions=ctx.permissions,
            voice_channel=self.player.voice_client.channel,
        )
        await invoke_response(interaction, response)

    @discord.ui.button(label="🔁 Repeat", style=discord.ButtonStyle.secondary)
    async def repeat_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._check(interaction, "repeat")
        self.player.repeatsong = not self.player.repeatsong
        self.player.loopqueue = False
        self._refresh_repeat_label()
        await interaction.response.edit_message(view=self)


# ------------------------------------------------------------------ #
#  Registration                                                        #
# ------------------------------------------------------------------ #


def register(bot: "MusicBot") -> None:
    """Register all utility slash commands with the bot's CommandTree."""

    # ---------------------------------------------------------------- #
    #  /np                                                               #
    # ---------------------------------------------------------------- #

    @bot.tree.command(
        name="nowplaying",
        description="Refresh the now-playing message to the bottom of chat.",
    )
    async def slash_np(interaction: discord.Interaction) -> None:
        ctx = SlashContext(interaction, bot)
        guild = ctx.require_guild()

        player = ctx.get_player_in()
        if player and player.starting_entry:
            await respond(
                interaction, bot.get_ready_text(ctx.ssd, player.starting_entry)
            )
            return
        if player is None or not player.current_entry:
            raise exceptions.CommandError("Nothing is playing right now.")

        embed = bot.make_np_message(
            ctx.ssd, player, player.current_entry, show_progress=True
        )
        # Delete the existing auto-NP message to avoid redundancy.
        await bot._delete_np_message(guild)
        view = await NowPlayingView.replace_last(bot, player)

        await interaction.response.send_message(embed=embed, view=view)
        msg: discord.Message = await interaction.original_response()
        try:
            # An answer can only be changed for 15 minutes, a normal message always.
            msg = await msg.fetch()
        except discord.HTTPException:
            pass  # the bot can't read this channel.
        view.message = msg
        bot.server_data[guild.id].last_np_msg = msg

    # ---------------------------------------------------------------- #
    #  /botinfo                                                          #
    # ---------------------------------------------------------------- #

    @bot.tree.command(
        name="botinfo",
        description="Show DJ Roomba version, links, and credits.",
    )
    async def slash_botinfo(interaction: discord.Interaction) -> None:
        response = await bot.cmd_botinfo()
        await invoke_response(interaction, response)

    # ---------------------------------------------------------------- #
    #  /botversion                                                       #
    # ---------------------------------------------------------------- #

    @bot.tree.command(
        name="botversion",
        description="Show the current DJ Roomba version.",
    )
    async def slash_botversion(interaction: discord.Interaction) -> None:
        await respond(
            interaction,
            f"DJ-Roomba GitHub: <https://github.com/Jimgersnap/DJ-Roomba>\n"
            f"Current version: `{BOTVERSION}`",
        )

    # ---------------------------------------------------------------- #
    #  /uptime                                                           #
    # ---------------------------------------------------------------- #

    @bot.tree.command(
        name="uptime",
        description="Show how long DJ Roomba has been running.",
    )
    async def slash_uptime(interaction: discord.Interaction) -> None:
        ctx = SlashContext(interaction, bot)
        response = await bot.cmd_uptime(ssd_=ctx.ssd)
        await invoke_response(interaction, response)

    # ---------------------------------------------------------------- #
    #  /latency                                                          #
    # ---------------------------------------------------------------- #

    @bot.tree.command(
        name="latency",
        description="Show API and voice latency.",
    )
    async def slash_latency(interaction: discord.Interaction) -> None:
        ctx = SlashContext(interaction, bot)
        guild = ctx.require_guild()
        response = await bot.cmd_latency(ssd_=ctx.ssd, guild=guild)
        await invoke_response(interaction, response)

    # ---------------------------------------------------------------- #
    #  /perms                                                            #
    # ---------------------------------------------------------------- #

    @bot.tree.command(
        name="perms",
        description="Show your permissions, or another member's.",
    )
    @app_commands.describe(user="Member to check permissions for. Defaults to you.")
    async def slash_perms(
        interaction: discord.Interaction,
        user: Optional[discord.Member] = None,
    ) -> None:
        ctx = SlashContext(interaction, bot)
        guild = ctx.require_guild()

        # this is only shown to the user, because it is meant as a DM.
        response = await bot.cmd_perms(
            ssd_=ctx.ssd,
            author=ctx.author,
            user_mentions=[user] if user else [],
            guild=guild,
            permissions=ctx.permissions,
            leftover_args=[],
        )
        await invoke_response(interaction, response)
