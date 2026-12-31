#!/usr/bin/env python3
"""
Make a cookies.txt file that lets the bot use YouTube with an account.

This opens Firefox with a new, empty profile. You sign in to YouTube there, the
tool saves the cookies of YouTube, and then it deletes the profile again. It never
reads your normal browser, and it never sees your password.
A sign-in that is not used by a browser also stays valid for longer.

It needs only Python 3.8 and Firefox, not the packages of the bot, so you can run it
on any computer with a screen.
"""

import argparse
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import List, Optional, Tuple

# Goes to a page without scripts after the sign-in, as those could replace the cookies.
SIGN_IN_URL = (
    "https://accounts.google.com/ServiceLogin?service=youtube&continue="
    "https%3A%2F%2Fwww.youtube.com%2Fsignin%3Faction_handle_signin%3Dtrue"
    "%26app%3Ddesktop%26next%3D%252Frobots.txt"
)
# YouTube sets this cookie last, and only for people who are signed in.
SIGN_IN_COOKIE = "LOGIN_INFO"
FIREFOX_PATHS = (
    "/Applications/Firefox.app/Contents/MacOS/firefox",
    "~/Applications/Firefox.app/Contents/MacOS/firefox",
    r"%ProgramFiles%\Mozilla Firefox\firefox.exe",
    r"%ProgramFiles(x86)%\Mozilla Firefox\firefox.exe",
    r"%LocalAppData%\Mozilla Firefox\firefox.exe",
)
# Without these, a new profile opens a welcome page over the sign-in.
FIREFOX_OPTIONS = """
user_pref("browser.aboutwelcome.enabled", false);
user_pref("browser.shell.checkDefaultBrowser", false);
user_pref("browser.startup.homepage_override.mstone", "ignore");
user_pref("datareporting.policy.dataSubmissionEnabled", false);
user_pref("storage.sqlite.exclusiveLock.enabled", false);
user_pref("termsofuse.bypassNotification", true);
"""

# host, path, is secure, expiry, name, value, is for http only
Cookie = Tuple[str, str, int, int, str, str, int]


def find_firefox() -> Optional[str]:
    """Get the path of Firefox, if it is installed."""
    for path in FIREFOX_PATHS:
        path = os.path.expanduser(os.path.expandvars(path))
        if os.path.isfile(path):
            return path
    return shutil.which("firefox")


def read_cookies(profile: pathlib.Path) -> List[Cookie]:
    """Get the YouTube cookies of a profile, and none from other websites."""
    file = profile / "cookies.sqlite"
    if not file.is_file():
        return []
    try:
        db = sqlite3.connect(f"{file.as_uri()}?mode=ro", uri=True, timeout=1)
        try:
            rows = db.execute(
                "SELECT host, path, isSecure, expiry, name, value, isHttpOnly"
                " FROM moz_cookies WHERE originAttributes = ''"
                " AND (host = 'youtube.com' OR host LIKE '%.youtube.com')"
            ).fetchall()
        finally:
            db.close()
    except sqlite3.Error:
        return []  # Firefox is still creating or changing it.
    # Firefox 142 and newer save the expiry in milliseconds.
    return [(*r[:3], r[3] // 1000 if r[3] > 10**11 else r[3], *r[4:]) for r in rows]


def is_signed_in(cookies: List[Cookie]) -> bool:
    """Check for the cookie that only people with a sign-in have."""
    return any(cookie[4] == SIGN_IN_COOKIE for cookie in cookies)


def get_command(firefox: str, profile: pathlib.Path) -> List[str]:
    """Get the command that opens the sign-in and runs until Firefox is closed."""
    options = ["-no-remote", "-profile", str(profile), SIGN_IN_URL]
    if sys.platform == "win32":
        return [firefox, "-wait-for-browser", *options]
    if sys.platform == "darwin":
        # macOS must open it. If a terminal does, Firefox has only the rights of the
        # terminal, which can't use the data of Firefox, and it shows an error.
        app = str(pathlib.Path(firefox).parents[2])
        return ["/usr/bin/open", "-n", "-W", "-a", app, "--args", *options]
    return [firefox, *options]


def stop_firefox(process: "subprocess.Popen[bytes]", profile: pathlib.Path) -> None:
    """Close Firefox and wait until it is gone, so its files can be deleted."""
    if sys.platform == "darwin":
        # `process` only waits for Firefox, so find it by the name of its profile.
        for _ in range(15):
            if subprocess.run(
                ["/usr/bin/pkill", "-f", profile.name], check=False
            ).returncode:
                break
            time.sleep(1)
    if process.poll() is None:
        if sys.platform == "win32":
            # Firefox runs in several processes there.
            command = ["taskkill", "/F", "/T", "/PID", str(process.pid)]
            subprocess.run(command, capture_output=True, check=False)
        else:
            process.terminate()
        try:
            process.wait(15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def sign_in(firefox: str) -> List[Cookie]:
    """Let the user sign in with an empty Firefox, and get the cookies from it."""
    # In the home folder, because Firefox from a snap package can't use others.
    profile = pathlib.Path(
        tempfile.mkdtemp(prefix="youtube-cookies-", dir=pathlib.Path.home())
    )
    process = None
    try:
        (profile / "user.js").write_text(FIREFOX_OPTIONS, encoding="utf8")
        process = subprocess.Popen(  # pylint: disable=consider-using-with
            get_command(firefox, profile),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        cookies: List[Cookie] = []
        while process.poll() is None and not is_signed_in(cookies):
            time.sleep(1)
            cookies = read_cookies(profile)
        time.sleep(3)  # until the other cookies are saved too.
        return read_cookies(profile) or cookies
    finally:
        if process:
            stop_firefox(process, profile)
        for _ in range(10):
            shutil.rmtree(profile, ignore_errors=True)
            if not profile.exists():
                break
            time.sleep(1)  # Windows needs a moment to let go of the files.
        else:
            print(f"Please delete this folder, it has your sign-in:  {profile}")


def save_cookies(cookies: List[Cookie], file: pathlib.Path) -> None:
    """Write a file in the Netscape format, that only this user can read."""
    lines = ["# Netscape HTTP Cookie File"]
    for host, path, secure, expiry, name, value, http_only in cookies:
        fields = (
            ("#HttpOnly_" if http_only else "") + host,
            "TRUE" if host.startswith(".") else "FALSE",
            path,
            "TRUE" if secure else "FALSE",
            str(expiry),
            name,
            value,
        )
        lines.append("\t".join(fields))

    file.parent.mkdir(parents=True, exist_ok=True)
    new_file = file.with_name(file.name + ".new")
    new_file.unlink(missing_ok=True)
    handle = os.open(new_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with open(handle, "w", encoding="utf8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    new_file.replace(file)


def main() -> int:
    """Run the tool. Returns 0 if the file was saved."""
    folder = pathlib.Path(__file__).resolve().parent
    bot_is_here = (folder / "config" / "options.ini").is_file()
    default = folder / "data" / "cookies.txt" if bot_is_here else folder / "cookies.txt"

    parser = argparse.ArgumentParser(description="Make a YouTube cookie file.")
    parser.add_argument(
        "file",
        nargs="?",
        type=pathlib.Path,
        default=default,
        help=f"where to save it (default: {default})",
    )
    file = parser.parse_args().file

    firefox = find_firefox()
    if not firefox:
        print("Firefox is not installed. Get it from https://www.firefox.com")
        return 1

    print(
        "Firefox opens now, with an empty profile. Sign in to YouTube there.\n"
        "It closes by itself when you are done. To stop, press Ctrl+C here.\n\n"
        "Use a spare Google account, not your own. YouTube can ban accounts that\n"
        "are used by a bot.\n"
    )
    try:
        cookies = sign_in(firefox)
    except KeyboardInterrupt:
        print("\nStopped. Nothing was saved.")
        return 1

    if not is_signed_in(cookies):
        print("Firefox was closed before you signed in. Nothing was saved.")
        return 1

    save_cookies(cookies, file)
    print(f"Saved the cookies:  {file}\n")
    if file == default and bot_is_here:
        print("Restart the bot to use them.")
    else:
        print(
            "Send this file to the bot, with the command setcookies as the message.\n"
            "Do that in a channel that only you can see, and then delete the file.\n"
            "Anyone who has it can use the account."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
