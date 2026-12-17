from __future__ import annotations

import logging
from pathlib import Path

from pytgcalls.types import AudioQuality, MediaStream, VideoQuality

log = logging.getLogger(__name__)

# Ordered with User-Agent last because py-tgcalls emits repeated -headers args
# and FFmpeg retains the last one.
_FORWARDED_HEADERS = ("authorization", "cookie", "referer", "user-agent")


class MediaPlayer:
    def __init__(self, assistant, resolver):
        self.assistant = assistant
        self.resolver = resolver
        self.current = None
        self.paused = False

    @staticmethod
    def _headers(track, is_local: bool) -> dict[str, str] | None:
        raw = getattr(track, "http_headers", None)
        if is_local or not isinstance(raw, dict) or not raw:
            return None
        lowered = {
            str(k).strip().lower(): (str(k).strip(), str(v).replace("\r", "").replace("\n", "").strip())
            for k, v in raw.items()
            if isinstance(k, str) and v is not None
        }
        selected: dict[str, str] = {}
        for key in _FORWARDED_HEADERS:
            if key in lowered and lowered[key][1]:
                orig_key, val = lowered[key]
                selected[orig_key] = val
        return selected or None

    def stream(self, track):
        file_path = getattr(track, "file_path", "") or ""
        local_path = Path(file_path) if file_path else None
        is_local = bool(local_path and local_path.is_file() and local_path.stat().st_size > 0)
        source = file_path if is_local else (track.stream_url or track.url)
        if not source:
            raise RuntimeError("Track has no playable media source")
        headers = self._headers(track, is_local)

        if track.media_type == "video":
            audio_path = None if is_local else (getattr(track, "audio_url", "") or None)
            return MediaStream(
                source,
                AudioQuality.HIGH,
                VideoQuality.HD_720p,
                audio_path=audio_path,
                headers=headers,
            )
        return MediaStream(
            source,
            AudioQuality.HIGH,
            VideoQuality.HD_720p,
            video_flags=MediaStream.Flags.IGNORE,
            headers=headers,
        )

    async def start(self, chat_id, track):
        prepare = getattr(self.resolver, "prepare", None)
        if callable(prepare):
            await prepare(track)
        elif not track.stream_url:
            await self.resolver.stream_url(track)
        await self.assistant.play(chat_id, self.stream(track))
        self.current = track
        self.paused = False

    async def pause(self, chat_id):
        await self.assistant.pause(chat_id)
        self.paused = True

    async def resume(self, chat_id):
        await self.assistant.resume(chat_id)
        self.paused = False

    async def stop(self, chat_id):
        await self.assistant.leave(chat_id)
        self.current = None
        self.paused = False
