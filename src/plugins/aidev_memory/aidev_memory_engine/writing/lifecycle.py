"""由引擎确定版本变更后的维护工作，宿主在同一事务内写入。"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass, field, replace

from aidev_memory_engine.domain.enums import InvalidReason, MemoryLayer, MemoryType
from aidev_memory_engine.domain.models import MemoryItem, ScopeMaintenanceState
from aidev_memory_engine.storage import GovernanceStore


def compute_content_hash(*, memory_type: str, summary: str, details: str = "", conditions: str = "") -> str:
    """计算规范化内容哈希，支撑幂等去重。"""
    payload = f"{memory_type}\n{summary.strip()}\n{details.strip()}\n{conditions.strip()}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def can_rebind(*, append: bool, invalid_reason: str, layer: str) -> bool:
    """追加内容仍保留原有依据，直接替换关系即可。"""
    return append and invalid_reason == InvalidReason.UPDATED and layer == MemoryLayer.SOURCE


def on_activate(work: GovernanceStore, row: MemoryItem) -> None:
    source = row.layer == MemoryLayer.SOURCE
    experience = row.memory_type == MemoryType.EXPERIENCE
    work.enqueue_scope_work(
        tenant_id=row.tenant_id,
        namespace=row.namespace,
        user_id=row.user_id,
        scope_key=row.scope_key,
        behavior_ids=[row.memory_id] if source and experience else [],
        ready_source_ids=[row.memory_id] if source and not experience else [],
        catalog_dirty=True,
    )


@dataclass(slots=True)
class Retirement:
    """同一事务按范围合并失效和复核，不重复覆盖后续任务。"""

    tenant_id: str
    namespace: str
    user_id: str
    scope_key: str
    retired_ids: list[str] = field(default_factory=list)
    review_ids: list[str] = field(default_factory=list)

    def apply(self, state: ScopeMaintenanceState) -> ScopeMaintenanceState:
        return enqueue(
            state, review_ids=self.review_ids, retired_ids=self.retired_ids, catalog_dirty=bool(self.retired_ids)
        )


def plan_retirements(
    items: list[MemoryItem],
    dependents: Iterable[tuple[str, str, str, str]],
) -> dict[str, Retirement]:
    """失效记录需要重建目录，派生结论回各自的范围复核。"""
    changes: dict[str, Retirement] = {}
    for item in items:
        change = changes.setdefault(
            item.scope_key, Retirement(item.tenant_id, item.namespace, item.user_id, item.scope_key)
        )
        change.retired_ids.append(item.memory_id)
    for key, namespace, user, mid in dependents:
        change = changes.setdefault(key, Retirement(items[0].tenant_id, namespace, user, key))
        change.review_ids.append(mid)
    return changes


def enqueue(
    state: ScopeMaintenanceState,
    *,
    behavior_ids: list[str] | None = None,
    review_ids: list[str] | None = None,
    ready_source_ids: list[str] | None = None,
    retired_ids: list[str] | None = None,
    catalog_dirty: bool = False,
) -> ScopeMaintenanceState:
    """新入队的复核请求即使指向同一记录，也需要保留新的工作版本。"""

    retired = set(retired_ids or ())

    def merge(existing: tuple[str, ...], incoming: list[str] | None) -> tuple[str, ...]:
        return tuple(dict.fromkeys(mid for mid in (*existing, *(incoming or ())) if mid and mid not in retired))

    pending = merge(state.review_pending_ids, review_ids)
    revisions = dict(state.review_revisions)
    revisions.update({mid: state.work_revision + 1 for mid in review_ids or ()})
    return replace(
        state,
        behavior_pending_ids=merge(state.behavior_pending_ids, behavior_ids),
        ready_source_ids=merge(state.ready_source_ids, ready_source_ids),
        review_pending_ids=pending,
        review_revisions=tuple(sorted((mid, revisions[mid]) for mid in pending if mid in revisions)),
        catalog_dirty=state.catalog_dirty or catalog_dirty,
    )


def has_pending(state: ScopeMaintenanceState, threshold: int) -> bool:
    return bool(
        state.behavior_pending_ids
        or state.review_pending_ids
        or state.catalog_dirty
        or len(state.ready_source_ids) >= max(2, threshold)
    )
