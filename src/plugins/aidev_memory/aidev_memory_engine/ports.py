# -*- coding: utf-8 -*-
"""由宿主提供的模型、索引、调度与锁接口。"""

from __future__ import annotations

from contextlib import AbstractContextManager
from typing import Protocol

from aidev_memory.protocols import LLMInvoker
from aidev_memory.protocols import LLMRequest as LLMRequest

from aidev_memory_engine.domain.enums import IndexKind
from aidev_memory_engine.domain.models import (
    SessionContextMeta,
    VectorDocument,
    VectorSearchHit,
)


class VectorStorePort(Protocol):
    """可重建的检索索引。"""

    def upsert(self, document: VectorDocument) -> None:
        """写入或更新单条索引投影文档。"""

    def delete(
        self,
        *,
        scope_key: str,
        memory_id: str,
        index_kind: str = IndexKind.MEMORY.value,
        tenant_id: str = "default",
    ) -> None:
        """删除失效索引投影文档。"""

    def search(
        self,
        *,
        scope_keys: list[str],
        query: str,
        query_embedding: list[float] | None = None,
        memory_types: list[str] | None = None,
        layers: list[str] | None = None,
        memory_ids: list[str] | None = None,
        index_kind: str = IndexKind.MEMORY.value,
        channel: str = "hybrid",
        top_k: int = 30,
        tenant_id: str = "default",
    ) -> list[VectorSearchHit]:
        """按 scope_key 分区键集合执行双路混合或单通道召回（最多 4 个作用域）。"""

    def get_vectors(
        self,
        *,
        scope_key: str,
        memory_ids: list[str],
        index_kind: str = IndexKind.MEMORY.value,
        tenant_id: str = "default",
    ) -> dict[str, list[float]]:
        """批量回读指定作用域与索引种类下的向量（供同域与跨域行为碰撞聚类使用）。"""

    def ping(self) -> bool:
        """检查底层向量存储连通性（供 /readyz 就绪探针使用）。"""


class LLMInvokerFactoryPort(Protocol):
    """面向 aidev_memory SDK 的唯一大模型调用接缝工厂（Gateway / Fake）。"""

    def make_invoker(self, *, tenant_id: str, actor_id: str = "", caller_app_id: str = "") -> LLMInvoker:
        """创建满足 aidev_memory.LLMInvoker 协议的调用器（单次原始字符串返回，重试交由 SDK）。"""


class EmbeddingProviderPort(Protocol):
    """向量化提供方端口（Gateway / Noop）：返回 L2 归一化向量，不可用时返回空列表供上层决策。"""

    def embed_one(self, text: str, *, tenant_id: str, actor_id: str = "", caller_app_id: str = "") -> list[float]:
        """将单段文本编码为 L2 归一化向量，不可用时返回空列表。"""

    def embed_batch(
        self, texts: list[str], *, tenant_id: str, actor_id: str = "", caller_app_id: str = ""
    ) -> list[list[float]]:
        """批量编码多段文本并返回 L2 归一化向量列表。"""


class TaskDispatcherPort(Protocol):
    """宿主选择如何派发后台任务。"""

    def dispatch_ingest_session(self, meta: SessionContextMeta) -> None:
        """通知宿主该会话可以开始抽取。"""

    def dispatch_drain_scope(
        self,
        *,
        tenant_id: str,
        scope_key: str,
    ) -> None:
        """通知宿主处理指定作用域的治理待办。"""

    def dispatch_sync_index(self, *, tenant_id: str, memory_id: str) -> None:
        """通知宿主同步单条记忆的索引投影。"""


class OwnerLockPort(Protocol):
    """单作用域写锁，只覆盖短事务落库和状态推进。"""

    def acquire_owner_lock(
        self,
        *,
        owner_key: str,
        ttl_seconds: float = 10.0,
        wait_timeout: float = 5.0,
    ) -> AbstractContextManager[None]:
        """获取指定 scope_key 分区的短时互斥锁上下文管理器。"""
