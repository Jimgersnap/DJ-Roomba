"""
Fakes shared by the tests. Nothing here connects to Discord or YouTube.
Run all tests from the repo folder with:  python -m unittest discover -t . tests
"""

import asyncio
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
if {"musicbot.config", "musicbot.aliases"} & set(sys.modules):
    raise RuntimeError("Use:  python -m unittest discover -t . tests")
_TMP = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
os.chdir(_TMP.name)
shutil.copytree(ROOT / "config", "config", ignore=lambda _, f: {"playlists"} & set(f))
shutil.copyfile("config/example_options.ini", "config/options.ini")
shutil.copyfile("config/example_permissions.ini", "config/permissions.ini")
musicbot.set_write_base(_TMP.name)
os.environ["MUSICBOT_TOKEN"] = "x.y.z"

# pylint: disable=wrong-import-position
from musicbot.i18n import I18n  # noqa: E402, F401
from musicbot.logs import setup_loggers  # noqa: E402

setup_loggers()
logging.disable(logging.CRITICAL)
I18n._i18n_compiled = True
I18n(pathlib.Path(_TMP.name))  # the tests use the English source text.

from musicbot.aliases import Aliases  # noqa: E402, F401
from musicbot.autoplaylist import AutoPlaylistManager  # noqa: E402, F401
from musicbot.bot import MusicBot  # noqa: E402
from musicbot.config import (  # noqa: E402, F401
    STARTUP_OPTIONS,
    Config,
    ConfigDefaults,
    ExtendedConfigParser,
    SongBlocklist,
    UserBlocklist,
)
from musicbot.constructs import GuildSpecificData  # noqa: E402, F401
from musicbot.downloader import Downloader, YtdlpResponseDict  # noqa: E402, F401
from musicbot.entry import (  # noqa: E402, F401
    LocalFilePlaylistEntry,
    URLPlaylistEntry,
)
from musicbot.permissions import (  # noqa: E402, F401
    Permissions,
    PermissionsDefaults,
)
from musicbot.player import (  # noqa: E402
    MusicPlayer,
    MusicPlayerState,
    SourcePlaybackCounter,
)
from musicbot.playlist import Playlist  # noqa: E402
from musicbot.spotify import Spotify, SpotifyPlaylist  # noqa: E402, F401
from musicbot.utils import write_file  # noqa: E402, F401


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


def make_entry(title: str, author: Any = None) -> LocalFilePlaylistEntry:
    """A song for the queue. There is no file behind it."""
    channel = MagicMock(spec=discord.TextChannel) if author else None
    info = make_info(title, __expected_filename=f"{title}.opus")
    playlist = MagicMock()
    playlist.bot.config.default_speed = 1.0
    playlist.bot.config.use_opus_probe = False
    return LocalFilePlaylistEntry(playlist, info, author, channel)


class FakeVoiceClient:
    """Reports the end of playback, like discord.py does after stop()."""

    def __init__(self, guild: Any, members: List[Any]) -> None:
        self.guild = guild
        self.channel = MagicMock(spec=discord.VoiceChannel, guild=guild, id=50)
        self.channel.members = members
        self.after: Any = None
        self.latency = self.average_latency = 0.05
        self._connection = MagicMock()

    async def disconnect(self, *, force: bool) -> None:
        pass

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
    inter.embeds = []
    inter.response = MagicMock(spec=discord.InteractionResponse)
    inter.response.is_done.return_value = False

    async def send(*args: Any, **kwargs: Any) -> Any:
        inter.response.is_done.return_value = True
        embed = kwargs.get("embed")
        text = embed.description if embed else (args or [kwargs.get("content")])[0]
        inter.sent.append(text)
        if embed or args or kwargs.get("content"):
            inter.embeds.append(embed)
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
        entries = [make_entry(t, self.user) for t in titles]
        if entries:
            self.start_playing(player, entries.pop(0))
        player.playlist.entries.extend(entries)
        self.bot.players[self.guild.id] = player
        return player

    @staticmethod
    def start_playing(player: Any, entry: Any) -> None:
        player._current_entry = entry
        player._source = MagicMock(is_broken=False, progress=5.0, session_progress=5.0)
        player._current_player = player.voice_client
        player.voice_client.after = player._playback_finished
        player.state = MusicPlayerState.PLAYING
        player._restarted.set()

    def make_running_player(self, *titles: str) -> MusicPlayer:
        """Like make_player(), but songs from the queue start to play by themselves."""

        async def start(entry: Any) -> None:
            await asyncio.sleep(0.01)
            await player.prepare_equalizer(entry)
            self.start_playing(player, entry)
            player._source = SourcePlaybackCounter(MagicMock(), entry.start_time)

        player = self.make_player(*titles)
        player._start = start  # type: ignore[method-assign]
        for entry in (player.current_entry, *player.playlist.entries):
            if entry:
                entry.playlist = player.playlist
        return self.bot._init_player(player)

    @staticmethod
    def queue_of(player: MusicPlayer) -> List[str]:
        return [e.title for e in player.playlist.entries]
