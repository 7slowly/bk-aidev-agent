"""进程内的锁、空向量和本地运行时适配。"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from weakref import WeakValueDictionary

from aidev_memory_engine.domain.exceptions import ConflictError
from aidev_memory_engine.domain.models import SessionContextMeta


class InMemoryOwnerLock:
    """本地与单测用的按桶键分段互斥锁适配器。"""

    def __init__(self) -> None:
        self._guard = threading.RLock()
        self._owner_locks: WeakValueDictionary[str, threading.Lock] = WeakValueDictionary()

    @contextmanager
    def acquire_owner_lock(
        self,
        *,
        owner_key: str,
        ttl_seconds: float = 10.0,
        wait_timeout: float = 5.0,
    ) -> Iterator[None]:
        del ttl_seconds
        with self._guard:
            lock = self._owner_locks.setdefault(owner_key, threading.Lock())
        acquired = lock.acquire(timeout=wait_timeout)
        if not acquired:
            raise ConflictError("记忆归属桶写入锁等待超时，请稍后重试")
        try:
            yield
        finally:
            lock.release()


class NoopEmbeddingProvider:
    """本地无在线向量模型环境默认适配器：返回空向量，检索自动降级走 BM25。"""

    def embed_one(self, text: str, *, tenant_id: str, actor_id: str = "", caller_app_id: str = "") -> list[float]:
        del text, tenant_id, actor_id, caller_app_id
        return []

    def embed_batch(
        self, texts: list[str], *, tenant_id: str, actor_id: str = "", caller_app_id: str = ""
    ) -> list[list[float]]:
        del tenant_id, actor_id, caller_app_id
        return [[] for _ in texts]


@dataclass
class NoopTaskDispatcher:
    """单测与离线演练用的内存记录派发器：精准校验触发条件而不启动 Broker。"""

    dispatched: list[dict[str, Any]] | None = field(default_factory=list)

    def dispatch_ingest_session(self, meta: SessionContextMeta) -> None:
        if self.dispatched is not None:
            self.dispatched.append({"task": "ingest_session", "meta": meta})

    def dispatch_drain_scope(self, *, tenant_id: str, scope_key: str) -> None:
        if self.dispatched is not None:
            self.dispatched.append({"task": "drain_scope", "tenant_id": tenant_id, "scope_key": scope_key})

    def dispatch_sync_index(self, *, tenant_id: str, memory_id: str) -> None:
        if self.dispatched is not None:
            self.dispatched.append({"task": "sync_index", "tenant_id": tenant_id, "memory_id": memory_id})
