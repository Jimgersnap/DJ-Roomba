import datetime
import glob
import logging
import os
import pathlib
import queue
import re
import sys
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
from typing import TYPE_CHECKING, Any, Optional

from . import write_path

# protected imports to keep run.py from breaking on missing packages.
try:
    import colorlog

    COLORLOG_LOADED = True
except ImportError:
    COLORLOG_LOADED = False

from .constants import (
    DEFAULT_DISCORD_LOG_FILE,
    DEFAULT_LOGS_KEPT,
    DEFAULT_LOGS_ROTATE_FORMAT,
    DEFAULT_MUSICBOT_LOG_FILE,
)
from .i18n import _X, I18n

# make mypy aware of the type for the dynamic base class.
if TYPE_CHECKING:
    BaseLoggerClass = logging.Logger
else:
    BaseLoggerClass = logging.getLoggerClass()

# Log levels supported by our logger.
CRITICAL = 50
ERROR = 40
WARNING = 30
INFO = 20
DEBUG = 10
# Custom Levels
VOICEDEBUG = 6
FFMPEG = 5
NOISY = 4
EVERYTHING = 1
# End Custom Levels
NOTSET = 0

# A log file of a normal day has less than 50 KB.
MAX_LOG_SIZE: int = 10_000_000  # bytes

log_i18n = I18n(auto_install=False).get_log_translations()
_log_thread: Optional[QueueListener] = None


class DisconnectReason(logging.Filter):
    """
    Remembers why the connection to Discord was lost. discord.py tells this only
    in its log, and most of it at debug level. This keeps those debug lines out of
    the log, unless the log level of discord.py shows them.
    """

    REASONS = {
        "Received RECONNECT opcode": _X("Discord asked for a new connection."),
        "Timed out receiving packet": _X("Discord stopped answering."),
        "has stopped responding": _X("Discord stopped answering."),
        "session has been invalidated": _X("Discord ended the session."),
    }

    def __init__(self) -> None:
        super().__init__()
        self._reason = ""

    def filter(self, record: logging.LogRecord) -> bool:
        message = str(record.msg)
        for text, reason in self.REASONS.items():
            if text in message:
                self._reason = log_i18n.gettext(reason)
        if message.startswith("Websocket closed with") and record.args:
            code = tuple(record.args)[0]
            # discord.py itself closes with 4000, after it logged the reason.
            if code != 4000 or not self._reason:
                self._reason = log_i18n.gettext(
                    _X("The connection was closed with code %(code)s.")
                ) % {"code": code}
        return record.levelno >= logging.getLogger("discord").level

    def take(self) -> str:
        """Return the reason of the last disconnect, and forget it."""
        reason = self._reason or log_i18n.gettext(
            _X("Not known. The file discord.log may say more.")
        )
        self._reason = ""
        return reason


disconnect_reason = DisconnectReason()


class MusicBotLogger(BaseLoggerClass):
    def __init__(self, name: str, level: int = NOTSET) -> None:
        self.i18n = log_i18n
        super().__init__(name, level)

    # TODO: at some point we'll need to handle plurals.
    # maybe add special kwargs "plural" and "n" to select that.
    def _log(  # type: ignore[override]
        self, level: int, msg: Any, args: Any, *, stacklevel: int = 1, **kwargs: Any
    ) -> None:
        """
        Translate the message first. All methods use this if their level is on.
        Exception text may not be translated.
        """
        # Other packages may log any object. An empty text is the key for the
        # header of a translation file.
        if msg and isinstance(msg, str):
            msg = self.i18n.gettext(msg)
        # without this, each line would seem to come from this file.
        super()._log(level, msg, args, stacklevel=stacklevel + 1, **kwargs)

    # Custom log levels defined here.
    def voicedebug(self, msg: str, *args: Any, **kwargs: Any) -> None:
        """Log voicedebug level message, with translation first."""
        if self.isEnabledFor(VOICEDEBUG):
            self._log(VOICEDEBUG, msg, args, stacklevel=2, **kwargs)

    def ffmpeg(self, msg: str, *args: Any, **kwargs: Any) -> None:
        """Log ffmpeg level message, with translation first."""
        if self.isEnabledFor(FFMPEG):
            self._log(FFMPEG, msg, args, stacklevel=2, **kwargs)

    def noise(self, msg: str, *args: Any, **kwargs: Any) -> None:
        """Log noisy level message, with translation first."""
        if self.isEnabledFor(NOISY):
            self._log(NOISY, msg, args, stacklevel=2, **kwargs)

    def everything(self, msg: str, *args: Any, **kwargs: Any) -> None:
        """Log an everything level message, with translation first."""
        if self.isEnabledFor(EVERYTHING):
            self._log(EVERYTHING, msg, args, stacklevel=2, **kwargs)


def open_log_file(path: pathlib.Path) -> RotatingFileHandler:
    """
    Make a handler for the log file at `path`.
    After a normal end the file was renamed. If it is still there, the bot has
    crashed, so the new lines go below the old ones and the reason is not lost.
    The size limit keeps a long run or the debug levels from filling the disk.
    """
    return RotatingFileHandler(
        path, maxBytes=MAX_LOG_SIZE, backupCount=1, encoding="utf-8", delay=True
    )


def is_not_from_discord(record: logging.LogRecord) -> bool:
    """A filter for handlers, because discord.py has its own log file."""
    return record.name.partition(".")[0] != "discord"


def setup_loggers() -> None:
    """
    Set up the log files and the console.

    All handlers belong to the root logger, so errors from asyncio and other
    packages are logged too, and not only shown on the console.
    """
    if getattr(logging, "_mb_logs_open", False):
        logging.getLogger("musicbot").debug("Skipping logger setup, already set up")
        return

    # Do some pre-flight checking...
    log_file = write_path(DEFAULT_MUSICBOT_LOG_FILE)
    if not log_file.parent.is_dir():
        try:
            log_file.parent.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            raise RuntimeError(
                f"Cannot create log file directory due to an error:\n{str(e)}"
            ) from e

    if not log_file.is_file():
        try:
            log_file.touch(exist_ok=True)
        except Exception as e:
            raise RuntimeError(
                f"Cannot create log file due to an error:\n{str(e)}"
            ) from e

    # logging checks done, we should be able to take off.
    install_logger()

    logger = logging.getLogger("musicbot")
    # initially set logging to everything, it will be changed when config is loaded.
    logger.setLevel(logging.EVERYTHING)  # type: ignore[attr-defined]

    # Setup logging to file for musicbot.
    try:
        fhandler = open_log_file(log_file)
    except Exception as e:
        raise RuntimeError(
            f"Could not create or use the log file due to an error:\n{str(e)}"
        ) from e

    fhandler.setFormatter(
        logging.Formatter(
            "[{asctime}] {levelname} - {name} | "
            "In {filename}::{threadName}({thread}), line {lineno} in {funcName}: {message}",
            style="{",
        )
    )
    fhandler.addFilter(is_not_from_discord)
    root = logging.getLogger()
    root.addHandler(fhandler)

    # Setup logging to console for musicbot, handle missing colorlog gracefully.
    shandler = logging.StreamHandler(stream=sys.stdout)
    if COLORLOG_LOADED:
        sformatter = colorlog.LevelFormatter(
            fmt={
                # Organized by level number in descending order.
                "CRITICAL": "{log_color}[{levelname}:{module}] {message}",
                "ERROR": "{log_color}[{levelname}:{module}] {message}",
                "WARNING": "{log_color}{levelname}: {message}",
                "INFO": "{log_color}{message}",
                "DEBUG": "{log_color}[{levelname}:{module}] {message}",
                "VOICEDEBUG": "{log_color}[{levelname}:{module}][{relativeCreated:.9f}] {message}",
                "FFMPEG": "{log_color}[{levelname}:{module}][{relativeCreated:.9f}] {message}",
                "NOISY": "{log_color}[{levelname}:{module}] {message}",
                "EVERYTHING": "{log_color}[{levelname}:{module}] {message}",
            },
            log_colors={
                "CRITICAL": "bold_red",
                "ERROR": "red",
                "WARNING": "yellow",
                "INFO": "white",
                "DEBUG": "cyan",
                "VOICEDEBUG": "purple",
                "FFMPEG": "bold_purple",
                "NOISY": "bold_white",
                "EVERYTHING": "bold_cyan",
            },
            style="{",
            datefmt="",
        )

    # colorlog import must have failed.
    else:
        sformatter = logging.Formatter(  # type: ignore[assignment]
            "[{name}] {levelname}: {message}",
            style="{",
        )

    shandler.setFormatter(sformatter)  # type: ignore[arg-type]
    shandler.addFilter(is_not_from_discord)
    root.addHandler(shandler)

    # Setup logging for discord module.
    dlogger = logging.getLogger("discord")
    dhandler = open_log_file(write_path(DEFAULT_DISCORD_LOG_FILE))
    dhandler.setFormatter(
        logging.Formatter("[{asctime}] {levelname} - {name}: {message}", style="{")
    )
    dhandler.addFilter(logging.Filter("discord"))
    root.addHandler(dhandler)
    # initially set discord logging to debug, it will be changed when config is loaded.
    dlogger.setLevel(logging.DEBUG)
    glogger = logging.getLogger("discord.gateway")
    glogger.setLevel(logging.DEBUG)
    glogger.addFilter(disconnect_reason)

    # Python warnings, such as a coroutine that was never awaited.
    logging.captureWarnings(True)

    # Set a flag to indicate our logs are open.
    setattr(logging, "_mb_logs_open", True)


def muffle_discord_console_log() -> None:
    """
    Changes discord console logger output to periods only.
    Kind of like a progress indicator.
    """
    dlog = logging.getLogger("discord")
    dlh = logging.StreamHandler(stream=sys.stdout)
    dlh.terminator = ""
    try:
        dlh.setFormatter(logging.Formatter("."))
    except ValueError:
        dlh.setFormatter(logging.Formatter(".", validate=False))
    dlog.addHandler(dlh)


def mute_discord_console_log() -> None:
    """
    Removes the discord console logger output handler added by muffle_discord_console_log()
    """
    dlogger = logging.getLogger("discord")
    for h in dlogger.handlers:
        if getattr(h, "terminator", None) == "":
            dlogger.removeHandler(h)
    # for console output carriage return post muffled log string.
    print()


def set_logging_level(level: int, override: bool = False) -> None:
    """
    Sets the logging level for musicbot and discord.py loggers.
    If `override` is set True, the log level will be set and future calls
    to this function must also use `override` to set a new level.
    This allows log-level to be set by CLI arguments, overriding the
    setting used in configuration file.
    """
    log = logging.getLogger("musicbot.logs")
    if hasattr(logging, "mb_level_override") and not override:
        log.debug(
            "Log level was previously set via override to: %s",
            getattr(logging, "mb_level_override"),
        )
        return

    if override:
        setattr(logging, "mb_level_override", logging.getLevelName(level))

    set_lvl_name = logging.getLevelName(level)
    log.info("Changing log level to:  %s", set_lvl_name)

    logger = logging.getLogger("musicbot")
    logger.setLevel(level)

    dlogger = logging.getLogger("discord")
    if level <= logging.DEBUG:
        dlogger.setLevel(logging.DEBUG)
    else:
        dlogger.setLevel(level)


def set_logging_max_kept_logs(number: int, override: bool = False) -> None:
    """
    Inform the logger how many logs it should keep.
    With `override`, later calls without it change nothing. The command line uses
    this, because the config file is loaded after it.
    """
    if override or not hasattr(logging, "mb_max_logs_override"):
        setattr(logging, "mb_max_logs_kept", number)
    if override:
        setattr(logging, "mb_max_logs_override", True)


def set_logging_rotate_date_format(sftime: str, override: bool = False) -> None:
    """
    Inform the logger how it should format rotated file date strings.
    The `override` works as in set_logging_max_kept_logs().
    """
    if override or not hasattr(logging, "mb_rot_date_override"):
        setattr(logging, "mb_rot_date_fmt", sftime)
    if override:
        setattr(logging, "mb_rot_date_override", True)


def start_log_thread() -> None:
    """
    Let a thread write the logs. A slow disk, or a console that is paused because
    someone selects text in it, would stop the whole bot otherwise.
    Before and after that, the lines must keep their order with print().
    """
    global _log_thread  # pylint: disable=global-statement
    if _log_thread:
        return
    root = logging.getLogger()
    lines: "queue.SimpleQueue[Any]" = queue.SimpleQueue()
    _log_thread = QueueListener(lines, *root.handlers)
    root.handlers = [QueueHandler(lines)]
    _log_thread.start()


def stop_log_thread() -> None:
    """Write all waiting lines, then log without the thread again."""
    global _log_thread  # pylint: disable=global-statement
    if not _log_thread:
        return
    logging.getLogger().handlers = list(_log_thread.handlers)
    _log_thread.stop()
    _log_thread = None


def shutdown_loggers() -> None:
    """Removes all log handlers"""
    if not getattr(logging, "_mb_logs_open", False):
        return
    stop_log_thread()

    # This is the last log line of the logger session.
    log = logging.getLogger("musicbot.logs")
    log.info("DJ-Roomba loggers have been called to shut down.")

    setattr(logging, "_mb_logs_open", False)

    for logger in (logging.getLogger(), logging.getLogger("discord")):
        for handler in logger.handlers:
            handler.flush()
            handler.close()
        logger.handlers.clear()


def rotate_log_files(max_kept: int = -1, date_fmt: str = "") -> None:
    """
    Handles moving and pruning log files.
    By default the primary log file is always kept, and never rotated.
    If `max_kept` is set to 0, no rotation is done.
    If `max_kept` is set 1 or greater, up to this number of logs will be kept.
    This should only be used before setup_loggers() or after shutdown_loggers()

    Note: this implementation uses file glob to select then sort files based
    on their modification time.
    The glob uses the following pattern: `{stem}*.{suffix}`
    Where `stem` and `suffix` are take from the configured log file name.

    :param: max_kept:  number of old logs to keep.
    :param: date_fmt:  format compatible with datetime.strftime() for rotated filename.
    """
    if hasattr(logging, "_mb_logs_rotated"):
        print("Logs already rotated.")
        return

    # Use the input arguments or fall back to settings or defaults.
    if max_kept <= -1:
        max_kept = getattr(logging, "mb_max_logs_kept", DEFAULT_LOGS_KEPT)
        if max_kept <= -1:
            max_kept = DEFAULT_LOGS_KEPT

    if date_fmt == "":
        date_fmt = getattr(logging, "mb_rot_date_fmt", DEFAULT_LOGS_ROTATE_FORMAT)
        if date_fmt == "":
            date_fmt = DEFAULT_LOGS_ROTATE_FORMAT

    # Rotation can be disabled by setting 0.
    if not max_kept:
        print("No logs rotated.")
        return

    # Format a date that will be used for files rotated now.
    before = datetime.datetime.now().strftime(date_fmt)
    before = re.sub(r'[<>:"/\\|?*]', "-", before)  # not allowed in file names.

    # Rotate musicbot logs
    logfile = write_path(DEFAULT_MUSICBOT_LOG_FILE)
    logpath = logfile.parent
    if logfile.is_file():
        new_name = logpath.joinpath(f"{logfile.stem}{before}{logfile.suffix}")
        # Cannot use logging here, but some notice to console is OK.
        print(
            log_i18n.gettext("Moving the log file from this run to:  %(logpath)s")
            % {"logpath": new_name}
        )
        logfile.replace(new_name)

    # Clean up old, out-of-limits, musicbot log files
    logstem = glob.escape(logfile.stem)
    logglob = sorted(
        logpath.glob(f"{logstem}*.log"),
        key=os.path.getmtime,
        reverse=True,
    )
    if len(logglob) > max_kept:
        for path in logglob[max_kept:]:
            if path.is_file():
                path.unlink()

    # Rotate discord.py logs
    dlogfile = write_path(DEFAULT_DISCORD_LOG_FILE)
    dlogpath = dlogfile.parent
    if dlogfile.is_file():
        new_name = dlogfile.parent.joinpath(f"{dlogfile.stem}{before}{dlogfile.suffix}")
        dlogfile.replace(new_name)

    # Clean up old, out-of-limits, discord log files
    logstem = glob.escape(dlogfile.stem)
    logglob = sorted(
        dlogpath.glob(f"{logstem}*.log"), key=os.path.getmtime, reverse=True
    )
    if len(logglob) > max_kept:
        for path in logglob[max_kept:]:
            if path.is_file():
                path.unlink()

    setattr(logging, "_mb_logs_rotated", True)


def install_logger() -> None:
    """Install the MusicBotLogger class for logging with translations."""
    base = logging.getLoggerClass()
    if not isinstance(base, MusicBotLogger):
        levels = {
            "VOICEDEBUG": VOICEDEBUG,
            "FFMPEG": FFMPEG,
            "NOISY": NOISY,
            "EVERYTHING": EVERYTHING,
        }
        for name, lvl in levels.items():
            setattr(logging, name, lvl)
            logging.addLevelName(lvl, name)
        logging.setLoggerClass(MusicBotLogger)
