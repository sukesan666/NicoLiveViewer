# NicoLive Studio — a live viewer for Niconico Live, Kick, and TwitCasting

NicoLive Studio is an unofficial desktop viewer for **Niconico Live, Kick, and TwitCasting**, for **Windows, Linux, and macOS**.
It plays streams in **mpv** (Niconico, TwitCasting) and **MPC-BE** (Kick, with madVR and SVP), draws comments smoothly in the **NicoJK style**, and puts finding, watching, recording (Niconico), scheduling, and live-start notifications in one window.

For step-by-step usage, see [USAGE.md](USAGE.md). What is implemented and how far it has been checked is in [FEATURE_STATUS.md](FEATURE_STATUS.md), and the changes are in [RELEASE_NOTES.md](RELEASE_NOTES.md). These three documents are in Japanese.

## Features

- **Three platforms in one app** (`All`, `Niconico`, `Kick`, and `TwitCasting` tabs):
  - **Niconico Live**: playback, recording, watch + record, timeshift and local file playback, comment posting (colors, anonymous `184`), Niconico live games, automatic schedules, and WebPush live-start notifications.
  - **Kick** (Windows, MPC-BE): live playback, madVR and SVP, comments with emotes and stamps, comment posting, popular, search, and followed lists, live-start notifications and auto-start, and watch-time tracking (level and stamp rewards, with automatic claiming).
  - **TwitCasting** (mpv, optional SVP): live playback (preferred quality `high`, `medium`, or `low`), comments and gift items, a discovery window (followed streams, recommended, new, search), OAuth login, comment posting after a confirmation, live-start notifications for supported broadcasters (Realtime API), and auto-start for followed users.
  - **`All` tab**: what is playing or recording, and followed or supported broadcasters who are live, across all platforms. Double-click a row to play it.
- **Comments only (Niconico)**: save a program's comments as `.comments.jsonl` without its video, live or from a timeshift. A timeshift's past comments are fetched in one go, so it takes seconds to minutes instead of the program's length. A daily rule saves the comments of anime screenings on official channels, by title.
- **Timeshift reservations (Niconico)**: reserve official programs, and anime screenings found by keyword and tag rules, and record them from their timeshift.
- **Niconico live games over the video**: when a game (Akashic) starts during a broadcast, it is laid over mpv's video automatically and closed when it ends. In Settings you can open it in a window of its own instead, or show it only when you press **Game**. The overlay is Windows only, and the video behind the game is hidden (black) while the game runs.
- **NicoJK-style comments and high-quality video**:
  - On Windows, comments are drawn on a **transparent Win32 overlay** in the NicoJK style for all three platforms (a GDI+ bitmap cached per comment, and only the changed rows cleared). For mpv you can switch back to mpv's own OSD in Settings; Linux and macOS use the OSD.
  - mpv runs with debanding (`--deband=yes`) and high-quality scalers (`ewa_lanczossharp` / `mitchell`). Font, size, and comment frame rate (1–240, 120 by default) can be set.
  - SVP (SmoothVideo Project) frame interpolation on Windows for all three platforms.
- **Safe login**: log in with a dedicated browser profile (Microsoft Edge, Google Chrome, Chromium, or Brave) or with OAuth loopback. Sessions and API keys are encrypted per user: DPAPI on Windows, AES-256-GCM with a per-user key on Linux and macOS.
- **Recording, schedules, and library (Niconico)**: a recording-only mode that does not open mpv, video (`.ts`) and comments (`.comments.jsonl`) saved side by side and played back in sync with seeking, and automatic schedules by program, user, channel, official keyword, or official tag.
- **Notifications and lists**:
  - Windows notifications show the program thumbnail, then the broadcaster's picture, then the app icon. Click a notification to start playing.
  - Click a column header in any list to sort it up or down.
  - Japanese or English UI, dark or light theme, UI scale (100–250%), saved window positions and sizes, settings export, import, and backup, NG filters, notification sounds and quiet hours, start at sign-in, and sleep prevention.

> Playback and recording share one limit of up to 16 tasks at a time. How many really run well depends on your computer, connection, and the stream format.

## What you need

The packages and this repository do not include **mpv**, **FFmpeg**, or **SVP**. Install them for your OS. They are found in the usual places, or you can pick them in Settings.

- **[mpv](https://mpv.io/installation/)**: needed for Niconico and TwitCasting playback and comments.
- **[MPC-BE](https://sourceforge.net/projects/mpcbe/)**: needed for Kick playback (Windows only).
- **[FFmpeg](https://ffmpeg.org/download.html)**: needed for some stream formats and for thumbnails and item images.
- **Microsoft Edge, Google Chrome, Chromium, or Brave**: used for browser login.
- **Microsoft Edge WebView2 Runtime** and **pywebview**: used for Niconico live games (pywebview is in `requirements.txt`).
- **SVP 4 / madVR** (optional, Windows only): SVP needs SVP itself and its mpv build or its MPC-BE filter.

| OS | Example install | Settings and data |
| :--- | :--- | :--- |
| **Windows** | Place `mpv.exe` and `ffmpeg.exe` from their official builds | `%APPDATA%\NicoLiveViewer` |
| **Linux (Ubuntu/Debian)** | `sudo apt install python3-venv python3-tk mpv ffmpeg` | `~/.config/NicoLiveViewer` |
| **macOS (Homebrew)** | `brew install mpv ffmpeg` | `~/Library/Application Support/NicoLiveViewer` |

## Starting the package

- **Windows**: extract the whole folder and open `NicoLiveViewer.exe` (the `_internal` folder must stay next to it).
- **Linux**: run `./NicoLiveViewer` in the extracted folder.
- **macOS**: open `NicoLiveViewer.app`.

The first time, press **Log in with browser** in the login window, finish logging in and two-step verification in the browser that opens, then close that browser window. Your session is saved encrypted.

Only one copy of the app runs at a time: starting it again brings the running one to the front.

## Running from source

You need Python 3 with Tkinter. The dependencies are in [requirements.txt](requirements.txt).

### Windows (PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe launch.py
```

### Linux / macOS (Bash / Zsh)

```bash
python3 -m venv .venv
./.venv/bin/pip install -r requirements.txt
./.venv/bin/python launch.py
```

### Tests

```powershell
# Windows (PowerShell)
$env:PYTHONPATH = 'src;tests'
.\.venv\Scripts\python.exe -m unittest discover -s tests
```

```bash
# Linux / macOS
PYTHONPATH=src:tests ./.venv/bin/python -m unittest discover -s tests
```

## Building the packages

- **Windows** (`dist/NicoLiveViewer/NicoLiveViewer.exe`):
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\build-public.ps1
  ```
- **Linux** (`dist/NicoLiveViewer/NicoLiveViewer`):
  ```bash
  bash ./build-linux.sh
  ```
- **macOS Universal 2** (`dist/NicoLiveViewer.app`, Intel and Apple Silicon in one bundle):
  ```bash
  # With a .venv made from python.org's universal2 Python, the .app holds
  # both arm64 and x86_64. On a single-architecture Python it builds natively.
  bash ./build-macos.sh
  ```

Pushing a `v*` tag, or running the **Build and Release** workflow by hand, builds all three packages on GitHub Actions and publishes them as a GitHub Release.

> The build scripts alone do not prepare the third-party license notices or the corresponding source needed to redistribute the packages. The app's source is under the [MIT License](LICENSE); for its dependencies and what to do when redistributing, see [THIRD_PARTY.md](THIRD_PARTY.md).

## Schedules and disclaimer

- The app does not poll programs or users. Playback and recording start when a **live-start push notification** arrives. Users and channels you schedule are also followed on your Niconico account (removing the schedule does not unfollow them on the site).
- Official keyword and tag searches run every day at 03:00 Japan time, and retry every hour after a failure. Nothing runs while notifications are off or expired, while the computer sleeps, or while the app is closed.
- This app is not an official product of Niconico, Kick, or TwitCasting. Use it only for broadcasts you are allowed to watch.
- For Kick and TwitCasting, the app covers live viewing, comments, and notifications. It does not record, and it does not cover archives or VODs, or subscriber-only, password-protected, or members-only streams. Syncing Niconico's web NG lists and official gift effects are not covered either.
