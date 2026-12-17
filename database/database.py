from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path


class Database:
    def __init__(self, url: str):
        raw_path = (
            url.removeprefix("sqlite:///")
            if isinstance(url, str) and url.startswith("sqlite:///")
            else "data/akshita_music.db"
        )
        if not raw_path.strip():
            raw_path = "data/akshita_music.db"
        self._is_memory = raw_path == ":memory:"
        self.path = Path(raw_path)
        if not self._is_memory:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn: sqlite3.Connection | None = None
        self.lock = asyncio.Lock()

    def _require_conn(self) -> sqlite3.Connection:
        if self.conn is None:
            raise RuntimeError("Database is not connected")
        return self.conn

    async def _ensure_column(self, table: str, column: str, ddl: str) -> None:
        rows = await self.fetchall(f"PRAGMA table_info({table})")
        existing = {row["name"] for row in rows}
        if column not in existing:
            await self.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    async def connect(self) -> None:
        target: str | Path = ":memory:" if self._is_memory else self.path
        self.conn = sqlite3.connect(target, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        if not self._is_memory:
            await self.execute("PRAGMA journal_mode=WAL")
        await self.execute(
            """CREATE TABLE IF NOT EXISTS kv (
                namespace TEXT NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                PRIMARY KEY(namespace, key)
            )"""
        )
        await self.execute(
            """CREATE TABLE IF NOT EXISTS stats (
                name TEXT PRIMARY KEY,
                value INTEGER NOT NULL DEFAULT 0
            )"""
        )
        await self.execute(
            """CREATE TABLE IF NOT EXISTS admins (
                telegram_id INTEGER PRIMARY KEY,
                role TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                added_by INTEGER NOT NULL DEFAULT 0,
                added_at REAL NOT NULL DEFAULT 0
            )"""
        )
        await self._ensure_column("admins", "name", "TEXT NOT NULL DEFAULT ''")
        await self._ensure_column("admins", "added_by", "INTEGER NOT NULL DEFAULT 0")
        await self._ensure_column("admins", "added_at", "REAL NOT NULL DEFAULT 0")
        await self.execute(
            """CREATE TABLE IF NOT EXISTS groups (
                chat_id INTEGER PRIMARY KEY,
                title TEXT NOT NULL DEFAULT '',
                username TEXT NOT NULL DEFAULT '',
                chat_type TEXT NOT NULL DEFAULT 'group',
                invite_link TEXT NOT NULL DEFAULT '',
                members_count INTEGER NOT NULL DEFAULT 0,
                connected INTEGER NOT NULL DEFAULT 1,
                added_at REAL NOT NULL DEFAULT 0,
                last_seen REAL NOT NULL DEFAULT 0
            )"""
        )
        await self.execute(
            """CREATE TABLE IF NOT EXISTS event_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                level TEXT NOT NULL DEFAULT 'INFO',
                category TEXT NOT NULL DEFAULT 'system',
                chat_id INTEGER,
                chat_title TEXT NOT NULL DEFAULT '',
                actor_id INTEGER,
                actor_name TEXT NOT NULL DEFAULT '',
                message TEXT NOT NULL
            )"""
        )
        await self.execute(
            "CREATE INDEX IF NOT EXISTS idx_event_logs_created "
            "ON event_logs(created_at DESC)"
        )
        await self.execute(
            "CREATE INDEX IF NOT EXISTS idx_event_logs_chat "
            "ON event_logs(chat_id, created_at DESC)"
        )

    async def execute(self, sql: str, params=()):
        async with self.lock:
            conn = self._require_conn()
            cur = conn.execute(sql, params)
            if not sql.lstrip().upper().startswith(("SELECT", "PRAGMA")):
                conn.commit()
            return cur

    async def fetchone(self, sql: str, params=()):
        async with self.lock:
            conn = self._require_conn()
            cur = conn.execute(sql, params)
            return cur.fetchone()

    async def fetchall(self, sql: str, params=()):
        async with self.lock:
            conn = self._require_conn()
            cur = conn.execute(sql, params)
            return cur.fetchall()

    async def get(self, namespace: str, key: str):
        row = await self.fetchone(
            "SELECT value FROM kv WHERE namespace=? AND key=?",
            (namespace, key),
        )
        return json.loads(row[0]) if row else None

    async def set(self, namespace: str, key: str, value) -> None:
        await self.execute(
            "INSERT INTO kv(namespace, key, value) VALUES(?, ?, ?) "
            "ON CONFLICT(namespace, key) DO UPDATE SET value=excluded.value",
            (namespace, key, json.dumps(value)),
        )

    async def incr(self, name: str, amount: int = 1) -> None:
        await self.execute(
            "INSERT INTO stats(name, value) VALUES(?, ?) "
            "ON CONFLICT(name) DO UPDATE SET value=value+excluded.value",
            (name, amount),
        )

    async def stats(self) -> dict[str, int]:
        rows = await self.fetchall("SELECT name, value FROM stats")
        return {r[0]: r[1] for r in rows}

    async def close(self) -> None:
        async with self.lock:
            if self.conn is not None:
                self.conn.close()
                self.conn = None
