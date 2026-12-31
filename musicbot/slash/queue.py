"""
Slash commands — Phase 3: queue management.
/queue  /clearqueue  /shufflequeue  /removequeue  /promote  /move
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, List, Optional

import discord
from discord import app_commands

from musicbot import exceptions
from musicbot.i18n import _D
from musicbot.slash.context import SlashContext
from musicbot.slash.responses import (
    invoke_response,
    report_error,
    respond,
    respond_with_embed,
    schedule_delete,
)

if TYPE_CHECKING:
    from musicbot.bot import MusicBot
    from musicbot.player import MusicPlayer

log = logging.getLogger(__name__)


# ------------------------------------------------------------------ #
#  Paginated queue view                                                #
# ------------------------------------------------------------------ #


class QueueView(discord.ui.View):
    """
    Adds ◀ ▶ navigation buttons to the queue embed.
    Buttons are disabled when there is only one page.
    """

    def __init__(
        self,
        bot: "MusicBot",
        player: "MusicPlayer",
        page: int,
        pages_total: int,
    ) -> None:
        super().__init__(timeout=120)
        self.bot = bot
        self.player = player
        self.page = page
        self.pages_total = pages_total
        self.message: Optional[discord.Message] = None

        self._refresh_buttons()

    def _refresh_buttons(self) -> None:
        self.prev_btn.disabled = self.next_btn.disabled = self.pages_total <= 1

    async def _update(self, interaction: discord.Interaction) -> None:
        ctx = SlashContext(interaction, self.bot)
        # a reconnect makes a new player, while this message stays.
        player = ctx.get_player_in() or self.player
        embed, self.page, self.pages_total = self.bot.get_queue_page(
            ctx.ssd, player, self.page, clamp=True
        )
        self._refresh_buttons()
        self.bot.add_footer(embed)
        await interaction.response.edit_message(embed=embed, view=self)

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        SlashContext(interaction, self.bot).check_allowed("queue")
        return True

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        await report_error(interaction, error)

    async def on_timeout(self) -> None:
        self.prev_btn.disabled = True
        self.next_btn.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass
            schedule_delete(self.bot, self.message)

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary)
    async def prev_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self.page = (self.page - 1) % self.pages_total
        await self._update(interaction)

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary)
    async def next_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self.page = (self.page + 1) % self.pages_total
        await self._update(interaction)


# ------------------------------------------------------------------ #
#  Autocomplete helpers                                                #
# ------------------------------------------------------------------ #


async def _queue_position_autocomplete(
    interaction: discord.Interaction,
    current: str,
) -> List[app_commands.Choice[int]]:
    """Autocomplete returning current queue entries by position."""
    bot: "MusicBot" = interaction.client  # type: ignore[assignment]
    if not interaction.guild:
        return []
    player = bot.get_player_in(interaction.guild)
    if not player or not player.playlist.entries:
        return []

    choices = []
    for i, entry in enumerate(player.playlist.entries, 1):
        label = f"{i}. {entry.title}"[:100]
        if current and current not in str(i) and current.lower() not in label.lower():
            continue
        choices.append(app_commands.Choice(name=label, value=i))
        if len(choices) >= 25:
            break
    return choices


# ------------------------------------------------------------------ #
#  Registration                                                        #
# ------------------------------------------------------------------ #


def register(bot: "MusicBot") -> None:
    """Register all queue slash commands with the bot's CommandTree."""

    # ---------------------------------------------------------------- #
    #  /queue                                                            #
    # ---------------------------------------------------------------- #

    @bot.tree.command(
        name="queue",
        description="Show the current song queue with page navigation.",
    )
    @app_commands.describe(page="Page number to jump to (default: 1).")
    async def slash_queue(interaction: discord.Interaction, page: int = 1) -> None:
        ctx = SlashContext(interaction, bot)
        ctx.require_guild()

        player = ctx.get_player_in()
        if player is None:
            raise exceptions.CommandError(
                "I'm not playing anything right now. Start something with `/play`."
            )

        embed, page_index, pages_total = bot.get_queue_page(
            ctx.ssd, player, max(0, page - 1)
        )
        view = QueueView(bot, player, page_index, pages_total)
        msg = await respond_with_embed(interaction, embed, view=view)
        view.message = msg

    # ---------------------------------------------------------------- #
    #  /clearqueue                                                       #
    # ---------------------------------------------------------------- #

    @bot.tree.command(name="clearqueue", description="Clear all songs from the queue.")
    async def slash_clearqueue(interaction: discord.Interaction) -> None:
        ctx = SlashContext(interaction, bot)
        guild = ctx.require_guild()
        _player = ctx.get_player_in()

        response = await bot.cmd_clear(ssd_=ctx.ssd, _player=_player, guild=guild)
        if response:
            await invoke_response(interaction, response)
        else:
            await respond(interaction, _D("Queue cleared.", ctx.ssd))

    # ---------------------------------------------------------------- #
    #  /shufflequeue                                                     #
    # ---------------------------------------------------------------- #

    @bot.tree.command(name="shufflequeue", description="Shuffle the song queue.")
    async def slash_shufflequeue(interaction: discord.Interaction) -> None:
        ctx = SlashContext(interaction, bot)
        player = await ctx.get_player()

        if not player.playlist.entries:
            raise exceptions.CommandError("There's nothing in the queue to shuffle.")

        player.playlist.shuffle()
        await bot.serialize_queue(player.voice_client.guild)
        await respond(interaction, _D("The queue has been shuffled.", ctx.ssd))

    # ---------------------------------------------------------------- #
    #  /removequeue                                                      #
    # ---------------------------------------------------------------- #

    @bot.tree.command(
        name="removequeue",
        description="Remove a song from the queue by position.",
    )
    @app_commands.describe(position="Position of the song to remove.")
    @app_commands.autocomplete(position=_queue_position_autocomplete)
    async def slash_removequeue(
        interaction: discord.Interaction, position: int
    ) -> None:
        ctx = SlashContext(interaction, bot)
        player = await ctx.get_player()
        response = await bot.cmd_remove(
            ssd_=ctx.ssd,
            user_mentions=[],
            author=ctx.author,
            permissions=ctx.permissions,
            player=player,
            leftover_args=[],
            position=str(position),
        )
        await invoke_response(interaction, response)

    # ---------------------------------------------------------------- #
    #  /promote                                                          #
    # ---------------------------------------------------------------- #

    @bot.tree.command(
        name="promote",
        description="Move a queued song to the front so it plays next.",
    )
    @app_commands.describe(position="Position of the song to promote.")
    @app_commands.autocomplete(position=_queue_position_autocomplete)
    async def slash_promote(
        interaction: discord.Interaction, position: Optional[int] = None
    ) -> None:
        ctx = SlashContext(interaction, bot)
        player = await ctx.get_player()

        pos_str = str(position) if position is not None else ""
        response = await bot.cmd_promote(ssd_=ctx.ssd, player=player, position=pos_str)
        await invoke_response(interaction, response)

    # ---------------------------------------------------------------- #
    #  /move                                                             #
    # ---------------------------------------------------------------- #

    @bot.tree.command(
        name="move",
        description="Move a song from one queue position to another.",
    )
    @app_commands.describe(
        from_position="Current position of the song.",
        to_position="Position to move it to.",
    )
    @app_commands.autocomplete(from_position=_queue_position_autocomplete)
    async def slash_move(
        interaction: discord.Interaction,
        from_position: int,
        to_position: int,
    ) -> None:
        ctx = SlashContext(interaction, bot)
        player = await ctx.get_player()
        response = await bot.cmd_move(
            ssd_=ctx.ssd,
            player=player,
            command=str(from_position),
            leftover_args=[str(to_position)],
        )
        await invoke_response(interaction, response)
