from __future__ import annotations

import logging

from music.player import MediaPlayer
from music.queue import TrackQueue
from music.resolver import YTDLPResolver

from .locks import LockRegistry
from .player_registry import PlayerRegistry

log = logging.getLogger(__name__)


class PlayerState:
    def __init__(self, target_id, limit: int = 100):
        self.target_id = int(target_id)
        self.queue = TrackQueue(limit)
        self.mode = "audio"
        self.assistant: int | None = None
        self.current = None
        self.player: MediaPlayer | None = None
        self.paused = False


class PlayerSupervisor:
    def __init__(self, config, assistant_manager, repository, resolver=None):
        self.config = config
        self.assistant_manager = assistant_manager
        self.repo = repository
        self.registry = PlayerRegistry()
        self.locks = LockRegistry()
        self.resolver = resolver or YTDLPResolver.from_config(config)
        set_handlers = getattr(assistant_manager, "set_handlers", None)
        if callable(set_handlers):
            set_handlers(
                on_stream_end=self.handle_stream_end,
                on_call_closed=self.handle_call_closed,
            )

    def state(self, target_id) -> PlayerState:
        tid = int(target_id)
        p = self.registry.get(tid)
        if not p:
            p = PlayerState(tid, self.config.max_group_queue)
            self.registry.set(tid, p)
        return p

    def _choose_assistant(self, preferred: int | None):
        workers = getattr(self.assistant_manager, "workers", None)
        if preferred is not None and isinstance(workers, dict):
            worker = workers.get(preferred)
            if worker and worker.online and not worker.maintenance:
                return worker
        return self.assistant_manager.choose()

    async def _persist(self, p: PlayerState) -> None:
        if not getattr(self.config, "persist_queue", True):
            return
        payload = {"queue": p.queue.to_dict(), "mode": p.mode}
        if p.assistant is not None:
            payload["assistant"] = p.assistant
        if p.current is not None:
            payload["current"] = p.current.to_dict()
        await self.repo.save_player(p.target_id, payload)

    async def enqueue(self, target_id, query, user_id, user_name, video: bool = False):
        tid = int(target_id)
        p = self.state(tid)
        if len(p.queue) >= p.queue.limit:
            raise ValueError("Queue limit reached")

        # Resolve outside the per-chat lock so playback controls do not stall.
        track = await self.resolver.search_or_url(
            query, user_id, user_name, "video" if video else "audio"
        )
        async with self.locks.get(tid):
            p = self.state(tid)
            p.queue.add(track)
            await self._persist(p)
            return track

    async def _start_next_locked(self, p: PlayerState):
        track = p.queue.pop()
        if not track:
            if p.player is not None:
                try:
                    await p.player.stop(p.target_id)
                except Exception:
                    log.exception("Failed to leave voice chat %s", p.target_id)
            p.current = None
            p.player = None
            p.assistant = None
            p.paused = False
            await self._persist(p)
            return None

        assistant = self._choose_assistant(p.assistant)
        if not assistant:
            p.queue.items.insert(0, track)
            if p.player is not None:
                try:
                    await p.player.stop(p.target_id)
                except Exception:
                    log.exception("Failed to leave voice chat %s", p.target_id)
                p.player = None
            p.current = None
            p.assistant = None
            p.paused = False
            await self._persist(p)
            raise RuntimeError("No healthy assistant available")

        if p.player is not None and p.player.assistant is not assistant:
            try:
                await p.player.stop(p.target_id)
            except Exception:
                log.exception("Failed to detach previous assistant for %s", p.target_id)
            p.player = None

        was_active = p.player is not None
        player = p.player if was_active else MediaPlayer(assistant, self.resolver)
        p.assistant = assistant.index
        p.current = track
        p.mode = track.media_type
        p.player = player
        p.paused = False

        try:
            await player.start(p.target_id, track)
        except Exception:
            # Clear transient direct stream URLs so the next attempt re-resolves cleanly.
            track.stream_url = ""
            if hasattr(track, "audio_url"):
                track.audio_url = ""
            if hasattr(track, "stream_expires_at"):
                track.stream_expires_at = 0
            p.current = None
            p.paused = False
            if was_active:
                try:
                    await player.stop(p.target_id)
                except Exception:
                    log.exception("Failed to stop previous stream for %s", p.target_id)
            p.player = None
            p.assistant = None
            p.queue.items.insert(0, track)
            await self._persist(p)
            raise

        await self._persist(p)
        return track

    async def play_next(self, target_id):
        tid = int(target_id)
        async with self.locks.get(tid):
            p = self.state(tid)
            if p.current:
                return p.current
            return await self._start_next_locked(p)

    async def pause(self, target_id) -> bool:
        tid = int(target_id)
        async with self.locks.get(tid):
            p = self.state(tid)
            if p.player and p.current:
                await p.player.pause(tid)
                p.paused = True
                return True
            return False

    async def resume(self, target_id) -> bool:
        tid = int(target_id)
        async with self.locks.get(tid):
            p = self.state(tid)
            if p.player and p.current:
                await p.player.resume(tid)
                p.paused = False
                return True
            return False

    async def skip(self, target_id):
        tid = int(target_id)
        async with self.locks.get(tid):
            p = self.state(tid)
            p.current = None
            p.paused = False
            return await self._start_next_locked(p)

    async def shuffle(self, target_id) -> None:
        tid = int(target_id)
        async with self.locks.get(tid):
            p = self.state(tid)
            p.queue.shuffle_queue()
            await self._persist(p)

    async def clear(self, target_id) -> None:
        tid = int(target_id)
        async with self.locks.get(tid):
            p = self.state(tid)
            p.queue.clear()
            await self._persist(p)

    async def stop(self, target_id) -> None:
        tid = int(target_id)
        async with self.locks.get(tid):
            p = self.state(tid)
            if p.player:
                try:
                    await p.player.stop(tid)
                except Exception:
                    log.exception("Stop failed")
            p.current = None
            p.player = None
            p.assistant = None
            p.paused = False
            p.queue.clear()
            await self._persist(p)

    async def handle_stream_end(self, target_id, assistant_index: int):
        tid = int(target_id)
        async with self.locks.get(tid):
            p = self.registry.get(tid)
            if not p or p.current is None or p.assistant != assistant_index:
                return None
            finished = p.current
            if p.queue.repeat == "one":
                p.queue.items.insert(0, finished)
            elif p.queue.repeat == "all" and len(p.queue) < p.queue.limit:
                p.queue.add(finished)
            p.current = None
            p.paused = False
            try:
                return await self._start_next_locked(p)
            except Exception:
                log.exception("Auto-advance failed for %s", tid)
                return None

    async def handle_call_closed(self, target_id, assistant_index: int) -> None:
        tid = int(target_id)
        async with self.locks.get(tid):
            p = self.registry.get(tid)
            if not p or (p.assistant is not None and p.assistant != assistant_index):
                return
            p.current = None
            p.player = None
            p.assistant = None
            p.paused = False
            await self._persist(p)

    def snapshot(self) -> list[dict]:
        return [
            {
                "target_id": p.target_id,
                "queue": len(p.queue),
                "mode": p.mode,
                "assistant": p.assistant,
                "current": getattr(p.current, "title", None),
                "paused": p.paused,
            }
            for p in self.registry.all()
        ]
