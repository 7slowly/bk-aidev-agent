"""同作用域消解候选。用户查询的跨作用域召回与最终排序另由 Query 负责。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from aidev_memory_engine.domain.enums import IndexKind, MemoryLayer
from aidev_memory_engine.domain.models import MemoryItem, MemoryScope, ScopedTarget
from aidev_memory_engine.storage import RecordReader

if TYPE_CHECKING:
    from aidev_memory_engine.ports import EmbeddingProviderPort, VectorStorePort


@dataclass(frozen=True, slots=True)
class Matches:
    records: list[MemoryItem]
    query_vector: list[float]
    vectors: dict[str, list[float]]


@dataclass(frozen=True, slots=True)
class CandidateMatcher:
    reader: RecordReader
    store: VectorStorePort
    embedder: EmbeddingProviderPort
    limit: int

    def for_write(
        self,
        scope: MemoryScope,
        *,
        target: ScopedTarget,
        text: str,
        memory_type: str,
        layer: str,
    ) -> Matches:
        # 仅写目标不能通过消解读取或合并已有记录。
        if (target.is_team and scope.team_append_only) or target.scope_key not in scope.read_scope_map:
            return Matches([], [1.0], {})
        return self._match(
            tenant_id=scope.tenant_id,
            scope_key=target.scope_key,
            actor_id=scope.actor_id,
            caller_app_id=scope.caller_app_id,
            text=text,
            memory_type=memory_type,
            layer=layer,
            dream=False,
        )

    def for_dream(self, source: MemoryItem, *, actor_id: str, text: str, memory_type: str) -> Matches:
        return self._match(
            tenant_id=source.tenant_id,
            scope_key=source.scope_key,
            actor_id=actor_id,
            caller_app_id=source.namespace,
            text=text,
            memory_type=memory_type,
            layer=MemoryLayer.DERIVED.value,
            dream=True,
        )

    def _match(
        self,
        *,
        tenant_id: str,
        scope_key: str,
        actor_id: str,
        caller_app_id: str,
        text: str,
        memory_type: str,
        layer: str,
        dream: bool,
    ) -> Matches:
        vector = self.embedder.embed_one(text, tenant_id=tenant_id, actor_id=actor_id, caller_app_id=caller_app_id)
        hits = self.store.search(
            scope_keys=[scope_key],
            query=text,
            query_embedding=vector or None,
            memory_types=[memory_type],
            layers=[layer],
            index_kind=IndexKind.MEMORY.value,
            channel="dense" if vector else "hybrid",
            top_k=self.limit,
            tenant_id=tenant_id,
        )
        matched: dict[str, MemoryItem] = {}
        if hits:
            for item in self.reader.get_active_by_ids(tenant_id=tenant_id, memory_ids=[h.memory_id for h in hits]):
                if item.scope_key != scope_key or item.layer != layer or item.memory_type != memory_type:
                    continue
                matched[item.memory_id] = item
        if dream and len(matched) < self.limit:
            extra = self.reader.list_active_by_scope_key(scope_key=scope_key)
            for rec in extra:
                if rec.layer == layer and rec.memory_type == memory_type:
                    matched.setdefault(rec.memory_id, rec)
                if len(matched) >= self.limit:
                    break
        records = list(matched.values())[: self.limit]
        vectors = self.content_vectors(
            tenant_id=tenant_id,
            actor_id=actor_id,
            caller_app_id=caller_app_id,
            records=records,
            fill_empty=not dream,
        )
        return Matches(records, vector or [1.0], vectors)

    def content_vectors(
        self,
        *,
        tenant_id: str,
        records: list[MemoryItem],
        actor_id: str,
        caller_app_id: str = "",
        fill_empty: bool = False,
    ) -> dict[str, list[float]]:
        if not records:
            return {}
        by_scope: dict[str, list[MemoryItem]] = {}
        for rec in records:
            by_scope.setdefault(rec.scope_key, []).append(rec)
        vectors: dict[str, list[float]] = {}
        for skey, group in by_scope.items():
            vectors.update(
                self.store.get_vectors(
                    scope_key=skey,
                    memory_ids=[r.memory_id for r in group],
                    index_kind=IndexKind.MEMORY.value,
                    tenant_id=tenant_id,
                )
            )
        missing = [r for r in records if r.memory_id not in vectors]
        if missing:
            computed = self.embedder.embed_batch(
                [r.embed_text for r in missing],
                tenant_id=tenant_id,
                actor_id=actor_id,
                caller_app_id=caller_app_id,
            )
            for rec, vec in zip(missing, computed):
                if vec or fill_empty:
                    vectors[rec.memory_id] = vec or [1.0]
        return vectors
