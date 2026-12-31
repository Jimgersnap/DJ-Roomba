"""
Slash commands — Phase 7: admin.
/blockuser  /blocksong  /restart  /shutdown  /clean
/checkupdates  /resetplaylist  /setname  /setnick  /setavatar
/language  /id  /pldump
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Optional, Union

import discord
from discord import app_commands

from musicbot.constructs import Response
from musicbot.i18n import _D
from musicbot.slash.context import SlashContext
from musicbot.slash.responses import (
    defer,
    invoke_response,
    report_error,
    respond,
    respond_with_embed,
)

if TYPE_CHECKING:
    from musicbot.bot import MusicBot

log = logging.getLogger(__name__)


# ------------------------------------------------------------------ #
#  Shutdown confirmation view                                          #
# ------------------------------------------------------------------ #


class ShutdownConfirmView(discord.ui.View):
    """Requires the owner to confirm before shutting the bot down."""

    def __init__(self, bot: "MusicBot", guild: discord.Guild) -> None:
        super().__init__(timeout=30)
        self.bot = bot
        self.guild = guild

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        await report_error(interaction, error)

    async def _answer(self, interaction: discord.Interaction, text: str) -> None:
        """Show `text` in place of the question and the buttons."""
        embed = Response(text)
        self.bot.add_footer(embed)
        await interaction.response.edit_message(embed=embed, view=None)

    @discord.ui.button(label="Confirm Shutdown", style=discord.ButtonStyle.danger)
    async def confirm(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        ssd = self.bot.server_data[self.guild.id]
        await self._answer(interaction, _D("Shutting down...", ssd))
        await self.bot.cmd_shutdown(guild=self.guild, channel=interaction.channel)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        ssd = self.bot.server_data[self.guild.id]
        await self._answer(interaction, _D("Shutdown cancelled.", ssd))


# ------------------------------------------------------------------ #
#  Registration                                                        #
# ------------------------------------------------------------------ #


def register(bot: "MusicBot") -> None:
    """Register all admin slash commands with the bot's CommandTree."""

    # ---------------------------------------------------------------- #
    #  /blockuser                                                        #
    # ---------------------------------------------------------------- #

    blockuser_group = app_commands.Group(
        name="blockuser",
        description="Manage the user block list.",
    )

    async def run_blockuser(
        interaction: discord.Interaction, option: str, user: discord.Member
    ) -> None:
        response = await bot.cmd_blockuser(
            ssd_=SlashContext(interaction, bot).ssd,
            user_mentions=[user],
            option=option,
            leftover_args=[],
        )
        await invoke_response(interaction, response, ephemeral=True)

    @blockuser_group.command(
        name="add", description="Block a user from using DJ Roomba."
    )
    @app_commands.describe(user="The member to block.")
    async def blockuser_add(
        interaction: discord.Interaction, user: discord.Member
    ) -> None:
        await run_blockuser(interaction, "add", user)

    @blockuser_group.command(name="remove", description="Unblock a user.")
    @app_commands.describe(user="The member to unblock.")
    async def blockuser_remove(
        interaction: discord.Interaction, user: discord.Member
    ) -> None:
        await run_blockuser(interaction, "remove", user)

    @blockuser_group.command(
        name="status", description="Check whether a user is blocked."
    )
    @app_commands.describe(user="The member to check.")
    async def blockuser_status(
        interaction: discord.Interaction, user: discord.Member
    ) -> None:
        await run_blockuser(interaction, "status", user)

    bot.tree.add_command(blockuser_group)

    # ---------------------------------------------------------------- #
    #  /blocksong                                                        #
    # ---------------------------------------------------------------- #

    blocksong_group = app_commands.Group(
        name="blocksong",
        description="Manage the song block list.",
    )

    @blocksong_group.command(
        name="add",
        description="Block a song URL or title keyword. Omit to block the current song.",
    )
    @app_commands.describe(subject="URL or title keyword to block.")
    async def blocksong_add(
        interaction: discord.Interaction, subject: Optional[str] = None
    ) -> None:
        ctx = SlashContext(interaction, bot)
        guild = ctx.require_guild()
        _player = ctx.get_player_in()

        song_subject = subject or ""
        response = await bot.cmd_blocksong(
            ssd_=ctx.ssd,
            guild=guild,
            _player=_player,
            option="add",
            leftover_args=[],
            song_subject=song_subject,
        )
        await invoke_response(interaction, response)

    @blocksong_group.command(
        name="remove",
        description="Remove a song URL or keyword from the block list.",
    )
    @app_commands.describe(subject="URL or title keyword to unblock.")
    async def blocksong_remove(
        interaction: discord.Interaction, subject: Optional[str] = None
    ) -> None:
        ctx = SlashContext(interaction, bot)
        guild = ctx.require_guild()
        _player = ctx.get_player_in()

        song_subject = subject or ""
        response = await bot.cmd_blocksong(
            ssd_=ctx.ssd,
            guild=guild,
            _player=_player,
            option="remove",
            leftover_args=[],
            song_subject=song_subject,
        )
        await invoke_response(interaction, response)

    bot.tree.add_command(blocksong_group)

    # ---------------------------------------------------------------- #
    #  /restart                                                          #
    # ---------------------------------------------------------------- #

    @bot.tree.command(
        name="restart",
        description="Restart DJ Roomba.",
    )
    @app_commands.describe(
        mode="How to restart. Default: soft (reload without process restart)."
    )
    @app_commands.choices(
        mode=[
            app_commands.Choice(
                name="Soft — reload without process restart (default)", value="soft"
            ),
            app_commands.Choice(name="Full — restart the entire process", value="full"),
            app_commands.Choice(
                name="Upgrade — update everything then restart", value="upgrade"
            ),
            app_commands.Choice(
                name="Upgit — update source code then restart", value="upgit"
            ),
            app_commands.Choice(
                name="Uppip — update pip packages then restart", value="uppip"
            ),
        ]
    )
    async def slash_restart(
        interaction: discord.Interaction,
        mode: Optional[app_commands.Choice[str]] = None,
    ) -> None:
        ctx = SlashContext(interaction, bot)
        guild = ctx.require_guild()

        # Discord needs an answer, and cmd_restart sends its own message.
        await respond(interaction, _D("Restarting...", ctx.ssd), ephemeral=True)
        await bot.cmd_restart(
            _player=ctx.get_player_in(),
            guild=guild,
            channel=interaction.channel,
            opt=mode.value if mode else "soft",
        )

    # ---------------------------------------------------------------- #
    #  /shutdown                                                         #
    # ---------------------------------------------------------------- #

    @bot.tree.command(
        name="shutdown",
        description="Shut down DJ Roomba completely.",
    )
    async def slash_shutdown(interaction: discord.Interaction) -> None:
        ctx = SlashContext(interaction, bot)
        guild = ctx.require_guild()

        view = ShutdownConfirmView(bot, guild)
        question = _D("Are you sure you want to shut down DJ Roomba?", ctx.ssd)
        await respond_with_embed(
            interaction, Response(question), view=view, ephemeral=True
        )

    # ---------------------------------------------------------------- #
    #  /clean                                                            #
    # ---------------------------------------------------------------- #

    @bot.tree.command(
        name="clean",
        description="Remove DJ Roomba messages and command invocations from this channel.",
    )
    @app_commands.describe(
        count="Number of messages to search through (default 50, max 500)."
    )
    async def slash_clean(interaction: discord.Interaction, count: int = 50) -> None:
        ctx = SlashContext(interaction, bot)
        guild = ctx.require_guild()

        # Purging can take longer than Discord waits for an answer.
        await defer(interaction, ephemeral=True)
        response = await bot.cmd_clean(
            ssd_=ctx.ssd,
            message=None,
            channel=interaction.channel,
            guild=guild,
            author=ctx.author,
            search_range_str=str(abs(count)),
        )
        await invoke_response(interaction, response, ephemeral=True)

    # ---------------------------------------------------------------- #
    #  /checkupdates                                                     #
    # ---------------------------------------------------------------- #

    @bot.tree.command(
        name="checkupdates",
        description="Check for DJ Roomba and dependency updates.",
    )
    async def slash_checkupdates(interaction: discord.Interaction) -> None:
        ctx = SlashContext(interaction, bot)

        await defer(interaction)
        response = await bot.cmd_checkupdates(ssd_=ctx.ssd, channel=interaction.channel)
        await invoke_response(interaction, response)

    # ---------------------------------------------------------------- #
    #  /resetplaylist                                                    #
    # ---------------------------------------------------------------- #

    @bot.tree.command(
        name="resetplaylist",
        description="Start the current auto playlist from the beginning.",
    )
    async def slash_resetplaylist(interaction: discord.Interaction) -> None:
        ctx = SlashContext(interaction, bot)
        guild = ctx.require_guild()
        player = await ctx.get_player()
        response = await bot.cmd_resetplaylist(ssd_=ctx.ssd, guild=guild, player=player)
        await invoke_response(interaction, response)

    # ---------------------------------------------------------------- #
    #  /setname                                                          #
    # ---------------------------------------------------------------- #

    @bot.tree.command(
        name="setname",
        description="Change DJ Roomba's Discord username.",
    )
    @app_commands.describe(name="New username.")
    async def slash_setname(interaction: discord.Interaction, name: str) -> None:
        ctx = SlashContext(interaction, bot)
        response = await bot.cmd_setname(ssd_=ctx.ssd, leftover_args=[], name=name)
        await invoke_response(interaction, response)

    # ---------------------------------------------------------------- #
    #  /setnick                                                          #
    # ---------------------------------------------------------------- #

    @bot.tree.command(
        name="setnick",
        description="Change DJ Roomba's nickname in this server.",
    )
    @app_commands.describe(nick="New server nickname.")
    async def slash_setnick(interaction: discord.Interaction, nick: str) -> None:
        ctx = SlashContext(interaction, bot)
        guild = ctx.require_guild()
        response = await bot.cmd_setnick(
            ssd_=ctx.ssd,
            guild=guild,
            channel=interaction.channel,
            leftover_args=[],
            nick=nick,
        )
        await invoke_response(interaction, response)

    # ---------------------------------------------------------------- #
    #  /setavatar                                                        #
    # ---------------------------------------------------------------- #

    @bot.tree.command(
        name="setavatar",
        description="Change DJ Roomba's avatar to an image URL.",
    )
    @app_commands.describe(url="Direct URL to the new avatar image.")
    async def slash_setavatar(interaction: discord.Interaction, url: str) -> None:
        ctx = SlashContext(interaction, bot)
        await defer(interaction)
        response = await bot.cmd_setavatar(ssd_=ctx.ssd, message=None, av_url=url)
        await invoke_response(interaction, response)

    # ---------------------------------------------------------------- #
    #  /language                                                         #
    # ---------------------------------------------------------------- #

    language_group = app_commands.Group(
        name="language",
        description="Manage the language used for bot messages in this server.",
    )

    @language_group.command(
        name="show", description="Show the current language and available options."
    )
    async def language_show(interaction: discord.Interaction) -> None:
        ctx = SlashContext(interaction, bot)
        response = await bot.cmd_language(ssd_=ctx.ssd, subcmd="show")
        await invoke_response(interaction, response)

    @language_group.command(name="set", description="Set the server language.")
    @app_commands.describe(code="Language locale code, e.g. en_US.")
    async def language_set(interaction: discord.Interaction, code: str) -> None:
        ctx = SlashContext(interaction, bot)
        response = await bot.cmd_language(ssd_=ctx.ssd, subcmd="set", lang_code=code)
        await invoke_response(interaction, response)

    @language_group.command(
        name="reset", description="Reset the server language to the bot default."
    )
    async def language_reset(interaction: discord.Interaction) -> None:
        ctx = SlashContext(interaction, bot)
        response = await bot.cmd_language(ssd_=ctx.ssd, subcmd="reset")
        await invoke_response(interaction, response)

    bot.tree.add_command(language_group)

    # ---------------------------------------------------------------- #
    #  /id                                                               #
    # ---------------------------------------------------------------- #

    @bot.tree.command(
        name="id",
        description="Show the Discord ID of a user or channel.",
    )
    @app_commands.describe(
        user="User to look up.",
        channel="Channel to look up.",
    )
    async def slash_id(
        interaction: discord.Interaction,
        user: Optional[discord.Member] = None,
        channel: Optional[Union[discord.TextChannel, discord.VoiceChannel]] = None,
    ) -> None:
        ssd = SlashContext(interaction, bot).ssd
        if channel and not user:
            await respond(
                interaction,
                _D("The ID for `%(name)s` is `%(id)s`", ssd)
                % {"name": f"#{channel.name}", "id": channel.id},
                ephemeral=True,
            )
            return

        response = await bot.cmd_id(
            ssd_=ssd,
            author=interaction.user,
            user_mentions=[user] if user else [],
        )
        await invoke_response(interaction, response, ephemeral=True)

    # ---------------------------------------------------------------- #
    #  /pldump                                                           #
    # ---------------------------------------------------------------- #

    @bot.tree.command(
        name="pldump",
        description="Save the individual links of a playlist to a file.",
    )
    @app_commands.describe(url="Link to the playlist.")
    async def slash_pldump(interaction: discord.Interaction, url: str) -> None:
        ctx = SlashContext(interaction, bot)
        await defer(interaction, ephemeral=True)
        response = await bot.cmd_pldump(
            ssd_=ctx.ssd, author=ctx.author, song_subject=url
        )
        await invoke_response(interaction, response)
