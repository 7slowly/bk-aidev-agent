"""派生版本的提交计划。选源和模型调用在创建计划之前完成。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from aidev_memory_engine.domain.enums import MemoryOrigin, SourceType
from aidev_memory_engine.domain.models import DeriveMemoryDraft, MemoryItem, MemoryScope, ScopedTarget


@dataclass(frozen=True, slots=True, kw_only=True)
class DerivedVersion:
    tenant_id: str
    namespace: str
    user_id: str
    scope_key: str
    actor_id: str
    source_type: str
    source_id: str
    origin_type: str
    draft: DeriveMemoryDraft
    action: str
    metadata: dict[str, Any] = field(default_factory=dict)
    supersede_id: str | None = None
    evidence_refs: tuple[dict[str, str], ...] = ()
    is_manual: bool = False

    @classmethod
    def manual(
        cls,
        scope: MemoryScope,
        draft: DeriveMemoryDraft,
        *,
        target: ScopedTarget | None = None,
        extra_metadata: dict[str, Any] | None = None,
    ) -> DerivedVersion:
        resolved = target or scope.primary_target
        meta: dict[str, Any] = {"manual_derive": True}
        if extra_metadata:
            meta.update(extra_metadata)
        return cls(
            tenant_id=resolved.tenant_id,
            namespace=resolved.namespace,
            user_id=resolved.user_id,
            scope_key=resolved.scope_key,
            actor_id=scope.actor_id,
            source_type=SourceType.USER_MANUAL.value,
            source_id=scope.source_id or scope.caller_app_id or scope.actor_id,
            origin_type=MemoryOrigin.USER_DERIVE.value,
            draft=draft,
            action="DERIVE",
            metadata=meta,
            is_manual=True,
        )

    @classmethod
    def review(
        cls, target: MemoryItem, draft: DeriveMemoryDraft, *, actor_id: str, trigger: str, reason: str
    ) -> DerivedVersion:
        meta = {**target.metadata, "reviewed_from_source": trigger, "review_reason": reason}
        return cls(
            tenant_id=target.tenant_id,
            namespace=target.namespace,
            user_id=target.user_id,
            scope_key=target.scope_key,
            actor_id=actor_id,
            source_type=target.source_type,
            source_id=target.source_id,
            origin_type=target.origin_type or MemoryOrigin.AUTO_DERIVE.value,
            draft=draft,
            action="UPDATE",
            metadata=meta,
            evidence_refs=target.evidence_refs,
            supersede_id=target.memory_id,
        )

    @classmethod
    def dream(
        cls,
        source: MemoryItem,
        draft: DeriveMemoryDraft,
        *,
        actor_id: str,
        source_type: str,
        source_id: str,
        action: str,
        supersede_id: str | None,
    ) -> DerivedVersion:
        return cls(
            tenant_id=source.tenant_id,
            namespace=source.namespace,
            user_id=source.user_id,
            scope_key=source.scope_key,
            actor_id=actor_id,
            source_type=source_type,
            source_id=source_id,
            origin_type=MemoryOrigin.AUTO_DERIVE.value,
            draft=draft,
            action=action,
            supersede_id=supersede_id,
            metadata={"dream_generated": True, "derive_mode": draft.derive_mode, "source_count": len(draft.from_refs)},
        )
