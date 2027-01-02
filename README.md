<p align="center">
  <img src="docs/images/banner.jpg" alt="DJ Roomba, a music bot for Discord that cleans up after itself" width="100%">
</p>

# DJ Roomba

[![Python version](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org)
[![GitHub license](https://img.shields.io/github/license/Jimgersnap/DJ-Roomba.svg)](LICENSE)

DJ Roomba is a Discord music bot that you run yourself. It is written in [Python](https://www.python.org) with [discord.py](https://github.com/Rapptz/discord.py), and is a fork of [MusicBot](https://github.com/Just-Some-Bots/MusicBot).

- **Plays from many sites:** YouTube, SoundCloud and other sites that [yt-dlp](https://github.com/yt-dlp/yt-dlp) supports, live streams, and Spotify links (see [Spotify](#spotify)).
- **Slash commands and buttons:** `/play`, `/queue`, `/nowplaying` and more. The classic `!play` style works too.
- **Keeps channels tidy:** the bot deletes its own messages after a while.
- **Never silent:** an auto playlist takes over when the queue is empty.
- **You decide who may do what:** permission groups for roles and users.

<p align="center">
  <img src="docs/images/now-playing.png" alt="The answers to /play and /nowplaying, with buttons to seek, pause, skip, repeat, and change the volume" width="49%">
  <img src="docs/images/queue-search.png" alt="The answers to /queue and /search, with page buttons and a menu of results" width="49%">
</p>
<p align="center"><sub>Illustration based on the bot's real messages, with made-up songs and users. It is not a screenshot.</sub></p>

### Why "DJ Roomba"?

In *Parks and Recreation*, Tom Haverford puts an iPod on a Roomba and calls it DJ Roomba. It drives around and plays music, until Jerry steps on it. This bot does the same job: it plays music for everyone in the room and cleans up after itself.

## Requirements

- [Python](https://www.python.org) 3.11 or higher
- [FFmpeg](https://ffmpeg.org), available on your system PATH. On Windows, `update.bat` can download it for you.
- [Git](https://git-scm.com): needed to install and update the bot
- [deno](https://deno.com) (recommended), or [Node.js](https://nodejs.org) 22 or newer: needed to play songs from YouTube

## Setup

1. Create an application in the [Discord Developer Portal](https://discord.com/developers/applications). On its **Bot** page, copy the bot token, and turn on **Server Members Intent** and **Message Content Intent**. The bot can't start without them.
2. Invite the bot to your server. Put the **Application ID** from the **General Information** page into this link, and open it in your browser:
   ```
   https://discord.com/oauth2/authorize?client_id=YOUR_APPLICATION_ID&scope=bot+applications.commands&permissions=4365610048
   ```
3. Clone this repository:
   ```
   git clone https://github.com/Jimgersnap/DJ-Roomba.git
   cd DJ-Roomba
   ```
4. Install the Python packages:
   ```
   pip install -r requirements.txt
   ```
   On Windows, use `py -3 -m pip install -r requirements.txt`.

   If this stops with `externally-managed-environment`, give the bot its own Python environment (a "venv"). Run this from the `DJ-Roomba` folder; `run.sh` and `update.sh` find the environment there:
   ```
   cd ..
   python3 -m venv DJ-Roomba-venv
   mv DJ-Roomba DJ-Roomba-venv/
   cd DJ-Roomba-venv/DJ-Roomba
   ../bin/pip install -r requirements.txt
   ```
5. Copy `config/example_options.ini` to `config/options.ini` and paste your bot token in the `Token` field.
6. Start the bot:
   - Linux/macOS: `./run.sh`
   - Windows: `run.bat`

The Discord account that created the application is the owner of the bot. To choose another one, set `OwnerID`.

## Settings

All settings are in `config/options.ini`. [`config/example_options.ini`](./config/example_options.ini) explains each of them. Edit the file with a text editor, or use the settings tool, which also edits permissions and aliases:

```
python3 configure.py
```

If you installed the packages in a venv, use `../bin/python configure.py`. On Windows, use `py -3 configure.py`.

<p align="center">
  <img src="docs/images/configure.png" alt="The settings tool in a terminal, with the playback options" width="80%">
</p>

### YouTube sign-in

YouTube sometimes blocks the bot with the error "Sign in to confirm you're not a bot". This often ends by itself after some hours. If it keeps coming back, give the bot a sign-in. **Use a spare Google account**, because YouTube can ban accounts that are used by a bot.

1. On a computer with a screen and [Firefox](https://www.firefox.com), run this in the folder of the bot. It needs only Python, so the file [`youtube_cookies.py`](./youtube_cookies.py) alone is enough:
   ```
   python3 youtube_cookies.py
   ```
2. Sign in to YouTube in the empty Firefox that opens. It closes by itself, and the tool saves a `cookies.txt`. It does not read your normal browser.
3. If the bot runs on this computer, restart it. If not, send it the file with the message `!setcookies`, in a channel that only you can see. Then delete the file: anyone who has it can use the account.

Do this again when the error returns, as a sign-in does not last forever.

### Spotify

Spotify links need your own keys. Create an app in the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard), and set `Spotify_ClientID` and `Spotify_ClientSecret`. The bot reads the names of the songs from Spotify, and plays them from YouTube.

## Updating

Stop the bot, then run `./update.sh` on Linux/macOS or `update.bat` on Windows. Your settings, playlists and saved queues are kept.

**Windows, version 2.1.0 or older:** run `update.bat` twice. The first run removes the FFmpeg programs that came with the bot and then stops with an error. The second run downloads FFmpeg.

**Version 2.1.0 or older:** check `config/permissions.ini` after the update. If `CommandBlacklist` below `[Default]` is empty, everyone can use admin commands like `shutdown`. Replace that line with the one from [`config/example_permissions.ini`](./config/example_permissions.ini). Groups without a `CommandBlacklist` line, like the old `[MusicMaster]`, can no longer use admin commands. If a group may use them, add an empty line `CommandBlacklist =` to it. Links to devices in your home network are now blocked. To play from a media server at home, set `AllowLocalNetworkLinks` to `yes`.

**Python 3.10 or older:** the bot needs Python 3.11 now. After the update, install a newer Python (Windows: from [python.org](https://www.python.org); Ubuntu 20 and 22, Pop!_OS 22.04: run `./install.sh --sys-only`), and then update the bot once more.

## Commands

Use **slash commands** like `/play`, or the same commands with a **prefix**, like `!play`. Slash commands appear by themselves when the bot starts or joins a server. The prefix is `!`, and the option `CommandPrefix` changes it. Many prefix commands have short names, like `!p` for `!play` (see [`config/example_aliases.json`](./config/example_aliases.json)).

You can also right-click a message with a link, and choose **Apps → Add to Queue**.

> **†** Only works with the prefix.\
> **‡** Only the owner of the bot can use it.

### Playback

| Command | Description |
|---|---|
| `play <url or search>` | Add a song to the queue. |
| `playnow <url or search>` | Play a song immediately, skipping the current track. |
| `playnext <url or search>` | Add a song to the front of the queue. |
| `promote [position]` | Move a song to the front of the queue. Without a position, it takes the last one. |
| `stream <url>` | Stream live media directly (no download). |
| `skip [force]` | Vote to skip the current song. With the permission `InstaSkip`, `force` skips it at once. |
| `stop` | Stop playback and clear the queue. |
| `pause` | Pause playback. |
| `resume` | Resume paused playback. |
| `seek <time>` | Jump to a position in the current song (like `1:30`), or go forward or back (like `+30` or `-30`). |
| `repeat [mode]` | Repeat the song or the whole queue, or turn it off. Without a mode, it switches to the next one. |
| `speed <0.5–100>` | Change the speed of the current song. |
| `volume [1–100]` | Show or set the volume. |
| `equalize [on or off]` | Turn volume equalization on or off for this server. While it is on, all songs play about equally loud. |
| `move <from> <to>` | Move a queued song to a different position. |
| `shuffleplay <url>` | Add a playlist in random order. The other songs in the queue keep their place. |

### Queue

| Command | Description |
|---|---|
| `queue [page]` | Show the current song queue. |
| `nowplaying` | Show the current song with its progress, and buttons to seek, pause, skip, repeat, and change the volume. `np` **†** does the same. |
| `songprogress` **†** | Show only the progress of the current song. |
| `search <query>` | Search for a song and pick from the results. `/search` shows up to 50, on 5 pages. |
| `/shufflequeue` (prefix: `shuffle`) | Shuffle the queue. |
| `/clearqueue` (prefix: `clear`) | Clear the queue. |
| `/removequeue <position>` (prefix: `remove`) | Remove a song from the queue. |

### Bot Control

| Command | Description |
|---|---|
| `summon` | Bring the bot to your voice channel. |
| `disconnect` | Disconnect the bot from voice. |
| `reconnect` | Reconnect the bot to voice, preserving the queue. |
| `follow [@user]` | Have the bot follow you (or another user) between voice channels. |
| `karaoke` | Toggle karaoke mode: only members with the `BypassKaraokeMode` permission can add songs. |
| `autoplaylist` | Show the auto playlist, or add and remove songs. Changes need a permission group that allows them. |
| `clean [number]` | Delete messages of the bot, and commands, from the channel. |
| `botinfo` | Show DJ Roomba version and info. |
| `perms [@user]` | Show your permissions, or those of another member. |
| `help` **†** | Show command help. |

### Utility

| Command | Description |
|---|---|
| `uptime` | Show how long the bot has been running. |
| `latency` | Show how fast Discord answers the bot. |
| `botlatency` **†‡** | Show this for all voice connections of the bot. |
| `botversion` | Show the bot version. |
| `checkupdates` **‡** | Check for bot and dependency updates. |
| `id [@user or #channel]` | Show the Discord ID of a user or channel. |
| `listids` **†** | List IDs for all users and channels in the server. |

### Admin

These commands need a permission group that allows them, or the owner.

| Command | Description |
|---|---|
| `blockuser <add or remove> <@user>` | Block or unblock a user. |
| `blocksong <add or remove> <url or words>` | Block songs by link, or by words in the title. |
| `setperms` **†‡** | Manage permission groups. |
| `setalias add <alias> <command>` **†‡** | Create a command alias. |
| `setprefix <prefix>` **†** | Change the command prefix for this server. Needs the option `EnablePrefixPerGuild`. |
| `setname <name>` **‡** | Change the bot's username. |
| `setnick <nick>` | Change the bot's server nickname. |
| `setavatar <url>` **‡** | Change the bot's avatar. |
| `language set <code>` | Set the language for this server. |
| `setcookies` **†‡** | Give the bot a [YouTube sign-in](#youtube-sign-in), as a `cookies.txt` file. |
| `config` **†‡** | View or edit bot configuration. |
| `cache` **†‡** | Manage the audio cache. |
| `resetplaylist` | Start the current auto playlist from the beginning. |
| `pldump <url>` | Save the individual links of a playlist to a file. |
| `restart [mode]` | Restart the bot. The mode `upgrade` also updates it. |
| `shutdown` | Shut the bot down. |
| `joinserver` **†‡** | Show the link that adds the bot to another server. |
| `leaveserver <name or ID>` **†** | Make the bot leave a server. |

## Permissions

The groups are in `config/permissions.ini`. The bot creates this file from [`config/example_permissions.ini`](./config/example_permissions.ini) when it starts for the first time.

| Group | Who is in it | What it allows |
|---|---|---|
| **Default** | Everyone without another group | Music commands, but no admin commands. Up to 20 songs per user in the queue, each up to 8 minutes long. |
| **MusicMaster** | Users and roles that you add | All commands except those of the owner, without song limits. |
| **DJ** | Users and roles that you add | Like MusicMaster, but only the admin commands for the auto playlist. |
| **Limited** | Users and roles that you add | Only playing, skipping, and looking at the queue. Up to 8 songs per user, each up to 3.5 minutes long. |

Add role IDs to `GrantToRoles`, or user IDs to `UserList`. The command `id` shows the ID of a user.

### Changing the song limits

The limits above are only defaults. The owner of the bot can change them for each group: `MaxSongs` is the number of songs per user, and `MaxSongLength` is the length of a song in seconds. A value of 0 means no limit. A playlist with more songs than `MaxSongs` allows is refused.

- **In Discord:** for example, this allows 30 songs of up to 10 minutes for everyone, and saves it:
  ```
  !setperms set Default MaxSongs 30
  !setperms set Default MaxSongLength 600
  !setperms save Default
  ```
- **On the computer that runs the bot:** edit `config/permissions.ini`, or use the [settings tool](#settings). Then restart the bot, or use `!setperms reload`.

## Contributing

Bug reports and pull requests are welcome. Please read [CONTRIBUTING.md](./.github/CONTRIBUTING.md) first, and open pull requests against the `dev` branch.

Run the tests from the folder of the bot after you change something. They need the installed packages, but no Discord token and no network:

```
python3 -m unittest discover -t . tests
```

## License

DJ Roomba is licensed under the [MIT License](LICENSE).  
Originally forked from [MusicBot](https://github.com/Just-Some-Bots/MusicBot) by Just-Some-Bots.
