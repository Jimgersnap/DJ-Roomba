"""Prefix commands and events."""

import copy
import pathlib
import unittest
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from musicbot import exceptions

from .helpers import BotTestCase, MusicBot, make_entry, make_info


class OnMessageTest(BotTestCase):
    async def ran(self, text: str) -> bool:
        """True if the message `text` runs the shuffle command."""
        calls = []

        async def cmd_shuffle(guild: Any) -> None:
            calls.append(guild)

        bot: Any = self.bot
        bot.cmd_shuffle = cmd_shuffle
        bot.wait_until_ready = AsyncMock()
        bot._connection.user = MagicMock(spec=discord.ClientUser, id=99)
        channel = MagicMock(spec=discord.TextChannel, id=5, guild=self.guild)
        message = MagicMock(spec=discord.Message, content=text, channel=channel)
        message.author = self.owner
        message.guild = self.guild
        await bot.on_message(message)
        return bool(calls)

    async def test_prefix(self) -> None:
        prefix = self.bot.config.command_prefix
        for mentions in (True, False):
            self.bot.config.commands_via_mention = mentions
            self.assertTrue(await self.ran(f"{prefix}shuffle"))
            self.assertFalse(await self.ran("xshuffle"))
            self.assertFalse(await self.ran("shuffle"))
            self.assertEqual(await self.ran("<@99> shuffle"), mentions)


class SettingsTest(BotTestCase):
    async def test_example_config_limits_the_cache(self) -> None:
        from musicbot.config import ConfigDefaults as defaults

        config = self.bot.config
        self.assertEqual(config.storage_limit_bytes, 5 * 1024**3)
        self.assertEqual(config.storage_limit_bytes, defaults.storage_limit_bytes)
        self.assertFalse(config.storage_retain_autoplay)
        self.assertFalse(defaults.storage_retain_autoplay)

    async def test_new_config_is_used_everywhere(self) -> None:
        ssd = self.bot.server_data[self.guild.id]
        self.bot.config = copy.copy(self.bot.config)
        self.bot.config.command_prefix = "$"
        self.assertEqual(ssd.command_prefix, "$")
        self.assertIs(self.bot.filecache.config, self.bot.config)

    async def test_user_agent(self) -> None:
        headers = self.bot.downloader.http_req_headers
        for setting, is_kept in (("my agent", True), ("", False)):
            headers["User-Agent"] = "my agent"
            self.bot.config.ytdlp_user_agent = setting
            self.bot.downloader.randomize_user_agent_string()
            self.assertEqual(headers["User-Agent"] == "my agent", is_kept)

    async def test_clear_server_prefix(self) -> None:
        self.bot.config.enable_options_per_guild = True
        ssd = self.bot.server_data[self.guild.id]
        default = ssd.command_prefix
        await self.bot.cmd_setprefix(ssd, "??")
        self.assertEqual(ssd.command_prefix, "??")
        await self.bot.cmd_setprefix(ssd, "clear")
        self.assertEqual(ssd.command_prefix, default)


class GuildTest(BotTestCase):
    async def test_tells_owner_about_leaving(self) -> None:
        bot: Any = self.bot
        bot.config.leavenonowners = True
        bot.config.data_path.mkdir(exist_ok=True)
        bot._get_owner_member = MagicMock(return_value=self.owner)
        bot.tree.sync = AsyncMock()
        self.guild.get_member.return_value = None
        await bot.on_guild_join(self.guild)
        self.guild.leave.assert_awaited_once()
        text = bot.safe_send_message.await_args.args[1].description
        self.assertIn(self.guild.name, text)


class LeaveServerTest(BotTestCase):
    async def test_name_or_id(self) -> None:
        guilds = []
        for guild_id, name in ((123, "one"), (456, "My Server")):
            guild = MagicMock(spec=discord.Guild, id=guild_id)
            guild.name = name
            self.bot._connection._guilds[guild_id] = guild
            guilds.append(guild)
        one, two = guilds
        await self.bot.cmd_leaveserver(None, "My", ["Server"])
        two.leave.assert_awaited_once()
        one.leave.assert_not_awaited()
        await self.bot.cmd_leaveserver(None, "one", [])
        await self.bot.cmd_leaveserver(None, "123", [])
        self.assertEqual(one.leave.await_count, 2)
        for unknown in ("nope", "789"):
            with self.assertRaises(exceptions.CommandError):
                await self.bot.cmd_leaveserver(None, unknown, [])


class AutoJoinTest(BotTestCase):
    async def test_one_failure_does_not_stop_the_others(self) -> None:
        bot: Any = self.bot
        errors = [
            exceptions.CommandError("no connection"),
            discord.ClientException("no connection"),
            None,
        ]
        guilds = []
        for n, _ in enumerate(errors):
            guild = MagicMock(spec=discord.Guild, id=n, voice_client=None)
            guild.unavailable = False
            guild.me.voice = None
            channel = MagicMock(spec=discord.VoiceChannel, guild=guild)
            bot.server_data[n].auto_join_channel = channel
            guilds.append(guild)
        player = MagicMock()
        bot.get_player = AsyncMock(side_effect=[e or player for e in errors])
        bot.config.auto_playlist = bot.config.auto_summon = False
        with patch.object(MusicBot, "guilds", guilds):
            await bot._auto_join_channels()
        self.assertEqual(bot.get_player.await_count, len(errors))


class SpotifyTest(unittest.TestCase):
    def test_playlist_with_a_removed_song(self) -> None:
        from musicbot.spotify import SpotifyPlaylist

        track = {"type": "track", "name": "A"}
        items = [{"track": None}, {"track": track}]
        data = {"type": "playlist", "tracks": {"items": items}}
        self.assertEqual(SpotifyPlaylist(data).tracks_loaded, 1)


class LocalMediaTest(BotTestCase):
    async def test_only_files_in_the_media_folder(self) -> None:
        media = pathlib.Path("media").resolve()
        other = pathlib.Path("media_private").resolve()
        for folder in (media, other):
            folder.mkdir(exist_ok=True)
        (media / "song.mp3").touch()
        (other / "secret.mp3").touch()
        self.bot.config.media_file_dir = media
        load = self.bot.downloader._return_local_media
        self.assertEqual(load("file://song.mp3")["_type"], "local")
        with self.assertRaises(exceptions.MusicbotException):
            load("file://../media_private/secret.mp3")


class AliasTest(BotTestCase):
    async def test_changes_survive_save_and_load(self) -> None:
        aliases = self.bot.aliases
        aliases.make_alias("one", "play", "song")
        aliases.make_alias("two", "play", "song")
        aliases.make_alias("two", "skip")
        aliases.save()
        aliases.load()
        self.assertEqual(aliases.from_alias("one"), ("play", "song"))
        self.assertEqual(aliases.from_alias("two"), ("skip", ""))

        aliases.remove_alias("one")
        aliases.remove_alias("two")
        aliases.save()
        aliases.load()
        self.assertFalse(aliases.exists("one") or aliases.exists("two"))


class AutoPlaylistTest(BotTestCase):
    async def play_next(self, songs: int, dead: int) -> int:
        """
        Ask for the next song when the first `dead` songs fail to load.
        Returns the number of songs left in the playlist file.
        """
        urls = [f"https://youtu.be/{n:011d}" for n in range(songs)]
        file = pathlib.Path("config/playlists/test.txt")
        file.parent.mkdir(exist_ok=True)
        file.write_text("\n".join(urls), encoding="utf8")
        playlist = self.bot.playlist_mgr.get_playlist("test.txt")
        await playlist.load(force=True)

        async def extract_info(url: str, **_kwargs: Any) -> Any:
            if url in urls[:dead]:
                raise exceptions.ExtractionError("no network")
            return make_info("A")

        self.bot.server_data[self.guild.id].autoplaylist = playlist
        self.bot.config.auto_playlist_random = False
        self.bot.downloader.extract_info = extract_info  # type: ignore[method-assign]
        player = self.make_player()
        player.playlist.add_entry_from_info = AsyncMock()  # type: ignore[method-assign]
        await self.bot.on_player_finished_playing(player)
        self.assertEqual(player.playlist.add_entry_from_info.await_count, dead < 3)
        self.assertTrue(self.bot.config.auto_playlist)
        lines = file.read_text(encoding="utf8").split("\n")
        return sum(line in urls for line in lines)

    async def test_outage_keeps_all_songs(self) -> None:
        self.assertEqual(await self.play_next(songs=20, dead=20), 20)

    async def test_dead_songs_are_removed(self) -> None:
        self.assertEqual(await self.play_next(songs=20, dead=2), 18)
        self.bot.config.remove_ap = False
        self.assertEqual(await self.play_next(songs=20, dead=2), 20)

    async def test_clear_works_on_a_list_that_is_not_loaded(self) -> None:
        file = pathlib.Path("config/playlists/other.txt")
        file.parent.mkdir(exist_ok=True)
        file.write_text("# my songs\nsong1\nsong2\n", encoding="utf8")
        await self.bot.cmd_autoplaylist(
            None, self.guild, self.owner, *[None] * 5, option="clear", opt_url="other"
        )
        self.assertEqual(
            file.read_text(encoding="utf8"),
            "# my songs\n# Removed # song1\n# Removed # song2\n",
        )

    async def test_failed_downloads_keep_all_songs(self) -> None:
        self.bot.config.auto_playlist = True
        player = self.make_player()
        bot: Any = self.bot
        bot.on_player_finished_playing = AsyncMock()
        playlist = bot.server_data[self.guild.id].autoplaylist
        playlist.remove_track = AsyncMock()
        error = exceptions.ExtractionError("HTTP Error 403")
        for _ in range(3):
            await bot.on_player_error(player, make_entry("A"), error)
        playlist.remove_track.assert_not_awaited()
        # it stops after the third failure.
        self.assertEqual(bot.on_player_finished_playing.await_count, 2)

        await bot.on_player_error(player, make_entry("A"), error)
        self.assertEqual(player.autoplaylist_failures, 1)
        await MusicBot.on_player_finished_playing(bot, player, entry=make_entry("B"))
        self.assertEqual(player.autoplaylist_failures, 0)

    async def test_absent_requester_is_skipped(self) -> None:
        player = self.make_player("A", "B")
        player.voice_client.channel.members = [self.owner]
        await self.bot.on_player_play(player, player.current_entry)
        self.assertIsNone(player.current_entry)
