import asyncio
import inspect
import json
import logging
import math
import os
import pathlib
import random
import re
import shutil
import signal
import socket
import ssl
import sys
import time
import traceback
import uuid
from collections import defaultdict, deque
from io import BytesIO, StringIO
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    DefaultDict,
    Dict,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)

import aiohttp
import certifi
import discord
import yt_dlp as youtube_dl  # type: ignore[import-untyped]

from update import check_bot_updates, get_bot_branch

from . import downloader, exceptions, write_path
from .aliases import Aliases, AliasesDefault
from .autoplaylist import AutoPlaylist, AutoPlaylistManager
from .config import STARTUP_OPTIONS, Config, ConfigDefaults
from .constants import (
    DATA_FILE_SERVERS,
    DATA_GUILD_FILE_CUR_SONG,
    DATA_GUILD_FILE_QUEUE,
    DEFAULT_BOT_ICON,
    DEFAULT_BOT_NAME,
    DEFAULT_FOOTER_TEXT,
    DEFAULT_I18N_DIR,
    DEFAULT_OWNER_GROUP_NAME,
    DEFAULT_PERMS_GROUP_NAME,
    DEFAULT_PING_HTTP_URI,
    DEFAULT_PING_SLEEP,
    DEFAULT_PING_TARGET,
    DEFAULT_PING_TIMEOUT,
    DISCORD_EMBED_TITLE_LIMIT,
    DISCORD_MSG_CHAR_LIMIT,
    EMOJI_CHECK_MARK_BUTTON,
    EMOJI_CROSS_MARK_BUTTON,
    EMOJI_NEXT_ICON,
    EMOJI_PREV_ICON,
    EMOJI_RESTART_FULL,
    EMOJI_RESTART_SOFT,
    EMOJI_STOP_SIGN,
    EMOJI_UPDATE_ALL,
    EMOJI_UPDATE_GIT,
    EMOJI_UPDATE_PIP,
    EXAMPLE_OPTIONS_FILE,
    FALLBACK_PING_SLEEP,
    FALLBACK_PING_TIMEOUT,
    LEAVE_MESSAGE_DELAY,
    MUSICBOT_USER_AGENT_AIOHTTP,
    MUSICBOT_VOICE_MAX_KBITRATE,
    READY_MESSAGE_DELAY,
)
from .constants import VERSION as BOTVERSION
from .constants import (
    VOICE_CLIENT_MAX_RETRY_CONNECT,
    VOICE_CLIENT_RECONNECT_TIMEOUT,
)
from .constructs import ErrorResponse, GuildSpecificData, MusicBotResponse, Response
from .entry import LocalFilePlaylistEntry, StreamPlaylistEntry, URLPlaylistEntry
from .filecache import AudioFileCache
from .i18n import _D, _L, _Dd, get_language
from .logs import muffle_discord_console_log, mute_discord_console_log
from .opus_loader import load_opus_lib
from .permissions import PermissionGroup, Permissions, PermissionsDefaults
from .player import MusicPlayer
from .playlist import Playlist
from .spotify import Spotify
from .utils import (
    _func_,
    check_extractor,
    command_helper,
    count_members_in_voice,
    dev_only,
    format_size_from_bytes,
    format_song_duration,
    format_time_to_seconds,
    is_empty_voice_channel,
    is_time,
    lookup_status,
    mentions_to_ids,
    owner_only,
    slugify,
    write_file,
)

# optional imports
try:
    import objgraph
except ImportError:
    objgraph = None  # type: ignore[assignment]


if TYPE_CHECKING:
    from collections.abc import Coroutine
    from contextvars import Context as CtxVars

# Type aliases
ExitSignals = Union[None, exceptions.RestartSignal, exceptions.TerminateSignal]
# Channels that MusicBot Can message.
MessageableChannel = Union[
    discord.VoiceChannel,
    discord.StageChannel,
    discord.TextChannel,
    discord.Thread,
    discord.DMChannel,
    discord.GroupChannel,
    discord.PartialMessageable,
]
GuildMessageableChannels = Union[
    discord.TextChannel,
    discord.Thread,
    discord.VoiceChannel,
    discord.StageChannel,
]
# Voice Channels that MusicBot Can connect to.
VoiceableChannel = Union[
    discord.VoiceChannel,
    discord.StageChannel,
]
MessageAuthor = Union[
    discord.User,
    discord.Member,
]
UserMentions = List[Union[discord.Member, discord.User]]
EntryTypes = Union[URLPlaylistEntry, StreamPlaylistEntry, LocalFilePlaylistEntry]
CommandResponse = Union[None, MusicBotResponse, Response, ErrorResponse]

log = logging.getLogger(__name__)

# Only these commands bring the bot to the channel of a user with SummonNoVoice.
SONG_ADDING_COMMANDS = (
    "play",
    "playnext",
    "playnow",
    "shuffleplay",
    "stream",
    "search",
)

# Stop looking for an auto playlist song after this many failures in a row.
MAX_AUTOPLAYLIST_FAILURES = 3

# Set up discord permissions needed by the bot. Used in auth/invite links.
# We could use the bitmask to save lines, but this documents which perms are needed.
# Bitmask:  4365610048
discord_bot_perms = discord.Permissions()
discord_bot_perms.change_nickname = True
discord_bot_perms.view_channel = True
discord_bot_perms.send_messages = True
discord_bot_perms.manage_messages = True
discord_bot_perms.embed_links = True
discord_bot_perms.attach_files = True
discord_bot_perms.read_message_history = True
discord_bot_perms.use_external_emojis = True
discord_bot_perms.add_reactions = True
discord_bot_perms.connect = True
discord_bot_perms.speak = True
discord_bot_perms.request_to_speak = True


# TODO:  add support for local file playback via indexed data.
#  --  Using tinytag to extract meta data from files and index it.


class MusicBot(discord.Client):
    def __init__(
        self,
        config_file: Optional[pathlib.Path] = None,
        perms_file: Optional[pathlib.Path] = None,
        aliases_file: Optional[pathlib.Path] = None,
        use_certifi: bool = False,
    ) -> None:
        log.info("Initializing DJ-Roomba %s", BOTVERSION)
        load_opus_lib()

        if config_file is None:
            self._config_file = ConfigDefaults.options_file
        else:
            self._config_file = config_file

        if perms_file is None:
            self._perms_file = PermissionsDefaults.perms_file
        else:
            self._perms_file = perms_file

        if aliases_file is None:
            aliases_file = AliasesDefault.aliases_file

        self.use_certifi: bool = use_certifi
        self.exit_signal: ExitSignals = None
        self._init_time: float = time.time()
        self._os_signal: Optional[signal.Signals] = None
        self._ping_peer_addr: str = ""
        self._ping_use_http: bool = False
        self.network_outage: bool = False
        self.on_ready_count: int = 0
        self.init_ok: bool = False
        self.logout_called: bool = False
        self.cached_app_info: Optional[discord.AppInfo] = None
        self.last_status: Optional[Tuple[discord.Status, str]] = None
        self.players: Dict[int, MusicPlayer] = {}
        self.task_pool: Set[asyncio.Task[Any]] = set()
        # messages that will be deleted later, or when the bot shuts down.
        self.expiring_messages: Set[discord.Message] = set()

        try:
            self.config = Config(self._config_file)
        except exceptions.RetryConfigException:
            self.config = Config(self._config_file)

        self.permissions = Permissions(self._perms_file)
        # Set the owner ID in case it wasn't auto...
        self.permissions.set_owner_id(self.config.owner_id)

        # get a list of natural command names.
        nat_cmds = [x.replace("cmd_", "") for x in dir(self) if x.startswith("cmd_")]
        # always load the aliases file, as UseAlias can be turned on later.
        self.aliases = Aliases(aliases_file, nat_cmds)

        self.playlist_mgr = AutoPlaylistManager(self)

        self.aiolocks: DefaultDict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.filecache = AudioFileCache(self)
        self.downloader = downloader.Downloader(self)

        # Factory function for server specific data objects.
        def server_factory() -> GuildSpecificData:
            return GuildSpecificData(self)

        # defaultdict lets us on-demand create GuildSpecificData.
        self.server_data: DefaultDict[int, GuildSpecificData] = defaultdict(
            server_factory
        )

        self.spotify: Optional[Spotify] = None
        self.session: Optional[aiohttp.ClientSession] = None

        intents = discord.Intents.all()
        intents.typing = False
        intents.presences = False
        # texts like song titles must not notify everyone.
        mentions = discord.AllowedMentions(everyone=False, roles=False)
        super().__init__(intents=intents, allowed_mentions=mentions)

        from musicbot.slash import GatedCommandTree, setup as slash_setup

        self.tree = GatedCommandTree(self)
        slash_setup(self)

    def create_task(
        self,
        coro: "Coroutine[Any, Any, Any]",
        *,
        name: Optional[str] = None,
        ctx: Optional["CtxVars"] = None,
    ) -> None:
        """
        Same as asyncio.create_task() but manages the task reference.
        This prevents garbage collection of tasks until they are finished.
        """
        if not self.loop:
            log.error("Loop is closed, cannot create task for: %r", coro)
            return

        t = self.loop.create_task(coro, name=name, context=ctx)
        self.task_pool.add(t)

        def discard_task(task: asyncio.Task[Any]) -> None:
            """Clean up the spawned task and handle its exceptions."""
            self.task_pool.discard(task)
            if task.cancelled():
                return
            ex = task.exception()
            if ex:
                if log.getEffectiveLevel() <= logging.DEBUG:
                    log.exception(
                        "Unhandled exception for task:  %r", task, exc_info=ex
                    )
                else:
                    log.error(
                        "Unhandled exception for task:  %(task)r  --  %(raw_error)s",
                        {"task": task, "raw_error": str(ex)},
                    )

        t.add_done_callback(discard_task)

    async def login(self, token: str) -> None:
        """Log in to Discord, with the certificates of certifi if needed."""
        if self.use_certifi:
            # discord.py uses this connector for all of its requests.
            ssl_ctx = ssl.create_default_context(cafile=certifi.where())
            self.http.connector = aiohttp.TCPConnector(ssl=ssl_ctx)
        await super().login(token)

    async def setup_hook(self) -> None:
        """async init phase that is called by d.py after login."""
        if self.config.enable_queue_history_global:
            await self.playlist_mgr.global_history.load()

        # TODO: testing is needed to see if this would be required.
        # See also:  https://github.com/aio-libs/aiohttp/discussions/6044
        # aiohttp version must be at least 3.8.0 for the following to potentially work.
        # Python 3.11+ might also be a requirement if CPython does not support start_tls.
        # setattr(asyncio.sslproto._SSLProtocolTransport, "_start_tls_compatible", True)

        self.http.user_agent = MUSICBOT_USER_AGENT_AIOHTTP
        self.session = aiohttp.ClientSession(
            headers={"User-Agent": self.http.user_agent},
            connector=self.http.connector if self.use_certifi else None,
        )

        if self.config.spotify_enabled:
            try:
                self.spotify = Spotify(
                    self.config.spotify_clientid,
                    self.config.spotify_clientsecret,
                    aiosession=self.session,
                    loop=self.loop,
                )
                if not await self.spotify.has_token():
                    log.warning("Spotify did not provide us with a token. Disabling.")
                    self.config.spotify_enabled = False
                else:
                    log.info(
                        "Authenticated with Spotify successfully using client ID and secret."
                    )
            except exceptions.SpotifyError as e:
                log.warning(
                    "Could not start Spotify client. Is your client ID and secret correct? Details: %s. Continuing anyway in 5 seconds...",
                    e.message % e.fmt_args,
                )
                self.config.spotify_enabled = False
                time.sleep(5)  # make sure they see the problem
        else:
            log.warning(
                "Your config does not have Spotify app credentials. Spotify support will not be available."
            )
            self.config.spotify_enabled = False

        log.info("Initialized, now connecting to discord.")
        # this creates an output similar to a progress indicator.
        muffle_discord_console_log()
        self.create_task(self._test_network(), name="MB_PingTest")

    async def _test_network(self) -> None:
        """
        A self looping method that tests network connectivity.
        This will call to the systems ping command and use its return status.
        """
        if not self.config.enable_network_checker:
            log.debug("Network ping test is disabled via config.")
            return

        if self.logout_called:
            log.noise("Network ping test is closing down.")  # type: ignore[attr-defined]
            return

        # Resolve the given target to speed up pings.
        ping_target = self._ping_peer_addr
        if not self._ping_peer_addr:
            try:
                ai = socket.getaddrinfo(DEFAULT_PING_TARGET, 80)
                self._ping_peer_addr = str(ai[0][4][0])
                ping_target = self._ping_peer_addr
            except OSError:
                log.warning("Could not resolve ping target.")
                ping_target = DEFAULT_PING_TARGET

        # Make a ping test using sys ping command or http request.
        if self._ping_use_http:
            ping_status = await self._test_network_via_http(ping_target)
        else:
            ping_status = await self._test_network_via_ping(ping_target)
            if self._ping_use_http:
                ping_status = await self._test_network_via_http(ping_target)

        # Ping success, network up.
        if ping_status == 0:
            if self.network_outage:
                self.on_network_up()
            self.network_outage = False

        # Ping failed, network down.
        else:
            if not self.network_outage:
                self.on_network_down()
            self.network_outage = True

        # Sleep before next ping.
        try:
            if not self._ping_use_http:
                await asyncio.sleep(DEFAULT_PING_SLEEP)
            else:
                await asyncio.sleep(FALLBACK_PING_SLEEP)
        except asyncio.exceptions.CancelledError:
            log.noise("Network ping test cancelled.")  # type: ignore[attr-defined]
            return

        # set up the next ping task if possible.
        if not self.logout_called:
            self.create_task(self._test_network(), name="MB_PingTest")

    async def _test_network_via_http(self, ping_target: str) -> int:
        """
        This method is used as a fall-back if system ping commands are not available.
        It will make use of current aiohttp session to make a HEAD request for the
        given `ping_target` and a file defined by DEFAULT_PING_HTTP_URI.
        """
        if not self.session:
            log.warning("Network testing via HTTP does not have a session to borrow.")
            # As we cannot test it, assume network is up.
            return 0

        try:
            ping_host = f"http://{ping_target}{DEFAULT_PING_HTTP_URI}"
            async with self.session.head(
                ping_host,
                timeout=FALLBACK_PING_TIMEOUT,  # type: ignore[arg-type,unused-ignore]
            ):
                return 0
        except (aiohttp.ClientError, asyncio.exceptions.TimeoutError, OSError):
            return 1

    async def _test_network_via_ping(self, ping_target: str) -> int:
        """
        This method constructs a ping command to use as a system call.
        If ping cannot be found or is not permitted, the fall-back flag
        will be set by this function, and subsequent ping tests will use
        HTTP ping testing method instead.
        """
        # Make a ping call based on OS.
        if not hasattr(self, "_mb_ping_exe_path"):
            ping_path = shutil.which("ping")
            if not ping_path:
                log.warning("Could not locate `ping` executable in your environment.")
                ping_path = "ping"
            setattr(self, "_mb_ping_exe_path", ping_path)
        else:
            ping_path = getattr(self, "_mb_ping_exe_path", "ping")

        ping_cmd: List[str] = []
        if os.name == "nt":
            # Windows ping -w uses milliseconds.
            t = 1000 * DEFAULT_PING_TIMEOUT
            ping_cmd = [ping_path, "-n", "1", "-w", str(t), ping_target]
        else:
            t = DEFAULT_PING_TIMEOUT
            # the total time limit is -t on macOS, where -w is not a valid option.
            limit = "-t" if sys.platform == "darwin" else "-w"
            ping_cmd = [ping_path, "-c", "1", limit, str(t), ping_target]

        # execute the ping command.
        try:
            p = await asyncio.create_subprocess_exec(
                ping_cmd[0],
                *ping_cmd[1:],
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            ping_status = await p.wait()
        except FileNotFoundError:
            log.error(
                "DJ-Roomba could not locate a `ping` command path.  Will attempt to use HTTP ping instead."
                "\nDJ-Roomba tried the following command:   %s"
                "\nYou should enable ping in your system or container environment for best results."
                "\nAlternatively disable network checking via config.",
                " ".join(ping_cmd),
            )
            self._ping_use_http = True
            return 1
        except PermissionError:
            log.error(
                "DJ-Roomba was denied permission to execute the `ping` command.  Will attempt to use HTTP ping instead."
                "\nDJ-Roomba tried the following command:   %s"
                "\nYou should enable ping in your system or container environment for best results."
                "\nAlternatively disable network checking via config.",
                " ".join(ping_cmd),
            )
            self._ping_use_http = True
            return 1
        except OSError:
            log.error(
                "Your environment may not allow the `ping` system command.  Will attempt to use HTTP ping instead."
                "\nDJ-Roomba tried the following command:   %s"
                "\nYou should enable ping in your system or container environment for best results."
                "\nAlternatively disable network checking via config.",
                " ".join(ping_cmd),
                exc_info=self.config.debug_mode,
            )
            self._ping_use_http = True
            return 1
        return ping_status

    def on_network_up(self) -> None:
        """
        Event called by DJ-Roomba when it detects network returned from outage.
        """
        log.info("DJ-Roomba detected network is available again.")
        for player in self.players.values():
            player.end_outage()

    def on_network_down(self) -> None:
        """
        Event called by DJ-Roomba when it detects network outage.
        """
        log.info("DJ-Roomba detected a network outage.")
        for player in self.players.values():
            player.begin_outage()

    def _get_owner_member(
        self, *, server: Optional[discord.Guild] = None, voice: bool = False
    ) -> Optional[discord.Member]:
        """
        Get the discord Member object that has a user ID which matches
        the configured OwnerID.

        :param: server:  The discord Guild in which to expect the member.
        :param: voice:  Require the owner to be in a voice channel.
        """
        owner = discord.utils.find(
            lambda m: m.id == self.config.owner_id and (m.voice if voice else True),
            server.members if server else self.get_all_members(),
        )
        log.noise(  # type: ignore[attr-defined]
            "Looking for owner in guild: %(guild)s (required voice: %(required)s) and got:  %(owner)s",
            {"guild": server, "required": voice, "owner": owner},
        )
        return owner

    async def _is_member(self, guild: discord.Guild, user_id: int) -> bool:
        """
        Check if a user is in the guild, even if its member list is not loaded.
        Assumes that they are, if Discord does not give an answer.
        """
        if guild.get_member(user_id):
            return True
        try:
            await guild.fetch_member(user_id)
        except discord.NotFound:
            return False
        except discord.HTTPException:
            log.warning("Could not check the members of guild:  %s", guild.name)
        return True

    def _get_auto_join_channel(
        self, guild: discord.Guild
    ) -> Optional[VoiceableChannel]:
        """Find the channel in the given guild that is set in AutojoinChannels."""
        for ch in (*guild.voice_channels, *guild.stage_channels):
            if ch.id in self.config.autojoin_channels:
                return ch
        return None

    async def _auto_join_channels(
        self,
        from_resume: bool = False,
        guilds: Optional[List[discord.Guild]] = None,
    ) -> None:
        """
        Attempt to join voice channels that have been configured in options.
        Also checks for existing voice sessions and attempts to resume them.
        If self.on_ready_count is 0, it will also run owner auto-summon logic.

        :param: guilds:  Only check these guilds, instead of all of them.
        """
        log.info("Checking for channels to auto-join or resume...")
        channel_map: Dict[discord.Guild, VoiceableChannel] = {}

        # Check guilds for a resumable channel, conditionally override with owner summon.
        resuming = False
        for guild in guilds or self.guilds:
            if guild.unavailable:
                log.warning(
                    "Guild not available, cannot auto join:  %(id)s/%(name)s",
                    {"id": guild.id, "name": guild.name},
                )
                continue

            auto_join_ch = self._get_auto_join_channel(guild)
            if auto_join_ch:
                channel_map[guild] = auto_join_ch

            # Check for a resumable channel.
            resume_ch: Any = guild.me.voice.channel if guild.me.voice else None
            player = self.get_player_in(guild)
            if not resume_ch and player and not guild.voice_client:
                # Discord ended the voice connection while the bot was offline.
                old_ch = player.voice_client.channel
                resume_ch = old_ch and guild.get_channel(old_ch.id)

            if resume_ch:
                log.info(
                    "Found resumable voice channel:  %(channel)s  in guild:  %(guild)s",
                    {"channel": resume_ch.name, "guild": guild.name},
                )

                # override an existing auto-join if bot was previously in a different channel.
                if guild in channel_map and resume_ch != channel_map[guild]:
                    log.info(
                        "Will try resuming voice session instead of Auto-Joining channel:  %s",
                        channel_map[guild].name,
                    )
                channel_map[guild] = resume_ch
                resuming = True

            # Check for follow-user mode on resume.
            follow_user = self.server_data[guild.id].follow_user
            if from_resume and follow_user:
                if follow_user.voice and follow_user.voice.channel:
                    channel_map[guild] = follow_user.voice.channel

            # Check if we should auto-summon to the owner, but only on startup.
            if self.config.auto_summon and not from_resume:
                owner = self._get_owner_member(server=guild, voice=True)
                if owner and owner.voice and owner.voice.channel:
                    log.info(
                        "Found owner in voice channel:  %s", owner.voice.channel.name
                    )
                    if guild in channel_map:
                        if resuming:
                            log.info(
                                "Ignoring resumable channel, AutoSummon to owner in channel:  %s",
                                owner.voice.channel.name,
                            )
                        else:
                            log.info(
                                "Ignoring Auto-Join channel, AutoSummon to owner in channel:  %s",
                                owner.voice.channel.name,
                            )
                    channel_map[guild] = owner.voice.channel

        for guild, channel in channel_map.items():

            if (
                isinstance(guild.voice_client, discord.VoiceClient)
                and guild.voice_client.is_connected()
            ):
                log.info(
                    "Already connected to channel:  %(channel)s  in guild:  %(guild)s",
                    {"channel": guild.voice_client.channel.name, "guild": guild.name},
                )
                continue

            if channel and isinstance(
                channel, (discord.VoiceChannel, discord.StageChannel)
            ):
                log.info(
                    "Attempting to join channel:  %(channel)s  in guild:  %(guild)s",
                    {"channel": channel.name, "guild": channel.guild},
                )

                player = self.get_player_in(guild)

                # one channel that fails must not stop the others.
                try:
                    if player:
                        log.info("Discarding MusicPlayer and making a new one...")
                        self._keep_songs(player, guild)
                        await self.disconnect_voice_client(guild)

                    player = await self.get_player(
                        channel,
                        create=True,
                        deserialize=self.config.persistent_queue,
                    )

                    self.start_player(player)

                except (
                    TypeError,
                    exceptions.MusicbotException,
                    discord.DiscordException,
                ):
                    log.warning("Cannot auto join channel:  %s", channel, exc_info=True)
                    continue

            if channel and not isinstance(
                channel, (discord.VoiceChannel, discord.StageChannel)
            ):
                log.warning(
                    "Not joining %(guild)s/%(channel)s, it isn't a supported voice channel.",
                    {"guild": channel.guild.name, "channel": channel.name},
                )
        log.info("Finished joining configured channels.")

        # Rough estimate for bandwidth use based on Max kbps & number of guilds.
        bw_usage: float = len(self.guilds) * MUSICBOT_VOICE_MAX_KBITRATE
        suffix = "kbps"
        if bw_usage > 1000:
            suffix = "mbps"
            bw_usage /= 1000
        log.info(
            "DJ-Roomba may use up to %(rate).2f %(suffix)s of bandwidth.",
            {"rate": bw_usage, "suffix": suffix},
        )

    def can_listen_in(self, guild: discord.Guild, channel_id: Optional[int]) -> bool:
        """
        Check BindToChannels and AllowUnboundServers for the given channel.
        Used by both prefix commands and slash commands.
        """
        bound = self.config.bound_channels
        if not bound or channel_id in bound:
            return True
        # servers without any bound channel may be allowed in addition to bound ones.
        return self.config.unbound_servers and not any(
            c.id in bound for c in guild.channels
        )

    def is_blocked(self, user: Union[discord.Member, discord.User]) -> bool:
        """
        Check if the user may not use any command, because of the user block list.
        Used by both prefix commands and slash commands.
        """
        return (
            self.config.user_blocklist_enabled
            and user.id != self.config.owner_id
            and self.config.user_blocklist.is_blocked(user)
        )

    def check_ignore_non_voice(
        self,
        guild: Optional[discord.Guild],
        author: Union[discord.Member, discord.User],
    ) -> None:
        """Raise an error if caller is not in the same VoiceChannel as the bot."""
        if guild and guild.me.voice:
            vc = guild.me.voice.channel
        else:
            vc = None

        # Webhooks can't be voice members. discord.User has no .voice attribute.
        if isinstance(author, discord.User):
            raise exceptions.CommandError(
                "Member is not voice-enabled and cannot use this command.",
            )

        # If we've connected to a voice chat and we're in the same voice channel
        if not vc or (author.voice and vc == author.voice.channel):
            return

        raise exceptions.PermissionsError(
            "You cannot use this command when not in the voice channel.",
        )

    async def generate_invite_link(
        self,
        *,
        permissions: discord.Permissions = discord_bot_perms,
        guild: discord.Guild = discord.utils.MISSING,
    ) -> str:
        """
        Fetch Application Info from discord and generate an OAuth invite
        URL for DJ-Roomba.
        """
        if not self.cached_app_info:
            log.debug("Getting bot Application Info.")
            self.cached_app_info = await self.application_info()

        return discord.utils.oauth_url(
            self.cached_app_info.id, permissions=permissions, guild=guild
        )

    def _check_voice_permissions(self, channel: VoiceableChannel) -> None:
        """
        Check if DJ-Roomba may join and speak in the `channel`.

        :raises: musicbot.exceptions.PermissionsError
            If a permission is missing.
        """
        chperms = channel.permissions_for(channel.guild.me)
        if not chperms.connect:
            log.error(
                "DJ-Roomba does not have permission to Connect in channel:  %s",
                channel.name,
            )
            raise exceptions.PermissionsError(
                "DJ-Roomba does not have permission to Connect in channel:  `%(name)s`",
                fmt_args={"name": channel.name},
            )
        if not chperms.speak:
            log.error(
                "DJ-Roomba does not have permission to Speak in channel:  %s",
                channel.name,
            )
            raise exceptions.PermissionsError(
                "DJ-Roomba does not have permission to Speak in channel:  `%(name)s`",
                fmt_args={"name": channel.name},
            )

    async def get_voice_client(self, channel: VoiceableChannel) -> discord.VoiceClient:
        """
        Use the given `channel` either return an existing VoiceClient or
        create a new VoiceClient by connecting to the `channel` object.

        :raises: TypeError
            If `channel` is not a discord.VoiceChannel or discord.StageChannel

        :raises: musicbot.exceptions.PermissionsError
            If DJ-Roomba does not have permissions required to join or speak in the `channel`.
        """
        if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
            raise TypeError("[BUG] Channel passed must be a voice channel")

        self._check_voice_permissions(channel)

        # check for and return bots VoiceClient if we already have one.
        vc = channel.guild.voice_client
        if vc and isinstance(vc, (discord.VoiceClient, discord.StageChannel)):
            # make sure it is usable
            if vc.is_connected():
                log.voicedebug(  # type: ignore[attr-defined]
                    "Reusing bots VoiceClient from guild:  %s", channel.guild
                )
                return vc
            # or otherwise we kill it and start fresh.
            log.voicedebug(  # type: ignore[attr-defined]
                "Forcing disconnect on stale VoiceClient in guild:  %s", channel.guild
            )
            await self._close_voice_client(vc)

        # Otherwise we need to connect to the given channel.
        for attempt in range(1, (VOICE_CLIENT_MAX_RETRY_CONNECT + 1)):
            timeout = attempt * VOICE_CLIENT_RECONNECT_TIMEOUT
            try:
                client: discord.VoiceClient = await channel.connect(
                    timeout=timeout,
                    reconnect=True,
                    self_deaf=self.config.self_deafen,
                )
                log.voicedebug(  # type: ignore[attr-defined]
                    "DJ-Roomba has a VoiceClient now..."
                )
                break
            except asyncio.exceptions.TimeoutError:
                log.warning(
                    "Retrying connection after a timeout error (%(attempt)s) while trying to connect to:  %(channel)s",
                    {"attempt": attempt, "channel": channel},
                )
            except asyncio.exceptions.CancelledError as e:
                log.exception(
                    "DJ-Roomba VoiceClient connection attempt was cancelled. No retry."
                )
                raise exceptions.CommandError(
                    "DJ-Roomba connection to voice was cancelled. This is odd. Maybe restart?"
                ) from e
        else:
            log.critical(
                "DJ-Roomba is unable to connect to the channel right now:  %(channel)s",
                {"channel": channel},
            )
            raise exceptions.CommandError(
                "DJ-Roomba could not connect to the channel.\n"
                "Try again later, or restart the bot if this continues."
            )

        # request speaker automatically in stage channels.
        if isinstance(channel, discord.StageChannel):
            try:
                log.info(
                    "DJ-Roomba is requesting to speak in channel: %s", channel.name
                )
                # this has the same effect as edit(suppress=False)
                await channel.guild.me.request_to_speak()
            except discord.Forbidden as e:
                raise exceptions.PermissionsError(
                    "DJ-Roomba does not have permission to speak."
                ) from e
            except (discord.HTTPException, discord.ClientException) as e:
                raise exceptions.MusicbotException(
                    "DJ-Roomba could not request to speak."
                ) from e

        return client

    async def _close_voice_client(self, vc: discord.VoiceClient) -> None:
        """Leave voice for good, even while discord.py tries to reconnect `vc`."""
        # disconnect() does not end these tasks. While the connection is down,
        # they would join again, and break the next connection.
        state = vc._connection  # pylint: disable=protected-access
        tasks = [state._runner, state._connector]  # pylint: disable=protected-access
        tasks = [task for task in tasks if task and not task.done()]
        for task in tasks:
            task.cancel()
        try:
            # without tasks it has already left, and Discord would not answer.
            await vc.disconnect(force=bool(tasks))
        except (asyncio.exceptions.CancelledError, asyncio.exceptions.TimeoutError):
            if self.config.debug_mode:
                log.warning("The disconnect failed or was cancelled.")

    async def disconnect_voice_client(
        self, guild: discord.Guild, queue: str = ""
    ) -> None:
        """
        Check for a MusicPlayer in the given `guild` and close it's VoiceClient
        gracefully then remove the MusicPlayer instance and reset any timers on
        the guild for player/channel inactivity.

        :param: queue:  Save this serialized queue, if the current one is outdated.
        """

        if guild.id in self.players:
            # a command must not get the connection that is being closed.
            async with self.aiolocks[f"get_player:{guild.id}"]:
                await self._close_player(guild, queue)

        # Double check for voice objects.
        for vc in self.voice_clients:
            if not isinstance(vc, discord.VoiceClient):
                log.debug(
                    "DJ-Roomba has a VoiceProtocol that is not a VoiceClient. Disconnecting anyway..."
                )
                try:
                    await vc.disconnect(force=True)
                except (
                    asyncio.exceptions.CancelledError,
                    asyncio.exceptions.TimeoutError,
                ):
                    if self.config.debug_mode:
                        log.warning("The disconnect failed or was cancelled.")
                continue

            if vc.guild and vc.guild == guild:
                log.debug("Disconnecting a rogue VoiceClient in guild:  %s", guild)
                await self._close_voice_client(vc)

        self.create_task(self.update_now_playing_status(), name="MB_UpdateStatus")

    async def _close_player(self, guild: discord.Guild, queue: str = "") -> None:
        """Save the queue, then leave voice and remove the MusicPlayer."""
        # it may be gone after waiting for the lock.
        if guild.id not in self.players:
            return

        log.info("Disconnecting a MusicPlayer in guild:  %s", guild)
        # save changes since the song started, like moved or removed songs.
        await self.serialize_queue(guild, queue)
        player = self.players.pop(guild.id)

        await self.reset_player_inactivity(player)

        # reset channel inactivity.
        if self.config.leave_inactive_channel:
            event = self.server_data[guild.id].get_event("inactive_vc_timer")
            if event.is_active() and not event.is_set():
                event.set()

        if player.voice_client:
            log.debug("Disconnecting VoiceClient before we kill the MusicPlayer.")
            await self._close_voice_client(player.voice_client)

        # ensure the player is dead and gone.
        player.kill()

        if self.config.delete_nowplaying:
            await self._delete_np_message(guild)

    async def disconnect_all_voice_clients(self) -> None:
        """
        Loop over all references that may have a VoiceClient and ensure they are
        closed and disposed of in the case of MusicPlayer.
        """
        # Disconnect from all guilds.
        for guild in self.guilds:
            await self.disconnect_voice_client(guild)

        # Double check for detached voice clients.
        for vc in self.voice_clients:
            if isinstance(vc, discord.VoiceClient):
                log.warning("Disconnecting a non-guild VoiceClient...")
                await self._close_voice_client(vc)
            else:
                log.warning(
                    "DJ-Roomba.voice_clients list contains a non-VoiceClient object?\n"
                    "The object is actually of type:  %s",
                    type(vc),
                )

        # Triple check we don't have rogue players.  This would be a bug.
        player_gids = list(self.players.keys())
        for gid in player_gids:
            player = self.players[gid]
            log.warning(
                "We still have a MusicPlayer ref in guild (%(guild_id)s):  %(player)r",
                {"guild_id": gid, "player": player},
            )
            del self.players[gid]

    def get_player_in(self, guild: discord.Guild) -> Optional[MusicPlayer]:
        """
        Get a MusicPlayer in the given guild, but do not create a new player.
        MusicPlayer returned from this method may not be connected to a voice channel!
        """
        p = self.players.get(guild.id)
        if log.getEffectiveLevel() <= logging.EVERYTHING:  # type: ignore[attr-defined]
            log.voicedebug(  # type: ignore[attr-defined]
                "Guild (%(guild)s) wants a player, optional:  %(player)r",
                {"guild": guild, "player": p},
            )

        if log.getEffectiveLevel() <= logging.VOICEDEBUG:  # type: ignore[attr-defined]
            if p and not p.voice_client:
                log.error(
                    "[BUG] MusicPlayer is missing a VoiceClient somehow.  You should probably restart the bot."
                )
            if p and p.voice_client and not p.voice_client.is_connected():
                # This is normal if the bot is still connecting to voice, or
                # if the player has been pointedly disconnected.
                log.warning("MusicPlayer has a VoiceClient that is not connected.")
                log.noise("MusicPlayer obj:  %r", p)  # type: ignore[attr-defined]
                log.noise("VoiceClient obj:  %r", p.voice_client)  # type: ignore[attr-defined]
        return p

    async def get_player(
        self,
        channel: VoiceableChannel,
        create: bool = False,
        deserialize: bool = False,
    ) -> MusicPlayer:
        """
        Get a MusicPlayer in the given guild, creating or deserializing one if needed.

        :raises:  TypeError
            If given `channel` is not a discord.VoiceChannel or discord.StageChannel
        :raises:  musicbot.exceptions.PermissionsError
            If DJ-Roomba is not permitted to join the given `channel`.
        """
        guild = channel.guild

        log.voicedebug(  # type: ignore[attr-defined]
            "Getting a MusicPlayer for guild:  %(guild)s  In Channel:  %(channel)s  Create: %(create)s  Deserialize:  %(serial)s",
            {
                "guild": guild,
                "channel": channel,
                "create": create,
                "serial": deserialize,
            },
        )

        async with self.aiolocks[_func_() + ":" + str(guild.id)]:
            # another command may have made a player while this one waited.
            if deserialize and guild.id not in self.players:
                voice_client = await self.get_voice_client(channel)
                player = await self.deserialize_queue(guild, voice_client)

                if player:
                    log.voicedebug(  # type: ignore[attr-defined]
                        "Created player via deserialization for guild %(guild_id)s with %(number)s entries",
                        {"guild_id": guild.id, "number": len(player.playlist)},
                    )
                    # Since deserializing only happens when the bot starts, I should never need to reconnect
                    return self._init_player(player, guild=guild)

            if guild.id not in self.players:
                if not create:
                    raise exceptions.CommandError(
                        "The bot is not in a voice channel.\n"
                        "Use the summon command to bring the bot to your voice channel."
                    )

                voice_client = await self.get_voice_client(channel)

                if isinstance(voice_client, discord.VoiceClient):
                    playlist = Playlist(self)
                    player = MusicPlayer(self, voice_client, playlist)
                    self._init_player(player, guild=guild)
                else:
                    raise exceptions.MusicbotException(
                        "Something is wrong, we didn't get the VoiceClient."
                    )

        return self.players[guild.id]

    def _get_player_to_add(self, guild: discord.Guild) -> MusicPlayer:
        """
        Get the player to add a song to, after waiting for a user or a website.
        The bot may have left the channel or joined again in the meantime.
        """
        player = self.get_player_in(guild)
        if not player:
            raise exceptions.CommandError(
                "The song was not added, because I left the voice channel."
            )
        return player

    def start_player(self, player: MusicPlayer) -> None:
        """Start a player that just joined, with its queue or the auto playlist."""
        if not player.is_stopped:
            return
        if len(player.playlist):
            player.play()
        # the bot would leave right away with this option.
        elif self.config.auto_playlist and not self.config.leave_after_queue_empty:
            self.create_task(
                self.on_player_finished_playing(player), name="MB_StartAutoPlaylist"
            )

    async def _wait_for_voice(self, player: MusicPlayer) -> bool:
        """
        Wait until a lost voice connection is back.
        Returns True if the player should go on with its queue.
        """
        if player.voice_client.is_connected():
            return True
        # one task is enough to continue the queue.
        if player.is_dead or player.waits_for_voice:
            return False
        log.warning("Not connected to voice, the queue is on hold.")
        guild_id = player.voice_client.guild.id
        player.waits_for_voice = True
        try:
            # discord.py connects again by itself, however long it takes.
            while self.players.get(guild_id) is player and player.is_stopped:
                await asyncio.sleep(1)
                if player.voice_client.is_connected():
                    return player.is_stopped
            return False
        finally:
            player.waits_for_voice = False

    def _keep_songs(
        self, player: MusicPlayer, guild: discord.Guild
    ) -> List[EntryTypes]:
        """Keep the songs of a player that is about to close, for the next player."""
        entries = list(player.playlist.entries)
        current = player.current_entry
        if current:
            # continue the current song from where it was.
            if isinstance(current, (URLPlaylistEntry, LocalFilePlaylistEntry)):
                current.set_start_time(player.progress)
            entries.insert(0, current)
        self.server_data[guild.id].closed_player = (player, entries)
        return entries

    def _restore_player(self, player: MusicPlayer, guild: discord.Guild) -> None:
        """Go on with the songs and settings of the player that was closed before."""
        ssd = self.server_data[guild.id]
        if not ssd.closed_player:
            return
        old_player, entries = ssd.closed_player
        ssd.closed_player = None
        player.playlist.entries = deque(entries)
        player.volume = old_player.volume
        player.repeatsong = old_player.repeatsong
        player.loopqueue = old_player.loopqueue
        player.karaoke_mode = old_player.karaoke_mode

    def _init_player(
        self, player: MusicPlayer, *, guild: Optional[discord.Guild] = None
    ) -> MusicPlayer:
        """
        Connect a brand-new MusicPlayer instance with the DJ-Roomba event
        handler functions, and store the player reference for reuse.

        :returns: The player with it's event connections.
        """
        player = (
            player.on("getting-ready", self.on_player_getting_ready)
            .on("play", self.on_player_play)
            .on("resume", self.on_player_resume)
            .on("pause", self.on_player_pause)
            .on("stop", self.on_player_stop)
            .on("finished-playing", self.on_player_finished_playing)
            .on("entry-added", self.on_player_entry_added)
            .on("error", self.on_player_error)
        )

        if guild:
            self.players[guild.id] = player
            self._restore_player(player, guild)

        return player

    @staticmethod
    def _get_progress_text(player: MusicPlayer, entry: EntryTypes) -> str:
        """The time and the progress bar of the current song."""
        total = entry.duration_td.total_seconds() if entry.duration else 0
        played = player.progress / total if total else 0
        time_str = format_song_duration(player.progress)
        if not isinstance(entry, StreamPlaylistEntry):
            known = entry.duration is not None
            time_str += " / "
            time_str += format_song_duration(entry.duration_td) if known else "~"
        size = 30
        bar = "".join("■" if played >= i / size else "□" for i in range(size))
        return f"`({time_str})`\n{bar}"

    def make_np_message(
        self,
        ssd_: Optional[GuildSpecificData],
        player: MusicPlayer,
        entry: EntryTypes,
        show_progress: bool = False,
    ) -> Response:
        """Make the now-playing message for `entry`."""
        streaming = isinstance(entry, StreamPlaylistEntry)
        # some titles are longer than Discord allows, like the link of a stream.
        title = _D(entry.title, ssd_)[:DISCORD_EMBED_TITLE_LIMIT]
        content = Response("", title=title, delete_after=0)

        if entry.thumbnail_url:
            content.set_image(url=entry.thumbnail_url)
        else:
            log.warning("No thumbnail set for entry with URL: %s", entry.url)

        added_by = _D("[autoplaylist]", ssd_)
        if entry.author:
            added_by = entry.author.name
        content.add_field(
            name=_D("Added By:", ssd_),
            value=_D("`%(user)s`", ssd_) % {"user": added_by},
            inline=False,
        )

        if show_progress:
            content.add_field(
                name=_D("Progress:", ssd_),
                value=self._get_progress_text(player, entry),
                inline=False,
            )

        # For streams, entry.url is the internal manifest URL — use the original input instead.
        display_url = entry.info.input_subject if streaming else entry.url
        if display_url and len(display_url) <= 1024:
            # TRANSLATORS:  URL field title for embeds.
            content.add_field(name=_D("URL:", ssd_), value=display_url, inline=False)
        return content

    async def on_player_getting_ready(
        self, player: MusicPlayer, entry: EntryTypes
    ) -> None:
        """
        Event called by MusicPlayer when it takes the next song from the queue.
        If the song needs a while, tell the users why nothing plays yet.
        """
        await asyncio.sleep(READY_MESSAGE_DELAY)
        ssd = self.server_data[player.voice_client.guild.id]
        channel = entry.channel or ssd.last_np_channel
        if (
            not channel
            or player.starting_entry is not entry
            or (self.config.no_nowplaying_auto and entry.from_auto_playlist)
        ):
            return

        if isinstance(entry, URLPlaylistEntry) and not entry.filename:
            text = _D("Downloading **%(title)s**. It plays as soon as it's ready.", ssd)
        elif self.config.use_experimental_equalization and not isinstance(
            entry, StreamPlaylistEntry
        ):
            text = _D(
                "Adjusting the volume of **%(title)s**. It plays as soon as it's ready.",
                ssd,
            )
        else:
            text = _D("Opening **%(title)s**. It plays as soon as it's ready.", ssd)
        text %= {"title": _D(entry.title, ssd)}
        msg = await self.safe_send_message(channel, Response(text, delete_after=0))
        if msg and self.config.delete_messages:
            self.expiring_messages.add(msg)
            await player.wait_until_started()
            await self._delete_expiring_message(msg)

    async def on_player_play(self, player: MusicPlayer, entry: EntryTypes) -> None:
        """
        Event called by MusicPlayer when playback of an entry is started.
        """
        log.debug("Running on_player_play")
        ssd_ = self.server_data[player.voice_client.channel.guild.id]
        await self._handle_guild_auto_pause(player)
        await self.reset_player_inactivity(player)
        self.create_task(self.update_now_playing_status(), name="MB_UpdateStatus")
        # manage the cache since we may have downloaded something.
        if isinstance(entry, URLPlaylistEntry):
            self.filecache.handle_new_cache_entry(entry)
        player.skip_state.reset()

        await self.serialize_queue(player.voice_client.channel.guild)

        if self.config.write_current_song:
            await self.write_current_song(player.voice_client.channel.guild, entry)

        # handle history playlist updates.
        guild = player.voice_client.guild
        if (
            self.config.enable_queue_history_global
            or self.config.enable_queue_history_guilds
        ) and not entry.from_auto_playlist:
            log.debug(
                "Setting URL history guild %(guild_id)s == %(url)s",
                {"guild_id": guild.id, "url": entry.url},
            )
            self.server_data[guild.id].current_playing_url = entry.url

        if (
            entry.channel
            and entry.author
            and entry.author not in player.voice_client.channel.members
            and self.permissions.for_user(entry.author).skip_when_absent
        ):
            # a skipped song does not belong in the history.
            ssd_.current_playing_url = ""
            player.skip()
            send_to = entry.author if self.config.dm_nowplaying else entry.channel
            await self.safe_send_message(
                send_to,
                Response(
                    _D(
                        "Skipping next song `%(title)s` as requester `%(user)s` is not in voice!",
                        ssd_,
                    )
                    % {"title": _D(entry.title, ssd_), "user": entry.author.name}
                ),
            )
            return

        if self.config.dm_nowplaying and entry.author:
            if self.config.now_playing_mentions:
                newmsg = _D(
                    "%(mention)s - your song `%(title)s` is now playing in %(channel)s!",
                    ssd_,
                )
            else:
                newmsg = _D(
                    "Now playing in %(channel)s: `%(title)s` added by %(author)s!",
                    ssd_,
                )
            newmsg %= {
                "mention": entry.author.mention,
                "title": _D(entry.title, ssd_),
                "channel": player.voice_client.channel.name,
                "author": entry.author.name,
            }
            await self.safe_send_message(entry.author, Response(newmsg))
            return

        last_np_msg = self.server_data[guild.id].last_np_msg
        np_channel: Optional[MessageableChannel] = None
        if self.config.no_nowplaying_auto and entry.from_auto_playlist:
            return

        for channel_id in self.config.nowplaying_channels or self.config.bound_channels:
            channel = self.get_channel(channel_id)
            if isinstance(channel, discord.abc.PrivateChannel):
                continue
            if isinstance(channel, discord.abc.Messageable) and channel.guild == guild:
                np_channel = channel
                break

        if not np_channel and ssd_.last_np_channel:
            np_channel = ssd_.last_np_channel  # type: ignore[assignment]

        if not np_channel and entry.channel:
            np_channel = entry.channel  # type: ignore[assignment]

        content = self.make_np_message(ssd_, player, entry)
        if self.config.now_playing_mentions and entry.author:
            content.mention = entry.author.mention

        # send it in specified channel
        if not np_channel:
            log.debug("no channel to put now playing message into")
            return

        # Don't send the same now-playing message more than once.
        # This prevents repeated messages when players reconnect.
        last_subject = self.server_data[guild.id].last_played_song_subject
        if (
            last_np_msg is not None
            and player.current_entry is not None
            and last_subject
            and last_subject == player.current_entry.url
        ):
            log.debug("ignored now-playing message as it was already posted.")
            return

        if player.current_entry:
            self.server_data[guild.id].last_played_song_subject = (
                player.current_entry.url
            )

        await self._send_np_message(player, entry, np_channel, content)

        # TODO: Check channel voice state?

    async def on_player_resume(
        self,
        player: MusicPlayer,
        entry: EntryTypes,  # pylint: disable=unused-argument
        **_: Any,
    ) -> None:
        """
        Event called by MusicPlayer when the player is resumed from pause.
        """
        log.debug("Running on_player_resume")
        await self.reset_player_inactivity(player)
        self.create_task(self.update_now_playing_status(), name="MB_UpdateStatus")

    async def on_player_pause(
        self,
        player: MusicPlayer,
        entry: EntryTypes,  # pylint: disable=unused-argument
        **_: Any,
    ) -> None:
        """
        Event called by MusicPlayer when the player enters paused state.
        """
        log.debug("Running on_player_pause")
        self.create_task(self.update_now_playing_status(), name="MB_UpdateStatus")

        # save current entry progress, if it played "enough" to merit saving.
        if player.session_progress > 1:
            await self.serialize_queue(player.voice_client.channel.guild)

        self.create_task(
            self.handle_player_inactivity(player), name="MB_HandleInactivePlayer"
        )

    async def _send_np_message(
        self,
        player: MusicPlayer,
        entry: EntryTypes,
        channel: MessageableChannel,
        content: Response,
    ) -> None:
        """Send the now-playing message for `entry`, with its buttons."""
        ssd = self.server_data[player.voice_client.guild.id]
        msg = await self.safe_send_message(channel, content)
        if self.config.delete_nowplaying and player.current_entry is not entry:
            # the song ended before its message was sent.
            if msg:
                await self.safe_delete_message(msg)
            return

        # there is an old one if two messages were sent at the same time.
        old_msg, ssd.last_np_msg = ssd.last_np_msg, msg
        if old_msg and self.config.delete_nowplaying:
            await self.safe_delete_message(old_msg)

        if msg:
            try:
                from musicbot.slash.utility import NowPlayingView

                view = await NowPlayingView.replace_last(self, player)
                view.message = msg
                await msg.edit(view=view)
            except Exception:
                log.debug(
                    "Could not attach NowPlayingView to auto-NP message", exc_info=True
                )

    def _get_prefix(self, ssd: Optional[GuildSpecificData]) -> str:
        """The command prefix to show in a message to this server."""
        return ssd.command_prefix if ssd else self.config.command_prefix

    async def _delete_np_message(self, guild: discord.Guild) -> None:
        """Delete the last now-playing message, if there is one."""
        ssd = self.server_data[guild.id]
        msg = ssd.last_np_msg
        if msg:
            # forget it first, the next one can be sent while this one is deleted.
            ssd.last_np_msg = None
            await self.safe_delete_message(msg)

    async def on_player_stop(self, player: MusicPlayer, **_: Any) -> None:
        """
        Event called by MusicPlayer any time the player is stopped.
        Typically after queue is empty or an error stopped playback.
        """
        log.debug("Running on_player_stop")
        self.create_task(self.update_now_playing_status(), name="MB_UpdateStatus")
        if self.config.delete_nowplaying:
            await self._delete_np_message(player.voice_client.guild)
        self.create_task(
            self.handle_player_inactivity(player), name="MB_HandleInactivePlayer"
        )

    async def on_player_finished_playing(
        self, player: MusicPlayer, entry: Optional[EntryTypes] = None, **_: Any
    ) -> None:
        """
        Event called by MusicPlayer when playback has finished without error.

        :param: entry:  The entry that finished, or None if nothing was playing.
        """
        log.debug("Running on_player_finished_playing")
        if entry:
            player.autoplaylist_failures = 0

        if not self.loop or (self.loop and self.loop.is_closed()):
            log.debug("Event loop is closed, nothing else to do here.")
            return

        if self.logout_called:
            log.debug("Logout under way, ignoring this event.")
            return

        # handle history playlist updates.
        guild = player.voice_client.guild
        last_played_url = self.server_data[guild.id].current_playing_url
        if self.config.enable_queue_history_global and last_played_url:
            await self.playlist_mgr.global_history.add_track(last_played_url)

        if self.config.enable_queue_history_guilds and last_played_url:
            history = await self.server_data[guild.id].get_played_history()
            if history is not None:
                await history.add_track(last_played_url)
        self.server_data[guild.id].current_playing_url = ""

        if not await self._wait_for_voice(player):
            return

        if self.config.leave_after_queue_empty and not player.playlist.entries:
            log.info("Player finished and queue is empty, leaving voice channel...")
            await self.on_inactivity_timeout_expired(player.voice_client.channel)
            return

        # avoid downloading the next entries if the user is absent and we are configured to skip.
        notice_sent = False  # set a flag to avoid message spam.
        while len(player.playlist):
            log.everything(  # type: ignore[attr-defined]
                "Looping over queue to expunge songs with missing author..."
            )

            if not self.loop or (self.loop and self.loop.is_closed()):
                log.debug("Event loop is closed, nothing else to do here.")
                return

            if self.logout_called:
                log.debug("Logout under way, ignoring this event.")
                return

            next_entry = player.playlist.peek()

            if not next_entry:
                break

            channel = next_entry.channel
            author = next_entry.author

            if not channel or not author:
                break

            author_perms = self.permissions.for_user(author)
            if (
                author not in player.voice_client.channel.members
                and author_perms.skip_when_absent
            ):
                if not notice_sent:
                    res = Response(
                        _D(
                            "Skipping songs added by %(user)s as they are not in voice!",
                            self.server_data[guild.id],
                        )
                        % {"user": author.name},
                    )
                    await self.safe_send_message(channel, res)
                    notice_sent = True
                deleted_entry = player.playlist.delete_entry_at_index(0)
                log.noise(  # type: ignore[attr-defined]
                    "Author `%(user)s` absent, skipped (deleted) entry from queue:  %(song)s",
                    {"user": author.name, "song": deleted_entry.title},
                )
            else:
                break

        # manage auto playlist playback.
        if (
            not player.playlist.entries
            and not player.current_entry
            and self.config.auto_playlist
        ):
            # NOTE:  self.server_data[].autoplaylist will only contain links loaded from the file.
            #  while player.autoplaylist may contain links expanded from playlists.
            #  the only issue is that links from a playlist might fail and fire
            #  remove event, but no link will be removed since none will match.
            if not player.autoplaylist:
                if not self.server_data[guild.id].autoplaylist:
                    log.warning("No playable songs in the Guild autoplaylist.")
                else:
                    log.debug(
                        "No content in current autoplaylist. Filling with new music..."
                    )
                    player.autoplaylist = list(
                        self.server_data[player.voice_client.guild.id].autoplaylist
                    )

            # Songs that failed since the last one that worked.
            failed: List[Tuple[str, Exception]] = []
            while player.autoplaylist:
                log.everything(  # type: ignore[attr-defined]
                    "Looping over player autoplaylist..."
                )

                # Several failures in a row are more likely an outage than bad songs.
                if len(failed) >= MAX_AUTOPLAYLIST_FAILURES:
                    log.error(
                        "Auto playlist stopped, %s songs in a row could not be loaded. No songs were removed.",
                        len(failed),
                    )
                    break

                if not self.loop or (self.loop and self.loop.is_closed()):
                    log.debug("Event loop is closed, nothing else to do here.")
                    return

                if self.logout_called:
                    log.debug("Logout under way, ignoring this event.")
                    return

                if self.config.auto_playlist_random:
                    random.shuffle(player.autoplaylist)
                    song_url = random.choice(player.autoplaylist)
                else:
                    song_url = player.autoplaylist[0]
                player.autoplaylist.remove(song_url)

                # Check if song is blocked.
                if (
                    self.config.song_blocklist_enabled
                    and self.config.song_blocklist.is_blocked(song_url)
                ):
                    if self.config.auto_playlist_remove_on_block:
                        await self.server_data[guild.id].autoplaylist.remove_track(
                            song_url,
                            ex=UserWarning("Found in song block list."),
                            delete_from_ap=True,
                        )
                    continue

                try:
                    info = await self.downloader.extract_info(
                        song_url, download=False, process=True
                    )

                except (
                    youtube_dl.utils.DownloadError,
                    youtube_dl.utils.YoutubeDLError,
                ) as e:
                    log.error(
                        'Error while processing song "%(url)s":  %(raw_error)s',
                        {"url": song_url, "raw_error": e},
                    )
                    failed.append((song_url, e))
                    continue

                except exceptions.ExtractionError as e:
                    log.error(
                        'Error extracting song "%(url)s": %(raw_error)s',
                        {
                            "url": song_url,
                            "raw_error": _L(e.message) % e.fmt_args,
                        },
                        exc_info=True,
                    )
                    failed.append((song_url, e))
                    continue

                except exceptions.PermissionsError as e:
                    log.warning(
                        'Skipped auto playlist song "%(url)s":  %(reason)s',
                        {"url": song_url, "reason": _L(e.message) % e.fmt_args},
                    )
                    continue

                except exceptions.MusicbotException:
                    log.exception(
                        "DJ-Roomba needs to stop the auto playlist extraction and bail."
                    )
                    return
                except Exception:  # pylint: disable=broad-exception-caught
                    log.exception(
                        "DJ-Roomba got an unhandled exception in player finished event."
                    )
                    break

                # This song loaded, so the ones before it really are unplayable.
                if self.config.remove_ap:
                    for bad_url, ex in failed:
                        await self.server_data[guild.id].autoplaylist.remove_track(
                            bad_url, ex=ex, delete_from_ap=True
                        )
                failed.clear()

                if info.has_entries:
                    log.info(
                        "Expanding auto playlist with entries extracted from:  %s",
                        info.url,
                    )
                    entries = info.get_entries_objects()
                    pl_urls: List[str] = []
                    for entry in entries:
                        pl_urls.append(entry.url)

                    player.autoplaylist = pl_urls + player.autoplaylist
                    continue

                # a user was faster, and this song would play after theirs.
                if player.playlist.entries or player.current_entry:
                    break

                try:
                    await player.playlist.add_entry_from_info(
                        info,
                        channel=None,
                        author=None,
                        head=False,
                    )
                except (
                    # TODO: find usages of these and make sure they get translated.
                    exceptions.ExtractionError,
                    exceptions.WrongEntryTypeError,
                ) as e:
                    log.error(
                        "Error adding song from autoplaylist: %s",
                        _L(e.message) % e.fmt_args,
                    )
                    log.debug("Exception data for above error:", exc_info=True)
                    continue
                break
            # end of autoplaylist loop.

        else:  # Don't serialize for autoplaylist events
            await self.serialize_queue(guild)

        if not player.is_dead and not player.current_entry and len(player.playlist):
            player.play(_continue=True)

    async def on_player_entry_added(
        self,
        player: MusicPlayer,
        playlist: Playlist,
        entry: EntryTypes,
        defer_serialize: bool = False,
        **_: Any,
    ) -> None:
        """
        Event called by MusicPlayer when an entry is added to the playlist.
        """
        log.debug("Running on_player_entry_added")
        # if playing auto-playlist track and a user queues a track,
        # if we're configured to do so, auto skip the auto playlist track.
        if (
            self.config.auto_playlist_autoskip
            and player.current_entry
            and player.current_entry.from_auto_playlist
            and playlist.peek() == entry
            and not entry.from_auto_playlist
        ):
            log.debug("Automatically skipping auto-playlist entry for queued entry.")
            player.skip()

        # Only serialize the queue for user-added tracks, unless deferred
        if entry.author and entry.channel and not defer_serialize:
            await self.serialize_queue(player.voice_client.channel.guild)

    async def on_player_error(
        self,
        player: MusicPlayer,
        entry: Optional[EntryTypes],
        ex: Optional[Exception],
        **_: Any,
    ) -> None:
        """
        Event called by MusicPlayer when an entry throws an error.
        """
        # Log the exception according to entry or bare error.
        if entry is not None:
            log.exception(
                "MusicPlayer exception for entry: %r",
                entry,
                exc_info=ex,
            )
        else:
            log.exception(
                "MusicPlayer exception.",
                exc_info=ex,
            )

        # Do not add the song to the play history.
        self.server_data[player.voice_client.guild.id].current_playing_url = ""

        # Send a message to the calling channel if we can.
        if entry and entry.channel:
            ssd = self.server_data[player.voice_client.guild.id]
            song = _D(entry.title, ssd) or entry.url
            if isinstance(ex, exceptions.MusicbotException):
                error = _D(ex.message, ssd) % ex.fmt_args
            else:
                error = str(ex)
            res = ErrorResponse(
                _D(
                    "Playback failed for song `%(song)s` due to an error:\n```\n%(error)s```",
                    ssd,
                )
                % {"song": song, "error": error},
                delete_after=self.config.delete_delay_long,
            )
            await self.safe_send_message(entry.channel, res)

        # Info was found for this song, so it exists. The download or playback failed.
        # That can happen to every song at once, so keep it in the auto playlist.
        if entry and entry.from_auto_playlist:
            log.info("Auto playlist track could not be played:  %r", entry)
            player.autoplaylist_failures += 1

        # The next song would fail too, and the queue would be empty soon.
        if not await self._wait_for_voice(player):
            return

        # If the party isn't rockin', don't bother knockin on my door.
        if not player.is_dead:
            if len(player.playlist):
                player.play(_continue=True)
            elif player.autoplaylist_failures >= MAX_AUTOPLAYLIST_FAILURES:
                log.error(
                    "Auto playlist stopped, %s songs in a row could not be played. No songs were removed.",
                    player.autoplaylist_failures,
                )
                player.autoplaylist_failures = 0
            elif self.config.auto_playlist:
                await self.on_player_finished_playing(player)

    async def update_now_playing_status(self, set_offline: bool = False) -> None:
        """Inspects available players and ultimately fire change_presence()"""
        activity = None  # type: Optional[discord.BaseActivity]
        # NOTE:  Bots can only set: name, type, state, and url fields of activity.
        # Even though Custom type is available, we cannot use emoji field with bots.
        # So Custom Activity is effectively useless at time of writing.
        # Streaming Activity is a coin toss at best. Usually status changes correctly.
        # However all other details in the client might be wrong or missing.
        # Example:  Youtube url shows "Twitch" in client profile info.

        # if requested, try to set the bot offline.
        if set_offline:
            activity = discord.Activity(
                type=discord.ActivityType.custom,
                state="",
                name="Custom Status",  # seemingly required.
            )
            await self.change_presence(
                status=discord.Status.invisible, activity=activity
            )
            return

        async with self.aiolocks[_func_()]:
            # We ignore player related status when logout is called.
            if self.logout_called:
                log.debug("Logout under way, ignoring status update event.")
                return

            # get the text here, as it may change while waiting for the lock.
            text = self._get_status_text()
            status = lookup_status(self.config.status)
            if text:
                activity = discord.Activity(
                    type=discord.ActivityType.playing, name=text
                )

            if (status, text) != self.last_status:
                log.noise(  # type: ignore[attr-defined]
                    "Update bot status:  %(status)s -- %(activity)r",
                    {"status": status, "activity": activity},
                )
                await self.change_presence(status=status, activity=activity)
                self.last_status = (status, text)
                # Discord docs say Game status can only be updated 5 times in 20 seconds.
                # This sleep should maintain the above lock for long enough to space
                # out the status updates in multi-guild setups.
                # If not, we should use the lock to ignore further updates.
                try:
                    await asyncio.sleep(4)
                except asyncio.CancelledError:
                    pass

    def _get_status_text(self) -> str:
        """Get the text for the bot status, from the players or StatusMessage."""
        playing = [p for p in self.players.values() if p.is_playing]
        paused = [p for p in self.players.values() if p.is_paused]
        shown = playing + paused if self.config.status_include_paused else playing

        # with more than one server, the details are about the first player.
        entry = next((p.current_entry for p in shown), None)

        if self.config.activity_status:
            if len(shown) > 1:
                return f"Jamming in {len(shown)} servers"
            if entry:
                return entry.title.strip()[:128]

        # fall back to StatusMessage when idle or activity_status is off
        text = self.config.status_message
        for name, value in {
            "{n_playing}": len(playing),
            "{n_paused}": len(paused),
            "{n_connected}": len(self.players),
            "{p0_length}": format_song_duration(entry.duration_td) if entry else "",
            "{p0_url}": entry.url if entry else "",
            "{p0_title}": entry.title if entry else "",
        }.items():
            text = text.replace(name, str(value))
        return text[:128]

    async def serialize_queue(self, guild: discord.Guild, data: str = "") -> None:
        """
        Serialize the current queue for a server's player to json.
        This is called after each change of the queue, so also prepare the next song.

        :param: data:  Save this queue, that was serialized before, instead.
        """
        player = self.get_player_in(guild)
        if not player:
            return

        self.create_task(
            player.playlist.pre_download_next(player), name="MB_PreDownloadNextUp"
        )

        if not self.config.persistent_queue:
            return

        path = self.config.data_path.joinpath(str(guild.id), DATA_GUILD_FILE_QUEUE)

        async with self.aiolocks["queue_serialization" + ":" + str(guild.id)]:
            log.debug("Serializing queue for %s", guild.id)

            try:
                write_file(path, data or player.serialize(sort_keys=True))
            # the music must go on, and the bot must still be able to leave.
            except Exception:  # pylint: disable=broad-exception-caught
                log.exception("Failed to save the queue in guild:  %s", guild)

    async def deserialize_queue(
        self,
        guild: discord.Guild,
        voice_client: discord.VoiceClient,
        playlist: Optional[Playlist] = None,
    ) -> Optional[MusicPlayer]:
        """
        Deserialize a saved queue for a server into a MusicPlayer.  If no queue is saved, returns None.
        """
        if not self.config.persistent_queue:
            return None

        if playlist is None:
            playlist = Playlist(self)

        path = self.config.data_path.joinpath(str(guild.id), DATA_GUILD_FILE_QUEUE)

        async with self.aiolocks["queue_serialization:" + str(guild.id)]:
            if not path.is_file():
                return None

            log.debug("Deserializing queue for %s", guild.id)

            with open(path, "r", encoding="utf8") as f:
                data = f.read()

        return MusicPlayer.from_json(data, self, voice_client, playlist)

    async def write_current_song(self, guild: discord.Guild, entry: EntryTypes) -> None:
        """
        Writes the current song to file
        """
        player = self.get_player_in(guild)
        if not player:
            return

        path = self.config.data_path.joinpath(str(guild.id), DATA_GUILD_FILE_CUR_SONG)

        async with self.aiolocks["current_song:" + str(guild.id)]:
            log.debug("Writing current song for %s", guild.id)

            try:
                with open(path, "w", encoding="utf8") as f:
                    f.write(entry.title)
            except (OSError, UnicodeError):
                log.exception("Failed to save the current song:  %s", path)

    #######################################################################################################################

    async def safe_send_message(
        self,
        dest: discord.abc.Messageable,
        content: MusicBotResponse,
    ) -> Optional[discord.Message]:
        """
        Safely send a message with given `content` to the message-able
        object in `dest`
        This method should handle all raised exceptions so callers will
        not need to handle them locally.

        :param: dest:     A channel, user, or other discord.abc.Messageable object.
        :param: content:  A MusicBotMessage such as Response or ErrorResponse.

        :returns:  May return a discord.Message object if a message was sent.
        """
        if not isinstance(content, MusicBotResponse):
            log.error(
                "Cannot send non-response object:  %r",
                content,
                exc_info=self.config.debug_mode,
            )
            raise exceptions.MusicbotException(
                "[Dev Bug] Tried sending an invalid response object."
            )

        fallback_channel = content.sent_from
        delete_after = content.delete_after
        reply_to = content.reply_to

        # set the default delete delay to configured short delay.
        if delete_after is None:
            delete_after = self.config.delete_delay_short

        msg = None
        send_kws: Dict[str, Any] = {}

        ch_name = "DM-Channel"
        if hasattr(dest, "name"):
            ch_name = str(dest.name)

        if not self.config.remove_embed_footer:
            footer_text = DEFAULT_FOOTER_TEXT
            if self.config.footer_text:
                footer_text = self.config.footer_text
            content.set_footer(
                text=footer_text,
                icon_url=DEFAULT_BOT_ICON,
            )

        if reply_to and reply_to.channel == dest:
            send_kws["reference"] = reply_to.to_reference(fail_if_not_exists=False)
            send_kws["mention_author"] = self.config.reply_and_mention

        if content.files:
            send_kws["files"] = content.files

        try:
            if (self.config.embeds and not content.force_text) or content.force_embed:
                log.debug("sending embed to: %s", dest)
                msg = await dest.send(
                    content.mention or None, embed=content, **send_kws
                )
            else:
                log.debug("sending text to: %s", dest)
                text = f"{content.mention}\n{content.to_markdown()}".lstrip()
                msg = await dest.send(text, **send_kws)

        except discord.Forbidden as e:
            # if `dest` is a user with strict privacy or a bot, direct message can fail.
            if e.code == 50007 and fallback_channel:
                log.debug(
                    "Could not send private message, sending in fallback channel instead."
                )
                for file in content.files:
                    file.reset()  # it was read to the end by the first attempt.
                return await self.safe_send_message(fallback_channel, content)

            log.error(
                'Cannot send message to "%s", no permission',
                ch_name,
                exc_info=self.config.debug_mode,
            )

        except discord.NotFound:
            log.error(
                'Cannot send message to "%s", invalid or deleted channel',
                ch_name,
                exc_info=self.config.debug_mode,
            )

        except discord.HTTPException as e:
            if len(content) > DISCORD_MSG_CHAR_LIMIT:
                log.error(
                    "Message is over the message size limit (%s)",
                    DISCORD_MSG_CHAR_LIMIT,
                    exc_info=self.config.debug_mode,
                )

            else:
                log.error(
                    'Failed to send message to "%(channel)s":  %(error)s',
                    {"channel": ch_name, "error": e},
                    exc_info=self.config.debug_mode,
                )

        except aiohttp.client_exceptions.ClientError:
            log.error("Failed to send due to an HTTP error.")

        finally:
            if self.config.delete_messages and msg and delete_after:
                self.create_task(self._wait_delete_msg(msg, delete_after))

        return msg

    async def safe_delete_message(
        self,
        message: discord.Message,
    ) -> None:
        """
        Safely delete the given `message` from discord.
        This method should handle all raised exceptions so callers will
        not need to handle them locally.

        :param: quiet:  Toggle using log.debug or log.warning
        """
        # TODO: this could use a queue and some other handling.

        try:
            await message.delete()

        except discord.Forbidden:
            log.warning(
                'Cannot delete message "%s", no permission', message.clean_content
            )

        except discord.NotFound:
            log.warning(
                'Cannot delete message "%s", message not found',
                message.clean_content,
            )

        except discord.HTTPException as e:
            log.warning("Failed to delete message:  %s", e)
            log.noise(  # type: ignore[attr-defined]
                "Got HTTPException trying to delete message: %s", message
            )

        except aiohttp.client_exceptions.ClientError:
            log.error(
                "Failed to send due to an HTTP error.", exc_info=self.config.debug_mode
            )

        return None

    async def safe_edit_message(
        self,
        message: discord.Message,
        new: MusicBotResponse,
        *,
        send_if_fail: bool = False,
    ) -> Optional[discord.Message]:
        """
        Safely update the given `message` with the `new` content.
        This function should handle all raised exceptions so callers
        will not need to handle them locally.

        :param: send_if_fail:  Toggle sending a new message if edit fails.
        :param: quiet:  Use log.debug if quiet otherwise use log.warning

        :returns:  May return a discord.Message object if edit/send did not fail.
        """
        try:
            # like safe_send_message(), and remove what the message had before.
            if (self.config.embeds and not new.force_text) or new.force_embed:
                return await message.edit(content=None, embed=new)

            return await message.edit(content=new.to_markdown(), embed=None)

        except discord.NotFound:
            log.warning(
                'Cannot edit message "%s", message not found',
                message.clean_content,
            )
            if send_if_fail:
                log.warning("Sending message instead")
                return await self.safe_send_message(message.channel, new)

        except discord.HTTPException as e:
            log.warning("Failed to edit message:  %s", e)
            log.noise(  # type: ignore[attr-defined]
                "Got HTTPException trying to edit message %s to: %s", message, new
            )

        except aiohttp.client_exceptions.ClientError:
            log.error(
                "Failed to send due to an HTTP error.", exc_info=self.config.debug_mode
            )

        return None

    async def safe_send_typing(self, channel: MessageableChannel) -> None:
        """
        Show that the bot is typing, if it may write in `channel`.
        Slash commands also work in channels where the bot can't write.
        """
        try:
            await channel.typing()
        except discord.HTTPException as e:
            log.debug("Could not show that the bot is typing: %s", e)

    async def _wait_for_click(
        self,
        message: discord.Message,
        emojis: List[str],
        check: Callable[[discord.Reaction, discord.Member], bool],
        timeout: float,
    ) -> str:
        """
        Add `emojis` to a message, and return the emoji that a user clicked.

        :raises: asyncio.TimeoutError  If nobody clicked in time.
        :raises: musicbot.exceptions.CommandError  If the bot may not add emojis.
        """
        # Adding emojis is slow, so listen first or a fast click is lost.
        click = asyncio.ensure_future(
            self.wait_for("reaction_add", timeout=timeout, check=check)
        )
        try:
            for emoji in emojis:
                if click.done():
                    break
                await message.add_reaction(emoji)
            reaction, _user = await click
            return str(reaction.emoji)
        except discord.Forbidden as e:
            raise exceptions.CommandError(
                "I can't add the emojis to click on in this channel.\n"
                "I need the permissions `Add Reactions` and `Read Message History`."
            ) from e
        finally:
            click.cancel()

    async def _wait_delete_msg(
        self, message: discord.Message, after: Union[int, float]
    ) -> None:
        """
        Uses asyncio.sleep to delay a call to safe_delete_message but
        does not check if the bot can delete a message or if it has
        already been deleted before trying to delete it anyway.
        If the bot shuts down first, logout() deletes the message.
        """
        self.expiring_messages.add(message)
        await asyncio.sleep(after)
        await self._delete_expiring_message(message)

    async def _delete_expiring_message(self, message: discord.Message) -> None:
        """Delete a message of `expiring_messages`, if nobody else did it."""
        if message in self.expiring_messages:
            self.expiring_messages.discard(message)
            await self.safe_delete_message(message)

    def _setup_windows_signal_handler(self) -> None:
        """
        Windows needs special handling for Ctrl+C signals to play nice with asyncio
        so this method sets up signals with access to bot event loop.
        This enables capturing KeyboardInterrupt and using it to cleanly shut down.
        """
        if os.name != "nt":
            return

        # method used to set the above member.
        def set_windows_signal(sig: int, _frame: Any) -> None:
            self._os_signal = signal.Signals(sig)

        # method used to periodically check for a signal, and process it.
        async def check_windows_signal() -> None:
            while True:

                if self.logout_called:
                    break
                if self._os_signal is None:
                    try:
                        await asyncio.sleep(1)
                    except asyncio.CancelledError:
                        break
                else:
                    await self.on_os_signal(self._os_signal, self.loop)
                    self._os_signal = None

        # register interrupt signal Ctrl+C to be trapped.
        signal.signal(signal.SIGINT, set_windows_signal)
        # and start the signal checking loop.
        task_ref = asyncio.create_task(
            check_windows_signal(), name="MB_WinInteruptChecker"
        )
        setattr(self, "_mb_win_sig_checker_task", task_ref)

    async def on_os_signal(
        self, sig: signal.Signals, _loop: asyncio.AbstractEventLoop
    ) -> None:
        """
        On Unix-like/Linux OS, this method is called automatically on the event
        loop for signals registered in run.py.
        On Windows, this method is called by custom signal handling set up at
        the start of run_musicbot().
        This allows DJ-Roomba to handle external signals and triggering a clean
        shutdown of DJ-Roomba in response to them.

        It essentially just calls logout, and the rest of DJ-Roomba tear-down is
        finished up in `DJ-Roomba.run_musicbot()` instead.

        Signals handled here are registered with the event loop in run.py.
        """
        # This print facilitates putting '^C' on its own line in the terminal.
        print()
        log.warning("Caught a signal from the OS: %s", sig.name)

        try:
            if self and not self.logout_called:
                log.info("Disconnecting and closing down DJ-Roomba...")
                await self.logout()
        except Exception as e:
            log.exception("Exception thrown while handling interrupt signal!")
            raise KeyboardInterrupt() from e

    async def run_musicbot(self) -> None:
        """
        This method is to be used in an event loop to start the DJ-Roomba.
        It handles cleanup of bot session, while the event loop is closed separately.
        """
        # Windows specifically needs some help with signals.
        self._setup_windows_signal_handler()

        # handle start up and teardown.
        try:
            log.info("DJ-Roomba is now doing start up steps...")
            await self.start(*self.config.auth)
            log.info("DJ-Roomba is now doing shutdown steps...")
            if self.exit_signal is None:
                self.exit_signal = exceptions.TerminateSignal()

        except discord.errors.LoginFailure as e:
            log.warning("Start up failed at login.")
            raise exceptions.HelpfulError(
                # fmt: off
                "Failed Discord API Login!\n"
                "\n"
                "Problem:\n"
                "  DJ-Roomba could not log into Discord API.\n"
                "  Your Token may be incorrect or there may be an API outage.\n"
                "\n"
                "Solution:\n"
                "  Make sure you have the correct Token set in your config.\n"
                "  Check API status at the official site: discordstatus.com"
                # fmt: on
            ) from e

        except discord.errors.PrivilegedIntentsRequired as e:
            raise exceptions.HelpfulError(
                # fmt: off
                "Discord did not allow the bot to start!\n"
                "\n"
                "Problem:\n"
                "  DJ-Roomba needs permission to read messages and to see members.\n"
                "\n"
                "Solution:\n"
                "  Go to https://discord.com/developers/applications and open your bot.\n"
                "  On the page \"Bot\", turn on these two switches and save:\n"
                "    Server Members Intent\n"
                "    Message Content Intent"
                # fmt: on
            ) from e

        finally:
            # Shut down the thread pool executor.
            log.info("Waiting for download threads to finish up...")
            # We can't kill the threads in ThreadPoolExecutor.  User can Ctrl+C though.
            # We can pass `wait=False` and carry on with "shutdown" but threads
            # will stay until they're done.  We wait to keep it clean...
            self.downloader.thread_pool.shutdown(cancel_futures=True)

            # Inspect all waiting tasks and either cancel them or let them finish.
            pending_tasks = []
            for task in asyncio.all_tasks(loop=self.loop):
                # Don't cancel run_musicbot task, we need it to finish cleaning.
                if task == asyncio.current_task():
                    continue

                tname = task.get_name()
                coro = task.get_coro()
                coro_name = "[unknown]"
                if coro and hasattr(coro, "__qualname__"):
                    coro_name = getattr(coro, "__qualname__", "[unknown]")

                if tname.startswith("Signal_SIG") or coro_name.startswith(
                    "Client.close."
                ):
                    log.debug(
                        "Will wait for task:  %(name)s  (%(func)s)",
                        {"name": tname, "func": coro_name},
                    )
                    pending_tasks.append(task)

                else:
                    log.debug(
                        "Will try to cancel task:  %(name)s  (%(func)s)",
                        {"name": tname, "func": coro_name},
                    )
                    task.cancel()
                    pending_tasks.append(task)

            # wait on any pending tasks.
            if pending_tasks:
                log.debug("Awaiting pending tasks...")
                await asyncio.gather(*pending_tasks, return_exceptions=True)
                await asyncio.sleep(0.5)

            # ensure connector is closed.
            if self.http.connector:
                log.debug("Closing HTTP Connector.")
                await self.http.connector.close()
                await asyncio.sleep(0.5)

            # ensure the session is closed.
            if self.session:
                log.debug("Closing aiohttp session.")
                await self.session.close()
                await asyncio.sleep(0.5)

            # if anything set an exit signal, we should raise it here.
            if self.exit_signal:
                raise self.exit_signal

    async def logout(self) -> None:
        """
        Disconnect all voice clients and signal DJ-Roomba to close it's connections to discord.
        """
        log.noise("Logout has been called.")  # type: ignore[attr-defined]
        await self.update_now_playing_status(set_offline=True)

        self.logout_called = True
        await self.disconnect_all_voice_clients()
        # nobody would delete these after a restart.
        deletes = [self._delete_expiring_message(m) for m in self.expiring_messages]
        try:
            await asyncio.wait_for(asyncio.gather(*deletes), timeout=10)
        except asyncio.TimeoutError:
            log.warning("Some old messages could not be deleted in time.")
        return await super().close()

    async def on_error(self, event: str, /, *_args: Any, **_kwargs: Any) -> None:
        _ex_type, ex, _stack = sys.exc_info()

        if isinstance(ex, exceptions.HelpfulError):
            log.error(
                "Exception in %(event)s:\n%(error)s",
                {
                    "event": event,
                    "error": _L(ex.message) % ex.fmt_args,
                },
            )

            await asyncio.sleep(2)  # makes extra sure this gets seen(?)

            await self.logout()

        elif isinstance(ex, (exceptions.RestartSignal, exceptions.TerminateSignal)):
            self.exit_signal = ex
            await self.logout()

        else:
            log.error("Exception in %s", event, exc_info=True)

    async def on_resumed(self) -> None:
        """
        Event called by discord.py when the client resumed an existing session.
        https://discordpy.readthedocs.io/en/stable/api.html#discord.on_resume
        """
        log.info("DJ-Roomba resumed a session with discord.")
        async with self.aiolocks["auto_join"]:
            await self._auto_join_channels(from_resume=True)

    async def on_ready(self) -> None:
        """
        Event called by discord.py typically when DJ-Roomba has finished login.
        May be called multiple times, and may not be the first event dispatched!
        See documentations for specifics:
        https://discordpy.readthedocs.io/en/stable/api.html#discord.on_ready
        """
        if self.on_ready_count == 0:
            await self._on_ready_once()
            self.init_ok = True

        await self._on_ready_always()
        self.on_ready_count += 1

        log.debug("Finish on_ready")

    async def _on_ready_once(self) -> None:
        """
        A version of on_ready that will only ever be called once, at first login.
        """
        mute_discord_console_log()
        log.debug("Logged in, now getting DJ-Roomba ready...")

        if not self.user:
            log.critical("ClientUser is somehow none, we gotta bail...")
            self.exit_signal = exceptions.TerminateSignal()
            raise self.exit_signal

        # Start the environment checks. Generate folders/files dependent on Discord data.
        # Also takes care of app-info and auto OwnerID updates.
        await self._on_ready_sanity_checks()

        log.info(
            "DJ-Roomba:  %(id)s/%(name)s#%(desc)s",
            {
                "id": self.user.id,
                "name": self.user.name,
                "desc": self.user.discriminator,
            },
        )

        owner = self._get_owner_member()
        if owner and self.guilds:
            log.info(
                "Owner:     %(id)s/%(name)s#%(desc)s\n",
                {
                    "id": owner.id,
                    "name": owner.name,
                    "desc": owner.discriminator,
                },
            )

            log.info("Guild List:")
            unavailable_servers = 0
            for s in self.guilds:
                ser = f"{s.name} (unavailable)" if s.unavailable else s.name
                log.info(" - %s", ser)
                if self.config.leavenonowners:
                    if s.unavailable:
                        unavailable_servers += 1
                    elif not await self._is_member(s, owner.id):
                        await s.leave()
                        log.info(
                            "Left %s due to bot owner not found",
                            s.name,
                        )
            if unavailable_servers != 0:
                log.info(
                    "Not proceeding with checks in %s servers due to unavailability",
                    str(unavailable_servers),
                )

        elif self.guilds:
            log.warning(
                "Owner could not be found on any guild (id: %s)\n", self.config.owner_id
            )

            log.info("Guild List:")
            for s in self.guilds:
                ser = f"{s.name} (unavailable)" if s.unavailable else s.name
                log.info(" - %s", ser)

        else:
            log.warning("Owner unknown, bot is not on any guilds.")
            if self.user.bot:
                invite_url = await self.generate_invite_link()
                log.warning(
                    "To make the bot join a guild, paste this link in your browser. \n"
                    "Note: You should be logged into your main account and have \n"
                    "manage server permissions on the guild you want the bot to join.\n"
                    "  %s",
                    invite_url,
                )

        print(flush=True)

        # validate bound channels and log them.
        if self.config.bound_channels:
            # Get bound channels by ID, and validate that we can use them.
            text_chlist: Set[MessageableChannel] = set()
            for ch_id in self.config.bound_channels:
                ch = self.get_channel(ch_id)
                if not ch:
                    log.warning("Got None for bound channel with ID:  %d", ch_id)
                    continue

                if not isinstance(ch, discord.abc.Messageable):
                    log.warning(
                        "Cannot bind to non Messageable channel with ID:  %d",
                        ch_id,
                    )
                    continue

                if not isinstance(ch, (discord.PartialMessageable, discord.DMChannel)):
                    text_chlist.add(ch)

            # finally, log what we've bound to.
            if text_chlist:
                log.info("Bound to text channels:")
                for valid_ch in text_chlist:
                    guild_name = _L("Private Channel")
                    if isinstance(valid_ch, discord.DMChannel):
                        ch_name = _L("Unknown User DM")
                        if valid_ch.recipient:
                            ch_name = _L("User DM: %(name)s") % {
                                "name": valid_ch.recipient.name
                            }
                    elif isinstance(valid_ch, discord.PartialMessageable):
                        ch_name = _L("Unknown Channel (Partial)")
                    else:
                        ch_name = valid_ch.name or _L("Unnamed Channel: %(id)s") % {
                            "id": valid_ch.id
                        }
                    if valid_ch.guild:
                        guild_name = valid_ch.guild.name
                    log.info(
                        " - %(guild)s/%(channel)s",
                        {"guild": guild_name, "channel": ch_name},
                    )
            else:
                log.warning(
                    "None of the channels in BindToChannels were found, but commands are still limited to them."
                )
        else:
            log.info("Not bound to any text channels")

        print(flush=True)  # new line in console.

        # validate and display auto-join channels.
        if self.config.autojoin_channels:
            vc_chlist: Set[VoiceableChannel] = set()
            for ch_id in self.config.autojoin_channels:
                ch = self.get_channel(ch_id)
                if not ch:
                    # its server may become available later.
                    log.warning("Got None for auto join channel with ID:  %d", ch_id)
                    continue

                if not isinstance(ch, (discord.VoiceChannel, discord.StageChannel)):
                    log.warning(
                        "Cannot auto join to non-connectable channel with ID:  %d",
                        ch_id,
                    )
                    continue

                vc_chlist.add(ch)

            # log what we're connecting to.
            if vc_chlist:
                log.info("Auto joining voice channels:")
                for ch in vc_chlist:
                    log.info(
                        " - %(guild)s/%(channel)s",
                        {"guild": ch.guild.name.strip(), "channel": ch.name.strip()},
                    )

            else:
                log.info("Not auto joining any voice channels")

        else:
            log.info("Not auto joining any voice channels")

        # Display and log the config settings.
        if self.config.show_config_at_start:
            self._on_ready_log_configs()

        # we do this after the config stuff because it's a lot easier to notice here
        if self.config.register.ini_missing_options:
            missing_list = "\n".join(
                sorted(str(o) for o in self.config.register.ini_missing_options)
            )
            log.warning(
                # fmt: off
                "Detected missing config options!\n"
                "\n"
                "Problem:\n"
                "  Your config options.ini file is missing some options.\n"
                "  Default settings will be used for these options until you set them.\n"
                "  Here is a list of options (with [section] names) we didn't find:\n"
                "%(missing)s\n"
                "\n"
                "Solution:\n"
                "  Add the new options listed above to your options.ini file.\n"
                "  You can do this with DJ-Roomba config command, the configure.py tool, or any text editor.\n"
                "  If you recently updated, check example_options.ini for documentation and default values.\n\n",
                # fmt: on
                {"missing": missing_list},
            )

        # Pre-load guild specific data / options.
        # TODO:  probably change this later for better UI/UX.
        if self.config.enable_options_per_guild:
            for guild in self.guilds:
                # Triggers on-demand task to load data from disk.
                self.server_data[guild.id].is_ready()
                # context switch to give scheduled task an execution window.
                await asyncio.sleep(0)

        # Sync slash commands to all guilds for instant availability.
        # copy_global_to is required because commands are registered globally
        # in the tree; guild sync only sends guild-specific commands otherwise.
        for guild in self.guilds:
            try:
                self.tree.copy_global_to(guild=guild)
                await self.tree.sync(guild=guild)
                log.info("Synced slash commands to guild: %s", guild.name)
            except discord.HTTPException as e:
                log.warning("Failed to sync slash commands to %s: %s", guild.name, e)

    async def _on_ready_always(self) -> None:
        """
        A version of on_ready that will be called on every event.
        """
        if self.on_ready_count > 0:
            log.debug("Event on_ready has fired %s times", self.on_ready_count)
        # a new session starts without a status.
        self.last_status = None
        self.create_task(self._on_ready_call_later(), name="MB_PostOnReady")

    async def _on_ready_call_later(self) -> None:
        """
        A collection of calls scheduled for execution by _on_ready_once
        """
        self.create_task(self.update_now_playing_status(), name="MB_UpdateStatus")
        async with self.aiolocks["auto_join"]:
            await self._auto_join_channels()

    async def _on_ready_sanity_checks(self) -> None:
        """
        Run all sanity checks that should be run in/just after on_ready event.
        """
        # Ensure AppInfo is loaded.
        if not self.cached_app_info:
            log.debug("Getting application info.")
            self.cached_app_info = await self.application_info()

        # Ensure folders exist
        await self._on_ready_ensure_env()

        # TODO: Server permissions check
        # TODO: pre-expand playlists in autoplaylist?

        # Ensure configs are valid / auto OwnerID is updated.
        await self._on_ready_validate_configs()

    async def _on_ready_ensure_env(self) -> None:
        """
        Startup check to make sure guild/server specific directories are
        available in the data directory.
        Additionally populate a text file to map guild ID to their names.
        """
        log.debug("Ensuring data folders exist")
        for guild in self.guilds:
            self.config.data_path.joinpath(str(guild.id)).mkdir(exist_ok=True)

        names_path = self.config.data_path.joinpath(DATA_FILE_SERVERS)
        with open(names_path, "w", encoding="utf8") as f:
            for guild in sorted(self.guilds, key=lambda s: int(s.id)):
                f.write(f"{guild.id}: {guild.name}\n")

        self.filecache.delete_old_audiocache(remove_dir=True)

    async def _on_ready_validate_configs(self) -> None:
        """
        Startup check to handle late validation of config and permissions.
        """
        log.debug("Validating config")
        await self.config.async_validate(self)

        log.debug("Validating permissions config")
        await self.permissions.async_validate(self)

    def _on_ready_log_configs(self) -> None:
        """
        Shows information about configs, including missing keys.
        No validation is done in this method, only display/logs.
        """

        def on_or_off(test: bool) -> str:
            return [_L("Disabled"), _L("Enabled")][test]

        print(flush=True)
        log.info("Options:")

        log.info("  Command prefix: %s", self.config.command_prefix)
        log.info(
            "  Command by @mention: %s", on_or_off(self.config.commands_via_mention)
        )
        log.info("  Command aliases: %s", on_or_off(self.config.usealias))
        log.info("  Default volume: %d%%", round(self.config.default_volume * 100))
        log.info(
            "  Skip threshold: %(num)d votes or %(percent).0f%%",
            {
                "num": self.config.skips_required,
                "percent": (self.config.skip_ratio_required * 100),
            },
        )
        log.info("    Legacy skip: %s", on_or_off(self.config.legacy_skip))
        log.info(
            "    Author insta-skip: %s",
            on_or_off(self.config.allow_author_skip),
        )
        log.info(
            "  Now Playing @mentions: %s",
            on_or_off(self.config.now_playing_mentions),
        )
        log.info(
            "  Auto-join Owner's voice channel: %s", on_or_off(self.config.auto_summon)
        )
        log.info(
            "  Auto-Playlist: %(status)s (order: %(order)s)",
            {
                "status": on_or_off(self.config.auto_playlist),
                "order": [_L("sequential"), _L("random")][
                    self.config.auto_playlist_random
                ],
            },
        )
        log.info(
            "    Save per-server queue history: %s",
            on_or_off(self.config.enable_queue_history_guilds),
        )
        log.info(
            "    Save global queue history: %s",
            on_or_off(self.config.enable_queue_history_global),
        )
        log.info(
            "    Remove URLs on extraction error: %s", on_or_off(self.config.remove_ap)
        )
        log.info(
            "    Skip playlist for user requests: %s",
            on_or_off(self.config.auto_playlist_autoskip),
        )
        log.info("  Auto-Pause: %s", on_or_off(self.config.auto_pause))
        log.info(
            "  Delete Messages: %s",
            on_or_off(self.config.delete_messages),
        )
        if self.config.delete_messages:
            log.info(
                "    Delete Invoking: %s",
                on_or_off(self.config.delete_invoking),
            )
            log.info(
                "    Delete Now Playing: %s",
                on_or_off(self.config.delete_nowplaying),
            )
        log.info("  Debug Mode: %s", on_or_off(self.config.debug_mode))
        log.info("  Songs blocklist: %s", on_or_off(self.config.song_blocklist_enabled))
        log.info("  Users blocklist: %s", on_or_off(self.config.user_blocklist_enabled))
        log.info(
            "  Downloaded songs will be %s",
            ["deleted", "saved"][self.config.save_videos],
        )
        if self.config.save_videos and self.config.storage_limit_days:
            log.info("    Delete if unused for %d days", self.config.storage_limit_days)
        if self.config.save_videos and self.config.storage_limit_bytes:
            size = format_size_from_bytes(self.config.storage_limit_bytes)
            log.info("    Delete if cache exceeds %s", size)

        log.info(
            "  Pre-download next track: %s",
            on_or_off(self.config.pre_download_next_song),
        )

        if self.config.status_message:
            log.info("  Status message: %s", self.config.status_message)
        log.info(
            "  Write current song title to file: %s",
            on_or_off(self.config.write_current_song),
        )
        log.info("  Respond with Embeds: %s", on_or_off(self.config.embeds))
        if self.config.embeds:
            if self.config.remove_embed_footer:
                log.info("    Footer Text Disabled")
            else:
                log.info("    Footer Text:  %s", self.config.footer_text)
        log.info(
            "  Spotify integration: %s",
            on_or_off(self.config.spotify_enabled),
        )
        log.info(
            "  Leave servers where Owner is not a member: %s",
            on_or_off(self.config.leavenonowners),
        )
        log.info(
            "  Disconnect from inactive channel: %s",
            on_or_off(self.config.leave_inactive_channel),
        )
        if self.config.leave_inactive_channel:
            log.info(
                "    Timeout: %s seconds",
                self.config.leave_inactive_channel_timeout,
            )
        log.info(
            "  Disconnect at end of queue: %s",
            on_or_off(self.config.leave_after_queue_empty),
        )
        log.info(
            "  Disconnect when player idles: %s",
            "Disabled" if self.config.leave_player_inactive_for == 0 else "Enabled",
        )
        if self.config.leave_player_inactive_for:
            log.info("    Timeout: %d seconds", self.config.leave_player_inactive_for)
        log.info("  Self Deafen: %s", on_or_off(self.config.self_deafen))
        log.info(
            "  Per-server command prefix: %s",
            on_or_off(self.config.enable_options_per_guild),
        )
        log.info("  Search using reactions: %s", on_or_off(not self.config.searchlist))
        log.info("    Results per search: %d", self.config.defaultsearchresults)
        log.info(
            "  Round Robin Queue: %s",
            on_or_off(self.config.round_robin_queue),
        )
        log.info("  Local media files: %s", on_or_off(self.config.enable_local_media))

        log.info(
            "  Network checking ping tests: %s",
            on_or_off(self.config.enable_network_checker),
        )

        if self.config.use_opus_audio and not self.config.use_opus_probe:
            audio_out = "Opus"
        elif self.config.use_opus_probe:
            audio_out = "Copy"
        else:
            audio_out = "PCM"
        log.info("  Audio processed with: %s", audio_out)

        log.info(
            "  Equalize audio level per-track: %s",
            on_or_off(self.config.use_experimental_equalization),
        )

        if self.config.ytdlp_proxy:
            log.info("  HTTP Proxy set to:  %s", self.config.ytdlp_proxy)
        if self.config.ytdlp_user_agent:
            log.info("  User Agent set to:  %s", self.config.ytdlp_user_agent)
        # log.info("  Max Bitrate: %s kbps (per channel)", MUSICBOT_VOICE_MAX_KBITRATE)
        print(flush=True)

    def _get_song_url_or_none(
        self, url: str, player: Optional[MusicPlayer]
    ) -> Optional[str]:
        """Return song url if provided or one is currently playing, else returns None"""
        url_or_none = self.downloader.get_url_or_none(url)
        if url_or_none:
            return url_or_none

        if player and player.current_entry and player.current_entry.url:
            return player.current_entry.url

        return None

    def _do_song_blocklist_check(self, song_subject: str) -> None:
        """
        Check if the `song_subject` is matched in the block list.

        :raises: musicbot.exceptions.CommandError
            The subject is matched by a block list entry.
        """
        if not self.config.song_blocklist_enabled:
            return

        if self.config.song_blocklist.is_blocked(song_subject):
            raise exceptions.CommandError(
                "The requested song `%(subject)s` is blocked by the song block list.",
                fmt_args={"subject": song_subject},
            )

    async def handle_vc_inactivity(self, guild: discord.Guild) -> None:
        """
        Manage a server-specific event timer when DJ-Roomba's voice channel becomes idle,
        if the bot is configured to do so.
        """
        if not guild.voice_client or not guild.voice_client.channel:
            log.warning(
                "Attempted to handle Voice Channel inactivity, but Bot is not in voice..."
            )
            return

        event = self.server_data[guild.id].get_event("inactive_vc_timer")

        if event.is_active():
            log.debug("Channel activity already waiting in guild: %s", guild)
            return
        event.activate()

        event_channel_name = _L("Unknown Channel")
        if hasattr(guild.voice_client.channel, "name"):
            event_channel_name = guild.voice_client.channel.name

        try:
            log.info(
                "Channel activity waiting %(time)d seconds to leave channel: %(channel)s",
                {
                    "time": self.config.leave_inactive_channel_timeout,
                    "channel": event_channel_name,
                },
            )
            await discord.utils.sane_wait_for(
                [event.wait()], timeout=self.config.leave_inactive_channel_timeout
            )
        except asyncio.TimeoutError:
            # could timeout after a disconnect.
            if guild.voice_client and isinstance(
                guild.voice_client.channel, (discord.VoiceChannel, discord.StageChannel)
            ):
                log.info(
                    "Channel activity timer for %s has expired. Disconnecting.",
                    guild.name,
                )
                await self.on_inactivity_timeout_expired(
                    guild.voice_client.channel, nobody_listens=True
                )
        else:
            log.info(
                "Channel activity timer canceled for: %(channel)s in %(guild)s",
                {
                    "channel": event_channel_name,
                    "guild": guild.name,
                },
            )
        finally:
            event.deactivate()
            event.clear()

    async def handle_player_inactivity(self, player: MusicPlayer) -> None:
        """
        Manage a server-specific event timer when it's MusicPlayer becomes idle,
        if the bot is configured to do so.
        """
        if self.logout_called:
            return

        if not self.config.leave_player_inactive_for:
            return
        channel = player.voice_client.channel
        guild = channel.guild
        event = self.server_data[guild.id].get_event("inactive_player_timer")

        if channel.id in self.config.autojoin_channels:
            log.debug(
                "Ignoring player inactivity in auto-joined channel:  %s",
                channel.name,
            )
            return

        if event.is_active():
            log.debug(
                "Player activity timer already waiting in guild: %s",
                guild,
            )
            return

        if player.is_playing:
            log.debug("Player is already playing, skipping inactivity timer.")
            return

        event.activate()

        try:
            log.info(
                "Player activity timer waiting %(time)d seconds to leave channel: %(channel)s",
                {
                    "time": self.config.leave_player_inactive_for,
                    "channel": channel.name,
                },
            )
            await discord.utils.sane_wait_for(
                [event.wait()], timeout=self.config.leave_player_inactive_for
            )
        except asyncio.TimeoutError:
            # Re-fetch the current player — the original reference may be stale
            # if cmd_reconnect replaced it with a new player object.
            current_player = self.get_player_in(guild)
            # the bot may have moved while the timer was running.
            if current_player and current_player.voice_client.channel:
                channel = current_player.voice_client.channel
            if (
                current_player
                and not current_player.is_playing
                and current_player.voice_client.is_connected()
                and channel.id not in self.config.autojoin_channels
            ):
                log.info(
                    "Player activity timer for %s has expired. Disconnecting.",
                    guild.name,
                )
                await self.on_inactivity_timeout_expired(channel)
            else:
                log.info(
                    "Player activity timer canceled for: %(channel)s in %(guild)s",
                    {"channel": channel.name, "guild": guild.name},
                )
        else:
            log.info(
                "Player activity timer canceled for: %(channel)s in %(guild)s",
                {"channel": channel.name, "guild": guild.name},
            )
        finally:
            event.deactivate()
            event.clear()

    async def reset_player_inactivity(self, player: MusicPlayer) -> None:
        """
        Handle reset of the server-specific inactive player timer if it is enabled.
        """
        if not self.config.leave_player_inactive_for:
            return
        guild = player.voice_client.channel.guild
        event = self.server_data[guild.id].get_event("inactive_player_timer")
        if event.is_active() and not event.is_set():
            event.set()
            log.debug("Player activity timer is being reset.")

    @command_helper(desc=_Dd("Returns general information about DJ Roomba."))
    async def cmd_botinfo(self) -> CommandResponse:
        """
        Displays DJ Roomba bot info including version, GitHub links, and credits.
        """
        return Response(
            f"DJ Roomba `{BOTVERSION}` — a Python-based Discord music bot, a fork of Just-Some-Bots/MusicBot, "
            "with additional features and a cleaner Discord presence.\n\n"
            f"DJ-Roomba GitHub: `https://github.com/Jimgersnap/DJ-Roomba`\n"
            f"MusicBot GitHub: `https://github.com/Just-Some-Bots/MusicBot`\n\n"
            "DJ Roomba avatar created by VeryBear: `https://www.teepublic.com/user/verybear`",
            delete_after=60,
        )

    @command_helper(
        usage=["{cmd}", "{cmd} [POSITION]"],
        desc=_Dd(
            "Promotes the last song in the queue to the front.\n"
            "If a position is specified, promotes the song at that position to play next.\n"
        ),
    )
    async def cmd_promote(
        self,
        ssd_: Optional[GuildSpecificData],
        player: MusicPlayer,
        position: str = "",
    ) -> CommandResponse:
        """
        Promotes a song to the top of the queue to play next.
        """
        if player.is_stopped:
            raise exceptions.CommandError(
                "Nothing is currently playing so the queue cannot be modified.",
                delete_after=20,
            )

        length = len(player.playlist.entries)
        if length < 2:
            raise exceptions.CommandError(
                "Nothing can be promoted since there are not enough songs in the queue.",
                delete_after=20,
            )

        entries_list = list(player.playlist.entries)
        if not position:
            # promote the last entry to the front
            entry = entries_list.pop()
            entries_list.insert(0, entry)
        else:
            try:
                pos = int(position)
            except ValueError as e:
                raise exceptions.CommandError(
                    "That's not a valid song position. Please choose a number between `2` and `%(max)s`.",
                    fmt_args={"max": length},
                    delete_after=20,
                ) from e

            if pos == 1:
                raise exceptions.CommandError(
                    "That song is already going to play next.",
                    delete_after=20,
                )
            if pos < 1 or pos > length:
                raise exceptions.CommandError(
                    "I can't find that song in the queue. Please choose a number between `2` and `%(max)s`.",
                    fmt_args={"max": length},
                    delete_after=20,
                )
            entry = entries_list.pop(pos - 1)
            entries_list.insert(0, entry)

        player.playlist.entries = deque(entries_list)
        await self.serialize_queue(player.voice_client.guild)

        try:
            time_until = await player.playlist.estimate_time_until(1, player)
            eta_str = format_song_duration(time_until)
        except Exception:  # pylint: disable=broad-except
            eta_str = "unknown"

        return Response(
            f"**{entry.title}** has been promoted to the top of the queue.\n\nEstimated time until playing: `{eta_str}`",
            delete_after=20,
        )

    @command_helper(
        desc=_Dd(
            "Stops the current song and clears the entire queue.\n"
            "You must be in a voice channel to use this command.\n"
        ),
    )
    async def cmd_stop(
        self,
        ssd_: Optional[GuildSpecificData],
        player: MusicPlayer,
        author: discord.Member,
    ) -> CommandResponse:
        """
        Skips the current song and clears the queue entirely.
        """
        if not author.voice:
            raise exceptions.CommandError(
                "You must be in a voice channel to stop the queue session.",
                delete_after=20,
            )

        if not player.current_entry:
            raise exceptions.CommandError(
                "I'm not playing anything right now.", delete_after=20
            )

        player.repeatsong = False
        player.loopqueue = False
        player.skip()
        player.playlist.clear()

        return Response(
            f"The current song has been stopped and the queue has been cleared in `{player.voice_client.channel.name}`.\n"
            f"Start a new session by queuing songs with `{self._get_prefix(ssd_)}play`.",
            delete_after=30,
        )

    @command_helper(
        desc=_Dd(
            "Disconnects from the current voice channel and reconnects.\n"
            "Useful if the bot becomes unresponsive or loses audio.\n"
        ),
    )
    async def cmd_reconnect(
        self,
        ssd_: Optional[GuildSpecificData],
        guild: discord.Guild,
    ) -> CommandResponse:
        """
        Disconnects and reconnects the bot to the voice channel.
        """
        player = self.get_player_in(guild)
        if not player:
            raise exceptions.CommandError(
                "I am not connected to a voice channel.",
                delete_after=15,
            )

        voice_channel = player.voice_client.channel
        # a song that starts for nobody is paused again, a pause by a user must stay.
        was_paused = player.is_paused and not player.paused_auto
        # if it cannot join now, the next player gets the songs.
        saved_entries = self._keep_songs(player, guild)
        await self.disconnect_voice_client(guild)
        await asyncio.sleep(1)

        # Reset the inactivity event so the new player can register its own timer.
        # The old timer coroutine holds a stale player reference and may still be
        # running; clearing the event here unblocks handle_player_inactivity for
        # the new player.
        inactivity_event = self.server_data[guild.id].get_event("inactive_player_timer")
        inactivity_event.deactivate()
        inactivity_event.clear()

        new_player = await self.get_player(voice_channel, create=True)
        if saved_entries and not was_paused:
            new_player.play()
        else:
            self.create_task(
                self.handle_player_inactivity(new_player),
                name="MB_HandleInactivePlayer",
            )

        return Response(
            f"Reconnected to `{voice_channel.name}`."
            + (
                f" Queue restored with **{len(saved_entries)}** song(s)."
                if saved_entries
                else ""
            ),
            delete_after=20,
        )

    @command_helper(
        desc=_Dd(
            "Reset the auto playlist queue by copying it back into player memory.\n"
            "This command will be removed in a future version, replaced by the autoplaylist command(s)."
        )
    )
    async def cmd_resetplaylist(
        self,
        ssd_: Optional[GuildSpecificData],
        guild: discord.Guild,
        player: MusicPlayer,
    ) -> CommandResponse:
        """
        Deprecated command, to be replaced with autoplaylist restart sub-command.
        """
        player.autoplaylist = list(self.server_data[guild.id].autoplaylist)
        return Response(
            _D("\N{OK HAND SIGN}", ssd_),
            force_text=True,
        )

    @command_helper(
        usage=["{cmd} [COMMAND]"],
        desc=_Dd(
            "Show usage and description of a command, or list all available commands.\n"
        ),
    )
    async def cmd_help(
        self,
        ssd_: Optional[GuildSpecificData],
        message: discord.Message,
        guild: Optional[discord.Guild],
        command: Optional[str] = None,
    ) -> CommandResponse:
        """
        Display help text for usage of DJ-Roomba or specific commmands.
        """
        commands = []
        is_all = False
        is_emoji = False
        alias_of = ""
        if not guild:
            prefix = self.config.command_prefix
        else:
            prefix = self.server_data[guild.id].command_prefix
        # Its OK to skip unicode emoji here, they render correctly inside of code boxes.
        emoji_regex = re.compile(r"^(<a?:.+:\d+>|:.+:)$")
        if emoji_regex.match(prefix):
            is_emoji = True

        def _get_aliases(cmd: str) -> str:
            aliases = ""
            if cmd and self.config.usealias:
                alias_list = self.aliases.for_command(cmd)
                if alias_list:
                    aliases = _D("**Aliases for this command:**\n", ssd_)
                    for alias in alias_list:
                        aliases += _D(
                            "`%(alias)s` alias of `%(command)s %(args)s`\n",
                            ssd_,
                        ) % {
                            "alias": alias[0],
                            "command": cmd,
                            "args": alias[1],
                        }
            return aliases

        if command:
            command = command.lower()
            if command == "all":
                is_all = True
                commands = await self.gen_cmd_list(message, list_all_cmds=True)

            else:
                a_command = command
                cmd = getattr(self, "cmd_" + command, None)
                # check for aliases if natural command is not found.
                if not cmd and self.config.usealias:
                    a_command, alias_arg_str = self.aliases.from_alias(command)
                    cmd = getattr(self, "cmd_" + a_command, None)
                    if cmd:
                        alias_of = " ".join([a_command, alias_arg_str]).strip()

                aid = message.author.id
                if cmd and (
                    not hasattr(cmd, "dev_cmd")
                    or self.config.owner_id == aid
                    or aid in self.config.dev_ids
                ):
                    alias_usage = ""
                    if alias_of:
                        alias_usage = _D(
                            "**Alias of command:**\n  `%(command)s`\n", ssd_
                        ) % {
                            "command": alias_of,
                        }

                    return Response(
                        # TRANSLATORS: template string for command-specific help output.
                        _D("%(is_alias)s\n%(docs)s\n%(alias_list)s", ssd_)
                        % {
                            "is_alias": alias_usage,
                            "docs": await self.gen_cmd_help(a_command, guild),
                            "alias_list": _get_aliases(a_command),
                        },
                        delete_after=self.config.delete_delay_long,
                    )

                raise exceptions.CommandError("No such command")

        elif message.author.id == self.config.owner_id:
            commands = await self.gen_cmd_list(message, list_all_cmds=True)

        else:
            commands = await self.gen_cmd_list(message)

        example_help_cmd = f"`{prefix}help [COMMAND]`"
        example_help_all = f"`{prefix}help all`"
        if is_emoji:
            example_help_cmd = f"{prefix}`help [COMMAND]`"
            example_help_all = f"{prefix}`help all`"
        else:
            prefix = f"`{prefix}`"

        all_note = ""
        if not is_all:
            all_note = _D(
                "The list above shows only commands permitted for your use.\n"
                "For a list of all commands, run: %(example_all)s\n",
                ssd_,
            ) % {"example_all": example_help_all}

        desc = _D(
            "**Commands by name:** *(without prefix)*\n"
            "```\n%(command_list)s\n```\n"
            "**Command Prefix:** %(prefix)s\n\n"
            "For help with a particular command, run: %(example_command)s\n"
            "%(all_note)s",
            ssd_,
        ) % {
            "command_list": ", ".join(commands),
            "prefix": prefix,
            "example_command": example_help_cmd,
            "all_note": all_note,
        }

        return Response(desc, delete_after=self.config.delete_delay_long)

    @command_helper(
        # fmt: off
        usage=[
            "{cmd} add <@USER>\n"
            + _Dd("    Block a mentioned user."),

            "{cmd} remove <@USER>\n"
            + _Dd("    Unblock a mentioned user."),

            "{cmd} status <@USER>\n"
            + _Dd("    Show the block status of a mentioned user."),
        ],
        # fmt: on
        desc=_Dd(
            "Manage the users in the user block list.\n"
            "Blocked users are forbidden from using all bot commands.\n"
        ),
        remap_subs={"+": "add", "-": "remove", "?": "status"},
    )
    async def cmd_blockuser(
        self,
        ssd_: Optional[GuildSpecificData],
        user_mentions: UserMentions,
        option: str,
        leftover_args: List[str],
    ) -> CommandResponse:
        """
        Usage:
            {command_prefix}blockuser [add | remove | status] @UserName [@UserName2 ...]

        Manage users in the block list.
        Blocked users are forbidden from using all bot commands.
        """

        if not user_mentions and not leftover_args:
            raise exceptions.CommandError(
                "You must mention a user or provide their ID number.",
            )

        option = option.lower()
        if option not in ["+", "-", "?", "add", "remove", "status"]:
            raise exceptions.CommandError(
                "Invalid sub-command given. Use `%(prefix)shelp blockuser` for usage examples.",
                fmt_args={"prefix": self._get_prefix(ssd_)},
            )

        # users who left can only be removed by the ID or name in the block list.
        unknown_users: Set[str] = set()
        for p_user in map(mentions_to_ids, leftover_args):
            u = self.get_user(int(p_user)) if p_user.isdecimal() else None
            if u and u not in user_mentions:
                user_mentions.append(u)
            elif not u and option in ["-", "remove"]:
                unknown_users.add(p_user)
        unknown_users &= self.config.user_blocklist.items

        if not user_mentions and not unknown_users:
            raise exceptions.CommandError(
                "I couldn't find the user(s) you specified.",
            )

        for user in user_mentions.copy():
            if option in ["+", "add"] and user.id == self.config.owner_id:
                raise exceptions.CommandError(
                    "The owner cannot be added to the block list."
                )

            if option in ["+", "add"] and self.config.user_blocklist.is_blocked(user):
                log.info(
                    "Not adding user to block list, already blocked:  %(id)s/%(name)s",
                    {"id": user.id, "name": user.name},
                )
                user_mentions.remove(user)

            if option in ["-", "remove"] and not self.config.user_blocklist.is_blocked(
                user
            ):
                log.info(
                    "Not removing user from block list, not listed:  %(id)s/%(name)s",
                    {"id": user.id, "name": user.name},
                )
                user_mentions.remove(user)

        # allow management regardless, but tell the user if it will apply.
        if self.config.user_blocklist_enabled:
            status_msg = _D("User block list is currently enabled.", ssd_)
        else:
            status_msg = _D("User block list is currently disabled.", ssd_)

        old_len = len(self.config.user_blocklist)
        user_ids = {str(user.id) for user in user_mentions}

        if option in ["+", "add"]:
            if not user_mentions:
                raise exceptions.CommandError(
                    "Cannot add the users you listed, they are already added."
                )

            async with self.aiolocks["user_blocklist"]:
                is_saved = self.config.user_blocklist.append_items(user_ids)
            if not is_saved:
                raise exceptions.CommandError(
                    "The block list file could not be changed, check logs for more info..."
                )

            n_users = len(self.config.user_blocklist) - old_len
            return Response(
                _D(
                    "%(number)s user(s) have been added to the block list.\n"
                    "%(status)s",
                    ssd_,
                )
                % {
                    "number": n_users,
                    "status": status_msg,
                }
            )

        if not unknown_users and self.config.user_blocklist.is_disjoint(user_mentions):
            return Response(_D("None of those users are in the blacklist.", ssd_))

        if option in ["?", "status"]:
            ustatus = ""
            for user in user_mentions:
                blocked = _D("User: `%(user)s` is not blocked.\n", ssd_)
                if self.config.user_blocklist.is_blocked(user):
                    blocked = _D("User: `%(user)s` is blocked.\n", ssd_)
                ustatus += blocked % {"user": user.name}
            return Response(
                _D("**Block list status:**\n%(status)s\n%(users)s", ssd_)
                % {"status": status_msg, "users": ustatus},
            )

        async with self.aiolocks["user_blocklist"]:
            # users can be listed by name too.
            user_names = {user.name for user in user_mentions}
            is_saved = self.config.user_blocklist.remove_items(
                user_ids | user_names | unknown_users
            )
        if not is_saved:
            raise exceptions.CommandError(
                "The block list file could not be changed, check logs for more info..."
            )

        n_users = old_len - len(self.config.user_blocklist)
        return Response(
            _D(
                "%(number)s user(s) have been removed from the block list.\n%(status)s",
                ssd_,
            )
            % {"number": n_users, "status": status_msg}
        )

    @command_helper(
        usage=["{cmd} <add | remove> [SUBJECT]\n"],
        desc=_Dd(
            "Manage a block list applied to song requests and extracted song data.\n"
            "A subject may be a song URL or a word or phrase found in the track title.\n"
            "If subject is omitted, any currently playing track URL will be added instead.\n"
            "\n"
            "The song block list matches loosely, but is case-sensitive.\n"
            "This means adding 'Pie' will match 'cherry Pie' but not 'piecrust' in checks.\n"
        ),
        remap_subs={"+": "add", "-": "remove"},
    )
    async def cmd_blocksong(
        self,
        ssd_: Optional[GuildSpecificData],
        guild: discord.Guild,
        _player: Optional[MusicPlayer],
        option: str,
        leftover_args: List[str],
        song_subject: str = "",
    ) -> CommandResponse:
        """
        Command for managing the song block list.
        """
        if leftover_args:
            song_subject = " ".join([song_subject, *leftover_args])

        if not song_subject:
            valid_url = self._get_song_url_or_none(song_subject, _player)
            if not valid_url:
                raise exceptions.CommandError(
                    "You must provide a song subject if no song is currently playing.",
                )
            song_subject = valid_url

        option = option.lower()
        if option not in ["+", "-", "add", "remove"]:
            raise exceptions.CommandError(
                "Invalid sub-command given. Use `%(prefix)shelp blocksong` for usage examples.",
                fmt_args={"prefix": self._get_prefix(ssd_)},
            )

        # allow management regardless, but tell the user if it will apply.
        if self.config.song_blocklist_enabled:
            status_msg = "Song block list is currently enabled."
        else:
            status_msg = "Song block list is currently disabled."

        if option in ["+", "add"]:
            if self.config.song_blocklist.is_blocked(song_subject):
                raise exceptions.CommandError(
                    "Subject `%(subject)s` is already in the song block list.",
                    fmt_args={"subject": song_subject},
                )

            # remove song from auto-playlist if it is blocked
            if (
                self.config.auto_playlist_remove_on_block
                and _player
                and _player.current_entry
                and song_subject == _player.current_entry.url
                and _player.current_entry.from_auto_playlist
            ):
                await self.server_data[guild.id].autoplaylist.remove_track(
                    song_subject,
                    ex=UserWarning("Removed and added to block list."),
                    delete_from_ap=True,
                )

            async with self.aiolocks["song_blocklist"]:
                is_saved = self.config.song_blocklist.append_items([song_subject])
            if not is_saved:
                raise exceptions.CommandError(
                    "The block list file could not be changed, check logs for more info..."
                )

            return Response(
                _D(
                    "Added subject `%(subject)s` to the song block list.\n%(status)s",
                    ssd_,
                )
                % {"subject": song_subject, "status": status_msg}
            )

        # handle "remove" and "-"
        # is_blocked() also finds a part of the subject.
        if song_subject not in self.config.song_blocklist.items:
            raise exceptions.CommandError(
                "The subject is not in the song block list and cannot be removed.",
            )

        async with self.aiolocks["song_blocklist"]:
            is_saved = self.config.song_blocklist.remove_items([song_subject])
        if not is_saved:
            raise exceptions.CommandError(
                "The block list file could not be changed, check logs for more info..."
            )

        return Response(
            _D(
                "Subject `%(subject)s` has been removed from the block list.\n%(status)s",
                ssd_,
            )
            % {"subject": song_subject, "status": status_msg}
        )

    @command_helper(
        # fmt: off
        usage=[
            "{cmd} <add | remove> [URL]\n"
            + _Dd("    Adds or removes the specified song or currently playing song to/from the current playlist.\n"),

            "{cmd} add all\n"
            + _Dd("    Adds the entire queue to the guilds playlist.\n"),

            "{cmd} queue [NAME]\n"
            + _Dd(
                "    Add all tracks in the given auto playlist to the normal playback queue.\n"
                "    If playlist name is omitted, the currently loaded playlist is used.\n"
            ),

            "{cmd} clear [NAME]\n"
            + _Dd(
                "    Clear all songs from the named playlist file.\n"
                "    If playlist name is omitted, the currently loaded playlist is emptied.\n"
            ),

            "{cmd} show\n"
            + _Dd("    Show the currently selected playlist and a list of existing playlist files.\n"),

            "{cmd} restart\n"
            + _Dd(
                "    Reload the auto playlist queue, restarting at the first track unless randomized.\n"
            ),

            "{cmd} set <NAME>\n"
            + _Dd("    Set a playlist as default for this guild and reloads the guild auto playlist.\n"),

            "{cmd} reload [NAME]\n"
            + _Dd(
                "    Reload the given playlist from disk into memory, but does not update the current auto playlist queue."
            ),
        ],
        # fmt: on
        desc=_Dd(
            "Manage auto playlist files and per-guild settings.\n"
            "Auto playlists use their own queue, only playing when the main queue is empty."
        ),
        remap_subs={"+": "add", "-": "remove"},
    )
    async def cmd_autoplaylist(
        self,
        ssd_: Optional[GuildSpecificData],
        guild: discord.Guild,
        author: discord.Member,
        channel: GuildMessageableChannels,
        message: discord.Message,
        _player: Optional[MusicPlayer],
        option: str,
        opt_url: str = "",
        leftover_args: Sequence[str] = (),
    ) -> CommandResponse:
        """
        Manage auto playlists globally and per-guild.
        """
        option = option.lower()
        if option not in ["+", "add"]:
            # the name of a playlist can have more than one word.
            opt_url = " ".join([opt_url, *leftover_args])

        if option not in [
            "+",
            "-",
            "add",
            "remove",
            "clear",
            "show",
            "set",
            "restart",
            "queue",
            "reload",
        ]:
            raise exceptions.CommandError(
                "Invalid sub-command given. Use `%(prefix)shelp autoplaylist` for usage examples.",
                fmt_args={"prefix": self._get_prefix(ssd_)},
            )

        def _get_url() -> str:
            # only use the current song when no link was given.
            url = self._get_song_url_or_none(opt_url, None if opt_url else _player)

            if not url:
                raise exceptions.CommandError("The supplied song link is invalid")
            return url

        def _find_playlist_name(name: str) -> str:
            if not name.lower().endswith(".txt"):
                name += ".txt"
            self.playlist_mgr.discover_playlists()
            names = [f"{stem}.txt" for stem in self.playlist_mgr.playlist_names]
            if name not in names:
                # the name may be typed with other upper or lower case letters.
                name = next((n for n in names if n.lower() == name.lower()), name)
            return name

        def _get_playlist_name() -> str:
            if not opt_url and ssd_:
                return ssd_.autoplaylist.filename

            name = _find_playlist_name(opt_url)
            if not self.playlist_mgr.playlist_exists(name):
                raise exceptions.CommandError(
                    "No playlist file exists with the name: `%(playlist)s`",
                    fmt_args={"playlist": name},
                )
            return name

        def _remove_from_players(pl: AutoPlaylist, url: str = "") -> None:
            """Remove `url`, or all songs, from the copies that the players have."""
            for guild_id, player in self.players.items():
                if self.server_data[guild_id].autoplaylist is pl:
                    player.autoplaylist = [
                        u for u in player.autoplaylist if url and u != url
                    ]

        if option in ["+", "add"] and opt_url.lower() == "all":
            if not _player or not _player.playlist.entries:
                raise exceptions.CommandError(
                    "The queue is empty. Add some songs with `%(prefix)splay`!",
                    fmt_args={"prefix": self._get_prefix(ssd_)},
                )

            added_songs = set()
            for e in _player.playlist.entries:
                if e.url not in self.server_data[guild.id].autoplaylist:
                    await self.server_data[guild.id].autoplaylist.add_track(e.url)
                    added_songs.add(e.url)

            if not added_songs:
                return Response(
                    _D("All songs in the queue are already in the autoplaylist.", ssd_)
                )

            return Response(
                _D("Added %(number)d songs to the autoplaylist.", ssd_)
                % {"number": len(added_songs)},
            )

        if option in ["+", "add"]:
            url = _get_url()
            self._do_song_blocklist_check(url)
            if url not in self.server_data[guild.id].autoplaylist:
                await self.server_data[guild.id].autoplaylist.add_track(url)
                return Response(
                    _D("Added `%(url)s` to the autoplaylist.", ssd_) % {"url": url},
                )
            raise exceptions.CommandError(
                "This song is already in the autoplaylist.",
            )

        if option in ["-", "remove"]:
            # a line in the playlist file is not always a link.
            url = opt_url
            if url not in self.server_data[guild.id].autoplaylist:
                url = _get_url()
            if url in self.server_data[guild.id].autoplaylist:
                await self.server_data[guild.id].autoplaylist.remove_track(
                    url,
                    ex=UserWarning(
                        f"Removed by command from user:  {author.id}/{author.name}#{author.discriminator}"
                    ),
                    delete_from_ap=True,
                )
                _remove_from_players(self.server_data[guild.id].autoplaylist, url)
                return Response(
                    _D("Removed `%(url)s` from the autoplaylist.", ssd_) % {"url": url},
                )
            raise exceptions.CommandError(
                "This song is not yet in the autoplaylist.",
            )

        if option == "restart":
            apl = self.server_data[guild.id].autoplaylist
            await apl.load(force=True)
            if _player:
                _player.autoplaylist = list(apl)
            return Response(
                _D(
                    "Loaded a fresh copy of the playlist: `%(file)s`",
                    ssd_,
                )
                % {"file": apl.filename}
            )

        if option == "show":
            self.playlist_mgr.discover_playlists()
            filename = " "
            if ssd_:
                filename = ssd_.autoplaylist.filename
            names = "\n".join([f"`{pl}`" for pl in self.playlist_mgr.playlist_names])
            return Response(
                _D(
                    "**Current Playlist:** `%(playlist)s`\n"
                    "**Available Playlists:**\n%(names)s",
                    ssd_,
                )
                % {"playlist": filename, "names": names},
                delete_after=self.config.delete_delay_long,
            )

        if option == "set":
            if not opt_url:
                raise exceptions.CommandError(
                    "You must provide a playlist filename.",
                )

            opt_url = _find_playlist_name(opt_url)

            # Update the server specific data.
            pl = self.playlist_mgr.get_playlist(opt_url)
            self.server_data[guild.id].autoplaylist = pl
            await self.server_data[guild.id].save_guild_options_file()
            await pl.load()

            # Update the player copy if needed.
            if _player and self.config.auto_playlist:
                _player.autoplaylist = list(pl)

            new_msg = ""
            if not self.playlist_mgr.playlist_exists(opt_url):
                new_msg = _D(
                    "\nThis playlist is new, you must add songs to save it to disk!",
                    ssd_,
                )
            return Response(
                _D(
                    "The playlist for this server has been updated to: `%(name)s`%(note)s",
                    ssd_,
                )
                % {"name": opt_url, "note": new_msg},
            )

        if option == "clear":
            plname = _get_playlist_name()
            pl = self.playlist_mgr.get_playlist(plname)
            await pl.clear_all_tracks(f"Playlist was cleared by user: {author}")
            _remove_from_players(pl)
            return Response(
                _D("The playlist `%(playlist)s` has been cleared.", ssd_)
                % {"playlist": plname}
            )

        if option == "queue":
            if not author.voice or not author.voice.channel:
                raise exceptions.CommandError(
                    "You must be in a voice channel to use this command."
                )
            permissions = self.permissions.for_user(author)
            voice_channel = author.voice.channel
            await self.get_player(voice_channel, create=permissions.summonplay)
            plname = _get_playlist_name()

            premsg = _D(
                "The tracks in playlist `%(playlist)s` will be added to the queue.\n"
                "Please wait while DJ-Roomba processes the playlist.",
                ssd_,
            ) % {"playlist": plname}
            await self.safe_send_message(
                channel,
                Response(premsg, reply_to=message),
            )

            try:
                info = await self.downloader.extract_info(
                    f"mbapl://{plname}", download=False, process=True
                )
            except Exception as e:
                # TODO: i18n for translated exceptions.
                info = None
                log.exception("Issue with extract_info(): ")
                if isinstance(e, exceptions.MusicbotException):
                    raise
                raise exceptions.CommandError(
                    "Failed to extract info due to error:\n%(raw_error)s",
                    fmt_args={"raw_error": e},
                ) from e

            entries: List[EntryTypes] = []
            if info:
                # the bot may have left the channel in the meantime.
                player = await self.get_player(voice_channel, create=True)
                if player.karaoke_mode and not permissions.bypass_karaoke_mode:
                    raise exceptions.PermissionsError(
                        "Karaoke mode is enabled, please try again when its disabled!",
                    )
                await self._do_playlist_checks(player, author, info)
                entries, _pos = await player.playlist.import_from_info(
                    info,
                    head=False,
                    channel=channel,
                    author=author,
                )
                await self.serialize_queue(guild)
                if len(entries) and player.is_stopped:
                    player.play()

            return Response(
                _D(
                    "Added %(number)d track(s) to the queue from playlist `%(playlist)s`",
                    ssd_,
                )
                % {"number": len(entries), "playlist": plname}
            )

        if option == "reload":
            plname = _get_playlist_name()
            pl = self.playlist_mgr.get_playlist(plname)
            await pl.load(force=True)
            if not pl.loaded:
                raise exceptions.CommandError(
                    "The playlist could not be loaded, check logs for more info..."
                )
            return Response(_D("The playlist has been reloaded from disk.", ssd_))

        return None

    @owner_only
    @command_helper(
        desc=_Dd(
            "Generate an invite link that can be used to add this bot to another server."
        ),
        allow_dm=True,
    )
    async def cmd_joinserver(
        self, ssd_: Optional[GuildSpecificData]
    ) -> CommandResponse:
        """
        Generate an oauth invite link for the bot in chat.
        """
        url = await self.generate_invite_link()
        return Response(
            _D("Click here to add me to a discord server:\n%(url)s", ssd_)
            % {"url": url},
        )

    @command_helper(
        desc=_Dd(
            "Toggle karaoke mode on or off. While enabled, only karaoke members may queue songs.\n"
            "Groups with BypassKaraokeMode permission control which members are Karaoke members.\n"
        )
    )
    async def cmd_karaoke(
        self, ssd_: Optional[GuildSpecificData], player: MusicPlayer
    ) -> CommandResponse:
        """
        Toggle the player's karaoke mode.
        """
        player.karaoke_mode = not player.karaoke_mode
        if player.karaoke_mode:
            return Response(_D("\N{OK HAND SIGN} Karaoke mode is now enabled.", ssd_))
        return Response(
            _D("\N{OK HAND SIGN} Karaoke mode is now disabled.", ssd_),
        )

    async def _do_playlist_checks(
        self,
        player: MusicPlayer,
        author: discord.Member,
        result_info: "downloader.YtdlpResponseDict",
    ) -> bool:
        """
        Check if the given `author` has permissions to play the entries
        in `result_info` or not.

        :returns:  True is allowed to continue.
        :raises:  PermissionsError  if permissions deny the playlist.
        """
        num_songs = result_info.playlist_count or result_info.entry_count
        permissions = self.permissions.for_user(author)

        # TODO: correct the language here, since this could be playlist or search results?
        # I have to do extra checks anyways because you can request an arbitrary number of search results
        if not permissions.allow_playlists and num_songs > 1:
            raise exceptions.PermissionsError(
                "You are not allowed to request playlists"
            )

        if (
            permissions.max_playlist_length
            and num_songs > permissions.max_playlist_length
        ):
            raise exceptions.PermissionsError(
                "Playlist has too many entries (%(songs)s but max is %(max)s)",
                fmt_args={"songs": num_songs, "max": permissions.max_playlist_length},
            )

        # This is a little bit weird when it says (x + 0 > y), I might add the other check back in
        if (
            permissions.max_songs
            and player.playlist.count_for_user(author) + num_songs
            > permissions.max_songs
        ):
            raise exceptions.PermissionsError(
                "The playlist entries will exceed your queue limit.\n"
                "There are %(songs)s in the list, and %(queued)s already in queue.\n"
                "The limit is %(max)s for your group.",
                fmt_args={
                    "songs": num_songs,
                    "queued": player.playlist.count_for_user(author),
                    "max": permissions.max_songs,
                },
            )
        return True

    async def _handle_guild_auto_pause(self, player: MusicPlayer, _lc: int = 0) -> None:
        """
        Check the current voice client channel for members and determine
        if the player should be paused automatically.
        This is distinct from Guild availability pausing, which happens
        when Discord or the network has outages.
        """
        if not self.config.auto_pause:
            if player.paused_auto:
                player.paused_auto = False
            return

        if self.network_outage:
            log.debug("Ignoring auto-pause due to network outage.")
            return

        if not player.voice_client or not player.voice_client.channel:
            log.voicedebug(  # type: ignore[attr-defined]
                "MusicPlayer has no VoiceClient or has no channel data, cannot process auto-pause."
            )
            if player.paused_auto:
                player.paused_auto = False
            return

        channel = player.voice_client.channel
        guild = channel.guild

        lock = self.aiolocks[f"auto_pause:{guild.id}"]
        if lock.locked():
            log.debug("Already processing auto-pause, ignoring this event.")
            return

        async with lock:
            if not player.voice_client.is_connected():
                if self.loop:
                    naptime = 3 * (1 + _lc)
                    log.warning(
                        "%sVoiceClient not connected, waiting %s seconds to handle auto-pause in guild:  %s",
                        "[Bug] " if _lc > 12 else "",
                        naptime,
                        player.voice_client.guild,
                    )
                    try:
                        await asyncio.sleep(naptime)
                    except asyncio.CancelledError:
                        log.debug("Auto-pause waiting was cancelled.")
                        return

                    _lc += 1
                    f_player = self.get_player_in(player.voice_client.guild)
                    if player != f_player:
                        log.info(
                            "A new MusicPlayer is being connected, ignoring old auto-pause event."
                        )
                        return

                    if f_player is not None:
                        self.create_task(
                            self._handle_guild_auto_pause(f_player, _lc=_lc),
                            name="MB_HandleGuildAutoPause",
                        )
                return

        is_empty = is_empty_voice_channel(
            channel, include_bots=self.config.bot_exception_ids
        )
        if is_empty and player.is_playing:
            log.info(
                "Playing in an empty voice channel, running auto pause for guild: %s",
                guild,
            )
            player.pause()
            player.paused_auto = True

        elif not is_empty and player.paused_auto:
            log.info("Previously auto paused player is unpausing for guild: %s", guild)
            player.paused_auto = False
            if player.is_paused:
                player.resume()

    async def _do_cmd_unpause_check(
        self,
        player: Optional[MusicPlayer],
        channel: MessageableChannel,
        author: discord.Member,
        message: discord.Message,
    ) -> None:
        """
        Checks for paused player and resumes it while sending a notice.

        This function should not be called from _cmd_play().
        """
        if not self.config.auto_unpause_on_play:
            return

        if not player or not player.voice_client or not player.voice_client.channel:
            return

        if not author.voice or not author.voice.channel:
            return

        # TODO: check this
        if player and player.voice_client and player.voice_client.channel:
            pvc = player.voice_client.channel
            avc = author.voice.channel
            perms = self.permissions.for_user(author)
            ssd = None
            if channel.guild:
                ssd = self.server_data[channel.guild.id]
            if pvc != avc and perms.summonplay:
                await self.cmd_summon(ssd, author.guild, author, message)
                return

            if pvc != avc and not perms.summonplay:
                return

        if player and player.is_paused:
            player.resume()
            await self.safe_send_message(
                channel,
                Response(
                    _D(
                        "Bot was previously paused, resuming playback now.",
                        self.server_data[player.voice_client.channel.guild.id],
                    )
                ),
            )

    @command_helper(
        usage=["{cmd} <URL | SEARCH>"],
        desc=_Dd(
            "Add a song to be played in the queue. If no song is playing or paused, playback will be started.\n"
            "\n"
            "You may supply a URL to a video or audio file or the URL of a service supported by yt-dlp.\n"
            "Playlist links will be extracted into multiple links and added to the queue.\n"
            "If you enter a non-URL, the input will be used as search criteria on YouTube and the first result played.\n"
            "DJ-Roomba also supports Spotify URIs and URLs, but audio is fetched from YouTube regardless.\n"
        ),
    )
    async def cmd_play(
        self,
        message: discord.Message,
        player: MusicPlayer,
        channel: GuildMessageableChannels,
        guild: discord.Guild,
        author: discord.Member,
        permissions: PermissionGroup,
        leftover_args: List[str],
        song_url: str,
    ) -> CommandResponse:
        """
        The default play command logic.
        """
        await self._do_cmd_unpause_check(player, channel, author, message)

        return await self._cmd_play(
            message,
            player,
            channel,
            guild,
            author,
            permissions,
            leftover_args,
            song_url,
            head=False,
        )

    @command_helper(
        usage=["{cmd} [URL]"],
        desc=_Dd(
            "Play command that shuffles playlist entries before adding them to the queue.\n"
        ),
    )
    async def cmd_shuffleplay(
        self,
        ssd_: Optional[GuildSpecificData],
        message: discord.Message,
        player: MusicPlayer,
        channel: GuildMessageableChannels,
        guild: discord.Guild,
        author: discord.Member,
        permissions: PermissionGroup,
        leftover_args: List[str],
        song_url: str,
    ) -> CommandResponse:
        """
        Usage:
            {command_prefix}shuffleplay playlist_link

        Like play command but explicitly shuffles entries before adding them to the queue.
        """
        await self._do_cmd_unpause_check(player, channel, author, message)

        await self._cmd_play(
            message,
            player,
            channel,
            guild,
            author,
            permissions,
            leftover_args,
            song_url,
            head=False,
            shuffle_entries=True,
        )

        return Response(
            _D("Shuffled playlist items into the queue from `%(request)s`", ssd_)
            % {"request": " ".join([song_url, *leftover_args])},
        )

    @command_helper(
        usage=["{cmd} <URL | SEARCH>"],
        desc=_Dd(
            "A play command that adds the song as the next to play rather than last.\n"
            "Read help for the play command for information on supported inputs.\n"
        ),
    )
    async def cmd_playnext(
        self,
        message: discord.Message,
        player: MusicPlayer,
        channel: GuildMessageableChannels,
        guild: discord.Guild,
        author: discord.Member,
        permissions: PermissionGroup,
        leftover_args: List[str],
        song_url: str,
    ) -> CommandResponse:
        """
        Add a song directly as the next entry in the queue, if one is playing.
        """
        await self._do_cmd_unpause_check(player, channel, author, message)

        return await self._cmd_play(
            message,
            player,
            channel,
            guild,
            author,
            permissions,
            leftover_args,
            song_url,
            head=True,
        )

    @command_helper(
        usage=["{cmd} <URL | SEARCH>"],
        desc=_Dd(
            "A play command which skips any current song and plays immediately.\n"
            "Read help for the play command for information on supported inputs.\n"
        ),
    )
    async def cmd_playnow(
        self,
        message: discord.Message,
        player: MusicPlayer,
        channel: GuildMessageableChannels,
        guild: discord.Guild,
        author: discord.Member,
        permissions: PermissionGroup,
        leftover_args: List[str],
        song_url: str,
    ) -> CommandResponse:
        """
        Play immediately, skip any playing track.  Don't check skip perms.
        """
        await self._do_cmd_unpause_check(player, channel, author, message)

        # attempt to queue the song, but used the front of the queue and skip current playback.
        return await self._cmd_play(
            message,
            player,
            channel,
            guild,
            author,
            permissions,
            leftover_args,
            song_url,
            head=True,
            skip_playing=True,
        )

    @command_helper(
        usage=["{cmd} <TIME>"],
        desc=_Dd(
            "Restarts the current song at the given time.\n"
            "If time starts with + or - seek will be relative to current playback time.\n"
            "Time can be given in seconds, like 90 or 90.5, or in minutes and seconds, like 1:30.\n"
            "Due to codec specifics in ffmpeg, this may not be accurate.\n"
        ),
    )
    async def cmd_seek(
        self,
        ssd_: Optional[GuildSpecificData],
        guild: discord.Guild,
        player: MusicPlayer,
        leftover_args: List[str],
        seek_time: str = "",
    ) -> CommandResponse:
        """
        Allows for playback seeking functionality in non-streamed entries.
        """
        # TODO: perhaps a means of listing chapters and seeking to them. like `seek ch1` & `seek list`
        if not player or not player.current_entry:
            raise exceptions.CommandError(
                "Cannot use seek if there is nothing playing.",
            )

        if player.current_entry.duration is None:
            raise exceptions.CommandError(
                "Cannot use seek on current track, it has an unknown duration.",
            )

        if not isinstance(
            player.current_entry, (URLPlaylistEntry, LocalFilePlaylistEntry)
        ):
            raise exceptions.CommandError("Seeking is not supported for streams.")

        # take in all potential arguments.
        if leftover_args:
            args = leftover_args
            args.insert(0, seek_time)
            seek_time = " ".join(args)

        if not seek_time:
            raise exceptions.CommandError(
                "Cannot use seek without a time to position playback.",
            )

        relative_seek: int = 0
        f_seek_time: float = 0
        if seek_time.startswith("-"):
            relative_seek = -1
        if seek_time.startswith("+"):
            relative_seek = 1

        # the sign is used below, so the time must not have it too.
        time_text = seek_time[1:] if relative_seek else seek_time
        if not is_time(time_text):
            raise exceptions.CommandError(
                "Could not convert `%(input)s` to a valid time in seconds.",
                fmt_args={"input": seek_time},
            )

        if "." in time_text:
            try:
                p1, p2 = time_text.rsplit(".", maxsplit=1)
                i_seek_time = format_time_to_seconds(p1)
                f_seek_time = float(f"0.{p2}")
                f_seek_time += i_seek_time
            except (ValueError, TypeError) as e:
                raise exceptions.CommandError(
                    "Could not convert `%(input)s` to a valid time in seconds.",
                    fmt_args={"input": seek_time},
                ) from e
        else:
            f_seek_time = 0.0 + format_time_to_seconds(time_text)

        if relative_seek != 0:
            f_seek_time = player.progress + (relative_seek * f_seek_time)

        if f_seek_time > player.current_entry.duration or f_seek_time < 0:
            td = format_song_duration(player.current_entry.duration_td)
            prog = format_song_duration(player.progress)
            raise exceptions.CommandError(
                "Cannot seek to `%(input)s` (`%(seconds)s` seconds) in the current track with a length of `%(progress)s / %(total)s`",
                fmt_args={
                    "input": seek_time,
                    "seconds": f"{f_seek_time:.2f}",
                    "progress": prog,
                    "total": td,
                },
            )

        player.restart_song(f_seek_time)

        return Response(
            _D(
                "Seeking to time `%(input)s` (`%(seconds).2f` seconds) in the current song.",
                ssd_,
            )
            % {
                "input": seek_time,
                "seconds": f_seek_time,
            },
        )

    @command_helper(
        usage=["{cmd} [all | song | playlist | on | off]"],
        desc=_Dd(
            "Set playlist or song looping, or turn it off.\n"
            "If no option is provided, each use switches to the next mode: song, playlist, off.\n"
        ),
    )
    async def cmd_repeat(
        self, ssd_: Optional[GuildSpecificData], player: MusicPlayer, option: str = ""
    ) -> CommandResponse:
        """
        switch through the various repeat modes.
        """
        option = option.lower() if option else ""

        if not player.current_entry:
            return Response(
                _D(
                    "I'm not playing anything right now. Queue something with `%(prefix)splay`.",
                    ssd_,
                )
                % {"prefix": self._get_prefix(ssd_)},
            )

        if option not in ["all", "playlist", "on", "off", "song", ""]:
            raise exceptions.CommandError(
                "Invalid sub-command. Use `%(prefix)shelp repeat` for usage examples.",
                fmt_args={"prefix": self._get_prefix(ssd_)},
            )

        if option in ["all", "playlist"]:
            player.loopqueue = True
            player.repeatsong = False
            return Response(_D("Playlist is now repeating.", ssd_))

        if option in ["on", "song"]:
            player.repeatsong = True
            player.loopqueue = False
            return Response(_D("I'll now loop the current song.", ssd_))

        if option == "off":
            if not player.repeatsong and not player.loopqueue:
                raise exceptions.CommandError("I'm not currently looping a song.")

            message = _D("I'll no longer loop the current song.", ssd_)
            if player.loopqueue:
                message = _D("Playlist is no longer repeating.", ssd_)
            player.repeatsong = False
            player.loopqueue = False
            return Response(message)

        # without an option, go through the modes:  song, playlist, off.
        if player.repeatsong:
            player.loopqueue = True
            player.repeatsong = False
            return Response(_D("Playlist is now repeating.", ssd_))

        if player.loopqueue:
            if len(player.playlist.entries) > 0:
                message = _D("Playlist is no longer repeating.", ssd_)
            else:
                message = _D("Song is no longer repeating.", ssd_)
            player.loopqueue = False
        else:
            player.repeatsong = True
            message = _D("Song is now repeating.", ssd_)

        return Response(message)

    @command_helper(
        # fmt: off
        usage=[
            "{cmd} <FROM> <TO>\n"
            + _Dd("    Move song at position FROM to position TO.\n"),
        ],
        # fmt: on
        desc=_Dd(
            "Move a song to another position in the queue.\n"
            "Use the queue command to find track position numbers.\n"
        ),
    )
    async def cmd_move(
        self,
        ssd_: Optional[GuildSpecificData],
        player: MusicPlayer,
        command: str,
        leftover_args: List[str],
    ) -> CommandResponse:
        """
        Moves a song to another position within the playlist.
        """
        if not player.current_entry:
            return Response(
                _D(
                    "There are no songs queued. Queue something with `%(prefix)splay`.",
                    ssd_,
                )
                % {"prefix": self._get_prefix(ssd_)},
            )

        indexes = []
        try:
            indexes.append(int(command) - 1)
            indexes.append(int(leftover_args[0]) - 1)
        except (ValueError, IndexError) as e:
            raise exceptions.CommandError(
                "Song positions must be whole numbers."
            ) from e

        for i in indexes:
            if i < 0 or i > len(player.playlist.entries) - 1:
                raise exceptions.CommandError(
                    "That position is outside the queue range."
                )

        song = player.playlist.delete_entry_at_index(indexes[0])

        player.playlist.insert_entry_at_index(indexes[1], song)
        await self.serialize_queue(player.voice_client.guild)
        return Response(
            _D(
                "Successfully moved song from position %(from)s in queue to position %(to)s!",
                ssd_,
            )
            % {"from": indexes[0] + 1, "to": indexes[1] + 1},
        )

    # Not a command :)
    async def _cmd_play_compound_link(
        self,
        ssd_: Optional[GuildSpecificData],
        message: discord.Message,
        player: MusicPlayer,
        channel: GuildMessageableChannels,
        guild: discord.Guild,
        author: discord.Member,
        permissions: PermissionGroup,
        leftover_args: List[str],
        song_url: str,
        head: bool,
        shuffle_entries: bool,
    ) -> None:
        """
        Helper function to check for playlist IDs embedded in video links.
        If a "compound" URL is detected, ask the user if they want the
        associated playlist to be queued as well.
        """
        # TODO: maybe add config to auto yes or no and bypass this.

        async def _prompt_for_playing(
            prompt: str, next_url: str, ignore_vid: str = ""
        ) -> None:
            msg = await self.safe_send_message(
                channel, Response(prompt, delete_after=self.config.delete_delay_long)
            )
            if not msg:
                log.warning(
                    "Could not prompt for playlist playback, no message to add reactions to."
                )
                return

            def _check_react(reaction: discord.Reaction, user: discord.Member) -> bool:
                return (
                    msg == reaction.message
                    and author == user
                    and reaction.emoji
                    in (EMOJI_CHECK_MARK_BUTTON, EMOJI_CROSS_MARK_BUTTON)
                )

            try:
                emoji = await self._wait_for_click(
                    msg,
                    [EMOJI_CHECK_MARK_BUTTON, EMOJI_CROSS_MARK_BUTTON],
                    _check_react,
                    timeout=60,
                )
                if emoji == EMOJI_CHECK_MARK_BUTTON:
                    await self._cmd_play(
                        message,
                        player,
                        channel,
                        guild,
                        author,
                        permissions,
                        leftover_args,
                        next_url,
                        head,
                        shuffle_entries=shuffle_entries,
                        ignore_video_id=ignore_vid,
                    )
                    await self.safe_delete_message(msg)
                elif emoji == EMOJI_CROSS_MARK_BUTTON:
                    await self.safe_delete_message(msg)
            except asyncio.TimeoutError:
                await self.safe_delete_message(msg)
            except exceptions.MusicbotException as e:
                await self.safe_send_message(
                    channel, ErrorResponse(_D(e.message, ssd_) % e.fmt_args)
                )

        # Check for playlist in youtube watch link.
        # https://youtu.be/VID?list=PLID
        # https://www.youtube.com/watch?v=VID&list=PLID
        playlist_regex = re.compile(
            r"(?:youtube.com/watch\?v=|youtu\.be/)([^?&]{6,})[&?]{1}(list=PL[^&]+)",
            re.I | re.X,
        )
        matches = playlist_regex.search(song_url)
        if matches:
            pl_url = "https://www.youtube.com/playlist?" + matches.group(2)
            ignore_vid = matches.group(1)
            self.create_task(
                _prompt_for_playing(
                    _D(
                        "This link contains a Playlist ID:\n"
                        "`%(url)s`\n\nDo you want to queue the playlist too?",
                        ssd_,
                    )
                    % {"url": song_url},
                    pl_url,
                    ignore_vid,
                )
            )

    # Not a command. :)
    async def _cmd_play(
        self,
        message: discord.Message,
        player: MusicPlayer,
        channel: GuildMessageableChannels,
        guild: discord.Guild,
        author: discord.Member,
        permissions: PermissionGroup,
        leftover_args: List[str],
        song_url: str,
        head: bool,
        shuffle_entries: bool = False,
        ignore_video_id: str = "",
        skip_playing: bool = False,
    ) -> CommandResponse:
        """
        This function handles actually adding any given URL or song subject to
        the player playlist if extraction was successful and various checks pass.

        :param: head:  Toggle adding the song(s) to the front of the queue, not the end.
        :param: shuffle_entries:  Shuffle entries before adding them to the queue.
        :param: ignore_video_id:  Ignores a video in a playlist if it has this ID.
        :param: skip_playing:  Skip current playback if a new entry is added.
        """
        ssd_ = self.server_data[guild.id]
        await self.safe_send_typing(channel)
        player = self._get_player_to_add(guild)

        if not self.config.enable_local_media and song_url.lower().startswith(
            "file://"
        ):
            raise exceptions.CommandError(
                "Local media playback is not enabled.",
            )

        # Validate song_url is actually a URL, or otherwise a search string.
        valid_song_url = self.downloader.get_url_or_none(song_url)
        if valid_song_url:
            song_url = valid_song_url
            self._do_song_blocklist_check(song_url)

            # Handle if the link has a playlist ID in addition to a video ID.
            await self._cmd_play_compound_link(
                ssd_,
                message,
                player,
                channel,
                guild,
                author,
                permissions,
                leftover_args,
                song_url,
                head,
                shuffle_entries,
            )

        # correctly format non-URL input as search or local file input
        # make sure spotify URI input is not treated as search terms.
        if not valid_song_url and not song_url.lower().startswith("spotify:"):
            # treat all arguments as a search string.
            if leftover_args:
                song_url = " ".join([song_url, *leftover_args])
                leftover_args = []  # prevent issues later.

            # format as a search input if not a file:// input
            if song_url and not (
                self.config.enable_local_media
                and song_url.lower().startswith("file://")
            ):
                song_url = f"{self.config.default_search_service}:{song_url}"

            self._do_song_blocklist_check(song_url)

        # Validate spotify links are supported before we try them.
        if "open.spotify.com" in song_url.lower():
            if self.config.spotify_enabled:
                if not Spotify.is_url_supported(song_url):
                    raise exceptions.CommandError(
                        "Spotify URL is invalid or not currently supported."
                    )
            else:
                raise exceptions.CommandError(
                    "Detected a Spotify URL, but Spotify is not enabled."
                )

        # This lock prevent spamming play commands to add entries that exceeds time limit/ maximum song limit
        async with self.aiolocks[_func_() + ":" + str(author.id)]:
            if (
                permissions.max_songs
                and player.playlist.count_for_user(author) >= permissions.max_songs
            ):
                raise exceptions.PermissionsError(
                    "You have reached your enqueued song limit (%(max)s)",
                    fmt_args={"max": permissions.max_songs},
                )

            if player.karaoke_mode and not permissions.bypass_karaoke_mode:
                raise exceptions.PermissionsError(
                    "Karaoke mode is enabled, please try again when its disabled!",
                )

            # Get processed info from ytdlp
            info = None
            try:
                info = await self.downloader.extract_info(
                    song_url, download=False, process=True
                )
            except Exception as e:
                # TODO: i18n for translated exceptions.
                info = None
                log.exception("Issue with extract_info(): ")
                if isinstance(e, exceptions.MusicbotException):
                    raise
                raise exceptions.CommandError(
                    "Failed to extract info due to error:\n%(raw_error)s",
                    fmt_args={"raw_error": e},
                ) from e

            if not info:
                raise exceptions.CommandError(
                    "That video cannot be played. Try using the stream command.",
                )
            player = self._get_player_to_add(guild)

            # ensure the extractor has been allowed via permissions.
            permissions.can_use_extractor(info.extractor)

            # if the result has "entries" but it's empty, it might be a failed search.
            if "entries" in info and not info.entry_count:
                if check_extractor(info.extractor, "search"):
                    # TOOD: UI, i18n stuff
                    raise exceptions.CommandError(
                        "Search returned no results with %(extractor)s for:  %(url)s",
                        fmt_args={"url": song_url, "extractor": info.extractor},
                    )

            # If the result has usable entries, we assume it is a playlist
            # but with only one entry is may be a search result.
            listlen = 1
            track_title = ""
            if info.has_entries and info.entry_count > 1:
                await self._do_playlist_checks(player, author, info)

                num_songs = info.playlist_count or info.entry_count

                if shuffle_entries:
                    random.shuffle(info["entries"])

                # TODO: I can create an event emitter object instead, add event functions, and every play list might be asyncified
                # Also have a "verify_entry" hook with the entry as an arg and returns the entry if its ok
                start_time = time.time()
                entry_list, position = await player.playlist.import_from_info(
                    info,
                    channel=channel,
                    author=author,
                    head=head,
                    ignore_video_id=ignore_video_id,
                )

                await self.serialize_queue(guild)
                time_taken = time.time() - start_time
                listlen = len(entry_list)

                log.info(
                    "Processed %(number)d of %(total)d songs in %(time).3f seconds at %(time_per).2f s/song",
                    {
                        "number": listlen,
                        "total": num_songs,
                        "time": time_taken,
                        "time_per": time_taken / listlen if listlen else 1,
                    },
                )

                if not entry_list:
                    raise exceptions.CommandError(
                        "No songs were added, all songs were over max duration (%(max)s seconds)",
                        fmt_args={"max": permissions.max_song_length},
                    )

                reply_text = _D(
                    "Your requested playlist containing **%(number)s** songs has been added to the queue.\n"
                    "Position in queue: %(position)s",
                    ssd_,
                )

            # If it's an entry
            else:
                # youtube:playlist extractor but it's actually an entry
                # ^ wish I had a URL for this one.
                if info.get("extractor", "").startswith("youtube:playlist"):
                    log.noise(  # type: ignore[attr-defined]
                        "Extracted an entry with 'youtube:playlist' as extractor key"
                    )

                # Check the block list again, with the info this time.
                self._do_song_blocklist_check(info.url)
                self._do_song_blocklist_check(info.title)

                if (
                    permissions.max_song_length
                    and info.duration_td.total_seconds() > permissions.max_song_length
                ):
                    raise exceptions.PermissionsError(
                        "Song duration exceeds limit (%(length)s > %(max)s)",
                        fmt_args={
                            "length": info.duration,
                            "max": permissions.max_song_length,
                        },
                    )

                entry, position = await player.playlist.add_entry_from_info(
                    info, channel=channel, author=author, head=head
                )

                reply_text = _D(
                    "Added **%(track)s** to the queue.\n"
                    "Position in queue: %(position)s",
                    ssd_,
                )
                track_title = _D(entry.title, ssd_)

            log.debug("Added song(s) at position %s", position)
            # the queue may hold songs that never started, so any position counts.
            was_stopped = player.is_stopped
            if was_stopped:
                player.play()

            if position == 1 and was_stopped:
                pos_str = _D(
                    "**Up next.**\n\nIf the song doesn't play immediately, it may still be downloading. Please wait...",
                    ssd_,
                )

            # shift the playing track to the end of queue and skip current playback.
            elif (
                skip_playing
                and (player.is_playing or player.is_paused)
                and player.current_entry
            ):
                # it may have been started in the middle, by seek for example.
                if not isinstance(player.current_entry, StreamPlaylistEntry):
                    player.current_entry.set_start_time(0)
                player.playlist.entries.append(player.current_entry)
                player.repeatsong = False

                # handle history playlist updates.
                if (
                    self.config.enable_queue_history_global
                    or self.config.enable_queue_history_guilds
                ):
                    self.server_data[guild.id].current_playing_url = ""

                player.skip()
                pos_str = _D("**Skipping to your requested song now.**", ssd_)

            else:
                try:
                    time_until = await player.playlist.estimate_time_until(
                        position, player
                    )
                    pos_str = _D(
                        "**%(position)s** — estimated time until playing: `%(eta)s`",
                        ssd_,
                    ) % {
                        "position": position,
                        "eta": format_song_duration(time_until),
                    }
                except exceptions.InvalidDataError:
                    pos_str = _D(
                        "**%(position)s** — cannot estimate time until playing.",
                        ssd_,
                    ) % {"position": position}
                    log.warning(
                        "Cannot estimate time until playing for position: %d", position
                    )

        reply_text %= {
            "number": listlen,
            "track": track_title,
            "position": pos_str,
        }

        return Response(reply_text)

    @command_helper(
        usage=["{cmd} <URL>"],
        desc=_Dd(
            "Add a media URL to the queue as a Stream.\n"
            "The URL may be actual streaming media, like Twitch, Youtube, or a shoutcast like service.\n"
            "You can also use non-streamed media to play it without downloading it.\n"
            "Note: FFmpeg may drop the stream randomly or if connection hiccups happen.\n"
        ),
    )
    async def cmd_stream(
        self,
        ssd_: Optional[GuildSpecificData],
        player: MusicPlayer,
        channel: GuildMessageableChannels,
        author: discord.Member,
        permissions: PermissionGroup,
        message: discord.Message,
        song_url: str,
    ) -> CommandResponse:
        """
        Tries to add media to the queue as a stream entry type.
        """

        # yt-dlp guesses what other text means, and could open any address.
        if not self.downloader.get_url_or_none(song_url) and not (
            self.config.enable_local_media and song_url.lower().startswith("file://")
        ):
            raise exceptions.CommandError("The supplied song link is invalid")

        await self._do_cmd_unpause_check(player, channel, author, message)

        # TODO: make sure these permissions checks are used in all play* functions.
        if (
            permissions.max_songs
            and player.playlist.count_for_user(author) >= permissions.max_songs
        ):
            raise exceptions.PermissionsError(
                "You have reached your enqueued song limit (%(max)s)",
                fmt_args={"max": permissions.max_songs},
            )

        if player.karaoke_mode and not permissions.bypass_karaoke_mode:
            raise exceptions.PermissionsError(
                "Karaoke mode is enabled, please try again when its disabled!",
            )

        await self.safe_send_typing(channel)
        # TODO: find more streams to test.
        # NOTE: this will return a URL if one was given but ytdl doesn't support it.
        try:
            info = await self.downloader.extract_info(
                song_url, download=False, process=True, as_stream=True
            )
        # TODO: i18n handle translation of exceptions
        except Exception as e:
            log.exception("Failed to get info from the stream request: %s", song_url)
            raise exceptions.CommandError(
                "Failed to extract info due to error:\n%(raw_error)s",
                fmt_args={"raw_error": e},
            ) from e

        if info.has_entries:
            raise exceptions.CommandError(
                "Streaming playlists is not yet supported.",
            )
            # TODO: could process these and force them to be stream entries...

        # yt-dlp has no extractor for a link it does not know.
        permissions.can_use_extractor(info.extractor or "generic")

        self._do_song_blocklist_check(info.url)
        # if its a "forced stream" this would be a waste.
        if info.url != info.title:
            self._do_song_blocklist_check(info.title)

        player = self._get_player_to_add(channel.guild)
        await player.playlist.add_stream_from_info(
            info, channel=channel, author=author, head=False
        )

        if player.is_stopped:
            player.play()

        return Response(
            _D(
                "Connected to the stream successfully.\n**%(track)s**\n\nEnd the stream by typing `%(prefix)sskip`.",
                ssd_,
            )
            % {"track": info.title, "prefix": self._get_prefix(ssd_)},
        )

    # TODO: cmd_streamnext maybe

    @command_helper(
        # fmt: off
        usage=[
            "{cmd} [SERVICE] [NUMBER] <QUERY>\n"
            + _Dd("    Search with service for a number of results with the search query.\n"),

            "{cmd} [NUMBER] \"<QUERY>\"\n"
            + _Dd(
                "    Search YouTube for query but get a custom number of results.\n"
                "    Note: the double-quotes are required in this case.\n"
            ),
        ],
        # fmt: on
        desc=_Dd(
            "Search a supported service and select from results to add to queue.\n"
            "Service and number arguments can be omitted, default number is 3 results.\n"
            "Select from these services:\n"
            "- yt, youtube (default)\n"
            "- sc, soundcloud\n"
            "- yh, yahoo\n"
            "- gv, google\n"
            "- nv, nico\n"
            "- bb, bili\n"
        ),
    )
    async def cmd_search(
        self,
        ssd_: Optional[GuildSpecificData],
        message: discord.Message,
        player: MusicPlayer,
        channel: GuildMessageableChannels,
        guild: discord.Guild,
        author: discord.Member,
        permissions: PermissionGroup,
        leftover_args: List[str],
    ) -> CommandResponse:
        """
        Facilitate search with yt-dlp and some select services.
        This starts an interactive message where reactions are used to navigate
        and select from the results.  Only the calling member may react.
        """

        if (
            permissions.max_songs
            and player.playlist.count_for_user(author) >= permissions.max_songs
        ):
            raise exceptions.PermissionsError(
                "You have reached your playlist item limit (%(max)s)",
                fmt_args={"max": permissions.max_songs},
            )

        if player.karaoke_mode and not permissions.bypass_karaoke_mode:
            raise exceptions.PermissionsError(
                "Karaoke mode is enabled, please try again when its disabled!",
            )

        def argcheck() -> None:
            if not leftover_args:
                raise exceptions.CommandError(
                    "Please specify a search query. Use `%(prefix)shelp search` for more information.",
                    fmt_args={"prefix": self._get_prefix(ssd_)},
                )

        argcheck()

        service = self.config.default_search_service
        max_items = permissions.max_search_items
        items_requested = min(self.config.defaultsearchresults, max_items)
        services = {
            "bili": "bilisearch",
            "bb": "bilisearch",
            "nico": "nicosearch",
            "nv": "nicosearch",
            "youtube": "ytsearch",
            "google": "gvsearch",
            "soundcloud": "scsearch",
            "yahoo": "yvsearch",
            "yt": "ytsearch",
            "sc": "scsearch",
            "yh": "yvsearch",
            "gv": "gvsearch",
        }
        service_keys = [*services.keys(), *list(set(services.values()))]

        # handle optional [SERVICE] arg
        if leftover_args[0].lower() in service_keys:
            service = leftover_args.pop(0).lower()
            argcheck()

        # handle optional [RESULTS]
        if leftover_args[0].isdecimal():
            items_requested = max(int(leftover_args.pop(0)), 1)
            argcheck()

            if items_requested > max_items:
                raise exceptions.CommandError(
                    "You cannot search for more than %(max)s videos",
                    fmt_args={"max": max_items},
                )

        # Look jake, if you see this and go "what the fuck are you doing"
        # and have a better idea on how to do this, I'd be delighted to know.
        # I don't want to just do ' '.join(leftover_args).strip("\"'")
        # Because that eats both quotes if they're there
        # where I only want to eat the outermost ones
        if leftover_args[0][0] in "'\"":
            lchar = leftover_args[0][0]
            leftover_args[0] = leftover_args[0].lstrip(lchar)
            leftover_args[-1] = leftover_args[-1].rstrip(lchar)

        ssd = self.server_data[guild.id]
        srvc = services.get(service, service)
        args_str = " ".join(leftover_args)
        search_query = f"{srvc}{items_requested}:{args_str}"

        self._do_song_blocklist_check(args_str)

        search_msg = await self.safe_send_message(
            channel,
            Response(_D("Searching for videos...", ssd)),
        )
        await self.safe_send_typing(channel)

        try:  # pylint: disable=no-else-return
            info = await self.downloader.extract_info(
                search_query, download=False, process=True
            )

        except (
            exceptions.ExtractionError,
            exceptions.SpotifyError,
            youtube_dl.utils.YoutubeDLError,
            youtube_dl.networking.exceptions.RequestError,
        ) as e:
            if search_msg:
                error = str(e)
                if isinstance(e, exceptions.MusicbotException):
                    error = _D(e.message, ssd_) % e.fmt_args
                await self.safe_edit_message(
                    search_msg,
                    ErrorResponse(
                        _D("Search failed due to an error: %(error)s", ssd_)
                        % {"error": error},
                    ),
                    send_if_fail=True,
                )
            return None

        else:
            if search_msg:
                await self.safe_delete_message(search_msg)

        entries = info.get_entries_objects() if info else []
        if not entries:
            return Response(_D("No videos found.", ssd_))

        # Decide if the list approach or the reaction approach should be used
        if self.config.searchlist:
            # Text messages have the lowest limit. Leave some room for other text.
            title_size = max((DISCORD_MSG_CHAR_LIMIT - 300) // len(entries) - 30, 10)
            lines = [_D("To select a song, type the corresponding number.", ssd_), ""]
            for index, entry in enumerate(entries, 1):
                # format_song_duration removes the hour section
                # if the song is shorter than an hour
                lines.append(
                    _D("**%(index)s**. **%(track)s** | %(length)s", ssd_)
                    % {
                        "index": index,
                        "track": str(entry["title"])[:title_size],
                        "length": format_song_duration(entry.duration_td),
                    },
                )
            content = Response(
                "\n".join(lines) + _D("\n**0**. Cancel", ssd_),
                title=_D("Search results from %(service)s:", ssd_)
                % {"service": service},
            )
            result_message = await self.safe_send_message(channel, content)

            # Check to verify that received message is valid.
            def check(reply: discord.Message) -> bool:
                return (
                    reply.channel.id == channel.id
                    and reply.author == message.author
                    and reply.content.isdecimal()
                    and 0 <= int(reply.content) <= info.entry_count
                )

            # Wait for a response from the author.
            try:
                choice = await self.wait_for(
                    "message",
                    timeout=self.config.delete_delay_long,
                    check=check,
                )
            except asyncio.TimeoutError:
                if result_message:
                    await self.safe_delete_message(result_message)
                return None

            if int(choice.content) == 0:
                # Choice 0 will cancel the search
                if self.config.delete_invoking:
                    await self.safe_delete_message(choice)
                if result_message:
                    await self.safe_delete_message(result_message)
            else:
                # Here we have a valid choice lets queue it.
                if self.config.delete_invoking:
                    await self.safe_delete_message(choice)
                if result_message:
                    await self.safe_delete_message(result_message)
                await self.cmd_play(
                    message,
                    player,
                    channel,
                    guild,
                    author,
                    permissions,
                    [],
                    entries[int(choice.content) - 1]["url"],
                )

                return Response(
                    _D("Added song [%(track)s](%(url)s) to the queue.", ssd_)
                    % {
                        "track": entries[int(choice.content) - 1]["title"],
                        "url": entries[int(choice.content) - 1]["url"],
                    },
                )
        else:
            # patch for loop-defined cell variable.
            res_msg_ids = []
            # Original code
            for entry in entries:
                result_message = await self.safe_send_message(
                    channel,
                    Response(
                        _D("Result %(number)s of %(total)s: %(url)s", ssd)
                        % {
                            "number": entries.index(entry) + 1,
                            "total": info.entry_count,
                            "url": entry["url"],
                        },
                    ),
                )
                if not result_message:
                    continue

                res_msg_ids.append(result_message.id)

                def check_react(
                    reaction: discord.Reaction, user: discord.Member
                ) -> bool:
                    return (
                        user == message.author and reaction.message.id in res_msg_ids
                    )  # why can't these objs be compared directly?

                reactions = [
                    EMOJI_CHECK_MARK_BUTTON,
                    EMOJI_CROSS_MARK_BUTTON,
                    EMOJI_STOP_SIGN,
                ]

                try:
                    emoji = await self._wait_for_click(
                        result_message, reactions, check_react, timeout=60
                    )
                except asyncio.TimeoutError:
                    await self.safe_delete_message(result_message)
                    return None

                if emoji == EMOJI_CHECK_MARK_BUTTON:  # check
                    # play the next and respond, stop the search entry loop.
                    await self.safe_delete_message(result_message)
                    await self.cmd_play(
                        message,
                        player,
                        channel,
                        guild,
                        author,
                        permissions,
                        [],
                        entry["url"],
                    )
                    return Response(
                        _D("Alright, coming right up!", ssd_),
                    )

                if emoji == EMOJI_CROSS_MARK_BUTTON:  # cross
                    # delete last result and move on to next
                    await self.safe_delete_message(result_message)
                else:  # stop
                    # delete last result and stop showing results.
                    await self.safe_delete_message(result_message)
                    break
        return None

    @command_helper(desc=_Dd("Show information on what is currently playing."))
    async def cmd_np(
        self,
        ssd_: Optional[GuildSpecificData],
        _player: Optional[MusicPlayer],
        channel: MessageableChannel,
        guild: discord.Guild,
    ) -> CommandResponse:
        """
        Displays data on the current track if any.
        """
        # TODO: this may still need more tweaks for better i18n support.
        # Something to address the fragmented nature of strings in embeds.
        if _player and _player.current_entry:
            entry = _player.current_entry
            content = self.make_np_message(ssd_, _player, entry, show_progress=True)
            await self._delete_np_message(guild)
            await self._send_np_message(_player, entry, channel, content)
            return None

        if _player and _player.starting_entry:
            return Response(self.get_ready_text(ssd_, _player.starting_entry))

        return Response(
            _D(
                "There are no songs queued! Queue something with `%(prefix)splay`.",
                ssd_,
            )
            % {"prefix": self._get_prefix(ssd_)}
        )

    @command_helper(
        desc=_Dd(
            "Alias for the np command. Displays information on the currently playing song."
        )
    )
    async def cmd_nowplaying(
        self,
        ssd_: Optional[GuildSpecificData],
        _player: Optional[MusicPlayer],
        channel: MessageableChannel,
        guild: discord.Guild,
    ) -> CommandResponse:
        """
        Alias of cmd_np with DJ-Roomba branding.
        """
        return await self.cmd_np(ssd_, _player, channel, guild)

    @command_helper(desc=_Dd("Shows a progress bar for the currently playing song."))
    async def cmd_songprogress(
        self,
        ssd_: Optional[GuildSpecificData],
        _player: Optional[MusicPlayer],
    ) -> CommandResponse:
        """
        Shows only the progress bar and timing for the current song.
        """
        if _player and _player.starting_entry:
            return Response(self.get_ready_text(ssd_, _player.starting_entry))

        if not _player or not _player.current_entry:
            return Response(
                _D(
                    "There are no songs queued! Queue something with `%(prefix)splay`.",
                    ssd_,
                )
                % {"prefix": self._get_prefix(ssd_)}
            )

        return Response(
            self._get_progress_text(_player, _player.current_entry),
            title=_D(_player.current_entry.title, ssd_)[:DISCORD_EMBED_TITLE_LIMIT],
        )

    @command_helper(desc=_Dd("Tell DJ-Roomba to join the channel you're in."))
    async def cmd_summon(
        self,
        ssd_: Optional[GuildSpecificData],
        guild: discord.Guild,
        author: discord.Member,
        message: Optional[discord.Message],
    ) -> CommandResponse:
        """
        With a lock, join the caller's voice channel.
        This method will create a MusicPlayer and VoiceClient pair if needed.
        """

        lock_key = f"summon:{guild.id}"

        if self.aiolocks[lock_key].locked():
            log.debug("Waiting for summon lock: %s", lock_key)

        async with self.aiolocks[lock_key]:
            log.debug("Summon lock acquired for: %s", lock_key)

            if not author.voice or not author.voice.channel:
                raise exceptions.CommandError(
                    "You are not connected to voice. Try joining a voice channel!",
                )

            # either move an existing VoiceClient / MusicPlayer pair or make them.
            next_entry: Optional[EntryTypes] = None
            player = self.get_player_in(guild)
            if player and player.voice_client and guild == author.voice.channel.guild:
                # NOTE:  .move_to() does not support setting self-deafen flag,
                # nor respect flags set in initial connect call.
                # TODO: keep tabs on how this changes in later versions of d.py.
                # await player.voice_client.move_to(author.voice.channel)
                # Discord does not tell us when it refuses to move the bot.
                self._check_voice_permissions(author.voice.channel)
                await guild.change_voice_state(
                    channel=author.voice.channel,
                    self_deaf=self.config.self_deafen,
                )
            else:
                player = await self.get_player(
                    author.voice.channel,
                    create=True,
                    deserialize=self.config.persistent_queue,
                )

                if player.is_stopped:
                    next_entry = player.playlist.peek()
                self.start_player(player)

            log.info(
                "Joining %(guild)s/%(channel)s",
                {
                    "guild": author.voice.channel.guild.name,
                    "channel": author.voice.channel.name,
                },
            )

            if message:
                self.server_data[guild.id].last_np_channel = message.channel

            text = _D("Connected to `%(channel)s`", ssd_) % {
                "channel": author.voice.channel
            }
            if next_entry:
                text += "\n" + self.get_ready_text(ssd_, next_entry)
            return Response(text)

    @command_helper(
        desc=_Dd(
            "Makes DJ-Roomba follow a user when they change channels in a server.\n"
        )
    )
    async def cmd_follow(
        self,
        ssd_: Optional[GuildSpecificData],
        guild: discord.Guild,
        author: discord.Member,
        user_mentions: UserMentions,
    ) -> CommandResponse:
        """
        Bind a user to be followed by DJ-Roomba between channels in a server.
        """
        # Follow the invoking user.
        # If owner mentioned a user, bind to the mentioned user instead.
        bind_to_member = author
        if author.id == self.config.owner_id and user_mentions:
            m = user_mentions.pop(0)
            if not isinstance(m, discord.Member):
                raise exceptions.CommandError(
                    "I can only follow members of this server.",
                )
            bind_to_member = m

        # If DJ-Roomba is already following this user, un-follow instead.
        followed_user = self.server_data[guild.id].follow_user
        if followed_user is not None and followed_user.id == bind_to_member.id:
            # TODO:  maybe check the current channel for users and decide if
            # we should automatically move back to guilds auto_join_channel.
            self.server_data[guild.id].follow_user = None
            return Response(
                _D(
                    "No longer following user `%(user)s`",
                    ssd_,
                )
                % {"user": bind_to_member.name}
            )

        self.server_data[guild.id].follow_user = bind_to_member
        return Response(
            _D(
                "Will follow user `%(user)s` between voice channels.",
                ssd_,
            )
            % {"user": bind_to_member.name}
        )

    @command_helper(desc=_Dd("Pause playback if a track is currently playing."))
    async def cmd_pause(
        self, ssd_: Optional[GuildSpecificData], player: MusicPlayer
    ) -> CommandResponse:
        """
        Pauses playback of the current song.
        """

        if player.is_playing:
            player.pause()
            return Response(
                _D("Paused music in `%(channel)s`", ssd_)
                % {"channel": player.voice_client.channel},
            )

        raise exceptions.CommandError("I'm not playing anything right now.")

    @command_helper(desc=_Dd("Resumes playback if the player was previously paused."))
    async def cmd_resume(
        self, ssd_: Optional[GuildSpecificData], player: MusicPlayer
    ) -> CommandResponse:
        """
        Resume a paused player.
        """

        if player.is_paused:
            player.resume()
            return Response(
                _D("Resumed music in `%(channel)s`", ssd_)
                % {"channel": player.voice_client.channel.name},
            )

        if player.is_stopped and player.playlist:
            player.play()
            return Response(_D("Resumed music queue", ssd_))

        return ErrorResponse(_D("I'm not currently paused.", ssd_))

    @command_helper(desc=_Dd("Shuffle all current tracks in the queue."))
    async def cmd_shuffle(
        self,
        ssd_: Optional[GuildSpecificData],
        channel: MessageableChannel,
        player: MusicPlayer,
    ) -> CommandResponse:
        """
        Shuffle all tracks in the player queue for the calling guild.
        """

        player.playlist.shuffle()
        await self.serialize_queue(player.voice_client.guild)

        cards = [
            "\N{BLACK SPADE SUIT}",
            "\N{BLACK CLUB SUIT}",
            "\N{BLACK HEART SUIT}",
            "\N{BLACK DIAMOND SUIT}",
        ]
        random.shuffle(cards)

        hand = await self.safe_send_message(
            channel, Response(" ".join(cards), force_text=True)
        )
        await asyncio.sleep(0.6)

        if hand:
            for _ in range(4):
                random.shuffle(cards)
                await self.safe_edit_message(
                    hand, Response(" ".join(cards), force_text=True)
                )
                await asyncio.sleep(0.6)

            await self.safe_delete_message(hand)
        return Response(_D("The queue has been shuffled.", ssd_))

    @command_helper(desc=_Dd("Removes all songs currently in the queue."))
    async def cmd_clear(
        self,
        ssd_: Optional[GuildSpecificData],
        _player: MusicPlayer,
        guild: discord.Guild,
    ) -> CommandResponse:
        """
        Clears the playlist but does not skip current playing track.
        If no player is available the queue file will be removed if it exists.
        """

        # Ensure player is not none and that it's not empty
        if _player and len(_player.playlist) < 1:
            raise exceptions.CommandError(
                "There is nothing currently playing. Queue something with `%(prefix)splay`.",
                fmt_args={"prefix": self._get_prefix(ssd_)},
            )

        # Try to gracefully clear the guild queue if we're not in a vc.
        if not _player:
            self.server_data[guild.id].closed_player = None
            queue_path = self.config.data_path.joinpath(
                f"{guild.id}/{DATA_GUILD_FILE_QUEUE}"
            )
            try:
                queue_path.unlink()
            except FileNotFoundError:
                pass  # Silently ignore if file doesn't exist.
            except PermissionError:
                log.error(
                    "Missing permissions to delete queue file for %(guild)s(%(id)s) at: %(path)s",
                    {"guild": guild.name, "id": guild.id, "path": queue_path},
                )
            except OSError:
                log.exception(
                    "OS level error while trying to delete queue file: %(path)s",
                    {"path": queue_path},
                )
        else:
            _player.playlist.clear()  # Clear playlist from vc
            await self.serialize_queue(guild)

        return Response(
            _D(
                "The queue has been cleared. Start a new session with `%(prefix)splay`.",
                ssd_,
            )
            % {"prefix": self._get_prefix(ssd_)}
        )

    @command_helper(
        usage=[
            "{cmd} [POSITION]\n"
            + _Dd("    Remove a song at the end of the queue or at [POSITION].\n"),
            "{cmd} <FROM> <TO>\n"
            + _Dd("    Remove songs from position FROM to position TO.\n"),
            "{cmd} <@USER>\n" + _Dd("    Remove songs added by the mentioned user.\n"),
        ],
        desc=_Dd(
            "Remove a song from the queue at POSITION specified.\n"
            "Remove multiple songs from the queue from position FROM to position TO specified.\n"
            "Remove all songs from the queue added by the mentioned user.\n"
            "If the user-mention, position or positions are omitted, the song at the end of the queue is removed.\n"
            "Use the queue command to find position number of your track.\n"
            "However, positions of all songs are changed when a new song starts playing.\n"
        ),
    )
    async def cmd_remove(
        self,
        ssd_: Optional[GuildSpecificData],
        user_mentions: UserMentions,
        author: discord.Member,
        permissions: PermissionGroup,
        player: MusicPlayer,
        leftover_args: List[str],
        position: str = "",
    ) -> CommandResponse:
        """
        Command to remove entries from the player queue.
        You can:
        - Provide one position: `remove 3` removes song at position 3.
        - Provide two positions: `remove 3 6` removes songs 3 through 6.
        - Mention a user: `remove @user` removes their entries.
        - Provide nothing: `remove` removes the last song. (LIFO-style)
        """

        if not player.playlist.entries:
            raise exceptions.CommandError("There's nothing in the queue to remove.")

        if len(leftover_args) > 1 and not user_mentions:
            raise exceptions.CommandError(
                "Use one position, or the first and the last position of a range.",
            )

        # removing range (2 positions used, FROM and TO)
        if len(leftover_args) == 1:
            indexes = []
            try:
                indexes.append(int(position) - 1)
                indexes.append(int(leftover_args[0]) - 1)
            except (ValueError, IndexError) as e:
                raise exceptions.CommandError(
                    "Song positions must be whole numbers."
                ) from e

            for i in indexes:
                if i < 0 or i > len(player.playlist.entries) - 1:
                    raise exceptions.CommandError(
                        "Invalid positions. Use `%(prefix)squeue` to find queue positions.",
                        fmt_args={"prefix": self._get_prefix(ssd_)},
                    )

            # if wrong indices are the wrong order, simply reverse order
            if indexes[0] > indexes[1]:
                temp_index = indexes[0]
                indexes[0] = indexes[1]
                indexes[1] = temp_index

            permission_to_remove = permissions.remove

            # checks to see if all authors of entries to be removed is the same as the user running the cmd
            if not permission_to_remove:
                # Collects the authors of playlist entries from the given range
                authors = [
                    player.playlist.get_entry_at_index(idx).author
                    for idx in range(indexes[0], indexes[1] + 1)
                ]
                permission_to_remove = set(authors) == {author}

            if not permission_to_remove:
                raise exceptions.PermissionsError(
                    "You do not have the permission to remove all the songs in the given range from the queue.\n"
                )

            player.playlist.removerange(indexes[0], indexes[1])
            await self.serialize_queue(player.voice_client.guild)

            return Response(
                _D(
                    "Removed songs **%(from)s** through **%(to)s** from the queue.",
                    ssd_,
                )
                % {"from": indexes[0] + 1, "to": indexes[1] + 1},
            )

        # else: (if no range is set, but user-mentions is set.)
        if user_mentions:
            for user in user_mentions:
                if permissions.remove or author == user:
                    entries = [e for e in player.playlist.entries if e.author == user]
                    if not entries:
                        raise exceptions.CommandError(
                            "Nothing found in the queue from user `%(user)s`",
                            fmt_args={"user": user.name},
                        )
                    for entry in entries:
                        player.playlist.entries.remove(entry)
                    await self.serialize_queue(player.voice_client.guild)
                    return Response(
                        _D(
                            "Removed **%(number)s** song(s) added by **%(user)s** from the queue.",
                            ssd_,
                        )
                        % {"number": len(entries), "user": user.name},
                    )

                raise exceptions.PermissionsError(
                    "You do not have the permission to remove that entry from the queue.\n"
                    "You must be the one who queued it or have the Remove permission.",
                )
        # End user-mentions.

        # if no argument was given, get the last item in the queue.
        if not position:
            idx = len(player.playlist.entries)
        else:
            try:
                idx = int(position)
            except (TypeError, ValueError) as e:
                raise exceptions.CommandError(
                    "Invalid entry number. Use `%(prefix)squeue` to find queue positions.",
                    fmt_args={"prefix": self._get_prefix(ssd_)},
                ) from e

        if idx < 1 or idx > len(player.playlist.entries):
            raise exceptions.CommandError(
                "Invalid entry number. Use `%(prefix)squeue` to find queue positions.",
                fmt_args={"prefix": self._get_prefix(ssd_)},
            )

        if (
            permissions.remove
            or author == player.playlist.get_entry_at_index(idx - 1).author
        ):
            entry = player.playlist.delete_entry_at_index((idx - 1))
            await self.serialize_queue(player.voice_client.guild)
            if entry.channel and entry.author:
                return Response(
                    _D(
                        "Removed **%(track)s** added by **%(user)s** from the queue.",
                        ssd_,
                    )
                    % {"track": _D(entry.title, ssd_), "user": entry.author.name},
                )

            return Response(
                _D("Removed **%(track)s** from the queue.", ssd_)
                % {"track": _D(entry.title, ssd_)},
            )

        raise exceptions.PermissionsError(
            "You do not have the permission to remove that entry from the queue.\n"
            "You must be the one who queued it or have the Remove permission.",
        )

    @command_helper(
        usage=["{cmd} [force | f]"],
        desc=_Dd(
            "Skip or vote to skip the current playing song.\n"
            "Members with InstaSkip permission may use force parameter to bypass voting.\n"
            "If LegacySkip option is enabled, the force parameter can be ignored.\n"
        ),
    )
    async def cmd_skip(
        self,
        ssd_: Optional[GuildSpecificData],
        guild: discord.Guild,
        player: MusicPlayer,
        author: discord.Member,
        permissions: PermissionGroup,
        voice_channel: Optional[VoiceableChannel],
        param: str = "",
    ) -> CommandResponse:
        """
        Implements the multi-featured skip logic for skip voting or forced skiping.
        Several options and a permission change how this command works.
        InstaSkip permission will allow force, which is not required if LegacySkip option is enabled.
        SkipRatio and SkipsRequired determine how voting is counted and if voting is enabled.
        """

        if player.is_stopped:
            raise exceptions.CommandError("I'm not playing anything to skip.")

        if not player.current_entry:
            next_entry = player.playlist.peek()
            if next_entry:
                if next_entry.is_downloading:
                    return Response(
                        _D(
                            "**%(track)s** is still downloading, please wait.",
                            ssd_,
                        )
                        % {"track": _D(next_entry.title, ssd_)},
                    )

                if next_entry.is_downloaded:
                    return Response(
                        _D("The next song will be played shortly. Please wait.", ssd_)
                    )

                return Response(
                    _D(
                        "Something odd is happening.\n"
                        "You might want to restart the bot if it doesn't start working.",
                        ssd_,
                    )
                )
            return Response(
                _D(
                    "Something strange is happening.\n"
                    "You might want to restart the bot if it doesn't start working.",
                    ssd_,
                )
            )

        current_entry = player.current_entry
        entry_author = current_entry.author
        entry_author_id = 0
        if entry_author:
            entry_author_id = entry_author.id

        permission_force_skip = permissions.instaskip or (
            self.config.allow_author_skip and author.id == entry_author_id
        )
        force_skip = param.lower() in ["force", "f"]

        if permission_force_skip and (force_skip or self.config.legacy_skip):
            if not permissions.skip_looped and player.repeatsong:
                raise exceptions.PermissionsError(
                    "You do not have permission to force skip a looped song.",
                )

            # handle history playlist updates.
            if (
                self.config.enable_queue_history_global
                or self.config.enable_queue_history_guilds
            ):
                self.server_data[guild.id].current_playing_url = ""

            if player.repeatsong:
                player.repeatsong = False
            player.skip()
            return Response(
                _D("Force skipped **%(track)s**.", ssd_)
                % {"track": _D(current_entry.title, ssd_)},
            )

        if not permission_force_skip and force_skip:
            raise exceptions.PermissionsError(
                "You do not have permission to force skip."
            )

        if not permissions.skip_looped and player.repeatsong:
            raise exceptions.PermissionsError(
                "You do not have permission to skip a looped song.",
            )

        if not count_members_in_voice(
            voice_channel,
            include_only=[author.id],
            include_bots=self.config.bot_exception_ids,
        ):
            raise exceptions.CommandError(
                "Only users who are listening in my voice channel can vote to skip."
            )

        # get the number of users in the channel who are not deaf, exclude bots with exceptions.
        num_voice = count_members_in_voice(
            voice_channel,
            # make sure we include bot exceptions.
            include_bots=self.config.bot_exception_ids,
        )

        # add the current skipper id so we can count it.
        player.skip_state.add_skipper(author.id)
        # count all members who are in skippers set.
        num_skips = count_members_in_voice(
            voice_channel,
            # This will exclude all other members in the channel who have not skipped.
            include_only=player.skip_state.skippers,
            # If a bot has skipped, this allows the exceptions to be counted.
            include_bots=self.config.bot_exception_ids,
        )

        skips_remaining = (
            min(
                self.config.skips_required,
                math.ceil(
                    self.config.skip_ratio_required / (1 / num_voice)
                ),  # Number of skips from config ratio
            )
            - num_skips
        )

        if skips_remaining <= 0:
            player.repeatsong = False

            # handle history playlist updates.
            if (
                self.config.enable_queue_history_global
                or self.config.enable_queue_history_guilds
            ):
                self.server_data[guild.id].current_playing_url = ""

            player.skip()
            return Response(
                _D(
                    "Your skip for **%(track)s** was acknowledged.\n"
                    "The vote to skip has been passed.%(next_up)s",
                    ssd_,
                )
                % {
                    "track": _D(current_entry.title, ssd_),
                    "next_up": (
                        _D(" Next song coming up!", ssd_)
                        if player.playlist.peek()
                        else ""
                    ),
                },
            )

        # TODO: When a song gets skipped, delete the old x needed to skip messages
        return Response(
            _D(
                "Your skip for **%(track)s** was acknowledged.\n"
                "Need **%(votes)s** more vote(s) to skip this song.",
                ssd_,
            )
            % {
                "track": _D(current_entry.title, ssd_),
                "votes": skips_remaining,
            },
        )

    @command_helper(
        usage=["{cmd} [VOLUME]"],
        desc=_Dd(
            "Set the output volume level of DJ-Roomba from 1 to 100.\n"
            "Volume parameter allows a leading + or - for relative adjustments.\n"
            "The volume setting is retained until DJ-Roomba is restarted.\n"
        ),
    )
    async def cmd_volume(
        self,
        ssd_: Optional[GuildSpecificData],
        player: MusicPlayer,
        new_volume: str = "",
    ) -> CommandResponse:
        """
        Command to set volume level of DJ-Roomba output for the session.
        """

        if not new_volume:
            return Response(
                _D("Current volume: **%(volume)s%%**", ssd_)
                % {"volume": round(player.volume * 100)},
            )

        if self.config.use_opus_probe:
            raise exceptions.CommandError(
                "This cannot be changed while the option `UseOpusProbe` is enabled.",
            )

        relative = False
        if new_volume[0] in "+-":
            relative = True

        try:
            int_volume = int(new_volume)

        except ValueError as e:
            raise exceptions.CommandError(
                "`%(new_volume)s` is not a valid number",
                fmt_args={"new_volume": new_volume},
            ) from e

        vol_change = 0
        if relative:
            vol_change = int_volume
            int_volume += round(player.volume * 100)

        old_volume = round(player.volume * 100)

        if 0 < int_volume <= 100:
            player.volume = int_volume / 100.0

            if self.config.use_opus_audio and int_volume != old_volume:
                player.restart_song()

            return Response(
                _D("Updated volume from **%(old)d** to **%(new)d**", ssd_)
                % {"old": old_volume, "new": int_volume},
            )

        if relative:
            raise exceptions.CommandError(
                "Unreasonable volume change provided: %(old_volume)s%(adjustment)s is %(new_volume)s.\n"
                "Volume can only be set from 1 to 100.",
                fmt_args={
                    "old_volume": old_volume,
                    "new_volume": old_volume + vol_change,
                    "adjustment": f"{vol_change:+}",
                },
            )

        raise exceptions.CommandError(
            "Unreasonable volume provided: %(volume)s. Provide a value between 1 and 100.",
            fmt_args={"volume": new_volume},
        )

    @command_helper(
        usage=["{cmd} [RATE]"],
        desc=_Dd(
            "Change the playback speed of the currently playing track only.\n"
            "The rate must be between 0.5 and 100.0 due to ffmpeg limits.\n"
            "Streaming playback does not support speed adjustments.\n"
        ),
    )
    async def cmd_speed(
        self,
        ssd_: Optional[GuildSpecificData],
        guild: discord.Guild,
        player: MusicPlayer,
        new_speed: str = "",
    ) -> CommandResponse:
        """
        Check for playing entry and apply a speed to ffmpeg for playback.
        """
        if self.config.use_opus_probe:
            raise exceptions.CommandError(
                "This cannot be changed while the option `UseOpusProbe` is enabled.",
            )

        if not player.current_entry:
            raise exceptions.CommandError(
                "No track is playing, cannot set speed.\n"
                "Use the config command to set a default playback speed.",
            )

        if not isinstance(
            player.current_entry, (URLPlaylistEntry, LocalFilePlaylistEntry)
        ):
            raise exceptions.CommandError(
                "Speed cannot be applied to streamed media.",
            )

        if not new_speed:
            raise exceptions.CommandError(
                "You must provide a speed to set.",
            )

        try:
            speed = float(new_speed)
            if not 0.5 <= speed <= 100.0:
                raise ValueError("Value out of range.")
        except (ValueError, TypeError) as e:
            raise exceptions.CommandError(
                "The speed you provided is invalid. Use a number between 0.5 and 100.",
            ) from e

        player.current_entry.set_playback_speed(speed)
        player.restart_song()

        return Response(
            _D("Setting playback speed to `%(speed).3f` for current track.", ssd_)
            % {"speed": speed},
        )

    @owner_only
    @command_helper(
        # fmt: off
        usage=[
            "{cmd} add <ALIAS> <CMD> [ARGS]\n"
            + _Dd("    Add an new alias with optional arguments.\n"),

            "{cmd} remove <ALIAS>\n"
            + _Dd("    Remove an alias with the given name.\n"),

            "{cmd} <save | load>\n"
            + _Dd("    Reload or save aliases from/to the config file.\n"),
        ],
        # fmt: on
        desc=_Dd(
            "Allows management of aliases from discord. To see aliases use the help command."
        ),
        remap_subs={"+": "add", "-": "remove"},
    )
    async def cmd_setalias(
        self,
        ssd_: Optional[GuildSpecificData],
        opt: str,
        leftover_args: List[str],
        alias: str = "",
        cmd: str = "",
    ) -> CommandResponse:
        """
        Enable management of aliases from within discord.
        """
        opt = opt.lower()
        args = " ".join(leftover_args)
        # typed commands are changed to lower case before they are looked up.
        cmd = cmd.strip().lower()
        alias = alias.strip().lower()
        if opt not in ["add", "remove", "save", "load"]:
            raise exceptions.CommandError(
                "Invalid option for command: `%(option)s`",
                fmt_args={"option": opt},
            )

        if opt == "load":
            self.aliases.load()
            if not self.aliases.is_loaded:
                raise exceptions.CommandError(
                    "The aliases file could not be read. See the log for details."
                )
            return Response(_D("Aliases reloaded from config file.", ssd_))

        if opt == "save":
            try:
                self.aliases.save()
                return Response(_D("Aliases saved to config file.", ssd_))
            except (RuntimeError, OSError) as e:
                raise exceptions.CommandError(
                    "Failed to save aliases due to error:\n`%(raw_error)s`",
                    fmt_args={"raw_error": e},
                ) from e

        if opt == "add":
            if not alias or not cmd:
                raise exceptions.CommandError(
                    "You must supply an alias and a command to alias",
                )
            if not hasattr(self, f"cmd_{cmd}"):
                raise exceptions.CommandError(
                    "The command `%(command)s` does not exist.",
                    fmt_args={"command": cmd},
                )
            if hasattr(self, f"cmd_{alias}"):
                raise exceptions.CommandError(
                    "`%(alias)s` is a command, so it cannot be an alias.",
                    fmt_args={"alias": alias},
                )
            self.aliases.make_alias(alias, cmd, args)
            cmdstr = " ".join([cmd, args]).strip()
            return Response(
                _D(
                    "New alias added. `%(alias)s` is now an alias of `%(command)s`",
                    ssd_,
                )
                % {"alias": alias, "command": cmdstr}
            )

        if opt == "remove":
            if not alias:
                raise exceptions.CommandError(
                    "You must supply an alias name to remove.",
                )

            if not self.aliases.exists(alias):
                raise exceptions.CommandError(
                    "The alias `%(alias)s` does not exist.",
                    fmt_args={"alias": alias},
                )

            self.aliases.remove_alias(alias)
            return Response(
                _D("Alias `%(alias)s` was removed.", ssd_) % {"alias": alias}
            )

        return None

    @owner_only
    @command_helper(
        # fmt: off
        usage=[
            "{cmd} missing\n"
            + _Dd("    Shows help text about any missing config options.\n"),

            "{cmd} diff\n"
            + _Dd("    Lists the names of options which have been changed since loading config file.\n"),

            "{cmd} list\n"
            + _Dd("    List the available config options and their sections.\n"),

            "{cmd} reload\n"
            + _Dd("    Reload the options.ini file from disk.\n"),

            "{cmd} help <SECTION> <OPTION>\n"
            + _Dd("    Shows help text for a specific option.\n"),

            "{cmd} show <SECTION> <OPTION>\n"
            + _Dd("    Display the current value of the option.\n"),

            "{cmd} save <SECTION> <OPTION>\n"
            + _Dd("    Saves the current value to the options file.\n"),

            "{cmd} set <SECTION> <OPTION> <VALUE>\n"
            + _Dd("    Validates the option and sets the config for the session, but not to file.\n"),

            "{cmd} reset <SECTION> <OPTION>\n"
            + _Dd("    Reset the option to its default value.\n"),
        ],
        # fmt: on
        desc=_Dd("Manage options.ini configuration from within Discord."),
    )
    async def cmd_config(
        self,
        ssd_: Optional[GuildSpecificData],
        option: str,
        leftover_args: List[str],
    ) -> CommandResponse:
        """
        Command to enable complex management of options.ini config file.
        """
        option = option.lower()
        valid_options = [
            "missing",
            "diff",
            "list",
            "save",
            "help",
            "show",
            "set",
            "reload",
            "reset",
        ]
        if option not in valid_options:
            raise exceptions.CommandError(
                "Invalid option for command: `%(option)s`",
                fmt_args={"option": option},
            )

        # Show missing options with help text.
        if option == "missing":
            missed = ""
            for opt in sorted(self.config.register.ini_missing_options, key=str):
                missed += f"{opt}\n"  # pylint: disable=consider-using-join

            if not missed:
                missing = _D(
                    "*All config options are present and accounted for!*",
                    ssd_,
                )
            else:
                missing = _D(
                    "**Missing Options:**\n```\n%(missing)s```",
                    ssd_,
                ) % {"missing": missed}

            return Response(
                missing,
                delete_after=self.config.delete_delay_long,
            )

        # Show options names that have changed since loading.
        if option == "diff":
            changed = ""
            for opt in self.config.register.get_updated_options():
                changed += f"`{str(opt)}`\n"

            if not changed:
                changed = _D("No config options appear to be changed.", ssd_)
            else:
                changed = _D("**Changed Options:**\n%(changed)s", ssd_) % {
                    "changed": changed
                }

            return Response(
                changed,
                delete_after=self.config.delete_delay_long,
            )

        # List all available options.
        if option == "list":
            non_edit_opts = ""
            editable_opts = ""
            for opt in self.config.register.option_list:
                if opt.editable:
                    editable_opts += f"`{opt}`\n"
                else:
                    non_edit_opts += f"`{opt}`\n"

            opt_list = _D(
                "## Available Options:\n"
                "**Editable Options:**\n%(editable)s\n"
                "**Manual Edit Only:**\n%(manual)s",
                ssd_,
            ) % {
                "editable": editable_opts,
                "manual": non_edit_opts,
            }
            # it is too long for a normal message.
            return Response(
                opt_list,
                delete_after=self.config.delete_delay_long,
                force_embed=True,
            )

        # Try to reload options.ini file from disk.
        if option == "reload":
            try:
                new_conf = Config(self._config_file)
                await new_conf.async_validate(self)

                # Spotify is only set up at startup, and may have failed then.
                if not self.config.spotify_enabled:
                    new_conf.spotify_enabled = False
                self.config = new_conf

                return Response(
                    _D(
                        "Config options reloaded from file successfully!\n"
                        "Some options, like `YtdlpProxy`, are only read when the bot starts.",
                        ssd_,
                    )
                )
            except Exception as e:
                raise exceptions.CommandError(
                    "Unable to reload Config due to the following error:\n%(raw_error)s",
                    fmt_args={"raw_error": e},
                ) from e

        # names can be typed in lower case.
        for section in self.config.register.sections:
            if leftover_args and leftover_args[0].lower() == section.lower():
                leftover_args[0] = section

        # sub commands beyond here need 2 leftover_args
        if option in ["help", "show", "save", "set", "reset"]:
            if leftover_args and leftover_args[0] not in self.config.register.sections:
                # assume that section is omitted.
                possible_sections = self.config.register.get_sections_from_option(
                    leftover_args[0]
                )
                if len(possible_sections) > 1:
                    raise exceptions.CommandError(
                        "The option given is ambiguous, please provide a section name.",
                    )
                if not possible_sections and len(leftover_args) < 2:
                    raise exceptions.CommandError(
                        "Could not resolve section name from option name. Please provide a valid section and option name.",
                    )
                # adjust the command arguments to include the resolved section.
                leftover_args = [*possible_sections, *leftover_args]
            if len(leftover_args) < 2:
                raise exceptions.CommandError(
                    "You must provide a section name and option name for this command.",
                )

        # Get the command args from leftovers and check them.
        section_arg = leftover_args.pop(0)
        option_arg = leftover_args.pop(0)
        value_arg = mentions_to_ids(" ".join(leftover_args))
        p_opt = self.config.register.get_config_option(section_arg, option_arg)

        if section_arg not in self.config.register.sections:
            sects = ", ".join(self.config.register.sections)
            raise exceptions.CommandError(
                "The section `%(section)s` is not available.\n"
                "The available sections are:  %(sections)s",
                fmt_args={"section": section_arg, "sections": sects},
            )

        if p_opt is None:
            option_arg = f"[{section_arg}] > {option_arg}"
            raise exceptions.CommandError(
                "The option `%(option)s` is not available.",
                fmt_args={"option": option_arg},
            )
        opt = p_opt
        restart_note = ""
        if opt.option in STARTUP_OPTIONS:
            restart_note = _D(
                "\nThe bot reads this option when it starts, so save it and restart the bot.",
                ssd_,
            )

        # Display some commentary about the option and its default.
        if option == "help":
            default = _D(
                "This option can only be set by editing the config file.", ssd_
            )
            if opt.editable:
                default = _D(
                    "By default this option is set to: %(default)s",
                    ssd_,
                ) % {
                    "default": self.config.register.to_ini(opt, use_default=True)
                    or _D("(empty)", ssd_)
                }
            return Response(
                _D(
                    "**Option:** `%(config)s`\n%(comment)s\n\n%(default)s",
                    ssd_,
                )
                % {"config": opt, "comment": opt.comment, "default": default},
                delete_after=self.config.delete_delay_long,
            )

        # Save the current config value to the INI file.
        if option == "save":
            if not opt.editable:
                raise exceptions.CommandError(
                    "Option `%(option)s` is not editable. Cannot save to disk.",
                    fmt_args={"option": opt},
                )

            async with self.aiolocks["config_edit"]:
                saved = self.config.save_option(opt)

            if not saved:
                raise exceptions.CommandError(
                    "Failed to save the option:  `%(option)s`",
                    fmt_args={"option": opt},
                )
            return Response(
                _D(
                    "Successfully saved the option:  `%(config)s`",
                    ssd_,
                )
                % {"config": opt}
            )

        # Display the current config and INI file values.
        if option == "show":
            if not opt.editable:
                raise exceptions.CommandError(
                    "Option `%(option)s` is not editable, value cannot be displayed.",
                    fmt_args={"option": opt},
                )
            reg = self.config.register
            empty = _D("(empty)", ssd_)
            # show the values as they are written in the INI file.
            cur_val, ini_val = (
                reg._value_to_ini(value, opt.getter) or empty
                for value in reg.get_values(opt)[:2]
            )

            return Response(
                _D(
                    "**Option:** `%(config)s`\n"
                    "Current Value:  `%(loaded)s`\n"
                    "INI File Value:  `%(ini)s`",
                    ssd_,
                )
                % {
                    "config": opt,
                    "loaded": cur_val,
                    "ini": ini_val,
                }
            )

        # update a config variable, but don't save it.
        if option == "set":
            if not opt.editable:
                raise exceptions.CommandError(
                    "Option `%(option)s` is not editable. Cannot update setting.",
                    fmt_args={"option": opt},
                )

            if not value_arg:
                raise exceptions.CommandError(
                    "You must provide a section, option, and value for this sub command.",
                )

            log.debug(
                "Doing set with on %(config)s == %(value)s",
                {"config": opt, "value": value_arg},
            )
            async with self.aiolocks["config_update"]:
                updated = self.config.update_option(opt, value_arg)
            if not updated:
                raise exceptions.CommandError(
                    "Option `%(option)s` was not updated!",
                    fmt_args={"option": opt},
                )
            return Response(
                _D(
                    "Option `%(config)s` was updated for this session.\n"
                    "To save the change use `config save %(section)s %(option)s`",
                    ssd_,
                )
                % {"config": opt, "section": opt.section, "option": opt.option}
                + restart_note
            )

        # reset an option to default value as defined in ConfigDefaults
        if option == "reset":
            if not opt.editable:
                raise exceptions.CommandError(
                    "Option `%(option)s` is not editable. Cannot reset to default.",
                    fmt_args={"option": opt},
                )

            # Use the default value from the option object
            default_value = self.config.register.to_ini(opt, use_default=True)

            # Prepare a user-friendly message for the reset operation
            # TODO look into option registry display code for use here
            reset_value_display = default_value if default_value else "an empty set"

            log.debug(
                "Resetting %(config)s to default %(value)s",
                {"config": opt, "value": default_value},
            )
            async with self.aiolocks["config_update"]:
                updated = self.config.update_option(opt, default_value)
            if not updated:
                raise exceptions.CommandError(
                    "Option `%(option)s` was not reset to default!",
                    fmt_args={"option": opt},
                )
            return Response(
                _D(
                    "Option `%(config)s` was reset to its default value `%(default)s`.\n"
                    "To save the change use `config save %(section)s %(option)s`",
                    ssd_,
                )
                % {
                    "config": opt,
                    "option": opt.option,
                    "section": opt.section,
                    "default": reset_value_display,
                }
                + restart_note
            )

        return None

    @owner_only
    @command_helper(
        usage=["{cmd} <info | clear>"],
        desc=_Dd(
            "Display information about cache storage or clear cache according to configured limits."
        ),
    )
    async def cmd_cache(
        self, ssd_: Optional[GuildSpecificData], opt: str = "info"
    ) -> CommandResponse:
        """
        Command to enable cache management from discord.
        """
        opt = opt.lower()
        # info used to show old numbers until "update" was used.
        if opt not in ["info", "update", "clear"]:
            raise exceptions.CommandError(
                "Invalid option specified, use: info or clear"
            )

        # report cache info as it is.
        if opt != "clear":
            save_videos = [_D("Disabled", ssd_), _D("Enabled", ssd_)][
                self.config.save_videos
            ]
            time_limit = _D("%(time)s days", ssd_) % {
                "time": self.config.storage_limit_days
            }
            size_limit = format_size_from_bytes(self.config.storage_limit_bytes)

            if not self.config.storage_limit_bytes:
                size_limit = _D("Unlimited", ssd_)

            if not self.config.storage_limit_days:
                time_limit = _D("Unlimited", ssd_)

            cached_bytes, cached_files = self.filecache.scan_audio_cache()
            return Response(
                _D(
                    "**Video Cache:** *%(state)s*\n"
                    "**Storage Limit:** *%(size)s*\n"
                    "**Time Limit:** *%(time)s*\n"
                    "\n"
                    "**Cached Now:**  %(used)s in %(files)s file(s).",
                    ssd_,
                )
                % {
                    "state": save_videos,
                    "size": size_limit,
                    "time": time_limit,
                    "used": format_size_from_bytes(cached_bytes),
                    "files": cached_files,
                },
                delete_after=self.config.delete_delay_long,
            )

        # clear cache according to settings.
        if opt == "clear":
            files = len(self.filecache.get_files())
            if not files:
                return Response(
                    _D("No cache found to clear.", ssd_),
                )
            if not self.filecache.delete_old_audiocache():
                raise exceptions.CommandError(
                    "There is no storage limit, so no files are deleted.\n"
                    "Set `StorageLimitBytes` or `StorageLimitDays` in the config first.",
                )
            return Response(
                _D(
                    "Deleted **%(number)s** of **%(total)s** cached file(s).\n"
                    "Files in use, or within the storage limits, are kept.",
                    ssd_,
                )
                % {
                    "number": files - len(self.filecache.get_files()),
                    "total": files,
                },
            )
        # TODO: maybe add a "purge" option that fully empties cache regardless of settings.
        return None

    def get_ready_text(
        self, ssd_: Optional[GuildSpecificData], entry: EntryTypes
    ) -> str:
        """Tell that `entry` will play soon. Downloading it can take a while."""
        return _D("Getting this song ready:  **%(title)s**", ssd_) % {
            "title": _D(entry.title, ssd_)
        }

    def get_queue_page(
        self,
        ssd_: Optional[GuildSpecificData],
        player: MusicPlayer,
        page_number: int,
        clamp: bool = False,
    ) -> Tuple[Response, int, int]:
        """
        Make the message that shows one page of the queue.

        :param: page_number:  The page to show, counted from 0.
        :param: clamp:  Show the last page if `page_number` is too high. Used to
            update a message, as the queue may be shorter than when it was posted.

        :returns:  The message, the number of the page it shows, and how many pages exist.
        :raises:  CommandError if there is nothing to show and `clamp` is not set.
        """
        # check for no entries and nothing playing.
        total_entry_count = len(player.playlist.entries)
        starting_entry = player.starting_entry
        if not (clamp or total_entry_count or player.current_entry or starting_entry):
            raise exceptions.CommandError(
                "There are no songs queued! Queue something with `%(prefix)splay`.",
                fmt_args={"prefix": self._get_prefix(ssd_)},
            )

        # now check if page number is out of bounds.
        queue_length = max(self.config.queue_length, 1)
        pages_total = max(math.ceil(total_entry_count / queue_length), 1)
        if clamp:
            page_number = min(page_number, pages_total - 1)
        if page_number >= pages_total:
            raise exceptions.CommandError(
                "Requested page number is out of bounds.\n"
                "There are **%(total)s** pages.",
                fmt_args={"total": pages_total},
            )

        # Get current entry info if any.
        current_progress = ""
        if player.current_entry:
            song_progress = format_song_duration(player.progress)
            song_total = (
                format_song_duration(player.current_entry.duration_td)
                if player.current_entry.duration is not None
                else _D("(unknown duration)", ssd_)
            )
            added_by = _D("[autoplaylist]", ssd_)
            cur_entry_channel = player.current_entry.channel
            cur_entry_author = player.current_entry.author
            if cur_entry_channel and cur_entry_author:
                added_by = cur_entry_author.name

            current_progress = _D(
                "Currently playing: **%(title)s** added by **%(user)s**. `(%(progress)s / %(total)s)`\n\n",
                ssd_,
            ) % {
                "title": _D(player.current_entry.title, ssd_),
                "user": added_by,
                "progress": song_progress,
                "total": song_total,
            }
        elif starting_entry:
            current_progress = self.get_ready_text(ssd_, starting_entry) + "\n\n"

        # calculate start and stop slice indices
        start_index = queue_length * page_number
        end_index = start_index + queue_length
        starting_at = start_index + 1  # add 1 to index for display.

        # add the tracks to the embed fields
        tracks_list = ""
        tracks_per_page = 0
        queue_segment = list(player.playlist.entries)[start_index:end_index]
        for idx, item in enumerate(queue_segment, starting_at):
            if item == player.current_entry:
                # TODO: remove this debug later
                log.debug("Skipped the current playlist entry.")
                continue

            added_by = _D("[autoplaylist]", ssd_)
            if item.channel and item.author:
                added_by = item.author.name

            # shorten the titles to get more tracks in the list.
            title = item.title
            if len(item.title) > 40:
                title = item.title[:40] + " ..."

            next_track_list = _D(
                "%(index)s -- **%(title)s** added by **%(user)s**\n",
                ssd_,
            ) % {"index": idx, "title": _D(title, ssd_), "user": added_by}
            # We limit the track list, and leave extra space for the rest of the description text.
            if (len(tracks_list) + len(next_track_list)) < 3840:
                tracks_per_page += 1
                tracks_list += next_track_list

        if (
            self.config.queue_length > tracks_per_page
            and total_entry_count > self.config.queue_length
        ):
            log.warning(
                "You may have QueueLength set too high! "
                "The setting is %(option)d but we could only list %(count)d tracks.",
                {"option": self.config.queue_length, "count": tracks_per_page},
            )

        if total_entry_count:
            queue_body = tracks_list
            if pages_total > 1:
                queue_body += _D(
                    "\nPage %(page)s/%(total)s",
                    ssd_,
                ) % {"page": page_number + 1, "total": pages_total}
        else:
            queue_body = _D("The queue is empty.", ssd_)

        embed = Response(
            f"{current_progress}{queue_body}",
            title=_D("Queue", ssd_),
            delete_after=self.config.delete_delay_long,
        )
        return embed, page_number, pages_total

    @command_helper(
        usage=["{cmd} [PAGE]"],
        desc=_Dd(
            "Display information about the current player queue.\n"
            "Optional page number shows later entries in the queue.\n"
        ),
    )
    async def cmd_queue(
        self,
        ssd_: Optional[GuildSpecificData],
        channel: MessageableChannel,
        _player: Optional[MusicPlayer],
        page: str = "1",
    ) -> CommandResponse:
        """
        Interactive display for player queue, which expires after inactivity.
        """

        if not _player:
            raise exceptions.CommandError(
                "There are no songs queued! Queue something with `%(prefix)splay`.",
                fmt_args={"prefix": self._get_prefix(ssd_)},
            )

        # handle the page argument. Users count pages from 1, page_number is from 0.
        try:
            page_number = max(abs(int(page)), 1) - 1
        except (ValueError, TypeError) as e:
            raise exceptions.CommandError(
                "Queue page argument must be a whole number.",
            ) from e

        await self._show_queue_page(ssd_, channel, _player, page_number)
        return None

    async def _show_queue_page(
        self,
        ssd_: Optional[GuildSpecificData],
        channel: MessageableChannel,
        player: MusicPlayer,
        page_number: int,
        update_msg: Optional[discord.Message] = None,
    ) -> None:
        """
        Post one page of the queue, or show it in `update_msg`, and wait for
        someone to press a button for another page.
        """
        embed, page_number, pages_total = self.get_queue_page(
            ssd_, player, page_number, clamp=bool(update_msg)
        )

        # handle sending or editing the queue message.
        if update_msg:
            q_msg = await self.safe_edit_message(update_msg, embed, send_if_fail=True)
        else:
            q_msg = await self.safe_send_message(channel, embed)

        if pages_total <= 1:
            log.debug("Not enough entries to paginate the queue.")
            return

        if not q_msg:
            log.warning("Could not post queue message, no message to add reactions to.")
            raise exceptions.CommandError(
                "I couldn't get a reference to the queue message. Please try again."
            )

        # set up the page arguments to be used by reactions.
        # this essentially make the pages wrap around.
        prev_page = (page_number - 1) % pages_total
        next_page = (page_number + 1) % pages_total

        def _check_react(reaction: discord.Reaction, user: discord.Member) -> bool:
            # Do not check for the requesting author, any reaction is valid.
            if not self.user:
                return False
            return (
                q_msg.id == reaction.message.id
                and user.id != self.user.id
                and reaction.emoji
                in (EMOJI_PREV_ICON, EMOJI_NEXT_ICON, EMOJI_CROSS_MARK_BUTTON)
            )

        try:
            emoji = await self._wait_for_click(
                q_msg,
                [EMOJI_PREV_ICON, EMOJI_NEXT_ICON, EMOJI_CROSS_MARK_BUTTON],
                _check_react,
                timeout=self.config.delete_delay_long,
            )
            if emoji == EMOJI_CROSS_MARK_BUTTON:
                await self.safe_delete_message(q_msg)
                return

            try:
                await q_msg.clear_reactions()
            except discord.Forbidden:
                log.debug("No permission to clear the reactions of a queue message.")

            page = next_page if emoji == EMOJI_NEXT_ICON else prev_page
            await self._show_queue_page(ssd_, channel, player, page, q_msg)

        except asyncio.TimeoutError:
            await self.safe_delete_message(q_msg)

    @command_helper(
        usage=["{cmd} [RANGE]"],
        desc=_Dd(
            "Search for and remove bot messages and commands from the calling text channel.\n"
            "Optionally supply a number of messages to search through, 50 by default 500 max.\n"
            "This command may be slow if larger ranges are given.\n"
        ),
    )
    async def cmd_clean(
        self,
        ssd_: Optional[GuildSpecificData],
        message: discord.Message,
        channel: MessageableChannel,
        guild: discord.Guild,
        author: discord.Member,
        search_range_str: str = "50",
    ) -> CommandResponse:
        """
        Uses channel.purge() to delete valid bot messages or commands from the calling channel.
        """

        try:
            float(search_range_str)  # lazy check
            search_range = min(int(search_range_str), 500)
        except ValueError:
            return Response(
                _D(
                    "Invalid parameter. Please provide a number of messages to search.",
                    ssd_,
                )
            )

        def is_command_invoke(entry: discord.Message) -> bool:
            for prefix in self.server_data[guild.id].command_prefix_list:
                words = entry.content[len(prefix) :].split(maxsplit=1)
                if entry.content.startswith(prefix) and words:
                    name = words[0].lower()
                    if hasattr(self, f"cmd_{name}") or (
                        self.config.usealias and self.aliases.exists(name)
                    ):
                        return True
            return False

        delete_all = (
            channel.permissions_for(author).manage_messages
            or self.config.owner_id == author.id
        )

        def check(message: discord.Message) -> bool:
            if is_command_invoke(message):
                return delete_all or message.author == author
            return message.author == self.user

        if isinstance(
            channel,
            (discord.DMChannel, discord.GroupChannel, discord.PartialMessageable),
        ):
            # TODO: maybe fix this to work?
            raise exceptions.CommandError("Cannot use purge on private DM channel.")

        if channel.permissions_for(guild.me).manage_messages:
            deleted = await channel.purge(
                check=check, limit=search_range, before=message
            )
            return Response(
                _D("Cleaned up %(number)s message(s).", ssd_)
                % {"number": len(deleted)},
            )
        return ErrorResponse(
            _D("Bot does not have permission to manage messages.", ssd_)
        )

    @command_helper(
        usage=["{cmd} <URL>"],
        desc=_Dd("Dump the individual URLs of a playlist to a file."),
    )
    async def cmd_pldump(
        self,
        ssd_: Optional[GuildSpecificData],
        author: discord.Member,
        song_subject: str,
    ) -> CommandResponse:
        """
        Extracts all URLs from a playlist and create a file attachment with the resulting links.
        This method does not validate the resulting links are actually playable.
        """

        song_url = self.downloader.get_url_or_none(song_subject)
        if not song_url:
            raise exceptions.CommandError(
                "The given URL was not a valid URL.",
            )

        try:
            info = await self.downloader.extract_info(
                song_url, download=False, process=True
            )
        # TODO: i18n stuff with translatable exceptions.
        except Exception as e:
            raise exceptions.CommandError(
                "Could not extract info from input url\n%(raw_error)s\n",
                fmt_args={"raw_error": e},
            )

        if not info.get("entries", None):
            raise exceptions.CommandError("This does not seem to be a playlist.")

        filename = "playlist.txt"
        if info.title:
            safe_title = slugify(info.title)
            filename = f"playlist_{safe_title}.txt"

        with BytesIO() as fcontent:
            total = info.playlist_count or info.entry_count
            fcontent.write(f"# Title:  {info.title}\n".encode("utf8"))
            fcontent.write(f"# Total:  {total}\n".encode("utf8"))
            fcontent.write(f"# Extractor:  {info.extractor}\n\n".encode("utf8"))

            for item in info.get_entries_objects():
                # TODO: maybe add track-name as a comment?
                url = item.get_playable_url()
                line = f"{url}\n"
                fcontent.write(line.encode("utf8"))

            fcontent.seek(0)
            msg_str = _D("Here is the playlist dump for:  %(url)s", ssd_) % {
                "url": song_url
            }
            datafile = discord.File(fcontent, filename=filename)

            return Response(msg_str, send_to=author, files=[datafile], force_text=True)

    @command_helper(
        usage=["{cmd} [@USER]"],
        desc=_Dd(
            "Display your Discord User ID, or the ID of a mentioned user.\n"
            "This command is deprecated in favor of Developer Mode in Discord clients.\n"
        ),
    )
    async def cmd_id(
        self,
        ssd_: Optional[GuildSpecificData],
        author: discord.Member,
        user_mentions: UserMentions,
    ) -> CommandResponse:
        """
        Respond with the Discord User ID / snowflake.
        """
        if not user_mentions:
            return Response(
                _D("Your user ID is `%(id)s`", ssd_) % {"id": author.id},
            )

        usr = user_mentions[0]
        return Response(
            _D("The user ID for `%(username)s` is `%(id)s`", ssd_)
            % {"username": usr.name, "id": usr.id},
        )

    @command_helper(
        usage=["{cmd} [all | users | roles | channels]"],
        desc=_Dd(
            "List the Discord IDs for the selected category.\n"
            "Returns all ID data by default, but one or more categories may be selected.\n"
            "This command is deprecated in favor of using Developer mode in Discord clients.\n"
        ),
    )
    async def cmd_listids(
        self,
        ssd_: Optional[GuildSpecificData],
        guild: discord.Guild,
        author: discord.Member,
        leftover_args: List[str],
        cat: str = "all",
    ) -> CommandResponse:
        """
        Fetch discord IDs from the guild.
        """

        cats = ["channels", "roles", "users"]
        cat = cat.lower()

        if cat not in cats and cat != "all":
            cats_str = " ".join([f"`{c}`" for c in cats])
            return Response(
                _D("Valid categories: %(cats)s", ssd_) % {"cats": cats_str},
            )

        if cat == "all":
            requested_cats = cats
        else:
            requested_cats = [cat] + [
                c.strip(",").lower()
                for c in leftover_args
                if c.strip(",").lower() in cats
            ]

        data = [f"Your ID: {author.id}"]

        for cur_cat in requested_cats:
            rawudata = None

            if cur_cat == "users":
                data.append("\nUser IDs:")
                rawudata = [
                    f"{m.name} #{m.discriminator}: {m.id}" for m in guild.members
                ]

            elif cur_cat == "roles":
                data.append("\nRole IDs:")
                rawudata = [f"{r.name}: {r.id}" for r in guild.roles]

            elif cur_cat == "channels":
                data.append("\nText Channel IDs:")
                tchans = [
                    c for c in guild.channels if isinstance(c, discord.TextChannel)
                ]
                rawudata = [f"{c.name}: {c.id}" for c in tchans]

                rawudata.append("\nVoice Channel IDs:")
                vchans = [
                    c for c in guild.channels if isinstance(c, discord.VoiceChannel)
                ]
                rawudata.extend(f"{c.name}: {c.id}" for c in vchans)

            if rawudata:
                data.extend(rawudata)

        with BytesIO() as sdata:
            slug = slugify(guild.name)
            fname = f"{slug}-ids-{cat}.txt"
            sdata.writelines(d.encode("utf8") + b"\n" for d in data)
            sdata.seek(0)
            datafile = discord.File(sdata, filename=fname)
            msg_str = _D("Here are the IDs you requested:", ssd_)

            return Response(msg_str, send_to=author, files=[datafile])

    @command_helper(
        usage=["{cmd} [@USER]"],
        desc=_Dd(
            "Get a list of your permissions, or the permissions of the mentioned user."
        ),
    )
    async def cmd_perms(
        self,
        ssd_: Optional[GuildSpecificData],
        author: discord.Member,
        user_mentions: UserMentions,
        guild: discord.Guild,
        permissions: PermissionGroup,
        leftover_args: List[str],
        target: str = "",
    ) -> CommandResponse:
        """
        Generate a permission report fit for human consumption, attempt to DM the data.
        """

        # names can have more than one word.
        target = " ".join([target, *leftover_args])
        user: Optional[MessageAuthor] = None
        if user_mentions:
            user = user_mentions[0]

        if not user_mentions and not target:
            user = author

        if not user_mentions and target:
            getuser = guild.get_member_named(target)
            if getuser is None:
                try:
                    user = await self.fetch_user(int(target))
                except (discord.NotFound, ValueError) as e:
                    raise exceptions.CommandError(
                        "Invalid user ID or server nickname, please double-check the ID and try again.",
                    ) from e
            else:
                user = getuser

        if not user:
            raise exceptions.CommandError(
                "Could not determine the discord User.  Try again.",
            )

        permissions = self.permissions.for_user(user)

        if user == author:
            perms = _D(
                "Your command permissions in %(server)s are:\n"
                "```\n%(permissions)s\n```",
                ssd_,
            ) % {
                "server": guild.name,
                "permissions": permissions.format(for_user=True),
            }
        else:
            perms = _D(
                "The command permissions for %(username)s in %(server)s are:\n"
                "```\n%(permissions)s\n```",
                ssd_,
            ) % {
                "username": user.name,
                "server": guild.name,
                "permissions": permissions.format(),
            }

        return Response(perms, send_to=author)

    @owner_only
    @command_helper(
        # fmt: off
        usage=[
            "{cmd} list\n"
            + _Dd("    Show loaded groups and list permission options.\n"),

            "{cmd} reload\n"
            + _Dd("    Reloads permissions from the permissions.ini file.\n"),

            "{cmd} add <GROUP>\n"
            + _Dd("    Add new group with defaults.\n"),

            "{cmd} remove <GROUP>\n"
            + _Dd("    Remove existing group.\n"),

            "{cmd} help <PERMISSION>\n"
            + _Dd("    Show help text for the permission option.\n"),

            "{cmd} show <GROUP> <PERMISSION>\n"
            + _Dd("    Show permission value for given group and permission.\n"),

            "{cmd} save <GROUP>\n"
            + _Dd("    Save permissions group to file.\n"),

            "{cmd} set <GROUP> <PERMISSION> [VALUE]\n"
            + _Dd("    Set permission value for the group. Without VALUE, use the default.\n"),
        ],
        # fmt: on
        desc=_Dd(
            "Manage permissions.ini configuration from within discord.\n"
            "Put a group name with spaces in quotes."
        ),
    )
    async def cmd_setperms(
        self,
        ssd_: Optional[GuildSpecificData],
        leftover_args: List[str],
        option: str = "list",
    ) -> CommandResponse:
        """
        Allows management of permissions.ini settings for the bot.
        """
        # TODO: add a method to clear / reset to default.
        option = option.lower()
        valid_options = [
            "list",
            "add",
            "remove",
            "save",
            "help",
            "show",
            "set",
            "reload",
        ]
        if option not in valid_options:
            raise exceptions.CommandError(
                "Invalid option for command: `%(option)s`",
                fmt_args={"option": option},
            )

        # Reload the permissions file from disk.
        if option == "reload":
            try:
                new_permissions = Permissions(self._perms_file)
                # Set the owner ID in case it wasn't auto...
                new_permissions.set_owner_id(self.config.owner_id)
                await new_permissions.async_validate(self)

                self.permissions = new_permissions

                return Response(
                    _D("Permissions reloaded from file successfully!", ssd_)
                )
            except Exception as e:
                raise exceptions.CommandError(
                    "Unable to reload Permissions due to an error:\n%(raw_error)s",
                    fmt_args={"raw_error": e},
                ) from e

        # List permission groups and available permission options.
        if option == "list":
            gl = []
            for section in self.permissions.register.sections:
                gl.append(f"`{section}`\n")

            editable_opts = ""
            for opt in self.permissions.register.option_list:
                if opt.section != DEFAULT_PERMS_GROUP_NAME:
                    continue

                # if opt.editable:
                editable_opts += f"`{opt.option}`\n"

            groups = "".join(gl)
            opt_list = _D(
                "## Available Groups:\n%(groups)s\n"
                "## Available Options:\n"
                "%(options)s\n",
                ssd_,
            ) % {
                "groups": groups,
                "options": editable_opts,
            }
            return Response(
                opt_list,
                delete_after=self.config.delete_delay_long,
            )

        # sub commands beyond here need at least one of leftover_args
        if not leftover_args:
            raise exceptions.CommandError(
                "You must provide a group or option name for this command.",
            )

        # Get the command args from leftovers and check them.
        group_arg = ""
        option_arg = ""
        # a group name with spaces needs quotes. Phones may type curly ones.
        quoted = re.match(r"[\"“”](.+?)[\"“”](?:\s+|$)(.*)", " ".join(leftover_args))
        if option == "help":
            group_arg = DEFAULT_PERMS_GROUP_NAME
            option_arg = leftover_args.pop(0)
        elif quoted:
            group_arg = quoted[1].strip()
            leftover_args = quoted[2].split()
        else:
            group_arg = leftover_args.pop(0)
        if option in ["set", "show"]:
            if not leftover_args:
                raise exceptions.CommandError(
                    "The %(option)s sub-command requires a group and permission name.",
                    fmt_args={"option": option},
                )
            option_arg = leftover_args.pop(0)

        value_arg = mentions_to_ids(" ".join(leftover_args))
        # the name as it must be typed in a command.
        group_text = f'"{group_arg}"' if " " in group_arg else group_arg

        # a removed group can still be saved, which deletes it from the file.
        known_groups = set(self.permissions.register.sections)
        if option == "save":
            known_groups.update(self.permissions.config.sections())

        if group_arg not in known_groups and option != "add":
            sects = ", ".join(self.permissions.register.sections)
            raise exceptions.CommandError(
                "The group `%(group)s` is not available.\n"
                "The available groups are:  %(sections)s",
                fmt_args={"group": group_arg, "sections": sects},
            )

        # Make sure the option is set if the sub-command needs it.
        if option in ["help", "set", "show"]:
            p_opt = self.permissions.register.get_config_option(group_arg, option_arg)
            if p_opt is None:
                option_arg = f"[{group_arg}] > {option_arg}"
                raise exceptions.CommandError(
                    "The permission `%(option)s` is not available.",
                    fmt_args={"option": option_arg},
                )
            opt = p_opt

        # Display some commentary about the option and its default.
        if option == "help":
            default = _D(
                "This permission can only be set by editing the permissions file.",
                ssd_,
            )
            # TODO:  perhaps use empty display values here.
            if opt.editable:
                dval = self.permissions.register.to_ini(opt, use_default=True)
                if dval == "":
                    dval = " "
                default = _D(
                    "By default this permission is set to: `%(value)s`",
                    ssd_,
                ) % {"value": dval}
            return Response(
                _D(
                    "**Permission:** `%(option)s`\n%(comment)s\n\n%(default)s",
                    ssd_,
                )
                % {
                    "option": opt.option,
                    "comment": opt.comment,
                    "default": default,
                },
                delete_after=self.config.delete_delay_long,
            )

        if option == "add":
            if leftover_args:
                raise exceptions.CommandError(
                    "Put a group name with spaces in quotes.",
                )
            if group_arg in self.permissions.register.sections:
                raise exceptions.CommandError(
                    "Cannot add group `%(group)s` it already exists.",
                    fmt_args={"group": group_arg},
                )
            # its values would count for all groups of the INI file.
            if group_arg == "DEFAULT":
                raise exceptions.CommandError(
                    "This name cannot be used:  `%(group)s`",
                    fmt_args={"group": group_arg},
                )
            async with self.aiolocks["permission_edit"]:
                self.permissions.add_group(group_arg)

            return Response(
                _D(
                    "Successfully added new group:  `%(group)s`\n"
                    "You can now customize the permissions with:  `setperms set %(group)s`\n"
                    "Make sure to save the new group with:  `setperms save %(group)s`",
                    ssd_,
                )
                % {"group": group_text}
            )

        if option == "remove":
            if group_arg in [DEFAULT_OWNER_GROUP_NAME, DEFAULT_PERMS_GROUP_NAME]:
                raise exceptions.CommandError("Cannot remove built-in group.")

            async with self.aiolocks["permission_edit"]:
                self.permissions.remove_group(group_arg)

            return Response(
                _D(
                    "Successfully removed group:  `%(group)s`\n"
                    "Make sure to save this change with:  `setperms save %(group)s`",
                    ssd_,
                )
                % {"group": group_text}
            )

        # Save the current config value to the INI file.
        if option == "save":
            if group_arg == DEFAULT_OWNER_GROUP_NAME:
                raise exceptions.CommandError(
                    "The owner group is not editable.",
                )

            async with self.aiolocks["permission_edit"]:
                saved = self.permissions.save_group(group_arg)

            if not saved:
                raise exceptions.CommandError(
                    "Failed to save the group:  `%(group)s`",
                    fmt_args={"group": group_arg},
                )
            return Response(
                _D("Successfully saved the group:  `%(group)s`", ssd_)
                % {"group": group_arg}
            )

        # Display the current permissions group and INI file values.
        if option == "show":
            cur_val, ini_val, empty_display_val = (
                str(", ".join(sorted(map(str, v))) if isinstance(v, set) else v)
                for v in self.permissions.register.get_values(opt)
            )
            return Response(
                _D(
                    "**Permission:** `%(permission)s`\n"
                    "Current Value:  `%(loaded)s`\n"
                    "INI File Value:  `%(ini)s`",
                    ssd_,
                )
                % {
                    "permission": opt,
                    "loaded": cur_val or empty_display_val or " ",
                    "ini": ini_val or empty_display_val or " ",
                },
            )

        # update a permission, but don't save it.
        if option == "set":
            if group_arg == DEFAULT_OWNER_GROUP_NAME:
                raise exceptions.CommandError(
                    "The owner group is not editable.",
                )

            log.debug(
                "Doing set on %(option)s with value: %(value)s",
                {"option": opt, "value": value_arg},
            )
            if not value_arg:
                value_arg = self.permissions.register.to_ini(opt, use_default=True)
            async with self.aiolocks["permission_update"]:
                updated = self.permissions.update_option(opt, value_arg)
            if not updated:
                raise exceptions.CommandError(
                    "Permission `%(option)s` was not updated!",
                    fmt_args={"option": opt},
                )
            return Response(
                _D(
                    "Permission `%(permission)s` was updated for this session.\n"
                    "To save the change use `setperms save %(section)s %(option)s`",
                    ssd_,
                )
                % {
                    "permission": opt,
                    "section": group_text,
                    "option": opt.option,
                }
            )

        return None

    @owner_only
    @command_helper(
        usage=["{cmd} <NAME>"],
        desc=_Dd(
            "Change the bot's username on discord.\n"
            "Note: The API may limit name changes to twice per hour."
        ),
    )
    async def cmd_setname(
        self, ssd_: Optional[GuildSpecificData], leftover_args: List[str], name: str
    ) -> CommandResponse:
        """
        Update the bot's username on discord.
        """

        name = " ".join([name, *leftover_args])

        try:
            if self.user:
                await self.user.edit(username=name)

        except discord.HTTPException as e:
            raise exceptions.CommandError(
                "Failed to change username. Did you change names too many times?\n"
                "Remember name changes are limited to twice per hour.\n"
            ) from e

        except Exception as e:
            raise exceptions.CommandError(
                "Failed to change username due to error:  \n%(raw_error)s",
                fmt_args={"raw_error": e},
            ) from e

        return Response(
            _D("Set the bot's username to `%(name)s`", ssd_) % {"name": name}
        )

    @command_helper(
        usage=["{cmd} <NICK>"], desc=_Dd("Change the DJ-Roomba's nickname.")
    )
    async def cmd_setnick(
        self,
        ssd_: Optional[GuildSpecificData],
        guild: discord.Guild,
        channel: MessageableChannel,
        leftover_args: List[str],
        nick: str,
    ) -> CommandResponse:
        """
        Update the bot nickname.
        """

        if not channel.permissions_for(guild.me).change_nickname:
            raise exceptions.CommandError("Unable to change nickname: no permission.")

        nick = " ".join([nick, *leftover_args])

        try:
            await guild.me.edit(nick=nick)
        except Exception as e:
            raise exceptions.CommandError(
                "Failed to set nickname due to error:  \n%(raw_error)s",
                fmt_args={"raw_error": e},
            ) from e

        return Response(
            _D("Set the bot's nickname to `%(nick)s`", ssd_) % {"nick": nick}
        )

    @command_helper(
        # fmt: off
        usage=[
            "{cmd} <PREFIX>\n"
            + _Dd("    Set a per-server command prefix."),
            "{cmd} clear\n"
            + _Dd("    Clear the per-server command prefix."),
        ],
        # fmt: on
        desc=_Dd(
            "Override the default command prefix in the server.\n"
            "The option EnablePrefixPerGuild must be enabled first."
        ),
    )
    async def cmd_setprefix(
        self, ssd_: Optional[GuildSpecificData], prefix: str
    ) -> CommandResponse:
        """
        Override the command prefix for the calling guild.
        """
        if ssd_ and self.config.enable_options_per_guild:
            # TODO: maybe filter odd unicode or bad words...
            # Filter custom guild emoji, bot can only use in-guild emoji.
            emoji_match = re.match(r"^<a?:(.+):(\d+)>$", prefix)
            if emoji_match:
                _e_name, e_id = emoji_match.groups()
                try:
                    emoji = self.get_emoji(int(e_id))
                except ValueError:
                    emoji = None
                if not emoji:
                    raise exceptions.CommandError(
                        "Custom emoji must be from this server to use as a prefix.",
                    )

            if "clear" == prefix:
                ssd_.clear_command_prefix()
                await ssd_.save_guild_options_file()
                return Response(_D("Server command prefix is cleared.", ssd_))

            ssd_.command_prefix = prefix
            await ssd_.save_guild_options_file()
            return Response(
                _D("Server command prefix is now:  %(prefix)s", ssd_)
                % {"prefix": prefix},
                delete_after=self.config.delete_delay_long,
            )

        raise exceptions.CommandError(
            "Prefix per server is not enabled!\n"
            "Use the config command to update the prefix instead.",
        )

    @command_helper(
        # fmt: off
        usage=[
            "{cmd} show\n"
            + _Dd("    Show language codes available to use.\n"),

            "{cmd} set [LOCALE]\n"
            + _Dd("    Set the desired language for this server.\n"),

            "{cmd} reset\n"
            + _Dd("    Reset the server language to bot's default language.\n"),
        ],
        # fmt: on
        desc=_Dd("Manage the language used for messages in the calling server."),
    )
    async def cmd_language(
        self,
        ssd_: Optional[GuildSpecificData],
        subcmd: str = "show",
        lang_code: str = "",
    ) -> CommandResponse:
        """
        Allow management of per-server language settings.
        This does not depend on an option, outside of default language.
        """
        if not ssd_:
            raise exceptions.CommandError("This command can only be used in guilds.")

        subcmd = subcmd.lower()
        if subcmd not in ["show", "set", "reset"]:
            raise exceptions.CommandError(
                "Invalid sub-command given. Use the help command for more information."
            )

        langdir = pathlib.Path(DEFAULT_I18N_DIR)
        available_langs = set()
        for f in langdir.glob("*/LC_MESSAGES/*.mo"):
            available_langs.add(f.parent.parent.name)

        if subcmd == "show":
            return Response(
                _D(
                    "**Current Language:** `%(locale)s`\n"
                    "**Available Languages:**\n```\n%(languages)s```",
                    ssd_,
                )
                % {
                    "locale": get_language(ssd_),
                    # "xx" is only for testing, its texts are reversed.
                    "languages": ", ".join(sorted(available_langs - {"xx"})),
                }
            )

        if subcmd == "set":
            names = {name.lower(): name for name in available_langs}
            if lang_code.lower() not in names:
                raise exceptions.CommandError(
                    "Cannot set language to `%(locale)s` it is not available.",
                    fmt_args={"locale": lang_code},
                )
            lang_code = names[lang_code.lower()]
            ssd_.lang_code = lang_code
            await ssd_.save_guild_options_file()
            return Response(
                _D("Language for this server now set to: `%(locale)s`", ssd_)
                % {"locale": lang_code},
            )

        if subcmd == "reset":
            ssd_.lang_code = ""
            await ssd_.save_guild_options_file()
            return Response(
                _D(
                    "Language for this server has been reset to: `%(locale)s`",
                    ssd_,
                )
                % {"locale": get_language(ssd_)},
            )

        return None

    @owner_only
    @command_helper(
        usage=["{cmd} [URL]"],
        desc=_Dd(
            "Change DJ-Roomba's avatar.\n"
            "Attaching a file and omitting the url parameter also works.\n"
        ),
    )
    async def cmd_setavatar(
        self,
        ssd_: Optional[GuildSpecificData],
        message: Optional[discord.Message],
        av_url: str = "",
    ) -> CommandResponse:
        """
        Update the bot avatar with an image URL or attachment.
        """

        url = self.downloader.get_url_or_none(av_url)
        if message and message.attachments:
            thing = message.attachments[0].url
        elif url:
            thing = url
        else:
            raise exceptions.CommandError("You must provide a URL or attach a file.")

        try:
            timeout = aiohttp.ClientTimeout(total=10)
            if self.user and self.session:
                async with self.session.get(thing, timeout=timeout) as res:
                    await self.user.edit(avatar=await res.read())

        except Exception as e:
            raise exceptions.CommandError(
                "Unable to change avatar due to error:  \n%(raw_error)s",
                fmt_args={"raw_error": e},
            ) from e

        return Response(_D("Changed the bot's avatar.", ssd_))

    @command_helper(
        desc=_Dd("Force DJ-Roomba to disconnect from the discord server."),
    )
    async def cmd_disconnect(self, guild: discord.Guild) -> CommandResponse:
        """
        Forcibly disconnect the voice client from the calling server.
        """
        ssd = self.server_data[guild.id]
        voice_client = self.get_player_in(guild)
        if voice_client:
            await self.disconnect_voice_client(guild)
            return Response(
                _D("Disconnected from server `%(guild)s`", ssd) % {"guild": guild.name},
            )

        # check for a raw voice client instead.
        for vc in self.voice_clients:
            if not hasattr(vc.channel, "guild"):
                log.warning(
                    "DJ-Roomba found a %s with no guild!  This could be a problem.",
                    type(vc),
                )
                continue

            if vc.channel.guild and vc.channel.guild == guild:
                await self.disconnect_voice_client(guild)
                return Response(
                    _D("Disconnected a playerless voice client? [BUG]", ssd)
                )

        raise exceptions.CommandError(
            "Not currently connected to server `%(guild)s`",
            fmt_args={"guild": guild.name},
        )

    @command_helper(
        # fmt: off
        usage=[
            "{cmd} [soft]\n"
            + _Dd("    Attempt to reload without process restart. The default option.\n"),
            "{cmd} full\n"
            + _Dd("    Attempt to restart the entire DJ-Roomba process, reloading everything.\n"),
            "{cmd} uppip\n"
            + _Dd("    Full restart, but attempt to update pip packages before restart.\n"),
            "{cmd} upgit\n"
            + _Dd("    Full restart, but update DJ-Roomba source code with git first.\n"),
            "{cmd} upgrade\n"
            + _Dd("    Attempt to update all dependency and source code before fully restarting.\n"),
        ],
        # fmt: on
        desc=_Dd(
            "Attempts to restart the DJ-Roomba in a number of different ways.\n"
            "With no option supplied, a `soft` restart is implied.\n"
            "It can be used to remotely update a DJ-Roomba installation, but should be used with care.\n"
            "If you have a service manager, we recommend using it instead of this command for restarts.\n"
        ),
    )
    async def cmd_restart(
        self,
        _player: Optional[MusicPlayer],
        guild: discord.Guild,
        channel: MessageableChannel,
        opt: str = "soft",
    ) -> CommandResponse:
        """
        Usage:
            {command_prefix}restart [soft|full|upgrade|upgit|uppip]
        """
        # TODO:  move the update stuff to its own command, including update check.
        opt = opt.strip().lower()
        if opt not in ["soft", "full", "upgrade", "uppip", "upgit"]:
            raise exceptions.CommandError(
                "Invalid option given, use one of:  soft, full, upgrade, uppip, or upgit"
            )

        out_msg = ""
        if opt == "soft":
            out_msg = _D(
                "%(emoji)s Restarting current instance...",
                self.server_data[guild.id],
            ) % {"emoji": EMOJI_RESTART_SOFT}
        elif opt == "full":
            out_msg = _D(
                "%(emoji)s Restarting bot process...",
                self.server_data[guild.id],
            ) % {"emoji": EMOJI_RESTART_FULL}
        elif opt == "uppip":
            out_msg = _D(
                "%(emoji)s Will try to upgrade required pip packages and restart the bot...",
                self.server_data[guild.id],
            ) % {"emoji": EMOJI_UPDATE_PIP}
        elif opt == "upgit":
            out_msg = _D(
                "%(emoji)s Will try to update bot code with git and restart the bot...",
                self.server_data[guild.id],
            ) % {"emoji": EMOJI_UPDATE_GIT}
        elif opt == "upgrade":
            out_msg = _D(
                "%(emoji)s Will try to upgrade everything and restart the bot...",
                self.server_data[guild.id],
            ) % {"emoji": EMOJI_UPDATE_ALL}

        # the shutdown deletes all messages that have a delay.
        await self.safe_send_message(channel, Response(out_msg, delete_after=0))

        if _player and _player.is_paused:
            _player.resume()

        await self.disconnect_all_voice_clients()
        if opt == "soft":
            raise exceptions.RestartSignal(code=exceptions.RestartCode.RESTART_SOFT)

        if opt == "full":
            raise exceptions.RestartSignal(code=exceptions.RestartCode.RESTART_FULL)

        if opt == "upgrade":
            raise exceptions.RestartSignal(
                code=exceptions.RestartCode.RESTART_UPGRADE_ALL
            )

        if opt == "uppip":
            raise exceptions.RestartSignal(
                code=exceptions.RestartCode.RESTART_UPGRADE_PIP
            )

        if opt == "upgit":
            raise exceptions.RestartSignal(
                code=exceptions.RestartCode.RESTART_UPGRADE_GIT
            )

        return None

    @command_helper(
        desc=_Dd("Disconnect from all voice channels and close the DJ-Roomba process.")
    )
    async def cmd_shutdown(
        self, guild: discord.Guild, channel: MessageableChannel
    ) -> CommandResponse:
        """
        Disconnects from voice channels and raises the TerminateSignal
        which is hopefully respected by all the loopy async processes
        and then results in DJ-Roomba cleanly shutting down.
        """
        await self.safe_send_message(
            channel,
            # the shutdown deletes all messages that have a delay.
            Response("\N{WAVING HAND SIGN}", force_text=True, delete_after=0),
        )

        player = self.get_player_in(guild)
        if player and player.is_paused:
            player.resume()

        await self.disconnect_all_voice_clients()
        raise exceptions.TerminateSignal()

    @command_helper(
        # fmt: off
        usage=[
            "{cmd} <NAME | ID>\n"
            + _Dd("   Leave the discord server given by name or server ID."),
        ],
        # fmt: on
        desc=_Dd(
            "Force DJ-Roomba to leave the given Discord server.\n"
            "Names are case-sensitive, so using an ID number is more reliable.\n"
        ),
    )
    async def cmd_leaveserver(
        self, ssd_: Optional[GuildSpecificData], val: str, leftover_args: List[str]
    ) -> CommandResponse:
        """
        Forces the bot to leave a server.
        """
        guild_name = " ".join([val, *leftover_args])
        leave_guild = discord.utils.get(self.guilds, name=guild_name)
        if leave_guild is None and guild_name.isdecimal():
            leave_guild = self.get_guild(int(guild_name))

        if leave_guild is None:
            raise exceptions.CommandError(
                "No guild was found with the ID or name `%(input)s`",
                fmt_args={"input": guild_name},
            )

        await leave_guild.leave()

        guild_name = leave_guild.name
        guild_owner = (
            leave_guild.owner.name if leave_guild.owner else _D("Unknown Owner", ssd_)
        )
        guild_id = leave_guild.id
        # TODO: this response doesn't make sense if the command is issued
        # from within the server being left.
        return Response(
            _D(
                "Left the guild: `%(name)s` (Owner: `%(owner)s`, ID: `%(id)s`)",
                ssd_,
            )
            % {"name": guild_name, "owner": guild_owner, "id": guild_id}
        )

    @dev_only
    @command_helper(
        desc=_Dd(
            "This command issues a log at level CRITICAL, but does nothing else.\n"
            "Can be used to manually pinpoint events in the DJ-Roomba log file.\n"
        ),
    )
    async def cmd_breakpoint(self, guild: discord.Guild) -> CommandResponse:
        """
        Do nothing but print a critical level error to the log.
        """
        uid = str(uuid.uuid4())
        ssd = self.server_data[guild.id]
        log.critical("Activating debug breakpoint ID: %(uuid)s", {"uuid": uid})
        return Response(_D("Logged breakpoint with ID:  %(uuid)s", ssd) % {"uuid": uid})

    @dev_only
    @command_helper(
        # fmt: off
        usage=[
            "{cmd}\n"
            + _Dd("    View most common types reported by objgraph.\n"),

            "{cmd} growth\n"
            + _Dd("    View limited objgraph.show_growth() output.\n"),

            "{cmd} leaks\n"
            + _Dd("    View most common types of leaking objects.\n"),

            "{cmd} leakstats\n"
            + _Dd("    View typestats of leaking objects.\n"),

            "{cmd} [objgraph.function(...)]\n"
            + _Dd("    Evaluate the given function and arguments on objgraph.\n"),
        ],
        # fmt: on
        desc=_Dd(
            "Interact with objgraph, if it is installed, to gain insight into memory usage.\n"
            "You can pass an arbitrary method with arguments (but no spaces!) that is a member of objgraph.\n"
            "Since this method evaluates arbitrary code, it is considered dangerous like the debug command.\n"
        )
    )
    async def cmd_objgraph(
        self,
        message: discord.Message,  # pylint: disable=unused-argument
        channel: MessageableChannel,
        func: str = "most_common_types()",
    ) -> CommandResponse:
        """
        Interact with objgraph to make it spill the beans.
        """
        if not objgraph:
            raise exceptions.CommandError(
                "Could not import `objgraph`, is it installed?"
            )

        await self.safe_send_typing(channel)

        data: Any = None
        if func == "growth":
            f = StringIO()
            objgraph.show_growth(limit=10, file=f)
            f.seek(0)
            data = f.read()
            f.close()

        elif func == "leaks":
            f = StringIO()
            objgraph.show_most_common_types(
                objects=objgraph.get_leaking_objects(), file=f
            )
            f.seek(0)
            data = f.read()
            f.close()

        elif func == "leakstats":
            data = objgraph.typestats(objects=objgraph.get_leaking_objects())

        else:
            data = eval("objgraph." + func)  # pylint: disable=eval-used

        return Response(data, codeblock="py")

    @dev_only
    @command_helper(
        # fmt: off
        usage=[
            "{cmd} [PYCODE]\n",
        ],
        # fmt: on
        desc=_Dd(
            "This command will execute arbitrary python code in the command scope.\n"
            "First eval() is attempted, if exceptions are thrown exec() is tried next.\n"
            "If eval is successful, it's return value is displayed.\n"
            "If exec is successful, a value can be set to local variable `result` and that value will be returned.\n"
            "\n"
            "Multi-line code can be executed if wrapped in code-block.\n"
            "Otherwise only a single line may be executed.\n"
            "\n"
            "This command may be removed in a future version, and is used by developers to debug DJ-Roomba behaviour.\n"
            "The danger of this command cannot be understated. Do not use it or give access to it if you do not understand the risks!\n"
        ),
    )
    async def cmd_debug(
        self,
        _player: Optional[MusicPlayer],
        message: discord.Message,  # pylint: disable=unused-argument
        channel: GuildMessageableChannels,  # pylint: disable=unused-argument
        guild: discord.Guild,  # pylint: disable=unused-argument
        author: discord.Member,  # pylint: disable=unused-argument
        permissions: PermissionGroup,  # pylint: disable=unused-argument
        *,
        data: str,
    ) -> CommandResponse:
        """
        Command for debugging DJ-Roomba in real-time.
        It is dangerous and should maybe be removed in later versions...
        """
        codeblock = "```py\n{}\n```"
        result = None

        if data.startswith("```") and data.endswith("```"):
            code = "\n".join(data.lstrip("`").rstrip("`\n").split("\n")[1:])
        else:
            code = data.strip("` \n")

        try:
            run_type = "eval"
            result = eval(code)  # pylint: disable=eval-used
            log.debug("Debug code ran with eval().")
        except Exception:  # pylint: disable=broad-exception-caught
            try:
                run_type = "exec"
                # exec needs a fake locals so we can get `result` from it.
                lscope: Dict[str, Any] = {}
                # exec also needs locals() to be in globals() for access to work.
                gscope = globals().copy()
                gscope.update(locals().copy())
                exec(code, gscope, lscope)  # pylint: disable=exec-used
                log.debug("Debug code ran with exec().")
                result = lscope.get("result", result)
            except Exception as e:
                log.exception("Debug code failed to execute.")
                raise exceptions.CommandError(
                    "Failed to execute debug code:\n%(py_code)s\n"
                    "Exception: ```\n%(ex_name)s:\n%(ex_text)s```",
                    fmt_args={
                        "py_code": codeblock.format(code),
                        "ex_name": type(e).__name__,
                        "ex_text": e,
                    },
                ) from e

        if asyncio.iscoroutine(result):
            result = await result

        return Response(f"**{run_type}() Result:**\n{codeblock.format(result)}")

    @dev_only
    @command_helper(desc=_Dd("Makes default INI files."))
    async def cmd_makeini(self, ssd_: Optional[GuildSpecificData]) -> CommandResponse:
        """Generates an example ini file, used for comparing example_options.ini to documentation in code."""
        self.config.register.write_default_ini(write_path(EXAMPLE_OPTIONS_FILE))
        return Response(_D("Saved the requested INI file to disk. Go check it", ssd_))

    @owner_only
    @command_helper(
        desc=_Dd(
            "Display the current bot version and check for updates to DJ-Roomba or dependencies.\n"
        ),
    )
    async def cmd_checkupdates(
        self, ssd_: Optional[GuildSpecificData], channel: MessageableChannel
    ) -> CommandResponse:
        """
        Usage:
            {command_prefix}checkupdates

        Display the current bot version and check for updates to DJ-Roomba or dependencies.
        """
        git_status = ""
        pip_status = ""
        updates = False
        failed = False

        await self.safe_send_typing(channel)

        # attempt fetching git info.
        try:
            git_bin = shutil.which("git")
            if not git_bin:
                raise RuntimeError("Could not locate git executable.")

            loop = asyncio.get_running_loop()
            branch_name = await loop.run_in_executor(None, get_bot_branch, git_bin)
            if not await loop.run_in_executor(
                None, check_bot_updates, git_bin, branch_name
            ):
                git_status = _D("No updates in branch `%(branch)s` remote.", ssd_) % {
                    "branch": branch_name
                }
            else:
                git_status = _D(
                    "New commits are available in `%(branch)s` branch remote.",
                    ssd_,
                ) % {"branch": branch_name}
                updates = True
        except (OSError, ValueError, ConnectionError, RuntimeError):
            failed = True
            log.exception("Failed while checking for updates via git command.")
            git_status = _D("Error while checking, see logs for details.", ssd_)

        # attempt to fetch pip info.
        try:
            pip_cmd_check = [
                sys.executable,
                "-m",
                "pip",
                "install",
                "-U",
                "-r",
                "./requirements.txt",
                "--quiet",
                "--dry-run",
                "--report",
                "-",
            ]
            pip_cmd = await asyncio.create_subprocess_exec(
                *pip_cmd_check,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            pip_stdout, _stderr = await pip_cmd.communicate()
            pip_json = json.loads(pip_stdout)
            pip_packages = ""
            for pkg in pip_json.get("install", []):
                meta = pkg.get("metadata", {})
                if not meta:
                    log.debug("Package missing meta in pip report.")
                    continue
                name = meta.get("name", "")
                ver = meta.get("version", "")
                if name and ver:
                    pip_packages += _D(
                        "Update for `%(name)s` to version: `%(version)s`\n", ssd_
                    ) % {"name": name, "version": ver}
            if pip_packages:
                pip_status = pip_packages
                updates = True
            else:
                pip_status = _D("No updates for dependencies found.", ssd_)
        except (OSError, ValueError, ConnectionError):
            failed = True
            log.exception("Failed to get pip update status due to some error.")
            pip_status = _D("Error while checking, see logs for details.", ssd_)

        if updates:
            header = _D("There are updates for DJ-Roomba available for download.", ssd_)
        elif failed:
            header = _D("Could not check for all updates.", ssd_)
        else:
            header = _D("DJ-Roomba is totally up-to-date!", ssd_)

        return Response(
            _D(
                "%(status)s\n\n"
                "**Source Code Updates:**\n%(git_status)s\n\n"
                "**Dependency Updates:**\n%(pip_status)s",
                ssd_,
            )
            % {
                "status": header,
                "git_status": git_status,
                "pip_status": pip_status,
            },
            delete_after=self.config.delete_delay_long,
        )

    @command_helper(
        desc=_Dd("Displays the DJ-Roomba uptime, or time since last start / restart."),
    )
    async def cmd_uptime(self, ssd_: Optional[GuildSpecificData]) -> CommandResponse:
        """
        Usage:
            {command_prefix}uptime

        Displays the DJ-Roomba uptime, since last start/restart.
        """
        uptime = time.time() - self._init_time
        delta = format_song_duration(uptime)
        name = DEFAULT_BOT_NAME
        if self.user:
            name = self.user.name
        return Response(
            _D("%(name)s has been online for `%(time)s`", ssd_)
            % {"name": name, "time": delta},
        )

    @owner_only
    @command_helper(
        desc=_Dd(
            "Display latency information for Discord API and all connected voice clients."
        ),
    )
    async def cmd_botlatency(
        self, ssd_: Optional[GuildSpecificData]
    ) -> CommandResponse:
        """
        Command botlatency Prints latency info for everything.
        """
        vclats = ""
        cur_bw: float = 0
        for vc in self.voice_clients:
            if not isinstance(vc, discord.VoiceClient) or not hasattr(
                vc.channel, "rtc_region"
            ):
                log.debug("Got a strange voice client entry.")
                continue

            kbitrate = int(vc.channel.bitrate / 1000)
            cur_bw += kbitrate
            vl = vc.latency * 1000
            vla = vc.average_latency * 1000
            # Display Auto for region instead of None
            region = vc.channel.rtc_region or "auto"
            vclats += _D(
                "- `%(delay).0f ms` (`%(avg).0f ms` Avg.) in region: `%(region)s` using %(bitrate)s kbps.\n",
                ssd_,
            ) % {"delay": vl, "avg": vla, "region": region, "bitrate": kbitrate}

        if not vclats:
            vclats = _D("No voice clients connected.\n", ssd_)

        sl = self.latency * 1000
        cur_suffix = "kbps"
        if cur_bw > 1000:
            cur_bw /= 1000
            cur_suffix = "mbps"
        return Response(
            _D(
                "**API Latency:** `%(delay).0f ms`\n"
                "**VoiceClient Latency:**\n%(voices)s\n"
                "Using approximately %(rate).2f %(suffix)s of bandwidth total.",
                ssd_,
            )
            % {"delay": sl, "voices": vclats, "rate": cur_bw, "suffix": cur_suffix}
        )

    @command_helper(
        desc=_Dd("Display API latency and Voice latency if DJ-Roomba is connected."),
    )
    async def cmd_latency(
        self, ssd_: Optional[GuildSpecificData], guild: discord.Guild
    ) -> CommandResponse:
        """
        Command latency for current guild / voice connections.
        """

        voice_lat = ""
        if guild.id in self.players:
            vc = self.players[guild.id].voice_client
            if vc:
                bitrate = int(vc.channel.bitrate / 1000)
                vl = vc.latency * 1000
                vla = vc.average_latency * 1000
                # TRANSLATORS: short for automatic, displayed when voice region is not selected.
                vcr = vc.channel.rtc_region or _D("auto", ssd_)
                voice_lat = _D(
                    "\n**Voice Latency:** `%(delay).0f ms` (`%(average).0f ms` Avg.) in region `%(region)s` using %(bitrate)s kbps",
                    ssd_,
                ) % {"delay": vl, "average": vla, "region": vcr, "bitrate": bitrate}
        sl = self.latency * 1000
        return Response(
            _D("**API Latency:** `%(delay).0f ms`%(voice)s", ssd_)
            % {"delay": sl, "voice": voice_lat},
        )

    @command_helper(
        desc=_Dd("Display DJ-Roomba version number in the chat."),
    )
    async def cmd_botversion(
        self, ssd_: Optional[GuildSpecificData]
    ) -> CommandResponse:
        """Command to check DJ-Roomba version string in discord."""
        return Response(
            _D(
                "https://github.com/Jimgersnap/DJ-Roomba\n"
                "Current version:  `%(version)s`",
                ssd_,
            )
            % {"version": BOTVERSION}
        )

    @owner_only
    @command_helper(
        # fmt: off
        usage=[
            "{cmd}\n"
            + _Dd("    Update the cookies.txt file using a cookies.txt attachment."),

            "{cmd} [off | on]\n"
            + _Dd("    Enable or disable cookies.txt file without deleting it."),
        ],
        # fmt: on
        desc=_Dd(
            "Allows management of the cookies feature in yt-dlp.\n"
            "When updating cookies, you must upload a file named cookies.txt\n"
            "If cookies are disabled, uploading will enable the feature.\n"
            "Uploads will delete existing cookies, including disabled cookies file.\n"
            "\n"
            "WARNING:\n"
            "  Copying cookies can risk exposing your personal information or accounts,\n"
            "  and may result in account bans or theft if you are not careful.\n"
            "  It is not recommended due to these risks, and you should not use this\n"
            "  feature if you do not understand how to avoid the risks."
        ),
    )
    async def cmd_setcookies(
        self, ssd_: Optional[GuildSpecificData], message: discord.Message, opt: str = ""
    ) -> CommandResponse:
        """
        setcookies command allows management of yt-dlp cookies feature.
        """
        opt = opt.lower()
        if opt == "on":
            if self.downloader.cookies_enabled:
                raise exceptions.CommandError("Cookies already enabled.")

            if (
                not self.config.disabled_cookies_path.is_file()
                and not self.config.cookies_path.is_file()
            ):
                raise exceptions.CommandError(
                    "Cookies must be uploaded to be enabled. (Missing cookies file.)"
                )

            # check for cookies file and use it.
            if self.config.cookies_path.is_file():
                self.downloader.enable_ytdl_cookies()
            else:
                # or rename the file as needed.
                try:
                    self.config.disabled_cookies_path.rename(self.config.cookies_path)
                    self.downloader.enable_ytdl_cookies()
                except OSError as e:
                    raise exceptions.CommandError(
                        "Could not enable cookies due to error:  %(raw_error)s",
                        fmt_args={"raw_error": e},
                    ) from e
            return Response(_D("Cookies have been enabled.", ssd_))

        if opt == "off":
            if self.downloader.cookies_enabled:
                self.downloader.disable_ytdl_cookies()

            if self.config.cookies_path.is_file():
                try:
                    self.config.cookies_path.rename(self.config.disabled_cookies_path)
                except OSError as e:
                    raise exceptions.CommandError(
                        "Could not rename cookies file due to error:  %(raw_error)s\n"
                        "Cookies temporarily disabled and will be re-enabled on next restart.",
                        fmt_args={"raw_error": e},
                    ) from e
            return Response(_D("Cookies have been disabled.", ssd_))

        # check for attached files and inspect them for use.
        if not message.attachments:
            raise exceptions.CommandError(
                "No attached uploads were found, try again while uploading a cookie file."
            )

        # no song can be loaded with a wrong file, so check it before it is used.
        new_file = self.config.cookies_path.with_suffix(".new")
        try:
            await message.attachments[0].save(new_file)
            try:
                youtube_dl.cookies.YoutubeDLCookieJar(new_file).load()
            except (OSError, ValueError) as e:
                raise exceptions.CommandError(
                    "This is not a cookies file in Netscape format:  %(raw_error)s",
                    fmt_args={"raw_error": e},
                ) from e
            new_file.replace(self.config.cookies_path)
        except discord.HTTPException as e:
            raise exceptions.CommandError(
                "Error downloading the cookies file from discord:  %(raw_error)s",
                fmt_args={"raw_error": e},
            ) from e
        except OSError as e:
            raise exceptions.CommandError(
                "Could not save cookies to disk:  %(raw_error)s",
                fmt_args={"raw_error": e},
            ) from e
        finally:
            new_file.unlink(missing_ok=True)

        # check for a disabled cookies file and remove it.
        if self.config.disabled_cookies_path.is_file():
            try:
                self.config.disabled_cookies_path.unlink()
            except OSError as e:
                log.warning(
                    "Could not remove old, disabled cookies file:  %(raw_error)s",
                    {"raw_error": e},
                )

        # this also replaces older cookies.
        self.downloader.enable_ytdl_cookies()

        return Response(_D("Cookies uploaded and enabled.", ssd_))

    async def on_message(self, message: discord.Message) -> None:
        """
        Event called by discord.py when any message is sent to/around the bot.
        https://discordpy.readthedocs.io/en/stable/api.html#discord.on_message
        """
        await self.wait_until_ready()

        if not message.channel:
            log.debug("Got a message with no channel, somehow:  %s", message)
            return

        if message.channel.guild:
            command_prefix = self.server_data[message.channel.guild.id].command_prefix
        else:
            command_prefix = self.config.command_prefix
        message_content = message.content.strip()
        # if the prefix is an emoji, silently remove the space often auto-inserted after it.
        # this regex will get us close enough to knowing if an unicode emoji is in the prefix...
        emoji_regex = re.compile(r"^(<a?:.+:\d+>|:.+:|[^ -~]+)$")
        if emoji_regex.match(command_prefix):
            message_content = message_content.replace(
                f"{command_prefix} ", command_prefix, 1
            )

        # lastly check if we allow bot mentions for commands.
        self_mention = "<@DJ-Roomba>"  # placeholder
        if self.user:
            self_mention = f"<@{self.user.id}>"
        if not message_content.startswith(command_prefix) and not (
            self.config.commands_via_mention
            and message_content.startswith(self_mention)
        ):
            return

        # ignore self
        if message.author == self.user:
            log.warning("Ignoring command from myself (%s)", message.content)
            return

        # ignore bots
        if (
            message.author.bot
            and message.author.id not in self.config.bot_exception_ids
        ):
            log.warning("Ignoring command from other bot (%s)", message.content)
            return

        # ignore any channel type we can't respond to. Also type checking.
        if (not isinstance(message.channel, discord.abc.GuildChannel)) and (
            not isinstance(message.channel, discord.abc.PrivateChannel)
        ):
            log.warning(
                "Ignoring command from channel of type:  %s", type(message.channel)
            )
            return

        # if via mentions, we treat the mention as a prefix for args extraction.
        if self.config.commands_via_mention and message_content.startswith(
            self_mention
        ):
            # remove the space often included after mentions.
            message_content = (
                self_mention + message_content[len(self_mention) :].lstrip()
            )
            command_prefix = self_mention

        # handle spaces inside of a command prefix.
        # this is only possible through manual edits to the config.
        if " " in command_prefix:
            invalid_prefix = command_prefix
            command_prefix = command_prefix.replace(" ", "_")
            message_content = message_content.replace(invalid_prefix, command_prefix, 1)

        # Extract the command name and args from the message content.
        command, *text = re.split(r"\s+", message_content, maxsplit=1)
        command = command[len(command_prefix) :].lower().strip()
        args = text[0].split(" ") if text else []

        # Check if the incomming command is a "natural" command.
        handler = getattr(self, "cmd_" + command, None)
        if not handler:
            # If no natural command was found, check for aliases when enabled.
            if self.config.usealias:
                # log.debug("Checking for alias with: %s", command)
                command, alias_arg_str = self.aliases.from_alias(command)
                handler = getattr(self, "cmd_" + command, None)
                if not handler:
                    return
                # log.debug("Alias found:  %s %s", command, alias_arg_str)
                # Complex aliases may have args of their own.
                # We assume the user args go after the alias args.
                if alias_arg_str:
                    args = alias_arg_str.split(" ") + args
            # Or ignore aliases, and this non-existent command.
            else:
                return

        # An extra space is not an empty argument, but code and file names keep theirs.
        if command != "debug":
            words, *file = re.split(
                r"(?:^| )(?=file://)", " ".join(args), maxsplit=1, flags=re.IGNORECASE
            )
            args = words.split()
            if file:
                args += file[0].split(" ")

        # Legacy / Backwards compat, remap alternative sub-command args.
        args = getattr(handler, "remap_subcommands", list)(args)

        # check for private channel usage, only limited commands can be used in DM.
        if isinstance(message.channel, discord.abc.PrivateChannel):
            if not (
                message.author.id == self.config.owner_id
                and getattr(handler, "cmd_in_dm", False)
            ):
                await self.safe_send_message(
                    message.channel,
                    ErrorResponse(
                        _D("You cannot use this bot in private messages.", None)
                    ),
                )
                return

        # Make sure we only listen in guild channels we are bound to.
        if message.guild and not self.can_listen_in(message.guild, message.channel.id):
            log.debug(
                "Unbound channel (%s) in server:  %s", message.channel, message.guild
            )
            return

        # check for user id or name in blacklist.
        if self.is_blocked(message.author):
            # TODO:  maybe add a config option to enable telling users they are blocked.
            log.warning(
                "User in block list: %(id)s/%(name)s  tried command: %(command)s",
                {"id": message.author.id, "name": message.author, "command": command},
            )
            return

        # all command validation checks passed, log a successful message
        log.info(
            "Message from %(id)s/%(name)s: %(message)s",
            {
                "id": message.author.id,
                "name": message.author,
                "message": message_content.replace("\n", "\n... "),
            },
        )

        # Get user's musicbot permissions for use in later checks and commands.
        user_permissions = self.permissions.for_user(message.author)

        # Extract the function signature of the cmd_* command to assign proper values later.
        argspec = inspect.signature(handler)
        params = argspec.parameters.copy()
        response: Optional[MusicBotResponse] = None
        ssd = None
        if message.channel.guild:
            ssd = self.server_data[message.channel.guild.id]

        # Check permissions, assign arguments, and process the command call.
        try:
            # check non-voice permission.
            if (
                user_permissions.ignore_non_voice
                and command in user_permissions.ignore_non_voice
            ):
                self.check_ignore_non_voice(message.guild, message.author)

            # Test for command permissions.
            sub_cmd = args[0] if len(args) else ""
            if (
                message.author.id != self.config.owner_id
                and not user_permissions.can_use_command(command, sub_cmd)
            ):
                raise exceptions.PermissionsError(
                    "This command is not allowed for your permissions group:  %(group)s",
                    fmt_args={"group": user_permissions.name},
                )

            # populate the requested command signature args.
            handler_kwargs: Dict[str, Any] = {}
            if params.pop("message", None):
                handler_kwargs["message"] = message

            if params.pop("channel", None):
                handler_kwargs["channel"] = message.channel

            if params.pop("author", None):
                handler_kwargs["author"] = message.author

            if params.pop("guild", None):
                handler_kwargs["guild"] = message.guild

            # this is the player-required arg, it prompts to be summoned if not already in voice.
            # or otherwise denies use if non-guild voice is used.
            if params.pop("player", None):
                # however, it needs a voice channel to connect to.
                if (
                    isinstance(message.author, discord.Member)
                    and message.guild
                    and message.author.voice
                    and message.author.voice.channel
                ):
                    # only commands that add songs may bring the bot to the channel.
                    adds_songs = command in SONG_ADDING_COMMANDS
                    handler_kwargs["player"] = await self.get_player(
                        message.author.voice.channel,
                        create=adds_songs and user_permissions.summonplay,
                    )
                else:
                    # TODO: enable ignore-non-voice commands to work here
                    # by looking for the first available VC if author has none.
                    raise exceptions.CommandError(
                        "This command requires you to be in a Voice channel."
                    )

            # this is the optional-player arg.
            if params.pop("_player", None):
                if message.guild:
                    handler_kwargs["_player"] = self.get_player_in(message.guild)
                else:
                    handler_kwargs["_player"] = None

            if params.pop("permissions", None):
                handler_kwargs["permissions"] = user_permissions

            # this arg only works in guilds.
            if params.pop("user_mentions", None):

                def member_or_user(
                    uid: int,
                ) -> Optional[Union[discord.Member, discord.User]]:
                    if message.guild:
                        m = message.guild.get_member(uid)
                        if m:
                            return m
                    return self.get_user(uid)

                handler_kwargs["user_mentions"] = []
                for um_id in message.raw_mentions:
                    m = member_or_user(um_id)
                    if m is not None:
                        handler_kwargs["user_mentions"].append(m)

            if params.pop("voice_channel", None):
                if message.guild:
                    handler_kwargs["voice_channel"] = (
                        message.guild.me.voice.channel
                        if message.guild.me.voice
                        else None
                    )
                else:
                    handler_kwargs["voice_channel"] = None

            if params.pop("ssd_", None):
                handler_kwargs["ssd_"] = ssd

            if params.pop("leftover_args", None):
                handler_kwargs["leftover_args"] = args

            # special case to auto populate "song_url" with attachment url.
            if params.get("song_url", None) and message.attachments and not args:
                params.pop("song_url")
                handler_kwargs["song_url"] = message.attachments[0].url

            for key, param in list(params.items()):
                # parse (*args) as a list of args
                if param.kind == param.VAR_POSITIONAL:
                    handler_kwargs[key] = args
                    params.pop(key)
                    continue

                # parse (*, args) as args rejoined as a string
                # multiple of these arguments will have the same value
                if param.kind == param.KEYWORD_ONLY and param.default == param.empty:
                    handler_kwargs[key] = " ".join(args)
                    params.pop(key)
                    continue

                # Ignore keyword args with default values when the command had no arguments
                if not args and param.default is not param.empty:
                    params.pop(key)
                    continue

                # Assign given values to positional arguments
                if args:
                    arg_value = args.pop(0)
                    handler_kwargs[key] = arg_value
                    params.pop(key)

            # Invalid usage, return docstring
            if params:
                log.debug(
                    "Invalid command usage, missing values for params: %(params)r",
                    {"params": params},
                )
                response = await self.cmd_help(
                    ssd, message, message.channel.guild, command
                )
                if response:
                    response.reply_to = message
                    await self.safe_send_message(message.channel, response)
                return

            response = await handler(**handler_kwargs)
            if response and isinstance(response, MusicBotResponse):
                # Set a default response title if none is set.
                if not response.title:
                    response.title = _D("**Command:** %(name)s", ssd) % {
                        "name": command
                    }

                # Determine if the response goes to a calling channel or a DM.
                send_kwargs: Dict[str, Any] = {}
                send_to = message.channel
                if response.send_to:
                    send_to = response.send_to
                    response.sent_from = message.channel

                # always reply to the caller, no reason not to.
                response.reply_to = message

                await self.safe_send_message(send_to, response, **send_kwargs)

        except (
            exceptions.CommandError,
            exceptions.HelpfulError,
            exceptions.ExtractionError,
            exceptions.MusicbotException,
        ) as e:
            log.error(
                "Error in %(command)s: %(err_name)s: %(err_text)s",
                {
                    "command": command,
                    "err_name": e.__class__.__name__,
                    "err_text": _L(e.message) % e.fmt_args,
                },
                exc_info=True,
            )
            er = ErrorResponse(
                _D(e.message, ssd) % e.fmt_args,
                codeblock="text",
                title="Error",
                reply_to=message,
            )
            await self.safe_send_message(message.channel, er)

        # raise custom signals for shutdown and restart.
        except exceptions.Signal:
            raise

        # Catch everything else to keep bugs from bringing down the bot...
        except Exception:  # pylint: disable=broad-exception-caught
            log.error(
                "Exception while handling command: %(command)s",
                {"command": command},
                exc_info=True,
            )
            if self.config.debug_mode:
                er = ErrorResponse(
                    traceback.format_exc(),
                    codeblock="text",
                    title=_D("Exception Error", ssd),
                    reply_to=message,
                )
            else:
                er = ErrorResponse(
                    _D("Something went wrong. The bot's log has the details.", ssd),
                    reply_to=message,
                )
            await self.safe_send_message(message.channel, er)

        finally:
            if self.config.delete_invoking:
                self.create_task(
                    self._wait_delete_msg(message, self.config.delete_delay_short)
                )

    async def gen_cmd_help(
        self, cmd_name: str, guild: Optional[discord.Guild], for_md: bool = False
    ) -> str:
        """
        Generates help for the given command from documentation in code.

        :param: cmd_name:  The command to get help for.
        :param: guild:  Guild where the call comes from.
        :param: for_md:  If true, output as "markdown" for Github Pages.
        """
        cmd = getattr(self, f"cmd_{cmd_name}", None)
        if not cmd:
            log.debug("Cannot generate help for missing command:  %s", cmd_name)
            return ""

        if not hasattr(cmd, "help_usage") or not hasattr(cmd, "help_desc"):
            log.critical("Missing help data for command:  %s", cmd_name)

        cmd_usage = getattr(cmd, "help_usage", [])
        cmd_desc = getattr(cmd, "help_desc", "")
        emoji_prefix = False
        ssd = None
        if guild:
            ssd = self.server_data[guild.id]
            prefix_l = ssd.command_prefix
        else:
            prefix_l = self.config.command_prefix
        # Its OK to skip unicode emoji here, they render correctly inside of code boxes.
        emoji_regex = re.compile(r"^(<a?:.+:\d+>|:.+:)$")
        prefix_note = ""
        if emoji_regex.match(prefix_l):
            emoji_prefix = True
            prefix_note = _D(
                "**Example with prefix:**\n%(prefix)s`%(command)s ...`\n",
                ssd,
            ) % {"prefix": prefix_l, "command": cmd_name}

        desc = _D(cmd_desc, ssd) or _D("No description given.\n", ssd)
        if desc[-1] != "\n":
            desc += "\n"
        usage = _D("No usage given.", ssd)
        if cmd_usage and isinstance(cmd_usage, list):
            cases = []
            for case in cmd_usage:
                if "\n" in case:
                    bits = case.split("\n", maxsplit=1)
                    example = bits[0]
                    text = ""
                    if len(bits) > 1 and bits[1]:
                        text = "\n"
                        text += _D(bits[1], ssd)
                    cases.append(f"{example}{text}")
                else:
                    cases.append(case)
            usage = "\n".join(cases)
            if emoji_prefix:
                usage = usage.replace("{prefix}", "")
            else:
                usage = usage.replace("{prefix}", prefix_l)

        if for_md:
            usage = usage.replace(prefix_l, "")
            # usage = usage.replace("\n", "<br>\n")
            desc = desc.replace("\n", "<br>\n")
            return (
                "<strong>Example usage:</strong><br>  \n"
                "{%% highlight text %%}\n"
                "%(usage)s\n"
                "{%% endhighlight %%}\n"
                "<strong>Description:</strong><br>  \n"
                "%(desc)s"
            ) % {"usage": usage, "desc": desc}

        return _D(
            "**Example usage:**\n"
            "```%(usage)s```\n"
            "%(prefix_note)s"
            "**Description:**\n"
            "%(desc)s",
            ssd,
        ) % {"usage": usage, "prefix_note": prefix_note, "desc": desc}

    async def gen_cmd_list(
        self, message: discord.Message, list_all_cmds: bool = False
    ) -> List[str]:
        """
        Return a list of valid command names, without prefix, for the given message author.
        Commands marked with @dev_cmd are never included.

        Param `list_all_cmds` set True will list commands regardless of permission restrictions.
        """
        commands = []
        for att in dir(self):
            # This will always return at least cmd_help, since they needed perms to run this command
            if att.startswith("cmd_") and not hasattr(getattr(self, att), "dev_cmd"):
                user_permissions = self.permissions.for_user(message.author)
                command_name = att.replace("cmd_", "").lower()
                whitelist = user_permissions.command_whitelist
                blacklist = user_permissions.command_blacklist
                if list_all_cmds:
                    commands.append(command_name)

                elif blacklist and command_name in blacklist:
                    pass

                elif whitelist and command_name not in whitelist:
                    pass

                else:
                    commands.append(command_name)
        return commands

    async def on_inactivity_timeout_expired(
        self, voice_channel: VoiceableChannel, nobody_listens: bool = False
    ) -> None:
        """
        A generic event called by DJ-Roomba when configured channel or player
        activity timers reach their end. Tells why the bot leaves, and leaves.
        """
        guild = voice_channel.guild

        if isinstance(voice_channel, (discord.VoiceChannel, discord.StageChannel)):
            ssd = self.server_data[guild.id]
            channel = ssd.last_np_channel
            if channel:
                if nobody_listens:
                    text = _D(
                        "I left **%(channel)s** because nobody is listening.", ssd
                    )
                else:
                    text = _D("I left **%(channel)s** because nothing is playing.", ssd)
                text = text % {"channel": voice_channel.name} + "\n"
                text += _D(
                    "To bring me back, join a voice channel and use `/summon` or `/play`.",
                    ssd,
                )
                await self.safe_send_message(
                    channel, Response(text, delete_after=LEAVE_MESSAGE_DELAY)
                )

            log.info(
                "Leaving voice channel %s in %s due to inactivity.",
                voice_channel.name,
                voice_channel.guild,
            )
            await self.disconnect_voice_client(guild)

    async def on_connect(self) -> None:
        """Event called by discord.py when the Client has connected to the API."""
        if self.init_ok:
            log.info("DJ-Roomba has become connected.")

    async def on_disconnect(self) -> None:
        """Event called by discord.py any time bot is disconnected, or fails to connect."""
        log.info("DJ-Roomba has become disconnected.")

    async def on_socket_event_type(self, event_type: str) -> None:
        """Event called by discord.py on any socket event."""
        log.everything(  # type: ignore[attr-defined]
            "Got a Socket Event:  %s", event_type
        )

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        """
        Event called by discord.py when a VoiceClient changes state in any way.
        https://discordpy.readthedocs.io/en/stable/api.html#discord.on_voice_state_update
        """
        if not self.init_ok:
            if self.config.debug_mode:
                log.warning(
                    "VoiceState updated before on_ready finished"
                )  # TODO: remove after coverage testing
            return  # Ignore stuff before ready

        guild = member.guild
        follow_user = self.server_data[guild.id].follow_user

        if self.config.leave_inactive_channel:
            event = self.server_data[guild.id].get_event("inactive_vc_timer")
            # the channel the bot is in now, if this update is about it.
            channel = next(
                (
                    c
                    for c in (after.channel, before.channel)
                    if c and self.user in c.members
                ),
                None,
            )
            if (
                channel
                and channel.id not in self.config.autojoin_channels
                and is_empty_voice_channel(
                    channel, include_bots=self.config.bot_exception_ids
                )
            ):
                # this does nothing if the timer already runs.
                self.create_task(
                    self.handle_vc_inactivity(guild), name="MB_HandleInactiveVC"
                )
            # an event that is set without a timer would stop the next timer.
            elif channel and event.is_active():
                event.set()

        # Voice state updates for bot itself.
        if member == self.user:
            # check if bot was disconnected from a voice channel
            if not after.channel and before.channel and not self.network_outage:
                if await self._handle_api_disconnect(before):
                    return

            # an idle player gets no timer in an auto-join channel, so start it
            # when the bot leaves that channel. this does nothing if it runs.
            if before.channel and after.channel and before.channel != after.channel:
                player = self.get_player_in(guild)
                if player:
                    self.create_task(
                        self.handle_player_inactivity(player),
                        name="MB_HandleInactivePlayer",
                    )

            # if the bot was moved to a stage channel, request speaker.
            # similarly, make the bot request speaker when suppressed.
            if (
                after.channel != before.channel
                and after.suppress
                and isinstance(after.channel, discord.StageChannel)
            ) or (
                after.channel == before.channel
                and after.suppress
                and before.suppress
                and after.requested_to_speak_at is None
                and isinstance(after.channel, discord.StageChannel)
            ):
                try:
                    log.info(
                        "DJ-Roomba is requesting to speak in channel: %s",
                        after.channel.name,
                    )
                    # this has the same effect as edit(suppress=False)
                    await after.channel.guild.me.request_to_speak()
                except discord.Forbidden:
                    log.exception("DJ-Roomba does not have permission to speak.")
                except (discord.HTTPException, discord.ClientException):
                    log.exception("DJ-Roomba could not request to speak.")

        if before.channel:
            player = self.get_player_in(before.channel.guild)
            if player:
                await self._handle_guild_auto_pause(player)
        if after.channel:
            player = self.get_player_in(after.channel.guild)
            if player:
                await self._handle_guild_auto_pause(player)

        if follow_user and member.id == follow_user.id:
            # follow-user has left the server voice channels.
            if after.channel is None:
                log.debug("No longer following user %s", member)
                self.server_data[member.guild.id].follow_user = None
                auto_join_ch = self._get_auto_join_channel(member.guild)
                if player and auto_join_ch:
                    if player.voice_client.channel != auto_join_ch:
                        # move_to does not support setting deafen flags nor keep
                        # the flags set from initial connection.
                        # await player.voice_client.move_to(auto_join_ch)
                        await member.guild.change_voice_state(
                            channel=auto_join_ch,
                            self_deaf=self.config.self_deafen,
                        )

            # follow-user has moved to a new channel.
            elif before.channel != after.channel and player:
                log.debug(
                    "Following user `%(user)s` to channel:  %(channel)s",
                    {"user": member, "channel": after.channel},
                )
                was_playing = player.is_playing
                if was_playing:
                    player.pause()
                # using move_to does not respect the self-deafen flags from connect
                # nor does it allow us to set them...
                # await player.voice_client.move_to(after.channel)
                await member.guild.change_voice_state(
                    channel=after.channel,
                    self_deaf=self.config.self_deafen,
                )
                if was_playing and player.is_paused:
                    player.resume()

    async def _handle_api_disconnect(self, before: discord.VoiceState) -> bool:
        """
        Method called from on_voice_state_update when DJ-Roomba is disconnected from voice.
        """
        if not before.channel:
            log.debug("VoiceState disconnect before.channel is None.")
            return False

        o_guild = self.get_guild(before.channel.guild.id)
        o_vc: Optional[discord.VoiceClient] = None
        close_code: Optional[int] = None
        state: Optional[Any] = None
        queue = ""
        if o_guild is not None and isinstance(
            o_guild.voice_client, discord.VoiceClient
        ):
            o_vc = o_guild.voice_client
            # borrow this for logging sake.
            close_code = (
                o_vc._connection.ws._close_code  # pylint: disable=protected-access
            )
            state = o_vc._connection.state  # pylint: disable=protected-access

            # discord.py also leaves for a moment when it connects again by itself.
            # It only removes the client if somebody disconnected the bot, but then
            # it ends the song too, so keep the queue as it is now.
            player = self.get_player_in(o_guild)
            if player:
                try:
                    queue = player.serialize(sort_keys=True)
                except Exception:  # pylint: disable=broad-exception-caught
                    log.exception("Failed to save the queue in guild:  %s", o_guild)
            while o_guild.voice_client is o_vc and not o_vc.is_connected():
                await asyncio.sleep(0.1)
            if o_guild.voice_client:
                return False

        # These conditions are met when API terminates a voice client.
        # This could be a user initiated disconnect, but we have no way to tell.
        if (
            o_guild is not None
            and ((o_vc and not o_vc.is_connected()) or o_vc is None)
            and o_guild.id in self.players
        ):
            log.info(
                "Disconnected from voice by Discord API in: %(guild)s/%(channel)s (Code: %(code)s) [S:%(state)s]",
                {
                    "guild": o_guild.name,
                    "channel": before.channel.name,
                    "code": close_code,
                    "state": state.name.upper() if state else None,
                },
            )
            await self.disconnect_voice_client(o_guild, queue)

            # reconnect if the guild is configured to auto-join.
            auto_join_ch = self._get_auto_join_channel(o_guild)
            if auto_join_ch:
                # Look for the last channel we were in, or use the configured one.
                target_channel = self.get_channel(before.channel.id) or auto_join_ch

                if not isinstance(
                    target_channel, (discord.VoiceChannel, discord.StageChannel)
                ):
                    log.error(
                        "Cannot use auto-join channel with type: %(type)s  in guild:  %(guild)s",
                        {"type": type(target_channel), "guild": before.channel.guild},
                    )
                    return True

                if not target_channel:
                    log.error(
                        "Cannot find the auto-joined channel, was it deleted?  Guild:  %s",
                        before.channel.guild,
                    )
                    return True

                log.info(
                    "Reconnecting to auto-joined guild on channel:  %s",
                    target_channel,
                )
                try:
                    r_player = await self.get_player(
                        target_channel, create=True, deserialize=True
                    )

                    self.start_player(r_player)

                except (
                    TypeError,
                    exceptions.MusicbotException,
                    discord.DiscordException,
                ):
                    log.warning(
                        "Cannot auto join channel:  %s",
                        before.channel,
                        exc_info=True,
                    )
            return True

        # TODO: If bot has left a server but still had a client, we should kill it.
        # if o_guild is None and before.channel.guild.id in self.players:

        return False

    async def on_guild_join(self, guild: discord.Guild) -> None:
        """
        Event called by discord.py when the bot joins a new guild.
        https://discordpy.readthedocs.io/en/stable/api.html#discord.on_guild_join
        """
        log.info("Bot has been added to guild: %s", guild.name)

        # Re-sync slash commands for this guild.
        try:
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            log.info("Synced slash commands to guild: %s", guild.name)
        except discord.HTTPException as e:
            log.warning("Failed to sync slash commands to %s: %s", guild.name, e)

        # Leave guilds if the owner is not a member and configured to do so.
        if self.config.leavenonowners:
            # Get the owner so we can notify them of the leave via DM.
            owner = self._get_owner_member()
            if owner:
                if not await self._is_member(guild, owner.id):
                    await guild.leave()
                    log.info(
                        "Left guild '%s' due to bot owner not found.",
                        guild.name,
                    )
                    await self.safe_send_message(
                        owner,
                        Response(
                            _D(
                                "Left `%(guild)s` due to bot owner not being found in it.",
                                None,
                            )
                            % {"guild": guild.name},
                        ),
                    )
                    return

        log.debug("Creating data folder for guild %s", guild.id)
        self.config.data_path.joinpath(str(guild.id)).mkdir(exist_ok=True)

    async def on_guild_remove(self, guild: discord.Guild) -> None:
        """
        Event called by discord.py when the bot is removed from a guild or a guild is deleted.
        https://discordpy.readthedocs.io/en/stable/api.html#discord.on_guild_remove
        """
        log.info("Bot has been removed from guild: %s", guild.name)
        log.debug("Updated guild list:")
        for s in self.guilds:
            log.debug(" - %s", s.name)

        if guild.id in self.players:
            self.players.pop(guild.id).kill()

    async def on_guild_available(self, guild: discord.Guild) -> None:
        """
        Event called by discord.py when a guild becomes available.
        https://discordpy.readthedocs.io/en/stable/api.html#discord.on_guild_available
        """
        if not self.init_ok:
            return  # Ignore pre-ready events

        log.info('Guild "%s" has become available.', guild.name)

        player = self.get_player_in(guild)

        if player:
            player.end_outage()

        # it may not have been available when the bot started or connected again.
        async with self.aiolocks["auto_join"]:
            if not guild.voice_client:
                await self._auto_join_channels(guilds=[guild])

    async def on_guild_unavailable(self, guild: discord.Guild) -> None:
        """
        Event called by discord.py when Discord API says a guild is unavailable.
        https://discordpy.readthedocs.io/en/stable/api.html#discord.on_guild_unavailable
        """
        if not self.init_ok:
            return  # Ignore pre-ready events.

        log.info('Guild "%s" has become unavailable.', guild.name)

        player = self.get_player_in(guild)

        if player:
            player.begin_outage()

    async def on_guild_update(
        self, before: discord.Guild, after: discord.Guild
    ) -> None:
        """
        Event called by discord.py when guild properties are updated.
        https://discordpy.readthedocs.io/en/stable/api.html#discord.on_guild_update
        """
        if log.getEffectiveLevel() <= logging.EVERYTHING:  # type: ignore[attr-defined]
            log.info("Guild update for:  %s", before)
            for name in set(getattr(before, "__slotnames__")):
                a_val = getattr(after, name, None)
                b_val = getattr(before, name, None)
                if b_val != a_val:
                    log.everything(  # type: ignore[attr-defined]
                        "Guild attribute %(attr)s is now: %(new)s  -- Was: %(old)s",
                        {"attr": name, "new": a_val, "old": b_val},
                    )

    async def on_guild_channel_update(
        self, before: GuildMessageableChannels, after: GuildMessageableChannels
    ) -> None:
        """
        Event called by discord.py when a guild channel is updated.
        https://discordpy.readthedocs.io/en/stable/api.html#discord.on_guild_channel_update
        """
        # This allows us to log when certain channel properties are changed.
        # Mostly for information sake at current.
        changes = ""
        if before.name != after.name:
            changes += f" name = {after.name}"
        if isinstance(
            before, (discord.VoiceChannel, discord.StageChannel)
        ) and isinstance(after, (discord.VoiceChannel, discord.StageChannel)):
            # Splitting hairs, but we could pause playback here until voice update later.
            if before.rtc_region != after.rtc_region:
                changes += f" voice-region = {after.rtc_region}"
            if before.bitrate != after.bitrate:
                changes += f" bitrate = {after.bitrate}"

                # only FFmpeg uses the bitrate, and only of the channel we are in.
                player = self.get_player_in(after.guild)
                if (
                    (self.config.use_opus_audio or self.config.use_opus_probe)
                    and player
                    and player.voice_client.channel.id == after.id
                ):
                    player.restart_song()

            if before.user_limit != after.user_limit:
                changes += f" user-limit = {after.user_limit}"
        # The chat delay is not currently respected by MusicBot. Is this a problem?
        if before.slowmode_delay != after.slowmode_delay:
            changes += f" slowmode = {after.slowmode_delay}"

        if changes:
            log.info(
                "Channel update for:  %(channel)s  --  %(changes)s",
                {"channel": before, "changes": changes},
            )
