"""The check for new commits, with real git folders."""

import logging
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from http.client import IncompleteRead
from unittest.mock import MagicMock, patch
from urllib.error import URLError

import run
from musicbot.logs import set_logging_max_kept_logs, set_logging_rotate_date_format
from update import check_bot_updates, get_bot_branch, update_tools

ROOT = pathlib.Path(run.__file__).resolve().parent
GIT = shutil.which("git") or ""
BASH = shutil.which("bash") or ""


class DenoTest(unittest.TestCase):
    def test_installer_is_deleted(self) -> None:
        script = MagicMock()
        script.__enter__.return_value.read.return_value = b"exit 0"
        ran = []

        def run(command: list, _message: str) -> None:  # type: ignore[type-arg]
            ran.append(pathlib.Path(command[1]).read_text(encoding="utf8"))
            raise RuntimeError("failed")

        with (
            tempfile.TemporaryDirectory() as folder,
            patch("pathlib.Path.cwd", return_value=pathlib.Path(folder)),
            patch.dict("os.environ"),
            patch("sys.platform", "linux"),
            patch("shutil.which", lambda name: name if name == "unzip" else None),
            patch("update.yes_or_no_input", return_value=True),
            patch("update.urlopen", return_value=script),
            patch("update.run_or_raise_error", run),
        ):
            update_tools(MagicMock())
            self.assertEqual(list(pathlib.Path(folder).iterdir()), [])
        self.assertEqual(ran, ["exit 0"])

    def test_failed_upgrade_does_not_stop_the_update(self) -> None:
        failed = subprocess.CalledProcessError(1, "deno")
        with (
            patch("shutil.which", return_value="deno"),
            patch("update.yes_or_no_input", return_value=True),
            patch("subprocess.check_call", side_effect=failed) as call,
            patch("update.update_ffmpeg") as ffmpeg,
        ):
            update_tools(MagicMock())
        call.assert_called_once_with(["deno", "upgrade"])
        ffmpeg.assert_called_once()

    def test_unreachable_ffmpeg_website_does_not_stop_the_update(self) -> None:
        bundled = os.path.join(os.path.abspath("bin"), "ffmpeg.exe")
        with (
            patch("sys.platform", "win32"),
            patch("shutil.which", return_value=bundled),
            patch("update.check_ffmpeg_running"),
            patch("update.update_deno"),
            patch("update.get_local_ffmpeg_version", return_value="1"),
            patch("builtins.print") as output,
        ):
            for error in (URLError("no internet"), IncompleteRead(b"")):
                with patch("update.urlopen", side_effect=error):
                    update_tools(MagicMock())
                self.assertIn("FFmpeg was not", output.call_args.args[0])


@unittest.skipUnless(BASH and sys.platform != "win32", "needs bash")
class UpdateScriptTest(unittest.TestCase):
    def test_options_are_passed_on(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = pathlib.Path(tmp) / "bot"
            folder.mkdir()
            shutil.copy(pathlib.Path(run.__file__).with_name("update.sh"), folder)
            (folder / "update.py").write_text("import sys; print(sys.argv[1:])")
            python = folder / "python3"
            python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
            python.chmod(0o755)
            path = f"{folder}{os.pathsep}{os.environ['PATH']}"
            output = subprocess.check_output(
                [BASH, folder / "update.sh", "-y", "--no-pip"],
                env={**os.environ, "PATH": path},
                text=True,
            )
        self.assertIn("['-y', '--no-pip']", output)


@unittest.skipUnless(BASH and sys.platform != "win32", "needs bash")
class InstallScriptTest(unittest.TestCase):
    def test_mac_gets_the_setup_steps(self) -> None:
        result = subprocess.run(
            [BASH, pathlib.Path(run.__file__).with_name("install.sh"), "--list"],
            env={**os.environ, "OSTYPE": "darwin24"},
            stdout=subprocess.PIPE,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("DJ-Roomba#setup", result.stdout)

    @staticmethod
    def function(name: str) -> str:
        script = pathlib.Path(run.__file__).with_name("install.sh").read_text("utf8")
        start = script.index(f"function {name}()")
        return script[start : script.index("\n}\n", start) + 3]

    def test_failed_download_stops_the_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code = f"""
                debug() {{ :; }}
                clone_branch_selection() {{ false; }}
                find_python() {{ echo "went on"; exit; }}
                InstallDir="{tmp}/"
                InstalledViaVenv=0
                {self.function("exit_err")}
                {self.function("in_existing_repo")}
                {self.function("pull_musicbot_git")}
                pull_musicbot_git
            """
            result = subprocess.run(
                [BASH, "-c", code], stdout=subprocess.PIPE, text=True, check=False
            )
        self.assertEqual(result.returncode, 1)
        self.assertIn("Could not download", result.stdout)

    def test_enter_chooses_the_default(self) -> None:
        text = pathlib.Path(run.__file__).with_name("install.sh").read_text("utf8")
        function = text[text.index("function ask_input()") :].split("\n}\n")[0]
        for typed, options, expected in (
            ("", "y", "y"),
            ("no", "y", "no"),
            ("", "y 1", ""),
        ):
            code = f'{function}\n}}\nask_input "?" answer {options}; echo "=$answer"'
            output = subprocess.check_output(
                [BASH, "-c", code], input=f"{typed}\n", text=True
            )
            self.assertEqual(output.strip(), f"={expected}")

    def test_service_names(self) -> None:
        text = pathlib.Path(run.__file__).with_name("install.sh").read_text("utf8")
        check = next(x for x in text.splitlines() if '"$ServiceName" =~' in x)
        for name, allowed in (("dj-roomba_1.a:b", True), ("a;b", False), ("a?", False)):
            code = f"ServiceName='{name}'; {check} exit 0; else exit 1; fi"
            result = subprocess.run([BASH, "-c", code], check=False)
            self.assertEqual(result.returncode == 0, allowed, name)

    def test_too_old_python_is_not_used(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            python = pathlib.Path(tmp) / "python3"
            for minor, expected in ((10, "none"), (11, "python3")):
                python.write_text(f"#!{BASH}\necho 3 {minor} 1\n")
                python.chmod(0o755)
                code = f"""
                    debug() {{ :; }}
                    PySupported=()
                    PATH="{tmp}:/usr/bin"
                    command() {{ [ "$2" == python3 ]; }}
                    {self.function("find_python")}
                    find_python && echo "$PyBin" || echo none
                """
                output = subprocess.check_output([BASH, "-c", code], text=True)
                self.assertEqual(output.strip(), expected)

    def test_missing_packages_stop_the_install(self) -> None:
        for python, pip, expected in (
            ("true", "true", "went on"),
            ("true", "false", "Could not install"),
            ("false", "true", "needs Python"),
        ):
            code = f"""
                find_python() {{ {python}; }}
                pip() {{ {pip}; }}
                PyBin=pip
                {self.function("exit_err")}
                {self.function("install_packages")}
                install_packages
                echo "went on"
            """
            result = subprocess.run(
                [BASH, "-c", code], stdout=subprocess.PIPE, text=True, check=False
            )
            self.assertIn(expected, result.stdout)
            self.assertEqual(result.returncode, int(expected != "went on"))

    def test_bot_is_cloned_into_the_venv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            venv = pathlib.Path(tmp).resolve() / "MusicBotVenv"
            venv.mkdir()
            code = f"""
                debug() {{ :; }}
                in_existing_repo() {{ return 1; }}
                clone_branch_selection() {{ pwd; exit; }}
                InstallDir="{venv.parent}/"
                InstalledViaVenv=1
                {self.function("pull_musicbot_git")}
                pull_musicbot_git
            """
            output = subprocess.check_output([BASH, "-c", code], cwd=venv, text=True)
        self.assertEqual(output.strip(), str(venv))


class StartCheckTest(unittest.TestCase):
    def test_exit_without_a_keyboard(self) -> None:
        with patch("builtins.input", side_effect=EOFError), patch("builtins.print"):
            with self.assertRaises(SystemExit) as caught:
                run.bugger_off()
        self.assertEqual(caught.exception.code, 1)

    def test_broken_package_restarts_once(self) -> None:
        with (
            patch.dict(sys.modules, {"musicbot.bot": None}),
            patch.multiple(
                run,
                setup_loggers=MagicMock(),
                shutdown_loggers=MagicMock(),
                rotate_log_files=MagicMock(),
                sanity_checks=MagicMock(),
                log=MagicMock(),
                PIP=MagicMock(**{"run_upgrade_requirements.return_value": 0}),
            ),
            patch("run.os.chdir"),
            patch("time.sleep"),
            patch("builtins.print"),
            patch("run.respawn_bot_process") as respawn,
            patch("sys.argv", ["run.py"]),
        ):
            for _start in range(3):
                run.main()
            respawn.assert_called_once()

    @unittest.skipIf(os.name == "nt", "restarts in another way")
    def test_restart_from_another_folder(self) -> None:
        code = (
            "import os, sys, time; from unittest.mock import MagicMock\n"
            "import run; from musicbot.exceptions import RestartCode, RestartSignal\n"
            "signal = RestartSignal(RestartCode.RESTART_FULL)\n"
            "bot = MagicMock(MusicBot=MagicMock(side_effect=signal))\n"
            "sys.modules['musicbot.bot'] = bot\n"
            "run.sanity_checks = time.sleep = MagicMock()\n"
            "os.execlp = lambda *_args: print('AT', os.getcwd())\n"
            "run.main()\n"
        )
        with tempfile.TemporaryDirectory() as folder:
            result = subprocess.run(
                [sys.executable, "-c", code, "--write-dir", "data"],
                check=True,
                cwd=folder,
                env={**os.environ, "PYTHONPATH": str(ROOT)},
                capture_output=True,
                text=True,
            )
        self.assertIn(f"AT {os.path.realpath(folder)}\n", result.stdout)

    def test_failed_check_is_not_reported_as_up_to_date(self) -> None:
        git, pip = "run.GIT.check_updates", "run.PIP.run_install"
        with (
            patch("run.GIT.works", return_value=True),
            patch("run.PIP.works", return_value=True),
            patch("run.log") as log,
        ):
            for commits, report, count in (
                (("", ""), b'{"install": []}', 2),
                (None, 1, 0),
            ):
                log.reset_mock()
                with patch(git, return_value=commits), patch(pip, return_value=report):
                    run.opt_check_updates()
                messages = [call.args[0] for call in log.info.call_args_list]
                self.assertEqual(sum(m.startswith("No ") for m in messages), count)


@unittest.skipUnless(GIT, "needs git")
class LogOptionsTest(unittest.TestCase):
    def test_command_line_wins_over_the_config(self) -> None:
        names = ("mb_max_logs_kept", "mb_rot_date_fmt")
        for options, expected in (
            (["--logs-kept", "7", "--log-rotate-fmt", ".%Y"], [7, ".%Y"]),
            ([], [3, ".%j"]),
        ):
            with patch.dict(vars(logging)), patch("sys.argv", ["run.py", *options]):
                run.parse_cli_args()
                set_logging_max_kept_logs(3)
                set_logging_rotate_date_format(".%j")
                self.assertEqual([getattr(logging, n) for n in names], expected)


class UpdateCheckTest(unittest.TestCase):
    def git(self, folder: str, *args: str) -> str:
        config = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        command = [GIT, "-C", str(self.root / folder), *config, *args]
        output = subprocess.check_output(command, stderr=subprocess.DEVNULL)
        return output.decode("utf8").strip()

    def commit(self, message: str, *args: str) -> str:
        """Makes a commit in the folder `dev` and pushes it. Returns its ID."""
        self.git("dev", "commit", "--allow-empty", "-m", message, *args)
        self.git("dev", "push", "--force", "origin", "HEAD")
        return self.git("dev", "rev-parse", "HEAD")

    def check(self) -> str:
        """Returns the ID of the new commit that the folder `bot` can get."""
        command = [GIT, "-C", str(self.root / "bot")]
        real = subprocess.check_output

        def run(args: list, **kwargs: object) -> bytes:  # type: ignore[type-arg]
            return bytes(real(command + args[1:], **kwargs))  # type: ignore

        with patch("subprocess.check_output", run):
            found = check_bot_updates(GIT, get_bot_branch(GIT))
        return found[1] if found else ""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(folder.cleanup)
        self.root = pathlib.Path(folder.name)
        self.git("", "init", "--bare", "origin.git")
        self.git("", "clone", "origin.git", "dev")
        self.commit("first")
        self.git("", "clone", "origin.git", "bot")

    def test_failed_check_is_not_up_to_date(self) -> None:
        shutil.rmtree(self.root / "origin.git")
        with self.assertRaises(RuntimeError):
            self.check()

    def test_check(self) -> None:
        self.assertEqual(self.check(), "")
        for name, args in (("new commit", []), ("forced push", ["--amend"])):
            with self.subTest(name):
                new = self.commit(name, *args)
                found = self.check()
                self.assertTrue(found and new.startswith(found), found)
                # an update that was fetched, but not pulled, is found too.
                self.git("bot", "fetch")
                self.assertEqual(self.check(), new)
                self.git("bot", "reset", "--hard", "@{u}")
                self.assertEqual(self.check(), "")


class PythonVersionTest(unittest.TestCase):
    def test_old_python_is_not_searched_for_another(self) -> None:
        with (
            patch("sys.version_info", (3, 9, 1)),
            patch("run.bugger_off", side_effect=SystemExit),
            patch("shutil.which", return_value=None) as which,
        ):
            with self.assertRaises(SystemExit):
                run.req_ensure_py3()
        which.assert_not_called()
