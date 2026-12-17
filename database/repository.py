from __future__ import annotations

import time
from typing import Any

MAX_STORED_LOGS = 1000


class Repository:
    def __init__(self, db):
        self.db = db

    async def save_player(self, target_id, state) -> None:
        await self.db.set("player", str(target_id), state)

    async def load_player(self, target_id):
        return await self.db.get("player", str(target_id))

    async def save_settings(self, target_id, settings) -> None:
        await self.db.set("settings", str(target_id), settings)

    async def load_settings(self, target_id) -> dict[str, Any]:
        return await self.db.get("settings", str(target_id)) or {}

    # ── Sudo / Admin users ────────────────────────────────────────────

    async def add_sudo(
        self, telegram_id: int, *, name: str = "", added_by: int = 0
    ) -> None:
        now = time.time()
        await self.db.execute(
            "INSERT INTO admins(telegram_id, role, name, added_by, added_at) "
            "VALUES(?, 'sudo', ?, ?, ?) "
            "ON CONFLICT(telegram_id) DO UPDATE SET "
            "role='sudo', "
            "name=CASE WHEN excluded.name != '' THEN excluded.name ELSE admins.name END, "
            "added_by=CASE WHEN excluded.added_by != 0 THEN excluded.added_by ELSE admins.added_by END, "
            "added_at=CASE WHEN admins.added_at = 0 THEN excluded.added_at ELSE admins.added_at END",
            (int(telegram_id), str(name or "").strip(), int(added_by or 0), now),
        )

    async def remove_sudo(self, telegram_id: int) -> bool:
        cur = await self.db.execute(
            "DELETE FROM admins WHERE telegram_id=? AND role='sudo'",
            (int(telegram_id),),
        )
        return (cur.rowcount or 0) > 0

    async def is_sudo(self, telegram_id: int) -> bool:
        row = await self.db.fetchone(
            "SELECT 1 FROM admins WHERE telegram_id=? AND role IN ('sudo', 'owner')",
            (int(telegram_id),),
        )
        return row is not None

    async def list_sudo(self) -> list[dict[str, Any]]:
        rows = await self.db.fetchall(
            "SELECT telegram_id, role, name, added_by, added_at "
            "FROM admins WHERE role='sudo' ORDER BY added_at ASC, telegram_id ASC"
        )
        return [
            {
                "telegram_id": int(r["telegram_id"]),
                "role": str(r["role"]),
                "name": str(r["name"] or ""),
                "added_by": int(r["added_by"] or 0),
                "added_at": float(r["added_at"] or 0),
            }
            for r in rows
        ]

    # ── Connected groups ──────────────────────────────────────────────

    async def upsert_group(
        self,
        chat_id: int,
        *,
        title: str | None = None,
        username: str | None = None,
        chat_type: str | None = None,
        invite_link: str | None = None,
        members_count: int | None = None,
        connected: bool = True,
    ) -> None:
        now = time.time()
        existing = await self.get_group(chat_id)
        final_title = (
            title.strip()
            if isinstance(title, str) and title.strip()
            else (existing["title"] if existing else f"Chat {chat_id}")
        )
        final_username = (
            username.strip().lstrip("@")
            if isinstance(username, str)
            else (existing["username"] if existing else "")
        )
        final_type = (
            chat_type.strip().lower()
            if isinstance(chat_type, str) and chat_type.strip()
            else (existing["chat_type"] if existing else "group")
        )
        final_link = (
            invite_link.strip()
            if isinstance(invite_link, str)
            else (existing["invite_link"] if existing else "")
        )
        if not final_link and final_username:
            final_link = f"https://t.me/{final_username}"
        final_members = (
            int(members_count)
            if members_count is not None
            else (existing["members_count"] if existing else 0)
        )
        added_at = existing["added_at"] if existing and existing["added_at"] else now
        await self.db.execute(
            "INSERT INTO groups("
            "chat_id, title, username, chat_type, invite_link, "
            "members_count, connected, added_at, last_seen"
            ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(chat_id) DO UPDATE SET "
            "title=excluded.title, "
            "username=excluded.username, "
            "chat_type=excluded.chat_type, "
            "invite_link=excluded.invite_link, "
            "members_count=excluded.members_count, "
            "connected=excluded.connected, "
            "last_seen=excluded.last_seen",
            (
                int(chat_id),
                final_title,
                final_username,
                final_type,
                final_link,
                final_members,
                1 if connected else 0,
                added_at,
                now,
            ),
        )

    @staticmethod
    def _row_to_group(row) -> dict[str, Any]:
        return {
            "chat_id": int(row["chat_id"]),
            "title": str(row["title"] or ""),
            "username": str(row["username"] or ""),
            "chat_type": str(row["chat_type"] or "group"),
            "invite_link": str(row["invite_link"] or ""),
            "members_count": int(row["members_count"] or 0),
            "connected": bool(row["connected"]),
            "added_at": float(row["added_at"] or 0),
            "last_seen": float(row["last_seen"] or 0),
        }

    async def get_group(self, chat_id: int) -> dict[str, Any] | None:
        row = await self.db.fetchone(
            "SELECT * FROM groups WHERE chat_id=?", (int(chat_id),)
        )
        return self._row_to_group(row) if row else None

    async def set_group_connected(self, chat_id: int, connected: bool) -> None:
        await self.db.execute(
            "UPDATE groups SET connected=?, last_seen=? WHERE chat_id=?",
            (1 if connected else 0, time.time(), int(chat_id)),
        )

    async def list_groups(self, *, connected_only: bool = False) -> list[dict[str, Any]]:
        if connected_only:
            rows = await self.db.fetchall(
                "SELECT * FROM groups WHERE connected=1 ORDER BY last_seen DESC, title ASC"
            )
        else:
            rows = await self.db.fetchall(
                "SELECT * FROM groups ORDER BY connected DESC, last_seen DESC, title ASC"
            )
        return [self._row_to_group(r) for r in rows]

    # ── Log group & event logs ────────────────────────────────────────

    async def get_log_group(self) -> int | None:
        val = await self.db.get("config", "log_group_id")
        if val is None:
            return None
        try:
            return int(val)
        except (TypeError, ValueError):
            return None

    async def set_log_group(self, chat_id: int) -> None:
        await self.db.set("config", "log_group_id", int(chat_id))

    async def add_log(
        self,
        message: str,
        *,
        level: str = "INFO",
        category: str = "system",
        chat_id: int | None = None,
        chat_title: str = "",
        actor_id: int | None = None,
        actor_name: str = "",
    ) -> int:
        now = time.time()
        cur = await self.db.execute(
            "INSERT INTO event_logs("
            "created_at, level, category, chat_id, chat_title, "
            "actor_id, actor_name, message"
            ") VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (
                now,
                str(level or "INFO").upper(),
                str(category or "system").lower(),
                int(chat_id) if chat_id is not None else None,
                str(chat_title or ""),
                int(actor_id) if actor_id is not None else None,
                str(actor_name or ""),
                str(message or ""),
            ),
        )
        row_id = int(cur.lastrowid or 0)
        if row_id % 50 == 0:
            await self.db.execute(
                "DELETE FROM event_logs WHERE id NOT IN ("
                "SELECT id FROM event_logs ORDER BY id DESC LIMIT ?"
                ")",
                (MAX_STORED_LOGS,),
            )
        return row_id

    async def list_logs(
        self,
        *,
        limit: int = 100,
        chat_id: int | None = None,
        category: str | None = None,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit or 100), 500))
        clauses: list[str] = []
        params: list[Any] = []
        if chat_id is not None:
            clauses.append("chat_id=?")
            params.append(int(chat_id))
        if category and category.lower() != "all":
            clauses.append("category=?")
            params.append(category.lower())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(safe_limit)
        rows = await self.db.fetchall(
            f"SELECT * FROM event_logs {where} ORDER BY id DESC LIMIT ?",
            tuple(params),
        )
        return [
            {
                "id": int(r["id"]),
                "created_at": float(r["created_at"]),
                "level": str(r["level"]),
                "category": str(r["category"]),
                "chat_id": int(r["chat_id"]) if r["chat_id"] is not None else None,
                "chat_title": str(r["chat_title"] or ""),
                "actor_id": int(r["actor_id"]) if r["actor_id"] is not None else None,
                "actor_name": str(r["actor_name"] or ""),
                "message": str(r["message"]),
            }
            for r in rows
        ]

    async def clear_logs(self) -> None:
        await self.db.execute("DELETE FROM event_logs")
