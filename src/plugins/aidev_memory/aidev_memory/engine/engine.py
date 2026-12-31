"""可独立使用的同步记忆引擎。服务端通过同一装配入口注入生产存储和任务派发器。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any, Self

from aidev_memory.contracts.enums import MemoryType, SourceType
from aidev_memory.contracts.exceptions import MemoryNotFoundError, ValidationError
from aidev_memory.contracts.models import (
    ContextBundle,
    MemoryItem,
    MemoryScope,
    RawTurnInput,
    ScopedTarget,
    SearchResultItem,
    WriteMemoryCommand,
    WriteOutcome,
)
from aidev_memory.protocols import LLMInvoker

from .adapters.database import Database
from .adapters.delivery import SQLiteProjectionQueue, SQLiteReceipts
from .adapters.journal import SQLiteJournal
from .adapters.local import InMemoryOwnerLock, NoopEmbeddingProvider, NoopTaskDispatcher
from .adapters.maintenance import SQLiteMaintenance
from .adapters.reader import SQLiteReader
from .adapters.vectors import InMemoryVectorStore, SQLiteVectorStore
from .adapters.writer import SQLiteWriter
from .ports import EmbeddingProviderPort, VectorStorePort
from .runtime import ScopedEngine, build_runtime


@dataclass(frozen=True)
class _Model:
    invoke: LLMInvoker

    def make_invoker(self, *, tenant_id: str, actor_id: str = "", caller_app_id: str = "") -> LLMInvoker:
        return self.invoke


class MemoryEngine:
    """本地单进程客户端。只信任宿主提供的用户标识，文件模式保留历史版本。"""

    def __init__(
        self,
        *,
        llm: LLMInvoker,
        storage: str | Path = ":memory:",
        vector_store: VectorStorePort | None = None,
        embedding: EmbeddingProviderPort | None = None,
        namespace: str = "default",
    ) -> None:
        if not namespace.strip():
            raise ValidationError("记忆命名空间不能为空")
        self._namespace = namespace.strip()
        self._db = Database(storage)
        try:
            if vector_store is None:
                vector_store = (
                    InMemoryVectorStore() if self._db.path == ":memory:" else SQLiteVectorStore(db_path=self._db.path)
                )
            reader = SQLiteReader(self._db)
            work = SQLiteMaintenance(self._db, dream_ready_threshold=30)
            runtime = build_runtime(
                reader=reader,
                writer=SQLiteWriter(self._db, reader, work),
                gov_store=work,
                outbox_repo=SQLiteProjectionQueue(self._db),
                session_buffer=SQLiteJournal(self._db, max_turns=10, max_chars=14000, idle_seconds=600),
                write_receipts=SQLiteReceipts(self._db),
                vector_store=vector_store,
                lock=InMemoryOwnerLock(),
                dispatcher=NoopTaskDispatcher(dispatched=None),
                embedding=embedding if embedding is not None else NoopEmbeddingProvider(),
                llm_factory=_Model(llm),
            )
            self.scoped = ScopedEngine(runtime)
        except BaseException:
            self.close()
            raise

    def _scope(self, user_id: str) -> MemoryScope:
        user = user_id.strip()
        if not user:
            raise ValidationError("用户标识不能为空")
        target = ScopedTarget.of(tenant_id="default", namespace=self._namespace, user_id=user)
        return MemoryScope(
            tenant_id=target.tenant_id,
            actor_id=user,
            user_id=user,
            caller_app_id=self._namespace,
            read_scopes=(target,),
            write_targets={"default": target},
            source_type=SourceType.USER_MANUAL,
        )

    def save(
        self,
        *,
        user_id: str,
        content: str,
        memory_type: str = MemoryType.FACT,
        details: str = "",
        conditions: str = "",
        idempotency_key: str = "",
    ) -> WriteOutcome:
        command = WriteMemoryCommand(
            memory_type=memory_type,
            summary=content,
            details=details,
            conditions=conditions,
            idempotency_key=idempotency_key,
        )
        return self.scoped.save(self._scope(user_id), command)

    def search(self, *, user_id: str, query: str, top_k: int = 8) -> list[SearchResultItem]:
        if top_k < 1:
            raise ValidationError("召回数量必须大于零")
        return self.scoped.search(self._scope(user_id), query=query, top_k=top_k)

    def get(self, *, user_id: str, memory_id: str) -> MemoryItem:
        item = self.scoped.get(self._scope(user_id), memory_id=memory_id)
        if not item.is_active:
            raise MemoryNotFoundError("记忆不存在或无权访问")
        return item

    def update(self, *, user_id: str, memory_id: str, content: str) -> MemoryItem:
        return self.scoped.update(
            self._scope(user_id),
            memory_id=memory_id,
            summary=content,
        )

    def delete(self, *, user_id: str, memory_id: str) -> None:
        self.scoped.delete(self._scope(user_id), memory_id=memory_id)

    def ingest(
        self,
        *,
        user_id: str,
        session_id: str,
        messages: Sequence[RawTurnInput | Mapping[str, str]],
        flush: bool = True,
    ) -> list[WriteOutcome]:
        """先持久接收整批，默认同步抽取。调用方应提供稳定的消息标识以支持重试。"""
        scope = self._scope(user_id)
        if not session_id.strip():
            raise ValidationError("会话标识不能为空")
        turns = [
            msg
            if isinstance(msg, RawTurnInput)
            else RawTurnInput(
                message_id=msg.get("message_id", ""), role=msg.get("role", ""), content=msg.get("content", "")
            )
            for msg in messages
        ]
        if any(t.role not in {"user", "assistant", "tool", "system"} for t in turns):
            raise ValidationError("消息角色无效")
        with self._db.transaction():
            for turn in turns:
                self.scoped.receive_turn(scope, session_id=session_id, turn=turn, defer_flush=True)
        return self.flush(user_id=user_id, session_id=session_id) if flush else []

    def flush(self, *, user_id: str, session_id: str) -> list[WriteOutcome]:
        return self.scoped.flush_session(self._scope(user_id), session_id=session_id, drain=True)

    def context(self, *, user_id: str) -> ContextBundle:
        return self.scoped.get_static_context(self._scope(user_id))

    def organize(self, *, user_id: str, max_steps: int = 50) -> dict[str, Any]:
        """按需处理本地治理待办，不启动常驻任务。"""
        return self.scoped.drain_scoped_target(self._scope(user_id), max_steps=max_steps)

    def reconcile(self, *, limit: int = 100) -> dict[str, int]:
        """恢复文件库中未完成的索引投影。"""
        return self.scoped.reconcile_pending_outbox(limit=limit)

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.close()
