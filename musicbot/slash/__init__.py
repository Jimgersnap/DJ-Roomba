"""
DJ-Roomba slash commands package.
Call setup() once from MusicBot.__init__ to register all commands
and the global error handler with the bot's CommandTree.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Mapping

import discord
from discord import app_commands

from musicbot.slash.context import SlashContext
from musicbot.slash.responses import report_error

if TYPE_CHECKING:
    from musicbot.bot import MusicBot

log = logging.getLogger(__name__)

# Slash commands whose name differs from the prefix command they stand for.
# Permissions are always checked with the prefix command name.
PREFIX_NAMES = {
    "Add to Queue": "play",
    "clearqueue": "clear",
    "removequeue": "remove",
    "shufflequeue": "shuffle",
}


def get_command_text(data: Mapping[str, Any]) -> str:
    """A command as the user sees it, like `/play query:some song`."""
    text = f"/{data.get('name', '')}"
    options = data.get("options", [])
    while options:
        for option in options:
            value = f":{option['value']}" if "value" in option else ""
            text += f" {option['name']}{value}"
        # only a sub-command has more options, and it is the only option then.
        options = options[0].get("options", [])
    return text


class GatedCommandTree(app_commands.CommandTree):
    """A CommandTree that checks block list, channels and permissions first."""

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        data = interaction.data or {}
        name = data.get("name", "")
        # options of type 1 are sub-commands.
        subs = [o["name"] for o in data.get("options", []) if o["type"] == 1]
        try:
            SlashContext(interaction, self.client).check_allowed(
                PREFIX_NAMES.get(name, name), subs[0] if subs else ""
            )
            if interaction.type is not discord.InteractionType.autocomplete:
                user = interaction.user
                log.info(
                    "Slash command from %(id)s/%(name)s: %(command)s",
                    {"id": user.id, "name": user, "command": get_command_text(data)},
                )
            return True
        except Exception as e:  # pylint: disable=broad-exception-caught
            # autocomplete has no way to show an error.
            if interaction.type is not discord.InteractionType.autocomplete:
                await report_error(interaction, e)
            return False


def setup(bot: "MusicBot") -> None:
    """Register all slash commands and the global error handler."""
    from musicbot.slash import (
        admin,
        control,
        enhancements,
        playback,
        playback_options,
        queue,
        utility,
    )

    playback.register(bot)
    playback_options.register(bot)
    queue.register(bot)
    control.register(bot)
    utility.register(bot)
    admin.register(bot)
    enhancements.register(bot)

    @bot.tree.error
    async def on_tree_error(
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        await report_error(interaction, error)
