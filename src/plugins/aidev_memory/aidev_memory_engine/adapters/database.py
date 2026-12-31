"""本地存储共享同一连接，嵌套操作沿用外层短事务。"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aidev_memory_engine.domain.models import MemoryItem


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def encode(value: object) -> str:
    def serialize(item: object) -> str:
        if isinstance(item, datetime):
            return item.isoformat()
        raise TypeError(f"不能序列化 {type(item).__name__}")

    return json.dumps(value, ensure_ascii=False, allow_nan=False, default=serialize, separators=(",", ":"))


def placeholders(values: Sequence[str]) -> str:
    return ",".join("?" for _ in values)


def record(row: sqlite3.Row) -> MemoryItem:
    data = json.loads(row["data"])
    for field in ("last_cited_at", "created_at", "updated_at"):
        if data[field]:
            data[field] = datetime.fromisoformat(data[field])
    data.update(id=row["id"], evidence_refs=tuple(data["evidence_refs"]), index_pending=bool(row["pending"]))
    return MemoryItem(**data)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    id INTEGER PRIMARY KEY, mid TEXT UNIQUE NOT NULL, tenant TEXT NOT NULL, scope TEXT NOT NULL,
    active INTEGER NOT NULL, generation INTEGER NOT NULL,
    pending INTEGER NOT NULL DEFAULT 1, due REAL NOT NULL DEFAULT 0, data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS records_scope ON records(scope,active);
CREATE INDEX IF NOT EXISTS records_projection ON records(pending,due);
CREATE TABLE IF NOT EXISTS relations (
    tenant TEXT NOT NULL, src TEXT NOT NULL, dst TEXT NOT NULL, kind TEXT NOT NULL, metadata TEXT NOT NULL,
    PRIMARY KEY (tenant,src,dst,kind)
);
CREATE INDEX IF NOT EXISTS relations_dst ON relations(tenant,dst,kind);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, tenant TEXT NOT NULL, mid TEXT NOT NULL, data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_mid ON events(tenant,mid,id);
CREATE TABLE IF NOT EXISTS receipts (
    key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, action TEXT NOT NULL, mid TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS projections (
    id INTEGER PRIMARY KEY AUTOINCREMENT, mid TEXT NOT NULL, expires REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS projections_expires ON projections(expires);
CREATE TABLE IF NOT EXISTS behavior (tenant TEXT, mid TEXT, data TEXT NOT NULL, PRIMARY KEY (tenant,mid));
CREATE TABLE IF NOT EXISTS catalogs (scope TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS maintenance (
    scope TEXT PRIMARY KEY, pending INTEGER NOT NULL, updated REAL NOT NULL, data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS maintenance_pending ON maintenance(pending,updated);
CREATE TABLE IF NOT EXISTS sessions (
    key TEXT PRIMARY KEY, due REAL, lease TEXT NOT NULL DEFAULT '', lease_until REAL NOT NULL DEFAULT 0,
    batch TEXT NOT NULL DEFAULT '', through_id INTEGER NOT NULL DEFAULT 0, plan TEXT, history TEXT, history_until REAL
);
CREATE INDEX IF NOT EXISTS sessions_due ON sessions(due);
CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY, session TEXT NOT NULL, delivery TEXT NOT NULL UNIQUE,
    fingerprint TEXT NOT NULL, payload TEXT, context TEXT, chars INTEGER NOT NULL, completed REAL
);
CREATE INDEX IF NOT EXISTS turns_pending ON turns(session,completed,id);
"""


class Database:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if not self.path:
            raise ValueError("数据库路径不能为空")
        if self.path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False, timeout=10)
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(_SCHEMA)
        except BaseException:
            self._conn.close()
            raise

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._conn.in_transaction:
                yield self._conn
                return
            with self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                yield self._conn

    def rows(self, sql: str, args: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, args).fetchall()

    def one(self, sql: str, args: Sequence[Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, args).fetchone()

    def put(self, item: MemoryItem) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE records SET data=?, active=?, generation=?, pending=?, due=0 WHERE id=?",
                (encode(asdict(item)), item.is_active, item.index_generation, item.index_pending, item.id),
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()
