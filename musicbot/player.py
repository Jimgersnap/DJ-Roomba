import asyncio
import json
import logging
import tempfile
import time
from enum import Enum
from typing import IO, TYPE_CHECKING, Any, Dict, List, Optional, Union

from discord import (
    AudioSource,
    FFmpegOpusAudio,
    FFmpegPCMAudio,
    PCMVolumeTransformer,
    VoiceClient,
)

from .constants import MUSICBOT_VOICE_MAX_KBITRATE
from .constructs import Serializable, Serializer, SkipState
from .entry import LocalFilePlaylistEntry, StreamPlaylistEntry, URLPlaylistEntry
from .exceptions import FFmpegError
from .lib.event_emitter import EventEmitter
from .utils import format_song_duration

if TYPE_CHECKING:
    from .bot import MusicBot
    from .playlist import Playlist

# Type alias
EntryTypes = Union[URLPlaylistEntry, StreamPlaylistEntry, LocalFilePlaylistEntry]
FFmpegSources = Union[PCMVolumeTransformer[FFmpegPCMAudio], FFmpegOpusAudio]

log = logging.getLogger(__name__)

RESTART_TIMEOUT: float = 5.0  # seconds


class MusicPlayerState(Enum):
    STOPPED = 0  # When the player isn't playing anything
    PLAYING = 1  # The player is actively playing music.
    PAUSED = 2  # The player is paused on a song.
    DEAD = 4  # The player has been killed.

    def __str__(self) -> str:
        return self.name


class SourcePlaybackCounter(AudioSource):
    def __init__(
        self,
        source: FFmpegSources,
        start_time: float = 0,
        playback_speed: float = 1.0,
    ) -> None:
        """
        Manage playback source and attempt to count progress frames used
        to measure playback progress.

        :param: start_time:  A time in seconds that was used in ffmpeg -ss flag.
        """
        # NOTE: PCMVolumeTransformer will let you set any crazy value.
        # But internally it limits between 0 and 2.0.
        self._source = source
        self._num_reads: int = 0
        self._start_time: float = start_time
        self._playback_speed: float = playback_speed
        self._is_opus_audio: bool = isinstance(source, FFmpegOpusAudio)
        # True if the source ended by itself without giving any audio.
        # That is normal after a jump to the very end, so it's not set for those.
        self.is_broken: bool = False

    def is_opus(self) -> bool:
        return self._is_opus_audio

    def read(self) -> bytes:
        res = self._source.read()
        if res:
            self._num_reads += 1
        elif not self._num_reads and not self._start_time:
            self.is_broken = True
        return res

    def cleanup(self) -> None:
        log.noise(  # type: ignore[attr-defined]
            "Cleanup got called on the audio source:  %r", self
        )
        self._source.cleanup()

    def jump_to(self, start_time: float) -> None:
        """Count from `start_time` on, for a song that continues there later."""
        self._start_time = start_time
        self._num_reads = 0

    @property
    def session_progress(self) -> float:
        """
        Like progress but only counts frames from this session.
        Adjusts the estimated time by playback speed.
        """
        return (self._num_reads * 0.02) * self._playback_speed

    @property
    def progress(self) -> float:
        """Get an approximate playback progress time."""
        return self._start_time + self.session_progress


class MusicPlayer(EventEmitter, Serializable):
    def __init__(
        self,
        bot: "MusicBot",
        voice_client: VoiceClient,
        playlist: "Playlist",
    ):
        """
        Manage a MusicPlayer with all its bits and bolts.

        :param: bot:  A MusicBot discord client instance.
        :param: voice_client:  a discord.VoiceClient object used for playback.
        :param: playlist:  a collection of playable entries to be played.
        """
        super().__init__()
        self.bot: MusicBot = bot
        self.loop: asyncio.AbstractEventLoop = bot.loop
        self.loopqueue: bool = False
        self.repeatsong: bool = False
        self.voice_client: VoiceClient = voice_client
        self.playlist: Playlist = playlist
        self.autoplaylist: List[str] = []
        self.autoplaylist_failures: int = 0  # songs in a row that didn't play.
        self.state: MusicPlayerState = MusicPlayerState.STOPPED
        self.skip_state: SkipState = SkipState()
        self.karaoke_mode: bool = False
        self.guild_or_net_unavailable: bool = False
        self.paused_auto: bool = False
        self.paused_outage: bool = False
        self.waits_for_voice: bool = False

        self._volume = bot.config.default_volume
        # True if the settings of a paused song were changed.
        self._restart_on_resume: bool = False
        self._play_lock = asyncio.Lock()
        # Not set while restart_song() stops the song and starts it again.
        self._restarted = asyncio.Event()
        self._restarted.set()
        self._restarted_entry: Optional[EntryTypes] = None
        self._current_player: Optional[VoiceClient] = None
        self._current_entry: Optional[EntryTypes] = None
        self._entry_up_next: Optional[EntryTypes] = None

        self._source: Optional[SourcePlaybackCounter] = None

        self.playlist.on("entry-added", self.on_entry_added)
        self.playlist.on("entry-failed", self.on_entry_failed)

    @property
    def volume(self) -> float:
        """Get the volume level as last set by config or command."""
        return self._volume

    @volume.setter
    def volume(self, value: float) -> None:
        """
        Set volume to the given `value` and immediately apply it to any
        active playback source.
        """
        self._volume = value
        if self._source:
            if isinstance(self._source._source, PCMVolumeTransformer):
                self._source._source.volume = value
            # if isinstance(self._source._source, FFmpegOpusAudio):

    def on_entry_added(
        self, playlist: "Playlist", entry: EntryTypes, defer_serialize: bool = False
    ) -> None:
        """
        Event dispatched by Playlist when an entry is added to the queue.
        """
        self.emit(
            "entry-added",
            player=self,
            playlist=playlist,
            entry=entry,
            defer_serialize=defer_serialize,
        )

    def on_entry_failed(self, entry: EntryTypes, error: Exception) -> None:
        """
        Event dispatched by Playlist when an entry failed to ready or play.
        """
        self.emit("error", player=self, entry=entry, ex=error)

    def skip(self) -> None:
        """Skip the current playing entry but just killing playback."""
        log.noise(  # type: ignore[attr-defined]
            "MusicPlayer.skip() is called:  %s", repr(self)
        )
        self._kill_current_player()

    def restart_song(self, start_time: Optional[float] = None) -> None:
        """
        Start the current song again with the settings of now.
        It continues where it is, unless `start_time` is given.
        A paused song stays paused, and does this in resume().
        """
        entry = self._current_entry
        if entry is None or self.is_restarting:
            return
        if self.is_paused and self._source:
            if start_time is not None:
                self._source.jump_to(start_time)
            self._restart_on_resume = True
            return
        if isinstance(entry, (URLPlaylistEntry, LocalFilePlaylistEntry)):
            entry.set_start_time(self.progress if start_time is None else start_time)
        self.playlist.insert_entry_at_index(0, entry)
        # it has not ended, so it does not belong in the history yet.
        self.bot.server_data[self.voice_client.guild.id].current_playing_url = ""
        self._restarted.clear()
        self._restarted_entry = entry
        self.skip()

    @property
    def is_restarting(self) -> bool:
        """True while a song stops only to go on at another time or volume."""
        return not self._restarted.is_set()

    async def wait_until_restarted(self) -> None:
        """
        Wait until a restarted song plays again, so the next change can use its time.
        Without a voice connection that can take long, so this gives up after a while.
        """
        end = self.loop.time() + RESTART_TIMEOUT
        # someone else who waited may have restarted it again.
        while self.is_restarting and self.loop.time() < end:
            try:
                await asyncio.wait_for(self._restarted.wait(), end - self.loop.time())
            except asyncio.TimeoutError:
                pass

    def stop(self) -> None:
        """
        Immediately halt playback, killing current player source, setting
        state to stopped and emitting an event.
        """
        log.noise(  # type: ignore[attr-defined]
            "MusicPlayer.stop() is called:  %s", repr(self)
        )
        self.state = MusicPlayerState.STOPPED
        self._kill_current_player()

        self.emit("stop", player=self)

    def resume(self) -> None:
        """
        Resume the player audio playback if it was paused and we have a
        VoiceClient playback source.
        If MusicPlayer was paused but the VoiceClient player is missing,
        do something odd and set state to playing but kill the player...
        """
        if self.guild_or_net_unavailable:
            log.warning("Guild or network unavailable, cannot resume playback.")
            return

        log.noise(  # type: ignore[attr-defined]
            "MusicPlayer.resume() is called:  %s", repr(self)
        )
        # a later pause by a user must not end when listeners return.
        self.paused_auto = False
        if self.is_paused and self._current_player:
            self.state = MusicPlayerState.PLAYING
            if self._restart_on_resume:
                self.restart_song()
                return
            self._current_player.resume()
            self.emit("resume", player=self, entry=self.current_entry)
            return

        if self.is_paused and not self._current_player:
            self.state = MusicPlayerState.PLAYING
            self._kill_current_player()
            return

        raise ValueError(f"Cannot resume playback from state {self.state}")

    def pause(self) -> None:
        """
        Suspend player audio playback and emit an event, if the player was playing.
        """
        log.noise(  # type: ignore[attr-defined]
            "MusicPlayer.pause() is called:  %s", repr(self)
        )
        if self.is_playing:
            self.state = MusicPlayerState.PAUSED

            if self._current_player:
                self._current_player.pause()

            self.emit("pause", player=self, entry=self.current_entry)
            return

        if self.is_paused:
            return

        raise ValueError(f"Cannot pause a MusicPlayer in state {self.state}")

    def begin_outage(self) -> None:
        """Pause and refuse to play until end_outage() is called."""
        if self.is_playing:
            log.info("Pausing player until it is available again:  %r", self)
            self.pause()
            self.paused_outage = True
        self.guild_or_net_unavailable = True

    def end_outage(self) -> None:
        """Allow playback again, and resume it if the outage paused it."""
        self.guild_or_net_unavailable = False
        if self.paused_outage and self.is_paused:
            log.info("Resuming player after an outage:  %r", self)
            self.resume()
        elif self.is_stopped and self.playlist.entries:
            log.info("Starting the queue after an outage:  %r", self)
            self.play()
        self.paused_outage = False

    def kill(self) -> None:
        """
        Set the state of the bot to Dead, clear all events and playlists,
        then kill the current VoiceClient source player.
        """
        log.noise(  # type: ignore[attr-defined]
            "MusicPlayer.kill() is called:  %s", repr(self)
        )
        self.state = MusicPlayerState.DEAD
        self._restarted.set()
        self.playlist.clear()
        self._events.clear()
        self._kill_current_player()

    def _playback_finished(self, error: Optional[Exception] = None) -> None:
        """
        Event fired by discord.VoiceClient after playback has finished
        or when playback stops due to an error.
        This function is responsible tidying the queue post-playback,
        propagating player error or finished-playing events, and
        triggering the media file cleanup task.

        :param: error:  An exception, if any, raised by playback.
        """
        entry = self._current_entry
        if entry is None:
            log.debug("Playback finished, but _current_entry is None.")
            return
        if not self.is_restarting:
            log.info(
                "Song ended after %(time)s in %(guild)s:  %(title)s",
                {
                    "time": format_song_duration(self.progress),
                    "guild": self.voice_client.guild.name,
                    "title": entry.title,
                },
            )

        # commands like seek and volume put the entry back before they skip.
        # a broken song would only fail again, as fast as it can.
        if entry in self.playlist.entries or (self._source and self._source.is_broken):
            pass
        elif self.repeatsong or self.loopqueue:
            # seek or a restart may have started it in the middle.
            if not isinstance(entry, StreamPlaylistEntry):
                entry.set_start_time(0)
            if self.repeatsong:
                self.playlist.entries.appendleft(entry)
            else:
                self.playlist.entries.append(entry)

        # TODO: investigate if this is cruft code or not.
        if self._current_player:
            if hasattr(self._current_player, "after"):
                self._current_player.after = None
            self._kill_current_player()

        self._current_entry = None
        self._source = None
        self.stop()

        # delete the file after use, even if it could not be played.
        if not self.bot.config.save_videos:
            self.bot.create_task(
                self._handle_file_cleanup(entry), name="MB_CacheCleanup"
            )

        # if an error was set, report it and return...
        if error:
            self.emit("error", player=self, entry=entry, ex=error)
            return

        # finally, tell the rest of MusicBot that playback is done.
        self.emit("finished-playing", player=self, entry=entry)

    def _kill_current_player(self) -> bool:
        """
        If there is a current player source, attempt to stop it, then
        say "Garbage day!" and set it to None anyway.
        """
        if self._current_player:
            try:
                self._current_player.stop()
            except OSError:
                log.noise(  # type: ignore[attr-defined]
                    "Possible Warning from kill_current_player()", exc_info=True
                )

            self._current_player = None
            return True

        return False

    def play(self, _continue: bool = False) -> None:
        """
        Immediately try to gracefully play the next entry in the queue.
        If there is already an entry, but player is paused, playback will
        resume instead of playing a new entry.
        If the player is dead, this will silently return.

        :param: _continue:  Force a player that is not dead or stopped to
            start a new playback source anyway.
        """
        log.noise(  # type: ignore[attr-defined]
            "MusicPlayer.play() is called:  %s", repr(self)
        )
        self.bot.create_task(self._play(_continue=_continue), name="MB_Play")

    @property
    def is_starting(self) -> bool:
        """True while the next song is taken from the queue, until it plays."""
        return self._play_lock.locked()

    @property
    def starting_entry(self) -> Optional[EntryTypes]:
        """The next song, while it is not in the queue anymore but not ready yet."""
        if self.is_starting and not self._current_entry:
            return self._entry_up_next
        return None

    async def wait_until_started(self) -> None:
        """Wait until the next song plays, or until it is clear that it can't."""
        async with self._play_lock:
            pass

    async def _play(self, _continue: bool = False) -> None:
        """
        Plays the next entry from the playlist, or resumes playback of the current entry if paused.
        """
        if self.is_dead:
            log.voicedebug(  # type: ignore[attr-defined]
                "MusicPlayer is dead, cannot play."
            )
            return

        if self.guild_or_net_unavailable:
            log.warning("Guild or network unavailable, cannot start playback.")
            return

        if self.is_paused and self._current_player:
            log.voicedebug(  # type: ignore[attr-defined]
                "MusicPlayer was previously paused, resuming current player."
            )
            return self.resume()

        if self._play_lock.locked():
            log.voicedebug(  # type: ignore[attr-defined]
                "MusicPlayer already locked for playback, this call is ignored."
            )
            return

        async with self._play_lock:
            if self.is_stopped or _continue:
                # Get the entry before we try to ready it, so it can be passed to error callbacks.
                entry_up_next = self._entry_up_next = self.playlist.peek()
                if entry_up_next:
                    self.emit("getting-ready", player=self, entry=entry_up_next)
                try:
                    entry = await self.playlist.get_next_entry()
                except IndexError as e:
                    log.warning("Failed to get next entry.")
                    self.emit("error", player=self, entry=entry_up_next, ex=e)
                    entry = None
                except Exception as e:  # pylint: disable=broad-exception-caught
                    log.warning("Failed to process entry for playback.")
                    self.emit("error", player=self, entry=entry_up_next, ex=e)
                    entry = None

                # If nothing left to play, transition to the stopped state.
                if not entry:
                    self._restarted.set()
                    self.stop()
                    return

                try:
                    await self._start(entry)
                except Exception as e:  # pylint: disable=broad-exception-caught
                    log.warning("Failed to start playback.")
                    self._restarted.set()
                    self._source = None
                    if not self.voice_client.is_connected():
                        # the song is fine, so keep it until we are connected.
                        self.playlist.entries.appendleft(entry)
                    elif not self.bot.config.save_videos:
                        self.bot.create_task(
                            self._handle_file_cleanup(entry), name="MB_CacheCleanup"
                        )
                    self.stop()
                    self.emit("error", player=self, entry=entry, ex=e)
                    return

                # another song may have taken its place in the queue.
                restarted = entry is self._restarted_entry
                self._restarted_entry = None
                self._restarted.set()
                self.emit("play", player=self, entry=entry, restarted=restarted)

    async def prepare_equalizer(self, entry: EntryTypes) -> None:
        """Turn the equalizer of `entry` on or off, as set for this server."""
        if isinstance(entry, StreamPlaylistEntry) or self.bot.config.use_opus_probe:
            return
        ssd = self.bot.server_data[self.voice_client.guild.id]
        await entry.set_equalizer(ssd.equalize)

    async def update_equalizer(self) -> None:
        """Use a changed equalizer setting at once, for the song that plays too."""
        await self.wait_until_started()
        entry = self._current_entry
        if entry:
            old_filters = entry.get_audio_filters()
            # this can take a few seconds, while the song goes on.
            await self.prepare_equalizer(entry)
            await self.wait_until_restarted()
            changed = entry.get_audio_filters() != old_filters
            if changed and entry is self._current_entry:
                self.restart_song()
        await self.playlist.pre_download_next(self)

    async def _start(self, entry: EntryTypes) -> None:
        """Create the FFmpeg process for `entry` and start to play it."""
        # In-case there was a player, kill it. RIP.
        self._kill_current_player()
        self._restart_on_resume = False
        await self.prepare_equalizer(entry)

        boptions = "-nostdin"
        aoptions = "-vn -sn -dn"  # "-b:a 192k"
        if isinstance(entry, (URLPlaylistEntry, LocalFilePlaylistEntry)):
            if self.bot.config.use_opus_audio:
                entry.set_audio_filter("volume", f"{self.volume:.2f}")
            # check for after-options, usually filters for speed and EQ.
            if entry.aoptions and not self.bot.config.use_opus_probe:
                aoptions += f" {entry.aoptions}"
            # check for before options, currently just -ss here.
            if entry.boptions:
                boptions += f" {entry.boptions}"
        elif (
            isinstance(entry, StreamPlaylistEntry)
            and self.bot.config.use_opus_audio
            # FFmpeg refuses to start with a filter if it only copies the audio.
            and not self.bot.config.use_opus_probe
        ):
            entry.set_audio_filter("volume", f"{self.volume:.2f}")
            aoptions += f" {entry.get_audio_filters()}"

        # This must be a real file. For anything else, discord.py starts a thread that
        # keeps a CPU core busy from the end of ffmpeg until the end of the song.
        stderr_io = tempfile.TemporaryFile(  # pylint: disable=consider-using-with
            buffering=0
        )

        if self.bot.config.use_opus_probe or self.bot.config.use_opus_audio:
            # Note: ffmpeg filters require encoding to work.
            # So copy codec will not allow speed, volume or other filters.
            if (
                self.bot.config.use_opus_probe and not entry.probed_codec
            ) or not entry.probed_bitrate:
                codec, bitrate = await FFmpegOpusAudio.probe(
                    entry.filename,
                    method="native",
                )
                log.everything(  # type: ignore[attr-defined]
                    "Probed codec and bitrate: %(name)s at %(rate)s kbps",
                    {"name": codec, "rate": bitrate},
                )
            if self.bot.config.use_opus_probe and not entry.probed_codec:
                # If the probe returned opus, libopus, or copy, copy is used.
                entry.probed_codec = codec

            if not entry.probed_bitrate:
                # the probe finds nothing for some songs and streams.
                entry.probed_bitrate = bitrate or MUSICBOT_VOICE_MAX_KBITRATE

            # Determine bitrate to use based on probe, channel setting, and bot limit.
            vc_kbitrate = self.voice_client.channel.bitrate / 1000
            kbitrate = min(vc_kbitrate, entry.probed_bitrate)
            kbitrate = min(kbitrate, MUSICBOT_VOICE_MAX_KBITRATE)
            source: FFmpegSources = FFmpegOpusAudio(
                entry.filename,
                codec=entry.probed_codec,
                bitrate=kbitrate,
                before_options=boptions,
                options=aoptions,
                stderr=stderr_io,
            )
        else:
            source = PCMVolumeTransformer(
                FFmpegPCMAudio(
                    entry.filename,
                    before_options=boptions,
                    options=aoptions,
                    stderr=stderr_io,
                ),
                self.volume,
            )

        counter = SourcePlaybackCounter(
            source,
            start_time=entry.start_time,
            playback_speed=entry.playback_speed,
        )
        self._source = counter
        log.ffmpeg(  # type: ignore[attr-defined]
            "Creating player with options: ffmpeg %(before)s -i %(input)s %(after)s",
            {"before": boptions, "input": entry.filename, "after": aoptions},
        )
        log.voicedebug(  # type: ignore[attr-defined]
            "Playing %(source)r using %(client)r",
            {"source": self._source, "client": self.voice_client},
        )
        # discord.py calls `after` from its audio thread, but events and
        # tasks may only be made from the thread of the event loop.
        self.voice_client.play(
            self._source,
            after=lambda error: self.loop.call_soon_threadsafe(
                self._playback_finished,
                error or get_ffmpeg_error(counter, stderr_io, entry.filename),
            ),
        )

        self._current_player = self.voice_client

        # I need to add ytdl hooks
        self.state = MusicPlayerState.PLAYING
        self._current_entry = entry

    async def _handle_file_cleanup(self, entry: EntryTypes) -> None:
        """
        Deletes downloads after use, when the file cache is not enabled.
        This includes the files of failed downloads and of removed songs.
        Only downloads are deleted. Local files belong to the bot owner.
        """
        if not isinstance(entry, URLPlaylistEntry):
            return

        filecache = self.bot.filecache
        in_use = filecache.get_names_in_use()
        if in_use is None:
            return  # the next cleanup looks at all files again.

        for file in filecache.get_files():
            if file.name not in in_use and filecache.delete_file(file):
                log.debug("File deleted:  %s", file)

    def __json__(self) -> Dict[str, Any]:
        return self._enclose_json(
            {
                "current_entry": {
                    "entry": self.current_entry,
                    "progress": self.progress if self.progress > 1 else None,
                },
                "entries": self.playlist,
            }
        )

    @classmethod
    def _deserialize(
        cls,
        raw_json: Dict[str, Any],
        bot: Optional["MusicBot"] = None,
        voice_client: Optional[VoiceClient] = None,
        playlist: Optional["Playlist"] = None,
        **kwargs: Any,
    ) -> "MusicPlayer":
        assert bot is not None, cls._bad("bot")
        assert voice_client is not None, cls._bad("voice_client")
        assert playlist is not None, cls._bad("playlist")

        player = cls(bot, voice_client, playlist)

        data_pl = raw_json.get("entries")
        if data_pl and data_pl.entries:
            player.playlist.entries = data_pl.entries

        current_entry_data = raw_json["current_entry"]
        if current_entry_data["entry"]:
            entry = current_entry_data["entry"]
            progress = current_entry_data["progress"]
            if progress and isinstance(
                entry, (URLPlaylistEntry, LocalFilePlaylistEntry)
            ):
                entry.set_start_time(progress)

            # Check if user disabled autoplaylist before re-adding.
            if (
                entry.from_auto_playlist and bot.config.auto_playlist
            ) or not entry.from_auto_playlist:
                player.playlist.entries.appendleft(entry)
        return player

    @classmethod
    def from_json(
        cls,
        raw_json: str,
        bot: "MusicBot",  # pylint: disable=unused-argument
        voice_client: VoiceClient,  # pylint: disable=unused-argument
        playlist: "Playlist",  # pylint: disable=unused-argument
    ) -> Optional["MusicPlayer"]:
        """
        Create a MusicPlayer instance from serialized `raw_json` string data.
        The remaining arguments are made available to the MusicPlayer
        and other serialized instances via call frame inspection.
        """
        try:
            obj = json.loads(raw_json, object_hook=Serializer.deserialize)
            if isinstance(obj, MusicPlayer):
                return obj
            log.error(
                "Deserialize returned an object that is not a MusicPlayer:  %s",
                type(obj),
            )
            return None
        except json.JSONDecodeError:
            log.exception("Failed to deserialize player")
            return None

    @property
    def current_entry(self) -> Optional[EntryTypes]:
        """Get the currently playing entry if there is one."""
        return self._current_entry

    @property
    def is_playing(self) -> bool:
        """Test if MusicPlayer is in a playing state"""
        return self.state == MusicPlayerState.PLAYING

    @property
    def is_paused(self) -> bool:
        """Test if MusicPlayer is in a paused state"""
        return self.state == MusicPlayerState.PAUSED

    @property
    def is_stopped(self) -> bool:
        """Test if MusicPlayer is in a stopped state"""
        return self.state == MusicPlayerState.STOPPED

    @property
    def is_dead(self) -> bool:
        """Test if MusicPlayer is in a dead state"""
        return self.state == MusicPlayerState.DEAD

    @property
    def progress(self) -> float:
        """
        Return a progress value for the media playback.
        """
        if self._source:
            return self._source.progress
        return 0

    @property
    def session_progress(self) -> float:
        """
        Return the estimated playback time of the current playback source.
        Like progress, but does not include any start-time if one was used.
        """
        if self._source:
            return self._source.session_progress
        return 0


def get_ffmpeg_error(
    source: SourcePlaybackCounter, stderr: IO[bytes], filename: str
) -> Optional[FFmpegError]:
    """
    Find out why ffmpeg gave no audio for `filename`, or return None if it did.
    This runs in the audio thread, where it can wait for the last messages.
    """
    for _ in range(10):
        stderr.seek(0)
        messages = stderr.read().decode("utf8", "replace").strip()
        if messages or not source.is_broken:
            break
        time.sleep(0.1)

    if messages:
        log.ffmpeg("Messages from ffmpeg:\n%s", messages)  # type: ignore[attr-defined]

    if not source.is_broken:
        return None

    # the file name can contain private paths or links.
    reason = messages.split("\n")[-1].replace(filename, "file")
    return FFmpegError(
        "FFmpeg could not play this song. %(reason)s", fmt_args={"reason": reason}
    )
