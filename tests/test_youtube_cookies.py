"""Tests of the tool that makes a cookies.txt file, with a fake Firefox."""

import contextlib
import io
import pathlib
import sqlite3
import stat
import sys
import tempfile
import time
import unittest
from typing import List, Tuple
from unittest.mock import patch

from yt_dlp.cookies import YoutubeDLCookieJar

import youtube_cookies

EXPIRY = int(time.time()) + 1000
FAKE_FIREFOX = """
import pathlib, sqlite3, sys, time
profile = pathlib.Path(sys.argv[sys.argv.index("-profile") + 1])
db = sqlite3.connect(profile / "cookies.sqlite")
db.execute("CREATE TABLE moz_cookies (host, path, isSecure, expiry, name, value,"
           " isHttpOnly, originAttributes)")
rows = [(".youtube.com", "PREF"), (".google.com", "SID"), ("notyoutube.com", "X")]
if SIGNS_IN:
    rows.append((".youtube.com", "LOGIN_INFO"))
for host, name in rows:
    db.execute("INSERT INTO moz_cookies VALUES (?, '/', 1, EXPIRES, ?, 'a=b', 1, '')",
               (host, name))
db.commit()
db.close()
if SIGNS_IN:
    time.sleep(60)  # the user leaves it open.
"""


class YoutubeCookiesTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(folder.cleanup)
        self.home = pathlib.Path(folder.name)
        self.file = self.home / "new" / "cookies.txt"

    def run_tool(self, signs_in: bool, expires: int = EXPIRY) -> Tuple[int, str]:
        script = self.home / "firefox.py"
        code = FAKE_FIREFOX.replace("SIGNS_IN", str(signs_in))
        script.write_text(code.replace("EXPIRES", str(expires)), encoding="utf8")
        real_popen, real_sleep = youtube_cookies.subprocess.Popen, time.sleep

        def popen(command: List[str], **kwargs: int) -> object:
            if "-profile" not in command:
                return real_popen(command, **kwargs)
            return real_popen([sys.executable, str(script), *command[1:]], **kwargs)

        output = io.StringIO()
        with (
            patch("youtube_cookies.find_firefox", return_value="/a/b/c/firefox"),
            patch("youtube_cookies.subprocess.Popen", popen),
            patch("youtube_cookies.time.sleep", lambda _: real_sleep(0.05)),
            patch("pathlib.Path.home", return_value=self.home),
            patch("sys.argv", ["youtube_cookies.py", str(self.file)]),
            contextlib.redirect_stdout(output),
        ):
            result = youtube_cookies.main()
        self.assertEqual(list(self.home.glob("youtube-cookies-*")), [])
        return result, output.getvalue()

    def test_saves_only_youtube_cookies(self) -> None:
        # newer versions of Firefox save milliseconds.
        for expires in (EXPIRY, EXPIRY * 1000):
            result, output = self.run_tool(signs_in=True, expires=expires)
            self.assertEqual(result, 0)
            self.assertIn("setcookies", output)
            jar = YoutubeDLCookieJar(str(self.file))
            jar.load()
            self.assertEqual(
                sorted((c.domain, c.name, c.value, c.expires) for c in jar),
                [
                    (".youtube.com", "LOGIN_INFO", "a=b", EXPIRY),
                    (".youtube.com", "PREF", "a=b", EXPIRY),
                ],
            )
        if sys.platform != "win32":
            self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)

    def test_nothing_is_saved_without_a_sign_in(self) -> None:
        self.file.parent.mkdir()
        self.file.write_text("old", encoding="utf8")
        result, output = self.run_tool(signs_in=False)
        self.assertEqual(result, 1)
        self.assertIn("Nothing was saved", output)
        self.assertEqual(self.file.read_text(encoding="utf8"), "old")

    def test_macos_opens_firefox(self) -> None:
        """A Firefox that is started by a terminal can't use its own data."""
        app = "/Applications/Firefox.app"
        with patch("sys.platform", "darwin"):
            command = youtube_cookies.get_command(
                f"{app}/Contents/MacOS/firefox", self.home
            )
        self.assertEqual(
            command[:6], ["/usr/bin/open", "-n", "-W", "-a", app, "--args"]
        )
        self.assertEqual(command[-2:], [str(self.home), youtube_cookies.SIGN_IN_URL])

    def test_unfinished_database(self) -> None:
        self.assertEqual(youtube_cookies.read_cookies(self.home), [])
        sqlite3.connect(self.home / "cookies.sqlite").close()
        self.assertEqual(youtube_cookies.read_cookies(self.home), [])

    def test_missing_firefox(self) -> None:
        output = io.StringIO()
        with (
            patch("youtube_cookies.find_firefox", return_value=None),
            patch("sys.argv", ["youtube_cookies.py"]),
            contextlib.redirect_stdout(output),
        ):
            self.assertEqual(youtube_cookies.main(), 1)
        self.assertIn("Firefox is not installed", output.getvalue())


if __name__ == "__main__":
    unittest.main()
