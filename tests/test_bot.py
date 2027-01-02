"""Prefix commands and events."""

import asyncio
import configparser
import copy
import errno
import inspect
import io
import logging
import os
import pathlib
import re
import runpy
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import discord
from aiohttp import web
from yt_dlp.utils import DownloadError, UnsupportedError

from musicbot import exceptions, write_path
from musicbot.constants import DEFAULT_LOGS_ROTATE_FORMAT, DISCORD_MSG_CHAR_LIMIT
from musicbot.constructs import Response
from musicbot.logs import disconnect_reason, rotate_log_files
from musicbot.utils import format_size_from_bytes

from .helpers import (
    ROOT,
    STARTUP_OPTIONS,
    Aliases,
    AutoPlaylistManager,
    BotTestCase,
    Config,
    ConfigDefaults,
    Downloader,
    ExtendedConfigParser,
    FakeTyping,
    GuildSpecificData,
    I18n,
    MusicBot,
    MusicPlayer,
    MusicPlayerState,
    Permissions,
    PermissionsDefaults,
    SongBlocklist,
    Spotify,
    SpotifyPlaylist,
    URLPlaylistEntry,
    UserBlocklist,
    make_entry,
    make_info,
    make_member,
    write_file,
)


class OnMessageTest(BotTestCase):
    async def ran(self, text: str, error: Any = None) -> bool:
        """True if the message `text` runs the shuffle command."""
        calls = []

        async def cmd_shuffle(guild: Any) -> None:
            calls.append(guild)
            if error:
                raise error

        bot: Any = self.bot
        bot.cmd_shuffle = cmd_shuffle
        bot.wait_until_ready = AsyncMock()
        bot._connection.user = MagicMock(spec=discord.ClientUser, id=99)
        channel = MagicMock(spec=discord.TextChannel, id=5, guild=self.guild)
        message = MagicMock(spec=discord.Message, content=text, channel=channel)
        message.author = self.owner
        message.guild = self.guild
        channel.typing.return_value = FakeTyping()
        await bot.on_message(message)
        return bool(calls)

    async def test_only_songs_bring_the_bot_to_the_channel(self) -> None:
        bot: Any = self.bot
        bot.get_player = AsyncMock(side_effect=exceptions.CommandError("not here"))
        self.assertTrue(bot.permissions.for_user(self.owner).summonplay)
        for name, handler in inspect.getmembers(bot, inspect.ismethod):
            needs = inspect.signature(handler).parameters
            # self.ran() replaces the shuffle command.
            if not re.match("cmd_(?!shuffle$)", name) or "player" not in needs:
                continue
            bot.get_player.reset_mock()
            command = name[len("cmd_") :]
            await self.ran(f"{bot.config.command_prefix}{command} 1")
            # every command that adds songs takes a link or a search.
            adds_songs = "song_url" in needs or command == "search"
            create = bot.get_player.await_args.kwargs["create"]
            self.assertEqual(create, adds_songs, command)

    async def test_perms_of_a_name_with_spaces(self) -> None:
        self.guild.get_member_named = {"Big Bob": self.user}.get
        await self.ran(f"{self.bot.config.command_prefix}perms Big Bob")
        send: Any = self.bot.safe_send_message
        self.assertIn("permissions of **user2**", send.await_args.args[1].description)

    async def test_shuffleplay_shows_the_whole_search(self) -> None:
        bot: Any = self.bot
        bot.get_player = AsyncMock(return_value=self.make_player("A"))
        bot._cmd_play = AsyncMock()
        await self.ran(f"{bot.config.command_prefix}shuffleplay my mix")
        response = bot.safe_send_message.await_args.args[1]
        self.assertIn("`my mix`", response.description)

    async def test_playlist_name_with_spaces(self) -> None:
        folder = pathlib.Path("config/playlists")
        folder.mkdir(exist_ok=True)
        (folder / "my songs.txt").write_text("song1\n", encoding="utf8")
        for typed, expected in (
            ("my songs", "my songs.txt"),
            ("My Songs.txt", "my songs.txt"),
            ("new list", "new list.txt"),
        ):
            await self.ran(f"{self.bot.config.command_prefix}autoplaylist set {typed}")
            playlist = self.bot.server_data[self.guild.id].autoplaylist
            self.assertEqual(playlist.filename, expected)

    async def test_extra_words_do_no_harm(self) -> None:
        self.make_player("A", "B")
        await self.ran(f"{self.bot.config.command_prefix}queue 1 word")
        send: Any = self.bot.safe_send_message
        self.assertIn("**B**", send.await_args.args[1].description)

    async def test_display_commands_need_no_voice_channel(self) -> None:
        bot: Any = self.bot
        bot.get_player = AsyncMock()
        send = bot.safe_send_message
        no_songs = "Nothing is playing"
        self.owner.voice = None
        for songs in ([], ["A", "B"]):
            if songs:
                self.make_player(*songs)
            for command, empty, expected in (
                ("queue", no_songs, "**B**"),
                ("np", no_songs, "A"),
                ("nowplaying", no_songs, "A"),
                ("songprogress", no_songs, "A"),
                ("autoplaylist show", "Current playlist", "Current playlist"),
            ):
                send.reset_mock()
                await self.ran(f"{bot.config.command_prefix}{command}")
                answer = send.await_args.args[1]
                text = f"{answer.title} {answer.description}"
                self.assertIn(expected if songs else empty, text, command)
        # the songs of a playlist are only added for someone who can hear them.
        await self.ran(f"{bot.config.command_prefix}autoplaylist queue")
        answer = send.await_args.args[1]
        self.assertIn("must be in a voice channel", answer.description)
        bot.get_player.assert_not_called()
        # errors look the same as the errors of slash commands.
        self.assertIsNone(answer.title)
        self.assertNotIn("```", answer.description)

    async def test_extra_spaces_do_no_harm(self) -> None:
        player = self.make_player("A")
        prefix = self.bot.config.command_prefix
        await self.ran(f"{prefix}volume  50")
        self.assertEqual(player.volume, 0.5)
        got = []

        async def cmd_play(song_url: str, leftover_args: List[str]) -> None:
            got.append([song_url, *leftover_args])

        bot: Any = self.bot
        bot.cmd_play = cmd_play
        for text, words in (
            ("https://example.com", ["https://example.com"]),
            ("a  b", ["a", "b"]),
            ("\na\nb", ["a", "b"]),
            ("file://my  song.mp3", ["file://my", "", "song.mp3"]),
        ):
            await self.ran(f"{prefix}play  {text}")
            self.assertEqual(got.pop(), words)

    async def test_prefix(self) -> None:
        prefix = self.bot.config.command_prefix
        for mentions in (True, False):
            self.bot.config.commands_via_mention = mentions
            self.assertTrue(await self.ran(f"{prefix}shuffle"))
            self.assertFalse(await self.ran("xshuffle"))
            self.assertFalse(await self.ran("shuffle"))
            self.assertEqual(await self.ran("<@99> shuffle"), mentions)
            self.assertEqual(await self.ran("<@99>\nshuffle\nx"), mentions)
        self.assertTrue(await self.ran(f"{prefix}shuffle\nx"))

    async def test_blocked_user(self) -> None:
        config = self.bot.config
        config.user_blocklist.items.add(str(self.owner.id))
        # the owner can not be blocked.
        self.assertTrue(await self.ran(f"{config.command_prefix}shuffle"))
        config.owner_id = 0
        self.assertFalse(await self.ran(f"{config.command_prefix}shuffle"))
        config.user_blocklist_enabled = False
        self.assertTrue(await self.ran(f"{config.command_prefix}shuffle"))

    async def test_unblock_a_user_who_left(self) -> None:
        file = pathlib.Path("left.txt")
        self.addCleanup(file.unlink)
        blocklist = self.bot.config.user_blocklist = UserBlocklist(file)
        blocklist.append_items(["222", "333", "name"])
        for text in ("222", "<@333>", "name"):
            response = await self.bot.cmd_blockuser(None, [], "Remove", [text])
            self.assertIn("**1** user.", response.description)
        self.assertEqual(UserBlocklist(file).items, set())
        for option in ("remove", "add"):
            with self.assertRaises(exceptions.CommandError):
                await self.bot.cmd_blockuser(None, [], option, ["222"])
        # the text of a mention is not a second user.
        users = [self.user]
        with patch.object(self.bot, "get_user", return_value=self.user):
            await self.bot.cmd_blockuser(None, users, "status", ["<@2>"])
        self.assertEqual(users, [self.user])

    async def test_listids_ignores_upper_case(self) -> None:
        self.guild.members = [self.user]
        self.guild.roles = []
        response = await self.bot.cmd_listids(
            None, self.guild, self.owner, ["ROLES"], "Users"
        )
        self.assertEqual(response.files[0].filename, "guild-ids-users.txt")

    async def test_unexpected_error_is_answered(self) -> None:
        self.bot.config.debug_mode = False
        with patch("musicbot.bot.log") as log:
            await self.ran(f"{self.bot.config.command_prefix}shuffle", KeyError("why"))
        self.assertTrue(log.error.call_args.kwargs["exc_info"])
        send: Any = self.bot.safe_send_message
        text = send.await_args.args[1].description
        self.assertIn("Something went wrong", text)
        self.assertNotIn("why", text)


class SendMessageTest(BotTestCase):
    async def test_failed_message_is_logged(self) -> None:
        channel = AsyncMock(spec=discord.TextChannel)
        channel.name = "music"
        answer = MagicMock(status=500, reason="Server Error")
        channel.send.side_effect = discord.HTTPException(answer, "try later")
        with patch("musicbot.bot.log.error") as error:
            sent = await MusicBot.safe_send_message(self.bot, channel, Response("hi"))
        self.assertIsNone(sent)
        text = error.call_args.args[0] % error.call_args.args[1]
        self.assertTrue(text.startswith('Failed to send message to "music":  500'))
        self.assertIn("try later", text)

    async def test_message_is_not_repeated_when_discord_is_busy(self) -> None:
        # discord.py already waited and tried again.
        headers = {"RETRY-AFTER": "0.001"}
        answer = MagicMock(status=429, reason="Too Many Requests", headers=headers)
        busy = discord.HTTPException(answer, "wait")
        message = AsyncMock(spec=discord.Message)
        channel = AsyncMock(spec=discord.TextChannel)
        channel.name = "music"
        bot = self.bot
        del bot.safe_send_message  # type: ignore[method-assign]
        for call, action in (
            (channel.send, bot.safe_send_message(channel, Response("hi"))),
            (message.edit, bot.safe_edit_message(message, Response("hi"))),
            (message.delete, MusicBot.safe_delete_message(bot, message)),
        ):
            call.side_effect = [busy, None]
            with patch("musicbot.bot.log") as log:
                await action
                await asyncio.sleep(0.01)
            call.assert_awaited_once()
            self.assertIn("429", str(log.mock_calls))

    async def test_song_titles_do_not_notify_everyone(self) -> None:
        bot: Any = self.bot
        del bot.safe_send_message
        bot.config.embeds = False
        state = bot._connection
        gone = discord.NotFound(MagicMock(status=404, reason="gone"), "gone")
        data: Any = {"id": "5", "name": "c", "type": 0, "position": 0}
        channel = discord.TextChannel(state=state, guild=self.guild, data=data)
        with patch.object(
            state.http, "send_message", AsyncMock(side_effect=gone)
        ) as send:
            await bot.safe_send_message(channel, Response("Added @everyone <@&7>"))
        payload = send.await_args.kwargs["params"].payload
        self.assertIn("@everyone <@&7>", payload["content"])
        self.assertEqual(payload["allowed_mentions"]["parse"], ["users"])

    async def test_edited_message_has_only_the_new_text(self) -> None:
        new = Response("new")
        cards = Response("cards", force_text=True)
        for embeds, content, expected in (
            (True, new, {"content": None, "embed": new}),
            (True, cards, {"content": "cards\n", "embed": None}),
            (False, new, {"content": "new\n", "embed": None}),
        ):
            self.bot.config.embeds = embeds
            message = AsyncMock(spec=discord.Message)
            await self.bot.safe_edit_message(message, content)
            message.edit.assert_awaited_once_with(**expected)

    async def test_closed_direct_messages(self) -> None:
        """The answer is sent to the channel, with its files."""
        del self.bot.safe_send_message  # type: ignore[method-assign]
        received: List[bytes] = []

        async def send(*_args: Any, files: Any, **_kwargs: Any) -> Any:
            received.append(files[0].fp.read())
            return AsyncMock(spec=discord.Message)

        async def refuse(*args: Any, **kwargs: Any) -> None:
            await send(*args, **kwargs)
            error = {"code": 50007, "message": "Cannot send messages to this user"}
            raise discord.Forbidden(MagicMock(status=403, reason="Forbidden"), error)

        channel = AsyncMock(spec=discord.TextChannel)
        channel.send = send
        self.user.send = refuse
        file = discord.File(io.BytesIO(b"songs"), filename="songs.txt")
        answer = Response("hi", files=[file], sent_from=channel, delete_after=0)
        self.assertIsNotNone(await self.bot.safe_send_message(self.user, answer))
        self.assertEqual(received, [b"songs", b"songs"])


class TaskTest(BotTestCase):
    async def test_cancelled_task_is_cleaned_up(self) -> None:
        errors: List[Any] = []
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda _loop, context: errors.append(context))
        self.bot.create_task(asyncio.sleep(9))
        (task,) = self.bot.task_pool
        task.cancel()
        await asyncio.sleep(0.01)
        self.assertEqual((errors, self.bot.task_pool), ([], set()))


class WriteFileTest(unittest.TestCase):
    def test_old_file_survives_a_failed_write(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            file = pathlib.Path(folder, "real.ini")
            link = pathlib.Path(folder, "link.ini")
            file.write_text("old", encoding="utf8")
            file.chmod(0o600)
            link.symlink_to(file)
            with patch.object(pathlib.Path, "write_text", side_effect=OSError):
                with self.assertRaises(OSError):
                    write_file(link, "new")
            self.assertEqual(file.read_text(encoding="utf8"), "old")

            write_file(link, "new é")
            self.assertTrue(link.is_symlink())
            self.assertEqual(file.read_text(encoding="utf8"), "new é")
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)

            # a file that cannot be replaced is written directly.
            with patch("os.replace", side_effect=OSError):
                write_file(file, "newer")
            self.assertEqual(file.read_text(encoding="utf8"), "newer")
            self.assertEqual(len(list(file.parent.iterdir())), 2)

            # the same if the folder is read-only.
            full = OSError(errno.ENOSPC, "disk is full")
            with patch.object(pathlib.Path, "touch", side_effect=full):
                with self.assertRaises(OSError):
                    write_file(file, "newest")
            denied = PermissionError(errno.EACCES, "denied")
            with patch.object(pathlib.Path, "touch", side_effect=denied):
                write_file(file, "newest")
            self.assertEqual(file.read_text(encoding="utf8"), "newest")


class CheckUpdatesTest(BotTestCase):
    async def test_failed_check_is_not_up_to_date(self) -> None:
        pip = MagicMock()
        pip.communicate = AsyncMock(return_value=(b'{"install": []}', b""))
        for error, expected in ((None, True), (RuntimeError("offline"), False)):
            with (
                patch("asyncio.create_subprocess_exec", AsyncMock(return_value=pip)),
                patch(
                    "musicbot.bot.check_bot_updates",
                    side_effect=error,
                    return_value=None,
                ),
            ):
                response: Any = await self.bot.cmd_checkupdates(None, AsyncMock())
            self.assertEqual("up to date" in response.description, expected)
        with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=pip)):
            with patch("shutil.which", return_value=None):
                response = await self.bot.cmd_checkupdates(None, AsyncMock())
        self.assertIn("couldn't check for all", response.description)
        self.assertIn("**Packages I need:**\nNo updates.", response.description)


class LogTest(unittest.TestCase):
    def test_name_of_an_old_log_has_the_minutes(self) -> None:
        self.assertIn("%H%M%S", DEFAULT_LOGS_ROTATE_FORMAT)
        for text in ConfigDefaults.logs_date_format, (
            ROOT / "config" / "example_options.ini"
        ).read_text(encoding="utf8"):
            self.assertIn(DEFAULT_LOGS_ROTATE_FORMAT, text)

    def test_date_with_characters_that_a_file_name_cannot_have(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            log = pathlib.Path(folder, "musicbot.log")
            log.touch()
            with (
                patch("musicbot.logs.write_path", return_value=log),
                patch("builtins.print"),
            ):
                rotate_log_files(5, ".%Y/%m:%d")
            (old,) = pathlib.Path(folder).iterdir()
        self.assertRegex(old.name, r"^musicbot\.\d{4}-\d\d-\d\d\.log$")

    def test_log_lines_name_their_source(self) -> None:
        log: Any = logging.getLogger("musicbot.test")
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, logging.CRITICAL)
        names = ("critical", "exception", "error", "warning", "info", "debug")
        names += ("voicedebug", "ffmpeg", "noise", "everything")
        with self.assertLogs(log, 1) as logs:
            for name in names:
                getattr(log, name)("x")
            log.log(logging.INFO, "x")
            log.info("")  # this showed the header of the translation file.
            log.info(["a", "list"])
        functions = {record.funcName for record in logs.records}
        self.assertEqual(functions, {"test_log_lines_name_their_source"})
        texts = [record.getMessage() for record in logs.records]
        self.assertEqual(texts, ["x"] * 11 + ["", "['a', 'list']"])

    def run_code(self, folder: str, code: str) -> Dict[str, str]:
        """Run `code` in a new process, and return the log files that it made."""
        start = pathlib.Path(folder, "start")
        start.mkdir(exist_ok=True)
        code = (
            "import asyncio, logging, os, time, musicbot\n"
            "musicbot.set_write_base('../data')\n"
            "from musicbot.logs import *; setup_loggers()\n" + code
        )
        subprocess.run(
            [sys.executable, "-c", code],
            check=True,
            cwd=start,
            env={**os.environ, "PYTHONPATH": str(ROOT)},
            capture_output=True,
        )
        files = pathlib.Path(folder, "data/logs").iterdir()
        return {file.name: file.read_text(encoding="utf-8") for file in files}

    def test_log_files(self) -> None:
        names = ("discord.client", "musicbot.bot", "asyncio")
        code = f"for name in {names}: logging.getLogger(name).warning(name + '!')\n"
        with tempfile.TemporaryDirectory() as folder:
            logs = self.run_code(folder, code)
            self.assertEqual(set(logs), {"discord.log", "musicbot.log"})
            self.assertEqual(
                [[f"{name}!" in logs[file] for name in names] for file in sorted(logs)],
                [[True, False, False], [False, True, True]],
            )
            # it did not close its logs, like after a crash.
            logs = self.run_code(folder, "logging.getLogger('musicbot').error('new')")
        self.assertIn("musicbot.bot!", logs["musicbot.log"])
        self.assertIn("new", logs["musicbot.log"])

    def test_slow_log_does_not_stop_the_bot(self) -> None:
        """A console is paused while someone selects text in it."""
        code = (
            "class Paused(logging.Handler):\n"
            "    def emit(self, record): time.sleep(0.5)\n"
            "logging.getLogger().handlers.insert(0, Paused())\n"
            "start_log_thread(); start = time.monotonic()\n"
            "log = logging.getLogger('musicbot.test')\n"
            "for number in range(3): log.warning('line %s', number)\n"
            "log.warning('it took %.1f s', time.monotonic() - start)\n"
            "shutdown_loggers()\n"
        )
        with tempfile.TemporaryDirectory() as folder:
            (text,) = self.run_code(folder, code).values()
        lines = [line.rpartition(": ")[2] for line in text.splitlines()]
        expected = ["line 0", "line 1", "line 2", "it took 0.0 s"]
        self.assertEqual(lines[:4], expected)


class BotLogTest(BotTestCase):
    async def test_task_errors_are_logged_with_their_trace(self) -> None:
        async def fail(**_kwargs: Any) -> None:
            raise KeyError("x")

        def fail_now(**_kwargs: Any) -> None:
            raise KeyError("x")

        player = self.make_player()
        player.on("test", fail).on("test", fail_now)
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, logging.CRITICAL)
        with self.assertLogs("musicbot", logging.ERROR) as logs:
            self.bot.create_task(fail(), name="MB_Test")
            player.emit("test")
            await asyncio.sleep(0.01)
        self.assertEqual(len(logs.output), 3)
        for text in logs.output:
            self.assertIn("raise KeyError", text)

    async def test_refused_song_is_one_line(self) -> None:
        """The log had 50 lines with the same reason in it four times."""
        error = exceptions.ExtractionError(
            "No.\n%(raw_error)s", fmt_args={"raw_error": "Sign in"}
        )
        player = self.make_player("A")
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, logging.CRITICAL)
        for debug_mode in (False, True):
            self.bot.config.debug_mode = debug_mode
            with self.assertLogs("musicbot", logging.INFO) as logs:
                await self.bot.on_player_error(player, player.current_entry, error)
            (text,) = logs.output
            self.assertIn("Sign in", text)
            self.assertEqual("ExtractionError" in text, debug_mode)
            # a bug always needs the trace.
            with self.assertLogs("musicbot", logging.INFO) as logs:
                await self.bot.on_player_error(player, None, KeyError("x"))
            self.assertIn("KeyError: 'x'", logs.output[0])

    async def test_log_shows_the_songs(self) -> None:
        player: Any = self.make_running_player("A")
        player.voice_client.guild.name = "Home"
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, logging.CRITICAL)
        with self.assertLogs("musicbot", logging.INFO) as logs:
            player.emit("play", player=player, entry=player.current_entry)
            await asyncio.sleep(0.05)
            player.restart_song()  # like a seek.
            await player.wait_until_restarted()
            await asyncio.sleep(0.05)
            player.skip()
            await asyncio.sleep(0.05)
        texts = [record.getMessage() for record in logs.records]
        songs = [text for text in texts if "  A" in text]
        self.assertEqual(
            songs,
            [
                "Playing in Home:  A  (01:40)  https://example.com/A",
                "Song ended after 00:05 in Home:  A",
            ],
        )

    async def test_log_says_why_the_connection_was_lost(self) -> None:
        """Uses the real code of discord.py, as its texts can change."""
        gateway = logging.getLogger("discord.gateway")
        levels = [
            (name, name.level) for name in (gateway, logging.getLogger("discord"))
        ]
        for logger, level in levels:
            self.addCleanup(logger.setLevel, level)
        gateway.setLevel(logging.DEBUG)
        logging.getLogger("discord").setLevel(logging.INFO)
        gateway.addFilter(disconnect_reason)
        self.addCleanup(gateway.removeFilter, disconnect_reason)
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, logging.CRITICAL)
        shown: List[str] = []
        handler = logging.Handler(logging.DEBUG)
        handler.emit = lambda record: shown.append(record.getMessage())  # type: ignore[method-assign]
        gateway.addHandler(handler)
        self.addCleanup(gateway.removeHandler, handler)

        async def serve(request: web.Request) -> web.WebSocketResponse:
            """Lose the connection in the way that the URL names."""
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            how = request.match_info["how"]
            if how == "reconnect":
                await socket.send_json({"op": 7, "d": None})
            elif how == "invalid":
                await socket.send_json({"op": 9, "d": False})
            elif how == "close":
                await socket.close(code=4009)
            await socket.receive()
            return socket

        app = web.Application()
        app.router.add_get("/{how}", serve)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        url = "http://{}:{}/".format(*runner.addresses[0])

        async def check(expected: str) -> None:
            with self.assertLogs("musicbot", logging.INFO) as logs:
                await self.bot.on_disconnect()
            self.assertEqual(
                logs.records[0].getMessage(),
                f"DJ-Roomba lost the connection to Discord. Reason: {expected}",
            )

        async with aiohttp.ClientSession() as session:
            for how, expected in (
                ("reconnect", "Discord asked for a new connection."),
                ("invalid", "Discord ended the session."),
                ("close", "The connection was closed with code 4009."),
                ("silent", "Discord stopped answering."),
                ("no-heartbeat", "Discord stopped answering."),
            ):
                async with session.ws_connect(url + how) as socket:
                    ws = discord.gateway.DiscordWebSocket(
                        socket, loop=asyncio.get_running_loop()
                    )
                    ws.shard_id = ws.session_id = ws.sequence = None
                    ws._max_heartbeat_timeout = 0.05 if how == "silent" else 5
                    if how == "no-heartbeat":
                        keep_alive = discord.gateway.KeepAliveHandler(
                            ws=ws, interval=0.01
                        )
                        keep_alive.heartbeat_timeout = -1
                        keep_alive.start()
                    with self.assertRaises(discord.gateway.ReconnectWebSocket):
                        await ws.poll_event()
                await check(expected)
        await check("Not known. The file discord.log may say more.")
        self.assertEqual(
            shown,
            [
                "Shard ID None session has been invalidated.",
                "Shard ID None has stopped responding to the gateway. "
                "Closing and restarting.",
            ],
            "debug lines are only read, and not logged",
        )

    async def test_log_of_deleted_messages(self) -> None:
        """An embed has no text, so the log names the message by its ID."""
        message = MagicMock(spec=discord.Message, id=42, clean_content="")
        response = MagicMock(status=404, reason="")
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, logging.CRITICAL)
        message.delete = AsyncMock(side_effect=discord.NotFound(response, ""))
        with self.assertNoLogs("musicbot", logging.INFO):
            await self.bot.safe_delete_message(message)
        message.delete = AsyncMock(side_effect=discord.Forbidden(response, ""))
        with self.assertLogs("musicbot", logging.INFO) as logs:
            await self.bot.safe_delete_message(message)
        self.assertIn('message "42", no permission', logs.output[0])

    async def test_log_shows_warnings_of_ytdlp(self) -> None:
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, logging.CRITICAL)
        ytdl = self.bot.downloader.unsafe_ytdl
        with self.assertLogs("musicbot", logging.INFO) as logs:
            ytdl.to_screen("[download] 50%")
            ytdl.report_warning("No JavaScript runtime")
        (text,) = logs.output
        self.assertIn("No JavaScript runtime", text)


class SettingsTest(BotTestCase):
    async def test_example_config_limits_the_cache(self) -> None:
        config = self.bot.config
        self.assertEqual(config.storage_limit_bytes, 5 * 1024**3)
        self.assertEqual(config.storage_limit_bytes, ConfigDefaults.storage_limit_bytes)
        self.assertFalse(config.storage_retain_autoplay)
        self.assertFalse(ConfigDefaults.storage_retain_autoplay)

    async def test_new_config_is_used_everywhere(self) -> None:
        ssd = self.bot.server_data[self.guild.id]
        self.bot.config = copy.copy(self.bot.config)
        self.bot.config.command_prefix = "$"
        self.assertEqual(ssd.command_prefix, "$")
        self.assertIs(self.bot.filecache.config, self.bot.config)

    async def test_error_names_the_wrong_option(self) -> None:
        for name, setting in (("options", "DefaultSpeed"), ("permissions", "MaxSongs")):
            text = pathlib.Path(f"config/{name}.ini").read_text(encoding="utf8")
            text = re.sub(rf"(?m)^{setting} *=.*", f"{setting} = many", text)
            file = pathlib.Path(f"wrong_{name}.ini")
            file.write_text(text, encoding="utf8")
            with self.assertRaises(exceptions.HelpfulError) as caught:
                (Config if name == "options" else Permissions)(file)
            self.assertIn(
                f"{setting} has an invalid value:  many", str(caught.exception)
            )

    async def test_files_with_mistakes(self) -> None:
        for name, load, section in (
            ("options", Config, "Files"),
            ("permissions", Permissions, "DJ"),
        ):
            text = pathlib.Path(f"config/{name}.ini").read_text(encoding="utf8")
            file = pathlib.Path(f"mistakes_{name}.ini")
            for data in (
                f"{text}\n[{section}]\n".encode("utf8"),
                f"{text}\n# \xe9\n".encode("latin-1", "replace"),
            ):
                file.write_bytes(data)
                with self.assertRaises(exceptions.HelpfulError) as caught:
                    load(file)
                self.assertIn(file.name, str(caught.exception))

            # some editors save a mark at the start of the file.
            file.write_text(text, encoding="utf-8-sig")
            loaded: Any = load(file)
            if name == "options":
                option = loaded.register.get_config_option("Files", "LogsMaxKept")
                self.assertTrue(loaded.save_option(option))
            else:
                self.assertIn("DJ", loaded.groups)
                self.assertTrue(loaded.save_group("DJ"))
            load(file)

    async def test_path_in_the_home_folder(self) -> None:
        file = pathlib.Path("home_options.ini")
        text = self.bot.config.config_file.read_text(encoding="utf8")
        text = re.sub(r"(?m)^(EnableLocalMedia) *=.*", r"\1 = yes", text)
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp).resolve()
            (home / "file").touch()
            for path, found in (("~/a/Music", True), ("~/file/Music", False)):
                file.write_text(
                    re.sub(
                        "(?m)^MediaFileDirectory *=.*",
                        f"MediaFileDirectory = {path}",
                        text,
                    ),
                    encoding="utf8",
                )
                with patch.dict(os.environ, HOME=tmp, USERPROFILE=tmp):
                    config = Config(file)
                self.assertEqual(config.media_file_dir, home / path[2:])
                self.assertEqual(config.media_file_dir.is_dir(), found)
        self.assertFalse(pathlib.Path("~").exists())

    async def test_broken_server_options_are_kept(self) -> None:
        self.guild.id = 12
        ssd = self.bot.server_data[self.guild.id]
        file = self.bot.config.data_path.joinpath("12", "options.json")
        file.parent.mkdir(parents=True, exist_ok=True)
        broken = file.with_suffix(".json.broken")
        for data in (
            b'{"command_prefix": "?",}',
            b'["?"]',
            b'{"command_prefix": "\xe9"}',
        ):
            file.write_bytes(data)
            await ssd.load_guild_options_file()
            self.assertEqual(broken.read_bytes(), data)
            ssd.command_prefix = "$"
            await ssd.save_guild_options_file()
            self.assertIn('"$"', file.read_text(encoding="utf8"))

        # nothing is known about a file that cannot be read.
        ssd = self.bot.server_data[self.guild.id] = GuildSpecificData(self.bot)
        with patch.object(pathlib.Path, "read_text", side_effect=PermissionError):
            await ssd.load_guild_options_file()
        ssd.command_prefix = "!"
        await ssd.save_guild_options_file()
        self.assertIn('"$"', file.read_text(encoding="utf8"))

    async def test_reload_does_not_enable_spotify(self) -> None:
        file = pathlib.Path("spotify_options.ini")
        text = self.bot.config.config_file.read_text(encoding="utf8")
        text = re.sub(r"(Spotify_Client\w+) *=.*", r"\1 = x", text)
        file.write_text(text, encoding="utf8")
        self.bot._config_file = file
        for enabled in (False, True):
            self.bot.config.spotify_enabled = enabled
            with patch.object(Config, "async_validate", AsyncMock()):
                await self.bot.cmd_config(None, "reload", [])
            self.assertEqual(self.bot.config.config_file, file)
            self.assertEqual(self.bot.config.spotify_enabled, enabled)

    async def test_long_list_is_sent_without_embeds(self) -> None:
        del self.bot.safe_send_message  # type: ignore[method-assign]
        self.bot.config.embeds = False
        channel = AsyncMock(spec=discord.TextChannel)
        content: Any = await self.bot.cmd_config(None, "list", [])
        await self.bot.safe_send_message(channel, content)
        embed = channel.send.await_args.kwargs["embed"]
        self.assertGreater(len(embed.description), DISCORD_MSG_CHAR_LIMIT)
        self.assertLess(len(embed.description), 4096)

    async def test_values_out_of_range_are_refused(self) -> None:
        config = self.bot.config
        for option, value in (
            ("DefaultSpeed", "-1"),
            ("DefaultSpeed", "nan"),
            ("DefaultSpeed", "101"),
            ("StatusMessage", "x" * 129),
            ("DefaultSearchResults", "0"),
            ("SaveVideos", "nope"),
            ("DefaultVolume", "loud"),
            ("DefaultVolume", "150%"),
            ("DefaultVolume", "nan"),
            ("StorageLimitBytes", "many"),
            ("DeleteDelayShort", "never"),
        ):
            opt = next(o for o in config.register.option_list if o.option == option)
            before = getattr(config, opt.dest)
            with self.assertRaises(exceptions.CommandError):
                await self.bot.cmd_config(None, "set", [opt.section, option, value])
            self.assertEqual(getattr(config, opt.dest), before)
        await self.bot.cmd_config(None, "set", ["Playback", "DefaultSpeed", "1.5"])
        self.assertEqual(config.default_speed, 1.5)
        await self.bot.cmd_config(None, "set", ["Playback", "DefaultVolume", "12.5%"])
        self.assertEqual(config.default_volume, 0.125)
        with self.assertRaises(exceptions.CommandError):
            await self.bot.cmd_setperms(None, ["DJ", "InstaSkip", "nope"], "set")

        # every default value is still allowed.
        for opt in config.register.option_list:
            if opt.editable:
                default = config.register.to_ini(opt, use_default=True)
                self.assertTrue(config.update_option(opt, default), opt)

    async def test_negative_limits(self) -> None:
        file = pathlib.Path("negative_options.ini")
        text = self.bot.config.config_file.read_text(encoding="utf8")
        names = "DefaultSearchResults|StorageLimitDays|StorageLimitBytes"
        text = re.sub(rf"(?m)^({names}) *=.*", r"\1 = -1", text)
        file.write_text(text, encoding="utf8")
        config = Config(file)
        self.assertEqual(config.defaultsearchresults, 1)
        self.assertEqual(config.storage_limit_days, 0)
        self.assertEqual(config.storage_limit_bytes, 0)

    async def test_show_permission_values(self) -> None:
        group = self.bot.permissions.default_group
        group.command_blacklist = {"play", "clear"}
        group.command_whitelist = set()
        group.max_songs = 7
        for option, value in (
            ("CommandBlacklist", "clear, play"),
            ("CommandWhitelist", "(All allowed)"),
            ("MaxSongs", "7"),
            ("InstaSkip", "False"),
        ):
            response = await self.bot.cmd_setperms(None, ["Default", option], "show")
            self.assertIn(f"**Now:** `{value}`", response.description)

    async def test_options_that_need_a_restart(self) -> None:
        options = {o.option: o for o in self.bot.config.register.option_list}
        self.assertLessEqual(STARTUP_OPTIONS, set(options))
        for name, expected in (("YtdlpConcurrentFrags", True), ("QueueLength", False)):
            section = options[name].section
            for sub, args in (("set", ["4"]), ("reset", [])):
                response = await self.bot.cmd_config(None, sub, [section, name, *args])
                self.assertEqual("restart me" in response.description, expected)

    async def test_config_without_the_section(self) -> None:
        register = self.bot.config.register
        options = {o.option for o in register.option_list}
        self.assertFalse(options & register.sections)
        for text, attribute, value in (
            ("StatusMessage hello", "status_message", "hello"),
            ("StatusMessage hello big world", "status_message", "hello big world"),
            ("MusicBot StatusMessage a b", "status_message", "a b"),
            ("AutojoinChannels 111 222", "autojoin_channels", {111, 222}),
        ):
            await self.bot.cmd_config(None, "set", text.split())
            self.assertEqual(getattr(self.bot.config, attribute), value)
        for text, error in (
            ("Playbak DefaultSpeed 2", "There is no section"),
            ("DefaultSped", "can't find this option"),
            ("Playback", "Give a section"),
            ("", "Give a section"),
            ("StatusMessage", "Give a section, an option and a value"),
        ):
            with self.assertRaisesRegex(exceptions.CommandError, error):
                await self.bot.cmd_config(None, "set", text.split())

    async def test_show_config_values(self) -> None:
        self.bot.config.autojoin_channels = {7}
        for section, option, value in (
            ("ChatCommands", "BindToChannels", "(empty)"),
            ("MusicBot", "AutojoinChannels", "7"),
            ("Playback", "UseOpusAudio", "yes"),
        ):
            response = await self.bot.cmd_config(None, "show", [section, option])
            self.assertIn(f"**Now:** `{value}`", response.description)
        response = await self.bot.cmd_config(
            None, "help", ["ChatCommands", "BindToChannels"]
        )
        self.assertIn("Default: `(empty)`", response.description)

    async def test_help_shows_no_placeholders(self) -> None:
        for option in (
            self.bot.config.register.option_list
            + self.bot.permissions.register.option_list
        ):
            self.assertNotIn("%(", option.comment, str(option))
        for names in (["files", "logsmaxkept"], ["LOGSMAXKEPT"]):
            response = await self.bot.cmd_config(None, "show", names)
            self.assertIn("[Files] > LogsMaxKept", response.description)
        response = await self.bot.cmd_config(None, "help", ["Files", "LogsMaxKept"])
        self.assertIn("number is 100.", response.description)

    async def test_help_ignores_upper_case(self) -> None:
        for command in ("Play", "ALL"):
            args: Any = (None, MagicMock(author=self.owner), self.guild)
            response = await self.bot.cmd_help(*args, command)
            expected = await self.bot.cmd_help(*args, command.lower())
            self.assertEqual(response.description, expected.description)

    async def test_follow(self) -> None:
        other = make_member(3)
        data = self.bot.server_data[self.guild.id]
        for author, mentions, expected in (
            (self.user, [], self.user),
            (self.owner, [other], other),
            (self.owner, [], self.owner),
            (self.owner, [other], other),
            (self.owner, [other], None),
            # only the owner can choose another member.
            (self.user, [other], self.user),
            (self.user, [], None),
        ):
            await self.bot.cmd_follow(None, self.guild, author, mentions)
            self.assertIs(data.follow_user, expected)

    async def test_set_permission_with_a_mention(self) -> None:
        for args, expected in (
            (["DJ", "UserList", "<@2>", "<@!3>"], {2, 3}),
            (["DJ", "UserList", "<@2><@3>"], {2, 3}),
            (["DJ", "UserList", "4,", "5"], {4, 5}),
        ):
            await self.bot.cmd_setperms(None, args, "set")
            self.assertEqual(self.bot.permissions.groups["DJ"].user_list, expected)

        # without a value, it is set to the default.
        await self.bot.cmd_setperms(None, ["DJ", "UserList"], "set")
        self.assertEqual(self.bot.permissions.groups["DJ"].user_list, set())
        for args in ([], ["DJ"]):
            with self.assertRaises(exceptions.CommandError):
                await self.bot.cmd_setperms(None, args, "set")

        await self.bot.cmd_config(None, "set", ["BindToChannels", "<#7>"])
        self.assertEqual(self.bot.config.bound_channels, {7})

    async def test_remove_permission_group(self) -> None:
        permissions = self.bot.permissions
        file = permissions.perms_file
        self.addCleanup(file.write_bytes, file.read_bytes())

        async def setperms(option: str, *args: str) -> str:
            response = await self.bot.cmd_setperms(None, [*args], option)
            return str(response.description)

        await setperms("set", "DJ", "MaxSongs", "7")
        await setperms("remove", "DJ")
        self.assertNotIn("`DJ`", await setperms("list"))
        self.assertIn("[DJ]", file.read_text(encoding="utf8"))
        await setperms("save", "DJ")
        self.assertNotIn("[DJ]", file.read_text(encoding="utf8"))
        await setperms("add", "DJ")
        self.assertIn("`DJ`", await setperms("list"))
        # the default, and not the 0 of the removed group.
        self.assertEqual(permissions.groups["DJ"].max_songs, 20)
        for option, group in (("save", "unknown"), ("add", "DEFAULT")):
            with self.assertRaises(exceptions.CommandError):
                await setperms(option, group)

    async def test_set_permission_is_checked(self) -> None:
        permissions = self.bot.permissions
        group = permissions.groups["DJ"]
        with self.assertRaises(exceptions.CommandError):
            await self.bot.cmd_setperms(None, ["DJ", "MaxSearchItems", "500"], "set")
        self.assertLessEqual(group.max_search_items, 100)
        await self.bot.cmd_setperms(None, ["DJ", "MaxSearchItems", "0"], "set")
        self.assertEqual(group.search_limit, 100, "0 means no limit")
        self.addCleanup(
            permissions.perms_file.write_bytes, permissions.perms_file.read_bytes()
        )
        await self.bot.cmd_setperms(None, ["DJ", "Extractors", "__"], "set")
        group.can_use_extractor("any")
        await self.bot.cmd_setperms(None, ["DJ"], "save")
        saved = Permissions(permissions.perms_file).groups["DJ"]
        self.assertEqual(saved.extractors, set())

    async def test_group_name_with_spaces(self) -> None:
        groups = self.bot.permissions.groups

        async def run(option: str, text: str) -> str:
            response = await self.bot.cmd_setperms(None, text.split(), option)
            return str(response.description)

        self.assertIn('save "My Friends"`', await run("add", "“My Friends”"))
        shown = await run("set", '"My Friends" UserList 5 6')
        self.assertIn('save "My Friends"`', shown)
        self.assertEqual(groups["My Friends"].user_list, {5, 6})
        self.assertIn("5, 6", await run("show", '"My Friends" UserList'))
        await run("remove", '"My Friends"')
        self.assertNotIn("My Friends", groups)
        for option, text in (
            ("show", '"My Friends" UserList'),
            ("show", '"DJ UserList'),
            ("add", "My Friends"),
        ):
            with self.assertRaises(exceptions.CommandError):
                await run(option, text)

    async def test_negative_values_are_refused(self) -> None:
        with self.assertRaises(exceptions.CommandError):
            await self.bot.cmd_setperms(None, ["DJ", "MaxSongs", "-5"], "set")
        for section, option, value in (
            ("Playback", "SkipsRequired", "-3"),
            ("Playback", "DefaultVolume", "-50"),
            ("MusicBot", "StorageLimitBytes", "-1GB"),
            ("ChatResponses", "DeleteDelayShort", "-5"),
            ("ChatResponses", "DeleteDelayShort", "5 apples"),
        ):
            opt = self.bot.config.register.get_config_option(section, option)
            assert opt
            before = getattr(self.bot.config, opt.dest)
            self.assertFalse(self.bot.config.update_option(opt, value), option)
            self.assertEqual(getattr(self.bot.config, opt.dest), before)

    async def test_words_that_cannot_work_are_refused(self) -> None:
        config = self.bot.config
        for section, option, good, bad in (
            ("MusicBot", "Status", "idle", "blah"),
            ("Playback", "DefaultSearchService", "scsearch", "youtube"),
        ):
            opt = config.register.get_config_option(section, option)
            assert opt
            self.assertTrue(config.update_option(opt, good))
            self.assertFalse(config.update_option(opt, bad))
            self.assertEqual(getattr(config, opt.dest), good)

    async def test_new_group_cannot_use_admin_commands(self) -> None:
        permissions = self.bot.permissions
        self.addCleanup(
            permissions.perms_file.write_bytes, permissions.perms_file.read_bytes()
        )
        self.addCleanup(permissions.remove_group, "New")
        await self.bot.cmd_setperms(None, ["New"], "add")
        group = permissions.groups["New"]
        self.assertFalse(group.can_use_command("shutdown"))
        self.assertTrue(group.can_use_command("play"))
        await self.bot.cmd_setperms(None, ["New", "CommandBlacklist", "play"], "set")
        self.assertTrue(group.can_use_command("shutdown"))
        await self.bot.cmd_setperms(None, ["New", "CommandBlacklist"], "set")
        self.assertFalse(group.can_use_command("shutdown"))

        file = pathlib.Path("group_permissions.ini")
        self.addCleanup(file.unlink)
        for line, allowed in (("", False), ("CommandBlacklist =", True)):
            file.write_text(f"[New]\nMaxSongs = 1\n{line}\n", encoding="utf8")
            loaded = Permissions(file)
            self.assertEqual(loaded.groups["New"].can_use_command("shutdown"), allowed)
            # an emptied list is still empty after it is saved.
            loaded.groups["New"].command_blacklist = set()
            self.assertTrue(loaded.save_group("New"))
            saved = Permissions(file).groups["New"]
            self.assertTrue(saved.can_use_command("shutdown"))

        example = Permissions(ROOT / "config/example_permissions.ini")
        self.assertEqual(
            example.default_group.command_blacklist,
            PermissionsDefaults.command_blacklist,
        )
        self.assertEqual(example.default_group.max_songs, PermissionsDefaults.max_songs)
        self.assertEqual(
            example.default_group.max_song_length, PermissionsDefaults.max_song_length
        )
        for group in (example.default_group, PermissionsDefaults):
            self.assertEqual(group.max_search_items, 50, "all pages of /search")
        self.assertTrue(example.groups["MusicMaster"].can_use_command("shutdown"))

    async def test_warning_when_everyone_can_use_admin_commands(self) -> None:
        file = pathlib.Path("old_permissions.ini")
        self.addCleanup(file.unlink)
        for option, open_commands in (
            ("CommandBlacklist =", "config restart setperms shutdown"),
            ("CommandBlacklist = config setperms shutdown", "restart"),
            ("CommandWhitelist = play skip", ""),
        ):
            file.write_text(f"[Default]\n{option}\n", encoding="utf8")
            with patch("musicbot.permissions.log.warning") as warning:
                Permissions(file)
            shown = [call.args[1]["commands"] for call in warning.call_args_list]
            self.assertEqual(shown, [open_commands] if open_commands else [])

    async def test_new_files_in_another_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = pathlib.Path(tmp)
            with patch("musicbot.BASE_WRITE_PATH", tmp):
                permissions = Permissions(folder / "permissions.ini")
                aliases = Aliases(folder / "aliases.json", ["play"])
                with patch("musicbot.config.log.exception") as error:
                    Config(folder / "options.ini")
                with patch.object(self.bot.config, "auto_playlist_dir", folder):
                    AutoPlaylistManager(self.bot)
            playlist = (folder / "default.txt").read_text(encoding="utf8")
        self.assertIn("https://", playlist)
        error.assert_not_called()
        self.assertIn("DJ", permissions.groups)
        self.assertFalse(permissions.default_group.can_use_command("shutdown"))
        self.assertEqual(aliases.from_alias("p"), ("play", ""))

    async def test_aliases_are_in_the_folder_of_the_other_settings(self) -> None:
        self.assertEqual(
            self.bot.aliases.aliases_file, write_path("config/aliases.json")
        )

    async def test_save_permissions_that_are_not_in_the_file(self) -> None:
        permissions = self.bot.permissions
        file = pathlib.Path("short_permissions.ini")
        file.write_text(
            "[Default]\nMaxSongs = 1\nOldOption = x\n\n[DJ]\nMaxSongs = 2\n",
            encoding="utf8",
        )
        permissions.default_group.max_songs = 5
        permissions.default_group.max_playlist_length = 9
        with patch.object(permissions, "perms_file", file):
            self.assertTrue(permissions.save_group("Default"))
        saved = configparser.ConfigParser()
        saved.read(file, encoding="utf8")
        self.assertEqual(saved["Default"]["MaxSongs"], "5")
        self.assertEqual(saved["Default"]["MaxPlaylistLength"], "9")
        self.assertEqual(saved["Default"]["OldOption"], "x")
        self.assertNotIn("InstaSkip", saved["Default"])  # has the default value
        self.assertEqual(dict(saved["DJ"]), {"maxsongs": "2"})

    async def test_config_with_a_double_ending_is_found(self) -> None:
        """Windows can hide the '.ini' when someone renames the example file."""
        wrong_name = pathlib.Path("other/options.ini.ini")
        wrong_name.parent.mkdir()
        shutil.copy(self.bot.config.config_file, wrong_name)
        with patch.object(self.bot.config, "config_file", wrong_name.with_suffix("")):
            self.bot.config.find_config()
        self.assertTrue(wrong_name.with_suffix("").is_file())
        self.assertFalse(wrong_name.exists())

    async def test_empty_command_prefix_uses_the_default(self) -> None:
        # without a prefix, every message could be a command.
        config = self.bot.config
        option = config.register.get_config_option("ChatCommands", "CommandPrefix")
        assert option
        self.assertTrue(config.update_option(option, " "))
        self.assertEqual(config.command_prefix, "!")

    async def test_empty_numbers_use_the_default(self) -> None:
        parser = ExtendedConfigParser()
        parser.read_dict({"a": {"empty": "", "set": "3"}})
        self.assertEqual(parser.getint("a", "empty", fallback=10), 10)
        self.assertEqual(parser.getfloat("a", "empty", fallback=1.5), 1.5)
        self.assertEqual(parser.getint("a", "set", fallback=10), 3)
        self.assertEqual(parser.getfloat("a", "set", fallback=1.5), 3)

    async def test_wrong_values_use_the_default(self) -> None:
        parser = ExtendedConfigParser()
        for getter, value, default in (
            ("getdatasize", "inf", 10),
            ("getdatasize", "many", 10),
            ("getboolean", "nope", True),
            ("getpercent", "loud", 0.5),
            ("getduration", "never", 30.0),
        ):
            parser.read_dict({"a": {"b": value}})
            with patch("musicbot.config.log") as log:
                result = getattr(parser, getter)("a", "b", fallback=default)
            self.assertEqual(result, default)
            log.warning.assert_called_once()

    async def test_language_is_saved(self) -> None:
        (self.bot.config.data_path / str(self.guild.id)).mkdir(
            parents=True, exist_ok=True
        )
        file = pathlib.Path("i18n/xx/LC_MESSAGES/test.mo")
        file.parent.mkdir(parents=True, exist_ok=True)
        file.touch()
        ssd = self.bot.server_data[self.guild.id]
        with patch.object(ssd, "_guild_id", self.guild.id):
            await ssd.load_guild_options_file()
            with patch("musicbot.bot.DEFAULT_I18N_DIR", "i18n"):
                for args, code in (
                    (("set", "xx"), "xx"),
                    (("reset",), ""),
                    (("set", "XX"), "xx"),
                ):
                    await self.bot.cmd_language(ssd, *args)
                    ssd.lang_code = "not loaded"
                    await ssd.load_guild_options_file()
                    self.assertEqual(ssd.lang_code, code)

    async def test_user_agent(self) -> None:
        headers = self.bot.downloader.http_req_headers
        for setting, is_kept in (("my agent", True), ("", False)):
            headers["User-Agent"] = "my agent"
            self.bot.config.ytdlp_user_agent = setting
            self.bot.downloader.randomize_user_agent_string()
            self.assertEqual(headers["User-Agent"] == "my agent", is_kept)

    async def test_hints_use_the_prefix_of_the_server(self) -> None:
        self.bot.config.enable_options_per_guild = True
        ssd = self.bot.server_data[self.guild.id]
        for data, prefix in ((ssd, "??"), (None, self.bot.config.command_prefix)):
            ssd._command_prefix = "??"
            with self.assertRaises(exceptions.CommandError) as caught:
                await self.bot.cmd_repeat(data, self.make_player("A"), "x")
            self.assertIn(f"`{prefix}help repeat`", str(caught.exception))

    async def test_clear_server_prefix(self) -> None:
        self.bot.config.enable_options_per_guild = True
        ssd = self.bot.server_data[self.guild.id]
        default = ssd.command_prefix
        await self.bot.cmd_setprefix(ssd, "??")
        self.assertEqual(ssd.command_prefix, "??")
        await self.bot.cmd_setprefix(ssd, "clear")
        self.assertEqual(ssd.command_prefix, default)


class BlocklistTest(BotTestCase):
    async def test_blocked_songs_with_a_hash_sign(self) -> None:
        file = pathlib.Path("hash.txt")
        self.addCleanup(file.unlink)
        items = {"Lofi #1", "#shorts", "a\\#b", "plain"}
        SongBlocklist(file).append_items(items)
        with file.open("a", encoding="utf8") as f:
            f.write("word # comment\n#comment\n")
        blocklist = SongBlocklist(file)
        self.assertEqual(blocklist.items, items | {"word"})
        blocklist.remove_items(items)
        self.assertEqual(SongBlocklist(file).items, {"word"})
        self.assertIn("\n#comment\n", file.read_text(encoding="utf8"))

    async def test_file_without_a_new_line_at_the_end(self) -> None:
        file = pathlib.Path("config/test_blocklist.txt")
        file.write_text("111111", encoding="utf8")
        UserBlocklist(file).append_items(["222222"])
        self.assertEqual(UserBlocklist(file).items, {"111111", "222222"})
        UserBlocklist(file).remove_items(["222222"])
        self.assertEqual(file.read_text(encoding="utf8"), "111111\n")

    async def test_files_from_windows_editors(self) -> None:
        file = pathlib.Path("config/test_blocklist.txt")
        file.write_text("first\nsecond\n", encoding="utf-8-sig")
        blocklist = SongBlocklist(file)
        self.assertEqual(blocklist.items, {"first", "second"})
        blocklist.remove_items(["first"])
        self.assertEqual(file.read_bytes(), b"second\n")

        # other encodings are reported, and do not stop the bot.
        file.write_bytes(b"\xfcber\n")
        with patch("musicbot.config.log") as log:
            blocklist = SongBlocklist(file)
        self.assertIn("UTF-8", log.error.call_args.args[0])
        blocklist.append_items(["third"])
        self.assertTrue(blocklist.is_blocked("third"))

    async def test_song_command_reports_the_result(self) -> None:
        blocklist = SongBlocklist(pathlib.Path("config/test_songs.txt"))
        self.bot.config.song_blocklist = blocklist

        async def run(option: str, subject: str) -> str:
            response = await self.bot.cmd_blocksong(
                None, self.guild, None, option, [], subject
            )
            return str(response.description)

        self.assertIn("Added", await run("ADD", "press"))
        with self.assertRaises(exceptions.CommandError):
            await run("remove", "espresso")
        self.assertEqual(blocklist.items, {"press"})
        self.assertIn("Removed", await run("remove", "press"))
        self.assertEqual(blocklist.items, set())

        blocklist._blocklist_file.unlink()
        with self.assertRaises(exceptions.CommandError):
            await run("add", "other")

    async def test_user_command_reports_a_failed_save(self) -> None:
        blocklist = UserBlocklist(pathlib.Path("config/test_users.txt"))
        self.bot.config.user_blocklist = blocklist
        blocklist.append_items(["111"])
        blocklist._blocklist_file.unlink()
        for option, name in (("add", "222"), ("remove", "111")):
            user = MagicMock(spec=discord.Member, id=int(name))
            with self.assertRaisesRegex(exceptions.CommandError, "couldn't change"):
                await self.bot.cmd_blockuser(None, [user], option, [])
        self.assertEqual(blocklist.items, {"111"})


class CleanTest(BotTestCase):
    async def test_only_commands_are_deleted(self) -> None:
        bot: Any = self.bot
        bot.config.usealias = True
        bot.aliases.make_alias("pp", "play")
        channel = MagicMock(spec=discord.TextChannel, purge=AsyncMock(return_value=[]))
        await bot.cmd_clean(None, None, channel, self.guild, self.owner)
        check = channel.purge.await_args.kwargs["check"]
        for text, deleted in (
            ("!play song", True),
            ("!PLAY\nsong", True),
            ("! play song", True),
            ("!pp song", True),
            ("!rank", False),
            ("!!! IMPORTANT", False),
            ("! that was great", False),
            ("!", False),
            ("play song", False),
        ):
            message = MagicMock(content=text, author=self.user)
            self.assertEqual(bool(check(message)), deleted, text)


class GuildTest(BotTestCase):
    async def test_tells_owner_about_leaving(self) -> None:
        bot: Any = self.bot
        bot.config.leavenonowners = True
        bot.config.data_path.mkdir(exist_ok=True)
        self.guild.id = 11  # other tests make the folder of the usual one.
        bot._get_owner_member = MagicMock(return_value=self.owner)
        bot.tree.sync = AsyncMock()
        self.guild.get_member.return_value = None
        # the member list may be incomplete, and Discord may not answer.
        reply = MagicMock(status=500)
        for answer in (self.owner, discord.HTTPException(reply, "x")):
            self.guild.fetch_member = AsyncMock(side_effect=[answer])
            await bot.on_guild_join(self.guild)
        self.guild.leave.assert_not_awaited()
        bot.config.data_path.joinpath(str(self.guild.id)).rmdir()

        error = discord.NotFound(reply, "Unknown Member")
        self.guild.fetch_member = AsyncMock(side_effect=error)
        await bot.on_guild_join(self.guild)
        self.guild.leave.assert_awaited_once()
        text = bot.safe_send_message.await_args.args[1].description
        self.assertIn(self.guild.name, text)
        self.assertFalse(bot.config.data_path.joinpath(str(self.guild.id)).exists())


class LoginTest(unittest.IsolatedAsyncioTestCase):
    async def test_certifi_is_used_for_the_login(self) -> None:
        for use_certifi in (False, True):
            bot = MusicBot(use_certifi=use_certifi)
            context = ssl.create_default_context()
            with (
                patch("ssl.create_default_context", return_value=context),
                patch("discord.Client.login", AsyncMock()) as login,
            ):
                await bot.login("x.y.z")
            login.assert_awaited_once_with("x.y.z")
            connector: Any = bot.http.connector
            self.assertEqual(getattr(connector, "_ssl", None) is context, use_certifi)
            if use_certifi:
                await connector.close()


class NowPlayingTest(BotTestCase):
    async def test_message(self) -> None:
        player = self.make_player("A")  # it played 5 of 100 seconds.
        auto = make_entry("B")
        for entry, progress, added_by in (
            (player.current_entry, True, "user2"),
            (auto, False, "the autoplaylist"),
        ):
            message = self.bot.make_np_message(None, player, entry, progress)
            fields = {str(field.name): str(field.value) for field in message.fields}
            self.assertEqual(message.title, entry.title)
            self.assertEqual(fields["Added by:"], f"**{added_by}**")
            # the progress shows the length too.
            self.assertEqual(fields.get("Length:"), None if progress else "`01:40`")
            self.assertEqual(fields["URL:"], entry.url)
            self.assertEqual("Progress:" in fields, progress)
            if progress:
                bar = "■" * 2 + "□" * 28
                self.assertEqual(fields["Progress:"], f"`00:05 / 01:40`\n{bar}")
        # the length of a stream or a file is not always known.
        auto.info["duration"] = None
        for field in self.bot.make_np_message(None, player, auto).fields:
            self.assertNotEqual(field.name, "Length:")

    async def test_message_in_a_dm(self) -> None:
        player = self.make_player("A")
        entry: Any = player.current_entry
        player.voice_client.channel.name = "Lounge"
        self.bot.config.dm_nowplaying = True
        send: Any = self.bot.safe_send_message
        for mentions, length, text in (
            (
                False,
                100,
                "Now playing in **Lounge**: **A** `01:40` added by **user2**.",
            ),
            (True, None, "@2, your song **A** is now playing in **Lounge**."),
        ):
            self.bot.config.now_playing_mentions = mentions
            entry.info["duration"] = length
            entry.author.mention = "@2"
            await self.bot.on_player_play(player, entry)
            self.assertEqual(send.await_args.args[1].description, text)

    async def test_long_title_is_cut(self) -> None:
        player = self.make_player("A" * 300)
        message = self.bot.make_np_message(None, player, player.current_entry)
        self.assertEqual(message.title, "A" * 256)
        message = await self.bot.cmd_songprogress(None, player)
        self.assertEqual(message.title, "A" * 256)
        self.assertTrue(message.description.startswith("`00:05 / 01:40`\n■■□"))


class SearchTest(BotTestCase):
    async def search(
        self, results: int, answer: Any = None, words: str = "20 song"
    ) -> Any:
        songs = [make_info(f"{i:02}" + "A" * 98).data for i in range(results)]
        info = make_info("list", _type="playlist", entries=songs)
        self.bot.downloader.extract_info = AsyncMock(  # type: ignore[method-assign]
            return_value=info
        )
        self.bot.wait_for = AsyncMock(  # type: ignore[method-assign]
            side_effect=[answer or asyncio.TimeoutError()]
        )
        self.bot.safe_delete_message = AsyncMock()  # type: ignore[method-assign]
        permissions = self.bot.permissions.for_user(self.owner)
        permissions.max_search_items = 20
        channel = AsyncMock(spec=discord.TextChannel)
        channel.typing = FakeTyping
        return await self.bot.cmd_search(
            None,
            MagicMock(),
            self.make_player(),
            channel,
            self.guild,
            self.owner,
            permissions,
            words.split(),
        )

    async def test_list_fits_into_a_message(self) -> None:
        self.bot.config.searchlist = True
        for results in (1, 10, 20):
            await self.search(results)
            message = self.bot.safe_send_message.await_args.args[1]
            self.assertIn(f"`{results}.` **{results - 1:02}AAA", message.description)
            self.assertLess(len(message.to_markdown()), DISCORD_MSG_CHAR_LIMIT)
            self.assertEqual(message.fields, [])

    async def test_zero_cancels_the_list(self) -> None:
        bot: Any = self.bot
        bot.config.searchlist = True
        bot.cmd_play = AsyncMock()
        for text in ("0", "00"):
            answer = MagicMock(spec=discord.Message, content=text)
            self.assertIsNone(await self.search(3, answer))
        bot.cmd_play.assert_not_called()
        await self.search(3, MagicMock(spec=discord.Message, content="02"))
        self.assertIn("01AAA", bot.cmd_play.call_args.args[-1])

    async def test_service_in_capital_letters(self) -> None:
        self.bot.config.searchlist = True
        for words, query in (
            ("yt 2 My Song", "ytsearch2:My Song"),
            ("YT 2 My Song", "ytsearch2:My Song"),
            ("SoundCloud 2 My Song", "scsearch2:My Song"),
        ):
            await self.search(2, words=words)
            search: Any = self.bot.downloader.extract_info
            self.assertEqual(search.await_args.args[0], query)

    async def test_no_results(self) -> None:
        for self.bot.config.searchlist in (True, False):
            with self.assertRaisesRegex(exceptions.CommandError, "No results found"):
                await self.search(0)


class LanguageTest(BotTestCase):
    def languages(self, system: str, *args: str) -> Any:
        """The languages for the log and for Discord, the best one first."""
        env = {"LANGUAGE": "", "LC_ALL": "", "LC_MESSAGES": "", "LANG": system}
        with patch.dict(os.environ, env), patch("sys.argv", ["run.py", *args]):
            i18n = I18n(auto_install=False)
        return i18n.log_langs, i18n.msg_langs

    async def test_english_can_be_chosen(self) -> None:
        for args, log, msg in (
            ((), "sv_SE", "sv_SE"),
            (("--lang", "en_US"), "en_US", "en_US"),
            (("--log_lang", "en_US"), "en_US", "sv_SE"),
            (("--msg_lang", "en_US"), "sv_SE", "en_US"),
        ):
            log_langs, msg_langs = self.languages("sv_SE", *args)
            self.assertEqual((log_langs[0], msg_langs[0]), (log, msg))

    async def test_neutral_system_language(self) -> None:
        for system in ("C", "C.UTF-8"):
            self.assertEqual(self.languages(system), (["en_US"], ["en_US"]))

    async def test_windows_language_that_python_does_not_know(self) -> None:
        for code, langs in ((0x41D, ["sv_SE", "en_US"]), (0x1000, ["en_US"])):
            windll = MagicMock()
            windll.kernel32.GetUserDefaultUILanguage.return_value = code
            with patch("musicbot.i18n.os", MagicMock(wraps=os)) as system:
                system.name = "nt"
                with patch("ctypes.windll", windll, create=True):
                    self.assertEqual(I18n(auto_install=False).log_langs, langs)

    async def test_start_from_another_folder(self) -> None:
        with (
            patch("musicbot.i18n.subprocess") as subprocess_,
            patch.object(I18n, "_i18n_compiled", False),
        ):
            i18n = I18n(auto_install=False)
        lang_tool = subprocess_.check_call.call_args.args[0][1]
        self.assertEqual(pathlib.Path(lang_tool), ROOT / "i18n/lang.py")
        self.assertEqual(i18n._locale_dir, ROOT / "i18n")

        with patch("subprocess.check_output", return_value=b"") as git:
            runpy.run_path(str(ROOT / "musicbot/constants.py"))
        self.assertEqual({c.kwargs.get("cwd") for c in git.mock_calls}, {ROOT})

    async def test_test_language_is_not_offered(self) -> None:
        files = [
            pathlib.Path("i18n", name, "LC_MESSAGES", "musicbot_messages.mo")
            for name in ("xx", "sv_SE", "en_US")
        ]
        with patch("pathlib.Path.glob", return_value=files):
            answer: Any = await self.bot.cmd_language(
                self.bot.server_data[self.guild.id]
            )
        self.assertIn("```\nen_US, sv_SE```", answer.description)

    async def test_answers_name_the_language_in_use(self) -> None:
        ssd = self.bot.server_data[self.guild.id]
        header = "Content-Type: text/plain\nLanguage: sv_SE\n"
        for text, expected in ((header, "`sv_SE`"), ("", "`en_US`")):
            with patch.dict("builtins.__dict__", _D=lambda m, _, t=text: m or t):
                for command in ("show", "reset"):
                    answer: Any = await self.bot.cmd_language(ssd, command)
                    self.assertIn(expected, answer.description)


class StartTest(BotTestCase):
    async def test_missing_intents_are_explained(self) -> None:
        bot: Any = self.bot
        bot._setup_windows_signal_handler = MagicMock()
        bot.start = AsyncMock(side_effect=discord.PrivilegedIntentsRequired(None))
        with self.assertRaisesRegex(exceptions.HelpfulError, "Message Content Intent"):
            await bot.run_musicbot()


class StatusTest(BotTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        del self.bot.update_now_playing_status  # use the real one.
        self.bot.change_presence = AsyncMock()  # type: ignore[method-assign]
        self.shown: Any = self.bot.change_presence

    async def test_songs_do_not_wait_for_the_status(self) -> None:
        wait = asyncio.Event()
        real_sleep = asyncio.sleep

        async def sleep(_seconds: float) -> None:
            await wait.wait()

        with patch("asyncio.sleep", sleep):
            player = self.make_player()
            # the status is not changed again before the wait is over.
            for title in "ABC":
                self.start_playing(player, make_entry(title, self.user))
                event = self.bot.on_player_play(player, player.current_entry)
                await asyncio.wait_for(event, timeout=1)
                await real_sleep(0.01)
            self.assertEqual(self.bot.safe_send_message.await_count, 3)
            self.shown.assert_awaited_once()
            wait.set()
            await real_sleep(0.01)
        names = [c.kwargs["activity"].name for c in self.shown.await_args_list]
        self.assertEqual(names, ["A", "C"])

    async def test_text(self) -> None:
        config = self.bot.config
        config.status_message = (
            "{n_playing}/{n_paused}/{n_connected}: {p0_title} {p0_length}"
        )
        for with_paused in (False, True):
            config.status_include_paused = with_paused
            for show_song in (False, True):
                config.activity_status = show_song
                player = self.make_player("A")
                text = "A" if show_song else "1/0/1: A 01:40"
                self.assertEqual(self.bot._get_status_text(), text)
                player.state = MusicPlayerState.PAUSED
                paused = "A" if show_song else "0/1/1: A 01:40"
                text = paused if with_paused else "0/1/1:  "
                self.assertEqual(self.bot._get_status_text(), text)
                self.start_playing(player, make_entry("x" * 200))
                self.assertEqual(len(self.bot._get_status_text()), 128)

    async def test_text_with_more_servers(self) -> None:
        config, players = self.bot.config, self.bot.players
        config.status_message = "{n_playing}/{n_paused}/{n_connected}"
        for number in range(4):
            players[number] = self.make_player("A" if number < 2 else "")
        players.pop(self.guild.id)
        for number in (2, 3):
            players[number].state = MusicPlayerState.STOPPED
        for state, with_paused, text in (
            (MusicPlayerState.PLAYING, False, "Jamming in 2 servers"),
            (MusicPlayerState.PAUSED, True, "Jamming in 2 servers"),
            (MusicPlayerState.PAUSED, False, "0/2/4"),
            (MusicPlayerState.STOPPED, True, "0/0/4"),
        ):
            for number in (0, 1):
                players[number].state = state
            config.status_include_paused = with_paused
            self.assertEqual(self.bot._get_status_text(), text)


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


class ReadyTest(BotTestCase):
    async def test_missing_bound_channel_keeps_the_limit(self) -> None:
        bot: Any = self.bot
        bot._connection.user = MagicMock(spec=discord.ClientUser)
        bot._on_ready_sanity_checks = bot.generate_invite_link = AsyncMock()
        bot.config.show_config_at_start = False
        bot.config.unbound_servers = False
        bot.config.bound_channels = {5}  # deleted, or its server has an outage.
        with patch("builtins.print"):
            await bot._on_ready_once()
        self.assertTrue(bot.can_listen_in(self.guild, 5))
        self.assertFalse(bot.can_listen_in(self.guild, 6))

    async def test_each_session_gets_the_status(self) -> None:
        bot: Any = self.bot
        del bot.update_now_playing_status  # use the real one.
        bot.config.status_message = "Type !play"
        bot.change_presence = AsyncMock()
        bot._auto_join_channels = AsyncMock()
        sleep = asyncio.sleep
        with patch("asyncio.sleep", AsyncMock()):
            for session in (1, 2):
                await bot._on_ready_always()
                for _ in range(5):
                    await sleep(0)
                self.assertEqual(bot.change_presence.await_count, session)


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
            guild.voice_channels = [MagicMock(spec=discord.VoiceChannel, id=n)]
            guild.voice_channels[0].guild = guild
            guild.stage_channels = []
            guilds.append(guild)
        player = MagicMock()
        bot.get_player = AsyncMock(side_effect=[e or player for e in errors])
        bot.config.auto_playlist = bot.config.auto_summon = False
        bot.config.autojoin_channels = {0, 1, 2}
        with patch.object(MusicBot, "guilds", guilds):
            await bot._auto_join_channels()
        self.assertEqual(bot.get_player.await_count, len(errors))

    async def test_server_that_becomes_available_later(self) -> None:
        bot: Any = self.bot
        bot._connection.user = MagicMock(spec=discord.ClientUser)
        bot._on_ready_sanity_checks = AsyncMock()
        bot.tree = MagicMock(sync=AsyncMock())
        bot.get_player = AsyncMock()
        bot.config.show_config_at_start = bot.config.auto_summon = False
        bot.config.autojoin_channels = {50}
        channel = MagicMock(spec=discord.VoiceChannel, id=50, guild=self.guild)
        self.guild.stage_channels = []
        self.guild.voice_client = self.guild.me.voice = None
        self.guild.unavailable = True
        with patch.object(MusicBot, "guilds", [self.guild]), patch("builtins.print"):
            await bot.on_ready()
            await asyncio.sleep(0.01)
            self.assertEqual(bot.config.autojoin_channels, {50})
            bot.get_player.assert_not_awaited()

            self.guild.unavailable = False
            self.guild.voice_channels = [channel]
            await bot.on_guild_available(self.guild)
        bot.get_player.assert_awaited_once()
        self.assertIs(bot.get_player.await_args.args[0], channel)

    async def test_joins_again_after_the_connection_was_lost(self) -> None:
        bot: Any = self.bot
        bot.config.persistent_queue = bot.config.auto_summon = False
        self.guild.unavailable = False
        self.guild.me.voice = None
        self.guild.stage_channels = []
        old = self.make_player("A", "B")
        bot.players[self.guild.id] = old
        old.voice_client.disconnect = AsyncMock()
        channel = MagicMock(spec=discord.VoiceChannel, id=50, guild=self.guild)
        self.guild.get_channel = {50: channel}.get
        voice = MagicMock(
            spec=discord.VoiceClient, guild=self.guild, channel=MagicMock()
        )
        bot.get_voice_client = AsyncMock(return_value=voice)
        with (
            patch.object(MusicBot, "guilds", [self.guild]),
            patch.object(MusicPlayer, "play") as play,
        ):
            self.guild.voice_client = old.voice_client
            await bot._auto_join_channels(from_resume=True)
            self.assertIs(bot.players[self.guild.id], old)

            self.guild.voice_client = None
            await bot._auto_join_channels(from_resume=True)
        bot.get_voice_client.assert_awaited_once_with(channel)
        player = bot.players[self.guild.id]
        self.assertIs(player.voice_client, voice)
        self.assertEqual([e.title for e in player.playlist.entries], ["A", "B"])
        play.assert_called_once()


class SpotifyTest(unittest.IsolatedAsyncioTestCase):
    async def test_links(self) -> None:
        for link, uri in (
            ("track/abc", "spotify:track:abc"),
            ("track/abc?si=1#x", "spotify:track:abc"),
            ("track/abc/", "spotify:track:abc"),
            ("intl-de/album/abc/?si=1", "spotify:album:abc"),
        ):
            link = f"https://open.spotify.com/{link}"
            self.assertEqual(Spotify.url_to_uri(link), uri)
            self.assertTrue(Spotify.is_url_supported(link))
        for link in ("track/", "track", "artist/abc", ""):
            link = f"https://open.spotify.com/{link}"
            self.assertFalse(Spotify.is_url_supported(link), link)

    async def test_no_answer_is_explained(self) -> None:
        session = MagicMock()
        session.get.side_effect = session.post.side_effect = asyncio.TimeoutError()
        spotify = Spotify("id", "secret", session)
        for request in (spotify._make_get("x"), spotify._make_post("x", {})):
            with self.assertRaises(exceptions.SpotifyError) as caught:
                await request
            self.assertEqual(caught.exception.fmt_args["raw_error"], "TimeoutError")

    async def test_special_character_in_the_keys(self) -> None:
        session = MagicMock()
        session.post.side_effect = aiohttp.ClientError("400")
        # text from a web page can have an invisible character in it.
        for keys in (("id\u200b", "secret"), ("id", "s\u00e9cret")):
            with self.assertRaises(exceptions.SpotifyError):
                await Spotify(*keys, session)._get_token()

    async def test_old_and_new_playlist_format(self) -> None:
        url = "https://open.spotify.com/playlist/p"
        spotify: Any = Spotify("id", "secret", MagicMock())
        track = {"type": "track", "name": "A", "uri": "spotify:track:a"}
        for songs, song in (("tracks", "track"), ("items", "item")):
            pages = [
                {
                    "type": "playlist",
                    "name": "list",
                    "uri": "spotify:playlist:p",
                    songs: {
                        "total": 2,
                        "next": Spotify.API_BASE + "page2",
                        "items": [{song: track}],
                    },
                },
                {"items": [{song: track}], "next": None},
            ]
            spotify.make_api_req = AsyncMock(side_effect=pages)
            data = await spotify.get_spotify_ytdl_data(url, process=True)
            self.assertEqual(len(data["entries"]), 2, songs)

        spotify.make_api_req = AsyncMock(return_value={"type": "playlist"})
        with self.assertRaises(exceptions.SpotifyError):
            await spotify.get_spotify_ytdl_data(url, process=True)

    def test_playlist_with_a_removed_song(self) -> None:
        track = {"type": "track", "name": "A"}
        items = [{"track": None}, {"track": track}]
        data = {"type": "playlist", "tracks": {"items": items}}
        self.assertEqual(SpotifyPlaylist(data).tracks_loaded, 1)

    async def test_nothing_to_play(self) -> None:
        # the auto playlist goes on with its next song after this error.
        spotify: Any = Spotify("id", "secret", MagicMock())
        for kind, items in (
            ("album", []),
            ("playlist", []),
            ("playlist", [{"track": None}, {"track": {"type": "episode"}}]),
        ):
            data = {"type": kind, "tracks": {"items": items, "total": len(items)}}
            spotify.make_api_req = AsyncMock(return_value=data)
            with self.assertRaises(exceptions.SpotifyError):
                await spotify.get_spotify_ytdl_data(
                    f"https://open.spotify.com/{kind}/x", process=True
                )


class LocalNetworkTest(BotTestCase):
    """The hosts `home` and `localhost` are in the network of the bot."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.opened: List[str] = []
        self.bot.downloader._filtered_extract_info = AsyncMock(  # type: ignore
            side_effect=lambda url, **_: self.opened.append(url) or {"url": url}
        )

        async def answer(request: web.Request) -> web.Response:
            headers = {"/bad": "http://home/admin", "/good": "/song"}
            to = headers.get(request.path)
            return web.Response(
                status=302 if to else 200, headers={"Location": to or ""}
            )

        app = web.Application()
        app.router.add_route("*", "/{path:.*}", answer)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        # 127.0.0.1 plays the internet here.
        self.server = f"http://127.0.0.1:{self.runner.addresses[0][1]}"
        self.bot.session = aiohttp.ClientSession()

        async def getaddrinfo(host: str, *_: Any, **__: Any) -> Any:
            local = {"home": "192.168.1.1", "localhost": "::ffff:127.0.0.1"}
            return [(0, 0, 0, "", (local.get(host, "8.8.8.8"), 0))]

        self.bot.loop.getaddrinfo = getaddrinfo  # type: ignore

    async def asyncTearDown(self) -> None:
        await self.bot.session.close()
        await self.runner.cleanup()

    async def test_links(self) -> None:
        for link, is_allowed in (
            ("http://home/admin", False),
            ("http://localhost/", False),
            (f"{self.server}/song", True),
            (f"{self.server}/good", True),
            (f"{self.server}/bad", False),
        ):
            with self.subTest(link=link):
                self.opened.clear()
                try:
                    await self.bot.downloader.extract_info(link, download=False)
                except exceptions.PermissionsError:
                    self.assertFalse(is_allowed)
                else:
                    self.assertTrue(is_allowed)
                self.assertEqual(bool(self.opened), link.startswith(self.server))

        self.bot.config.allow_local_links = True
        self.bot.downloader.get_url_headers = AsyncMock()  # type: ignore
        await self.bot.downloader.extract_info("http://home/admin", download=False)

    async def test_yt_dlp_is_stopped_at_the_home_network(self) -> None:
        """A server can answer our check in one way and yt-dlp in another."""
        hits: List[str] = []
        home = ""

        async def answer(request: web.Request) -> web.Response:
            hits.append(f"{request.method} {request.path}")
            if request.method == "GET" and request.path == "/trick":
                raise web.HTTPFound(home)
            return web.Response(text="secret", content_type="text/html")

        app = web.Application()
        app.router.add_route("*", "/{path:.*}", answer)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        for address in ("127.0.0.1", "::1"):
            await web.TCPSite(runner, address, 0).start()
        ports = [address[1] for address in runner.addresses]
        home = f"http://[::1]:{ports[1]}/admin"

        downloader = Downloader(self.bot)
        for allowed in (False, True):
            self.bot.config.allow_local_links = allowed
            hits.clear()
            error = ""
            # 127.0.0.1 plays the internet, and ::1 is at home.
            with patch("musicbot.downloader.is_local_address", lambda ip: ip == "::1"):
                try:
                    await downloader.extract_info(
                        f"http://127.0.0.1:{ports[0]}/trick", download=False
                    )
                except exceptions.ExtractionError as e:
                    error = str(e)
            self.assertIn("GET /trick", hits)
            self.assertEqual("GET /admin" in hits, allowed)
            self.assertEqual("home network" in error, not allowed)

    async def test_stream_needs_a_link(self) -> None:
        with self.assertRaises(exceptions.CommandError):
            await self.bot.cmd_stream(
                None,
                self.make_player(),
                MagicMock(),
                self.user,
                self.bot.permissions.for_user(self.user),
                None,
                "home/admin",
            )
        self.assertEqual(self.opened, [])


class CacheCommandTest(BotTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.bot.config.save_videos = True
        folder = self.bot.filecache.cache_path
        folder.mkdir(exist_ok=True)
        self.addCleanup(shutil.rmtree, folder)
        for number in range(3):
            (folder / f"{number}.opus").write_bytes(bytes(1000))

    async def test_info(self) -> None:
        for option in ("info", "update"):
            response = await self.bot.cmd_cache(None, option)
            self.assertIn("**2.930 KiB**\nFiles: **3**", response.description)

    async def test_clear(self) -> None:
        config = self.bot.config
        config.storage_limit_days = 0
        for limit, expected in ((5000, "**0** of **3**"), (1500, "**1** of **3**")):
            config.storage_limit_bytes = limit
            response = await self.bot.cmd_cache(None, "clear")
            self.assertIn(expected, response.description)
        config.storage_limit_bytes = 0
        with self.assertRaisesRegex(exceptions.CommandError, "no storage limit"):
            await self.bot.cmd_cache(None, "clear")

    async def test_files_in_use_are_kept(self) -> None:
        self.bot.config.storage_limit_days = 0
        self.bot.config.storage_limit_bytes = 500
        cache = self.bot.filecache
        for number, file in enumerate(cache.get_files()):
            os.utime(file, (1000 + number, 1000))
        player = self.make_player("A", "B")
        assert player.current_entry is not None
        player.current_entry.filename = str(cache.cache_path / "0.opus")
        player.playlist.entries[0].filename = str(cache.cache_path / "1.opus")

        async with player._play_lock:  # a song is about to start.
            cache.delete_old_audiocache()
        self.assertEqual(len(cache.get_files()), 3)
        cache.delete_old_audiocache()
        names = {file.name for file in cache.get_files()}
        self.assertLessEqual({"0.opus", "1.opus"}, names)
        player.playlist.clear()
        player._current_entry = None
        cache.delete_old_audiocache()
        self.assertEqual(len(cache.get_files()), 1)


class CacheLimitTest(BotTestCase):
    async def test_limits_after_each_song(self) -> None:
        config, cache = self.bot.config, self.bot.filecache
        config.save_videos = True
        cache.cache_path.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, cache.cache_path)
        self.assertEqual(format_size_from_bytes(2 * 1024**5), "2048.000 TiB")
        old, new = [cache.cache_path / f"{name}.webm" for name in ("old", "new")]
        for size_limit, days, left in (
            (0, 0, [new, old]),
            (100, 0, [new, old]),
            (100, 1, [new]),
            (0, 1, [new]),
            (5, 0, [new]),
        ):
            with self.subTest(size_limit=size_limit, days=days):
                config.storage_limit_bytes = size_limit
                config.storage_limit_days = days
                cache.size_bytes = 9
                for file in (old, new):
                    file.write_bytes(b"x" * 9)
                os.utime(old, (time.time() - 9 * 86400,) * 2)
                entry: Any = MagicMock(url="x", downloaded_bytes=9)
                cache.handle_new_cache_entry(entry)
                self.assertEqual(sorted(cache.cache_path.iterdir()), left)


class CacheFolderTest(unittest.IsolatedAsyncioTestCase):
    async def test_other_files_are_not_deleted(self) -> None:
        options = pathlib.Path("config/options.ini")
        old_text = options.read_text(encoding="utf8")
        self.addCleanup(options.write_text, old_text, encoding="utf8")
        with tempfile.TemporaryDirectory() as tmp:
            folder = pathlib.Path(tmp).resolve() / "My Music"
            folder.mkdir()
            (folder / "photo.jpg").write_bytes(bytes(1000))
            for name in ("", "audio_cache"):  # the second is what the bot saves.
                text = re.sub(
                    "AudioCachePath =.*",
                    lambda _, path=folder / name: f"AudioCachePath = {path}",
                    old_text,
                )
                options.write_text(text, encoding="utf8")
                bot = MusicBot()
                cache = bot.filecache
                self.assertEqual(cache.cache_path, folder / "audio_cache")
                self.assertEqual(bot.downloader.download_folder, cache.cache_path)
                (cache.cache_path / "song.opus").write_bytes(bytes(1000))
                bot.config.storage_limit_bytes = 1
                for bot.config.save_videos in (True, False):
                    cache.delete_old_audiocache(remove_dir=True)
                self.assertFalse(cache.cache_path.exists())
                self.assertEqual([f.name for f in folder.iterdir()], ["photo.jpg"])


class OldCacheTest(BotTestCase):
    async def test_songs_of_an_older_version_are_reported(self) -> None:
        config = self.bot.config
        folder = pathlib.Path("old_cache").absolute()
        folder.mkdir()
        self.addCleanup(shutil.rmtree, folder)
        config.audio_cache_path = folder / "audio_cache"
        (folder / "my-own-photo.jpg").touch()
        with patch("musicbot.config.log.warning") as warning:
            config.run_checks()
            warning.assert_not_called()

            for qhash in ("", "f678e410"):
                song = dict(make_info("My song").data, ext="webm", qhash=qhash)
                name = self.bot.downloader.ytdl.prepare_filename(song)
                (folder / pathlib.Path(name).name).touch()
            config.run_checks()
        warning.assert_called_once()
        self.assertEqual(warning.call_args.args[1]["count"], 2)
        self.assertEqual(len(list(folder.glob("*.*"))), 3, "nothing is deleted")


class CacheMapTest(BotTestCase):
    async def test_broken_file(self) -> None:
        cache, config = self.bot.filecache, self.bot.config
        config.storage_retain_autoplay = config.auto_playlist = True
        config.save_videos = True
        cache.cachemap_file.parent.mkdir(parents=True, exist_ok=True)
        self.addCleanup(cache.cachemap_file.unlink)
        for data in (b"{", b'{"\xff": "x"}'):
            cache.cachemap_file.write_bytes(data)
            cache.auto_playlist_cachemap = {"old": "x"}
            cache.load_autoplay_cachemap()
            self.assertEqual(cache.auto_playlist_cachemap, {})


class DownloaderTest(BotTestCase):
    async def test_unknown_link_can_be_a_stream(self) -> None:
        link = "https://radio.example/live"
        downloader = self.bot.downloader
        cause = UnsupportedError(link)
        error = DownloadError("unsupported", (type(cause), cause, None))
        with (
            patch.object(downloader.unsafe_ytdl, "extract_info", side_effect=error),
            patch.object(downloader, "_check_host", AsyncMock()),
            patch.object(downloader, "get_url_headers", AsyncMock(return_value={})),
        ):
            info = await downloader.extract_info(link, download=False, as_stream=True)
        self.assertEqual((info.url, info.title), (link, link))

    async def test_password_file_is_optional(self) -> None:
        """Without the file, yt-dlp logged a warning for each song."""
        with (
            tempfile.TemporaryDirectory() as home,
            patch.dict(os.environ, {"HOME": home}),
        ):
            for login in ((None, None), ("me", "secret")):
                if login[0]:
                    text = "machine youtube login me password secret"
                    write_file(pathlib.Path(home, ".netrc"), text)
                ytdl = type(self.bot.downloader)(self.bot).unsafe_ytdl
                extractor = ytdl.get_info_extractor("Youtube")
                with patch.object(ytdl, "report_warning") as warning:
                    self.assertEqual(extractor._get_login_info(), login)
                warning.assert_not_called()

    async def test_deno_is_found_in_its_install_folder(self) -> None:
        """A bot started by cron or a service does not have that folder in PATH."""
        with tempfile.TemporaryDirectory() as home:
            deno = pathlib.Path(home, ".deno", "bin", "deno")
            deno.parent.mkdir(parents=True)
            for is_installed in (False, True):
                if is_installed:
                    deno.touch(mode=0o755)
                with patch.dict(os.environ, {"HOME": home, "PATH": "/usr/bin"}):
                    downloader = type(self.bot.downloader)(self.bot)
                runtimes = downloader.unsafe_ytdl.params["js_runtimes"]
                path = str(deno) if is_installed else None
                self.assertEqual(runtimes["deno"].get("path"), path)

    async def test_interrupted_download_is_tried_again(self) -> None:
        song = bytes(50000)
        failures = [False, True, True]  # the first request only reads the info.

        async def serve(request: web.Request) -> web.StreamResponse:
            headers = {"Content-Type": "audio/mpeg", "Content-Length": str(len(song))}
            response = web.StreamResponse(headers=headers)
            await response.prepare(request)
            if request.method == "GET":
                if failures and failures.pop(0):
                    await response.write(song[:20000])
                    request.transport.close()  # type: ignore[union-attr]
                else:
                    await response.write(song)
            return response

        app = web.Application()
        app.router.add_get("/song.mp3", serve)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]

        self.bot.config.allow_local_links = True
        console = io.StringIO()
        with patch("sys.stdout", console):
            downloader = Downloader(self.bot)
        folder = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(folder.cleanup)
        template = os.path.join(folder.name, "%(id)s.%(ext)s")
        downloader.unsafe_ytdl.params["outtmpl"]["default"] = template
        async with aiohttp.ClientSession() as self.bot.session:
            with patch("yt_dlp.utils._utils.time.sleep") as sleep:
                await downloader.extract_info(f"http://127.0.0.1:{port}/song.mp3")
        self.assertEqual([call.args for call in sleep.call_args_list], [(1,), (2,)])
        self.assertEqual(pathlib.Path(folder.name, "song.mp3").stat().st_size, 50000)
        self.assertEqual(console.getvalue(), "")

    async def test_download_uses_the_last_lookup(self) -> None:
        """Only links that are old or do not work need a second lookup."""
        broken: List[bool] = []

        async def serve(_request: web.Request) -> web.Response:
            if broken and broken.pop():
                return web.Response(status=403)
            return web.Response(body=b"song", content_type="audio/mpeg")

        app = web.Application()
        app.router.add_get("/song.mp3", serve)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        link = f"http://127.0.0.1:{runner.addresses[0][1]}/song.mp3"

        self.bot.config.allow_local_links = True
        downloader = self.bot.downloader
        playlist = self.make_player().playlist
        async with aiohttp.ClientSession() as self.bot.session:
            for age, is_broken, lookups in (
                (0, False, 0),
                (9999, False, 1),
                (0, True, 1),
            ):
                with self.subTest(age=age, is_broken=is_broken):
                    info = await downloader.extract_info(link, download=False)
                    info["epoch"] -= age
                    broken[:] = [is_broken]
                    song = URLPlaylistEntry(playlist, info)
                    extract_info = downloader.extract_info
                    with patch.object(
                        downloader, "extract_info", side_effect=extract_info
                    ) as lookup:
                        await song.get_ready_future()
                    self.assertEqual(lookup.call_count, lookups)
                    file = pathlib.Path(song.filename)
                    self.assertEqual(file.read_bytes(), b"song")
                    file.unlink()

    async def test_cookies_change_without_a_restart(self) -> None:
        self.bot.config.data_path.mkdir(exist_ok=True)
        downloader = self.bot.downloader

        def used() -> List[str]:
            jars = (downloader.safe_ytdl.cookiejar, downloader.unsafe_ytdl.cookiejar)
            return [cookie.value for jar in jars for cookie in jar]

        async def save(path: pathlib.Path) -> None:
            text = "# Netscape HTTP Cookie File\n"
            text += f".example.com\tTRUE\t/\tTRUE\t4000000000\tSID\t{value}\n"
            path.write_text(text, encoding="utf8")

        message = MagicMock(author=self.owner)
        message.attachments = [MagicMock(save=save)]
        self.assertEqual(used(), [])
        for value in ("first", "second"):
            await self.bot.cmd_setcookies(None, message)
            self.assertEqual(used(), [value, value])
        await self.bot.cmd_setcookies(None, message, "off")

        # a wrong file is refused, and the old one is kept.
        for data in (b"", b"[{}]", b"<html></html>", b"\xff\xfe\x00"):
            wrong = MagicMock(author=self.owner)
            wrong.attachments = [
                MagicMock(
                    save=AsyncMock(side_effect=lambda p, d=data: p.write_bytes(d))
                )
            ]
            with self.assertRaises(exceptions.CommandError):
                await self.bot.cmd_setcookies(None, wrong)
        files = [f.name for f in self.bot.config.data_path.glob("*cookies*")]
        self.assertEqual(files, [self.bot.config.disabled_cookies_path.name])
        self.assertEqual(used(), [])
        await self.bot.cmd_setcookies(None, message, "on")
        self.assertEqual(used(), ["second", "second"])
        await self.bot.cmd_setcookies(None, message, "off")
        self.bot.config.disabled_cookies_path.unlink()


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
        for link in ("../media_private/secret.mp3", "/../media_private/secret.mp3"):
            with self.assertRaises(exceptions.MusicbotException):
                load(f"file://{link}")

    async def test_saved_link_of_a_file_in_a_folder(self) -> None:
        media = pathlib.Path("media").resolve()
        (media / "rock").mkdir(parents=True, exist_ok=True)
        (media / "rock" / "folder.mp3").touch()
        self.bot.config.media_file_dir = media
        load = self.bot.downloader._return_local_media
        info = load("file://rock/folder.mp3")
        self.assertEqual(load(info["url"])["url"], info["url"])
        self.assertEqual(load(f"file://{media}/rock/folder.mp3")["url"], info["url"])

        # the path of the media folder can appear again, as /music/music videos.
        again = media.joinpath(*media.parts[1:-1], f"{media.name} videos")
        again.mkdir(parents=True)
        (again / "again.mp3").touch()
        info = load(f"file://{again.relative_to(media)}/again.mp3")
        self.assertEqual(load(info["url"])["url"], info["url"])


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

    async def test_aliases_can_be_turned_on_later(self) -> None:
        with (
            patch.object(ConfigDefaults, "usealias", False),
            patch.object(Config, "run_checks"),
            patch.object(ExtendedConfigParser, "getboolean", return_value=False),
        ):
            bot = MusicBot()
        self.assertFalse(bot.config.usealias)
        self.assertEqual(bot.aliases.from_alias("p"), ("play", ""))

    async def test_wrong_server_options_are_ignored(self) -> None:
        self.bot.config.enable_options_per_guild = True
        file = self.bot.config.data_path.joinpath("13", "options.json")
        file.parent.mkdir(parents=True, exist_ok=True)
        for good, bad, prefix in (
            ('"command_prefix": "?"', '"last_np_ch_id": null', "?"),
            ('"command_prefix": "?"', '"last_np_ch_id": "x"', "?"),
            ('"command_prefix": "?"', '"auto_playlist": 3', "?"),
            ('"language": "de"', '"command_prefix": 5', "!"),
        ):
            # with the invisible mark of some editors.
            file.write_text(f"\ufeff{{{good}, {bad}}}", encoding="utf8")
            data = GuildSpecificData(self.bot)
            data._guild_id = 13
            await data.load_guild_options_file()
            self.assertEqual(data.command_prefix, prefix, bad)

    async def test_wrong_entries_are_skipped(self) -> None:
        file = pathlib.Path("wrong_aliases.json")
        self.addCleanup(file.unlink)
        for text, loaded in (
            ('{"play": [5, null, "p"]}', ["p"]),
            ('["play"]', []),
            # with the invisible mark of some editors.
            ('\ufeff{"play": ["p"]}', ["p"]),
        ):
            file.write_text(text, encoding="utf8")
            aliases = Aliases(file, ["play"])
            self.assertEqual(list(aliases.aliases), loaded)

        file.write_text('{"play": "p"}', encoding="utf8")
        aliases = Aliases(file, ["play"])
        aliases.make_alias("pp", "play")
        self.assertEqual(aliases.aliases_seed, {"play": ["pp"]})

    async def test_remove_aliases_of_a_file_written_by_hand(self) -> None:
        file = pathlib.Path("hand_aliases.json")
        self.addCleanup(file.unlink)
        text = (
            '{"Play  a b": ["One", "two"], "skip": [null, "one"], "--comment": ["one"]}'
        )
        file.write_text(text, encoding="utf8")
        aliases = Aliases(file, ["play", "skip"])
        self.assertEqual(aliases.from_alias("one"), ("play", "a b"))
        aliases.remove_alias("one")
        aliases.save()
        aliases.load()
        self.assertEqual(list(aliases.aliases), ["two"])
        self.assertEqual(aliases.aliases_seed["--comment"], ["one"])

    async def test_new_alias_works_right_away(self) -> None:
        aliases = self.bot.aliases
        await self.bot.cmd_setalias(None, "add", ["Song"], "Foo", "Play")
        self.assertEqual(aliases.from_alias("foo"), ("play", "Song"))
        await self.bot.cmd_setalias(None, "remove", [], "FOO")
        self.assertFalse(aliases.exists("foo"))
        # the first command does not exist, and the last alias is a command.
        for alias, cmd in (("foo", "nope"), ("skip", "play")):
            with self.assertRaises(exceptions.CommandError):
                await self.bot.cmd_setalias(None, "add", [], alias, cmd)

    async def test_file_with_a_typo_is_not_overwritten(self) -> None:
        aliases = self.bot.aliases
        good = aliases.aliases_file.read_text(encoding="utf8")
        self.addCleanup(aliases.aliases_file.write_text, good, encoding="utf8")
        aliases.aliases_file.write_bytes('{"play": ["é"]}'.encode("latin-1"))
        aliases.load()
        self.assertFalse(aliases.is_loaded)
        aliases.aliases_file.write_text('{"play": ["é"]}', encoding="utf8")
        aliases.load()
        self.assertTrue(aliases.exists("é"))

        broken = '{"play": ["p"],}'
        aliases.aliases_file.write_text(broken, encoding="utf8")
        with self.assertRaises(exceptions.CommandError):
            await self.bot.cmd_setalias(None, "load", [])
        aliases.make_alias("one", "play")
        with self.assertRaises(exceptions.CommandError):
            await self.bot.cmd_setalias(None, "save", [])
        self.assertEqual(aliases.aliases_file.read_text(encoding="utf8"), broken)

        aliases.aliases_file.write_text(good, encoding="utf8")
        aliases.load()
        aliases.save()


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
            None, self.guild, self.owner, *[None] * 3, option="clear", opt_url="other"
        )
        self.assertEqual(
            file.read_text(encoding="utf8"),
            "# my songs\n# Removed # song1\n# Removed # song2\n",
        )

    async def test_files_from_windows_editors(self) -> None:
        file = pathlib.Path("config/playlists/windows.txt")
        file.parent.mkdir(exist_ok=True)
        file.write_text("song1\nsong2\n", encoding="utf-8-sig")
        playlist = self.bot.playlist_mgr.get_playlist("windows.txt")
        await playlist.load()
        self.assertEqual(list(playlist), ["song1", "song2"])
        await playlist.remove_track("song1", delete_from_ap=True)
        self.assertEqual(file.read_bytes(), b"# Removed # song1\nsong2\n")

        # other encodings do not raise, and the file is kept.
        file.write_bytes(b"\xfcber\n")
        await playlist.load(force=True)
        await playlist.add_track("song3")
        self.assertEqual(file.read_bytes(), b"\xfcber\n")

    async def test_removed_songs_do_not_play_again(self) -> None:
        file = pathlib.Path("config/playlists/shared.txt")
        file.parent.mkdir(exist_ok=True)
        file.write_text("song1\nsong2\nsong3\n", encoding="utf8")
        playlist = self.bot.playlist_mgr.get_playlist("shared.txt")
        await playlist.load()
        players = []
        for guild_id in (11, 12, 10):  # the first one has another playlist.
            self.guild.id = guild_id
            players.append(self.make_player())
            players[-1].autoplaylist = ["song2", "song3"]
            if guild_id != 11:
                self.bot.server_data[guild_id].autoplaylist = playlist

        async def run(option: str, url: str) -> List[List[str]]:
            await self.bot.cmd_autoplaylist(
                None, self.guild, self.owner, *[None] * 3, option=option, opt_url=url
            )
            return [p.autoplaylist for p in players]

        both = ["song2", "song3"]
        self.assertEqual(await run("remove", "song2"), [both, ["song3"], ["song3"]])
        self.assertEqual(await run("clear", "shared"), [both, [], []])

    async def test_songs_are_removed_without_the_log_file(self) -> None:
        file = pathlib.Path("config/playlists/no_log.txt")
        file.parent.mkdir(exist_ok=True)
        file.write_text("song1\nsong2\n", encoding="utf8")
        playlist = self.bot.playlist_mgr.get_playlist("no_log.txt")
        playlist._removed_file = file / "not_possible"
        await playlist.load()
        await playlist.remove_track("song1", delete_from_ap=True)
        await playlist.clear_all_tracks("test")
        self.assertEqual(
            file.read_text(encoding="utf8"), "# Removed # song1\n# Removed # song2\n"
        )

    async def test_reload_reads_the_file_again(self) -> None:
        file = pathlib.Path("config/playlists/edited.txt")
        file.parent.mkdir(exist_ok=True)
        playlist = self.bot.playlist_mgr.get_playlist("edited.txt")
        for songs in (["song1"], ["song1", "song2"]):
            file.write_text("\n".join(songs), encoding="utf8")
            await self.bot.cmd_autoplaylist(
                *[None] * 6, option="reload", opt_url="edited"  # type: ignore
            )
            self.assertEqual(list(playlist), songs)
        file.write_bytes(b"\xfcber\n")
        with self.assertRaises(exceptions.CommandError):
            await self.bot.cmd_autoplaylist(
                *[None] * 6, option="reload", opt_url="edited"  # type: ignore
            )

    async def test_playlist_name_with_capitals(self) -> None:
        folder = pathlib.Path("config/playlists")
        folder.mkdir(exist_ok=True)
        # Linux sees "Rock.txt" and "rock.txt" as two files, macOS and Windows do not.
        files = {"Rock.txt"}
        for file in files:
            (folder / file).write_text("song1\n", encoding="utf8")
        manager = self.bot.playlist_mgr

        def exists(name: str) -> bool:
            return name in files

        with patch.object(manager, "playlist_exists", exists):
            for name in ("Rock", "rock", "ROCK.TXT"):
                manager.get_playlist = MagicMock(wraps=manager.get_playlist)  # type: ignore
                await self.bot.cmd_autoplaylist(
                    *[None] * 6, option="reload", opt_url=name  # type: ignore
                )
                manager.get_playlist.assert_called_once_with("Rock.txt")
            with self.assertRaises(exceptions.CommandError):
                await self.bot.cmd_autoplaylist(
                    *[None] * 6, option="reload", opt_url="none"  # type: ignore
                )

    async def test_queue_respects_song_limits(self) -> None:
        file = pathlib.Path("config/playlists/many.txt")
        file.parent.mkdir(exist_ok=True)
        urls = [f"https://youtu.be/{n:011d}" for n in range(20)]
        file.write_text("\n".join(urls), encoding="utf8")
        player = self.make_player()
        player.state = MusicPlayerState.PLAYING
        permissions = self.bot.permissions.for_user(self.user)

        async def queue() -> None:
            await self.bot.cmd_autoplaylist(
                None,
                self.guild,
                self.user,
                MagicMock(),
                None,  # type: ignore[arg-type]
                player,
                option="queue",
                opt_url="many",
            )

        permissions.max_songs = 8
        with self.assertRaises(exceptions.PermissionsError):
            await queue()
        permissions.max_songs = 20
        permissions.allow_playlists = False
        with self.assertRaises(exceptions.PermissionsError):
            await queue()
        permissions.allow_playlists = True
        player.karaoke_mode = True
        permissions.bypass_karaoke_mode = False
        with self.assertRaises(exceptions.PermissionsError):
            await queue()
        self.assertEqual(self.queue_of(player), [])
        player.karaoke_mode = False
        await queue()
        self.assertEqual(len(player.playlist.entries), 20)

    async def test_starts_when_the_bot_joins(self) -> None:
        bot: Any = self.bot
        bot.config.auto_playlist = True
        bot.server_data[self.guild.id].autoplaylist.data = ["https://example.com/A"]
        for songs, leave, expected in (
            ([], False, ["A"]),
            ([], True, []),
            (["B"], False, ["B"]),
        ):
            bot.config.leave_after_queue_empty = leave
            bot.downloader.extract_info = AsyncMock(return_value=make_info("A"))
            player = self.make_player()
            player.playlist.entries.extend(make_entry(t, self.user) for t in songs)
            bot.players.clear()
            bot.get_player = AsyncMock(return_value=player)
            with patch.object(player, "play") as play:
                await bot.cmd_summon(None, self.guild, self.user, None)
                await asyncio.sleep(0.05)
            self.assertEqual(self.queue_of(player), expected)
            self.assertEqual(play.called, bool(expected))

    async def test_leaves_without_looking_for_a_song(self) -> None:
        bot: Any = self.bot
        bot.config.auto_playlist = bot.config.leave_after_queue_empty = True
        bot.server_data[self.guild.id].autoplaylist.data = ["https://example.com/A"]
        bot.downloader.extract_info = AsyncMock()
        bot.disconnect_voice_client = AsyncMock()
        await bot.on_player_finished_playing(self.make_player())
        bot.disconnect_voice_client.assert_awaited_once()
        bot.downloader.extract_info.assert_not_awaited()

    async def test_song_of_a_user_goes_first(self) -> None:
        bot: Any = self.bot
        bot.config.auto_playlist = True
        bot.server_data[self.guild.id].autoplaylist.data = ["https://example.com/A"]
        player = self.make_player()

        async def extract_info(*_args: Any, **_kwargs: Any) -> Any:
            player.playlist.entries.append(make_entry("B", self.user))
            return make_info("A")

        bot.downloader.extract_info = extract_info
        with patch.object(player, "play"):
            await bot.on_player_finished_playing(player)
        self.assertEqual(self.queue_of(player), ["B"])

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

    async def test_failed_song_is_not_in_the_history(self) -> None:
        self.bot.config.enable_queue_history_global = True
        self.bot.config.auto_playlist = False
        player = self.make_player()
        ssd = self.bot.server_data[self.guild.id]
        with patch.object(
            self.bot.playlist_mgr.global_history, "add_track", AsyncMock()
        ) as add_track:
            for error in (exceptions.FFmpegError("x"), None):
                ssd.current_playing_url = "https://example.com/A"
                if error:
                    await self.bot.on_player_error(player, make_entry("A"), error)
                await self.bot.on_player_finished_playing(player)
                self.assertEqual(add_track.await_count, 0 if error else 1)

    async def test_absent_requester_is_skipped(self) -> None:
        self.bot.config.enable_queue_history_global = True
        data = self.bot.server_data[self.guild.id]
        player = self.make_player("A", "B")
        await self.bot.on_player_play(player, player.current_entry)
        self.assertEqual(data.current_playing_url, "https://example.com/A")

        player.voice_client.channel.members = [self.owner]
        entry = player.current_entry
        for use_dm in (False, True):
            self.bot.config.dm_nowplaying = use_dm
            self.start_playing(player, entry)
            self.bot.safe_send_message.reset_mock()
            await self.bot.on_player_play(player, entry)
            self.assertIsNone(player.current_entry)
            self.assertEqual(data.current_playing_url, "")
            # there is one message, which tells why the song does not play.
            self.bot.safe_send_message.assert_awaited_once()
            send_to, message = self.bot.safe_send_message.await_args.args
            self.assertIs(send_to, entry.author if use_dm else entry.channel)
            self.assertIn("Skipped **A**", message.description)

    async def test_now_playing_mention(self) -> None:
        bot: Any = self.bot
        del bot.safe_send_message  # use the real one.
        self.user.mention = "<@2>"
        for mention in (True, False):
            for embeds in (True, False):
                bot.config.now_playing_mentions = mention
                bot.config.embeds = embeds
                bot.server_data.clear()
                player = self.make_player("A")
                await bot.on_player_play(player, player.current_entry)
                send = player.current_entry.channel.send
                text = send.await_args.args[0] or ""
                self.assertEqual(text.startswith("<@2>"), mention)
                self.assertEqual("## A" in text, not embeds)

    async def test_now_playing_channel(self) -> None:
        config = self.bot.config
        config.auto_playlist = False
        channels = {
            number: MagicMock(spec=discord.TextChannel, id=number, guild=guild)
            for number, guild in ((1, self.guild), (2, self.guild), (3, None))
        }
        self.bot.get_channel = channels.get  # type: ignore[method-assign]
        for np_channels, bound_channels, expected in (
            ({3, 1}, {2}, channels[1]),
            (set(), {3, 2}, channels[2]),
            (set(), set(), None),
        ):
            config.nowplaying_channels = np_channels
            config.bound_channels = bound_channels
            player = self.make_player("A")
            entry = player.current_entry
            self.bot.server_data.clear()
            self.bot.safe_send_message.reset_mock()
            await self.bot.on_player_play(player, entry)
            send_to = self.bot.safe_send_message.await_args.args[0]
            self.assertIs(send_to, expected or entry.channel)
