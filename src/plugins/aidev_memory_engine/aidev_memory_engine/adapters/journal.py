"""本地会话收件箱。模型调用时只保留租约，确认前核对全部候选回执。"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import uuid4

from aidev_memory_engine.domain.delivery import digest
from aidev_memory_engine.domain.exceptions import ConflictError
from aidev_memory_engine.domain.models import BufferAppendResult, SessionBatch, SessionContextMeta, WriteMemoryCommand
from aidev_memory_engine.ingestion.batch import batch_size, expected_tickets, freeze_plan, read_commands

from .database import Database, encode, placeholders


class SQLiteJournal:
    def __init__(self, db: Database, *, max_turns: int, max_chars: int, idle_seconds: int) -> None:
        self.db = db
        self.max_turns = max_turns
        self.max_chars = max_chars
        self.idle = max(1, idle_seconds)

    def append_turn(
        self,
        *,
        session_key: str,
        turn_hash: str,
        turn_payload: dict[str, Any],
        char_length: int,
        now_ts: float | None = None,
        session_meta: SessionContextMeta | None = None,
    ) -> BufferAppendResult:
        if session_meta is None:
            raise ValueError("持久会话必须提供可恢复的上下文")
        now = time.time() if now_ts is None else now_ts
        fingerprint = digest(turn_payload)
        mid = turn_payload.get("message_id")
        delivery = digest(session_key, turn_payload.get("role"), mid or [turn_hash, fingerprint])
        with self.db.transaction() as conn:
            if not mid:
                conn.execute("DELETE FROM turns WHERE delivery=? AND completed<=?", (delivery, now - 86400))
            existing = self.db.one("SELECT fingerprint FROM turns WHERE delivery=?", (delivery,))
            if existing and existing["fingerprint"] != fingerprint:
                raise ConflictError("同一会话和角色的消息 ID 已被其他内容使用")
            if not existing:
                conn.execute("INSERT OR IGNORE INTO sessions(key) VALUES (?)", (session_key,))
                conn.execute(
                    "INSERT INTO turns(session,delivery,fingerprint,payload,context,chars) VALUES (?,?,?,?,?,?)",
                    (
                        session_key,
                        delivery,
                        fingerprint,
                        encode(turn_payload),
                        encode(session_meta.to_payload()),
                        char_length,
                    ),
                )
            count, chars = self.db.one(
                "SELECT count(*),coalesce(sum(chars),0) FROM turns WHERE session=? AND completed IS NULL",
                (session_key,),
            )
            result = BufferAppendResult.measure(
                count, chars, max_turns=self.max_turns, max_chars=self.max_chars, duplicate=existing is not None
            )
            if not existing:
                conn.execute(
                    "UPDATE sessions SET due=? WHERE key=? AND (due IS NULL OR (batch='' AND ?))",
                    (now + self.idle, session_key, not result.should_flush),
                )
            return result

    @contextmanager
    def processing(self, *, session_key: str) -> Iterator[str]:
        lease = uuid4().hex
        now = time.time()
        with self.db.transaction() as conn:
            claimed = conn.execute(
                "UPDATE sessions SET lease=?, lease_until=? WHERE key=? AND lease_until<=? AND due IS NOT NULL",
                (lease, now + self.idle, session_key, now),
            ).rowcount
        try:
            yield lease if claimed else ""
        finally:
            if claimed:
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE sessions SET lease='', lease_until=0 WHERE key=? AND lease=?", (session_key, lease)
                    )

    def peek_batch(self, *, session_key: str, reference_window: int = 5, lease: str = "") -> SessionBatch:
        with self.db.transaction() as conn:
            state = self.db.one("SELECT * FROM sessions WHERE key=?", (session_key,))
            if not state or state["due"] is None:
                return SessionBatch(session_key, (), (), reference_window)
            if state["lease"] != lease:
                raise ConflictError("会话处理权已变更")
            batch_id = state["batch"]
            rows = self.db.rows(
                "SELECT id,context,payload,chars FROM turns WHERE session=? AND completed IS NULL AND (?=0 OR id<=?) ORDER BY id LIMIT ?",
                (session_key, state["through_id"], state["through_id"], -1 if batch_id else max(256, self.max_turns)),
            )
            if not batch_id:
                size = batch_size(
                    ((json.loads(r["context"]), json.loads(r["payload"]), r["chars"]) for r in rows),
                    max_turns=self.max_turns,
                    max_chars=self.max_chars,
                )
                rows = rows[:size]
                batch_id = uuid4().hex
                conn.execute(
                    "UPDATE sessions SET batch=?,through_id=? WHERE key=?", (batch_id, rows[-1]["id"], session_key)
                )
            if not rows:
                raise ConflictError("会话批次缺少已接收消息")
            raw = json.loads(rows[0]["context"])
            history = ()
            if reference_window and (state["history_until"] or 0) > time.time():
                previous = json.loads(state["history"])
                if previous["context"] == digest(raw):
                    history = tuple(previous["turns"][-reference_window:])
            return SessionBatch(
                session_key,
                history,
                tuple(json.loads(r["payload"]) for r in rows),
                reference_window,
                batch_id,
                SessionContextMeta.from_payload(raw),
                read_commands(json.loads(state["plan"] or "null")),
                lease,
            )

    def checkpoint(self, batch: SessionBatch, commands: list[WriteMemoryCommand]) -> tuple[WriteMemoryCommand, ...]:
        with self.db.transaction() as conn:
            row = self.db.one(
                "SELECT plan FROM sessions WHERE key=? AND batch=? AND lease=?",
                (batch.session_key, batch.batch_id, batch.lease),
            )
            if not row or not batch.batch_id or not batch.context:
                raise ConflictError("抽取批次已失效")
            if row["plan"] is not None:
                return read_commands(json.loads(row["plan"])) or ()
            plan = freeze_plan(batch.batch_id, batch.context, commands)
            conn.execute("UPDATE sessions SET plan=? WHERE key=?", (encode(plan), batch.session_key))
            return read_commands(plan) or ()

    def commit_batch(self, batch: SessionBatch) -> bool:
        with self.db.transaction() as conn:
            state = self.db.one(
                "SELECT through_id,plan FROM sessions WHERE key=? AND batch=? AND lease=?",
                (batch.session_key, batch.batch_id, batch.lease),
            )
            if not batch.batch_id or not state or state["plan"] is None:
                return False
            rows = self.db.rows(
                "SELECT payload,context FROM turns WHERE session=? AND completed IS NULL AND id<=? ORDER BY id",
                (batch.session_key, state["through_id"]),
            )
            if not rows or tuple(json.loads(r["payload"]) for r in rows) != batch.turns:
                raise ConflictError("批次内容已变化")
            context = json.loads(rows[0]["context"])
            expected = expected_tickets(json.loads(state["plan"]), SessionContextMeta.from_payload(context))
            receipts = self.db.rows(
                f"SELECT key,fingerprint FROM receipts WHERE key IN ({placeholders(list(expected))})", list(expected)
            )
            if dict(receipts) != expected:
                raise ConflictError("仍有候选未提交，拒绝确认会话")
            now = time.time()
            conn.execute(
                "UPDATE turns SET completed=?, payload=NULL,context=NULL WHERE session=? AND completed IS NULL AND id<=?",
                (now, batch.session_key, state["through_id"]),
            )
            history = encode({"turns": batch.next_history, "context": digest(context)})
            conn.execute(
                "UPDATE sessions SET batch='', plan=NULL, through_id=0, history=?, history_until=?, "
                "due=CASE WHEN EXISTS(SELECT 1 FROM turns WHERE session=? AND completed IS NULL) THEN ? END WHERE key=?",
                (history, now + 86400, batch.session_key, now, batch.session_key),
            )
            return True

    def get_session_meta(self, *, session_key: str) -> SessionContextMeta | None:
        row = self.db.one(
            "SELECT context FROM turns WHERE session=? AND completed IS NULL ORDER BY id LIMIT 1", (session_key,)
        )
        return SessionContextMeta.from_payload(json.loads(row["context"])) if row else None

    def claim_idle_sessions(self, *, now_ts: float | None = None, limit: int = 100) -> list[SessionContextMeta]:
        now = time.time() if now_ts is None else now_ts
        with self.db.transaction() as conn:
            conn.execute("UPDATE sessions SET history=NULL,history_until=NULL WHERE history_until<=?", (now,))
            selected = self.db.rows(
                "SELECT key, (SELECT context FROM turns WHERE session=sessions.key AND completed IS NULL "
                "ORDER BY id LIMIT 1) AS context FROM sessions WHERE due<=? AND lease_until<=? ORDER BY due,key LIMIT ?",
                (now, now, limit),
            )
            keys = [row["key"] for row in selected]
            if keys:
                conn.execute(f"UPDATE sessions SET due=? WHERE key IN ({placeholders(keys)})", (now + self.idle, *keys))
            return [SessionContextMeta.from_payload(json.loads(row["context"])) for row in selected if row["context"]]
