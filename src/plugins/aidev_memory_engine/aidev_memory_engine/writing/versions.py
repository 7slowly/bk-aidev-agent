"""派生版本、证据关系和手动失效。由存储适配器开启原子事务后执行。"""

from __future__ import annotations

from typing import Any, Protocol

from aidev_memory_engine.domain.derivation import DerivedVersion
from aidev_memory_engine.domain.enums import (
    DeriveMode,
    EventType,
    InvalidReason,
    MemoryLayer,
    MemoryOrigin,
    RelationType,
)
from aidev_memory_engine.domain.models import MemoryItem
from aidev_memory_engine.storage import RecordWriter


class AttachSources(Protocol):
    def __call__(self, tenant_id: str, derived_id: str, sources: tuple[str, ...], *, relation_type: str) -> None: ...


def write_derived(
    writer: RecordWriter,
    version: DerivedVersion,
    *,
    algorithm_version: str,
    attach_sources: AttachSources,
) -> MemoryItem:
    draft = version.draft
    is_source_merge = draft.layer == MemoryLayer.SOURCE
    created = writer.create_record(
        tenant_id=version.tenant_id,
        namespace=version.namespace,
        user_id=version.user_id,
        scope_key=version.scope_key,
        actor_id=version.actor_id,
        origin_type=version.origin_type,
        domain_name=draft.domain_name,
        topic_name=draft.topic_name,
        source_type=version.source_type,
        source_id=version.source_id,
        memory_type=draft.memory_type,
        layer=MemoryLayer.SOURCE if is_source_merge else MemoryLayer.DERIVED,
        derive_mode=DeriveMode.NONE.value if is_source_merge else draft.derive_mode,
        summary=draft.summary,
        details=draft.details if is_source_merge else "",
        conditions=draft.conditions,
        evidence_refs=list(version.evidence_refs),
        metadata=version.metadata,
        algorithm_version=algorithm_version,
        supersede_memory_id=version.supersede_id,
        action_label=version.action,
    )
    attach_sources(
        created.tenant_id,
        created.memory_id,
        draft.from_refs,
        relation_type=RelationType.MERGED_FROM if is_source_merge else RelationType.DERIVED_FROM,
    )
    if version.is_manual:
        writer.record_event(
            tenant_id=version.tenant_id,
            scope_key=created.scope_key,
            memory_id=created.memory_id,
            event_type=EventType.DERIVED_MANUAL,
            actor_id=version.actor_id,
            payload={"source_memory_ids": list(draft.from_refs)},
        )
    return created


def write_derived_batch(
    writer: RecordWriter,
    *,
    versions: list[DerivedVersion],
    algorithm_version: str,
    tenant_id: str,
    actor_id: str,
    invalidate_source_ids: list[str] | None = None,
) -> tuple[list[MemoryItem], list[str]]:
    created_records: list[MemoryItem] = []
    for version in versions:
        created_records.append(writer.commit_derived(version, algorithm_version=algorithm_version))

    invalidated_ids: list[str] = []
    if invalidate_source_ids:
        exclude_reviews = tuple(item.memory_id for item in created_records)
        for mid in invalidate_source_ids:
            retired = writer.mark_record_inactive(
                tenant_id=tenant_id,
                memory_id=mid,
                invalid_reason=InvalidReason.DERIVED,
                event_type=EventType.INVALIDATED,
                actor_id=actor_id,
                event_payload={"reason": "manual_derive_invalidate_sources"},
                exclude_reviews=exclude_reviews,
            )
            if retired is not None:
                invalidated_ids.append(retired.memory_id)
    return created_records, invalidated_ids


def creation_event(
    *,
    origin_type: str,
    superseded: list[str],
    reason: str,
    action: str,
    memory_type: str,
    layer: str,
    derive_mode: str,
    update_mode: str,
) -> tuple[str, dict[str, Any]]:
    if superseded:
        event = EventType.MERGED if reason == InvalidReason.MERGED else EventType.UPDATED
    else:
        event = EventType.TEAM_WRITE if origin_type == MemoryOrigin.TEAM_WRITE else EventType.CREATED
    payload = {
        "action": action,
        "memory_type": memory_type,
        "layer": layer,
        "derive_mode": derive_mode,
        "supersede_memory_ids": superseded,
    }
    if update_mode:
        payload["update_mode"] = update_mode
    return event, payload


def replacement_link(old: str, new: str, reason: str, *, rebound: bool) -> tuple[str, str, str, str]:
    """合并从新版本指回来源，修订从旧版本指向替代版本。"""
    if reason == InvalidReason.MERGED:
        return new, old, RelationType.MERGED_FROM, "merge_memories"
    return old, new, RelationType.SUPERSEDED_BY, "append_update" if rebound else "disambiguation_update"
