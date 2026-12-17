from __future__ import annotations

import inspect
import logging
import time

try:
    from pyrogram import Client
except Exception as exc:
    Client = None  # type: ignore[assignment]
    _CLIENT_IMPORT_ERROR: Exception | None = exc
else:
    _CLIENT_IMPORT_ERROR = None

try:
    from pytgcalls import PyTgCalls
    from pytgcalls.types import ChatUpdate, StreamEnded
except Exception as exc:
    PyTgCalls = None  # type: ignore[assignment]
    ChatUpdate = None  # type: ignore[assignment]
    StreamEnded = None  # type: ignore[assignment]
    _PYTGCALLS_IMPORT_ERROR: Exception | None = exc
else:
    _PYTGCALLS_IMPORT_ERROR = None

log = logging.getLogger(__name__)

_BENIGN_LEAVE_ERROR_NAMES = {"NotInCallError", "NoActiveGroupCall", "GroupcallInvalid"}


async def maybe_await(value):
    return await value if inspect.isawaitable(value) else value


class AssistantWorker:
    def __init__(
        self,
        index,
        session,
        api_id,
        api_hash,
        on_stream_end=None,
        on_call_closed=None,
    ):
        self.index = index
        self.session = session
        self.api_id = api_id
        self.api_hash = api_hash
        self.client = None
        self.calls = None
        self.online = False
        self.errors = 0
        self.active_chats: set[int] = set()
        self.last_heartbeat = 0.0
        self.maintenance = False
        self._on_stream_end = on_stream_end
        self._on_call_closed = on_call_closed

    @property
    def voice_chats(self) -> int:
        return len(self.active_chats)

    @voice_chats.setter
    def voice_chats(self, value: int) -> None:
        # Backward compatibility if external callers assign 0 to reset.
        if not value:
            self.active_chats.clear()

    def set_handlers(self, on_stream_end=None, on_call_closed=None) -> None:
        self._on_stream_end = on_stream_end
        self._on_call_closed = on_call_closed

    def _bind_call_handlers(self, calls) -> None:
        on_update = getattr(calls, "on_update", None)
        if not callable(on_update):
            return

        @on_update()
        async def _handle_update(_, update):
            try:
                if StreamEnded is not None and isinstance(update, StreamEnded):
                    stream_type = getattr(update, "stream_type", None)
                    type_cls = getattr(StreamEnded, "Type", None)
                    if (
                        stream_type is not None
                        and type_cls is not None
                        and hasattr(type_cls, "VIDEO")
                        and hasattr(type_cls, "AUDIO")
                        and stream_type == type_cls.VIDEO
                    ):
                        # Video tracks emit both AUDIO and VIDEO end events; advance once on AUDIO.
                        return
                    if self._on_stream_end is not None:
                        await maybe_await(self._on_stream_end(int(update.chat_id), self.index))
                elif ChatUpdate is not None and isinstance(update, ChatUpdate):
                    status = getattr(update, "status", None)
                    status_cls = getattr(ChatUpdate, "Status", None)
                    left_mask = getattr(status_cls, "LEFT_CALL", None)
                    if left_mask is None and status_cls is not None:
                        for attr in (
                            "KICKED",
                            "LEFT_GROUP",
                            "CLOSED_VOICE_CHAT",
                            "DISCARDED_CALL",
                            "BUSY_CALL",
                        ):
                            val = getattr(status_cls, attr, None)
                            if val is not None:
                                left_mask = val if left_mask is None else (left_mask | val)
                    if status is not None and left_mask is not None and (status & left_mask):
                        self.active_chats.discard(int(update.chat_id))
                        if self._on_call_closed is not None:
                            await maybe_await(self._on_call_closed(int(update.chat_id), self.index))
            except Exception:
                log.exception("Assistant %s update handler failed", self.index)

    async def start(self) -> bool:
        if not self.session:
            return False
        if Client is None:
            raise RuntimeError(f"kurigram is not installed: {_CLIENT_IMPORT_ERROR}")
        if PyTgCalls is None:
            raise RuntimeError(f"py-tgcalls is not installed: {_PYTGCALLS_IMPORT_ERROR}")

        client = Client(
            f"assistant_{self.index}",
            api_id=self.api_id,
            api_hash=self.api_hash,
            session_string=self.session,
            in_memory=True,
            workdir="sessions",
        )
        try:
            await maybe_await(client.start())
            calls = PyTgCalls(client)
            self._bind_call_handlers(calls)
            await maybe_await(calls.start())
        except Exception:
            self.online = False
            self.calls = None
            self.client = None
            try:
                await maybe_await(client.stop())
            except Exception:
                pass
            raise

        self.client = client
        self.calls = calls
        self.online = True
        self.last_heartbeat = time.time()
        return True

    async def stop(self) -> None:
        self.online = False
        calls = self.calls
        if calls is not None:
            stop_fn = getattr(calls, "stop", None)
            if callable(stop_fn):
                try:
                    await maybe_await(stop_fn())
                except Exception:
                    log.exception("Assistant %s call stop failed", self.index)
            else:
                # py-tgcalls 2.x/3.x has no PyTgCalls.stop(); leave active calls cleanly.
                for chat_id in list(self.active_chats):
                    try:
                        await self.leave(chat_id)
                    except Exception:
                        log.exception(
                            "Assistant %s failed to leave chat %s on shutdown",
                            self.index,
                            chat_id,
                        )
                executor = getattr(calls, "executor", None)
                if executor is not None and callable(getattr(executor, "shutdown", None)):
                    try:
                        executor.shutdown(wait=False)
                    except Exception:
                        pass
            self.calls = None

        self.active_chats.clear()

        client = self.client
        if client is not None:
            try:
                await maybe_await(client.stop())
            except Exception:
                log.exception("Assistant %s client stop failed", self.index)
            self.client = None

    async def play(self, chat_id, stream):
        if not self.calls:
            raise RuntimeError("PyTgCalls is not started")
        try:
            result = await maybe_await(self.calls.play(chat_id, stream))
        except Exception:
            self.errors += 1
            raise
        self.active_chats.add(int(chat_id))
        self.last_heartbeat = time.time()
        return result

    async def pause(self, chat_id):
        if not self.calls:
            raise RuntimeError("PyTgCalls is not started")
        return await maybe_await(self.calls.pause(chat_id))

    async def resume(self, chat_id):
        if not self.calls:
            raise RuntimeError("PyTgCalls is not started")
        return await maybe_await(self.calls.resume(chat_id))

    async def leave(self, chat_id):
        self.active_chats.discard(int(chat_id))
        if not self.calls:
            return None
        for name in ("leave_call", "leave_group_call"):
            fn = getattr(self.calls, name, None)
            if callable(fn):
                try:
                    return await maybe_await(fn(chat_id))
                except TypeError:
                    continue
                except Exception as exc:
                    if type(exc).__name__ in _BENIGN_LEAVE_ERROR_NAMES:
                        return None
                    raise
        return None

    def score(self) -> int:
        return self.voice_chats * 5 + self.errors * 2
