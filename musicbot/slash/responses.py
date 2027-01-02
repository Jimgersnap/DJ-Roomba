"""
Response utilities for slash command interactions.

Handles the interaction response lifecycle: immediate send, deferred
followup, ephemeral errors, and optional auto-delete.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, List, Optional

import discord

from musicbot import exceptions
from musicbot.constants import MUSICBOT_EMBED_COLOR_ERROR, MUSICBOT_EMBED_COLOR_NORMAL
from musicbot.constructs import MusicBotResponse
from musicbot.i18n import _D

if TYPE_CHECKING:
    from musicbot.bot import MusicBot

log = logging.getLogger(__name__)


def schedule_delete(
    bot: "MusicBot", msg: discord.Message, delay: Optional[float] = None
) -> None:
    """
    Delete a message after `delay` seconds, or after DeleteDelayShort.
    It stays if there is no delay or if DeleteMessages is off.
    """
    if delay is None:
        delay = bot.config.delete_delay_short
    if not delay or not bot.config.delete_messages:
        return

    bot.create_task(bot._wait_delete_msg(msg, delay), name="MB_DeleteSlashResponse")


async def respond(
    interaction: discord.Interaction,
    content: str,
    *,
    ephemeral: bool = False,
) -> None:
    """
    Send an embed response to a slash command interaction.
    Works whether the interaction has been deferred or not.
    """
    embed = discord.Embed(
        description=content,
        color=discord.Colour.from_str(MUSICBOT_EMBED_COLOR_NORMAL),
    )
    msg = await respond_with_embed(interaction, embed, ephemeral=ephemeral)
    if not ephemeral:
        schedule_delete(interaction.client, msg)


async def respond_with_embed(
    interaction: discord.Interaction,
    embed: discord.Embed,
    *,
    ephemeral: bool = False,
    view: Optional[discord.ui.View] = None,
    files: Optional[List[discord.File]] = None,
) -> discord.Message:
    """
    Send a pre-built embed as a slash command response.
    Returns the sent message for later editing or deletion.
    """
    interaction.client.add_footer(embed)  # type: ignore[attr-defined]
    kwargs: dict = {"embed": embed, "ephemeral": ephemeral}
    if view is not None:
        kwargs["view"] = view
    if files:
        kwargs["files"] = files

    if interaction.response.is_done():
        return await interaction.followup.send(**kwargs, wait=True)
    await interaction.response.send_message(**kwargs)
    return await interaction.original_response()


async def respond_error(
    interaction: discord.Interaction,
    content: str,
) -> None:
    """Send an ephemeral error embed. Only the invoker sees it."""
    embed = discord.Embed(
        description=content,
        color=discord.Colour.from_str(MUSICBOT_EMBED_COLOR_ERROR),
    )
    interaction.client.add_footer(embed)  # type: ignore[attr-defined]
    if interaction.response.is_done():
        await interaction.followup.send(embed=embed, ephemeral=True)
    else:
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def report_error(interaction: discord.Interaction, error: Exception) -> None:
    """
    Show an error from a command or button to the user who caused it.
    Restart and shutdown signals close the bot, as MusicBot.on_error does.
    """
    original = getattr(error, "original", error)
    guild = interaction.guild
    ssd = interaction.client.server_data[guild.id] if guild else None
    if isinstance(original, exceptions.Signal):
        interaction.client.exit_signal = original
        await interaction.client.logout()
        return

    if not isinstance(original, exceptions.MusicbotException):
        log.error("Unhandled slash command error", exc_info=error)
        await respond_error(
            interaction,
            _D("Something went wrong. My log has the details.", ssd),
        )
        return

    name = interaction.command.qualified_name if interaction.command else "button"
    log.warning(
        "Error in %(command)s: %(err_name)s: %(err_text)s",
        {
            "command": name,
            "err_name": type(original).__name__,
            "err_text": original,
        },
        exc_info=interaction.client._get_trace(original),
    )
    msg = _D(original.message, ssd)
    if original.fmt_args:
        try:
            msg = msg % original.fmt_args
        except (KeyError, TypeError):
            pass
    await respond_error(interaction, msg)


async def invoke_response(
    interaction: discord.Interaction,
    response: Optional[MusicBotResponse],
    *,
    ephemeral: bool = False,
) -> None:
    """
    Send a MusicBotResponse (Response / ErrorResponse) as an interaction
    response, and delete it later like the prefix commands do.
    Responses meant for a DM to the user are only shown to that user.
    """
    if response is None:
        return
    ephemeral = ephemeral or response.send_to == interaction.user
    msg = await respond_with_embed(
        interaction, response, ephemeral=ephemeral, files=response.files
    )
    if not ephemeral:
        schedule_delete(interaction.client, msg, response.delete_after)


async def defer(
    interaction: discord.Interaction,
    *,
    ephemeral: bool = False,
) -> None:
    """
    Defer an interaction response for long-running operations.
    Must be called within 3 seconds of the interaction, before any other response.
    """
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=ephemeral)
