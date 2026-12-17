from __future__ import annotations

import logging

from pyrogram import filters
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

log = logging.getLogger(__name__)


def _requester_info(message) -> tuple[int, str]:
    user = getattr(message, "from_user", None)
    if user is not None:
        return user.id, getattr(user, "first_name", None) or "User"
    sender_chat = getattr(message, "sender_chat", None)
    if sender_chat is not None:
        return sender_chat.id, getattr(sender_chat, "title", None) or "Channel"
    return 0, "User"


def _extract_query(message) -> str:
    raw = getattr(message, "text", None) or getattr(message, "caption", None) or ""
    parts = raw.strip().split(None, 1)
    if len(parts) < 2:
        return ""
    return parts[1].strip()


def register_handlers(bot, supervisor, stats, owner_id):
    @bot.on_message(filters.command("start"))
    async def start(_, m):
        await m.reply_text(
            "🎧 TSS Music is online.\n"
            "Use /play <song> for audio or /vdplay <song> for video."
        )

    async def request(m, video: bool = False):
        q = _extract_query(m)
        if not q:
            return await m.reply_text(
                "Usage: /vdplay <query or URL>" if video else "Usage: /play <query or URL>"
            )
        user_id, user_name = _requester_info(m)
        try:
            t = await supervisor.enqueue(m.chat.id, q, user_id, user_name, video)
            await stats.inc("requests")
            await m.reply_text(
                ("🎬" if video else "🎵")
                + f" Queued: {t.title}\n"
                + f"Mode: {'VIDEO' if video else 'AUDIO'}\n"
                + f"Queue: {len(supervisor.state(m.chat.id).queue)}",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("▶️ Start", callback_data=f"start:{m.chat.id}")]]
                ),
            )
        except Exception as e:
            log.exception("Unable to queue media for chat %s", m.chat.id)
            await m.reply_text(f"❌ Unable to queue media: {type(e).__name__}")

    @bot.on_message(filters.command("play"))
    async def play(_, m):
        await request(m, False)

    @bot.on_message(filters.command("vdplay"))
    async def vdplay(_, m):
        await request(m, True)

    @bot.on_message(filters.command("queue"))
    async def queue(_, m):
        p = supervisor.state(m.chat.id)
        await m.reply_text(
            "📜 Queue is empty."
            if not p.queue.items
            else "📜\n" + "\n".join(f"{i + 1}. {x.title}" for i, x in enumerate(p.queue.items[:20]))
        )

    @bot.on_message(filters.command("pause"))
    async def pause(_, m):
        try:
            paused = await supervisor.pause(m.chat.id)
            await m.reply_text("⏸ Paused." if paused else "🎵 Nothing is playing.")
        except Exception as e:
            log.exception("Pause failed for chat %s", m.chat.id)
            await m.reply_text(f"❌ Pause failed: {type(e).__name__}")

    @bot.on_message(filters.command("resume"))
    async def resume(_, m):
        try:
            resumed = await supervisor.resume(m.chat.id)
            await m.reply_text("▶️ Resumed." if resumed else "🎵 Nothing is playing.")
        except Exception as e:
            log.exception("Resume failed for chat %s", m.chat.id)
            await m.reply_text(f"❌ Resume failed: {type(e).__name__}")

    @bot.on_message(filters.command("skip"))
    async def skip(_, m):
        try:
            t = await supervisor.skip(m.chat.id)
            await m.reply_text(f"⏭ {t.title}" if t else "Queue empty.")
        except Exception as e:
            log.exception("Skip failed for chat %s", m.chat.id)
            await m.reply_text(f"❌ Skip failed: {type(e).__name__}")

    @bot.on_message(filters.command("shuffle"))
    async def shuffle(_, m):
        try:
            await supervisor.shuffle(m.chat.id)
            await m.reply_text("🔀 Queue shuffled.")
        except Exception as e:
            log.exception("Shuffle failed for chat %s", m.chat.id)
            await m.reply_text(f"❌ Shuffle failed: {type(e).__name__}")

    @bot.on_message(filters.command("clear"))
    async def clear(_, m):
        try:
            await supervisor.clear(m.chat.id)
            await m.reply_text("🧹 Queue cleared.")
        except Exception as e:
            log.exception("Clear failed for chat %s", m.chat.id)
            await m.reply_text(f"❌ Clear failed: {type(e).__name__}")

    @bot.on_message(filters.command("stop"))
    async def stop(_, m):
        try:
            await supervisor.stop(m.chat.id)
            await m.reply_text("⏹ Player stopped and queue cleared.")
        except Exception as e:
            log.exception("Stop failed for chat %s", m.chat.id)
            await m.reply_text(f"❌ Stop failed: {type(e).__name__}")

    @bot.on_message(filters.command("nowplaying"))
    async def now(_, m):
        p = supervisor.state(m.chat.id)
        await m.reply_text(
            "🎵 Nothing is playing."
            if not p.current
            else (
                f"🎵 {p.current.title}\n"
                f"Mode: {p.current.media_type.upper()}\n"
                f"Queue: {len(p.queue)}"
            )
        )
