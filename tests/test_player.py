"""Queue, repeat and stop behaviour."""

from .helpers import BotTestCase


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

    async def test_stop_clears_everything(self) -> None:
        for mode in ("repeatsong", "loopqueue"):
            with self.subTest(mode=mode):
                player = self.make_player("A", "B")
                setattr(player, mode, True)
                await self.bot.cmd_stop(None, player, self.user)
                self.assertEqual(self.queue_of(player), [])
                self.assertIsNone(player.current_entry)
