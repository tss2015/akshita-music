from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

YTDLP_METHODS = ("auto", "stream", "download", "cli")


def _str(name: str, default: str = "") -> str:
    raw = os.getenv(name)
    if raw is None:
        return default
    stripped = raw.strip()
    return stripped if stripped else default


def _int(name: str, default: int = 0) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _int_list(name: str) -> list[int]:
    raw = os.getenv(name)
    if not raw or not raw.strip():
        return []
    result: list[int] = []
    seen: set[int] = set()
    for token in re.split(r"[\s,;]+", raw.strip()):
        if not token:
            continue
        try:
            value = int(token)
        except ValueError:
            continue
        if value > 0 and value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(slots=True)
class Config:
    api_id: int
    api_hash: str
    bot_token: str
    owner_id: int
    assistant_sessions: list[str] = field(default_factory=list)
    web_host: str = "0.0.0.0"
    web_port: int = 8080
    web_base_url: str = "http://127.0.0.1:8080"
    database_url: str = "sqlite:///data/akshita_music.db"
    cache_dir: Path = Path("cache")
    cache_max_gb: int = 500
    min_free_disk_gb: int = 100
    persist_queue: bool = True
    log_level: str = "INFO"
    requests_per_user_minute: int = 5
    max_group_queue: int = 100
    max_resolutions: int = 4
    max_video_sessions: int = 3
    auto_dj_default: bool = False
    spotify_client_id: str = ""
    spotify_client_secret: str = ""
    ytdlp_method: str = "auto"
    ytdlp_cookies_file: str = ""
    ytdlp_proxy: str = ""
    ytdlp_audio_format: str = ""
    ytdlp_video_format: str = ""
    ytdlp_timeout: int = 30
    ytdlp_js_runtime: str = ""
    ytdlp_player_clients: str = ""
    log_group_id: int = 0
    sudo_users: list[int] = field(default_factory=list)
    web_session_secret: str = ""
    bot_username: str = ""

    @classmethod
    def from_env(cls) -> "Config":
        sessions = [_str(f"ASSISTANT_{i}_SESSION") for i in range(1, 7)]
        return cls(
            api_id=_int("API_ID"),
            api_hash=_str("API_HASH"),
            bot_token=_str("BOT_TOKEN"),
            owner_id=_int("OWNER_ID"),
            assistant_sessions=sessions,
            web_host=_str("WEB_HOST", "0.0.0.0"),
            web_port=_int("WEB_PORT", 8080),
            web_base_url=_str("WEB_BASE_URL", "http://127.0.0.1:8080").rstrip("/"),
            database_url=_str("DATABASE_URL", "sqlite:///data/akshita_music.db"),
            cache_dir=Path(_str("CACHE_DIR", "cache")),
            cache_max_gb=_int("CACHE_MAX_GB", 500),
            min_free_disk_gb=_int("MIN_FREE_DISK_GB", 100),
            persist_queue=_bool("PERSIST_QUEUE", True),
            log_level=_str("LOG_LEVEL", "INFO"),
            requests_per_user_minute=_int("REQUESTS_PER_USER_MINUTE", 5),
            max_group_queue=_int("MAX_GROUP_QUEUE", 100),
            max_resolutions=_int("MAX_RESOLUTIONS", 4),
            max_video_sessions=_int("MAX_VIDEO_SESSIONS", 3),
            auto_dj_default=_bool("AUTO_DJ_DEFAULT", False),
            spotify_client_id=_str("SPOTIFY_CLIENT_ID"),
            spotify_client_secret=_str("SPOTIFY_CLIENT_SECRET"),
            ytdlp_method=_str("YTDLP_METHOD", "auto").lower(),
            ytdlp_cookies_file=_str("YTDLP_COOKIES_FILE"),
            ytdlp_proxy=_str("YTDLP_PROXY"),
            ytdlp_audio_format=_str("YTDLP_AUDIO_FORMAT"),
            ytdlp_video_format=_str("YTDLP_VIDEO_FORMAT"),
            ytdlp_timeout=_int("YTDLP_TIMEOUT", 30),
            ytdlp_js_runtime=_str("YTDLP_JS_RUNTIME"),
            ytdlp_player_clients=_str("YTDLP_PLAYER_CLIENTS"),
            log_group_id=_int("LOG_GROUP_ID", 0),
            sudo_users=_int_list("SUDO_USERS"),
            web_session_secret=_str("WEB_SESSION_SECRET"),
            bot_username=_str("BOT_USERNAME").lstrip("@"),
        )

    def validate(self) -> list[str]:
        errors: list[str] = []
        if not self.api_id:
            errors.append("API_ID is missing")
        if not self.api_hash:
            errors.append("API_HASH is missing")
        if not self.bot_token:
            errors.append("BOT_TOKEN is missing")
        if not self.owner_id:
            errors.append("OWNER_ID is missing")
        if not self.assistant_sessions or not self.assistant_sessions[0]:
            errors.append("ASSISTANT_1_SESSION is missing")
        if not (1 <= self.web_port <= 65535):
            errors.append("WEB_PORT must be between 1 and 65535")
        if self.ytdlp_method.strip().lower() not in YTDLP_METHODS:
            errors.append(
                f"YTDLP_METHOD must be one of: {', '.join(YTDLP_METHODS)}"
            )
        if self.ytdlp_timeout <= 0:
            errors.append("YTDLP_TIMEOUT must be greater than 0")
        return errors

    def ensure_dirs(self) -> None:
        cache_dir = Path(self.cache_dir) if self.cache_dir else Path("cache")
        for p in [
            Path("data"),
            Path("logs"),
            Path("backups"),
            Path("sessions"),
            Path("temp"),
            cache_dir,
            cache_dir / "audio",
            cache_dir / "video",
            cache_dir / "thumbnails",
            cache_dir / "metadata",
        ]:
            p.mkdir(parents=True, exist_ok=True)
