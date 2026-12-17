<div align="center">

# 🎧 Akshita Music Bot

Akshita Music — Built with ❤️ by **The Secret Squad**

**Telegram Audio & Video Voice Chat Music Platform with Multi-Assistant Scaling, Configurable `yt-dlp` Extraction, Sudo Access Control, and a Web Admin Dashboard**

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![Telegram](https://img.shields.io/badge/Telegram-Kurigram%20%2B%20PyTgCalls-26A5E4?logo=telegram&logoColor=white)
![yt-dlp](https://img.shields.io/badge/yt--dlp-auto%20%7C%20stream%20%7C%20download%20%7C%20cli-FF0000?logo=youtube&logoColor=white)
![GitHub Actions](https://img.shields.io/badge/GitHub%20Actions-CI%20%26%20Autotask-2088FF?logo=githubactions&logoColor=white)

[Features](#-features) • [Commands](#-commands) • [Web Admin Dashboard](#-web-admin-dashboard) • [GitHub Autotask](#-run-via-github-autotask-workflowyml) • [VPS / Local Setup](#-local--ubuntu-vps-setup) • [yt-dlp Method](#-yt-dlp-method) • [Configuration](#-environment-variables)

</div>

---

## ✨ Features

- **Audio & Video VC Playback** — Play audio (`/play`) or video+audio (`/vdplay`) in Telegram group voice chats with per-chat locks, independent queues, seamless `/skip`, and automatic queue advancement.
- **Multi-Assistant Pool (1–6)** — Start with 1 required assistant session (`ASSISTANT_1_SESSION`) and scale up to 6 with health scoring and automatic fallback.
- **Flexible `yt-dlp` Method** — Choose `auto`, `stream`, `download`, or `cli` via `YTDLP_METHOD`, with split video+audio stream support, local cache reuse, live-stream fallback, cookies, proxy, JS runtime, and player client options.
- **Owner & Sudo Management** — Grant owner-level management access with `/addsudo <telegram_numeric_id>` (or via `SUDO_USERS` in env, or from the web panel). The primary `OWNER_ID` is always protected from removal.
- **Web Admin Control Panel** — Built-in `aiohttp` dashboard authenticated via `/panel` one-time login links (works on localhost, VPS IP, tunnels, or HTTPS) or Telegram Login Widget:
  - Live system metrics (CPU, RAM, disk, uptime), assistants, and active players with remote **Pause / Resume / Skip / Stop** controls.
  - **Connected Groups & Invite Links** — Automatically tracks joined/left groups, member counts, active tracks, and invite links (with one-click refresh, copy, per-group log filter, and leave-group controls).
  - **Log Group & Activity Logs** — Configure or test a Telegram log group, view its invite link/details, browse/filter stored group & playback logs, or tail `logs/akshita_music.log`.
  - **Sudo Users & Broadcast** — Add/remove sudo users and broadcast announcements to all connected groups.
- **SQLite Persistence** — Stores queues, stats, sudo users, tracked groups, log group settings, and event logs in `data/akshita_music.db` (WAL mode).
- **GitHub Actions CI & Autotask** — Includes `.github/workflows/workflow.yml` for automated testing on push/PR and scheduled/manual bot execution.

---

## 💬 Commands

### Playback Commands (Everyone)

| Command | Description |
| :--- | :--- |
| `/start` | Check bot status and quick usage |
| `/play <query or URL>` | Queue audio-only playback |
| `/vdplay <query or URL>` | Queue video + audio playback |
| `/nowplaying` | Show the currently playing track |
| `/queue` | Display upcoming tracks in the queue (up to 20) |
| `/pause` | Pause current playback |
| `/resume` | Resume paused playback |
| `/skip` | Skip to the next track seamlessly |
| `/shuffle` | Shuffle the current queue |
| `/clear` | Clear queued tracks |
| `/stop` | Stop playback, leave VC, and clear queue |

### Owner & Sudo Commands

Sudo users can run all owner-level management commands below (except removing `OWNER_ID`).

| Command | Description |
| :--- | :--- |
| `/addsudo <telegram_numeric_id>` | Add a sudo user (or reply to a user's message with `/addsudo`) |
| `/delsudo <telegram_numeric_id>` | Remove a sudo user (alias: `/rmsudo`, or reply to a user) |
| `/sudolist` | List the primary owner and all sudo users |
| `/panel` | Generate a private, single-use 5-minute web dashboard login link (aliases: `/web`, `/dashboard`) |
| `/setlog [chat_id \| off]` | Set the Telegram log group (omit ID inside a group to use that group; `off` disables) |
| `/groups` | Show a summary of connected groups and stored invite links |
| `/broadcast <message>` | Broadcast a message to all connected groups |

> **Security note:** If you run `/panel` inside a group chat, Akshita Music Bot sends the private login link to your **DM** so the one-time token is never exposed publicly. Start the bot in DM once (`/start`) first.

---

## 🌐 Web Admin Dashboard

The web panel runs on `WEB_HOST:WEB_PORT` (default `http://127.0.0.1:8080/`).

### Signing In (Owner & Sudo Users)

1. **One-time `/panel` link (recommended for quick setup):**
   - Set `WEB_BASE_URL` in `.env` (or GitHub Variables) to your server URL (e.g. `https://bot.example.com` or `http://YOUR_VPS_IP:8080`).
   - Send `/panel` to the bot from the owner account or any sudo user added via `/addsudo <telegram_numeric_id>`.
   - Click the single-use link (valid for 5 minutes) or paste the token into the login form at `/`.
2. **Telegram Login Widget (optional, HTTPS only):**
   - Register your domain with `@BotFather` (`/setdomain`) and set `BOT_USERNAME` (or let the bot detect it automatically).
   - Over HTTPS on a public domain, the Telegram Login button appears automatically and accepts both `OWNER_ID` and sudo users.

### Invite Link Permissions

- **Public groups / channels** automatically receive `https://t.me/<username>`.
- **Private groups** require the bot to be an **administrator with "Invite Users via Link"** permission so it can fetch an existing link or create one via `↻ Refresh` in the **Connected Groups** tab.

### Public vs. Protected Endpoints

- `GET /health` — Lightweight JSON health check (`status`, `name`, `bot`, `assistants`, `active_players`).
- `GET /` — Serves the dashboard (shows the login screen until signed in).
- `/api/admin/*` — Strictly protected by an `HttpOnly`, `SameSite=Lax` HMAC-signed session cookie + live owner/sudo role check on every request (revoking a sudo user immediately blocks access) + same-origin CSRF checks on mutating requests.

---

## 🤖 Run via GitHub Autotask (`workflow.yml`)

The included workflow at **`.github/workflows/workflow.yml`** has two jobs:

1. **`test` (CI — no secrets required):** Runs automatically on every `push` and `pull_request` (and manually with `mode: test` or `preflight`). Installs FFmpeg and Python dependencies, compiles all modules, runs `scripts/preflight.py`, and executes `pytest`.
2. **`run` (Autotask):** Runs automatically on a **5-hour schedule** (`0 */5 * * *` on the default branch `main`) and manually via **Run workflow** (`mode: run`).
   - Runs the bot for up to **290 minutes** (configurable 1–330 minutes) and sends `SIGTERM` for a clean graceful shutdown before GitHub's 6-hour limit.
   - Uses job-level `concurrency` (`cancel-in-progress: true`) so a new cycle cancels any prior instance and prevents Telegram session conflicts.
   - Persists `data/` (sudo users, connected groups, invite links, event logs, queues) between runs using `actions/cache`.
   - If required secrets are not added yet, scheduled runs skip cleanly instead of spamming failure emails.

### Step 1 — Add GitHub Secrets

Open your repository on GitHub → **Settings → Secrets and variables → Actions → Secrets → New repository secret**:

| Secret | Required | Description |
| :--- | :---: | :--- |
| `API_ID` | Yes | Telegram API ID from [my.telegram.org](https://my.telegram.org) |
| `API_HASH` | Yes | Telegram API Hash from [my.telegram.org](https://my.telegram.org) |
| `BOT_TOKEN` | Yes | Bot token from [@BotFather](https://t.me/BotFather) |
| `OWNER_ID` | Yes | Primary owner's numeric Telegram user ID |
| `ASSISTANT_1_SESSION` | Yes | Pyrogram/Kurigram session string for Assistant 1 |
| `ASSISTANT_2_SESSION` … `ASSISTANT_6_SESSION` | No | Optional extra assistant session strings |
| `YTDLP_COOKIES` | No | Optional Netscape `cookies.txt` content for `yt-dlp` (normalized, validated, written with `0600` to `temp/cookies.txt`, and deleted after exit). You can also use `YTDLP_COOKIES_B64` (base64-encoded `cookies.txt`) to avoid clipboard tab/newline changes. |
| `YTDLP_PROXY` | No | Optional proxy URL for `yt-dlp` |
| `WEB_SESSION_SECRET` | No | Optional random secret for signing dashboard session cookies |
| `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET` | No | Optional Spotify credentials |

### Step 2 — Optional Repository Variables

Under **Settings → Secrets and variables → Actions → Variables**:

| Variable | Example | Description |
| :--- | :--- | :--- |
| `LOG_GROUP_ID` | `-1001234567890` | Numeric Telegram ID of your log group |
| `SUDO_USERS` | `123456789,987654321` | Comma/space-separated pre-configured sudo user IDs |
| `BOT_USERNAME` | `AkshitaMusicBot` | Bot username (without `@`) |
| `WEB_BASE_URL` | `https://bot.example.com` | Public URL used in `/panel` links |
| `YTDLP_METHOD` | `auto` | `auto`, `stream`, `download`, or `cli` |
| `YTDLP_JS_RUNTIME` | `node` | Optional JS runtime for `yt-dlp` YouTube extraction |
| `YTDLP_TIMEOUT` | `30` | Extraction timeout in seconds |
| `LOG_LEVEL` | `INFO` | Logging verbosity (`INFO`, `DEBUG`, `WARNING`) |

### Step 3 — Enable & Run

1. Merge `.github/workflows/workflow.yml` into your **default branch (`main`)** (GitHub only triggers `schedule` cron runs on the default branch).
2. Open the **Actions** tab → **Akshita Music Bot** → **Run workflow** to start immediately (choose `mode: run` and optional `duration_minutes`).

> **Important GitHub-hosted runner limits:**
> - GitHub Actions limits each job to **6 hours**, may pause scheduled workflows after **60 days** of repository inactivity, and runs on ephemeral VMs with **no public inbound port** (so the web panel binds to `127.0.0.1:8080` and isn't directly reachable from the internet unless exposed or hosted on a VPS / self-hosted runner).
> - For permanent 24/7 hosting and direct public access to the web admin dashboard, deploy on a single Ubuntu VPS (below) or a self-hosted runner, and keep your usage within GitHub's Terms of Service and Actions minute quotas.

---

## 🖥 Local / Ubuntu VPS Setup

### Minimum Requirements

- Ubuntu VPS (or Linux/macOS with Python 3.11+)
- `ffmpeg` (includes `ffprobe`)
- Optional `node` or `deno` JS runtime for YouTube `yt-dlp` extraction
- Telegram `API_ID`, `API_HASH`, `BOT_TOKEN`, `OWNER_ID`, and `ASSISTANT_1_SESSION`

### Quick Start

```bash
sudo apt update
sudo apt install -y ffmpeg python3.11 python3.11-venv git
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
nano .env
python scripts/preflight.py
python bot.py
```

### Run as a `systemd` Service

```bash
sudo mkdir -p /opt/akshita-music
# Copy/clone the repository into /opt/akshita-music and create .env + .venv
sudo chmod 600 /opt/akshita-music/.env
sudo cp /opt/akshita-music/systemd/akshita-music.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now akshita-music
sudo systemctl status akshita-music
```

> Adjust `User=akshita` in `systemd/akshita-music.service` to match your VPS user account.

---

## 🎬 `yt-dlp` Method

Set `YTDLP_METHOD` in `.env` (default `auto`):

| Mode | Behavior |
| :--- | :--- |
| `auto` | Reuses cached files or fresh stream URLs → tries Python `yt-dlp` streaming → falls back to `yt-dlp` CLI → downloads non-live tracks to `cache/` |
| `stream` | Extracts direct stream URL(s) (including split video + audio streams) using the `yt-dlp` Python library |
| `download` | Downloads non-live tracks to `cache/audio/` or `cache/video/` with per-track locking and cache reuse (live streams automatically fall back to `stream`) |
| `cli` | Runs the `yt-dlp` CLI (or `python -m yt_dlp`) in a subprocess with timeout cleanup |

Optional settings: `YTDLP_COOKIES_FILE`, `YTDLP_PROXY`, `YTDLP_AUDIO_FORMAT`, `YTDLP_VIDEO_FORMAT`, `YTDLP_TIMEOUT`, `YTDLP_JS_RUNTIME`, and `YTDLP_PLAYER_CLIENTS`.

---

## ⚙️ Environment Variables

See [`.env.example`](.env.example) for the complete template.

| Variable | Default | Description |
| :--- | :--- | :--- |
| `API_ID`, `API_HASH`, `BOT_TOKEN` | *(required)* | Telegram API & bot credentials |
| `OWNER_ID` | *(required)* | Primary owner numeric Telegram user ID |
| `ASSISTANT_1_SESSION` | *(required)* | Session string for Assistant 1 (`2`–`6` optional) |
| `BOT_USERNAME` | `""` | Optional bot username for Telegram Login Widget |
| `SUDO_USERS` | `""` | Optional comma/space-separated sudo user numeric IDs |
| `LOG_GROUP_ID` | `0` | Optional numeric Telegram ID for the log group (`0` = off) |
| `WEB_HOST` / `WEB_PORT` | `0.0.0.0` / `8080` | Web dashboard bind address and port |
| `WEB_BASE_URL` | `http://127.0.0.1:8080` | External URL used when generating `/panel` login links |
| `WEB_SESSION_SECRET` | *(derived)* | Optional secret key for signing web session cookies |
| `DATABASE_URL` | `sqlite:///data/akshita_music.db` | SQLite database path |
| `CACHE_DIR` | `cache` | Local media cache directory |
| `CACHE_MAX_GB` / `MIN_FREE_DISK_GB` | `500` / `100` | Cache size cap and minimum free disk threshold |
| `PERSIST_QUEUE` | `true` | Persist player queues to SQLite |
| `LOG_LEVEL` | `INFO` | Python log level |
| `MAX_GROUP_QUEUE` | `100` | Max tracks queued per chat |
| `MAX_RESOLUTIONS` | `4` | Concurrent `yt-dlp` extraction limit |
| `MAX_VIDEO_SESSIONS` | `3` | Max video session setting |
| `YTDLP_METHOD` | `auto` | `auto`, `stream`, `download`, or `cli` |

---

## 📁 Project Structure

```text
akshita-music/
├── .github/workflows/workflow.yml   # CI checks & scheduled/manual GitHub Autotask
├── assistants/worker.py             # Pyrogram + PyTgCalls assistant worker
├── core/                            # Assistant manager, locks, registry, player supervisor
├── database/                        # Async SQLite wrapper & repository (queues, sudo, groups, logs)
├── music/                           # Track/queue models, yt-dlp resolver, MediaPlayer
├── services/                        # Admin/sudo/log service, broadcast, cleanup, monitor, stats
├── telegram/                        # Command handlers (playback + owner/sudo) & callbacks
├── web/                             # aiohttp API, auth/session signing & admin dashboard UI
├── scripts/preflight.py             # Import & runtime binary check
├── systemd/akshita-music.service    # Ubuntu systemd service unit
├── tests/test_core.py               # Automated unit tests (pytest)
├── bot.py                           # Main async entrypoint
├── config.py                        # Environment configuration loader & validator
└── logging_setup.py                 # Console & file logging (logs/akshita_music.log)
```

---

## 🧪 Testing & Verification

```bash
python scripts/preflight.py
pytest -v
```

### PyTgCalls / Kurigram Note

PyTgCalls media bindings are isolated in `music/player.py` and assistant lifecycle hooks in `assistants/worker.py`. If you encounter cross-DC `CALL_MIGRATE_` errors (`Session`/`Auth` missing `server_address`/`port`) with `py-tgcalls 3.0.1` + `kurigram 2.2.28`, pin `kurigram` to a matching earlier release or upgrade `py-tgcalls` when a newer version is available.

### Production Hardening

1. Put an HTTPS reverse proxy (Nginx/Caddy) in front of the web dashboard and set `WEB_BASE_URL=https://your-domain`.
2. Keep `.env` restricted (`chmod 600 .env`) and never commit tokens, hashes, cookies, or session strings.
3. Configure firewall rules (SSH + HTTPS), SSH keys, fail2ban, and periodic backups of `data/`.
4. **Upgrading from the previous `TSS Music` name:** if you have an existing `data/tss_music.db`, rename it to `data/akshita_music.db` (or set `DATABASE_URL=sqlite:///data/tss_music.db` in `.env`). New columns/tables (`groups`, `event_logs`, and `admins` metadata) migrate automatically on startup.

---

<div align="center">

🎧 Akshita Music — Built with ❤️ by **The Secret Squad**

</div>
