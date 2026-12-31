"""本地版本、来源和索引待办与回执共用数据库事务。"""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime
from typing import Any
from uuid import uuid4

from aidev_memory_engine.domain.derivation import DerivedVersion
from aidev_memory_engine.domain.enums import (
    DeriveMode,
    EventType,
    InvalidReason,
    MemoryLayer,
    MemoryOrigin,
    MemoryStatus,
    RelationType,
)
from aidev_memory_engine.domain.exceptions import ConflictError
from aidev_memory_engine.domain.models import MemoryItem, compute_scope_key, merge_evidence_refs
from aidev_memory_engine.writing.lifecycle import can_rebind, on_activate, plan_retirements
from aidev_memory_engine.writing.versions import creation_event, replacement_link, write_derived, write_derived_batch

from .database import Database, encode, placeholders, utcnow
from .maintenance import SQLiteMaintenance
from .reader import SQLiteReader


class SQLiteWriter:
    def __init__(self, db: Database, reader: SQLiteReader, work: SQLiteMaintenance) -> None:
        self.db = db
        self.reader = reader
        self.work = work

    def increment_retrieval_counts(self, *, tenant_id: str, memory_ids: list[str]) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE records SET data=json_set(data,'$.retrieval_count',json_extract(data,'$.retrieval_count')+1) "
                f"WHERE tenant=? AND active=1 AND mid IN ({placeholders(memory_ids)})",
                (tenant_id, *memory_ids),
            )

    def increment_citation_counts(self, *, tenant_id: str, memory_ids: list[str], cited_at: datetime) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE records SET data=json_set(data,'$.citation_count',json_extract(data,'$.citation_count')+1,"
                f"'$.last_cited_at',?) WHERE tenant=? AND active=1 AND mid IN ({placeholders(memory_ids)})",
                (cited_at.isoformat(), tenant_id, *memory_ids),
            )

    def increment_citation_count(self, *, tenant_id: str, memory_id: str, cited_at: datetime) -> MemoryItem | None:
        with self.db.transaction():
            self.increment_citation_counts(tenant_id=tenant_id, memory_ids=[memory_id], cited_at=cited_at)
            return self.reader.get_active_record(tenant_id=tenant_id, memory_id=memory_id)

    def commit_derived(self, version: DerivedVersion, *, algorithm_version: str) -> MemoryItem:
        with self.db.transaction():
            return write_derived(
                self, version, algorithm_version=algorithm_version, attach_sources=self._insert_sources
            )

    def commit_manual_derivation_batch(
        self,
        *,
        versions: list[DerivedVersion],
        algorithm_version: str,
        tenant_id: str,
        actor_id: str,
        invalidate_source_ids: list[str] | None = None,
    ) -> tuple[list[MemoryItem], list[str]]:
        with self.db.transaction():
            return write_derived_batch(
                self,
                versions=versions,
                algorithm_version=algorithm_version,
                tenant_id=tenant_id,
                actor_id=actor_id,
                invalidate_source_ids=invalidate_source_ids,
            )

    def create_record(
        self,
        *,
        tenant_id: str,
        namespace: str,
        user_id: str,
        actor_id: str,
        source_type: str,
        source_id: str,
        memory_type: str,
        layer: str,
        summary: str,
        details: str,
        metadata: dict[str, Any],
        algorithm_version: str,
        scope_key: str = "",
        origin_type: str = MemoryOrigin.USER_WRITE.value,
        domain_name: str = "",
        topic_name: str = "",
        conditions: str = "",
        derive_mode: str = DeriveMode.NONE.value,
        evidence_refs: list[dict[str, str]] | None = None,
        user_edited: bool = False,
        supersede_memory_id: str | None = None,
        supersede_memory_ids: list[str] | None = None,
        supersede_invalid_reason: str = InvalidReason.UPDATED.value,
        silent_rebind_derived: bool = False,
        update_mode: str = "",
        action_label: str = "ADD",
        memory_id: str | None = None,
    ) -> MemoryItem:
        now = utcnow()
        key = compute_scope_key(tenant_id, namespace, user_id)
        if scope_key and scope_key != key:
            raise ConflictError("写入坐标与目标不一致")
        mid = memory_id or f"mem_{uuid4().hex}"
        item = MemoryItem(
            id=0,
            tenant_id=tenant_id,
            namespace=namespace,
            user_id=user_id,
            scope_key=key,
            memory_id=mid,
            source_type=source_type,
            source_id=source_id,
            origin_type=origin_type,
            memory_type=memory_type,
            layer=layer,
            user_edited=user_edited,
            summary=summary,
            details=details,
            metadata=metadata,
            status=MemoryStatus.ACTIVE,
            invalid_reason=InvalidReason.NONE,
            revision=1,
            algorithm_version=algorithm_version,
            retrieval_count=0,
            citation_count=0,
            last_cited_at=None,
            index_pending=True,
            index_generation=1,
            created_at=now,
            updated_at=now,
            domain_name=domain_name,
            topic_name=topic_name,
            conditions=conditions,
            derive_mode=derive_mode,
            evidence_refs=merge_evidence_refs(evidence_refs or []),
        )
        superseded = list(dict.fromkeys(mid for mid in (supersede_memory_id, *(supersede_memory_ids or ())) if mid))
        with self.db.transaction() as conn:
            previous = self.reader.get_active_by_ids(tenant_id=tenant_id, memory_ids=superseded)
            if len(previous) != len(superseded) or any(old.scope_key != key for old in previous):
                raise ConflictError("待替换的旧版本已变更")
            cursor = conn.execute(
                "INSERT INTO records(mid,tenant,scope,active,generation,data) VALUES (?,?,?,1,1,?)",
                (mid, tenant_id, key, encode(asdict(item))),
            )
            item = replace(item, id=cursor.lastrowid)
            for old in previous:
                self._supersede(old, mid, supersede_invalid_reason, silent_rebind_derived)
            kind, payload = creation_event(
                origin_type=origin_type,
                superseded=superseded,
                reason=supersede_invalid_reason,
                action=action_label,
                memory_type=memory_type,
                layer=layer,
                derive_mode=derive_mode,
                update_mode=update_mode,
            )
            self.record_event(
                tenant_id=tenant_id, scope_key=key, memory_id=mid, event_type=kind, actor_id=actor_id, payload=payload
            )
            on_activate(self.work, item)
            return item

    def _retire(
        self, item: MemoryItem, reason: str, *, skip: bool = False, exclude: tuple[str, ...] = ()
    ) -> MemoryItem:
        retired = replace(
            item,
            status=MemoryStatus.INACTIVE,
            invalid_reason=reason,
            revision=item.revision + 1,
            index_generation=item.index_generation + 1,
            index_pending=True,
            updated_at=utcnow(),
        )
        self.db.put(retired)
        related = (
            []
            if skip
            else self.reader.list_downstream_derived(tenant_id=item.tenant_id, source_memory_id=item.memory_id)
        )
        self.work.enqueue_retirements(
            plan_retirements(
                [item],
                ((r.scope_key, r.namespace, r.user_id, r.memory_id) for r in related if r.memory_id not in exclude),
            )
        )
        return retired

    def _supersede(self, old: MemoryItem, mid: str, reason: str, append: bool) -> None:
        silent = can_rebind(append=append, invalid_reason=reason, layer=old.layer)
        with self.db.transaction() as conn:
            if silent:
                conn.execute(
                    "UPDATE relations SET dst=?, metadata=? WHERE tenant=? AND dst=? AND kind=? "
                    "AND src IN (SELECT mid FROM records WHERE tenant=? AND active=1)",
                    (
                        mid,
                        encode({"rebound_from": old.memory_id, "update_mode": "append"}),
                        old.tenant_id,
                        old.memory_id,
                        RelationType.DERIVED_FROM,
                        old.tenant_id,
                    ),
                )
            self._retire(old, reason, skip=silent)
            src, dst, kind, label = replacement_link(old.memory_id, mid, reason, rebound=silent)
            conn.execute(
                "INSERT INTO relations VALUES (?,?,?,?,?)", (old.tenant_id, src, dst, kind, encode({"reason": label}))
            )

    def update_record_content(
        self,
        *,
        tenant_id: str,
        memory_id: str,
        summary: str,
        details: str | None,
        actor_id: str,
        conditions: str | None = None,
        mark_user_edited: bool = True,
        event_type: str | None = None,
        origin_type: str | None = None,
    ) -> tuple[MemoryItem | None, MemoryItem | None]:
        with self.db.transaction() as conn:
            old = self.reader.get_active_record(tenant_id=tenant_id, memory_id=memory_id)
            if old is None:
                return None, None
            created = self.create_record(
                tenant_id=tenant_id,
                namespace=old.namespace,
                user_id=old.user_id,
                actor_id=actor_id,
                source_type=old.source_type,
                source_id=old.source_id,
                origin_type=origin_type or old.origin_type,
                memory_type=old.memory_type,
                layer=old.layer,
                summary=summary,
                details=old.details if details is None else details,
                conditions=old.conditions if conditions is None else conditions,
                domain_name=old.domain_name,
                topic_name=old.topic_name,
                derive_mode=old.derive_mode,
                evidence_refs=list(old.evidence_refs),
                user_edited=mark_user_edited or old.user_edited,
                metadata={**old.metadata, "edited_from_memory_id": memory_id},
                algorithm_version=old.algorithm_version,
                supersede_memory_id=memory_id,
                action_label="UPDATE",
            )
            if old.layer == MemoryLayer.DERIVED:
                conn.execute(
                    "INSERT INTO relations SELECT tenant,?,dst,kind,metadata FROM relations WHERE tenant=? AND src=? AND kind=?",
                    (created.memory_id, tenant_id, memory_id, RelationType.DERIVED_FROM),
                )
            self.record_event(
                tenant_id=tenant_id,
                scope_key=old.scope_key,
                memory_id=memory_id,
                event_type=event_type or EventType.UPDATED,
                actor_id=actor_id,
                payload={"superseded_by": created.memory_id, "invalid_reason": InvalidReason.UPDATED},
            )
            return created, self.reader.get_record_any_status(tenant_id=tenant_id, memory_id=memory_id)

    def invalidate_if_sources_deleted(self, *, tenant_id: str, memory_id: str, actor_id: str) -> bool:
        with self.db.transaction():
            item = self.reader.get_active_record(tenant_id=tenant_id, memory_id=memory_id)
            if not item or item.layer != MemoryLayer.DERIVED or item.user_edited:
                return False
            edges = self.reader.list_relations_for_memory(tenant_id=tenant_id, memory_id=memory_id)
            sources = [
                e.to_memory_id
                for e in edges
                if e.from_memory_id == memory_id and e.relation_type == RelationType.DERIVED_FROM
            ]
            records = self.reader.get_records_any_status_by_ids(tenant_id=tenant_id, memory_ids=sources)
            if (
                not sources
                or len(sources) != len(records)
                or any(r.invalid_reason != InvalidReason.DELETED for r in records)
            ):
                return False
            return (
                self.mark_record_inactive(
                    tenant_id=tenant_id,
                    memory_id=memory_id,
                    actor_id=actor_id,
                    invalid_reason=InvalidReason.REVIEW_INVALIDATED,
                    event_type=EventType.DERIVED_REVIEWED,
                    event_payload={"decision": "INVALIDATE", "reason": "all_sources_deleted"},
                )
                is not None
            )

    def mark_record_inactive(
        self,
        *,
        tenant_id: str,
        memory_id: str,
        invalid_reason: str,
        event_type: str,
        actor_id: str,
        event_payload: dict[str, Any] | None = None,
        exclude_reviews: tuple[str, ...] = (),
    ) -> MemoryItem | None:
        with self.db.transaction():
            item = self.reader.get_active_record(tenant_id=tenant_id, memory_id=memory_id)
            if item is None:
                return None
            result = self._retire(item, invalid_reason, exclude=exclude_reviews)
            self.record_event(
                tenant_id=tenant_id,
                scope_key=item.scope_key,
                memory_id=memory_id,
                event_type=event_type,
                actor_id=actor_id,
                payload={"invalid_reason": invalid_reason, **(event_payload or {})},
            )
            return result

    def record_event(
        self,
        *,
        tenant_id: str,
        scope_key: str,
        memory_id: str,
        event_type: str,
        actor_id: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        data = dict(
            tenant_id=tenant_id,
            scope_key=scope_key,
            memory_id=memory_id,
            event_type=event_type,
            actor_id=actor_id,
            payload=payload or {},
            created_at=utcnow(),
        )
        with self.db.transaction() as conn:
            conn.execute("INSERT INTO events(tenant,mid,data) VALUES (?,?,?)", (tenant_id, memory_id, encode(data)))

    def _insert_sources(self, tenant_id: str, derived_id: str, sources: tuple[str, ...], *, relation_type: str) -> None:
        active = self.reader.get_active_by_ids(tenant_id=tenant_id, memory_ids=list(sources))
        if {r.memory_id for r in active} != set(sources):
            raise ConflictError("来源已发生变化，请重新生成派生计划")
        with self.db.transaction() as conn:
            conn.executemany(
                "INSERT INTO relations VALUES (?,?,?,?,?)",
                [(tenant_id, derived_id, mid, relation_type, "{}") for mid in dict.fromkeys(sources)],
            )

    def replace_derived_sources(
        self,
        *,
        tenant_id: str,
        derived_memory_id: str,
        source_memory_ids: list[str],
    ) -> None:
        with self.db.transaction() as conn:
            item = self.reader.get_active_record(tenant_id=tenant_id, memory_id=derived_memory_id)
            if not item or item.layer != MemoryLayer.DERIVED or item.user_edited:
                raise ConflictError("派生版本已失效或进入编辑保护")
            conn.execute(
                "DELETE FROM relations WHERE tenant=? AND src=? AND kind=?",
                (tenant_id, derived_memory_id, RelationType.DERIVED_FROM),
            )
            self._insert_sources(
                tenant_id, derived_memory_id, tuple(source_memory_ids), relation_type=RelationType.DERIVED_FROM
            )

    def update_catalog_labels(
        self,
        *,
        tenant_id: str,
        labels_by_memory_id: dict[str, tuple[str, str]],
    ) -> None:
        with self.db.transaction() as conn:
            conn.executemany(
                "UPDATE records SET data=json_set(data,'$.domain_name',?,'$.topic_name',?) WHERE tenant=? AND mid=? AND active=1",
                [(domain, topic, tenant_id, mid) for mid, (domain, topic) in labels_by_memory_id.items()],
            )
