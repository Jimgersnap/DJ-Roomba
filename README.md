# DJ Roomba

[![Python version](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://python.org)
[![GitHub license](https://img.shields.io/github/license/Jimgersnap/DJ-Roomba.svg)](LICENSE)

DJ Roomba is a Discord music bot written in [Python](https://www.python.org) 3.11+, using the [discord.py](https://github.com/Rapptz/discord.py) library. It is a fork of [MusicBot](https://github.com/Just-Some-Bots/MusicBot) with additional commands, a cleaner visual style, and auto-deleting responses to keep your channels tidy. It is driven primarily by native Discord **slash commands** (`/play`, `/queue`, `/nowplaying`, and more) with argument hints and interactive buttons, while the classic prefix commands remain available as an alternative. It plays requested songs from YouTube and other supported services (including Spotify), falls back to a configurable auto playlist when the queue is empty, and includes a permission system so owners can restrict commands to specific roles or users.

### Why "DJ-Roomba"?

DJ Roomba is Tom Haverford's invention from *Parks and Recreation*: a Roomba with an MP3 player strapped to it. As Tom put it: *"Little guy cruises around and plays music."* It first appeared in the Season 2 episode "Sweetums," rolling around his apartment and tearing it up, until Jerry stepped on it.

The name fits this bot on two levels. Like Tom's Roomba, it quietly cleans up after itself, automatically deleting its own messages so your channels stay uncluttered. And like the DJ part, it's there to keep the music going for everyone in the voice channel. It shows up, does its job, and leaves no mess behind.

<!-- Screenshot placeholder: add a screenshot of DJ Roomba in action once available -->

## Requirements

- [Python](https://www.python.org) 3.11 or higher
- [FFmpeg](https://ffmpeg.org): must be installed and available on your system PATH
- [deno](https://deno.com), or [Node.js](https://nodejs.org) 25 or newer: needed to play songs from YouTube

## Setup

1. Create a bot application at the [Discord Developer Portal](https://discord.com/developers/applications) and copy your bot token. On the **Bot** page, turn on **Server Members Intent** and **Message Content Intent**. The bot can't start without them.
2. Clone this repository:
   ```
   git clone https://github.com/Jimgersnap/DJ-Roomba.git
   cd DJ-Roomba
   ```
3. Install Python dependencies:
   ```
   pip install -r requirements.txt
   ```
   If this stops with `externally-managed-environment`, give the bot its own Python environment (a "venv"). Run this from the `DJ-Roomba` folder; `run.sh` and `update.sh` find the environment there:
   ```
   cd ..
   python3 -m venv DJ-Roomba-venv
   mv DJ-Roomba DJ-Roomba-venv/
   cd DJ-Roomba-venv/DJ-Roomba
   ../bin/pip install -r requirements.txt
   ```
4. Copy `config/example_options.ini` to `config/options.ini` and paste your bot token in the `Token` field.
5. Optionally copy `config/example_permissions.ini` to `config/permissions.ini` to customize permissions.
6. Start the bot:
   - Linux/macOS: `./run.sh`
   - Windows: `run.bat`

See [`config/example_options.ini`](./config/example_options.ini) for all available configuration options.

## Updating

Stop the bot, then run `./update.sh` on Linux/macOS or `update.bat` on Windows. Your settings, playlists and saved queues are kept.

**Windows, version 2.1.0 or older:** run `update.bat` twice. The first run removes the FFmpeg programs that came with the bot and then stops with an error. The second run downloads FFmpeg.

**Version 2.1.0 or older:** check `config/permissions.ini` after the update. If `CommandBlacklist` below `[Default]` is empty, everyone can use admin commands like `shutdown`. Replace that line with the one from [`config/example_permissions.ini`](./config/example_permissions.ini). Groups without a `CommandBlacklist` line, like the old `[MusicMaster]`, can no longer use admin commands. If a group may use them, add an empty line `CommandBlacklist =` to it.

**Python 3.10 or older:** the bot needs Python 3.11 now. After the update, install a newer Python (Windows: from [python.org](https://www.python.org); Ubuntu 20 and 22, Pop!_OS 22.04: run `./install.sh --sys-only`), and then update the bot once more.

## Tests

```
python -m unittest discover -t . tests
```

Run this from the repo folder after you change the bot. It needs no Discord token and no network.

## Commands

The recommended way to control DJ Roomba is with **slash commands** (`/play`, `/queue`, `/nowplaying`, …). They register automatically when the bot joins a server and provide argument hints, along with interactive buttons for paging through the queue and picking from search results.

Every command is also available as a **prefix command** for those who prefer it. DJ Roomba uses `!` as the default prefix (change it with the option `CommandPrefix`), and many prefix commands have aliases (see [`config/example_aliases.json`](./config/example_aliases.json) for the defaults).

> The tables below list each command by name. Most work either way and share the same name: use `/play` or `!play`, and both run the same underlying action. Some exceptions: the queue-management commands use distinct slash names (noted in the table), commands marked **†** are available as prefix commands only, commands marked **‡** can only be used by the owner, and a few slash commands (`/queue`, `/search`, `/nowplaying`) add interactive buttons and menus that the prefix versions present as plain text.

### Playback

| Command | Description |
|---|---|
| `play <url or search>` | Add a song to the queue. |
| `playnow <url or search>` | Play a song immediately, skipping the current track. |
| `playnext <url or search>` | Add a song to the front of the queue. |
| `promote <position>` | Move a queued song to the front of the queue. |
| `stream <url>` | Stream live media directly (no download). |
| `skip` | Vote to skip the current song, or force-skip if you have permission. |
| `stop` | Stop playback and clear the queue. |
| `pause` | Pause playback. |
| `resume` | Resume paused playback. |
| `seek <time>` | Jump to a position in the current song (e.g. `1:30`). |
| `repeat [mode]` | Cycle through repeat modes: off, song, or queue. |
| `speed <0.5–100>` | Change playback speed. |
| `volume <1–100>` | Set the playback volume. |
| `move <from> <to>` | Move a queued song to a different position. |
| `shuffleplay <url>` | Add a playlist in random order. The other songs in the queue keep their place. |

### Queue

| Command | Description |
|---|---|
| `queue` | Show the current song queue. |
| `nowplaying` / `np` **†** / `songprogress` **†** | Show the currently playing song with progress. |
| `search <query>` | Search for a song and pick from results. |
| `/shufflequeue` (prefix: `shuffle`) | Shuffle the queue. |
| `/clearqueue` (prefix: `clear`) | Clear the queue. |
| `/removequeue <position>` (prefix: `remove`) | Remove a song from the queue by position. |

### Bot Control

| Command | Description |
|---|---|
| `summon` | Bring the bot to your voice channel. |
| `disconnect` | Disconnect the bot from voice. |
| `reconnect` | Reconnect the bot to voice, preserving the queue. |
| `follow [@user]` | Have the bot follow you (or another user) between voice channels. |
| `karaoke` | Toggle karaoke mode: only members with the `BypassKaraokeMode` permission can add songs. |
| `autoplaylist` | Manage the auto playlist. |
| `clean` | Remove DJ Roomba messages from the channel. |
| `botinfo` | Show DJ Roomba version and info. |
| `perms` | Show your current permissions. |
| `help` **†** | Show command help. |

### Utility

| Command | Description |
|---|---|
| `uptime` | Show how long the bot has been running. |
| `latency` / `botlatency` **†‡** | Show response latency. |
| `botversion` | Show the bot version. |
| `checkupdates` **‡** | Check for bot and dependency updates. |
| `id [@user or #channel]` | Show the Discord ID of a user or channel. |
| `listids` **†** | List IDs for all users and channels in the server. |

### Admin

These commands need a permission group that allows them. Commands marked **‡** can only be used by the owner.

| Command | Description |
|---|---|
| `blockuser add <@user>` | Block a user from using the bot. |
| `blocksong add <url>` | Block a song or URL from being queued. |
| `setperms` **†‡** | Manage user and role permissions. |
| `setalias add <alias> <command>` **†‡** | Create a command alias. |
| `setprefix <prefix>` **†** | Change the command prefix for this server. Needs the option `EnablePrefixPerGuild`. |
| `setname <name>` **‡** | Change the bot's username. |
| `setnick <nick>` | Change the bot's server nickname. |
| `setavatar <url>` **‡** | Change the bot's avatar. |
| `language set <code>` | Set the bot's language. |
| `setcookies` **†‡** | Update yt-dlp cookies for age-restricted content. |
| `config` **†‡** | View or edit bot configuration. |
| `cache` **†‡** | Manage the audio cache. |
| `resetplaylist` | Start the current auto playlist from the beginning. |
| `pldump <url>` | Save the individual links of a playlist to a file. |
| `restart` | Restart the bot process. |
| `shutdown` | Shut the bot down. |

**†** Available as a prefix command only.

**‡** Can only be used by the owner.

## Permissions

Permissions are configured in `config/permissions.ini`. DJ Roomba ships with three example groups:

- **MusicMaster**: full access to all commands, except the ones that only the owner can use
- **DJ**: standard DJ controls, blacklisted from admin commands
- **Limited**: restricted to basic playback and queue viewing

## License

DJ Roomba is licensed under the [MIT License](LICENSE).  
Originally forked from [MusicBot](https://github.com/Just-Some-Bots/MusicBot) by Just-Some-Bots.
