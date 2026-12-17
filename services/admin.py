from __future__ import annotations

import logging
import secrets
import time
from collections import deque
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

_TRACKED_CHAT_TYPES = {"group", "supergroup", "forum", "channel"}
_LOGIN_TOKEN_TTL = 300.0
_SEEN_CACHE_TTL = 300.0
_LOG_LEVEL_ICON = {"INFO": "ℹ️", "WARNING": "⚠️", "ERROR": "❌"}


def _chat_type_name(chat) -> str:
    raw = getattr(chat, "type", None)
    if raw is None:
        return ""
    value = getattr(raw, "value", None)
    if isinstance(value, str):
        return value.lower()
    name = getattr(raw, "name", None)
    if isinstance(name, str):
        return name.lower()
    return str(raw).lower()


def _is_group_chat(chat) -> bool:
    if chat is None:
        return False
    cid = getattr(chat, "id", None)
    if cid is None:
        return False
    ctype = _chat_type_name(chat)
    if ctype:
        return ctype in _TRACKED_CHAT_TYPES
    try:
        return int(cid) < 0
    except (TypeError, ValueError):
        return False


def _user_display_name(user) -> str:
    if user is None:
        return ""
    first = (getattr(user, "first_name", None) or "").strip()
    last = (getattr(user, "last_name", None) or "").strip()
    full = " ".join(part for part in (first, last) if part)
    if full:
        return full
    username = (getattr(user, "username", None) or "").strip().lstrip("@")
    return f"@{username}" if username else ""


class AdminService:
    """Manages owner/sudo authorization, connected groups, invite links, logs, and web login tokens."""

    def __init__(self, config, repository, bot=None):
        self.config = config
        self.repo = repository
        self.bot = bot
        self._seen_chats: dict[int, tuple[float, str, str, bool]] = {}
        self._login_tokens: dict[str, tuple[int, float]] = {}

    def set_bot(self, bot) -> None:
        self.bot = bot

    def bot_username(self) -> str:
        me = getattr(self.bot, "me", None)
        live = (getattr(me, "username", None) or "").strip().lstrip("@")
        if live:
            return live
        return (getattr(self.config, "bot_username", "") or "").strip().lstrip("@")

    # ── Authorization ─────────────────────────────────────────────────

    def is_owner(self, user_id: int | None) -> bool:
        if user_id is None:
            return False
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return False
        return uid > 0 and uid == int(getattr(self.config, "owner_id", 0) or 0)

    def _env_sudo_ids(self) -> list[int]:
        raw = getattr(self.config, "sudo_users", None) or []
        return [int(x) for x in raw if int(x) > 0]

    async def is_sudo(self, user_id: int | None) -> bool:
        if self.is_owner(user_id):
            return True
        if user_id is None:
            return False
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return False
        if uid <= 0:
            return False
        if uid in self._env_sudo_ids():
            return True
        return await self.repo.is_sudo(uid)

    async def is_privileged(self, user_id: int | None) -> bool:
        return await self.is_sudo(user_id)

    async def role_of(self, user_id: int | None) -> str | None:
        if self.is_owner(user_id):
            return "owner"
        if await self.is_sudo(user_id):
            return "sudo"
        return None

    async def add_sudo(
        self,
        target_id: int,
        *,
        actor_id: int = 0,
        actor_name: str = "",
        name: str = "",
    ) -> dict[str, Any]:
        uid = int(target_id)
        if uid <= 0:
            raise ValueError("Telegram user ID must be a positive numeric ID.")
        if self.is_owner(uid):
            raise ValueError("User is already the primary owner.")
        resolved_name = (name or "").strip()
        if not resolved_name and self.bot is not None and hasattr(self.bot, "get_users"):
            try:
                user = await self.bot.get_users(uid)
                if isinstance(user, list):
                    user = user[0] if user else None
                resolved_name = _user_display_name(user)
            except Exception:
                log.debug("Could not resolve Telegram user %s", uid, exc_info=True)
        already = await self.repo.is_sudo(uid)
        await self.repo.add_sudo(uid, name=resolved_name, added_by=actor_id)
        await self.emit_log(
            f"Added sudo user {uid}" + (f" ({resolved_name})" if resolved_name else ""),
            category="sudo",
            actor_id=actor_id or None,
            actor_name=actor_name,
        )
        return {
            "telegram_id": uid,
            "name": resolved_name,
            "already_sudo": already,
            "from_env": uid in self._env_sudo_ids(),
        }

    async def remove_sudo(
        self,
        target_id: int,
        *,
        actor_id: int = 0,
        actor_name: str = "",
    ) -> tuple[bool, str]:
        uid = int(target_id)
        if self.is_owner(uid):
            raise ValueError("Cannot remove the primary owner.")
        removed = await self.repo.remove_sudo(uid)
        in_env = uid in self._env_sudo_ids()
        if removed:
            await self.emit_log(
                f"Removed sudo user {uid}",
                category="sudo",
                actor_id=actor_id or None,
                actor_name=actor_name,
            )
            if in_env:
                return True, (
                    f"Removed {uid} from database, but it is still listed in SUDO_USERS "
                    "environment configuration."
                )
            return True, f"Removed sudo user {uid}."
        if in_env:
            return False, (
                f"User {uid} is configured via SUDO_USERS environment variable; "
                "remove it there to revoke access."
            )
        return False, f"User {uid} is not a sudo user."

    async def list_admins(self) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        seen: set[int] = set()
        owner_id = int(getattr(self.config, "owner_id", 0) or 0)
        if owner_id > 0:
            entries.append(
                {
                    "telegram_id": owner_id,
                    "role": "owner",
                    "name": "Primary Owner",
                    "source": "owner",
                    "added_by": 0,
                    "added_at": 0,
                    "removable": False,
                }
            )
            seen.add(owner_id)

        env_ids = set(self._env_sudo_ids())
        for row in await self.repo.list_sudo():
            uid = row["telegram_id"]
            if uid in seen:
                continue
            entries.append(
                {
                    "telegram_id": uid,
                    "role": "sudo",
                    "name": row["name"] or f"User {uid}",
                    "source": "db+env" if uid in env_ids else "db",
                    "added_by": row["added_by"],
                    "added_at": row["added_at"],
                    "removable": True,
                }
            )
            seen.add(uid)

        for uid in self._env_sudo_ids():
            if uid in seen:
                continue
            entries.append(
                {
                    "telegram_id": uid,
                    "role": "sudo",
                    "name": f"User {uid}",
                    "source": "env",
                    "added_by": 0,
                    "added_at": 0,
                    "removable": False,
                }
            )
            seen.add(uid)
        return entries

    # ── Connected groups & invite links ───────────────────────────────

    async def _extract_invite_link(
        self, chat_id: int, chat=None, *, create_if_missing: bool = False
    ) -> str | None:
        if chat is not None:
            username = (getattr(chat, "username", None) or "").strip().lstrip("@")
            if username:
                return f"https://t.me/{username}"
            existing = (getattr(chat, "invite_link", None) or "").strip()
            if existing:
                return existing
        if not create_if_missing or self.bot is None:
            return None
        if hasattr(self.bot, "create_chat_invite_link"):
            try:
                created = await self.bot.create_chat_invite_link(
                    chat_id, name="Akshita Music Bot"
                )
                link = (getattr(created, "invite_link", None) or "").strip()
                if link:
                    return link
            except Exception:
                log.debug("create_chat_invite_link failed for %s", chat_id, exc_info=True)
        if hasattr(self.bot, "export_chat_invite_link"):
            try:
                exported = await self.bot.export_chat_invite_link(chat_id)
                if isinstance(exported, str) and exported.strip():
                    return exported.strip()
            except Exception:
                log.debug("export_chat_invite_link failed for %s", chat_id, exc_info=True)
        return None

    async def record_chat(
        self, chat, *, connected: bool = True, fetch_invite: bool = False
    ) -> dict[str, Any] | None:
        if not _is_group_chat(chat):
            return None
        cid = int(chat.id)
        title = (getattr(chat, "title", None) or f"Chat {cid}").strip()
        username = (getattr(chat, "username", None) or "").strip().lstrip("@")
        ctype = _chat_type_name(chat) or "group"
        now = time.time()

        cached = self._seen_chats.get(cid)
        if (
            not fetch_invite
            and cached is not None
            and (now - cached[0]) < _SEEN_CACHE_TTL
            and cached[1] == title
            and cached[2] == username
            and cached[3] == bool(connected)
        ):
            return None

        members = getattr(chat, "members_count", None)
        invite_link = await self._extract_invite_link(
            cid, chat, create_if_missing=False
        )
        if fetch_invite and not invite_link and self.bot is not None and hasattr(self.bot, "get_chat"):
            try:
                full = await self.bot.get_chat(cid)
                if full is not None:
                    title = (getattr(full, "title", None) or title).strip()
                    username = (getattr(full, "username", None) or username).strip().lstrip("@")
                    members = getattr(full, "members_count", members)
                    invite_link = await self._extract_invite_link(
                        cid, full, create_if_missing=True
                    )
            except Exception:
                log.debug("get_chat failed while recording %s", cid, exc_info=True)

        await self.repo.upsert_group(
            cid,
            title=title,
            username=username,
            chat_type=ctype,
            invite_link=invite_link,
            members_count=members,
            connected=connected,
        )
        self._seen_chats[cid] = (now, title, username, bool(connected))
        return await self.repo.get_group(cid)

    async def refresh_group(
        self, chat_id: int, *, create_invite: bool = True
    ) -> dict[str, Any] | None:
        cid = int(chat_id)
        if self.bot is None or not hasattr(self.bot, "get_chat"):
            return await self.repo.get_group(cid)
        chat = await self.bot.get_chat(cid)
        if chat is None:
            return await self.repo.get_group(cid)
        title = (getattr(chat, "title", None) or f"Chat {cid}").strip()
        username = (getattr(chat, "username", None) or "").strip().lstrip("@")
        ctype = _chat_type_name(chat) or "group"
        members = getattr(chat, "members_count", None)
        invite_link = await self._extract_invite_link(
            cid, chat, create_if_missing=create_invite
        )
        await self.repo.upsert_group(
            cid,
            title=title,
            username=username,
            chat_type=ctype,
            invite_link=invite_link if invite_link else None,
            members_count=members,
            connected=True,
        )
        self._seen_chats[cid] = (time.time(), title, username, True)
        return await self.repo.get_group(cid)

    async def list_groups(self, *, connected_only: bool = False) -> list[dict[str, Any]]:
        return await self.repo.list_groups(connected_only=connected_only)

    async def leave_group(
        self,
        chat_id: int,
        *,
        actor_id: int = 0,
        actor_name: str = "",
        supervisor=None,
    ) -> dict[str, Any]:
        cid = int(chat_id)
        group = await self.repo.get_group(cid)
        title = group["title"] if group else f"Chat {cid}"
        if supervisor is not None:
            try:
                await supervisor.stop(cid)
            except Exception:
                log.debug("Supervisor stop before leaving %s failed", cid, exc_info=True)
        left_via_api = False
        if self.bot is not None and hasattr(self.bot, "leave_chat"):
            await self.bot.leave_chat(cid)
            left_via_api = True
        await self.repo.set_group_connected(cid, False)
        self._seen_chats.pop(cid, None)
        await self.emit_log(
            f"Left group {title} ({cid})",
            category="group",
            chat_id=cid,
            chat_title=title,
            actor_id=actor_id or None,
            actor_name=actor_name,
        )
        return {"chat_id": cid, "title": title, "left_via_api": left_via_api}

    # ── Log group & logs ──────────────────────────────────────────────

    async def get_log_group_id(self) -> int:
        stored = await self.repo.get_log_group()
        if stored is not None:
            return stored
        return int(getattr(self.config, "log_group_id", 0) or 0)

    async def set_log_group(
        self, chat_id: int, *, actor_id: int = 0, actor_name: str = ""
    ) -> dict[str, Any]:
        cid = int(chat_id)
        await self.repo.set_log_group(cid)
        info = None
        if cid != 0:
            try:
                info = await self.refresh_group(cid, create_invite=False)
            except Exception:
                log.debug("Could not refresh log group %s metadata", cid, exc_info=True)
                info = await self.repo.get_group(cid)
            await self.emit_log(
                f"Log group set to {cid}",
                category="system",
                chat_id=cid,
                chat_title=(info["title"] if info else ""),
                actor_id=actor_id or None,
                actor_name=actor_name,
                forward=False,
            )
        else:
            await self.emit_log(
                "Log group forwarding disabled",
                category="system",
                actor_id=actor_id or None,
                actor_name=actor_name,
                forward=False,
            )
        return await self.get_log_group_info(refresh=False)

    async def get_log_group_info(self, *, refresh: bool = False) -> dict[str, Any]:
        cid = await self.get_log_group_id()
        if cid == 0:
            return {"configured": False, "chat_id": 0, "group": None}
        group = None
        if refresh:
            try:
                group = await self.refresh_group(cid, create_invite=True)
            except Exception:
                log.debug("Could not refresh log group %s", cid, exc_info=True)
        if group is None:
            group = await self.repo.get_group(cid)
        return {"configured": True, "chat_id": cid, "group": group}

    async def send_test_log(self, *, actor_id: int = 0) -> dict[str, Any]:
        cid = await self.get_log_group_id()
        if cid == 0:
            raise ValueError("No log group is configured.")
        if self.bot is None or not hasattr(self.bot, "send_message"):
            raise RuntimeError("Telegram bot client is not connected.")
        await self.bot.send_message(
            cid,
            "🎧 Akshita Music Bot — test log message from the admin dashboard.",
        )
        await self.emit_log(
            f"Sent test message to log group {cid}",
            category="system",
            chat_id=cid,
            actor_id=actor_id or None,
            forward=False,
        )
        return {"ok": True, "chat_id": cid}

    async def emit_log(
        self,
        message: str,
        *,
        level: str = "INFO",
        category: str = "system",
        chat_id: int | None = None,
        chat_title: str = "",
        actor_id: int | None = None,
        actor_name: str = "",
        forward: bool = True,
    ) -> None:
        try:
            await self.repo.add_log(
                message,
                level=level,
                category=category,
                chat_id=chat_id,
                chat_title=chat_title,
                actor_id=actor_id,
                actor_name=actor_name,
            )
        except Exception:
            log.debug("Failed to persist event log", exc_info=True)

        if (
            not forward
            or self.bot is None
            or not getattr(self.bot, "is_connected", True)
            or not hasattr(self.bot, "send_message")
        ):
            return
        try:
            log_gid = await self.get_log_group_id()
            if not log_gid or (chat_id is not None and int(chat_id) == int(log_gid)):
                return
            icon = _LOG_LEVEL_ICON.get(level.upper(), "ℹ️")
            parts = [f"{icon} [{category.upper()}] {message}"]
            if chat_id is not None:
                label = f"{chat_title} ({chat_id})" if chat_title else str(chat_id)
                parts.append(f"Chat: {label}")
            if actor_id is not None:
                label = f"{actor_name} ({actor_id})" if actor_name else str(actor_id)
                parts.append(f"By: {label}")
            await self.bot.send_message(log_gid, "\n".join(parts))
        except Exception:
            log.debug("Failed to forward log to log group", exc_info=True)

    async def list_logs(
        self,
        *,
        limit: int = 100,
        chat_id: int | None = None,
        category: str | None = None,
    ) -> list[dict[str, Any]]:
        return await self.repo.list_logs(
            limit=limit, chat_id=chat_id, category=category
        )

    async def clear_logs(self) -> None:
        await self.repo.clear_logs()

    @staticmethod
    def read_app_log_tail(
        lines: int = 150, path: str | Path = "logs/akshita_music.log"
    ) -> list[str]:
        safe_lines = max(1, min(int(lines or 150), 1000))
        log_path = Path(path)
        if not log_path.is_file():
            return []
        try:
            with log_path.open("r", encoding="utf-8", errors="replace") as fh:
                return [line.rstrip("\r\n") for line in deque(fh, maxlen=safe_lines)]
        except OSError:
            return []

    # ── One-time web login tokens ─────────────────────────────────────

    def _prune_tokens(self) -> None:
        now = time.time()
        expired = [tok for tok, (_, exp) in self._login_tokens.items() if exp <= now]
        for tok in expired:
            self._login_tokens.pop(tok, None)

    def create_login_token(self, user_id: int, ttl: float = _LOGIN_TOKEN_TTL) -> str:
        self._prune_tokens()
        token = secrets.token_urlsafe(32)
        self._login_tokens[token] = (int(user_id), time.time() + max(30.0, float(ttl)))
        return token

    def consume_login_token(self, token: str) -> int | None:
        if not isinstance(token, str) or not token.strip():
            return None
        self._prune_tokens()
        entry = self._login_tokens.pop(token.strip(), None)
        if entry is None:
            return None
        user_id, expires_at = entry
        if expires_at <= time.time():
            return None
        return user_id
