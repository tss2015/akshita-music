from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import io
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import weakref
from contextlib import contextmanager
from http.cookiejar import MozillaCookieJar
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, urlparse

try:
    import yt_dlp
except Exception as exc:  # pragma: no cover - guarded for CLI-only envs
    yt_dlp = None  # type: ignore[assignment]
    _YTDLP_IMPORT_ERROR: Exception | None = exc
else:
    _YTDLP_IMPORT_ERROR = None

from .queue import Track

log = logging.getLogger(__name__)

VALID_METHODS = ("auto", "stream", "download", "cli")
DEFAULT_AUDIO_FORMAT = "bestaudio/best"
DEFAULT_VIDEO_FORMAT = (
    "bestvideo[height<=720][vcodec!*=av01]+bestaudio/"
    "best[height<=720]/bestvideo*+bestaudio/best"
)
DEFAULT_STREAM_TTL_SECONDS = 1800
_IGNORED_CACHE_SUFFIXES = (
    ".part",
    ".ytdl",
    ".tmp",
    ".temp",
    ".json",
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".description",
)
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _normalize_media_type(media_type: str) -> str:
    mt = (media_type or "audio").strip().lower()
    if mt not in {"audio", "video"}:
        raise ValueError(f"Unsupported media_type: {media_type!r}")
    return mt


def _unwrap_entry(info: Any) -> dict[str, Any]:
    """Return the first concrete media entry from a yt-dlp info dict."""
    current = info
    while isinstance(current, dict) and "entries" in current:
        entries = current.get("entries") or []
        current = next((item for item in entries if item), None)
    if not isinstance(current, dict):
        raise RuntimeError("No media found")
    return current


def _is_live(info: dict[str, Any]) -> bool:
    return bool(info.get("is_live") or info.get("live_status") == "is_live")


def _parse_url_expiry(url: str) -> float | None:
    if not url:
        return None
    try:
        parsed = urlparse(url)
        values = parse_qs(parsed.query).get("expire")
        if values:
            return float(values[0])
    except (ValueError, TypeError):
        return None
    return None


def _compute_expiry(*urls: str) -> float:
    expiries = [exp for u in urls if (exp := _parse_url_expiry(u)) is not None]
    if expiries:
        return min(expiries)
    return time.time() + DEFAULT_STREAM_TTL_SECONDS


def _clean_headers(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or v is None:
            continue
        key = k.replace("\r", "").replace("\n", "").strip()
        val = str(v).replace("\r", "").replace("\n", "").strip()
        if key and val:
            cleaned[key] = val
    return cleaned


def _extract_streams(
    info: dict[str, Any], media_type: str
) -> tuple[str, str, dict[str, str], float]:
    """Extract (stream_url, audio_url, http_headers, expires_at) from yt-dlp info."""
    req_formats = [
        f
        for f in (info.get("requested_formats") or [])
        if isinstance(f, dict) and f.get("url")
    ]
    base_headers = _clean_headers(info.get("http_headers"))

    if req_formats:
        video_fmt = next(
            (f for f in req_formats if (f.get("vcodec") or "none") != "none"),
            None,
        )
        audio_only_fmt = next(
            (
                f
                for f in req_formats
                if (f.get("acodec") or "none") != "none"
                and (f.get("vcodec") or "none") == "none"
            ),
            None,
        )
        audio_fmt = audio_only_fmt or next(
            (f for f in req_formats if (f.get("acodec") or "none") != "none"),
            None,
        )

        if media_type == "audio":
            chosen = audio_fmt or req_formats[0]
            s_url = str(chosen["url"])
            headers = {**base_headers, **_clean_headers(chosen.get("http_headers"))}
            return s_url, "", headers, _compute_expiry(s_url)

        primary = video_fmt or req_formats[0]
        s_url = str(primary["url"])
        a_url = str(audio_fmt["url"]) if (audio_fmt and audio_fmt is not primary) else ""
        headers = {**base_headers, **_clean_headers(primary.get("http_headers"))}
        return s_url, a_url, headers, _compute_expiry(s_url, a_url)

    direct = info.get("url") or info.get("manifest_url")
    if isinstance(direct, str) and direct.strip():
        s_url = direct.strip()
        return s_url, "", base_headers, _compute_expiry(s_url)

    return "", "", base_headers, 0


def _sanitize_key(value: str) -> str:
    return _SAFE_NAME_RE.sub("_", value).strip("._") or "media"


def _reject_live_filter(info: dict[str, Any], *, incomplete: bool = False) -> str | None:
    if _is_live(info):
        return "Live streams cannot be downloaded"
    return None


_NETSCAPE_HEADERS = ("# netscape http cookie file", "# http cookie file")
_YT_AUTH_SID_NAMES = ("SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID")


class _YTDLPLogger:
    def debug(self, msg: str) -> None:
        if msg and not msg.startswith("[download]"):
            log.debug("yt-dlp: %s", msg)

    def info(self, msg: str) -> None:
        log.debug("yt-dlp: %s", msg)

    def warning(self, msg: str) -> None:
        if msg:
            log.warning("yt-dlp: %s", msg)

    def error(self, msg: str) -> None:
        if msg:
            log.error("yt-dlp: %s", msg)


def normalize_netscape_cookies(raw: str) -> str:
    """Clean BOM, CRLF, leading blank lines, and add a missing Netscape header when appropriate."""
    text = (raw or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    if not lines:
        return ""
    first = lines[0].strip()
    if first.startswith(("{", "[")):
        # Leave JSON untouched so validation reports a clear format error.
        return "\n".join(lines) + "\n"
    if not first.lower().startswith(_NETSCAPE_HEADERS):
        has_tab_row = any(
            ln.strip()
            and (not ln.lstrip().startswith("#") or ln.lstrip().lower().startswith("#httponly_"))
            and len(ln.split("\t")) == 7
            for ln in lines
        )
        if has_tab_row:
            lines.insert(0, "# Netscape HTTP Cookie File")
    return "\n".join(lines) + "\n"


def inspect_cookies_file(path: str | Path) -> dict[str, Any]:
    """Validate a Netscape cookies file without exposing any cookie values."""
    result: dict[str, Any] = {
        "configured": bool(str(path or "").strip()),
        "exists": False,
        "valid": False,
        "total": 0,
        "youtube": 0,
        "has_auth": False,
        "error": "",
    }
    if not result["configured"]:
        return result
    p = Path(path)
    if not p.is_file():
        result["error"] = "file not found"
        return result
    result["exists"] = True
    try:
        cleaned = normalize_netscape_cookies(p.read_text(encoding="utf-8", errors="replace"))
    except OSError as exc:
        result["error"] = f"unreadable ({type(exc).__name__})"
        return result
    if not cleaned.strip():
        result["error"] = "file is empty"
        return result
    first = cleaned.splitlines()[0].strip()
    if first.startswith(("{", "[")):
        result["error"] = "JSON format detected; export Netscape cookies.txt instead"
        return result

    tmp_path = None
    try:
        jar_cls = None
        if yt_dlp is not None:
            try:
                from yt_dlp.cookies import YoutubeDLCookieJar

                jar_cls = YoutubeDLCookieJar
            except Exception:
                jar_cls = None
        jar = (jar_cls or MozillaCookieJar)()
        with tempfile.NamedTemporaryFile(
            "w", suffix=".txt", encoding="utf-8", newline="\n", delete=False
        ) as tf:
            tmp_path = tf.name
            tf.write(cleaned)
        jar.load(tmp_path, ignore_discard=True, ignore_expires=True)
        cookies = list(jar)
        yt_names = {
            c.name
            for c in cookies
            if (c.domain or "").lower().lstrip(".") in {"youtube.com", "www.youtube.com", "music.youtube.com"}
        }
        has_login = "LOGIN_INFO" in yt_names
        has_sid = any(name in yt_names for name in _YT_AUTH_SID_NAMES)
        result["valid"] = True
        result["total"] = len(cookies)
        result["youtube"] = len(yt_names)
        result["has_auth"] = bool(has_login and has_sid)
        return result
    except Exception as exc:
        result["error"] = f"not a valid Netscape cookies file ({type(exc).__name__})"
        return result
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


class YTDLPResolver:
    VALID_METHODS = VALID_METHODS

    def __init__(
        self,
        *,
        method: str = "auto",
        cache_dir: str | Path = "cache",
        cookies_file: str = "",
        proxy: str = "",
        audio_format: str = "",
        video_format: str = "",
        timeout: int = 30,
        js_runtime: str = "",
        player_clients: str = "",
        max_concurrent: int = 4,
    ):
        normalized = (method or "auto").strip().lower()
        if normalized not in VALID_METHODS:
            raise ValueError(
                f"Invalid yt-dlp method {method!r}; expected one of {VALID_METHODS}"
            )
        self.method = normalized
        self.cache_dir = Path(cache_dir) if cache_dir else Path("cache")
        self.cookies_file = (cookies_file or "").strip()
        self.proxy = (proxy or "").strip()
        self.audio_format = (audio_format or "").strip() or DEFAULT_AUDIO_FORMAT
        self.video_format = (video_format or "").strip() or DEFAULT_VIDEO_FORMAT
        self.timeout = max(int(timeout or 30), 1)
        self.js_runtime = (js_runtime or "").strip()
        self.player_clients = (player_clients or "").strip()
        self.max_concurrent = max(int(max_concurrent or 1), 1)
        self.base: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "skip_download": True,
            "extract_flat": False,
        }
        self._semaphore = asyncio.Semaphore(self.max_concurrent)
        self._download_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._warned_missing_cookies = False

    @classmethod
    def from_config(cls, config: Any) -> "YTDLPResolver":
        return cls(
            method=getattr(config, "ytdlp_method", "auto"),
            cache_dir=getattr(config, "cache_dir", "cache"),
            cookies_file=getattr(config, "ytdlp_cookies_file", ""),
            proxy=getattr(config, "ytdlp_proxy", ""),
            audio_format=getattr(config, "ytdlp_audio_format", ""),
            video_format=getattr(config, "ytdlp_video_format", ""),
            timeout=getattr(config, "ytdlp_timeout", 30),
            js_runtime=getattr(config, "ytdlp_js_runtime", ""),
            player_clients=getattr(config, "ytdlp_player_clients", ""),
            max_concurrent=getattr(config, "max_resolutions", 4),
        )

    def _format_for(self, media_type: str) -> str:
        return self.video_format if media_type == "video" else self.audio_format

    def _resolved_cookies_file(self) -> str:
        if not self.cookies_file:
            return ""
        if Path(self.cookies_file).is_file():
            return self.cookies_file
        if not self._warned_missing_cookies:
            log.warning("YTDLP_COOKIES_FILE does not exist: %s", self.cookies_file)
            self._warned_missing_cookies = True
        return ""

    def _read_normalized_cookies(self) -> str:
        path = self._resolved_cookies_file()
        if not path:
            return ""
        try:
            raw = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            log.warning("Unable to read YTDLP_COOKIES_FILE (%s): %s", path, exc)
            return ""
        return normalize_netscape_cookies(raw)

    def cookie_status(self) -> dict[str, Any]:
        return inspect_cookies_file(self.cookies_file)

    @contextmanager
    def _temp_cookie_file(self) -> Iterator[str | None]:
        text = self._read_normalized_cookies()
        if not text:
            yield None
            return
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", suffix=".txt", encoding="utf-8", newline="\n", delete=False
            ) as tf:
                tmp_path = tf.name
                tf.write(text)
            os.chmod(tmp_path, 0o600)
            yield tmp_path
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _parse_js_runtimes(self) -> dict[str, dict[str, str]]:
        runtimes: dict[str, dict[str, str]] = {}
        if self.js_runtime:
            if self.js_runtime.lower() in {"none", "off", "false"}:
                return runtimes
            for item in self.js_runtime.split(","):
                part = item.strip()
                if not part:
                    continue
                name, _, binary_path = part.partition(":")
                key = name.strip().lower()
                if not key:
                    continue
                runtimes[key] = {"path": binary_path.strip()} if binary_path.strip() else {}
            return runtimes
        # yt-dlp only enables deno by default; auto-enable any installed JS
        # runtime so cookie-authenticated YouTube extraction works when only
        # Node (e.g. GitHub Actions ubuntu-latest) is installed.
        for candidate in ("deno", "node", "quickjs", "bun"):
            if shutil.which(candidate):
                runtimes[candidate] = {}
        return runtimes

    def active_js_runtimes(self) -> list[str]:
        return list(self._parse_js_runtimes().keys())

    def _parse_player_clients(self) -> list[str]:
        if not self.player_clients:
            return []
        return [c.strip() for c in self.player_clients.split(",") if c.strip()]

    def _build_opts(
        self,
        media_type: str,
        *,
        download: bool = False,
        extract_flat: bool | str = False,
        outtmpl: str | None = None,
    ) -> dict[str, Any]:
        opts: dict[str, Any] = dict(self.base)
        opts["no_warnings"] = False
        opts["logger"] = _YTDLPLogger()
        opts["format"] = self._format_for(media_type)
        opts["skip_download"] = not download
        opts["extract_flat"] = extract_flat
        opts["socket_timeout"] = min(self.timeout, 30)
        opts["geo_bypass"] = True
        opts["nocheckcertificate"] = False

        # Pass an in-memory copy so yt-dlp cannot overwrite or race on the
        # user's cookies.txt file across concurrent calls or transient errors.
        cookie_text = self._read_normalized_cookies()
        if cookie_text:
            opts["cookiefile"] = io.StringIO(cookie_text)
        if self.proxy:
            opts["proxy"] = self.proxy

        runtimes = self._parse_js_runtimes()
        if runtimes:
            opts["js_runtimes"] = runtimes

        clients = self._parse_player_clients()
        if clients:
            opts["extractor_args"] = {"youtube": {"player_client": clients}}

        if download:
            opts["overwrites"] = False
            opts["continuedl"] = True
            opts["match_filter"] = _reject_live_filter
            if media_type == "video":
                opts["merge_output_format"] = "mp4"
            if outtmpl:
                opts["outtmpl"] = outtmpl
        return opts

    def _cli_base_cmd(self) -> list[str]:
        sibling_name = "yt-dlp.exe" if sys.platform == "win32" else "yt-dlp"
        sibling = Path(sys.executable).parent / sibling_name
        if sibling.is_file() and os.access(sibling, os.X_OK):
            return [str(sibling)]
        if importlib.util.find_spec("yt_dlp") is not None:
            return [sys.executable, "-m", "yt_dlp"]
        binary = shutil.which("yt-dlp")
        if binary:
            return [binary]
        raise RuntimeError("yt-dlp is not installed")

    def _cli_common_args(
        self, media_type: str, *, cookie_path: str | None = None
    ) -> list[str]:
        args = [
            "--no-warnings",
            "--no-playlist",
            "--ignore-config",
            "--socket-timeout",
            str(min(self.timeout, 30)),
            "-f",
            self._format_for(media_type),
        ]
        cookies = cookie_path if cookie_path is not None else self._resolved_cookies_file()
        if cookies:
            args.extend(["--cookies", cookies])
        if self.proxy:
            args.extend(["--proxy", self.proxy])
        for name, cfg in self._parse_js_runtimes().items():
            rt_path = cfg.get("path", "")
            args.extend(["--js-runtimes", f"{name}:{rt_path}" if rt_path else name])
        clients = self._parse_player_clients()
        if clients:
            args.extend(["--extractor-args", f"youtube:player_client={','.join(clients)}"])
        return args

    async def _run_python_extract(
        self, target: str, opts: dict[str, Any], *, timeout: float | None = None
    ) -> dict[str, Any]:
        if yt_dlp is None:
            raise RuntimeError(f"yt-dlp Python module is not installed: {_YTDLP_IMPORT_ERROR}")

        def work() -> Any:
            with yt_dlp.YoutubeDL(opts) as ydl:
                return ydl.extract_info(target, download=False)

        async with self._semaphore:
            info = await asyncio.wait_for(
                asyncio.to_thread(work),
                timeout=timeout or self.timeout,
            )
        return _unwrap_entry(info)

    async def _run_python_extract_raw(
        self, target: str, opts: dict[str, Any]
    ) -> dict[str, Any]:
        if yt_dlp is None:
            raise RuntimeError(f"yt-dlp Python module is not installed: {_YTDLP_IMPORT_ERROR}")

        def work() -> Any:
            with yt_dlp.YoutubeDL(opts) as ydl:
                return ydl.extract_info(target, download=False)

        async with self._semaphore:
            info = await asyncio.wait_for(asyncio.to_thread(work), timeout=self.timeout)
        if not isinstance(info, dict):
            raise RuntimeError("No media found")
        return info

    async def _run_cli_json(
        self, target: str, media_type: str, *, extra_args: list[str] | None = None
    ) -> dict[str, Any]:
        with self._temp_cookie_file() as cookie_path:
            cmd = (
                self._cli_base_cmd()
                + self._cli_common_args(media_type, cookie_path=cookie_path or "")
                + ["-J"]
            )
            if extra_args:
                cmd.extend(extra_args)
            cmd.extend(["--", target])

            async with self._semaphore:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                try:
                    stdout, stderr = await asyncio.wait_for(
                        proc.communicate(), timeout=self.timeout
                    )
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.communicate()
                    raise RuntimeError("yt-dlp CLI timed out")

        if proc.returncode != 0:
            err_msg = stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"yt-dlp CLI failed ({proc.returncode}): {err_msg or 'unknown error'}")

        raw = stdout.decode("utf-8", errors="replace").strip()
        if not raw:
            raise RuntimeError("yt-dlp CLI returned empty output")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"yt-dlp CLI returned invalid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise RuntimeError("No media found")
        return data

    def _info_to_track(
        self,
        info: dict[str, Any],
        fallback_url: str,
        requester_id: int,
        requester_name: str,
        media_type: str,
    ) -> Track:
        source = (info.get("extractor_key") or info.get("extractor") or "youtube").lower()
        webpage_url = info.get("webpage_url") or info.get("original_url") or ""
        if not webpage_url and isinstance(info.get("url"), str) and info["url"].startswith(("http://", "https://")):
            webpage_url = info["url"]
        if not webpage_url and info.get("id") and "youtube" in source:
            webpage_url = f"https://www.youtube.com/watch?v={info['id']}"
        webpage_url = webpage_url or fallback_url

        stream_url, audio_url, headers, expires_at = _extract_streams(info, media_type)
        # Avoid storing a flat webpage URL as if it were a resolved direct stream URL.
        if stream_url == webpage_url and info.get("_type") in {"url", "url_transparent"}:
            stream_url = ""
            audio_url = ""
            expires_at = 0

        try:
            duration = float(info.get("duration") or 0)
        except (ValueError, TypeError):
            duration = 0.0

        return Track(
            title=str(info.get("title") or "Unknown"),
            url=str(webpage_url),
            duration=duration,
            artist=str(info.get("artist") or info.get("uploader") or info.get("channel") or ""),
            thumbnail=str(info.get("thumbnail") or ""),
            source=source,
            requester_id=requester_id,
            requester_name=requester_name,
            media_type=media_type,
            stream_url=stream_url,
            media_id=str(info.get("id") or ""),
            is_live=_is_live(info),
            audio_url=audio_url,
            http_headers=headers,
            stream_expires_at=expires_at,
        )

    def _apply_stream_info(self, track: Track, info: dict[str, Any]) -> Track:
        media_type = _normalize_media_type(track.media_type)
        stream_url, audio_url, headers, expires_at = _extract_streams(info, media_type)
        if not stream_url:
            raise RuntimeError("Could not extract playable stream URL")
        track.stream_url = stream_url
        track.audio_url = audio_url
        track.http_headers = headers
        track.stream_expires_at = expires_at
        track.is_live = track.is_live or _is_live(info)
        if not track.media_id and info.get("id"):
            track.media_id = str(info["id"])
        if not track.duration and info.get("duration"):
            try:
                track.duration = float(info["duration"])
            except (ValueError, TypeError):
                pass
        return track

    def _cache_subdir(self, media_type: str) -> Path:
        return self.cache_dir / ("video" if media_type == "video" else "audio")

    def _cache_prefix(self, track: Track) -> str:
        if track.media_id:
            return f"{_sanitize_key(track.source)}_{_sanitize_key(track.media_id)}"
        digest = hashlib.sha1(track.url.encode("utf-8")).hexdigest()[:16]
        return f"{_sanitize_key(track.source)}_{digest}"

    def _find_cached_file(self, track: Track) -> Path | None:
        if track.file_path:
            existing = Path(track.file_path)
            if existing.is_file() and existing.stat().st_size > 0:
                return existing
        subdir = self._cache_subdir(_normalize_media_type(track.media_type))
        if not subdir.is_dir():
            return None
        prefix = self._cache_prefix(track)
        candidates: list[Path] = []
        for path in subdir.glob(f"{prefix}.*"):
            if not path.is_file():
                continue
            name_lower = path.name.lower()
            if name_lower.endswith(_IGNORED_CACHE_SUFFIXES):
                continue
            try:
                if path.stat().st_size > 0:
                    candidates.append(path)
            except OSError:
                continue
        if not candidates:
            return None
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return candidates[0]

    @staticmethod
    def _has_fresh_stream(track: Track) -> bool:
        if not track.stream_url:
            return False
        if track.stream_expires_at and track.stream_expires_at <= time.time() + 30:
            return False
        return True

    async def search_or_url(
        self,
        query: str,
        requester_id: int = 0,
        requester_name: str = "",
        media_type: str = "audio",
    ) -> Track:
        cleaned = (query or "").strip()
        if not cleaned:
            raise ValueError("Media query cannot be empty")
        mt = _normalize_media_type(media_type)
        target = (
            cleaned
            if cleaned.startswith(("http://", "https://"))
            else f"ytsearch1:{cleaned}"
        )

        if self.method == "cli":
            raw = await self._run_cli_json(target, mt)
            info = _unwrap_entry(raw)
        elif self.method == "auto":
            opts = self._build_opts(mt, download=False)
            try:
                info = await self._run_python_extract(target, opts)
            except Exception as py_err:
                log.warning("yt-dlp Python extract failed (%s); falling back to CLI", py_err)
                try:
                    info = _unwrap_entry(await self._run_cli_json(target, mt))
                except Exception:
                    raise py_err
        else:
            opts = self._build_opts(mt, download=False)
            info = await self._run_python_extract(target, opts)

        return self._info_to_track(info, target, requester_id, requester_name, mt)

    async def search(
        self,
        query: str,
        limit: int = 5,
        requester_id: int = 0,
        requester_name: str = "",
        media_type: str = "audio",
    ) -> list[Track]:
        cleaned = (query or "").strip()
        if not cleaned:
            raise ValueError("Media query cannot be empty")
        mt = _normalize_media_type(media_type)
        count = max(1, min(int(limit or 5), 20))
        target = f"ytsearch{count}:{cleaned}"

        if self.method == "cli":
            data = await self._run_cli_json(target, mt, extra_args=["--flat-playlist"])
        else:
            opts = self._build_opts(mt, download=False, extract_flat="in_playlist")
            data = await self._run_python_extract_raw(target, opts)

        entries = data.get("entries") if isinstance(data.get("entries"), list) else [data]
        results: list[Track] = []
        for entry in entries:
            if isinstance(entry, dict):
                results.append(
                    self._info_to_track(entry, target, requester_id, requester_name, mt)
                )
        return results

    async def stream_url(self, track: Track) -> Track:
        mt = _normalize_media_type(track.media_type)
        opts = self._build_opts(mt, download=False)
        info = await self._run_python_extract(track.url, opts)
        return self._apply_stream_info(track, info)

    async def cli_stream_url(self, track: Track) -> Track:
        mt = _normalize_media_type(track.media_type)
        data = await self._run_cli_json(track.url, mt)
        info = _unwrap_entry(data)
        return self._apply_stream_info(track, info)

    async def _download_via_python(
        self, track: Track, mt: str, outtmpl: str
    ) -> Path | None:
        if yt_dlp is None:
            raise RuntimeError(f"yt-dlp Python module is not installed: {_YTDLP_IMPORT_ERROR}")
        opts = self._build_opts(mt, download=True, outtmpl=outtmpl)
        dl_timeout = max(self.timeout * 10, 300)

        def work() -> str | None:
            saw_live = False

            def _filter(info_dict: dict[str, Any], *, incomplete: bool = False) -> str | None:
                nonlocal saw_live
                if _is_live(info_dict):
                    saw_live = True
                    return "Live streams cannot be downloaded"
                return None

            opts["match_filter"] = _filter
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(track.url, download=True)
                if saw_live:
                    track.is_live = True
                    return None
                if info is None:
                    return None
                entry = _unwrap_entry(info)
                if _is_live(entry):
                    track.is_live = True
                    return None
                req_downloads = entry.get("requested_downloads") or []
                for item in req_downloads:
                    if isinstance(item, dict) and item.get("filepath"):
                        return str(item["filepath"])
                prepared = ydl.prepare_filename(entry)
                return str(prepared) if prepared else None

        async with self._semaphore:
            result = await asyncio.wait_for(asyncio.to_thread(work), timeout=dl_timeout)
        return Path(result) if result else None

    async def _download_via_cli(
        self, track: Track, mt: str, outtmpl: str
    ) -> Path | None:
        dl_timeout = max(self.timeout * 10, 300)
        with self._temp_cookie_file() as cookie_path:
            cmd = (
                self._cli_base_cmd()
                + self._cli_common_args(mt, cookie_path=cookie_path or "")
                + [
                    "--no-overwrites",
                    "--continue",
                    "--match-filter",
                    "!is_live",
                    "-o",
                    outtmpl,
                    "--print",
                    "after_move:filepath",
                ]
            )
            if mt == "video":
                cmd.extend(["--merge-output-format", "mp4"])
            cmd.extend(["--", track.url])

            async with self._semaphore:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                try:
                    stdout, stderr = await asyncio.wait_for(
                        proc.communicate(), timeout=dl_timeout
                    )
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.communicate()
                    raise RuntimeError("yt-dlp download timed out")

        if proc.returncode != 0:
            err_msg = stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"yt-dlp download failed ({proc.returncode}): {err_msg or 'unknown error'}")

        lines = [ln.strip() for ln in stdout.decode("utf-8", errors="replace").splitlines() if ln.strip()]
        return Path(lines[-1]) if lines else None

    async def download(self, track: Track, force: bool = False) -> Track:
        mt = _normalize_media_type(track.media_type)
        if track.is_live:
            log.info("Track %s is live; using stream URL instead of downloading", track.title)
            return await self.stream_url(track) if yt_dlp is not None else await self.cli_stream_url(track)

        subdir = self._cache_subdir(mt)
        subdir.mkdir(parents=True, exist_ok=True)
        prefix = self._cache_prefix(track)
        lock_key = f"{mt}:{prefix}"
        lock = self._download_locks.get(lock_key)
        if lock is None:
            lock = asyncio.Lock()
            self._download_locks[lock_key] = lock

        async with lock:
            if not force:
                cached = self._find_cached_file(track)
                if cached is not None:
                    try:
                        os.utime(cached, None)
                    except OSError:
                        pass
                    track.file_path = str(cached)
                    return track
            else:
                track.file_path = ""
                for old in subdir.glob(f"{prefix}.*"):
                    if old.is_file():
                        try:
                            old.unlink()
                        except OSError:
                            pass

            outtmpl = str(subdir / f"{prefix}.%(ext)s")
            if yt_dlp is not None and self.method != "cli":
                try:
                    downloaded = await self._download_via_python(track, mt, outtmpl)
                except Exception as py_err:
                    log.warning("yt-dlp Python download failed (%s); trying CLI", py_err)
                    try:
                        downloaded = await self._download_via_cli(track, mt, outtmpl)
                    except Exception:
                        raise py_err
            else:
                downloaded = await self._download_via_cli(track, mt, outtmpl)

            if track.is_live:
                return await self.stream_url(track) if yt_dlp is not None else await self.cli_stream_url(track)

            if downloaded is not None and downloaded.is_file() and downloaded.stat().st_size > 0:
                track.file_path = str(downloaded)
                return track

            cached = self._find_cached_file(track)
            if cached is not None:
                track.file_path = str(cached)
                return track

            raise RuntimeError("yt-dlp download did not produce a playable file")

    async def prepare(self, track: Track, force_refresh: bool = False) -> Track:
        """Prepare a track for playback according to the configured yt-dlp method."""
        if self.method == "download":
            if track.is_live:
                if not force_refresh and self._has_fresh_stream(track):
                    return track
                return await self.stream_url(track) if yt_dlp is not None else await self.cli_stream_url(track)
            return await self.download(track, force=force_refresh)

        if self.method == "stream":
            if not force_refresh and self._has_fresh_stream(track):
                return track
            return await self.stream_url(track)

        if self.method == "cli":
            if not force_refresh and self._has_fresh_stream(track):
                return track
            return await self.cli_stream_url(track)

        # method == "auto"
        if not force_refresh:
            cached = self._find_cached_file(track)
            if cached is not None:
                track.file_path = str(cached)
                return track
            if self._has_fresh_stream(track):
                return track

        errors: list[tuple[str, Exception]] = []
        for name, fn in (("stream", self.stream_url), ("cli", self.cli_stream_url)):
            try:
                return await fn(track)
            except Exception as exc:
                log.warning("yt-dlp %s method failed for %s: %s", name, track.url, exc)
                errors.append((name, exc))

        if not track.is_live:
            try:
                return await self.download(track, force=force_refresh)
            except Exception as exc:
                log.warning("yt-dlp download fallback failed for %s: %s", track.url, exc)
                errors.append(("download", exc))

        summary = "; ".join(f"{name}: {exc}" for name, exc in errors)
        last_exc = errors[-1][1] if errors else RuntimeError("No yt-dlp method available")
        raise RuntimeError(f"All yt-dlp methods failed ({summary})") from last_exc
