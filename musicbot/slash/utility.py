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
from musicbot.slash.context import SlashContext
from musicbot.slash.responses import (
    invoke_response,
    report_error,
    respond,
    respond_with_embed,
)

if TYPE_CHECKING:
    from musicbot.bot import MusicBot
    from musicbot.player import MusicPlayer

log = logging.getLogger(__name__)

# What one press of a button changes.
SEEK_STEP: int = 15  # seconds
VOLUME_STEP: int = 5  # percent


# ------------------------------------------------------------------ #
#  Now Playing view with control buttons                               #
# ------------------------------------------------------------------ #


class NowPlayingView(discord.ui.View):
    """
    Attaches one row of buttons to the now-playing embed:  ⏪ ⏸/▶ ⏩ ⏭ ⋯
    Discord allows only 5 in a row, so ⋯ switches to the others:  🔁 🔉 🔊 ⋯
    Each button follows the same rules as the command it stands for.
    They have no text, because longer rows do not fit on a phone.
    """

    def __init__(self, bot: "MusicBot", player: "MusicPlayer") -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self._player = player
        self.message: Optional[discord.Message] = None
        self._shows_more = False
        self._show_row()
        self._refresh_buttons()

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

    def _show_row(self) -> None:
        """Show the main buttons or the others, always in one row."""
        row = [
            self.seek_back_btn,
            self.pause_resume_btn,
            self.seek_forward_btn,
            self.skip_btn,
        ]
        if self._shows_more:
            row = [self.repeat_btn, self.volume_down_btn, self.volume_up_btn]
        self.clear_items()
        for button in (*row, self.more_btn):
            self.add_item(button)

    def _refresh_buttons(self) -> None:
        """Make the buttons show the settings of the player."""
        styles = discord.ButtonStyle
        paused, repeats = self.player.is_paused, self.player.repeatsong
        self.pause_resume_btn.emoji = "▶️" if paused else "⏸️"
        self.pause_resume_btn.style = styles.green if paused else styles.secondary
        self.repeat_btn.style = styles.blurple if repeats else styles.secondary
        self.volume_up_btn.label = f"{round(self.player.volume * 100)}%"

    async def update_message(self) -> None:
        """Show settings that were changed with a command."""
        self._refresh_buttons()
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass  # most likely it was deleted.

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        await report_error(interaction, error)

    async def _check(
        self, interaction: discord.Interaction, command: str, change: str = ""
    ) -> SlashContext:
        """Log the button, or raise an error if the user can't use `command` now."""
        ctx = SlashContext(interaction, self.bot)
        ctx.check_allowed(command)
        if not ctx.get_player_in():
            raise exceptions.CommandError(
                "Nothing is playing. Add a song with `/play`."
            )
        # this raises if the user is not in a voice channel.
        await ctx.get_player()
        log.info(
            "Button from %(id)s/%(name)s: %(command)s",
            {
                "id": ctx.author.id,
                "name": ctx.author,
                "command": f"{command} {change}".strip(),
            },
        )
        return ctx

    async def _seek(self, interaction: discord.Interaction, step: int) -> None:
        """Go `step` seconds forward or back, but not before the start."""
        ctx = await self._check(interaction, "seek", f"{step:+}")
        await interaction.response.defer()
        await self.player.wait_until_restarted()
        await self.bot.cmd_seek(
            ssd_=ctx.ssd,
            guild=ctx.require_guild(),
            player=self.player,
            leftover_args=[],
            seek_time=f"{step:+}" if self.player.progress + step > 0 else "0",
        )

    async def _change_volume(self, interaction: discord.Interaction, step: int) -> None:
        """Change the volume by `step` percent, but keep it from 1 to 100."""
        ctx = await self._check(interaction, "volume", f"{step:+}")
        await interaction.response.defer()
        volume = round(self.player.volume * 100) + step
        await self.bot.cmd_volume(
            ssd_=ctx.ssd,
            player=self.player,
            new_volume=str(min(max(volume, 1), 100)),
        )

    @discord.ui.button(emoji="⏪")
    async def seek_back_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._seek(interaction, -SEEK_STEP)

    @discord.ui.button(emoji="⏸️")
    async def pause_resume_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        command = "resume" if self.player.is_paused else "pause"
        await self._check(interaction, command)
        if self.player.is_paused:
            self.player.resume()
        elif self.player.is_playing:
            self.player.pause()
        else:
            raise exceptions.CommandError(
                "Nothing is playing. Add a song with `/play`."
            )
        self._refresh_buttons()
        await interaction.response.edit_message(view=self)

    @discord.ui.button(emoji="⏩")
    async def seek_forward_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._seek(interaction, SEEK_STEP)

    @discord.ui.button(emoji="⏭️")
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

    @discord.ui.button(emoji="🔁")
    async def repeat_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._check(interaction, "repeat")
        self.player.repeatsong = not self.player.repeatsong
        self.player.loopqueue = False
        self._refresh_buttons()
        await interaction.response.edit_message(view=self)

    @discord.ui.button(emoji="🔉")
    async def volume_down_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._change_volume(interaction, -VOLUME_STEP)

    @discord.ui.button(emoji="🔊")
    async def volume_up_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._change_volume(interaction, VOLUME_STEP)

    @discord.ui.button(label="⋯")
    async def more_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._check(interaction, "nowplaying", "⋯")
        self._shows_more = not self._shows_more
        self._show_row()
        self._refresh_buttons()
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
            raise exceptions.CommandError(
                "Nothing is playing. Add a song with `/play`."
            )

        embed = bot.make_np_message(
            ctx.ssd, player, player.current_entry, show_progress=True
        )
        # Delete the existing auto-NP message to avoid redundancy.
        await bot._delete_np_message(guild)
        view = await NowPlayingView.replace_last(bot, player)

        msg = await respond_with_embed(interaction, embed, view=view)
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
        description="Show DJ-Roomba version, links, and credits.",
    )
    async def slash_botinfo(interaction: discord.Interaction) -> None:
        response = await bot.cmd_botinfo()
        await invoke_response(interaction, response)

    # ---------------------------------------------------------------- #
    #  /botversion                                                       #
    # ---------------------------------------------------------------- #

    @bot.tree.command(
        name="botversion",
        description="Show the current DJ-Roomba version.",
    )
    async def slash_botversion(interaction: discord.Interaction) -> None:
        ssd = SlashContext(interaction, bot).ssd
        await invoke_response(interaction, await bot.cmd_botversion(ssd_=ssd))

    # ---------------------------------------------------------------- #
    #  /uptime                                                           #
    # ---------------------------------------------------------------- #

    @bot.tree.command(
        name="uptime",
        description="Show how long DJ-Roomba has been running.",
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
