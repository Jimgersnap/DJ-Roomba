"""Queue, repeat and stop behaviour."""

import asyncio
import gc
import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
from typing import Any, List
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord import FFmpegPCMAudio

from musicbot import exceptions
from musicbot.constants import (
    DATA_GUILD_FILE_OPTIONS,
    DATA_GUILD_FILE_QUEUE,
    EMOJI_CHECK_MARK_BUTTON,
    EMOJI_NEXT_ICON,
    EMOJI_PREV_ICON,
)
from musicbot.constructs import GuildSpecificData, Response
from musicbot.entry import (
    LocalFilePlaylistEntry,
    StreamPlaylistEntry,
    URLPlaylistEntry,
)
from musicbot.filecache import AudioFileCache
from musicbot.player import (
    MusicPlayer,
    MusicPlayerState,
    SourcePlaybackCounter,
    get_ffmpeg_error,
)
from musicbot.playlist import Playlist

from .helpers import BotTestCase, FakeTyping, make_entry, make_info, make_member

# What ffmpeg writes about the volume of a file.
FFMPEG_VOLUME = """
[Parsed_ebur128_0 @ 0x5555f2bf1dc0] Summary:

  Integrated loudness:
    I:         %s LUFS
    Threshold: -25.8 LUFS

  Loudness range:
    LRA:        11.1 LU
    Threshold: -35.8 LUFS
    LRA low:   -23.5 LUFS
    LRA high:  -12.4 LUFS

  Sample peak:
    Peak:       %s dBFS
"""


class PlaybackEndTest(BotTestCase):
    async def test_events_run_in_the_event_loop(self) -> None:
        """The audio thread reports the end, but only the loop may act on it."""
        self.bot.config.use_opus_audio = self.bot.config.use_opus_probe = False
        player = self.make_player()
        player.playlist.get_next_entry = AsyncMock(return_value=make_entry("A"))
        player.voice_client.play = MagicMock()
        fakes = {"PCMVolumeTransformer": MagicMock(), "FFmpegPCMAudio": MagicMock()}
        with patch.multiple("musicbot.player", **fakes):
            await player._play()
        self.assertEqual(player.current_entry.title, "A")

        finished = asyncio.Event()
        seen = []

        def on_finished(**_kwargs: object) -> None:
            seen.append(threading.current_thread())
            finished.set()

        player.on("finished-playing", on_finished)
        after = player.voice_client.play.call_args.kwargs["after"]
        threading.Thread(target=after, args=(None,)).start()
        await asyncio.wait_for(finished.wait(), timeout=1)
        self.assertEqual(seen, [threading.main_thread()])
        self.assertIsNone(player.current_entry)


class BitrateTest(BotTestCase):
    async def test_unknown_bitrate(self) -> None:
        self.bot.config.use_opus_audio = True
        player = self.make_player()
        player.playlist.get_next_entry = AsyncMock(return_value=make_entry("A"))
        player.voice_client.play = MagicMock()
        player.voice_client.channel.bitrate = 64000
        with patch("musicbot.player.FFmpegOpusAudio") as source:
            for found, used in ((None, 64), (48, 48), (200, 64)):
                source.probe = AsyncMock(return_value=(None, found))
                player.playlist.get_next_entry.return_value = make_entry("A")
                player.state = MusicPlayerState.STOPPED
                await player._play()
                self.assertEqual(source.call_args.kwargs["bitrate"], used)

    async def test_change_restarts_the_song_only_if_needed(self) -> None:
        for channel, opus, queue in (
            (50, True, ["A", "B"]),
            (777, True, ["B"]),
            (50, False, ["B"]),
        ):
            self.bot.config.use_opus_audio = opus
            player = self.make_player("A", "B")
            before, after = (
                MagicMock(spec=discord.VoiceChannel, id=channel, bitrate=rate)
                for rate in (64000, 96000)
            )
            after.guild = self.guild
            await self.bot.on_guild_channel_update(before, after)
            self.assertEqual(self.queue_of(player), queue)


class StreamTest(BotTestCase):
    async def test_volume_filter_of_a_stream(self) -> None:
        self.bot.config.use_opus_audio = True
        for probe in (True, False):
            self.bot.config.use_opus_probe = probe
            player = self.make_player()
            stream = StreamPlaylistEntry(player.playlist, make_info("radio"))
            player.playlist.get_next_entry = AsyncMock(return_value=stream)
            player.voice_client.play = MagicMock()
            player.voice_client.channel.bitrate = 64000
            with patch("musicbot.player.FFmpegOpusAudio") as source:
                source.probe = AsyncMock(return_value=("opus", 64))
                await player._play()
            options = source.call_args.kwargs["options"]
            self.assertEqual("volume" in options, not probe)


class FailedStartTest(BotTestCase):
    async def test_failed_start_is_reported(self) -> None:
        self.bot.config.use_opus_audio = self.bot.config.use_opus_probe = False
        fakes = {"PCMVolumeTransformer": MagicMock(), "FFmpegPCMAudio": MagicMock()}
        for connected, left in ((True, ["B"]), (False, ["A", "B"])):
            player = self.make_player()
            player.playlist.entries.extend(make_entry(t, self.user) for t in "AB")
            for entry in player.playlist.entries:
                entry._is_downloaded = True
            voice: Any = player.voice_client
            voice.play = MagicMock(side_effect=discord.ClientException("no voice"))
            voice.is_connected = MagicMock(return_value=connected)
            errors: List[Any] = []
            player.on("error", lambda **kwargs: errors.append(kwargs["entry"].title))
            with patch.multiple("musicbot.player", **fakes):
                await player._play()
                await asyncio.sleep(0)
            self.assertEqual(self.queue_of(player), left)
            self.assertEqual(errors, ["A"])
            self.assertTrue(player.is_stopped)
            self.assertIsNone(player.current_entry)

            # only go on with the next song if it has a chance to work.
            leave = AsyncMock(side_effect=lambda _: self.bot.players.clear())
            with patch.object(player, "play") as play, patch("asyncio.sleep", leave):
                await self.bot.on_player_error(
                    player, make_entry("A", self.user), Exception("no voice")
                )
            self.assertEqual(play.called, connected)

    async def test_queue_continues_when_voice_is_back(self) -> None:
        for is_error in (True, False):
            player = self.make_player("now", "A")
            entry = player.current_entry
            connection = [False] * 500 + [True]
            voice: Any = player.voice_client
            voice.is_connected = MagicMock(side_effect=connection)
            player._current_entry = None
            player.stop()
            with (
                patch.object(player, "play") as play,
                patch("asyncio.sleep", AsyncMock()),
            ):
                if is_error:
                    await self.bot.on_player_error(player, entry, Exception("x"))
                else:
                    await self.bot.on_player_finished_playing(player, entry=entry)
            play.assert_called_once()
            self.assertEqual(voice.is_connected.call_count, len(connection))

            # do not wait for a player that is gone, or twice for the same one.
            voice.is_connected = MagicMock(return_value=False)
            with patch("asyncio.sleep", AsyncMock()) as sleep:
                player.waits_for_voice = True
                await self.bot.on_player_finished_playing(player)
                player.waits_for_voice = False
                self.bot.players.clear()
                await self.bot.on_player_finished_playing(player)
                player.kill()
                await self.bot.on_player_finished_playing(player)
            sleep.assert_not_awaited()

        # the end of the queue still counts after a reconnect.
        self.bot.config.leave_after_queue_empty = True
        self.bot.disconnect_voice_client = AsyncMock()  # type: ignore
        player = self.make_player("now")
        player._current_entry = None
        player.stop()
        voice = player.voice_client
        voice.is_connected = MagicMock(side_effect=[False, True])
        with patch("asyncio.sleep", AsyncMock()):
            await self.bot.on_player_finished_playing(player)
        self.bot.disconnect_voice_client.assert_awaited_once()


class FFmpegErrorTest(BotTestCase):
    async def test_reason_is_found(self) -> None:
        """Python stands in for ffmpeg, which may not be installed."""
        for code, is_error in (
            ("sys.exit('/home/me/song.opus: Invalid data')", True),
            ("print('x' * 9000); print('Header missing', file=sys.stderr)", False),
        ):
            stderr = tempfile.TemporaryFile(buffering=0)
            self.addCleanup(stderr.close)
            ffmpeg = FFmpegPCMAudio(
                "/home/me/song.opus",
                executable=sys.executable,
                before_options=f'-c "import sys; {code}"',
                stderr=stderr,
            )
            source = SourcePlaybackCounter(ffmpeg)
            while source.read():
                pass
            error = get_ffmpeg_error(source, stderr, "/home/me/song.opus")
            source.cleanup()
            self.assertEqual(bool(error), is_error)
            if error:
                self.assertEqual(error.fmt_args, {"reason": "file: Invalid data"})

    async def test_no_thread_waits_for_messages(self) -> None:
        self.bot.config.use_opus_audio = self.bot.config.use_opus_probe = False
        player = self.make_player()
        player.voice_client.play = MagicMock()
        code = '-c "import sys; print(1); print(2, file=sys.stderr)"'

        def make_source(file: str, stderr: Any, **_options: Any) -> FFmpegPCMAudio:
            return FFmpegPCMAudio(
                file, executable=sys.executable, before_options=code, stderr=stderr
            )

        with (
            patch("musicbot.player.FFmpegPCMAudio", make_source),
            patch("musicbot.player.PCMVolumeTransformer", lambda source, _: source),
        ):
            await player._start(make_entry("A"))
        source = player.voice_client.play.call_args.args[0]
        self.addCleanup(source.cleanup)
        names = [thread.name for thread in threading.enumerate()]
        self.assertFalse([name for name in names if "stderr-reader" in name])


class CleanupTest(BotTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.folder = self.bot.filecache.cache_path
        self.folder.mkdir(exist_ok=True)
        self.addCleanup(shutil.rmtree, self.folder)

    def add_file(self, entry: Any) -> pathlib.Path:
        file = self.folder / f"{entry.title}.opus"
        file.touch()
        entry.filename = str(file)
        return file

    def files(self) -> List[str]:
        return sorted(file.name for file in self.folder.iterdir())

    async def test_only_downloads_are_deleted(self) -> None:
        player = self.make_player()
        for entry, is_kept in (
            (make_entry("A"), True),
            (URLPlaylistEntry(player.playlist, make_info("A")), False),
        ):
            file = self.add_file(entry)
            await player._handle_file_cleanup(entry)
            self.assertEqual(file.exists(), is_kept)

    async def test_files_used_by_another_server_are_kept(self) -> None:
        player = self.make_player()
        other = self.make_player("A", "B")
        self.bot.players = {1: player, 2: other}
        assert other.current_entry is not None
        for used_by in (other.current_entry, other.playlist.entries[0]):
            file = self.add_file(used_by)
            entry = URLPlaylistEntry(player.playlist, make_info(used_by.title))
            entry.filename = used_by.filename
            await player._handle_file_cleanup(entry)
            self.assertTrue(file.exists())

    async def test_unused_files_are_deleted(self) -> None:
        """Songs that were removed, and downloads that failed, never end."""
        player = self.make_player()
        other = self.make_player("Current", "Queued")
        self.bot.players = {1: player, 2: other}
        for used in (other.current_entry, *other.playlist.entries):
            self.add_file(used)
        ended = URLPlaylistEntry(player.playlist, make_info("Ended"))
        unused = [self.folder / "Removed.opus", self.folder / "Failed.opus.part"]
        self.add_file(ended)
        for file in unused:
            file.touch()

        # another server downloads a song, or is about to start one.
        other.playlist.entries[0]._is_downloading = True
        await player._handle_file_cleanup(ended)
        self.assertEqual(len(self.files()), 5)
        other.playlist.entries[0]._is_downloading = False
        async with other._play_lock:
            await player._handle_file_cleanup(ended)
        self.assertEqual(len(self.files()), 5)

        await player._handle_file_cleanup(ended)
        self.assertEqual(self.files(), ["Current.opus", "Queued.opus"])


class ReconnectTest(BotTestCase):
    async def test_current_song_continues(self) -> None:
        old = self.make_player("A", "B")
        old._source = MagicMock(progress=42.0)
        old.volume = 0.01
        old.repeatsong = old.loopqueue = old.karaoke_mode = True
        bot: Any = self.bot
        cast: Any = old.voice_client
        cast.disconnect = AsyncMock()
        cast.channel.guild = self.guild
        voice = MagicMock(
            spec=discord.VoiceClient, guild=self.guild, channel=MagicMock()
        )
        voice._connection = MagicMock()
        error = exceptions.CommandError("cannot join")
        bot.get_voice_client = AsyncMock(side_effect=error)
        with (
            patch("asyncio.sleep", AsyncMock()),
            patch.object(MusicPlayer, "play") as play,
        ):
            with self.assertRaises(exceptions.CommandError):
                await bot.cmd_reconnect(None, self.guild)
            self.assertEqual(bot.players, {})

            # the songs are still there when it can join again.
            bot.get_voice_client = AsyncMock(return_value=voice)
            await bot.cmd_summon(None, self.guild, self.user, None)
            play.assert_called_once()
        new = bot.players[self.guild.id]
        self.assertEqual(self.queue_of(new), ["A", "B"])
        self.assertEqual(new.playlist.entries[0].start_time, 42.0)
        self.assertEqual(new.volume, 0.01)
        self.assertTrue(new.repeatsong and new.loopqueue and new.karaoke_mode)

        new.voice_client.channel = cast.channel
        with (
            patch("asyncio.sleep", AsyncMock()),
            patch.object(MusicPlayer, "play") as play,
        ):
            await bot.cmd_reconnect(None, self.guild)
            play.assert_called_once()
        self.assertIsNot(bot.players[self.guild.id], new)
        self.assertEqual(self.queue_of(bot.players[self.guild.id]), ["A", "B"])
        self.assertIsNone(bot.server_data[self.guild.id].closed_player)

    async def test_paused_song_stays_paused(self) -> None:
        bot: Any = self.bot
        bot.handle_player_inactivity = AsyncMock()
        for state, is_automatic, plays in (
            (MusicPlayerState.PLAYING, False, True),
            (MusicPlayerState.PAUSED, True, True),
            (MusicPlayerState.PAUSED, False, False),
        ):
            old = self.make_player("A", "B")
            old.state, old.paused_auto = state, is_automatic
            cast: Any = old.voice_client
            cast.disconnect = AsyncMock()
            cast.channel.guild = self.guild
            bot.get_voice_client = AsyncMock(
                return_value=MagicMock(spec=discord.VoiceClient, channel=MagicMock())
            )
            bot.handle_player_inactivity.reset_mock()
            with (
                patch("asyncio.sleep", AsyncMock()),
                patch.object(MusicPlayer, "play") as play,
            ):
                await bot.cmd_reconnect(None, self.guild)
                new = bot.players[self.guild.id]
                self.assertEqual(play.called, plays)
                self.assertEqual(self.queue_of(new), ["A", "B"])
                if not plays:
                    # it may leave after a while, and goes on with "resume".
                    bot.handle_player_inactivity.assert_called_once_with(new)
                    await bot.cmd_resume(None, new)
                    play.assert_called_once()


class JoinAndLeaveTest(BotTestCase):
    async def test_join_waits_for_leaving(self) -> None:
        bot: Any = self.bot
        old: Any = self.make_player("A").voice_client
        voice = MagicMock(
            spec=discord.VoiceClient, guild=self.guild, channel=MagicMock()
        )
        is_leaving, may_leave = asyncio.Event(), asyncio.Event()

        async def disconnect(**_kwargs: Any) -> None:
            is_leaving.set()
            await may_leave.wait()
            self.guild.voice_client = voice

        async def get_voice_client(_channel: Any) -> Any:
            return self.guild.voice_client

        self.guild.voice_client = old
        old.disconnect = disconnect
        bot.get_voice_client = get_voice_client
        # leaving twice at the same time does no harm.
        leave = [bot.disconnect_voice_client(self.guild) for _ in range(2)]
        tasks = [asyncio.create_task(c) for c in leave]
        await is_leaving.wait()
        channel = self.user.voice.channel
        join = asyncio.create_task(bot.get_player(channel, create=True))
        await asyncio.sleep(0.01)
        self.assertEqual(bot.players, {})
        may_leave.set()
        await asyncio.gather(*tasks)
        self.assertIs((await join).voice_client, voice)

    async def test_leaving_ends_the_reconnect_of_the_library(self) -> None:
        bot: Any = self.bot
        channel: Any = self.user.voice.channel
        channel._get_voice_client_key.return_value = (self.guild.id, "guild_id")
        self.guild.change_voice_state = AsyncMock()
        for name in ("_runner", "_connector"):
            for has_player in (True, False):
                voice: Any = discord.VoiceClient(bot, channel)
                state = voice._connection
                state.timeout = 0.01
                task = asyncio.create_task(asyncio.sleep(60))
                setattr(state, name, task)
                self.assertFalse(voice.is_connected())
                if has_player:
                    self.make_player("A").voice_client = voice
                self.guild.change_voice_state.reset_mock()
                with patch.object(type(bot), "voice_clients", [voice]):
                    await bot.disconnect_voice_client(self.guild)
                await asyncio.sleep(0)
                self.assertTrue(task.cancelled())
                self.guild.change_voice_state.assert_awaited_with(channel=None)

    async def test_player_stays_while_discord_py_reconnects(self) -> None:
        # it leaves the channel for a moment, which looks like a kick.
        for kicked in (False, True):
            with self.subTest(kicked=kicked):
                bot: Any = self.bot
                bot.init_ok = True
                bot.get_guild = MagicMock(return_value=self.guild)
                player = self.make_player("A", "B")
                for song in (player.current_entry, *player.playlist.entries):
                    song.author = song.channel = None  # these can't be saved.
                me = make_member(99)
                me.guild = self.guild
                bot._connection.user = self.guild.me = me
                voice = MagicMock(spec=discord.VoiceClient, guild=self.guild)
                voice._connection = MagicMock()
                voice.is_connected.return_value = False
                player.voice_client = self.guild.voice_client = voice
                channel = MagicMock(spec=discord.VoiceChannel, guild=self.guild)
                channel.members = [me, self.user]
                voice.channel = channel
                with patch.object(bot, "disconnect_voice_client", AsyncMock()) as leave:
                    update = asyncio.create_task(self.voice_update(me, channel, None))
                    await asyncio.sleep(0.05)
                    leave.assert_not_awaited()
                    if kicked:
                        # discord.py ends the song first.
                        player._playback_finished()
                        self.guild.voice_client = None
                    else:
                        voice.is_connected.return_value = True
                    await update
                    self.assertEqual(leave.await_count, int(kicked))
                    if kicked:
                        saved = json.loads(leave.await_args.args[1])["data"]
                        current = saved["current_entry"]
                        info = current["entry"]["data"]["info"]
                        self.assertEqual((info["title"], current["progress"]), ("A", 5))

    async def voice_update(self, member: Any, old: Any, new: Any) -> bool:
        """Move `member`, and tell if the timer to leave the channel runs."""
        for channel in (old, new):
            if channel and member in channel.members:
                channel.members.remove(member)
        if new:
            new.members.append(member)
        before, after = [
            MagicMock(spec=discord.VoiceState, channel=c, suppress=False)
            for c in (old, new)
        ]
        await self.bot.on_voice_state_update(member, before, after)
        await asyncio.sleep(0.01)
        ssd = self.bot.server_data[self.guild.id]
        return bool(ssd.get_event("inactive_vc_timer").is_active())

    def make_followed_player(self) -> Any:
        """A player that follows `self.user`, the only listener."""
        bot: Any = self.bot
        bot.init_ok = True
        player = self.make_player("A")
        me = make_member(99)
        me.guild = self.guild
        me.bot = True
        bot._connection.user = self.guild.me = me
        player.voice_client.channel.members = [me, self.user]
        self.guild.voice_client = player.voice_client
        self.guild.change_voice_state = AsyncMock()
        bot.server_data[self.guild.id].follow_user = self.user
        return player

    async def test_follow_keeps_auto_pause_and_leave_timer(self) -> None:
        self.bot.config.auto_pause = True
        self.bot.config.leave_inactive_channel = True
        player = self.make_followed_player()
        user, here = self.user, player.voice_client.channel
        user.voice.self_deaf = True
        self.assertTrue(await self.voice_update(user, here, here))
        self.assertTrue(player.is_paused)
        user.voice.self_deaf = False
        self.assertFalse(await self.voice_update(user, here, here))
        self.assertTrue(player.is_playing)
        self.assertTrue(await self.voice_update(user, here, None))
        self.assertTrue(player.is_paused)

    async def test_follow_keeps_a_pause(self) -> None:
        """Music that a user paused must not start when the bot moves."""
        self.bot.config.auto_pause = False
        player = self.make_followed_player()
        here = player.voice_client.channel
        there = MagicMock(
            spec=discord.VoiceChannel, id=51, members=[], guild=self.guild
        )
        await self.voice_update(self.user, here, there)
        self.assertTrue(player.is_playing)
        player.pause()
        await self.voice_update(self.user, there, here)
        self.assertTrue(player.is_paused)
        self.assertEqual(self.guild.change_voice_state.await_count, 2)

    async def test_player_timer_uses_the_current_channel(self) -> None:
        """The bot stays in auto-join channels, also if it moved there later."""
        bot: Any = self.bot
        bot.config.auto_pause = False
        bot.config.leave_player_inactive_for = 0.05
        bot.disconnect_voice_client = AsyncMock()
        player = self.make_followed_player()
        player.on("pause", bot.on_player_pause)
        voice, me = player.voice_client, self.guild.me
        here = voice.channel
        there = MagicMock(
            spec=discord.VoiceChannel, id=51, members=[], guild=self.guild
        )
        bot.config.autojoin_channels = {there.id}
        player.pause()
        await asyncio.sleep(0.01)
        voice.channel = there
        await self.voice_update(me, here, there)
        await asyncio.sleep(0.1)
        bot.disconnect_voice_client.assert_not_awaited()
        voice.channel = here
        await self.voice_update(me, there, here)
        await asyncio.sleep(0.1)
        bot.disconnect_voice_client.assert_awaited_once()

    async def test_player_timer_starts_when_the_bot_joins(self) -> None:
        """The first song may fail, so the bot must not wait for it to end."""
        bot: Any = self.bot
        bot.config.leave_player_inactive_for = 0.05
        bot.disconnect_voice_client = AsyncMock()
        for state, is_starting, leaves in (
            (MusicPlayerState.STOPPED, False, True),
            (MusicPlayerState.STOPPED, True, False),
            (MusicPlayerState.PLAYING, False, False),
        ):
            with self.subTest(state=state, is_starting=is_starting):
                bot.disconnect_voice_client.reset_mock()
                player = self.make_player()
                bot._init_player(player, guild=self.guild)
                await asyncio.sleep(0.01)
                player.state = state
                if is_starting:
                    await player._play_lock.acquire()
                await asyncio.sleep(0.1)
                self.assertEqual(bot.disconnect_voice_client.await_count, leaves)

    async def test_user_pause_after_auto_pause(self) -> None:
        """Resume ends the auto pause, so a new pause belongs to the user."""
        self.bot.config.auto_pause = True
        player = self.make_followed_player()
        self.bot.server_data[self.guild.id].follow_user = None
        user, here = self.user, player.voice_client.channel
        await self.voice_update(user, here, None)
        self.assertTrue(player.is_paused)
        player.resume()
        player.pause()
        await self.voice_update(user, None, here)
        self.assertTrue(player.is_paused)

    async def test_leave_timer(self) -> None:
        """The timer runs only while nobody listens in the channel of the bot."""
        bot: Any = self.bot
        bot.init_ok = True
        bot.config.leave_inactive_channel = True
        player = self.make_player("A")
        me, other_bot = make_member(99), make_member(5)
        me.guild = other_bot.guild = self.guild
        me.bot = other_bot.bot = True
        bot._connection.user = self.guild.me = me
        here: Any = player.voice_client.channel
        here.members = [me]
        self.guild.voice_client = player.voice_client
        there = MagicMock(spec=discord.VoiceChannel, id=51, members=[])
        update = self.voice_update
        user = self.user
        self.assertFalse(await update(user, None, here))
        self.assertTrue(await update(user, here, None))
        self.assertTrue(await update(other_bot, None, here))
        self.assertFalse(await update(user, there, here))
        self.assertTrue(await update(user, here, there))
        self.assertFalse(await update(user, there, here))
        user.voice.self_deaf = True
        self.assertTrue(await update(user, here, here))
        user.voice.self_deaf = False
        self.assertFalse(await update(user, here, here))

        there.members = []
        self.assertTrue(await update(me, here, there))
        bot.config.autojoin_channels = {there.id}
        self.assertFalse(await update(me, there, there))

    async def test_summon_to_a_forbidden_channel(self) -> None:
        """Discord ignores this move, so the bot must check it."""
        self.make_player("A")
        self.guild.change_voice_state = AsyncMock()
        permissions = self.user.voice.channel.permissions_for.return_value
        for connect, speak in ((False, True), (True, False)):
            permissions.connect, permissions.speak = connect, speak
            with self.assertRaises(exceptions.PermissionsError):
                await self.bot.cmd_summon(None, self.guild, self.user, None)
        self.guild.change_voice_state.assert_not_awaited()

        permissions.speak = True
        await self.bot.cmd_summon(None, self.guild, self.user, None)
        self.guild.change_voice_state.assert_awaited_once()

    async def test_play_and_summon_use_one_player(self) -> None:
        bot: Any = self.bot
        voice = MagicMock(
            spec=discord.VoiceClient, guild=self.guild, channel=MagicMock()
        )

        async def get_voice_client(_channel: Any) -> Any:
            await asyncio.sleep(0.01)
            return voice

        bot.get_voice_client = get_voice_client
        saved = MusicPlayer(self.bot, voice, Playlist(self.bot))
        bot.deserialize_queue = AsyncMock(return_value=saved)
        channel = self.user.voice.channel
        players = await asyncio.gather(
            bot.get_player(channel, create=True),
            bot.get_player(channel, create=True, deserialize=True),
        )
        self.assertIs(players[0], players[1])
        self.assertIs(bot.players[self.guild.id], players[0])


class NowPlayingMessageTest(BotTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        bot: Any = self.bot
        ssd = bot.server_data[self.guild.id]
        await asyncio.sleep(0.05)  # it loads what other tests have saved.
        ssd.lang_code, ssd._is_file_loaded = "", True
        del bot.safe_send_message  # use the real one.
        bot.config.auto_playlist = False
        bot.config.auto_pause = False
        self.chat: List[Any] = []
        self.channel = MagicMock(spec=discord.TextChannel, id=5, guild=self.guild)
        self.channel.send = self.send

    async def send(self, *_args: Any, embed: Any, **_kwargs: Any) -> Any:
        """Discord needs some time to send or delete a message."""
        await asyncio.sleep(0.01)
        return self.add_message(embed.title, embed.description)

    def add_message(self, title: str, text: str = "") -> Any:
        message = MagicMock(spec=discord.Message, channel=self.channel)
        message.title, message.text = title, text

        async def delete() -> None:
            await asyncio.sleep(0.01)
            # this fails if it was deleted before.
            self.chat.remove(message)

        message.delete = AsyncMock(side_effect=delete)
        self.chat.append(message)
        return message

    def titles(self) -> List[str]:
        return [message.title for message in self.chat]

    def join(self) -> Any:
        player: Any = self.bot._init_player(self.make_player(), guild=self.guild)
        player.voice_client.disconnect = AsyncMock()
        self.guild.voice_client = player.voice_client
        return player

    def start(self, player: Any, title: str) -> None:
        entry = make_entry(title, self.user)
        entry.channel = self.channel
        self.start_playing(player, entry)
        player.emit("play", player=player, entry=entry)

    async def test_message_is_deleted_once(self) -> None:
        player = self.join()
        for title in ("A", "A", "B"):
            self.start(player, title)
            await asyncio.sleep(0.2)
            self.assertEqual(self.titles(), [title])
            message = self.chat[0]
            player.skip()
            await asyncio.sleep(0.2)
            self.assertEqual(self.titles(), [])
            message.delete.assert_awaited_once()

    async def test_np_command_keeps_the_buttons(self) -> None:
        player = self.join()
        self.start(player, "A")
        # also while the first message is still being sent.
        for _ in range(2):
            await self.bot.cmd_np(None, player, self.channel, self.guild)
            await asyncio.sleep(0.05)
            self.assertEqual(self.titles(), ["A"])
            view = self.bot.server_data[self.guild.id].last_np_view
            self.chat[0].edit.assert_awaited_once_with(view=view)
            self.assertIs(view.message, self.chat[0])

    async def test_quick_skips_leave_no_messages(self) -> None:
        player = self.join()
        for title in ("A", "B", "C"):
            self.start(player, title)
            await asyncio.sleep(0.005)
            player.skip()
            await asyncio.sleep(0)
        self.start(player, "D")
        await asyncio.sleep(0.1)
        self.assertEqual(self.titles(), ["D"])

    async def test_message_is_deleted_when_the_bot_leaves(self) -> None:
        for delete in (True, False):
            self.bot.config.delete_nowplaying = delete
            player = self.join()
            self.start(player, "A")
            await asyncio.sleep(0.05)
            await self.bot.disconnect_voice_client(self.guild)
            self.assertEqual(self.titles(), [] if delete else ["A"])

    async def test_summon_is_not_a_now_playing_message(self) -> None:
        bot: Any = self.bot
        bot._connection.user = make_member(99)
        ssd = bot.server_data[self.guild.id]
        ssd._guild_id, ssd._is_file_loaded = self.guild.id, True
        bot.get_guild = {self.guild.id: self.guild}.get
        self.guild.get_channel_or_thread = {5: self.channel}.get
        self.guild.change_voice_state = AsyncMock()
        player = self.join()
        self.start(player, "A")
        await asyncio.sleep(0.05)
        for message in (self.add_message("summon"), None):
            await bot.cmd_summon(None, self.guild, self.user, message)
        self.assertIs(ssd.last_np_channel, self.channel)
        player.skip()
        await asyncio.sleep(0.05)
        self.assertEqual(self.titles(), ["summon"])
        # the same song again still gets a message.
        self.start(player, "A")
        await asyncio.sleep(0.05)
        self.assertEqual(self.titles(), ["summon", "A"])
        player.skip()
        await asyncio.sleep(0.05)
        # the bot tells why it leaves, also if there is no message left.
        bot.disconnect_voice_client = AsyncMock()
        await bot.on_inactivity_timeout_expired(player.voice_client.channel)
        self.assertEqual(len(self.chat), 2)

    async def test_users_know_why_nothing_plays_yet(self) -> None:
        bot: Any = self.bot
        player = self.join()

        async def get_ready(seconds: float, error: Any = None) -> None:
            await asyncio.sleep(seconds)
            if error:
                raise error

        error = exceptions.ExtractionError("gone")
        for seconds, failure, texts in (
            (0.0, None, []),  # no message for a song that is ready at once.
            (0.1, None, ["Opening **A**"]),
            (0.1, error, ["Opening **A**", "couldn't play"]),
        ):
            with self.subTest(seconds=seconds, failure=failure):
                self.chat.clear()
                entry = make_entry("A", self.user)
                entry.channel = self.channel
                entry.get_ready_future = MagicMock(  # type: ignore
                    side_effect=lambda s=seconds, f=failure: get_ready(s, f)
                )
                player.playlist.entries.append(entry)
                bot.on_player_play = bot.on_player_stop = AsyncMock()
                with (
                    patch("musicbot.bot.READY_MESSAGE_DELAY", 0.02),
                    patch.object(player, "_start", AsyncMock()),
                ):
                    player.play()
                    await asyncio.sleep(0.06)
                    self.assertEqual(len(self.chat), len(texts[:1]))
                    for message in self.chat:
                        self.assertIn(texts[0], message.text)
                    await asyncio.sleep(0.12)
                self.assertEqual(len(self.chat), len(texts[1:]))
                for message in self.chat:
                    self.assertIn(texts[1], message.text)

    async def test_reason_why_a_song_is_not_ready(self) -> None:
        bot: Any = self.bot
        player = self.join()
        for entry_type, filename, equalize, reason in (
            (URLPlaylistEntry, "", True, "Downloading"),
            (URLPlaylistEntry, "", False, "Downloading"),
            (URLPlaylistEntry, "A.opus", True, "volume"),
            (LocalFilePlaylistEntry, "A.opus", True, "volume"),
            (LocalFilePlaylistEntry, "A.opus", False, "Opening"),
            (StreamPlaylistEntry, "A", True, "Opening"),
        ):
            with self.subTest(type=entry_type, file=filename, equalize=equalize):
                self.chat.clear()
                bot.config.use_experimental_equalization = equalize
                entry = entry_type(player.playlist, make_info("A"))
                entry.channel, entry.filename = self.channel, filename
                async with player._play_lock:
                    player._entry_up_next = entry
                    with patch("musicbot.bot.READY_MESSAGE_DELAY", 0):
                        player.emit("getting-ready", player=player, entry=entry)
                        # Python may need 60 ms to clean up its memory.
                        await asyncio.sleep(0.1)
                    self.assertIn(reason, self.chat[0].text)
                await asyncio.sleep(0.1)
                self.assertEqual(self.chat, [])

    async def test_leave_message(self) -> None:
        bot: Any = self.bot
        player = self.join()
        ssd = bot.server_data[self.guild.id]
        ssd._guild_id = self.guild.id
        bot.get_guild = {self.guild.id: self.guild}.get
        self.guild.get_channel_or_thread = {5: self.channel}.get
        ssd.last_np_channel = self.channel
        for leave_when_empty, nobody_listens, reason in (
            (False, False, "nothing is playing"),
            (False, True, "nobody is listening"),
            (True, False, "nothing is playing"),
        ):
            bot.config.leave_after_queue_empty = leave_when_empty
            bot.disconnect_voice_client = AsyncMock()
            with patch("musicbot.bot.LEAVE_MESSAGE_DELAY", 0.05):
                if leave_when_empty:
                    await bot.on_player_finished_playing(player)
                else:
                    await bot.on_inactivity_timeout_expired(
                        player.voice_client.channel, nobody_listens=nobody_listens
                    )
            bot.disconnect_voice_client.assert_awaited_once()
            self.assertEqual(len(self.chat), 1)
            self.assertIn(reason, self.chat[0].text)
            self.assertIn("`/summon` or `/play`", self.chat[0].text)
            await asyncio.sleep(0.1)
            self.assertEqual(self.chat, [])

    async def test_shutdown_deletes_waiting_messages(self) -> None:
        bot: Any = self.bot
        for delay in (300, 300, 0):
            await bot.safe_send_message(self.channel, Response("x", delete_after=delay))
        await asyncio.sleep(0)
        self.assertEqual(len(self.chat), 3)
        with patch("discord.Client.close", AsyncMock()):
            await bot.logout()
        self.assertEqual(len(self.chat), 1)
        self.assertEqual(bot.expiring_messages, set())


class RepeatTest(BotTestCase):
    async def test_song_ends(self) -> None:
        for mode, queue in (
            ("", ["B"]),
            ("repeatsong", ["A", "B"]),
            ("loopqueue", ["B", "A"]),
        ):
            with self.subTest(mode=mode):
                player = self.make_player("A", "B")
                if mode:
                    setattr(player, mode, True)
                player.voice_client.stop()
                self.assertEqual(self.queue_of(player), queue)

    async def test_repeats_start_at_the_beginning(self) -> None:
        for mode in ("repeatsong", "loopqueue"):
            player = self.make_player("A")
            setattr(player, mode, True)
            await self.bot.cmd_seek(None, self.guild, player, [], "80")
            entry = player.playlist.entries.popleft()
            self.assertEqual(entry.start_time, 80)
            self.start_playing(player, entry)
            player.voice_client.stop()
            self.assertEqual(self.queue_of(player), ["A"])
            self.assertEqual(entry.start_time, 0)

    async def test_seek_needs_a_time(self) -> None:
        player = self.make_player("A")
        for text in ("abc", "5 apples", "-", "+-5", "1:", "1:1:1:1"):
            with self.assertRaises(exceptions.CommandError):
                await self.bot.cmd_seek(None, self.guild, player, [], text)
        for text, start in (("+0:20", 25), ("1m 5s", 65), ("1:10.5", 70.5)):
            self.start_playing(player, player.current_entry)
            await self.bot.cmd_seek(None, self.guild, player, [], text)
            entry = player.playlist.entries.popleft()
            self.assertEqual(entry.start_time, start)
            self.start_playing(player, entry)

    async def test_seek_back(self) -> None:
        player = self.make_player("A")
        for text, start in (("-1:00", 10), ("-30", 40), ("-0:10.5", 59.5)):
            source: Any = player._source
            source.progress = 70.0
            await self.bot.cmd_seek(None, self.guild, player, [], text)
            entry: Any = player.playlist.entries.popleft()
            self.assertEqual(entry.start_time, start, text)
            self.start_playing(player, entry)

    async def test_fast_seeks_add_up(self) -> None:
        player = self.make_running_player("A", "B")
        await asyncio.gather(
            *(
                self.bot.cmd_seek(None, self.guild, player, [], text)
                for text in ("+15", "+15", "-10", "+15")
            )
        )
        await player.wait_until_restarted()
        current: Any = player.current_entry
        self.assertEqual(current.title, "A")
        self.assertEqual(current.start_time, 5 + 15 + 15 - 10 + 15)
        self.assertEqual(self.queue_of(player), ["B"])

    async def test_restart_gives_up_waiting(self) -> None:
        player = self.make_player("A")  # nothing starts its songs.
        player.restart_song()
        with patch("musicbot.player.RESTART_TIMEOUT", 0.01):
            await player.wait_until_restarted()
        self.assertTrue(player.is_restarting)
        player.kill()
        self.assertFalse(player.is_restarting)

    async def test_seek_keeps_the_now_playing_message(self) -> None:
        for dm in (False, True):
            self.bot.config.dm_nowplaying = dm
            player = self.make_running_player("A", "B")
            data = self.bot.server_data[self.guild.id]
            message = data.last_np_msg = AsyncMock(spec=discord.Message)
            send: Any = self.bot.safe_send_message
            send.reset_mock()
            with patch.object(self.bot, "safe_delete_message") as delete:
                await self.bot.cmd_seek(None, self.guild, player, [], "+15")
                await player.wait_until_restarted()
                await asyncio.sleep(0.01)
                delete.assert_not_called()
                send.assert_not_called()
                self.assertIs(data.last_np_msg, message)
                # the next song gets its own message.
                player.skip()
                await asyncio.sleep(0.05)
                delete.assert_any_call(message)
                send.assert_awaited_once()
            self.assertEqual(self.queue_of(player), [])

    async def test_broken_song_is_not_repeated(self) -> None:
        for mode in ("repeatsong", "loopqueue"):
            for sound in (b"", b"sound"):
                player = self.make_player("A", "B")
                setattr(player, mode, True)
                player._source = SourcePlaybackCounter(MagicMock())
                player._source._source.read.side_effect = [sound, b""]
                while player._source.read():
                    pass
                player.voice_client.stop()
                self.assertEqual("A" in self.queue_of(player), bool(sound))

    async def test_repeat_options(self) -> None:
        player = self.make_player("A", "B")
        for option, song, queue in (
            ("song", True, False),
            ("song", True, False),
            ("all", False, True),
            ("all", False, True),
            ("on", True, False),
            ("off", False, False),
            ("", True, False),
            ("", False, True),
            ("", False, False),
        ):
            await self.bot.cmd_repeat(None, player, option)
            self.assertEqual((player.repeatsong, player.loopqueue), (song, queue))
        player.repeatsong = player.loopqueue = True
        await self.bot.cmd_repeat(None, player, "off")
        self.assertFalse(player.repeatsong or player.loopqueue)

    async def test_volume_change_by_one(self) -> None:
        player = self.make_player()
        for volume in range(1, 100):
            await self.bot.cmd_volume(None, player, str(volume))
            await self.bot.cmd_volume(None, player, "+1")
            response = await self.bot.cmd_volume(None, player)
            self.assertIn(f"**{volume + 1}%**", response.description)

    async def test_volume_change_does_not_copy_the_song(self) -> None:
        for mode in ("repeatsong", "loopqueue"):
            with self.subTest(mode=mode):
                player = self.make_player("A", "B")
                setattr(player, mode, True)
                for volume in ("20", "30", "40"):
                    await self.bot.cmd_volume(None, player, volume)
                    self.start_playing(player, player.playlist.entries.popleft())
                self.assertEqual(player.current_entry.title, "A")
                self.assertEqual(self.queue_of(player), ["B"])

    async def test_volume_change_in_a_pause(self) -> None:
        for volume, queue in (("80", ["A", "B"]), ("+0", ["B"])):
            with self.subTest(volume=volume):
                player = self.make_player("A", "B")
                player.pause()
                await self.bot.cmd_volume(None, player, volume)
                self.assertTrue(player.is_paused)
                self.assertEqual(self.queue_of(player), ["B"])
                await self.bot.cmd_resume(None, player)
                self.assertEqual(self.queue_of(player), queue)
                if volume == "80":
                    entry: Any = player.playlist.entries[0]
                    self.assertEqual(entry.start_time, 5.0)

    async def test_seek_and_speed_in_a_pause(self) -> None:
        for command, args, start in (
            ("seek", ([], "70"), 70.0),
            ("speed", ("2",), 5.0),
        ):
            player = self.make_player("A", "B")
            player._source = SourcePlaybackCounter(MagicMock(), start_time=5.0)
            player.pause()
            await getattr(self.bot, f"cmd_{command}")(None, self.guild, player, *args)
            self.assertTrue(player.is_paused)
            self.assertEqual(self.queue_of(player), ["B"])
            self.assertEqual(player.progress, start)
            # the changed song starts again now.
            await self.bot.cmd_resume(None, player)
            self.assertEqual(self.queue_of(player), ["A", "B"])
            self.assertEqual(player.playlist.entries[0].start_time, start)

    async def test_bitrate_change_in_a_pause(self) -> None:
        self.bot.config.use_opus_audio = True
        player = self.make_player("A", "B")
        player.pause()
        channel: Any = player.voice_client.channel
        channel.guild = self.guild
        before, after = (
            MagicMock(spec=discord.VoiceChannel, id=channel.id, bitrate=rate)
            for rate in (64000, 96000)
        )
        after.guild = self.guild
        await self.bot.on_guild_channel_update(before, after)
        self.assertEqual(self.queue_of(player), ["B"])
        await self.bot.cmd_resume(None, player)
        self.assertEqual(self.queue_of(player), ["A", "B"])

    async def test_stop_clears_everything(self) -> None:
        for mode in ("repeatsong", "loopqueue"):
            with self.subTest(mode=mode):
                player = self.make_player("A", "B")
                setattr(player, mode, True)
                await self.bot.cmd_stop(None, player, self.user)
                self.assertEqual(self.queue_of(player), [])
                self.assertIsNone(player.current_entry)

    async def test_stop_while_paused(self) -> None:
        player = self.make_player("A", "B")
        player.pause()
        await self.bot.cmd_stop(None, player, self.user)
        self.assertEqual(self.queue_of(player), [])
        self.assertTrue(player.is_stopped)
        with self.assertRaises(exceptions.CommandError):
            await self.bot.cmd_stop(None, player, self.user)


class OutageTest(BotTestCase):
    async def test_only_what_the_outage_paused_is_resumed(self) -> None:
        for pause, is_playing in ((False, True), (True, False)):
            player = self.make_player("A")
            if pause:
                player.pause()
            self.bot.on_network_down()
            self.assertTrue(player.is_paused)
            self.bot.on_network_up()
            self.assertEqual(player.is_playing, is_playing)
            self.assertFalse(player.guild_or_net_unavailable)

    async def test_queue_goes_on_if_the_song_broke_in_the_outage(self) -> None:
        for songs in ((), ("A", "B")):
            player = self.make_player(*songs)
            self.bot.on_network_down()
            player.stop()
            with patch.object(player, "play") as play:
                self.bot.on_network_up()
            self.assertEqual(play.call_count, 1 if songs else 0)


class DownloadTest(BotTestCase):
    async def test_same_song_is_downloaded_once(self) -> None:
        cache = self.bot.filecache
        file = cache.cache_path / "A.opus"
        self.addCleanup(file.unlink)
        info = make_info("A", __expected_filename=str(file))
        running: List[int] = []

        async def extract_info(_url: str, download: bool) -> Any:
            self.assertTrue(download)
            running.append(1)
            await asyncio.sleep(0.01)
            file.write_bytes(b"song")
            return info

        self.bot.downloader.extract_info = extract_info  # type: ignore
        songs = [URLPlaylistEntry(self.make_player().playlist, info) for _ in "ab"]
        await asyncio.gather(*(song.get_ready_future() for song in songs))
        self.assertEqual([song.filename for song in songs], [str(file)] * 2)
        self.assertEqual(len(running), 1)
        self.assertEqual(len(cache._download_locks), 0)

    async def test_finished_files_need_no_lookup(self) -> None:
        file = self.bot.filecache.cache_path / "A.opus"
        part = file.with_name("A.opus.part")
        for path in (file, part):
            self.addCleanup(path.unlink, missing_ok=True)
        info = make_info("A", __expected_filename=str(file))

        async def extract_info(_url: str, **_kwargs: Any) -> Any:
            file.write_bytes(b"song")
            return info

        lookup = AsyncMock(side_effect=extract_info)
        self.bot.downloader.extract_info = lookup  # type: ignore
        part.write_bytes(b"so")
        for lookups in (1, 1):  # only for the unfinished file.
            song = URLPlaylistEntry(self.make_player().playlist, info)
            await song.get_ready_future()
            self.assertEqual(song.filename, str(file))
            self.assertTrue(song.is_downloaded)
            self.assertEqual(lookup.call_count, lookups)


class PreDownloadTest(BotTestCase):
    async def test_next_song_is_ready_after_queue_changes(self) -> None:
        del self.bot.serialize_queue  # use the real one.
        self.bot.config.pre_download_next_song = True
        # it must not depend on saving the queue.
        self.bot.config.persistent_queue = False
        self.addCleanup(setattr, self.bot.config, "persistent_queue", True)
        player = self.make_player("now")
        ready: List[str] = []

        async def next_is_ready() -> str:
            await asyncio.sleep(0.05)
            return ready[-1] if ready else ""

        def add(title: str, head: bool = False) -> None:
            song = make_entry(title, self.user)
            song.channel = player.voice_client.channel
            song.get_ready_future = AsyncMock(  # type: ignore[method-assign]
                side_effect=lambda: ready.append(title)
            )
            player.playlist._add_entry(song, head=head)

        with patch("musicbot.playlist.DEFAULT_PRE_DOWNLOAD_DELAY", 0):
            player.on("entry-added", self.bot.on_player_entry_added)
            add("A")
            self.assertEqual(await next_is_ready(), "A")
            add("B")
            self.assertEqual(await next_is_ready(), "A")
            add("C", head=True)
            self.assertEqual(await next_is_ready(), "C")
            await self.bot.cmd_promote(None, player)
            self.assertEqual(await next_is_ready(), "B")
            # without a song that plays, the next one starts right away.
            ready.clear()
            player._current_entry = None
            await self.bot.serialize_queue(self.guild)
            self.assertEqual(await next_is_ready(), "")

    async def test_song_is_picked_after_the_wait(self) -> None:
        self.bot.config.pre_download_next_song = True
        player = self.make_player("A", "B", "C")
        playlist = player.playlist
        songs = list(playlist.entries)
        for song in songs:
            song.get_ready_future = AsyncMock()

        async def remove_next(_seconds: float) -> None:
            playlist.entries.popleft()

        with patch("musicbot.playlist.asyncio.sleep", remove_next):
            await playlist.pre_download_next(player)
            await playlist.pre_download_next(player)  # now it is empty.
        self.assertEqual([s.get_ready_future.call_count for s in songs], [0, 1])

    async def test_failure_is_logged(self) -> None:
        self.bot.config.pre_download_next_song = True
        player = self.make_player("A", "B")
        song = player.playlist.entries[0]
        error = exceptions.ExtractionError("no internet")
        song._download = AsyncMock(  # type: ignore[method-assign]
            side_effect=lambda: song._for_each_future(lambda f: f.set_exception(error))
        )
        reported: List[Any] = []
        self.bot.loop.set_exception_handler(lambda _, info: reported.append(info))
        with (
            patch("musicbot.playlist.DEFAULT_PRE_DOWNLOAD_DELAY", 0),
            patch("musicbot.playlist.log.warning") as warning,
        ):
            await player.playlist.pre_download_next(player)
            await asyncio.sleep(0.01)
            gc.collect()
        self.assertEqual(reported, [])
        self.assertIn("no internet", str(warning.call_args.args[1]))


class RemoveTest(BotTestCase):
    async def test_remove_songs_of_a_user(self) -> None:
        player = self.make_player("now", "A", "B")
        args = (self.owner, MagicMock(remove=True), player, [])
        with self.assertRaisesRegex(exceptions.CommandError, "no songs in the queue"):
            await self.bot.cmd_remove(None, [self.owner], *args)
        response: Any = await self.bot.cmd_remove(None, [self.user], *args)
        self.assertIn("Removed **2** songs", response.description)
        self.assertEqual(self.queue_of(player), [])

    async def test_remove_by_position(self) -> None:
        player = self.make_player("now", "A", "B", "C", "D")

        async def remove(first: str, *others: str) -> None:
            await self.bot.cmd_remove(
                None, [], self.owner, MagicMock(remove=True), player, [*others], first
            )

        with self.assertRaises(exceptions.CommandError):
            await remove("1", "2", "3")
        self.assertEqual(self.queue_of(player), ["A", "B", "C", "D"])
        await remove("3", "2")
        self.assertEqual(self.queue_of(player), ["A", "D"])


class SaveQueueTest(BotTestCase):
    def use_real_save(self) -> pathlib.Path:
        """Returns the folder with the saved queue."""
        del self.bot.serialize_queue
        self.bot.config.persistent_queue = True
        folder = self.bot.config.data_path / str(self.guild.id)
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    async def test_changes_are_saved(self) -> None:
        file = self.use_real_save() / DATA_GUILD_FILE_QUEUE
        player = self.make_player()
        player.playlist.entries.extend(
            URLPlaylistEntry(player.playlist, make_info(t)) for t in ("song1", "song2")
        )
        await self.bot.serialize_queue(self.guild)
        self.assertIn("song1", file.read_text())

        await self.bot.cmd_remove(
            None, [], self.owner, MagicMock(remove=True), player, [], "1"
        )
        player.voice_client.disconnect = AsyncMock()
        self.bot.reset_player_inactivity = AsyncMock()  # type: ignore
        await self.bot.disconnect_voice_client(self.guild)
        self.assertNotIn("song1", file.read_text())
        self.assertIn("song2", file.read_text())

        player = self.make_player()
        player.playlist.entries.append(
            URLPlaylistEntry(player.playlist, make_info("song3"))
        )
        await self.bot.cmd_clear(None, player, self.guild)
        self.assertNotIn("song", file.read_text())

    async def test_failed_save_keeps_the_old_file(self) -> None:
        folder = self.use_real_save()
        player = self.make_player()
        await self.bot.serialize_queue(self.guild)
        files = {f.name: f.read_text() for f in folder.iterdir()}
        self.assertIn(DATA_GUILD_FILE_QUEUE, files)
        player.serialize = MagicMock(side_effect=TypeError)  # type: ignore
        await self.bot.serialize_queue(self.guild)
        self.assertEqual(files, {f.name: f.read_text() for f in folder.iterdir()})

    async def test_music_goes_on_after_a_failed_save(self) -> None:
        self.use_real_save()
        self.guild.id = 404  # it has no folder.
        self.bot.config.write_current_song = True
        player = self.make_player("song1", "song2")
        song = player.current_entry
        player.play = MagicMock()  # type: ignore[method-assign]
        player.serialize = MagicMock(return_value="")  # type: ignore[method-assign]
        with patch("musicbot.bot.log.exception") as log:
            await self.bot.on_player_play(player, song)
            self.assertEqual(log.call_count, 2)
            player._current_entry = None
            await self.bot.on_player_finished_playing(player, song)
        self.bot.safe_send_message.assert_awaited_once()  # type: ignore
        player.play.assert_called_once()

    async def test_queue_is_loaded(self) -> None:
        player = self.make_player()
        player.playlist.entries.extend(
            [
                LocalFilePlaylistEntry(
                    player.playlist, make_info("local", __expected_filename="a.mp3")
                ),
                URLPlaylistEntry(player.playlist, make_info("link")),
                StreamPlaylistEntry(player.playlist, make_info("stream")),
            ]
        )
        data = player.serialize()
        for text, queue in (
            (data, ["local", "link", "stream"]),
            # songs saved by another version may not load.
            (data.replace('"version": 1', '"version": 99'), ["link", "stream"]),
        ):
            loaded = MusicPlayer.from_json(
                text, self.bot, player.voice_client, Playlist(self.bot)
            )
            assert loaded is not None
            self.assertEqual(self.queue_of(loaded), queue)
            if "local" in queue:
                self.assertEqual(loaded.playlist.entries[0].filename, "a.mp3")

    async def test_saved_entry_data(self) -> None:
        player = self.make_player()
        channel = MagicMock(spec=discord.TextChannel, id=5, guild=self.guild)
        self.guild.get_member.side_effect = {self.user.id: self.user}.get
        self.bot.get_channel = {5: channel, 6: MagicMock()}.get  # type: ignore
        entry = URLPlaylistEntry(player.playlist, make_info("A"), self.user, channel)
        entry.filename = "saved.opus"
        entry._is_downloaded = True
        # the cache deletes files of songs that are still in the queue.
        self.assertFalse(entry.is_downloaded)
        pathlib.Path(entry.filename).touch()
        self.addCleanup(os.unlink, entry.filename)
        self.assertTrue(entry.is_downloaded)
        data = entry.__json__()["data"]
        for changes, save_videos, expected in (
            ({}, True, (self.user, channel, "saved.opus")),
            ({}, False, (self.user, channel, "")),
            ({"downloaded": False}, True, (self.user, channel, "")),
            ({"author_id": 99}, True, (None, channel, "saved.opus")),
            ({"channel_id": 6}, True, (None, None, "saved.opus")),
            ({"channel_id": None}, True, (None, None, "saved.opus")),
        ):
            with self.subTest(changes=changes, save_videos=save_videos):
                self.bot.config.save_videos = save_videos
                loaded = URLPlaylistEntry._deserialize(
                    {**data, **changes}, player.playlist
                )
                assert loaded is not None
                self.assertEqual(
                    (loaded.author, loaded.channel, loaded.filename), expected
                )


class EqualizerTest(BotTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.bot.filecache.volumes_file.parent.mkdir(exist_ok=True)
        self.addCleanup(self.bot.filecache.volumes_file.unlink, missing_ok=True)
        # the command saves its setting for the server.
        file = self.bot.config.data_path.joinpath("10", DATA_GUILD_FILE_OPTIONS)
        file.parent.mkdir(parents=True, exist_ok=True)
        self.addCleanup(file.unlink, missing_ok=True)

    def make_song(self) -> LocalFilePlaylistEntry:
        info = make_info("A", __expected_filename=__file__)
        return LocalFilePlaylistEntry(self.make_player().playlist, info)

    async def test_volume_of_songs(self) -> None:
        for loudness, peak, expected in (
            ("-15.4", "-2.5", "-af dynaudnorm=r=0.1:b=1,volume=-8.60dB"),
            ("-30.0", "-10.0", "-af dynaudnorm=r=0.1:b=1,volume=6.00dB"),
            # more would distort the loudest parts.
            ("-30.0", "-5.0", "-af dynaudnorm=r=0.1:b=1,volume=3.00dB"),
            ("-70.0", "-inf", ""),
        ):
            output = FFMPEG_VOLUME % (loudness, peak)
            self.bot.filecache.volumes.clear()
            with (
                self.subTest(loudness=loudness, peak=peak),
                patch("musicbot.entry.run_command", return_value=output.encode()),
            ):
                song = self.make_song()
                await song.set_equalizer(True)
                self.assertEqual(song.aoptions, expected)

    async def test_volume_is_measured_once(self) -> None:
        path = pathlib.Path("song.opus").absolute()
        path.write_text("song", encoding="utf8")
        self.addCleanup(path.unlink, missing_ok=True)
        output = (FFMPEG_VOLUME % ("-15.4", "-2.5")).encode()
        for change, runs in (
            (lambda: None, 1),
            (lambda: None, 0),
            (lambda: path.write_text("another song", encoding="utf8"), 1),
        ):
            change()
            self.bot.filecache = AudioFileCache(self.bot)  # as after a restart.
            with patch("musicbot.entry.run_command", return_value=output) as run:
                info = make_info("A", __expected_filename=str(path))
                song = LocalFilePlaylistEntry(self.make_player().playlist, info)
                await song.set_equalizer(True)
            self.assertEqual(run.call_count, runs)
            self.assertEqual(song.aoptions, "-af dynaudnorm=r=0.1:b=1,volume=-8.60dB")

        path.unlink()
        self.bot.filecache.save_volume(__file__, -15.4, -2.5)
        self.assertEqual(list(self.bot.filecache.volumes), [os.path.abspath(__file__)])

    async def test_unsaved_volume_is_used(self) -> None:
        output = (FFMPEG_VOLUME % ("-15.4", "-2.5")).encode()
        song = self.make_song()
        with (
            patch("musicbot.entry.run_command", return_value=output),
            patch("musicbot.filecache.write_file", side_effect=OSError("disk full")),
            patch("musicbot.filecache.log.exception") as log,
        ):
            await song.set_equalizer(True)
        log.assert_called_once()
        self.assertEqual(song.aoptions, "-af dynaudnorm=r=0.1:b=1,volume=-8.60dB")

    async def test_song_plays_if_the_volume_is_unknown(self) -> None:
        song = self.make_song()
        with (
            patch("musicbot.entry.run_command", return_value=b"Invalid data"),
            patch("musicbot.entry.log.error") as log,
        ):
            await song.set_equalizer(True)
        log.assert_called_once()
        self.assertEqual(song.aoptions, "")

    async def equalize(self, option: str, player: Any = None) -> str:
        data = self.bot.server_data[self.guild.id]
        data._guild_id, data._is_file_loaded = self.guild.id, True
        with patch.object(self.bot.filecache, "get_volume", return_value=(-30, -10)):
            response = await self.bot.cmd_equalize(data, player, option)
            await asyncio.sleep(0.05)
        return str(response.description)

    async def test_command_without_music(self) -> None:
        for option, active in (
            ("", True),
            ("", False),
            ("on", True),
            ("ON", True),
            ("off", False),
            ("off", False),
        ):
            text = await self.equalize(option)
            state = "on" if active else "off"
            self.assertEqual(text, f"Volume equalization is {state}.")
            # it is still so after a restart, whatever the config says.
            for self.bot.config.use_experimental_equalization in (True, False):
                data = GuildSpecificData(self.bot)
                data._guild_id = self.guild.id
                await data.load_guild_options_file()
                self.assertEqual(data.equalize, active)
        with self.assertRaises(exceptions.CommandError):
            await self.equalize("maybe")

    async def test_the_config_decides_without_a_choice(self) -> None:
        for self.bot.config.use_experimental_equalization in (True, False):
            self.assertEqual(
                self.bot.server_data[self.guild.id].equalize,
                self.bot.config.use_experimental_equalization,
            )

    async def test_command_changes_the_song_that_plays(self) -> None:
        player = self.make_running_player("A", "B")
        song: Any = player.current_entry
        for option, filters, starts in (
            ("on", "-af dynaudnorm=r=0.1:b=1,volume=6.00dB", 1),
            ("on", "-af dynaudnorm=r=0.1:b=1,volume=6.00dB", 0),
            ("off", "", 1),
            ("off", "", 0),
        ):
            with patch.object(player, "_start", wraps=player._start) as start:
                await self.equalize(option, player)
            self.assertEqual(start.call_count, starts)
            self.assertIs(player.current_entry, song)
            self.assertEqual(song.get_audio_filters(), filters)
            self.assertEqual(song.start_time, 5)
            self.assertEqual(self.queue_of(player), ["B"])

    async def test_command_in_a_pause(self) -> None:
        player = self.make_running_player("A")
        player.pause()
        await self.equalize("on", player)
        self.assertTrue(player.is_paused)
        with patch.object(player, "_start", wraps=player._start) as start:
            player.resume()
            await player.wait_until_restarted()
        start.assert_called_once()
        self.assertTrue(player.is_playing)

    async def test_command_while_a_song_starts(self) -> None:
        player = self.make_running_player("A", "B")
        next_song: Any = player.playlist.entries[0]
        next_song._is_downloaded = True
        player.skip()
        await asyncio.sleep(0)
        await self.equalize("on", player)
        self.assertIs(player.current_entry, next_song)
        self.assertIn("dynaudnorm", next_song.get_audio_filters())

    async def test_ready_song_starts_with_the_setting_of_now(self) -> None:
        """The next song is made ready early, maybe before the setting changes."""
        self.bot.config.use_opus_audio = True
        player = self.make_player()
        voice: Any = player.voice_client
        voice.channel.bitrate = 64000
        voice.play = MagicMock()
        song = make_entry("A")
        song.playlist = player.playlist
        song.probed_bitrate = 64
        for option, filters in (
            # the volume of users comes last, or the equalizer would undo it.
            ("off", "-af volume=0.25"),
            ("on", "-af dynaudnorm=r=0.1:b=1,volume=6.00dB,volume=0.25"),
            ("off", "-af volume=0.25"),
        ):
            await self.equalize(option)
            player.volume = 0.25
            with (
                patch.object(self.bot.filecache, "get_volume", return_value=(-30, -10)),
                patch("musicbot.player.FFmpegOpusAudio") as source,
            ):
                player.playlist.entries.append(song)
                await player._play()
            self.assertEqual(
                source.call_args.kwargs["options"], f"-vn -sn -dn {filters}"
            )

    async def test_command_with_a_stream(self) -> None:
        player = self.make_running_player("A")
        stream = StreamPlaylistEntry(player.playlist, make_info("radio"))
        self.start_playing(player, stream)
        await self.equalize("on", player)
        self.assertIs(player.current_entry, stream)
        self.assertEqual(stream.get_audio_filters(), "")


class SkipVoteTest(BotTestCase):
    async def test_only_listeners_can_vote(self) -> None:
        bot: Any = self.bot
        bot.config.skips_required = 2
        bot.config.skip_ratio_required = 1.0
        player = self.make_player("song")
        channel = player.voice_client.channel
        deaf, listener = make_member(3), make_member(4)
        deaf.voice.self_deaf = True
        channel.members = [self.user, deaf, listener]

        async def vote(member: Any) -> str:
            response = await bot.cmd_skip(
                None, self.guild, player, member, MagicMock(instaskip=False), channel
            )
            return str(response.description)

        for member in (make_member(5), deaf):
            with self.assertRaises(exceptions.CommandError):
                await vote(member)
        self.assertFalse(player.skip_state.skippers)
        self.assertIn("**1** more vote is", await vote(self.user))
        self.assertIn("Skipped", await vote(listener))


class AddSongTest(BotTestCase):
    async def test_playlist_of_a_video_link_is_shuffled(self) -> None:
        player = self.make_player("now")
        entries = [make_info(name).data for name in "ABC"]
        playlist = make_info(
            "list", _type="playlist", entries=entries, playlist_count=3
        )

        async def extract(url: str, **_kwargs: Any) -> Any:
            return playlist if "playlist?" in url else make_info("video")

        bot: Any = self.bot
        bot.downloader.extract_info = extract
        bot._wait_for_click = AsyncMock(return_value=EMOJI_CHECK_MARK_BUTTON)
        with patch("random.shuffle", list.reverse):
            await bot.cmd_shuffleplay(
                None,
                MagicMock(),
                player,
                MagicMock(typing=FakeTyping),
                self.guild,
                self.owner,
                bot.permissions.for_user(self.owner),
                [],
                "https://www.youtube.com/watch?v=abcdefghijk&list=PLabcdefgh",
            )
            for _ in range(100):
                await asyncio.sleep(0)
        songs = [title for title in self.queue_of(player) if title != "video"]
        self.assertEqual(songs, ["C", "B", "A"])

    async def test_fair_order_keeps_songs_without_an_author(self) -> None:
        player = self.make_player("now", "A", "B")
        left = make_entry("left", self.user)
        left.author = None
        player.playlist.entries.extend(
            [make_entry("auto"), left, make_entry("C", self.owner)]
        )
        player.playlist.reorder_for_round_robin()
        self.assertEqual(self.queue_of(player), ["A", "C", "B", "left"])

    async def test_playlist_is_sorted_once(self) -> None:
        self.bot.config.round_robin_queue = True
        channel = MagicMock(spec=discord.TextChannel)
        info = make_info("list", _type="playlist")
        info["entries"] = [make_info(t).data for t in ("X", "Y", "Z")]
        player = self.make_player("now", "A", "B")
        with patch.object(
            player.playlist,
            "reorder_for_round_robin",
            wraps=player.playlist.reorder_for_round_robin,
        ) as reorder:
            await player.playlist.import_from_info(
                info, head=False, author=self.owner, channel=channel
            )
        self.assertEqual(self.queue_of(player), ["A", "X", "B", "Y", "Z"])
        self.assertLessEqual(reorder.call_count, 2)

    async def test_position_in_the_fair_order(self) -> None:
        self.bot.config.round_robin_queue = True
        songs = make_info("list", _type="playlist")
        songs["entries"] = [make_info(t).data for t in ("X", "Y")]
        channel = MagicMock(spec=discord.TextChannel)
        kwargs: Any = {"head": False, "author": self.owner, "channel": channel}
        for is_list in (False, True):
            playlist = self.make_player("now", "A", "B", "C").playlist
            if is_list:
                _, position = await playlist.import_from_info(songs, **kwargs)
            else:
                _, position = await playlist.add_entry_from_info(
                    make_info("X"), **kwargs
                )
            self.assertEqual(position, 2)
            self.assertEqual(playlist.entries[1].title, "X")

    async def test_position_of_a_stream(self) -> None:
        playlist = self.make_player("now", "A").playlist
        for head, expected in ((True, 1), (False, 3)):
            _, position = await playlist.add_stream_from_info(
                make_info("stream"), head=head
            )
            self.assertEqual(position, expected)

    async def test_web_page_link_keeps_its_author(self) -> None:
        player = self.make_player()
        info = make_info("A", extractor="generic")
        info["__header_data"] = {"CONTENT-TYPE": "text/html"}
        entry, _ = await player.playlist.add_entry_from_info(
            info, author=self.user, channel=MagicMock()
        )
        self.assertIsInstance(entry, StreamPlaylistEntry)
        self.assertEqual(entry.author, self.user)
        self.assertIsNotNone(entry.channel)

    async def test_m3u8_link_can_be_played(self) -> None:
        playlist = self.make_player().playlist
        for content_type, is_allowed in (
            ("application/vnd.apple.mpegurl", True),
            ("application/x-mpegURL; charset=utf-8", True),
            ("application/pdf", False),
        ):
            info = make_info("A", extractor="generic")
            info["__header_data"] = {"CONTENT-TYPE": content_type}
            try:
                await playlist.add_entry_from_info(info)
            except exceptions.ExtractionError:
                self.assertFalse(is_allowed)
            else:
                self.assertTrue(is_allowed)

    async def test_playlist_with_a_missing_title(self) -> None:
        player = self.make_player()
        titles = ("A", None, "[Private video]", "[Deleted video]", "B")
        items = [dict(make_info(str(t)).data, title=t) for t in titles]
        info = make_info("list", _type="playlist", entries=items)
        await player.playlist.import_from_info(info, head=False)
        self.assertEqual(self.queue_of(player), ["A", "list - #2", "B"])


class WaitingTimeTest(BotTestCase):
    async def test_no_speed_or_volume_with_opus_probe(self) -> None:
        player = self.make_player("A", "B")
        entry: Any = player.current_entry
        entry.set_playback_speed(2.0)
        entry.playlist.bot.config.use_opus_probe = True
        self.bot.config.use_opus_probe = True
        wait = await player.playlist.estimate_time_until(1, player)
        self.assertEqual(wait.total_seconds(), 95)
        with self.assertRaisesRegex(exceptions.CommandError, "UseOpusProbe"):
            await self.bot.cmd_speed(None, self.guild, player, "2")
        with self.assertRaisesRegex(exceptions.CommandError, "UseOpusProbe"):
            await self.bot.cmd_volume(None, player, "50")
        self.assertEqual(self.queue_of(player), ["B"])

    async def test_speed_is_respected(self) -> None:
        player = self.make_player("A", "B", "C")
        entries: Any = [player.current_entry, *player.playlist.entries]
        entries[0].set_playback_speed(2.0)
        entries[1].set_playback_speed(0.5)
        # 95 of the 100 seconds are left of the first song.
        for position, seconds in ((1, 95 / 2), (2, 95 / 2 + 100 / 0.5)):
            wait = await player.playlist.estimate_time_until(position, player)
            self.assertEqual(wait.total_seconds(), seconds)

    async def test_wrong_speed_is_refused(self) -> None:
        player = self.make_player("A")
        for speed in ("0.4", "101", "inf", "nan", "fast"):
            with self.assertRaises(exceptions.CommandError):
                await self.bot.cmd_speed(None, self.guild, player, speed)
        self.assertIsNotNone(player.current_entry)


class QueuePageTest(BotTestCase):
    async def pages(self, page: str, songs: int, *reactions: str) -> List[str]:
        """Shows the queue at `page`, presses `reactions`, returns what was shown."""
        self.bot.config.queue_length = 10
        player = self.make_player("now", *(f"song{n}" for n in range(1, songs + 1)))
        bot: Any = self.bot
        bot.wait_for = AsyncMock(
            side_effect=[(MagicMock(emoji=r), None) for r in reactions]
            + [asyncio.TimeoutError()] * 2
        )
        bot.safe_send_message = AsyncMock(return_value=AsyncMock())
        # the bot may not have the permission to manage messages.
        error = discord.Forbidden(MagicMock(status=403), "missing permissions")
        message = bot.safe_send_message.return_value
        message.clear_reactions.side_effect = error
        bot.safe_edit_message = AsyncMock(return_value=message)
        bot.safe_delete_message = AsyncMock()
        await bot.cmd_queue(None, MagicMock(), player, page)
        calls = bot.safe_send_message.await_args_list
        calls += bot.safe_edit_message.await_args_list
        texts = [call.args[1].description for call in calls]
        return [t.split("\n\n")[1].split(" ")[0] + t.split("\n")[-1] for t in texts]

    async def test_pages(self) -> None:
        self.assertEqual(await self.pages("1", 20), ["`1.`Page **1** of **2**"])
        self.assertEqual(await self.pages("2", 20), ["`11.`Page **2** of **2**"])
        with self.assertRaises(exceptions.CommandError):
            await self.pages("3", 20)

    async def test_page_length_of_zero(self) -> None:
        self.bot.config.queue_length = 0
        player = self.make_player("now", "A", "B")
        self.assertEqual(self.bot.get_queue_page(None, player, 0)[2], 2)

    async def test_other_emojis_are_ignored(self) -> None:
        await self.pages("1", 20)
        bot: Any = self.bot
        bot._connection.user = MagicMock(spec=discord.ClientUser, id=99)
        await bot.cmd_queue(None, MagicMock(), self.make_player("now", *"ABCDEFGHIJKL"))
        check = bot.wait_for.await_args.kwargs["check"]
        message = bot.safe_send_message.return_value
        for emoji, expected in ((EMOJI_NEXT_ICON, True), ("\N{THUMBS UP SIGN}", False)):
            reaction = MagicMock(emoji=emoji, message=message)
            self.assertEqual(check(reaction, self.user), expected)

    async def test_fast_click(self) -> None:
        """A click counts while the bot still adds the other emojis."""
        bot: Any = self.bot
        bot._connection.user = MagicMock(spec=discord.ClientUser, id=99)
        message = AsyncMock(spec=discord.Message, id=1)

        async def add_reaction(emoji: str) -> None:
            reaction = MagicMock(emoji=emoji, message=message)
            bot.dispatch("reaction_add", reaction, bot.user)
            if emoji == EMOJI_NEXT_ICON:
                bot.dispatch("reaction_add", reaction, self.user)
            await asyncio.sleep(0.01)

        message.add_reaction.side_effect = add_reaction
        bot.safe_send_message = AsyncMock(return_value=message)
        bot.safe_edit_message = AsyncMock(return_value=None)
        player = self.make_player("now", *"ABCDEFGHIJKL")
        bot.config.delete_delay_long = 0.5
        with self.assertRaises(exceptions.CommandError):  # there is no new message.
            await bot.cmd_queue(None, MagicMock(), player)
        page = bot.safe_edit_message.await_args.args[1]
        self.assertIn("Page **2** of **2**", page.description)
        self.assertEqual(message.add_reaction.await_count, 2)

    async def test_not_allowed_to_add_emojis(self) -> None:
        bot: Any = self.bot
        error = discord.Forbidden(MagicMock(status=403), "missing permissions")
        message = bot.safe_send_message.return_value = AsyncMock()
        message.add_reaction.side_effect = error
        with self.assertRaisesRegex(exceptions.CommandError, "Add Reactions"):
            await bot.cmd_queue(
                None, MagicMock(), self.make_player("now", *"ABCDEFGHIJKL")
            )

    async def test_arrows_wrap_around(self) -> None:
        self.assertEqual(
            await self.pages("1", 20, EMOJI_NEXT_ICON, EMOJI_NEXT_ICON),
            [
                "`1.`Page **1** of **2**",
                "`11.`Page **2** of **2**",
                "`1.`Page **1** of **2**",
            ],
        )
        self.assertEqual(
            await self.pages("1", 20, EMOJI_PREV_ICON),
            ["`1.`Page **1** of **2**", "`11.`Page **2** of **2**"],
        )
