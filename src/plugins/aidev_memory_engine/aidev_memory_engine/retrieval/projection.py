# -*- coding: utf-8 -*-
"""Outbox 向量投影深模块（MemoryIndexProjector）：统一收口内联直刷、异步派发、幂等投影与 Outbox 补偿。"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from aidev_memory_engine.domain.enums import IndexKind
from aidev_memory_engine.domain.models import MemoryItem, VectorDocument
from aidev_memory_engine.ports import (
    EmbeddingProviderPort,
    TaskDispatcherPort,
    VectorStorePort,
)
from aidev_memory_engine.storage import ProjectionQueue, RecordReader

logger = logging.getLogger(__name__)


class MemoryIndexProjector:
    """记忆真相源到向量与全文索引的单向投影模块。"""

    def __init__(
        self,
        *,
        record_reader: RecordReader,
        outbox: ProjectionQueue,
        vector_store: VectorStorePort,
        embedding_provider: EmbeddingProviderPort,
        dispatcher: TaskDispatcherPort,
        sync_index_inline: bool = False,
        retry_delay_seconds: int = 30,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._reader = record_reader
        self._outbox = outbox
        self._vector_store = vector_store
        self._embedding = embedding_provider
        self._dispatcher = dispatcher
        self._sync_index_inline = sync_index_inline
        self._retry_delay_seconds = retry_delay_seconds
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def schedule_projection(self, *, tenant_id: str, memory_id: str, prefer_inline: bool = False) -> bool:
        """热路径统一投影入口：内联模式或显式要求立即刷新时先同步投影，失败则降级异步 Outbox 任务。"""
        if self._sync_index_inline or prefer_inline:
            if self.project_record(tenant_id=tenant_id, memory_id=memory_id):
                return True
            logger.warning("内联同步向量投影未成功，降级派发异步 Outbox memory_id=%s", memory_id)
        try:
            self._dispatcher.dispatch_sync_index(tenant_id=tenant_id, memory_id=memory_id)
        except Exception:
            logger.warning("索引投递失败，保留数据库待办 memory_id=%s", memory_id)
        return False

    def project_record(self, *, tenant_id: str, memory_id: str) -> bool:
        """幂等同步单条记忆至向量与 BM25 索引：活跃则 upsert，失效则删除 memory 与 behavior 投影。"""
        record = self._reader.get_record_any_status(tenant_id=tenant_id, memory_id=memory_id)
        if record is None:
            return False

        attempt_id = self._outbox.begin_projection(record, expires_at=self._clock() + timedelta(minutes=10))
        if attempt_id is None:
            return False
        try:
            if record.is_active:
                embed_text = record.embed_text
                embedding = self._embedding.embed_one(
                    embed_text,
                    tenant_id=record.tenant_id,
                    actor_id="system:indexer",
                    caller_app_id=record.namespace,
                )
                self._vector_store.upsert(
                    VectorDocument(
                        memory_id=record.memory_id,
                        scope_key=record.scope_key,
                        tenant_id=record.tenant_id,
                        namespace=record.namespace,
                        user_id=record.user_id,
                        memory_type=record.memory_type,
                        layer=record.layer,
                        summary=embed_text,
                        index_generation=record.index_generation,
                        embedding=embedding,
                        index_kind=IndexKind.MEMORY.value,
                    )
                )
            else:
                self._vector_store.delete(
                    scope_key=record.scope_key,
                    memory_id=record.memory_id,
                    index_kind=IndexKind.MEMORY.value,
                    tenant_id=record.tenant_id,
                )
                self._vector_store.delete(
                    scope_key=record.scope_key,
                    memory_id=record.memory_id,
                    index_kind=IndexKind.BEHAVIOR.value,
                    tenant_id=record.tenant_id,
                )
        except Exception as exc:
            now = self._clock()
            return self._outbox.finish_projection(
                record,
                attempt_id=attempt_id,
                now=now,
                retry_at=now + timedelta(seconds=self._retry_delay_seconds),
                error=f"{type(exc).__name__}:{exc}",
            )
        return self._outbox.finish_projection(record, attempt_id=attempt_id, now=self._clock())

    def project_behavior(self, record: MemoryItem, document: VectorDocument) -> bool:
        """行为向量共享代次保护，成功时不清除正文索引待办；失败时记录错误并安排退避重试。"""
        attempt_id = self._outbox.begin_projection(record, expires_at=self._clock() + timedelta(minutes=10))
        if attempt_id is None:
            return False
        try:
            self._vector_store.upsert(document)
        except Exception as exc:
            now = self._clock()
            self._outbox.finish_projection(
                record,
                attempt_id=attempt_id,
                now=now,
                primary=False,
                retry_at=now + timedelta(seconds=self._retry_delay_seconds),
                error=f"behavior:{type(exc).__name__}:{exc}",
            )
            raise
        return self._outbox.finish_projection(record, attempt_id=attempt_id, now=self._clock(), primary=False)

    def reconcile_pending_outbox(self, *, limit: int = 100) -> dict[str, int]:
        """扫描并补偿同步 Outbox 脏记录，保障真相源与向量索引最终一致。"""
        self._outbox.recover_expired(now=self._clock(), limit=limit)
        records = self._outbox.list_pending_outbox_records(now=self._clock(), limit=limit)
        synced = 0
        failed = 0
        for rec in records:
            if self.project_record(tenant_id=rec.tenant_id, memory_id=rec.memory_id):
                synced += 1
            else:
                failed += 1
        return {"scanned": len(records), "synced": synced, "failed": failed}
