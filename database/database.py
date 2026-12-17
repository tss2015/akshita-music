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
            else "data/tss_music.db"
        )
        if not raw_path.strip():
            raw_path = "data/tss_music.db"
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
                role TEXT NOT NULL
            )"""
        )

    async def execute(self, sql: str, params=()):
        async with self.lock:
            conn = self._require_conn()
            cur = conn.execute(sql, params)
            if not sql.lstrip().upper().startswith(("SELECT", "PRAGMA")):
                conn.commit()
            return cur

    async def get(self, namespace: str, key: str):
        async with self.lock:
            conn = self._require_conn()
            cur = conn.execute(
                "SELECT value FROM kv WHERE namespace=? AND key=?",
                (namespace, key),
            )
            row = cur.fetchone()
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
        async with self.lock:
            conn = self._require_conn()
            cur = conn.execute("SELECT name, value FROM stats")
            rows = cur.fetchall()
        return {r[0]: r[1] for r in rows}

    async def close(self) -> None:
        async with self.lock:
            if self.conn is not None:
                self.conn.close()
                self.conn = None
