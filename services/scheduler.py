import asyncio
import logging

log = logging.getLogger(__name__)


class Scheduler:
    def __init__(self):
        self.tasks: list[asyncio.Task] = []

    def add(self, coro_factory, seconds: float):
        if seconds <= 0:
            raise ValueError("Scheduler interval must be positive")
        self.tasks.append(asyncio.create_task(self._loop(coro_factory, seconds)))

    async def _loop(self, f, seconds: float):
        while True:
            try:
                await f()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Scheduled job failed")
            await asyncio.sleep(seconds)

    async def stop(self):
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()
