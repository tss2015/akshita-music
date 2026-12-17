from __future__ import annotations

import logging
import re

from pyrogram import filters
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from services.broadcast import BroadcastService

log = logging.getLogger(__name__)

_NUMERIC_ID_RE = re.compile(r"^\d+$")
_SIGNED_ID_RE = re.compile(r"^-?\d+$")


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


def _is_private_chat(message) -> bool:
    chat = getattr(message, "chat", None)
    if chat is None:
        return False
    ctype = getattr(chat, "type", None)
    name = (
        getattr(ctype, "value", None)
        or getattr(ctype, "name", None)
        or (str(ctype) if ctype is not None else "")
    )
    if isinstance(name, str) and name:
        return name.lower() == "private"
    try:
        return int(chat.id) > 0
    except (TypeError, ValueError):
        return False


def _status_name(member) -> str:
    raw = getattr(member, "status", None)
    if raw is None:
        return ""
    val = getattr(raw, "value", None) or getattr(raw, "name", None) or str(raw)
    return str(val).lower()


def _parse_target_user(message) -> tuple[int | None, str]:
    arg = _extract_query(message)
    if arg:
        first = arg.split()[0].strip()
        if _NUMERIC_ID_RE.match(first):
            return int(first), ""
        return None, ""
    reply = getattr(message, "reply_to_message", None)
    ruser = getattr(reply, "from_user", None)
    if ruser is not None and getattr(ruser, "id", None):
        first_name = (getattr(ruser, "first_name", None) or "").strip()
        last_name = (getattr(ruser, "last_name", None) or "").strip()
        name = " ".join(p for p in (first_name, last_name) if p)
        return int(ruser.id), name
    return None, ""


def register_handlers(bot, supervisor, stats, owner_id, admin=None, config=None):
    async def _track_chat(m) -> None:
        if admin is None:
            return
        try:
            await admin.record_chat(getattr(m, "chat", None), connected=True)
        except Exception:
            log.debug("Failed to record chat", exc_info=True)

    async def _check_privileged(m) -> tuple[bool, int, str]:
        user = getattr(m, "from_user", None)
        uid = getattr(user, "id", None)
        uname = (getattr(user, "first_name", None) or "User") if user is not None else "User"
        if uid is None:
            await m.reply_text("⛔ Owner or sudo permission required (use a personal account).")
            return False, 0, uname
        allowed = (
            await admin.is_sudo(uid)
            if admin is not None
            else (int(uid) == int(owner_id))
        )
        if not allowed:
            await m.reply_text("⛔ Owner or sudo permission required.")
            return False, int(uid), uname
        return True, int(uid), uname

    @bot.on_message(filters.command("start"))
    async def start(_, m):
        await _track_chat(m)
        await m.reply_text(
            "🎧 Akshita Music Bot is online.\n"
            "Use /play <song> for audio or /vdplay <song> for video."
        )

    async def request(m, video: bool = False):
        await _track_chat(m)
        q = _extract_query(m)
        if not q:
            return await m.reply_text(
                "Usage: /vdplay <query or URL>" if video else "Usage: /play <query or URL>"
            )
        user_id, user_name = _requester_info(m)
        try:
            t = await supervisor.enqueue(m.chat.id, q, user_id, user_name, video)
            await stats.inc("requests")
            if admin is not None:
                await admin.emit_log(
                    f"Queued {'VIDEO' if video else 'AUDIO'}: {t.title}",
                    category="playback",
                    chat_id=m.chat.id,
                    chat_title=getattr(m.chat, "title", "") or "",
                    actor_id=user_id,
                    actor_name=user_name,
                )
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
            err_lower = str(e).lower()
            if "sign in to confirm" in err_lower and "not a bot" in err_lower:
                await m.reply_text(
                    "❌ YouTube blocked this request (bot check).\n"
                    "Make sure fresh, valid Netscape YouTube cookies are configured "
                    "(YTDLP_COOKIES secret or YTDLP_COOKIES_FILE) — if cookies were revoked, "
                    "rotated, or exported from a flagged datacenter IP, export a fresh set."
                )
            else:
                await m.reply_text(f"❌ Unable to queue media: {type(e).__name__}")

    @bot.on_message(filters.command("play"))
    async def play(_, m):
        await request(m, False)

    @bot.on_message(filters.command("vdplay"))
    async def vdplay(_, m):
        await request(m, True)

    @bot.on_message(filters.command("queue"))
    async def queue(_, m):
        await _track_chat(m)
        p = supervisor.state(m.chat.id)
        await m.reply_text(
            "📜 Queue is empty."
            if not p.queue.items
            else "📜\n" + "\n".join(f"{i + 1}. {x.title}" for i, x in enumerate(p.queue.items[:20]))
        )

    @bot.on_message(filters.command("pause"))
    async def pause(_, m):
        await _track_chat(m)
        try:
            paused = await supervisor.pause(m.chat.id)
            await m.reply_text("⏸ Paused." if paused else "🎵 Nothing is playing.")
        except Exception as e:
            log.exception("Pause failed for chat %s", m.chat.id)
            await m.reply_text(f"❌ Pause failed: {type(e).__name__}")

    @bot.on_message(filters.command("resume"))
    async def resume(_, m):
        await _track_chat(m)
        try:
            resumed = await supervisor.resume(m.chat.id)
            await m.reply_text("▶️ Resumed." if resumed else "🎵 Nothing is playing.")
        except Exception as e:
            log.exception("Resume failed for chat %s", m.chat.id)
            await m.reply_text(f"❌ Resume failed: {type(e).__name__}")

    @bot.on_message(filters.command("skip"))
    async def skip(_, m):
        await _track_chat(m)
        try:
            t = await supervisor.skip(m.chat.id)
            await m.reply_text(f"⏭ {t.title}" if t else "Queue empty.")
        except Exception as e:
            log.exception("Skip failed for chat %s", m.chat.id)
            await m.reply_text(f"❌ Skip failed: {type(e).__name__}")

    @bot.on_message(filters.command("shuffle"))
    async def shuffle(_, m):
        await _track_chat(m)
        try:
            await supervisor.shuffle(m.chat.id)
            await m.reply_text("🔀 Queue shuffled.")
        except Exception as e:
            log.exception("Shuffle failed for chat %s", m.chat.id)
            await m.reply_text(f"❌ Shuffle failed: {type(e).__name__}")

    @bot.on_message(filters.command("clear"))
    async def clear(_, m):
        await _track_chat(m)
        try:
            await supervisor.clear(m.chat.id)
            await m.reply_text("🧹 Queue cleared.")
        except Exception as e:
            log.exception("Clear failed for chat %s", m.chat.id)
            await m.reply_text(f"❌ Clear failed: {type(e).__name__}")

    @bot.on_message(filters.command("stop"))
    async def stop(_, m):
        await _track_chat(m)
        try:
            await supervisor.stop(m.chat.id)
            if admin is not None:
                uid, uname = _requester_info(m)
                await admin.emit_log(
                    "Player stopped and queue cleared",
                    category="playback",
                    chat_id=m.chat.id,
                    chat_title=getattr(m.chat, "title", "") or "",
                    actor_id=uid,
                    actor_name=uname,
                )
            await m.reply_text("⏹ Player stopped and queue cleared.")
        except Exception as e:
            log.exception("Stop failed for chat %s", m.chat.id)
            await m.reply_text(f"❌ Stop failed: {type(e).__name__}")

    @bot.on_message(filters.command("nowplaying"))
    async def now(_, m):
        await _track_chat(m)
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

    # ── Owner & Sudo management commands ──────────────────────────────

    @bot.on_message(filters.command("addsudo"))
    async def addsudo(_, m):
        ok, actor_id, actor_name = await _check_privileged(m)
        if not ok:
            return
        if admin is None:
            return await m.reply_text("❌ Admin service is not configured.")
        target_id, target_name = _parse_target_user(m)
        if target_id is None or target_id <= 0:
            return await m.reply_text(
                "Usage: /addsudo <telegram_numeric_id>\n"
                "You can also reply to a user's message with /addsudo."
            )
        try:
            res = await admin.add_sudo(
                target_id, actor_id=actor_id, actor_name=actor_name, name=target_name
            )
        except ValueError as exc:
            return await m.reply_text(f"❌ {exc}")
        label = f"{res['name']} ({res['telegram_id']})" if res["name"] else str(res["telegram_id"])
        if res["already_sudo"]:
            await m.reply_text(f"ℹ️ {label} is already a sudo user.")
        else:
            await m.reply_text(
                f"✅ Added sudo user: {label}\n"
                "They can now manage the bot and log in to the web panel with /panel."
            )

    @bot.on_message(filters.command(["delsudo", "rmsudo"]))
    async def delsudo(_, m):
        ok, actor_id, actor_name = await _check_privileged(m)
        if not ok:
            return
        if admin is None:
            return await m.reply_text("❌ Admin service is not configured.")
        target_id, _ = _parse_target_user(m)
        if target_id is None or target_id <= 0:
            return await m.reply_text(
                "Usage: /delsudo <telegram_numeric_id>\n"
                "You can also reply to a user's message with /delsudo."
            )
        try:
            removed, msg = await admin.remove_sudo(
                target_id, actor_id=actor_id, actor_name=actor_name
            )
        except ValueError as exc:
            return await m.reply_text(f"❌ {exc}")
        await m.reply_text(("✅ " if removed else "ℹ️ ") + msg)

    @bot.on_message(filters.command("sudolist"))
    async def sudolist(_, m):
        ok, _, _ = await _check_privileged(m)
        if not ok:
            return
        if admin is None:
            return await m.reply_text(f"👑 Owner: {owner_id}")
        admins = await admin.list_admins()
        lines = ["🛡 Akshita Music Bot — Owner & Sudo Users\n"]
        for entry in admins:
            icon = "👑" if entry["role"] == "owner" else "🔑"
            lines.append(
                f"{icon} {entry['name']} — {entry['telegram_id']} [{entry['source']}]"
            )
        await m.reply_text("\n".join(lines))

    @bot.on_message(filters.command(["panel", "web", "dashboard"]))
    async def panel(_, m):
        ok, actor_id, _ = await _check_privileged(m)
        if not ok:
            return
        if admin is None:
            return await m.reply_text("❌ Admin service is not configured.")
        base_url = (
            getattr(config, "web_base_url", None)
            or getattr(getattr(admin, "config", None), "web_base_url", "http://127.0.0.1:8080")
        ).rstrip("/")
        token = admin.create_login_token(actor_id)
        login_url = f"{base_url}/auth/token?token={token}"
        dm_text = (
            "🌐 Akshita Music Bot — Admin Panel\n\n"
            f"Open: {login_url}\n\n"
            f"Or paste this one-time token on {base_url}/:\n"
            f"{token}\n\n"
            "⏱ Single-use, expires in 5 minutes. Do not share this link."
        )
        if _is_private_chat(m):
            await m.reply_text(dm_text, disable_web_page_preview=True)
            return
        try:
            await bot.send_message(actor_id, dm_text, disable_web_page_preview=True)
            await m.reply_text(
                "📩 Sent your private dashboard login link in DM (valid for 5 minutes)."
            )
        except Exception:
            await m.reply_text(
                "⚠️ Couldn't message you privately. "
                "Start me in DM first (/start), then run /panel again."
            )

    @bot.on_message(filters.command("setlog"))
    async def setlog(_, m):
        ok, actor_id, actor_name = await _check_privileged(m)
        if not ok:
            return
        if admin is None:
            return await m.reply_text("❌ Admin service is not configured.")
        arg = _extract_query(m)
        if not arg:
            if _is_private_chat(m):
                return await m.reply_text(
                    "Usage: /setlog <group_chat_id> (or run /setlog inside the log group, or /setlog off to disable)."
                )
            target_id = int(m.chat.id)
        elif arg.lower() in {"off", "none", "disable", "0"}:
            target_id = 0
        elif _SIGNED_ID_RE.match(arg.split()[0]):
            target_id = int(arg.split()[0])
        else:
            return await m.reply_text(
                "Usage: /setlog <numeric_group_id> (e.g. -1001234567890) or /setlog off."
            )
        await admin.set_log_group(target_id, actor_id=actor_id, actor_name=actor_name)
        if target_id == 0:
            await m.reply_text("ℹ️ Log group forwarding disabled.")
        else:
            await m.reply_text(f"✅ Log group set to {target_id}.")

    @bot.on_message(filters.command("groups"))
    async def groups_cmd(_, m):
        ok, _, _ = await _check_privileged(m)
        if not ok:
            return
        if admin is None:
            return await m.reply_text("❌ Admin service is not configured.")
        connected = await admin.list_groups(connected_only=True)
        if not connected:
            return await m.reply_text("📭 No connected groups recorded yet.")
        lines = [f"👥 Connected Groups ({len(connected)}):\n"]
        for g in connected[:15]:
            link = f" — {g['invite_link']}" if g.get("invite_link") else ""
            lines.append(f"• {g['title']} ({g['chat_id']}){link}")
        if len(connected) > 15:
            lines.append(f"\n…and {len(connected) - 15} more. Open /panel to manage all groups.")
        await m.reply_text("\n".join(lines), disable_web_page_preview=True)

    @bot.on_message(filters.command("broadcast"))
    async def broadcast(_, m):
        ok, actor_id, actor_name = await _check_privileged(m)
        if not ok:
            return
        if admin is None:
            return await m.reply_text("❌ Admin service is not configured.")
        text = _extract_query(m)
        if not text:
            return await m.reply_text("Usage: /broadcast <message>")
        connected = await admin.list_groups(connected_only=True)
        log_gid = await admin.get_log_group_id()
        chat_ids = [g["chat_id"] for g in connected if g["chat_id"] != log_gid]
        if not chat_ids:
            return await m.reply_text("📭 No connected groups to broadcast to.")
        result = await BroadcastService(bot).send(chat_ids, text)
        await admin.emit_log(
            f"Broadcast sent to {result['successful']}/{len(chat_ids)} connected groups",
            category="broadcast",
            actor_id=actor_id,
            actor_name=actor_name,
        )
        await m.reply_text(
            f"📣 Broadcast complete: {result['successful']} sent, {result['failed']} failed."
        )

    # ── Automatic group join/leave tracking ───────────────────────────

    if admin is not None and hasattr(bot, "on_chat_member_updated"):
        @bot.on_chat_member_updated()
        async def track_membership(_, update):
            me = getattr(bot, "me", None)
            my_id = getattr(me, "id", None)
            if my_id is None:
                return
            old_m = getattr(update, "old_chat_member", None)
            new_m = getattr(update, "new_chat_member", None)
            old_uid = getattr(getattr(old_m, "user", None), "id", None)
            new_uid = getattr(getattr(new_m, "user", None), "id", None)
            if my_id not in (old_uid, new_uid):
                return
            old_st = _status_name(old_m)
            new_st = _status_name(new_m)
            chat = getattr(update, "chat", None)
            if chat is None:
                return
            actor = getattr(update, "from_user", None)
            actor_id = getattr(actor, "id", None)
            actor_name = getattr(actor, "first_name", "") or ""
            title = getattr(chat, "title", None) or f"Chat {chat.id}"
            try:
                if new_st in {"member", "administrator", "owner"} and old_st in {
                    "",
                    "left",
                    "banned",
                    "kicked",
                    "restricted",
                }:
                    info = await admin.record_chat(chat, connected=True, fetch_invite=True)
                    if info is not None:
                        link_note = f" | {info['invite_link']}" if info.get("invite_link") else ""
                        await admin.emit_log(
                            f"Joined group {info['title']}{link_note}",
                            category="group",
                            chat_id=info["chat_id"],
                            chat_title=info["title"],
                            actor_id=actor_id,
                            actor_name=actor_name,
                        )
                elif new_st == "administrator" and old_st != "administrator":
                    await admin.record_chat(chat, connected=True, fetch_invite=True)
                elif new_st in {"left", "banned", "kicked"}:
                    await admin.record_chat(chat, connected=False)
                    await admin.emit_log(
                        f"Removed from group {title}",
                        level="WARNING",
                        category="group",
                        chat_id=int(chat.id),
                        chat_title=title,
                        actor_id=actor_id,
                        actor_name=actor_name,
                    )
            except Exception:
                log.debug("Membership tracking failed for chat %s", chat.id, exc_info=True)
