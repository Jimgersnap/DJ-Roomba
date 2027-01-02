"""Slash commands and buttons."""

import asyncio
import logging
import unittest
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord import AppCommandOptionType as OptionType, app_commands
from discord.ui.view import ViewStore

from musicbot import exceptions
from musicbot.constructs import Response
from musicbot.slash import PREFIX_NAMES
from musicbot.slash.admin import ShutdownConfirmView
from musicbot.slash.playback_options import SearchView
from musicbot.slash.queue import QueueView
from musicbot.slash.responses import invoke_response, report_error
from musicbot.slash.utility import NowPlayingView

from .helpers import (
    BotTestCase,
    FakeTyping,
    make_entry,
    make_info,
    make_interaction,
    make_member,
)


class SlashSmokeTest(BotTestCase):
    """Runs every slash command once."""

    def make_args(self, command: Any) -> Dict[str, Any]:
        """Make up a value for every option of the command."""
        values = {
            OptionType.string: "https://example.com/song",
            OptionType.integer: 1,
            OptionType.number: 1.5,
            OptionType.boolean: False,
            OptionType.user: self.user,
            OptionType.channel: MagicMock(spec=discord.TextChannel, id=5),
        }
        args = {}
        for param in command.parameters:
            args[param.name] = param.choices[0] if param.choices else values[param.type]
        return args

    def fake_outside_world(self) -> None:
        """Replace everything that would use the network."""

        async def extract_info(subject: str, **_kwargs: Any) -> Any:
            if subject.startswith("ytsearch"):
                return make_info("results", entries=[make_info("A").data])
            return make_info("A")

        bot: Any = self.bot
        bot.downloader.extract_info = AsyncMock(side_effect=extract_info)
        bot.get_voice_client = AsyncMock()
        bot.disconnect_voice_client = AsyncMock()
        bot.disconnect_all_voice_clients = AsyncMock()
        bot.session = MagicMock()
        bot.session.get.return_value.__aenter__.return_value = AsyncMock(status=200)
        bot._connection.user = MagicMock(spec=discord.ClientUser, id=99)

    async def test_every_command(self) -> None:
        commands = list(self.bot.tree.walk_commands())
        commands += self.bot.tree.get_commands(type=discord.AppCommandType.message)
        self.assertGreater(len(commands), 40)

        for command in commands:
            if isinstance(command, app_commands.Group):
                continue
            with self.subTest(command=command.qualified_name):
                self.fake_outside_world()
                self.make_player("A", "B", "C")
                names = command.qualified_name.split(" ")
                data: Dict[str, Any] = {"name": names[0]}
                if len(names) > 1:
                    data["options"] = [{"name": names[1], "type": 1}]

                if isinstance(command, app_commands.ContextMenu):
                    data["name"] = command.name
                    message = MagicMock(content="see https://example.com/song")
                    args: Dict[str, Any] = {"message": message}
                else:
                    args = self.make_args(command)

                inter = make_interaction(self.bot, self.owner, self.guild, data)
                self.assertTrue(await self.bot.tree.interaction_check(inter))
                try:
                    with patch("asyncio.create_subprocess_exec", side_effect=OSError):
                        await command.callback(inter, **args)
                except exceptions.MusicbotException as error:
                    await report_error(inter, error)
                except exceptions.Signal:
                    continue  # the bot closes.
                self.assertTrue(inter.sent, "the user got no answer")
                for embed in inter.embeds:
                    self.assertIn("DJ", embed.footer.text)


class SummonTest(BotTestCase):
    async def test_answers_before_joining(self) -> None:
        inter = make_interaction(self.bot, self.user, self.guild, {"name": "summon"})
        done: List[bool] = []

        async def cmd_summon(**_kwargs: Any) -> None:
            done.append(inter.response.is_done())

        self.bot.cmd_summon = cmd_summon  # type: ignore
        await self.bot.tree.get_command("summon").callback(inter)
        self.assertEqual(done, [True])

    async def test_only_songs_bring_the_bot_to_the_channel(self) -> None:
        bot: Any = self.bot
        url = "https://example.com/a"
        done: List[bool] = []
        for name, args, joins in (
            ("play", {"query": url}, True),
            ("stream", {"url": url}, True),
            ("search", {"query": "a"}, True),
            ("stop", {}, False),
            ("volume", {}, False),
            ("shufflequeue", {}, False),
        ):
            inter = make_interaction(bot, self.owner, self.guild, {"name": name})

            async def get_voice_client(_channel: Any, inter: Any = inter) -> None:
                done.append(inter.response.is_done())
                raise exceptions.CommandError("could not connect")

            done.clear()
            bot.get_voice_client = get_voice_client
            with self.assertRaises(exceptions.CommandError):
                await bot.tree.get_command(name).callback(inter, **args)
            # joining is slow, so the answer to Discord comes first.
            self.assertEqual(done, [True] * joins, name)


class QueueCommandTest(BotTestCase):
    async def run_command(self, name: str, user: Any, **args: Any) -> str:
        inter = make_interaction(self.bot, user, self.guild, {"name": name})
        await self.bot.tree.get_command(name).callback(inter, **args)
        return str(inter.sent[-1])

    async def test_move_and_remove(self) -> None:
        player = self.make_player("A", "B", "C", "D")
        await self.run_command("move", self.user, from_position=3, to_position=1)
        self.assertEqual(self.queue_of(player), ["D", "B", "C"])
        await self.run_command("removequeue", self.user, position=2)
        self.assertEqual(self.queue_of(player), ["D", "C"])
        await self.run_command("promote", self.user)
        self.assertEqual(self.queue_of(player), ["C", "D"])
        await self.run_command("shufflequeue", self.user)
        save: Any = self.bot.serialize_queue
        self.assertEqual(save.await_count, 4)

    async def test_song_that_gets_ready_is_shown(self) -> None:
        player = self.make_player()
        song = make_entry("A")
        ready = asyncio.Event()

        async def get_ready() -> Any:
            await ready.wait()
            return song

        song.get_ready_future = get_ready  # type: ignore[method-assign]
        player._start = AsyncMock()  # type: ignore[method-assign]
        player.playlist.entries.append(song)
        player.play()
        await asyncio.sleep(0.01)
        for command in ("queue", "nowplaying"):
            self.assertIn(
                "Getting **A** ready.", await self.run_command(command, self.user)
            )
        np_args = (None, player, MagicMock(), self.guild)
        for response in (
            await self.bot.cmd_np(*np_args),
            await self.bot.cmd_songprogress(None, player),
        ):
            self.assertIn("Getting **A** ready.", str(response.description))
        ready.set()
        await asyncio.sleep(0.01)
        for command in ("queue", "nowplaying"):
            with self.assertRaises(exceptions.CommandError):
                await self.run_command(command, self.user)

        # summon starts the saved queue.
        player.playlist.entries.append(song)
        self.bot.players.clear()
        self.bot.get_player = AsyncMock(return_value=player)  # type: ignore
        self.assertIn(
            "Getting **A** ready.", await self.run_command("summon", self.user)
        )

    async def test_block_and_unblock_a_user(self) -> None:
        """Blocking the owner is refused, and names in the file can be removed."""
        users = self.bot.config.user_blocklist
        group: Any = self.bot.tree.get_command("blockuser")
        inter = make_interaction(self.bot, self.owner, self.guild, {})
        with self.assertRaises(exceptions.CommandError):
            await group.get_command("add").callback(inter, user=self.owner)
        self.assertFalse(users.is_blocked(self.owner))

        await group.get_command("add").callback(inter, user=self.user)
        self.assertTrue(users.is_blocked(self.user))
        users.append_items([self.user.name])
        await group.get_command("remove").callback(inter, user=self.user)
        self.assertFalse(users.is_blocked(self.user))

    async def test_auto_playlist_refuses_a_bad_link(self) -> None:
        """It must not add the current song in place of the bad link."""
        self.make_player("A")
        apl = self.bot.server_data[self.guild.id].autoplaylist
        before = list(apl)
        group: Any = self.bot.tree.get_command("autoplaylist")
        inter = make_interaction(self.bot, self.owner, self.guild, {})
        with self.assertRaises(exceptions.CommandError):
            await group.get_command("add").callback(inter, url="not a link")
        self.assertEqual(list(apl), before)

    async def test_play_commands_resume_a_paused_player(self) -> None:
        self.bot.downloader.extract_info = AsyncMock(return_value=make_info("B"))
        for name in ("play", "playnext", "shuffleplay"):
            for option in (True, False):
                self.bot.config.auto_unpause_on_play = option
                player = self.make_player("A")
                player.pause()
                await self.run_command(name, self.user, query="https://example.com/B")
                self.assertEqual(self.queue_of(player), ["B"], name)
                self.assertEqual(player.is_playing, option, name)

    async def test_playlist_is_saved_if_its_last_song_is_skipped(self) -> None:
        info = make_info("list", _type="playlist", extractor="youtube:tab")
        info["entries"] = [make_info(t).data for t in ("A", "B", "[private video]")]
        self.bot.downloader.extract_info = AsyncMock(return_value=info)
        player = self.make_player("now")
        await self.run_command("play", self.owner, query="https://example.com/list")
        self.assertEqual(self.queue_of(player), ["A", "B"])
        save: Any = self.bot.serialize_queue
        save.assert_awaited_once()

    async def test_play_starts_a_stopped_queue(self) -> None:
        self.bot.downloader.extract_info = AsyncMock(return_value=make_info("new"))
        for waiting in ([], ["old"]):
            player = self.make_player()
            player.playlist.entries.extend(make_entry(t, self.user) for t in waiting)
            with patch.object(player, "play") as play:
                await self.run_command("play", self.user, query="https://example.com/x")
            play.assert_called_once()
            self.assertEqual(self.queue_of(player), [*waiting, "new"])

    async def test_playnow_puts_the_whole_song_back(self) -> None:
        self.bot.downloader.extract_info = AsyncMock(return_value=make_info("B"))
        self.bot.config.auto_unpause_on_play = False
        for paused in (False, True):
            player = self.make_player("A")
            song: Any = player.current_entry
            song.set_start_time(42)
            if paused:
                player.pause()
            with patch.object(player, "play"):
                await self.run_command(
                    "playnow", self.owner, query="https://example.com/B"
                )
            self.assertEqual(self.queue_of(player), ["B", "A"])
            self.assertEqual(song.start_time, 0)
            self.assertTrue(player.is_stopped)

    async def test_search_stops_at_the_song_limit(self) -> None:
        player = self.make_player("A", "B", "C")
        permissions = self.bot.permissions.for_user(self.user)
        permissions.max_songs = 2
        text = "You reached your limit of songs"
        with self.assertRaisesRegex(exceptions.PermissionsError, text):
            await self.run_command("search", self.user, query="song")
        with self.assertRaisesRegex(exceptions.PermissionsError, text):
            await self.bot.cmd_search(
                None,
                MagicMock(),
                player,
                MagicMock(),
                self.guild,
                self.user,
                permissions,
                ["song"],
            )

    async def test_search_limit_applies_to_the_default(self) -> None:
        self.bot.config.defaultsearchresults = 50
        permissions = self.bot.permissions.for_user(self.user)
        extract_info = self.bot.downloader.extract_info = AsyncMock(return_value=None)
        for permissions.max_search_items, words, query in (
            (5, ["song"], "search5:song"),
            (5, ["0", "a"], "search1:a"),
            # no limit
            (0, ["song"], "search50:song"),
            (-3, ["100", "song"], "search100:song"),
        ):
            with self.assertRaisesRegex(exceptions.CommandError, "No results"):
                await self.bot.cmd_search(
                    None,
                    MagicMock(),
                    self.make_player(),
                    AsyncMock(),
                    self.guild,
                    self.user,
                    permissions,
                    words,
                )
            self.assertIn(query, extract_info.await_args.args[0])

    async def test_search_service(self) -> None:
        self.make_player()
        self.bot.config.default_search_service = "scsearch"
        permissions = self.bot.permissions.for_user(self.user)
        extract_info = self.bot.downloader.extract_info = AsyncMock(return_value=None)
        # it gets what the user may see, but never more than 5 pages.
        for limit, expected in ((5, 5), (30, 30), (100, 50), (0, 50), (-3, 50)):
            permissions.max_search_items = limit
            with self.assertRaisesRegex(exceptions.CommandError, "No results"):
                await self.run_command("search", self.user, query="song")
            query = extract_info.await_args.args[0]
            self.assertEqual(query, f"scsearch{expected}:song")

    async def test_search_for_a_special_digit(self) -> None:
        """int() can't read it, so it is a part of the search."""
        extract_info = self.bot.downloader.extract_info = AsyncMock(return_value=None)
        with self.assertRaisesRegex(exceptions.CommandError, "No results"):
            await self.bot.cmd_search(
                None,
                MagicMock(),
                self.make_player(),
                AsyncMock(),
                self.guild,
                self.user,
                self.bot.permissions.for_user(self.user),
                ["²"],
            )
        self.assertTrue(extract_info.await_args.args[0].endswith(":²"))

    async def test_song_length_limit(self) -> None:
        player = self.make_player("A")
        self.bot.permissions.for_user(self.user).max_song_length = 210
        for seconds, allowed in ((200, True), (300, False), (24 * 3600 + 60, False)):
            song = make_info(str(seconds), duration=seconds)
            self.bot.downloader.extract_info = AsyncMock(return_value=song)
            try:
                await self.run_command("play", self.user, query=song.url)
            except exceptions.PermissionsError:
                pass
            self.assertEqual(str(seconds) in self.queue_of(player), allowed)

    async def test_stream_checks_the_extractor(self) -> None:
        player = self.make_player("A")
        self.bot.permissions.for_user(self.user).extractors = {"youtube"}
        for extractor, allowed in (("youtube", True), ("twitch", False), ("", False)):
            info = make_info(extractor or "none", extractor=extractor)
            self.bot.downloader.extract_info = AsyncMock(return_value=info)
            try:
                await self.run_command("stream", self.user, url=info.url)
            except exceptions.PermissionsError:
                pass
            self.assertEqual(info.title in self.queue_of(player), allowed)

    async def test_skip_needs_the_same_votes_as_the_button(self) -> None:
        player = self.make_player("A", "B")
        player.repeatsong = True
        group = self.bot.permissions.for_user(self.user)
        with self.assertRaises(exceptions.PermissionsError):
            await self.run_command("skip", self.user)
        self.assertFalse(player.skip_state.skippers, "no vote without permission")
        group.skip_looped = True
        self.bot.config.skips_required = 3
        self.bot.config.skip_ratio_required = 0.5
        player.voice_client.channel.members = [make_member(n) for n in range(2, 7)]
        # half of 5 people is rounded up to 3 votes.
        for voter in player.voice_client.channel.members[:3]:
            self.assertEqual(player.current_entry.title, "A")
            self.assertTrue(player.repeatsong)
            voter.voice.channel = self.user.voice.channel
            await self.run_command("skip", voter)
        self.assertIsNone(player.current_entry)


class MessageMenuTest(BotTestCase):
    async def test_link_with_brackets_or_markdown(self) -> None:
        link = "https://example.com/list?id=a_b*c"
        menu: Any = self.bot.tree.get_command(
            "Add to Queue", type=discord.AppCommandType.message
        )
        for text in (
            f"listen to {link}.",
            f"<{link}>",
            f"[song]({link})",
            f"[song](<{link}>), good",
            f"**{link}**",
            f"||{link}||",
        ):
            with patch("musicbot.slash.context.SlashContext.play") as play:
                message = MagicMock(content=text)
                inter = make_interaction(self.bot, self.user, self.guild, {})
                await menu.callback(inter, message)
            self.assertEqual(play.call_args.args, (link,), text)


class PermissionTest(BotTestCase):
    async def check(self, name: str, user: Any, **data: Any) -> bool:
        inter = make_interaction(self.bot, user, self.guild, {"name": name, **data})
        allowed = await self.bot.tree.interaction_check(inter)
        self.assertEqual(allowed, not inter.sent, "must answer when it is denied")
        return allowed

    def test_every_command_has_a_prefix_name(self) -> None:
        commands = self.bot.tree.get_commands()
        commands += self.bot.tree.get_commands(type=discord.AppCommandType.message)
        for command in commands:
            name = PREFIX_NAMES.get(command.name, command.name)
            self.assertTrue(hasattr(self.bot, f"cmd_{name}"), command.name)

    async def test_log_shows_the_command(self) -> None:
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, logging.CRITICAL)
        sub = {"name": "add", "type": 1, "options": [{"name": "url", "value": "x"}]}
        tree = self.bot.tree
        for data, expected in (
            ({"name": "shuffle"}, "/shuffle"),
            (
                {"name": "play", "options": [{"name": "query", "type": 3, "value": 1}]},
                "/play query:1",
            ),
            ({"name": "autoplaylist", "options": [sub]}, "/autoplaylist add url:x"),
        ):
            inter = make_interaction(self.bot, self.owner, self.guild, data)
            with self.assertLogs("musicbot", logging.INFO) as logs:
                await tree.interaction_check(inter)
            self.assertTrue(logs.output[-1].endswith(f": {expected}"), logs.output)
            # this happens with each letter that a user types.
            inter.type = discord.InteractionType.autocomplete
            with self.assertNoLogs("musicbot", logging.INFO):
                await tree.interaction_check(inter)

    async def test_example_permissions(self) -> None:
        self.assertTrue(await self.check("play", self.user))
        for name in ("shutdown", "restart", "setnick", "blockuser", "setname"):
            self.assertFalse(await self.check(name, self.user), name)
            self.assertTrue(await self.check(name, self.owner), name)
        group = self.bot.permissions.for_user(self.user)
        for sub in ("add", "remove", "clear", "set", "Clear"):
            self.assertFalse(group.can_use_command("autoplaylist", sub), sub)
        self.assertTrue(group.can_use_command("autoplaylist", "show"))

    async def test_advanced_command_lists(self) -> None:
        group = self.bot.permissions.for_user(self.user)
        group.advanced_commandlists = True
        # there is no whitelist, so everything but the blacklist is allowed.
        self.assertFalse(await self.check("shutdown", self.user))
        self.assertFalse(group.can_use_command("autoplaylist", "add"))
        self.assertTrue(await self.check("play", self.user))
        group.command_whitelist = {"autoplaylist", "language_show"}
        group.command_blacklist = {"autoplaylist_add", "language"}
        self.assertFalse(await self.check("play", self.user))
        self.assertFalse(group.can_use_command("autoplaylist", "add"))
        self.assertTrue(group.can_use_command("autoplaylist", "show"))
        self.assertTrue(group.can_use_command("language", "show"))
        self.assertFalse(group.can_use_command("language", "set"))

    async def test_renamed_and_sub_commands(self) -> None:
        group = self.bot.permissions.for_user(self.user)
        group.command_blacklist = {"play", "clear", "language_set"}
        self.assertFalse(await self.check("Add to Queue", self.user))
        self.assertFalse(await self.check("clearqueue", self.user))
        self.assertTrue(await self.check("nowplaying", self.user))
        group.command_blacklist.add("nowplaying")
        self.assertFalse(await self.check("nowplaying", self.user))
        sub = {"name": "set", "type": 1}
        self.assertFalse(await self.check("language", self.user, options=[sub]))
        sub = {"name": "show", "type": 1}
        self.assertTrue(await self.check("language", self.user, options=[sub]))

    async def test_blocked_user(self) -> None:
        self.bot.config.user_blocklist.items.add(str(self.user.id))
        self.assertFalse(await self.check("play", self.user))
        self.bot.config.user_blocklist_enabled = False
        self.assertTrue(await self.check("play", self.user))

    async def test_bound_channels(self) -> None:
        self.bot.config.bound_channels = {77}
        self.bot.config.unbound_servers = False
        self.assertFalse(await self.check("play", self.user))
        self.bot.config.unbound_servers = True
        self.assertTrue(await self.check("play", self.user))
        self.guild.channels = [MagicMock(id=77)]
        self.assertFalse(await self.check("play", self.user))
        self.bot.config.bound_channels = {5}
        self.assertTrue(await self.check("play", self.user))


class LanguageTest(BotTestCase):
    async def test_answers_use_the_language_of_the_server(self) -> None:
        def translate(text: str, ssd: Any) -> str:
            self.assertIs(ssd, self.bot.server_data[self.guild.id])
            return f"translated: {text}"

        player = self.make_player("A", "B")
        with patch.dict("builtins.__dict__", _D=translate):
            for name, args, expected in (
                ("volume", {"level": 500}, "translated: The volume can't be"),
                ("shufflequeue", {}, "translated: Shuffled the queue."),
            ):
                inter = make_interaction(self.bot, self.user, self.guild, {})
                try:
                    await self.bot.tree.get_command(name).callback(inter, **args)
                except exceptions.MusicbotException as error:
                    await report_error(inter, error)
                self.assertIn(expected, inter.sent[0])
        self.assertEqual(self.queue_of(player), ["B"])


class DeleteAnswerTest(BotTestCase):
    async def test_answers_are_deleted_only_if_allowed(self) -> None:
        config = self.bot.config
        config.delete_delay_short = 0.01
        for allowed in (True, False):
            config.delete_messages = allowed
            for delay, deleted in ((0.01, True), (None, True), (0, False)):
                inter = make_interaction(self.bot, self.user, self.guild, {})
                answer = inter.original_response.return_value = AsyncMock()
                await invoke_response(inter, Response("text", delete_after=delay))
                await asyncio.sleep(0.03)
                self.assertEqual(answer.delete.await_count, allowed and deleted)


class ViewTest(BotTestCase):
    async def test_answers_to_buttons_have_a_footer(self) -> None:
        player = self.make_player("A", "B")
        queue_view = QueueView(self.bot, player, 0, 1)
        shutdown_view = ShutdownConfirmView(self.bot, self.guild)
        for self.bot.config.remove_embed_footer in (False, True):
            inter = make_interaction(self.bot, self.user, self.guild, {})
            await queue_view._scheduled_task(queue_view.next_btn, inter)
            await shutdown_view._scheduled_task(shutdown_view.cancel, inter)
            self.assertEqual(len(inter.embeds), 2)
            for embed in inter.embeds:
                self.assertEqual(
                    bool(embed.footer), not self.bot.config.remove_embed_footer
                )

    async def test_search_view_stops_after_a_pick(self) -> None:
        """Otherwise its timeout puts the menu back after a minute."""
        view = SearchView(
            self.bot,
            self.make_player("A"),
            [make_info("B")],
            MagicMock(),
            self.guild,
            self.user,
            self.bot.permissions.for_user(self.user),
            "song",
        )
        bot: Any = self.bot
        bot._cmd_play = AsyncMock(side_effect=exceptions.CommandError("too long"))
        inter = make_interaction(self.bot, self.user, self.guild, {"values": ["0"]})
        inter.message = AsyncMock(spec=discord.Message)
        await view._scheduled_task(view.result_select, inter)
        self.assertEqual(inter.sent, ["too long"])
        self.assertFalse(view.is_finished(), "another song can be picked")

        bot._cmd_play = AsyncMock()
        await view._scheduled_task(view.result_select, inter)
        bot._cmd_play.assert_awaited_once()
        self.assertTrue(view.is_finished())

    async def search(self, count: int) -> Any:
        """Use /search, which finds `count` songs: S1, S2, and so on."""
        bot: Any = self.bot
        songs = [make_info(f"S{number}").data for number in range(1, count + 1)]
        bot.downloader.extract_info = AsyncMock(
            return_value=make_info("results", entries=songs)
        )
        bot._cmd_play = AsyncMock()
        self.make_player("A")
        inter = make_interaction(bot, self.user, self.guild, {})
        await bot.tree.get_command("search").callback(inter, "song")
        view = inter.followup.send.call_args.kwargs["view"]
        self.addCleanup(view.stop)
        return inter, view

    async def test_search_pages(self) -> None:
        # more songs than asked for, as the last page must be page 5.
        inter, view = await self.search(53)
        self.assertEqual(len(view.to_components()), 2, "the menu and the buttons")
        for button, page, first, last in (
            (None, 1, 1, 10),
            (view.next_btn, 2, 11, 20),
            (view.next_btn, 3, 21, 30),
            (view.prev_btn, 2, 11, 20),
            (view.prev_btn, 1, 1, 10),
            (view.prev_btn, 5, 41, 50),
            (view.next_btn, 1, 1, 10),
        ):
            if button:
                inter = make_interaction(self.bot, self.user, self.guild, {})
                await view._scheduled_task(button, inter)
            (text,) = inter.sent
            self.assertTrue(text.startswith(f"`{first}.` **S{first}** `01:40`"), text)
            self.assertIn(f"`{last}.` **S{last}**", text)
            self.assertTrue(text.endswith(f"\n\nPage **{page}** of **5**"), text)
            self.assertTrue(inter.embeds[0].footer)
            labels = [option.label for option in view.result_select.options]
            self.assertEqual(
                labels, [f"{number}. S{number}" for number in range(first, last + 1)]
            )

    async def test_search_last_page_shows_the_rest(self) -> None:
        """MaxSearchItems can be any number, not only a multiple of 10."""
        for count, pages in ((1, [1]), (7, [7]), (11, [10, 1]), (37, [10, 10, 10, 7])):
            _inter, view = await self.search(count)
            shown = []
            for page in range(view.pages_total):
                view.page = page
                lines = (view.make_page().description or "").split("\n\n")[0]
                options = [option.value for option in view.result_select.options]
                self.assertEqual(len(lines.splitlines()), len(options))
                shown.append(options)
            self.assertEqual([len(options) for options in shown], pages)
            self.assertEqual(sum(shown, []), [str(index) for index in range(count)])

    async def test_search_pick_from_a_later_page(self) -> None:
        bot: Any = self.bot
        _inter, view = await self.search(25)
        for _ in range(2):
            inter = make_interaction(bot, self.user, self.guild, {})
            await view._scheduled_task(view.next_btn, inter)
        options = view.result_select.options
        self.assertEqual([option.label for option in options][-1], "25. S25")
        data = {"values": [options[2].value]}
        inter = make_interaction(bot, self.user, self.guild, data)
        inter.message = AsyncMock(spec=discord.Message)
        await view._scheduled_task(view.result_select, inter)
        self.assertEqual(bot._cmd_play.await_args.args[-1], "https://example.com/S23")

    async def test_search_with_one_page_has_no_buttons(self) -> None:
        inter, view = await self.search(10)
        self.assertEqual(view.children, [view.result_select])
        self.assertNotIn("Page", inter.sent[0])

    async def test_search_is_only_for_the_user_who_searched(self) -> None:
        bot: Any = self.bot
        _inter, view = await self.search(20)
        for item in (view.next_btn, view.result_select):
            inter = make_interaction(bot, self.owner, self.guild, {"values": ["0"]})
            await view._scheduled_task(item, inter)
            self.assertIn("Only the person who searched", inter.sent[0])
        self.assertEqual(view.page, 0)
        bot._cmd_play.assert_not_awaited()

    async def test_search_menu_is_disabled_after_a_timeout(self) -> None:
        _inter, view = await self.search(20)
        view.message = AsyncMock(spec=discord.Message)
        await view.on_timeout()
        self.assertTrue(all(item.disabled for item in view.children))
        view.message.edit.assert_awaited_once_with(view=view)

    async def test_search_resumes_a_paused_player(self) -> None:
        bot: Any = self.bot
        bot._cmd_play = AsyncMock()
        permissions = bot.permissions.for_user(self.user)
        for bot.config.auto_unpause_on_play in (True, False):
            player = self.make_player("A")
            player.pause()
            view = SearchView(
                bot,
                player,
                [make_info("B")],
                AsyncMock(),
                self.guild,
                self.user,
                permissions,
                "song",
            )
            inter = make_interaction(bot, self.user, self.guild, {"values": ["0"]})
            inter.message = AsyncMock(spec=discord.Message)
            await view._scheduled_task(view.result_select, inter)
            bot._cmd_play.assert_awaited()
            self.assertEqual(player.is_playing, bot.config.auto_unpause_on_play)

    async def test_songs_go_to_the_player_that_is_used_now(self) -> None:
        """The bot can leave or reconnect before a user picks a song."""
        bot: Any = self.bot
        bot.downloader.extract_info = AsyncMock(return_value=make_info("B"))
        old = self.make_player("A")
        args = (self.guild, self.user, self.bot.permissions.for_user(self.user))
        view = SearchView(bot, old, [make_info("B")], AsyncMock(), *args, "song")
        inter = make_interaction(self.bot, self.user, self.guild, {"values": ["0"]})
        inter.message = AsyncMock(spec=discord.Message)

        bot.players.clear()
        await view._scheduled_task(view.result_select, inter)
        self.assertIn("I left the voice channel", inter.sent[0])

        new = self.make_player("C")
        await view._scheduled_task(view.result_select, inter)
        self.assertEqual((self.queue_of(old), self.queue_of(new)), ([], ["B"]))

        # it can also leave while the song is looked up.
        async def leave(*_args: Any, **_kwargs: Any) -> Any:
            bot.players.clear()
            return make_info("B")

        bot.downloader.extract_info = leave
        channel = AsyncMock(guild=self.guild)
        channel.typing = MagicMock(return_value=FakeTyping())
        url = "https://example.com/B"
        for command in (
            bot._cmd_play(None, new, channel, *args, [], url, head=False),
            bot.cmd_stream(None, new, channel, *args[1:], None, url),
        ):
            bot.players[self.guild.id] = new
            with self.assertRaises(exceptions.CommandError):
                await command
        self.assertEqual(self.queue_of(new), ["B"])

    async def test_channel_where_the_bot_can_not_write(self) -> None:
        """Slash commands work there, but messages and typing do not."""
        bot: Any = self.bot
        bot.downloader.extract_info = AsyncMock(return_value=make_info("B"))
        refuse = AsyncMock(
            side_effect=discord.Forbidden(MagicMock(status=403), "missing access")
        )
        player = self.make_player("A")
        inter = make_interaction(self.bot, self.user, self.guild, {"values": ["0"]})
        inter.channel.typing = refuse
        inter.message = AsyncMock(spec=discord.Message, edit=refuse)
        args = (self.guild, self.user, self.bot.permissions.for_user(self.user))

        for name in ("play", "stream"):
            command = self.bot.tree.get_command(name)
            await command.callback(inter, "https://example.com/B")
        view = SearchView(bot, player, [make_info("B")], inter.channel, *args, "song")
        await view._scheduled_task(view.result_select, inter)
        self.assertTrue(view.is_finished())
        self.assertEqual(self.queue_of(player), ["B", "B", "B"])

    async def test_queue_view_follows_a_shorter_queue(self) -> None:
        self.bot.config.queue_length = 1
        player = self.make_player("now", "A", "B", "C", "D")
        view = QueueView(self.bot, player, page=2, pages_total=4)
        for _ in range(2):
            player.playlist.entries.pop()
        inter = make_interaction(self.bot, self.user, self.guild, {})
        await view._scheduled_task(view.next_btn, inter)
        self.assertIn("**B**", inter.sent[0])
        self.assertIn("Page **2** of **2**", inter.sent[0])

    async def test_queue_view_uses_the_current_player(self) -> None:
        """A reconnect makes a new player with the same songs."""
        old_player = self.make_player("now", "A")
        view = QueueView(self.bot, old_player, page=0, pages_total=1)
        old_player.kill()
        self.make_player("now", "A")
        inter = make_interaction(self.bot, self.user, self.guild, {})
        await view._scheduled_task(view.next_btn, inter)
        self.assertIn("**A**", inter.sent[0])

    async def test_only_the_last_now_playing_view_is_kept(self) -> None:
        player = self.make_player("A")
        old = await NowPlayingView.replace_last(self.bot, player)
        old.message = AsyncMock(spec=discord.Message)
        new = await NowPlayingView.replace_last(self.bot, player)
        self.assertTrue(old.is_finished())
        old.message.edit.assert_awaited_once_with(view=None)
        self.assertFalse(new.is_finished())

    async def test_now_playing_message_can_be_changed_later(self) -> None:
        """Discord refuses to change an answer after 15 minutes."""
        self.make_player("A")
        data = self.bot.server_data[self.guild.id]
        error = discord.Forbidden(MagicMock(status=403), "missing access")
        answer = AsyncMock(spec=discord.InteractionMessage)
        message = AsyncMock(spec=discord.Message)
        for result, expected in ((message, message), (error, answer)):
            answer.fetch.side_effect = [result]
            inter = make_interaction(self.bot, self.user, self.guild, {})
            inter.original_response.return_value = answer
            await self.bot.tree.get_command("nowplaying").callback(inter)
            self.assertIs(data.last_np_msg, expected)
            self.assertIs(data.last_np_view.message, expected)

    async def test_repeat_button_shows_the_state(self) -> None:
        player = self.make_player("A")
        for player.repeatsong in (True, False):
            style = NowPlayingView(self.bot, player).repeat_btn.style
            self.assertEqual(style is discord.ButtonStyle.blurple, player.repeatsong)

    async def test_volume_command_changes_the_buttons(self) -> None:
        player = self.make_player("A")
        view = await NowPlayingView.replace_last(self.bot, player)
        view.message = AsyncMock(spec=discord.Message)
        data = self.bot.server_data[self.guild.id]
        await self.bot.cmd_volume(data, player, "40")
        await asyncio.sleep(0)
        view.message.edit.assert_awaited_once_with(view=view)
        self.assertEqual(view.volume_up_btn.label, "40%")


def all_buttons(view: NowPlayingView) -> List[Any]:
    """The buttons of both rows. Only one row is visible at a time."""
    buttons = list(view.children)
    view._shows_more = not view._shows_more
    view._show_row()
    return buttons + [b for b in view.children if b not in buttons]


class ButtonTest(BotTestCase):
    async def press(self, view: Any, button: Any, user: Any) -> Any:
        inter = make_interaction(self.bot, user, self.guild, {})
        await view._scheduled_task(button, inter)
        return inter

    async def test_skip_button_counts_votes(self) -> None:
        player = self.make_player("A", "B")
        self.bot.config.skips_required = 2
        self.bot.config.skip_ratio_required = 1.0
        view = NowPlayingView(self.bot, player)
        await self.press(view, view.skip_btn, self.user)
        self.assertEqual(player.current_entry.title, "A")
        await self.press(view, view.skip_btn, self.owner)
        self.assertIsNone(player.current_entry)

    async def test_seek_buttons(self) -> None:
        player = self.make_running_player("A", "B")  # it played 5 of 100 seconds.
        view = NowPlayingView(self.bot, player)
        back, forward = view.seek_back_btn, view.seek_forward_btn
        await asyncio.gather(*(self.press(view, forward, self.user) for _ in range(3)))
        await player.wait_until_restarted()
        self.assertEqual(player.progress, 50)
        for button, start in ((back, 35), (back, 20), (back, 5), (back, 0)):
            inter = await self.press(view, button, self.user)
            self.assertEqual(inter.sent, [])
            await player.wait_until_restarted()
            self.assertEqual(player.progress, start)
        # there are no 15 seconds left.
        await self.bot.cmd_seek(None, self.guild, player, [], "90")
        inter = await self.press(view, forward, self.user)
        self.assertEqual(
            inter.sent, ["I can't go to `+15`. The song is at `01:30 / 01:40`."]
        )
        self.assertEqual(player.current_entry.title, "A")

    async def test_log_shows_buttons_and_no_restarts(self) -> None:
        bot: Any = self.bot
        bot.config.leave_player_inactive_for = 60
        player = self.make_running_player("A")
        view = NowPlayingView(bot, player)
        buttons = (view.seek_forward_btn, view.volume_down_btn, view.more_btn)
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, logging.CRITICAL)
        with self.assertLogs("musicbot", logging.INFO) as logs:
            for button in buttons:
                await self.press(view, button, self.user)
                await player.wait_until_restarted()
                await asyncio.sleep(0.05)
        user = f"{self.user.id}/{self.user}"
        self.assertEqual(
            [record.getMessage() for record in logs.records],
            [
                f"Button from {user}: {b}"
                for b in ("seek +15", "volume -5", "nowplaying ⋯")
            ],
        )

    async def test_seek_buttons_while_paused(self) -> None:
        player = self.make_running_player("A")
        await self.bot.cmd_seek(None, self.guild, player, [], "20")
        await player.wait_until_restarted()
        player.pause()
        view = NowPlayingView(self.bot, player)
        for _ in range(2):
            await self.press(view, view.seek_forward_btn, self.user)
        self.assertTrue(player.is_paused)
        self.assertEqual(player.progress, 50)

    async def test_volume_buttons(self) -> None:
        player = self.make_running_player("A")
        view = NowPlayingView(self.bot, player)
        for volume, button, result in (
            (0.50, view.volume_up_btn, 0.55),
            (0.50, view.volume_down_btn, 0.45),
            (0.98, view.volume_up_btn, 1.0),
            (1.0, view.volume_up_btn, 1.0),
            (0.03, view.volume_down_btn, 0.01),
        ):
            player.volume = volume
            inter = await self.press(view, button, self.user)
            self.assertEqual((player.volume, inter.sent), (result, []))
            await player.wait_until_restarted()
        self.assertEqual(player.current_entry.title, "A")

    async def test_buttons_are_always_in_one_row(self) -> None:
        player = self.make_player("A")
        view = NowPlayingView(self.bot, player)
        store = ViewStore(MagicMock())
        volume = f"{round(player.volume * 100)}%"
        main, more = ["⏪", "⏸️", "⏩", "⏭️", "⋯"], ["🔁", "🔉", f"🔊 {volume}", "⋯"]
        for expected in (main, more, main):
            store.add_view(view, 1)
            rows = [row["components"] for row in view.to_components()]
            self.assertEqual(len(rows), 1)
            shown = [
                " ".join(filter(None, (b.get("emoji", {}).get("name"), b.get("label"))))
                for b in rows[0]
            ]
            self.assertEqual(shown, expected)
            # only the visible buttons are kept, and none after the song.
            self.assertEqual(len(store._views[1]), len(expected))
            await self.press(view, view.more_btn, self.user)
        store.add_view(view, 1)
        view.stop()
        self.assertEqual(store._views, {})

    async def test_only_listeners_can_switch_the_buttons(self) -> None:
        view = NowPlayingView(self.bot, self.make_player("A"))
        not_in_voice = make_member(3)
        not_in_voice.voice = None
        await self.press(view, view.more_btn, not_in_voice)
        self.assertIn(view.skip_btn, view.children)

    async def test_repeat_button_replaces_queue_repeat(self) -> None:
        player = self.make_player("A", "B")
        player.loopqueue = True
        view = NowPlayingView(self.bot, player)
        for repeats in (True, False):
            await self.press(view, view.repeat_btn, self.user)
            self.assertEqual((player.repeatsong, player.loopqueue), (repeats, False))

    async def test_buttons_use_the_current_player(self) -> None:
        """A reconnect makes a new player and goes on with the same song."""
        old_player = self.make_player("A")
        view = NowPlayingView(self.bot, old_player)
        old_player.kill()
        player = self.make_player("A")
        await self.press(view, view.pause_resume_btn, self.user)
        self.assertTrue(player.is_paused)
        group = self.bot.permissions.for_user(self.user)
        group.command_blacklist = {"resume"}
        await self.press(view, view.pause_resume_btn, self.user)
        self.assertTrue(player.is_paused)
        group.command_blacklist = set()
        await self.press(view, view.repeat_btn, self.user)
        self.assertTrue(player.repeatsong)
        player.repeatsong = False
        await self.press(view, view.skip_btn, self.owner)
        self.assertIsNone(player.current_entry)

    async def test_buttons_do_not_summon_the_bot(self) -> None:
        view = NowPlayingView(self.bot, self.make_player("A"))
        self.bot.players.clear()
        with patch.object(self.bot, "get_player", AsyncMock()) as get_player:
            for button in all_buttons(view):
                inter = await self.press(view, button, self.owner)
                self.assertEqual(
                    inter.sent, ["Nothing is playing. Add a song with `/play`."]
                )
        get_player.assert_not_called()

    async def test_buttons_check_permissions(self) -> None:
        player = self.make_player("A", "B")
        view = NowPlayingView(self.bot, player)
        group = self.bot.permissions.for_user(self.user)
        group.command_blacklist = {"pause", "repeat", "seek", "skip", "volume"}
        volume, song = player.volume, player.current_entry
        for button in all_buttons(view):
            await self.press(view, button, self.user)
        self.assertEqual((player.volume, player.current_entry), (volume, song))
        self.assertTrue(player.is_playing)
        self.assertFalse(player.repeatsong)

        not_in_voice = make_member(3)
        not_in_voice.voice = None
        group.command_blacklist = set()
        await self.press(view, view.pause_resume_btn, not_in_voice)
        self.assertTrue(player.is_playing)


if __name__ == "__main__":
    unittest.main()
