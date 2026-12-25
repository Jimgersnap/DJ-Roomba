"""Queue, repeat and stop behaviour."""

import asyncio
import threading
from unittest.mock import AsyncMock, MagicMock, patch

from .helpers import BotTestCase, FakeEntry


class PlaybackEndTest(BotTestCase):
    async def test_events_run_in_the_event_loop(self) -> None:
        """The audio thread reports the end, but only the loop may act on it."""
        self.bot.config.use_opus_audio = self.bot.config.use_opus_probe = False
        player = self.make_player()
        player.playlist.get_next_entry = AsyncMock(return_value=FakeEntry("A"))
        player.voice_client.play = MagicMock()
        fakes = {"PCMVolumeTransformer": MagicMock(), "FFmpegPCMAudio": MagicMock()}
        with patch.multiple("musicbot.player", Thread=MagicMock(), **fakes):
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
