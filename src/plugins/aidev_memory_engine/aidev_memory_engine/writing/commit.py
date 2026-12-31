# -*- coding: utf-8 -*-
"""写侧提交辅助：幂等短事务提交、CoW 修订公共校验及写后索引与单作用域治理派发。"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

from aidev_memory_engine.domain.delivery import AppliedWrite, WriteTicket
from aidev_memory_engine.domain.enums import MemoryType
from aidev_memory_engine.domain.exceptions import MemoryNotFoundError, ValidationError
from aidev_memory_engine.domain.models import MemoryItem, MemoryScope, WriteOutcome, normalize_details
from aidev_memory_engine.domain.visibility import is_record_readable
from aidev_memory_engine.ingestion.redactor import GatewayRedactor
from aidev_memory_engine.ports import TaskDispatcherPort
from aidev_memory_engine.retrieval.projection import MemoryIndexProjector
from aidev_memory_engine.storage import RecordReader, RecordWriter, WriteReceipts

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class WriteCommitter:
    """短事务幂等提交器：模型推理与外部任务派发均在事务之外执行。"""

    receipts: WriteReceipts
    reader: RecordReader

    def _replay(self, scope: MemoryScope, applied: AppliedWrite) -> WriteOutcome:
        # 回执不保存原文，旧版本被替换、遗忘或权限改变时不能从重试接口读回。
        record = None
        if applied.memory_id and ("memory:read" in scope.scopes or "*" in scope.scopes):
            current = self.reader.get_active_record(tenant_id=scope.tenant_id, memory_id=applied.memory_id)
            if current and is_record_readable(current, scope):
                record = current
        return WriteOutcome(action="SKIP", record=record, reason="idempotent_replay")

    def replay(self, scope: MemoryScope, ticket: WriteTicket | None) -> WriteOutcome | None:
        applied = self.receipts.lookup(ticket)
        return self._replay(scope, applied) if applied else None

    def execute(
        self,
        scope: MemoryScope,
        ticket: WriteTicket | None,
        save: Callable[[], WriteOutcome],
    ) -> WriteOutcome:
        def _run() -> tuple[WriteOutcome, AppliedWrite]:
            outcome = save()
            return outcome, AppliedWrite(outcome.action, outcome.record.memory_id if outcome.record else "")

        outcome, replayed = self.receipts.run_idempotent(ticket, _run)
        if replayed is not None:
            return self._replay(scope, replayed)
        assert outcome is not None
        return outcome


def assert_edit_has_changes(
    *,
    summary: str | None,
    details: str | None,
    conditions: str | None,
) -> None:
    """校验编辑请求至少包含一项待修改字段。"""
    if summary is None and details is None and conditions is None:
        raise ValidationError("编辑记忆至少需要提供 summary、details 或 conditions 中的一项")


def apply_content_update(
    *,
    writer: RecordWriter,
    redactor: GatewayRedactor,
    scope: MemoryScope,
    record: MemoryItem,
    summary: str | None,
    details: str | None,
    conditions: str | None,
    event_type: str,
) -> tuple[MemoryItem, MemoryItem]:
    """在单作用域锁内执行脱敏并写时新建版本。"""
    if conditions is not None and conditions.strip() and record.memory_type != MemoryType.EXPERIENCE:
        raise ValidationError("conditions（适用条件）仅允许用于 experience 类型记忆")

    strict_team = record.is_team
    if summary is None:
        clean_summary = record.summary
    else:
        redacted_summary = redactor.redact(summary, strict_team=strict_team)
        if redacted_summary.dropped or not redacted_summary.text.strip():
            raise ValidationError("编辑后的记忆摘要为空或全部命中私密块规则")
        clean_summary = redacted_summary.text.strip()

    next_details = (
        None if details is None else normalize_details(redactor.redact(details, strict_team=strict_team).text)
    )
    redacted_conditions = (
        redactor.redact(conditions, strict_team=strict_team).text.strip()[:400] if conditions is not None else None
    )

    new_item, old_item = writer.update_record_content(
        tenant_id=scope.tenant_id,
        memory_id=record.memory_id,
        summary=clean_summary,
        details=next_details,
        conditions=redacted_conditions,
        actor_id=scope.actor_id,
        mark_user_edited=True,
        event_type=event_type,
        origin_type=record.origin_type,
    )
    if new_item is None or old_item is None:
        raise MemoryNotFoundError("记忆不存在或已失效")
    return new_item, old_item


def schedule_scope_drain(
    dispatcher: TaskDispatcherPort,
    *,
    tenant_id: str,
    scope_key: str,
) -> bool:
    """派发单作用域四级状态机排空任务，投递异常保留数据库待办供巡检兜底。"""
    try:
        dispatcher.dispatch_drain_scope(tenant_id=tenant_id, scope_key=scope_key)
    except Exception:
        logger.warning("治理投递失败，保留数据库待办 scope_key=%s", scope_key)
        return False
    return True


def schedule_downstream_scopes(
    reader: RecordReader,
    dispatcher: TaskDispatcherPort,
    *,
    tenant_id: str,
    retired_ids: list[str],
    exclude_scope_keys: set[str] | None = None,
) -> None:
    """为跨作用域依赖已退役源记忆的下游派生记忆立即派发目标作用域复核排空。"""
    if not retired_ids:
        return
    seen = set(exclude_scope_keys or ())
    downstream = reader.list_downstream_derived_for_sources(tenant_id=tenant_id, source_memory_ids=retired_ids)
    for rec in downstream:
        if rec.scope_key in seen:
            continue
        seen.add(rec.scope_key)
        schedule_scope_drain(dispatcher, tenant_id=tenant_id, scope_key=rec.scope_key)


def dispatch_post_write(
    *,
    reader: RecordReader,
    projector: MemoryIndexProjector,
    dispatcher: TaskDispatcherPort,
    tenant_id: str,
    created: MemoryItem,
    retired_ids: list[str],
    prefer_inline_projection: bool = False,
    skip_downstream_drain: bool = False,
) -> bool:
    """写后统一安排新建/退役记录索引投影与本作用域及下游作用域状态机排空。"""
    projector.schedule_projection(
        tenant_id=tenant_id,
        memory_id=created.memory_id,
        prefer_inline=prefer_inline_projection,
    )
    for rid in retired_ids:
        projector.schedule_projection(
            tenant_id=tenant_id,
            memory_id=rid,
            prefer_inline=prefer_inline_projection,
        )

    scheduled = schedule_scope_drain(
        dispatcher,
        tenant_id=tenant_id,
        scope_key=created.scope_key,
    )
    if not skip_downstream_drain:
        schedule_downstream_scopes(
            reader,
            dispatcher,
            tenant_id=tenant_id,
            retired_ids=retired_ids,
            exclude_scope_keys={created.scope_key},
        )
    return scheduled
