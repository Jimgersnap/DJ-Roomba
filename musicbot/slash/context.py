"""
SlashContext: wraps discord.Interaction to provide the same context
objects (guild, author, player, permissions) that cmd_ methods use.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Optional, Union

import discord

from musicbot import exceptions
from musicbot.permissions import PermissionGroup
from musicbot.slash.responses import defer, invoke_response

if TYPE_CHECKING:
    from musicbot.bot import MusicBot
    from musicbot.constructs import GuildSpecificData
    from musicbot.player import MusicPlayer

log = logging.getLogger(__name__)


class SlashContext:
    """
    Provides guild, author, channel, permissions, and player access
    for a slash command interaction — mirroring the injected parameters
    that cmd_ methods receive from the prefix command dispatcher.
    """

    def __init__(self, interaction: discord.Interaction, bot: "MusicBot") -> None:
        self.interaction = interaction
        self.bot = bot
        self.guild: Optional[discord.Guild] = interaction.guild
        self.author: Union[discord.Member, discord.User] = interaction.user
        self.channel = interaction.channel
        self.ssd: Optional[GuildSpecificData] = (
            bot.server_data[interaction.guild.id] if interaction.guild else None
        )
        self.permissions: PermissionGroup = bot.permissions.for_user(interaction.user)

    def check_allowed(self, command: str, sub: str = "") -> None:
        """
        Apply the same rules MusicBot.on_message applies to prefix commands.
        Runs before every slash command, and before buttons that act like one.

        :param: command:  Name of the prefix command, without `cmd_`.
        :raises:  CommandError or PermissionsError if the user can't use it here.
        """
        is_owner = self.author.id == self.bot.config.owner_id

        if self.guild and not self.bot.can_listen_in(
            self.guild, self.interaction.channel_id
        ):
            raise exceptions.CommandError("I don't take commands in this channel.")

        if self.bot.is_blocked(self.author):
            log.warning(
                "User in block list: %(id)s/%(name)s  tried command: %(command)s",
                {"id": self.author.id, "name": self.author, "command": command},
            )
            raise exceptions.PermissionsError("You are blocked from using this bot.")

        if command in self.permissions.ignore_non_voice:
            self.bot.check_ignore_non_voice(self.guild, self.author)

        if is_owner:
            return

        if not self.permissions.can_use_command(command, sub):
            raise exceptions.PermissionsError(
                "This command is not allowed for your permissions group:  %(group)s",
                fmt_args={"group": self.permissions.name},
            )

        # The owner_only decorator needs a message to check, so check it here.
        if hasattr(getattr(self.bot, f"cmd_{command}"), "admin_only"):
            raise exceptions.PermissionsError("Only the owner can use this command.")

    def require_guild(self) -> discord.Guild:
        """Return the guild or raise CommandError if not in a server."""
        if not self.guild:
            raise exceptions.CommandError(
                "This command can only be used in a server."
            )
        return self.guild

    def get_player_in(self) -> Optional["MusicPlayer"]:
        """Return the active player for this guild without creating one."""
        if self.guild:
            return self.bot.get_player_in(self.guild)
        return None

    async def get_player(self) -> "MusicPlayer":
        """
        Return the guild's music player, creating one if SummonNoVoice allows it.
        Raises CommandError if the user is not in a voice channel.
        """
        if not self.guild or not isinstance(self.author, discord.Member):
            raise exceptions.CommandError(
                "This command requires you to be in a voice channel."
            )
        if not self.author.voice or not self.author.voice.channel:
            raise exceptions.CommandError(
                "This command requires you to be in a voice channel."
            )
        if self.permissions.summonplay and not self.get_player_in():
            # Joining a channel can take longer than Discord waits for an answer.
            await defer(self.interaction)
        return await self.bot.get_player(
            self.author.voice.channel,
            create=self.permissions.summonplay,
        )

    def unpause(self, player: "MusicPlayer") -> None:
        """Resume the music before a song is added, if UnpausePlayerOnPlay is on."""
        if self.bot.config.auto_unpause_on_play and player.is_paused:
            player.resume()

    async def play(self, query: str, **options: Any) -> None:
        """
        Add a song or playlist to the queue, and tell the user about it.

        :param: options:  Passed to MusicBot._cmd_play, such as `head`.
        """
        # Finding the song can take longer than Discord waits for an answer.
        await defer(self.interaction)
        player = await self.get_player()

        self.unpause(player)
        response = await self.bot._cmd_play(
            None,  # message, slash commands don't have one.
            player,
            self.channel,
            self.guild,
            self.author,
            self.permissions,
            [],  # leftover_args
            query,
            **options,
        )
        await invoke_response(self.interaction, response)
