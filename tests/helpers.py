"""
Fakes shared by the tests. Nothing here connects to Discord or YouTube.
Run all tests from the repo folder with:  python -m unittest discover -t . tests
"""

import asyncio
import datetime
import logging
import os
import pathlib
import shutil
import sys
import tempfile
import unittest
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock

import discord

import musicbot

ROOT = pathlib.Path(__file__).resolve().parent.parent
OWNER_ID = 1

# The bot writes config and data files, so give it a folder of its own.
# It picks its paths on import, and must not touch the real config.
if "musicbot.config" in sys.modules:
    raise RuntimeError("Use:  python -m unittest discover -t . tests")
_TMP = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
os.chdir(_TMP.name)
shutil.copytree(ROOT / "config", "config", ignore=lambda _, f: {"playlists"} & set(f))
shutil.copyfile("config/example_options.ini", "config/options.ini")
shutil.copyfile("config/example_permissions.ini", "config/permissions.ini")
musicbot.set_write_base(_TMP.name)
os.environ["MUSICBOT_TOKEN"] = "x.y.z"

# pylint: disable=wrong-import-position
from musicbot.i18n import I18n  # noqa: E402
from musicbot.logs import setup_loggers  # noqa: E402

setup_loggers()
logging.disable(logging.CRITICAL)
I18n._i18n_compiled = True  # the tests use the English source text.
I18n()

from musicbot.bot import MusicBot  # noqa: E402
from musicbot.downloader import YtdlpResponseDict  # noqa: E402
from musicbot.player import MusicPlayer, MusicPlayerState  # noqa: E402
from musicbot.playlist import Playlist  # noqa: E402


def make_info(title: str, **extra: Any) -> YtdlpResponseDict:
    """What the downloader returns for one song."""
    url = f"https://example.com/{title}"
    return YtdlpResponseDict(
        {
            "__input_subject": url,
            "_type": "video",
            "id": title,
            "title": title,
            "url": url,
            "webpage_url": url,
            "extractor": "youtube",
            "duration": 100,
            **extra,
        }
    )


class FakeEntry:
    """A playlist entry that has no file behind it."""

    def __init__(self, title: str, author: Any = None) -> None:
        self.title = title
        self.url = f"https://example.com/{title}"
        self.author = author
        self.channel = MagicMock() if author else None
        self.from_auto_playlist = author is None
        self.duration = 100
        self.duration_td = datetime.timedelta(seconds=100)
        self.start_time = 0.0
        self.playback_speed = 1.0
        self.filename = f"{title}.opus"
        self.is_downloading = False
        self.is_downloaded = True
        self.thumbnail_url = ""
        self.info = MagicMock(input_subject=self.url)

    def __repr__(self) -> str:
        return self.title

    def set_start_time(self, seconds: float) -> None:
        self.start_time = seconds

    def set_playback_speed(self, speed: float) -> None:
        self.playback_speed = speed


class FakeVoiceClient:
    """Reports the end of playback, like discord.py does after stop()."""

    def __init__(self, guild: Any, members: List[Any]) -> None:
        self.guild = guild
        self.channel = MagicMock(spec=discord.VoiceChannel, guild=guild, id=50)
        self.channel.members = members
        self.after: Any = None
        self.latency = self.average_latency = 0.05

    def is_connected(self) -> bool:
        return True

    def pause(self) -> None:
        pass

    def resume(self) -> None:
        pass

    def stop(self) -> None:
        after, self.after = self.after, None
        if after:
            after()


class FakeTyping:
    """Works with both `await` and `async with`, like the real one."""

    def __await__(self) -> Any:
        return iter(())

    async def __aenter__(self) -> None:
        pass

    async def __aexit__(self, *_args: Any) -> None:
        pass


def make_member(user_id: int) -> Any:
    member = MagicMock(spec=discord.Member, id=user_id, roles=[], bot=False)
    member.name = f"user{user_id}"
    member.voice.deaf = False
    member.voice.self_deaf = False
    return member


def make_interaction(bot: MusicBot, user: Any, guild: Any, data: Dict[str, Any]) -> Any:
    """An interaction that saves everything it was asked to send in `sent`."""
    inter = MagicMock(spec=discord.Interaction)
    inter.client = bot
    inter.user = user
    inter.guild = guild
    inter.channel = MagicMock(spec=discord.TextChannel, id=5, guild=guild)
    inter.channel.typing.return_value = FakeTyping()
    inter.channel_id = 5
    inter.data = data
    inter.type = discord.InteractionType.application_command
    inter.sent = []
    inter.response = MagicMock(spec=discord.InteractionResponse)
    inter.response.is_done.return_value = False

    async def send(*args: Any, **kwargs: Any) -> Any:
        inter.response.is_done.return_value = True
        embed = kwargs.get("embed")
        text = embed.description if embed else (args or [kwargs.get("content")])[0]
        inter.sent.append(text)
        return AsyncMock(spec=discord.Message)

    async def defer(**_kwargs: Any) -> None:
        inter.response.is_done.return_value = True

    inter.response.send_message.side_effect = send
    inter.response.edit_message.side_effect = send
    inter.response.defer.side_effect = defer
    inter.followup = MagicMock()
    inter.followup.send.side_effect = send
    return inter


class BotTestCase(unittest.IsolatedAsyncioTestCase):
    """Gives each test a real MusicBot that is not connected to anything."""

    def setUp(self) -> None:
        self.bot = MusicBot()
        self.bot.config.owner_id = OWNER_ID
        self.bot.permissions.set_owner_id(OWNER_ID)
        self.owner = make_member(OWNER_ID)
        self.user = make_member(2)
        self.guild = MagicMock(
            spec=discord.Guild, id=10, channels=[], voice_channels=[]
        )
        self.guild.name = "guild"
        for member in (self.owner, self.user):
            member.guild = self.guild
            member.voice.channel = MagicMock(spec=discord.VoiceChannel, id=50)
            member.voice.channel.guild = self.guild

    async def asyncSetUp(self) -> None:
        self.bot.loop = asyncio.get_running_loop()
        self.bot.safe_send_message = AsyncMock()  # type: ignore[method-assign]
        self.bot.serialize_queue = AsyncMock()  # type: ignore[method-assign]
        self.bot.update_now_playing_status = AsyncMock()  # type: ignore[method-assign]

    def make_player(self, *titles: str) -> MusicPlayer:
        """A player that plays the first of `titles`, with the rest in its queue."""
        voice = FakeVoiceClient(self.guild, [self.owner, self.user])
        player = MusicPlayer(self.bot, voice, Playlist(self.bot))
        entries = [FakeEntry(t, self.user) for t in titles]
        if entries:
            self.start_playing(player, entries.pop(0))
        player.playlist.entries.extend(entries)
        self.bot.players[self.guild.id] = player
        return player

    @staticmethod
    def start_playing(player: Any, entry: Any) -> None:
        player._current_entry = entry
        player._current_player = player.voice_client
        player.voice_client.after = player._playback_finished
        player.state = MusicPlayerState.PLAYING

    @staticmethod
    def queue_of(player: MusicPlayer) -> List[str]:
        return [e.title for e in player.playlist.entries]
