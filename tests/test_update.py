"""The check for new commits, with real git folders."""

import pathlib
import shutil
import subprocess
import tempfile
import unittest
import unittest.mock

from update import check_bot_updates, get_bot_branch

GIT = shutil.which("git") or ""


@unittest.skipUnless(GIT, "needs git")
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

        with unittest.mock.patch("subprocess.check_output", run):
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
