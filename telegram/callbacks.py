from __future__ import annotations

import logging

from pyrogram import filters

log = logging.getLogger(__name__)


async def _safe_answer(query, text: str, *, show_alert: bool = False) -> None:
    try:
        await query.answer(text, show_alert=show_alert)
    except Exception:
        log.debug("Failed to answer callback query", exc_info=True)


async def register_callbacks(bot, supervisor):
    @bot.on_callback_query(filters.regex(r"^start:-?\d+$"))
    async def start(_, q):
        try:
            target = int(q.data.split(":", 1)[1])
        except (AttributeError, ValueError, IndexError):
            await _safe_answer(q, "Invalid target", show_alert=True)
            return

        msg = getattr(q, "message", None)
        msg_chat = getattr(msg, "chat", None)
        if msg_chat is not None and msg_chat.id != target:
            await _safe_answer(q, "Invalid chat target", show_alert=True)
            return

        try:
            t = await supervisor.play_next(target)
        except Exception as e:
            log.exception("Playback start failed for chat %s", target)
            await _safe_answer(q, f"Playback unavailable: {type(e).__name__}", show_alert=True)
            return

        await _safe_answer(q, "Started" if t else "Queue empty")
        if t and msg is not None:
            try:
                await msg.edit_text(
                    f"🎵 NOW PLAYING\n\n{t.title}\n{t.artist}\n\n"
                    f"Mode: {t.media_type.upper()}\n"
                    f"Queue: {len(supervisor.state(target).queue)}"
                )
            except Exception as e:
                if type(e).__name__ != "MessageNotModified":
                    log.debug("Could not edit message for chat %s: %s", target, e)
