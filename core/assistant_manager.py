from __future__ import annotations

import asyncio
import logging

from assistants.worker import AssistantWorker

log = logging.getLogger(__name__)


class AssistantManager:
    def __init__(self, config):
        self.config = config
        self.workers: dict[int, AssistantWorker] = {}
        self.lock = asyncio.Lock()
        self._on_stream_end = None
        self._on_call_closed = None

    def set_handlers(self, on_stream_end=None, on_call_closed=None) -> None:
        self._on_stream_end = on_stream_end
        self._on_call_closed = on_call_closed
        for worker in self.workers.values():
            worker.set_handlers(
                on_stream_end=on_stream_end,
                on_call_closed=on_call_closed,
            )

    def get(self, index: int | None) -> AssistantWorker | None:
        if index is None:
            return None
        return self.workers.get(index)

    async def start(self) -> None:
        for i, session in enumerate(self.config.assistant_sessions, 1):
            if not session:
                continue
            worker = AssistantWorker(
                i,
                session,
                self.config.api_id,
                self.config.api_hash,
                on_stream_end=self._on_stream_end,
                on_call_closed=self._on_call_closed,
            )
            self.workers[i] = worker
            try:
                await worker.start()
            except Exception:
                log.exception("Assistant %s failed to start", i)

    async def stop(self) -> None:
        await asyncio.gather(
            *(w.stop() for w in self.workers.values()),
            return_exceptions=True,
        )

    def choose(self, exclude=None, preferred=None):
        if preferred is not None and preferred != exclude:
            worker = self.workers.get(preferred)
            if worker and worker.online and not worker.maintenance:
                return worker
        candidates = [
            w
            for w in self.workers.values()
            if w.online and not w.maintenance and w.index != exclude
        ]
        return min(candidates, key=lambda x: x.score(), default=None)

    def snapshot(self) -> list[dict]:
        return [
            {
                "id": w.index,
                "online": w.online,
                "voice_chats": w.voice_chats,
                "errors": w.errors,
                "score": w.score(),
            }
            for w in self.workers.values()
        ]
