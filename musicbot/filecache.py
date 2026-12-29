import asyncio
import glob
import json
import logging
import os
import pathlib
import shutil
import time
from typing import TYPE_CHECKING, Dict, List, Optional, Set, Tuple
from weakref import WeakValueDictionary

from . import write_path
from .constants import DATA_FILE_CACHEMAP, DATA_FILE_VOLUMES, DEFAULT_DATA_DIR
from .utils import format_size_from_bytes, write_file

if TYPE_CHECKING:
    from .bot import MusicBot
    from .config import Config
    from .entry import BasePlaylistEntry, URLPlaylistEntry

log = logging.getLogger(__name__)


class AudioFileCache:
    """
    This class provides methods to manage the audio file cache and get info about it.
    """

    def __init__(self, bot: "MusicBot") -> None:
        """
        Manage data related to the audio cache, such as its current size,
        file count, file paths, and synchronization locks.
        """
        self.bot: MusicBot = bot
        self.cache_path: pathlib.Path = bot.config.audio_cache_path
        self.cachemap_file = write_path(DEFAULT_DATA_DIR).joinpath(DATA_FILE_CACHEMAP)

        self.size_bytes: int = 0

        # Stores filenames without extension associated to a playlist URL.
        self.auto_playlist_cachemap: Dict[str, str] = {}
        self.cachemap_file_lock: asyncio.Lock = asyncio.Lock()

        # Locks are removed as soon as nobody uses them.
        self._download_locks: WeakValueDictionary[str, asyncio.Lock] = (
            WeakValueDictionary()
        )

        if self.config.auto_playlist:
            self.load_autoplay_cachemap()

        # Stores file size, loudness and peak of songs by the path of their file.
        self.volumes_file = write_path(DEFAULT_DATA_DIR).joinpath(DATA_FILE_VOLUMES)
        self.volumes: Dict[str, List[float]] = {}
        try:
            self.volumes = json.loads(self.volumes_file.read_text(encoding="utf8"))
        except FileNotFoundError:
            pass
        except (OSError, ValueError):  # not JSON, or not UTF-8.
            log.exception("Failed to load the volumes of songs.")

    @property
    def config(self) -> "Config":
        """The current config. The config command can replace it at any time."""
        return self.bot.config

    def get_download_lock(self, filename: str) -> asyncio.Lock:
        """Returns the lock to hold while `filename` is downloaded."""
        return self._download_locks.setdefault(filename, asyncio.Lock())

    def get_if_cached(self, filename: str, ignore_ext: bool = True) -> str:
        """
        Check for an existing cache file by the given name, and return the matched path.
        The `filename` will be reduced to its basename and joined with the current cache_path.
        If `ignore_ext` is set, the filename will be matched without its last suffix / extension.
        An exact match is preferred, but only the first of many possible matches will be returned.

        :returns: a path string or empty string if not found.
        """
        file_path = pathlib.Path(filename)
        filename = file_path.name
        cache_file_path = self.cache_path / filename

        if ignore_ext:
            if cache_file_path.is_file():
                return str(cache_file_path)

            safe_stem = glob.escape(pathlib.Path(filename).stem)
            for item in self.cache_path.glob(f"{safe_stem}.*"):
                if item.is_file():
                    return str(item)

        elif cache_file_path.is_file():
            return str(cache_file_path)

        return ""

    def get_volume(self, filename: str) -> Optional[Tuple[float, float]]:
        """Returns the saved loudness and peak of a file, unless the file changed."""
        path = os.path.abspath(filename)
        size, loudness, peak = self.volumes.get(path, (None, 0, 0))
        return (loudness, peak) if size == os.path.getsize(path) else None

    def save_volume(self, filename: str, loudness: float, peak: float) -> None:
        """Remember the volume of a file, and forget files that were deleted."""
        path = os.path.abspath(filename)
        self.volumes = {p: v for p, v in self.volumes.items() if os.path.isfile(p)}
        self.volumes[path] = [os.path.getsize(path), loudness, peak]
        try:
            write_file(self.volumes_file, json.dumps(self.volumes))
        except OSError:
            log.exception("Failed to save the volumes of songs.")

    def ensure_cache_dir_exists(self) -> None:
        """Check for and create the cache directory path or raise an error"""
        if not self.cache_dir_exists():
            self.cache_path.mkdir(parents=True)

    def cache_dir_exists(self) -> bool:
        """Wrapper for self.cache.is_dir() for external use."""
        return self.cache_path.is_dir()

    def scan_audio_cache(self) -> Tuple[int, int]:
        """
        Scan the audio cache directory and return a tuple with info.
        Returns (size_in_bytes:int, number_of_files:int)
        """
        files = self.get_files()
        self.size_bytes = sum(os.path.getsize(file) for file in files)
        return (self.size_bytes, len(files))

    def get_files(self) -> List[pathlib.Path]:
        """Returns all files in the cache directory."""
        if not self.cache_dir_exists():
            return []
        return [path for path in self.cache_path.iterdir() if path.is_file()]

    def get_names_in_use(self) -> Optional[Set[str]]:
        """
        Returns the names of all files that a player still needs.
        Servers share the folder, so this looks at all players.
        Returns None if no file may be deleted now. A song that is about to
        start is not in the queue, and it is not the current song yet.
        """
        players = self.bot.players.values()
        entries = [
            e for p in players for e in (p.current_entry, *p.playlist.entries) if e
        ]
        if any(p.is_starting for p in players) or any(
            e.is_downloading for e in entries
        ):
            return None
        return {os.path.basename(e.filename) for e in entries}

    def delete_file(self, path: pathlib.Path) -> bool:
        """
        Wrapper for pathlib unlink(missing_ok=True) while logging exceptions.
        """
        try:
            path.unlink(missing_ok=True)
            return True
        except (OSError, PermissionError, IsADirectoryError):
            log.warning("Failed to delete cache file:  %s", path, exc_info=True)
            return False

    def _delete_cache_dir(self) -> bool:
        """
        Attempts immediate removal of the cache file directory while logging errors.
        """
        try:
            shutil.rmtree(self.cache_path)
            self.size_bytes = 0
            log.debug("Audio cache directory has been removed.")
            return True
        except (OSError, PermissionError, NotADirectoryError):
            new_name = self.cache_path.parent.joinpath(self.cache_path.stem + "__")
            try:
                new_path = self.cache_path.rename(new_name)
            except (OSError, PermissionError, FileExistsError):
                log.debug("Audio cache directory could not be removed or renamed.")
                return False
            try:
                shutil.rmtree(new_path)
                return True
            except (OSError, PermissionError, NotADirectoryError):
                new_path.rename(self.cache_path)
                log.debug("Audio cache directory could not be removed.")
                return False

    def _process_cache_delete(self) -> bool:
        """
        Sorts cache by access or creation time and deletes any that are older than set limits.
        Will retain cached autoplaylist if enabled and files are in the cachemap.
        """
        if self.config.storage_limit_bytes == 0 and self.config.storage_limit_days == 0:
            log.debug("Audio cache has no limits set, nothing to delete.")
            return False

        in_use = self.get_names_in_use()
        if in_use is None:
            log.debug("A song is about to start, so no files are deleted now.")
            return True

        if os.name == "nt":
            # On Windows, creation time (ctime) is the only reliable way to do this.
            # mtime is usually older than download time. atime is changed on multiple files by some part of the player.
            # To make this consistent everywhere, we need to store last-played times for songs on our own.
            cached_files = sorted(
                self.cache_path.iterdir(),
                key=os.path.getctime,
                reverse=True,
            )
        else:
            cached_files = sorted(
                self.cache_path.iterdir(),
                key=os.path.getatime,
                reverse=True,
            )

        max_age = time.time() - (86400 * self.config.storage_limit_days)
        cached_size = 0
        removed_count = 0
        removed_size = 0
        retained_count = 0
        retained_size = 0
        # Accumulate file sizes until a set limit is reached and purge remaining files.
        for cache_file in cached_files:
            file_size = os.path.getsize(cache_file)

            if cache_file.name in in_use:
                cached_size += file_size
                continue

            # Do not purge files from autoplaylist if retention is enabled.
            if self._check_autoplay_cachemap(cache_file):
                retained_count += 1
                retained_size += file_size
                cached_size += file_size
                continue

            # get file access/creation time.
            if os.name == "nt":
                file_time = os.path.getctime(cache_file)
            else:
                file_time = os.path.getatime(cache_file)

            # enforce size limit before time limit.
            if (
                self.config.storage_limit_bytes
                and self.config.storage_limit_bytes < cached_size
            ):
                self.delete_file(cache_file)
                removed_count += 1
                removed_size += file_size
                continue

            if self.config.storage_limit_days:
                if file_time < max_age:
                    self.delete_file(cache_file)
                    removed_count += 1
                    removed_size += file_size
                    continue

            cached_size += file_size

        if removed_count:
            log.debug(
                "Audio cache deleted %(number)s file(s), total of %(size)s removed.",
                {
                    "number": removed_count,
                    "size": format_size_from_bytes(removed_size),
                },
            )
        if retained_count:
            log.debug(
                "Audio cached retained %(number)s file(s) from autoplaylist, total of %(size)s retained.",
                {
                    "number": retained_count,
                    "size": format_size_from_bytes(retained_size),
                },
            )
        self.size_bytes = cached_size
        log.debug(
            "Audio cache is now %(size)s over %(number)s file(s).",
            {
                "size": format_size_from_bytes(self.size_bytes),
                "number": len(cached_files) - removed_count,
            },
        )
        return True

    def delete_old_audiocache(self, remove_dir: bool = False) -> bool:
        """
        Handle deletion of cache data according to settings and return bool status.
        Will return False if no cache directory exists, and error prevented deletion.
        Parameter `remove_dir` is intended only to be used in bot-startup.
        """

        if not os.path.isdir(self.cache_path):
            log.debug("Audio cache directory is missing, nothing to delete.")
            return False

        if self.config.save_videos:
            return self._process_cache_delete()

        if remove_dir:
            return self._delete_cache_dir()

        return True

    def handle_new_cache_entry(self, entry: "URLPlaylistEntry") -> None:
        """
        Test given entry for cachemap inclusion and run cache limit checks.
        """
        if entry.url in self.bot.playlist_mgr.loaded_tracks:
            self.add_autoplay_cachemap_entry(entry)

        if self.config.save_videos:
            self.size_bytes += entry.downloaded_bytes
            limit = self.config.storage_limit_bytes
            # old files must go even if the cache is not full.
            if self.config.storage_limit_days or (limit and self.size_bytes > limit):
                log.debug(
                    "Cache level requires cleanup. %s",
                    format_size_from_bytes(self.size_bytes),
                )
                self.delete_old_audiocache()

    def load_autoplay_cachemap(self) -> None:
        """
        Load cachemap json file if it exists and settings are enabled.
        Cachemap file path is generated in Config using the auto playlist file name.
        The cache map is a dict with filename keys for playlist url values.
        Filenames are stored without their extension due to ytdl potentially getting a different format.
        """
        if (
            not self.config.storage_retain_autoplay
            or not self.config.auto_playlist
            or not self.config.save_videos
        ):
            self.auto_playlist_cachemap = {}
            return

        if not self.cachemap_file.is_file():
            log.debug("Auto playlist has no cache map, moving on.")
            self.auto_playlist_cachemap = {}
            return

        with open(self.cachemap_file, "r", encoding="utf8") as fh:
            try:
                self.auto_playlist_cachemap = json.load(fh)
                log.info(
                    "Loaded auto playlist cache map with %s entries.",
                    len(self.auto_playlist_cachemap),
                )
            except ValueError:  # not JSON, or not UTF-8.
                log.exception("Failed to load auto playlist cache map.")
                self.auto_playlist_cachemap = {}

    async def save_autoplay_cachemap(self) -> None:
        """
        Uses asyncio.Lock to save cachemap as a json file, if settings are enabled.
        """
        if (
            not self.config.storage_retain_autoplay
            or not self.config.auto_playlist
            or not self.config.save_videos
        ):
            return

        async with self.cachemap_file_lock:
            try:
                write_file(self.cachemap_file, json.dumps(self.auto_playlist_cachemap))
                log.debug(
                    "Saved auto playlist cache map with %s entries.",
                    len(self.auto_playlist_cachemap),
                )
            except (TypeError, ValueError, RecursionError):
                log.exception("Failed to save auto playlist cache map.")

    def add_autoplay_cachemap_entry(self, entry: "BasePlaylistEntry") -> None:
        """
        Store an entry in autoplaylist cachemap, and update the cachemap file if needed.
        """
        if (
            not self.config.storage_retain_autoplay
            or not self.config.auto_playlist
            or not self.config.save_videos
        ):
            return

        change_made = False
        filename = pathlib.Path(entry.filename).stem
        if filename in self.auto_playlist_cachemap:
            if self.auto_playlist_cachemap[filename] != entry.url:
                log.warning(
                    "Auto playlist cache map conflict on Key: %(file)s  Old: %(old)s  New: %(new)s",
                    {
                        "file": filename,
                        "old": self.auto_playlist_cachemap[filename],
                        "new": entry.url,
                    },
                )
                self.auto_playlist_cachemap[filename] = entry.url
                change_made = True
        else:
            self.auto_playlist_cachemap[filename] = entry.url
            change_made = True

        if change_made:
            self.bot.create_task(
                self.save_autoplay_cachemap(), name="MB_SaveAutoPlayCachemap"
            )

    def remove_autoplay_cachemap_entries(self, urls: Set[str]) -> None:
        """
        Remove all entries having any of the given URLs from cachemap and update cachemap if needed.
        """
        if (
            not self.config.storage_retain_autoplay
            or not self.config.auto_playlist
            or not self.config.save_videos
        ):
            return

        to_remove = set()
        for map_key, map_url in self.auto_playlist_cachemap.items():
            if map_url in urls:
                to_remove.add(map_key)

        for key in to_remove:
            del self.auto_playlist_cachemap[key]

        if to_remove:
            self.bot.create_task(
                self.save_autoplay_cachemap(), name="MB_SaveAutoPlayCachemap"
            )

    def _check_autoplay_cachemap(self, filename: pathlib.Path) -> bool:
        """
        Test if filename is a valid autoplaylist file still.
        Returns True if map entry URL is still in autoplaylist.
        If settings are disabled for cache retention this will also return false.
        """
        if (
            not self.config.storage_retain_autoplay
            or not self.config.auto_playlist
            or not self.config.save_videos
        ):
            return False

        if filename.stem in self.auto_playlist_cachemap:
            cached_url = self.auto_playlist_cachemap[filename.stem]
            if cached_url in self.bot.playlist_mgr.loaded_tracks:
                return True

        return False
