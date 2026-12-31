"""写入幂等回执与可重试索引投影。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import TypeVar

from aidev_memory_engine.domain.delivery import AppliedWrite, WriteTicket
from aidev_memory_engine.domain.exceptions import ConflictError
from aidev_memory_engine.domain.models import MemoryItem

from .database import Database, record

_T = TypeVar("_T")


class SQLiteReceipts:
    def __init__(self, db: Database) -> None:
        self.db = db

    def lookup(self, ticket: WriteTicket | None) -> AppliedWrite | None:
        if ticket is None:
            return None
        row = self.db.one("SELECT fingerprint,action,mid FROM receipts WHERE key=?", (ticket.key,))
        if row is None:
            return None
        if row["fingerprint"] != ticket.fingerprint:
            raise ConflictError("同一幂等键不能用于不同的记忆写入")
        return AppliedWrite(row["action"], row["mid"])

    def run_idempotent(
        self,
        ticket: WriteTicket | None,
        operation: Callable[[], tuple[_T, AppliedWrite]],
    ) -> tuple[_T | None, AppliedWrite | None]:
        with self.db.transaction() as conn:
            previous = self.lookup(ticket)
            if previous is not None:
                return None, previous
            result, applied = operation()
            if ticket:
                if not applied.action:
                    raise ConflictError("缺少写入结果")
                conn.execute(
                    "INSERT INTO receipts VALUES (?,?,?,?)",
                    (ticket.key, ticket.fingerprint, applied.action, applied.memory_id),
                )
            return result, None


class SQLiteProjectionQueue:
    def __init__(self, db: Database) -> None:
        self.db = db

    def begin_projection(self, record: MemoryItem, *, expires_at: datetime) -> int | None:
        with self.db.transaction() as conn:
            row = conn.execute(
                "INSERT INTO projections(mid,expires) SELECT mid,? FROM records WHERE id=? AND generation=?",
                (expires_at.timestamp(), record.id, record.index_generation),
            )
            return row.lastrowid if row.rowcount else None

    def finish_projection(
        self,
        record: MemoryItem,
        *,
        attempt_id: int,
        now: datetime,
        primary: bool = True,
        retry_at: datetime | None = None,
        error: str = "",
    ) -> bool:
        with self.db.transaction() as conn:
            done = conn.execute("DELETE FROM projections WHERE id=? AND mid=?", (attempt_id, record.memory_id))
            current = self.db.one("SELECT generation FROM records WHERE id=?", (record.id,))
            if not done.rowcount or not current or current[0] != record.index_generation:
                conn.execute("UPDATE records SET pending=1,due=0 WHERE id=?", (record.id,))
                return False
            if retry_at is not None:
                conn.execute("UPDATE records SET pending=1,due=? WHERE id=?", (retry_at.timestamp(), record.id))
                return False
            if primary:
                conn.execute("UPDATE records SET pending=0 WHERE id=?", (record.id,))
            return True

    def recover_expired(self, *, now: datetime, limit: int) -> None:
        with self.db.transaction() as conn:
            args = (now.timestamp(), limit)
            expired = "SELECT id FROM projections WHERE expires<=? ORDER BY expires,id LIMIT ?"
            conn.execute(
                f"UPDATE records SET pending=1,due=0 WHERE mid IN (SELECT mid FROM projections WHERE id IN ({expired}))",
                args,
            )
            conn.execute(f"DELETE FROM projections WHERE id IN ({expired})", args)

    def list_pending_outbox_records(self, *, now: datetime, limit: int) -> list[MemoryItem]:
        rows = self.db.rows(
            "SELECT * FROM records WHERE pending=1 AND due<=? ORDER BY due,id LIMIT ?", (now.timestamp(), limit)
        )
        return [record(row) for row in rows]
