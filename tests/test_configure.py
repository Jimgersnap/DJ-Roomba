"""Starts the real configure tool in a terminal and presses its keys."""

import contextlib
import io
import json
import os
import pathlib
import runpy
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

try:
    import pty
except ImportError:  # Windows
    pty = None  # type: ignore[assignment]

ROOT = pathlib.Path(__file__).resolve().parent.parent
ENTER, ESCAPE, RIGHT, UP, DOWN = "\n", "\x1b", "\x1bOC", "\x1bOA", "\x1bOB"
F2, F5, F7, F8 = "\x1bOQ", "\x1b[15~", "\x1b[18~", "\x1b[19~"
PERMISSIONS, ALIASES, SERVERS = ([RIGHT] * n + [ENTER] for n in (1, 2, 3))


class WindowsTest(unittest.TestCase):
    def test_missing_curses_is_explained(self) -> None:
        failed = subprocess.CalledProcessError(1, "pip")
        shown = io.StringIO()
        with patch("sys.platform", "win32"), patch.dict("sys.modules", curses=None):
            with patch("subprocess.check_call", side_effect=failed):
                with contextlib.redirect_stdout(shown), self.assertRaises(SystemExit):
                    runpy.run_path(str(ROOT / "configure.py"))
        self.assertIn("config\\options.ini", shown.getvalue())


@unittest.skipUnless(pty, "needs a unix terminal")
class ConfigureTest(unittest.TestCase):
    size = {"LINES": "40", "COLUMNS": "150"}

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(folder.cleanup)
        self.root = pathlib.Path(folder.name)
        self.config = self.root / "config"
        self.config.mkdir()
        for name in ("options.ini", "permissions.ini", "aliases.json"):
            shutil.copy(ROOT / "config" / f"example_{name}", self.config / name)

    def press(self, *keys: str) -> str:
        """Press the keys, leave the tool, and return everything it has shown."""
        main, terminal = pty.openpty()
        env = {**os.environ, "TERM": "xterm", **self.size}
        with subprocess.Popen(
            [sys.executable, ROOT / "configure.py", "--write-dir", self.root],
            cwd=self.root,  # some default paths start here.
            env=env,
            stdin=terminal,
            stdout=terminal,
            stderr=terminal,
            start_new_session=True,
        ) as tool:
            os.close(terminal)
            shown = ""
            waiting = list(keys)
            is_ready = False
            end = time.monotonic() + 30
            while time.monotonic() < end:
                try:
                    while select.select([main], [], [], 0.15)[0]:
                        data = os.read(main, 65536)
                        if not data:
                            raise EOFError
                        shown += data.decode("utf8", "replace")
                except (EOFError, OSError):  # the tool is gone.
                    break
                is_ready = is_ready or "Select configuration" in shown
                if is_ready and tool.poll() is None:
                    os.write(main, (waiting.pop(0) if waiting else ESCAPE).encode())
                elif is_ready:
                    break
            else:
                tool.kill()
            os.close(main)
        self.assertEqual((tool.returncode, waiting), (0, []), shown[-2000:])
        return shown

    def test_broken_aliases_file(self) -> None:
        file = self.config / "aliases.json"
        file.write_text("{broken", encoding="utf8")
        self.assertIn("could not be read", self.press(*ALIASES, F2))
        self.assertEqual(file.read_text(encoding="utf8"), "{broken")

    def test_new_alias_needs_a_name(self) -> None:
        file = self.config / "aliases.json"
        file.write_text('{"play": ["aa"]}', encoding="utf8")
        for steps in ([DOWN], [DOWN, DOWN]):
            shown = self.press(*ALIASES, ENTER, *steps, ENTER, F2)
            self.assertIn("Enter the name first", shown)
            self.assertNotIn("[New]", file.read_text(encoding="utf8"))
        # a name without a command is not used for the next alias.
        self.press(
            *(*ALIASES, ENTER, ENTER, "zz", ENTER, ENTER, ESCAPE),
            *(DOWN, ENTER, DOWN, ENTER, "skip", ENTER, F2),
        )
        new = json.loads(file.read_text(encoding="utf8"))
        self.assertEqual(new["skip"], ["aa"])
        self.assertNotIn("zz", json.dumps(new))

    def test_add_permission_group(self) -> None:
        file = self.config / "permissions.ini"
        old = file.read_text(encoding="utf8")
        for name in ("", "DEFAULT", "DJ"):
            keys = [name] if name else []
            self.assertIn("cannot be used", self.press(*PERMISSIONS, F8, *keys, ENTER))
            self.assertEqual(file.read_text(encoding="utf8"), old)
        self.press(*PERMISSIONS, F8, "Friends", ENTER)
        self.assertIn("[Friends]", file.read_text(encoding="utf8"))
        # a removed group is only gone after saving.
        self.press(*PERMISSIONS, *[DOWN] * 5, F7)
        self.assertIn("[Friends]", file.read_text(encoding="utf8"))
        self.press(*PERMISSIONS, *[DOWN] * 5, F7, F2)
        self.assertEqual(file.read_text(encoding="utf8").strip(), old.strip())

    def test_server_options(self) -> None:
        file = self.root / "data" / "123" / "options.json"
        file.parent.mkdir(parents=True)
        change_prefix = (ENTER, ENTER, "?", ENTER, F2)
        for text in ('{"language": "xx",}', '["xx"]'):
            file.write_text(text, encoding="utf8")
            self.assertIn("Repair this file", self.press(*SERVERS, *change_prefix))
            self.assertEqual(file.read_text(encoding="utf8"), text)
        file.write_text('{"command_prefix": null}', encoding="utf8")
        self.press(*SERVERS, *change_prefix)
        self.assertEqual(file.read_text(encoding="utf8"), '{"command_prefix": "?"}')

    def test_server_without_a_name(self) -> None:
        self.root.joinpath("data").mkdir()
        self.root.joinpath("data/server_names.txt").write_text("77: \n78: Mine: 2\n")
        shown = self.press(*SERVERS)
        self.assertIn("[Unknown]", shown)
        self.assertIn("Mine: 2", shown)

    def test_enter_keeps_the_value(self) -> None:
        file = self.config / "options.ini"
        text = file.read_text(encoding="utf8").replace("ClientID =", "ClientID = abc")
        file.write_text(text, encoding="utf8")
        self.press(ENTER, ENTER, DOWN, ENTER, ENTER, F2)
        self.assertIn("ClientID = abc", file.read_text(encoding="utf8"))
        file = self.root / "data" / "123" / "options.json"
        file.parent.mkdir(parents=True)
        options = {"command_prefix": "?", "auto_playlist": "a.txt", "language": "xx"}
        file.write_text(json.dumps(options), encoding="utf8")
        edit = (ENTER, ENTER)
        self.press(*SERVERS, ENTER, *edit, DOWN, *edit, DOWN, *edit, F2)
        self.assertEqual(json.loads(file.read_text(encoding="utf8")), options)

    def test_small_window(self) -> None:
        file = self.config / "permissions.ini"
        old = file.read_text(encoding="utf8")
        for lines, columns, value in (("8", "80", "7"), ("40", "30", "8")):
            self.size = {"LINES": lines, "COLUMNS": columns}
            keys = (ENTER, *[DOWN] * 3, ENTER, *["\x1b[3~"] * 9, value, ENTER, F2)
            self.press(*PERMISSIONS, *keys)
            text = file.read_text(encoding="utf8")
            self.assertNotEqual(text, old)
            old = text

    def test_long_value(self) -> None:
        file = self.config / "permissions.ini"
        ids = [str(10**17 + n) for n in range(12)]
        old = file.read_text(encoding="utf8")
        file.write_text(f"{old}\n[Zed]\nUserList = {' '.join(ids)}\n", encoding="utf8")
        self.size = {"LINES": "24", "COLUMNS": "80"}
        home, left, backspace, delete = "\x1bOH", "\x1bOD", "\x7f", "\x1b[3~"
        # change the last number, and remove the first one.
        keys = (backspace, "7", left, RIGHT, home, *[delete] * 20)
        self.press(*PERMISSIONS, UP, ENTER, ENTER, *keys, ENTER, F2)
        saved = file.read_text(encoding="utf8").split("[Zed]")[1]
        expected = {*ids[1:-1], ids[-1][:-1] + "7"}
        numbers = saved.split("=")[1].replace(",", " ").split()
        self.assertEqual(set(numbers), expected)

    def test_failed_save_is_shown(self) -> None:
        # nothing can be written, not even as root.
        for name, keys in (("options.ini", [ENTER]), ("permissions.ini", PERMISSIONS)):
            file = self.config / name
            text = file.read_text(encoding="utf8")
            file.with_name(f"{name}.tmp").mkdir()
            # the fourth option of both files takes a short text.
            shown = self.press(*keys, ENTER, *[DOWN] * 3, ENTER, "1", ENTER, F2)
            self.assertIn("could not be saved", shown)
            self.assertIn("You have unsaved edits", shown)
            self.assertEqual(file.read_text(encoding="utf8"), text)
