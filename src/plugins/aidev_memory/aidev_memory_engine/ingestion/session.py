# -*- coding: utf-8 -*-
"""会话采集、抽取调度与确认（支持完整问答携带脱敏工具调用轨迹）。"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from aidev_memory_engine.domain.exceptions import ValidationError
from aidev_memory_engine.domain.models import (
    BufferAppendResult,
    MemoryScope,
    RawToolCallInput,
    RawTurnInput,
    SessionBatch,
    SessionContextMeta,
    WriteMemoryCommand,
    WriteOutcome,
)
from aidev_memory_engine.ingestion.redactor import GatewayRedactor
from aidev_memory_engine.ports import TaskDispatcherPort
from aidev_memory_engine.storage import SessionJournal

logger = logging.getLogger(__name__)


def compute_turn_hash(*, session_key: str, message_id: str, content: str) -> str:
    """生成幂等去重摘要，防止客户端网络重试导致同一轮对话被重复入队。"""
    raw = json.dumps([session_key, message_id, content], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _serialize_raw_turn(turn: RawTurnInput) -> dict[str, Any]:
    return {
        "message_id": turn.message_id,
        "role": turn.role,
        "content": turn.content,
        "tool_call_id": turn.tool_call_id,
        "tool_name": turn.tool_name,
        "tool_calls": [
            {
                "id": tc.tool_call_id,
                "name": tc.tool_name,
                "arguments_text": tc.arguments_text,
                "result_text": tc.result_text,
            }
            for tc in turn.tool_calls
        ],
    }


def _estimate_turn_chars(turn: RawTurnInput) -> int:
    total = len(turn.content)
    for tc in turn.tool_calls:
        total += len(tc.tool_name) + len(tc.arguments_text) + len(tc.result_text)
    return max(total, 1)


class MemoryIngestService:
    """会话采集与抽取自闭环模块：追加轮次 → 静默超时巡检 → peek/抽取/写库/commit 推进游标。"""

    def __init__(
        self,
        *,
        session_buffer: SessionJournal,
        extract: Callable[[MemoryScope, str, SessionBatch], list[WriteMemoryCommand]],
        redactor: GatewayRedactor,
        dispatcher: TaskDispatcherPort,
        write: Callable[[MemoryScope, WriteMemoryCommand], WriteOutcome],
    ) -> None:
        self._buffer = session_buffer
        self._extract = extract
        self._redactor = redactor
        self._dispatcher = dispatcher
        self._write = write

    def _redact_tool_calls(self, tool_calls: tuple[RawToolCallInput, ...]) -> tuple[RawToolCallInput, ...]:
        cleaned: list[RawToolCallInput] = []
        for call in tool_calls:
            name = (call.tool_name or "").strip()
            if not name:
                continue
            cleaned.append(
                replace(
                    call,
                    tool_name=name,
                    arguments_text=self._redactor.redact_text(call.arguments_text),
                    result_text=self._redactor.redact_text(call.result_text),
                )
            )
        return tuple(cleaned)

    def receive_round(
        self, scope: MemoryScope, *, session_id: str, user: RawTurnInput, assistant: RawTurnInput
    ) -> BufferAppendResult:
        """完整问答按一个接收凭据入队，保留并脱敏助手侧工具调用轨迹，支撑排障经验自动沉淀。"""
        scope.require_scope("memory:write")
        if not scope.allow_auto_write:
            return BufferAppendResult(False, 0, 0, False, "auto_write_disabled")
        if user.role != "user" or assistant.role != "assistant" or not user.message_id or not assistant.message_id:
            raise ValidationError("完整问答需要用户和助手各自的消息 ID")

        redacted_user = replace(user, content=self._redactor.redact_text(user.content), tool_calls=())
        redacted_assistant = replace(
            assistant,
            content=self._redactor.redact_text(assistant.content),
            tool_calls=self._redact_tool_calls(assistant.tool_calls),
        )
        if not redacted_user.content.strip() or (
            not redacted_assistant.content.strip() and not redacted_assistant.tool_calls
        ):
            return BufferAppendResult(False, 0, 0, False, "empty_or_redacted")

        messages = [_serialize_raw_turn(redacted_user), _serialize_raw_turn(redacted_assistant)]
        session_key = f"{scope.session_scope_key}:{session_id}"
        meta = SessionContextMeta.from_scope(scope, session_id=session_id)
        result = self._buffer.append_turn(
            session_key=session_key,
            turn_payload={"role": "round", "message_id": assistant.message_id, "messages": messages},
            turn_hash=compute_turn_hash(session_key=session_key, message_id=assistant.message_id, content="round"),
            char_length=_estimate_turn_chars(redacted_user) + _estimate_turn_chars(redacted_assistant),
            session_meta=meta,
        )
        if result.should_flush:
            self._dispatch(meta)
        return result

    def receive_turn(
        self,
        scope: MemoryScope,
        *,
        session_id: str,
        turn: RawTurnInput,
        defer_flush: bool = False,
        inline: bool = False,
    ) -> tuple[BufferAppendResult, int]:
        """一次只选择一种抽取方式。首条消息延后阈值触发，空闲扫描不受影响。"""
        result = self.ingest_turn(scope, session_id=session_id, turn=turn, dispatch=not (inline or defer_flush))
        if inline and not defer_flush and result.should_flush:
            return result, len(self.flush_session(scope, session_id=session_id))
        return result, 0

    def ingest_turn(
        self,
        scope: MemoryScope,
        *,
        session_id: str,
        turn: RawTurnInput,
        now_ts: float | None = None,
        dispatch: bool = True,
    ) -> BufferAppendResult:
        """上报一轮原始对话：allow_auto_write=False 安全跳过，纯私密块直接丢弃，否则入缓冲并判冲刷。"""
        scope.require_scope("memory:write")
        if not scope.allow_auto_write:
            return BufferAppendResult(
                deduplicated=False,
                buffered_turns=0,
                buffered_chars=0,
                should_flush=False,
                flush_reason="auto_write_disabled",
            )

        precheck = self._redactor.redact(turn.content, strict_team=False)
        if precheck.dropped and not turn.tool_calls:
            return BufferAppendResult(
                deduplicated=False,
                buffered_turns=0,
                buffered_chars=0,
                should_flush=False,
                flush_reason="empty_or_redacted",
            )
        if not turn.content.strip() and not turn.tool_calls:
            return BufferAppendResult(
                deduplicated=False,
                buffered_turns=0,
                buffered_chars=0,
                should_flush=False,
                flush_reason="empty_or_redacted",
            )

        session_key = f"{scope.session_scope_key}:{session_id}"
        turn = replace(
            turn,
            content=precheck.text,
            tool_calls=self._redact_tool_calls(turn.tool_calls),
        )
        turn_payload = _serialize_raw_turn(turn)
        char_length = _estimate_turn_chars(turn)
        turn_hash = compute_turn_hash(
            session_key=session_key,
            message_id=turn.message_id,
            content=turn.content,
        )
        meta = SessionContextMeta.from_scope(scope, session_id=session_id)

        result = self._buffer.append_turn(
            session_key=session_key,
            turn_hash=turn_hash,
            turn_payload=turn_payload,
            char_length=char_length,
            now_ts=now_ts,
            session_meta=meta,
        )
        if dispatch and result.should_flush:
            self._dispatch(meta)
        return result

    def scan_idle_sessions(self, *, now_ts: float | None = None, limit: int = 100) -> list[SessionContextMeta]:
        """扫描超过静默阈值的缓冲会话并还原上下文元数据。"""
        return self._buffer.claim_idle_sessions(now_ts=now_ts, limit=limit)

    def dispatch_idle_sessions(self, *, now_ts: float | None = None, limit: int = 100) -> int:
        """扫描并派发静默超时的会话。"""
        metas = self.scan_idle_sessions(now_ts=now_ts, limit=limit)
        return sum(self._dispatch(meta) for meta in metas)

    def _dispatch(self, meta: SessionContextMeta) -> bool:
        try:
            self._dispatcher.dispatch_ingest_session(meta)
        except Exception:
            logger.warning("会话已接收，任务投递失败，静默扫描将重试")
            return False
        return True

    def flush_session(self, scope: MemoryScope, *, session_id: str, drain: bool = False) -> list[WriteOutcome]:
        """工作进程每次提交一批，本地客户端可同步处理积压。"""
        scope.require_scope("memory:write")
        if not scope.allow_auto_write:
            return []
        outcomes: list[WriteOutcome] = []
        session_key = f"{scope.session_scope_key}:{session_id}"
        while True:
            batch = self._flush_batch(scope, session_id, session_key)
            if batch is None:
                return outcomes
            outcomes.extend(batch)
            next_meta = self._buffer.get_session_meta(session_key=session_key)
            if next_meta is None:
                return outcomes
            if not drain:
                self._dispatch(next_meta)
                return outcomes

    def _flush_batch(self, scope: MemoryScope, session_id: str, session_key: str) -> list[WriteOutcome] | None:
        """提交成功前保留原批次，未领取时停止，不空转。"""
        with self._buffer.processing(session_key=session_key) as claimed:
            if not claimed:
                return None
            batch = self._buffer.peek_batch(
                session_key=session_key, reference_window=5, lease=claimed if isinstance(claimed, str) else ""
            )
            if not batch.turns:
                return None
            if batch.context is not None:
                scope = batch.context.to_worker_scope()
            commands = batch.commands
            if commands is None:
                extracted = self._extract(scope, session_id, batch.for_extraction())
                commands = self._buffer.checkpoint(batch, [self._clean(command) for command in extracted])
            outcomes = [self._write(scope, command) for command in commands]
            committed = self._buffer.commit_batch(batch)
        return outcomes if committed else None

    def _clean(self, command: WriteMemoryCommand) -> WriteMemoryCommand:
        return replace(
            command,
            summary=self._redactor.redact_text(command.summary),
            details=self._redactor.redact_text(command.details),
            conditions=self._redactor.redact_text(command.conditions),
        )
