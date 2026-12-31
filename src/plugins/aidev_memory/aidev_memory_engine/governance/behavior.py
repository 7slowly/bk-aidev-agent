# -*- coding: utf-8 -*-
"""行为模式提取与派生记忆复核引擎（BehaviorReviewer）：纯三维 scope_key，直连 aidev_memory。"""

from __future__ import annotations

from typing import Any

from aidev_memory.enums import ReviewAction
from aidev_memory.protocols import AlgorithmConfig, ReviewPlan
from aidev_memory.services.derivation import MemoryDerivationService as SdkMemoryDerivationService

from aidev_memory_engine.algorithm import (
    SDK_ALGORITHM_VERSION,
    build_algorithm_config,
    to_sdk_memory_input,
)
from aidev_memory_engine.domain.derivation import DerivedVersion
from aidev_memory_engine.domain.enums import (
    DeriveMode,
    EventType,
    IndexKind,
    InvalidReason,
    MemoryLayer,
    MemoryType,
    RelationType,
)
from aidev_memory_engine.domain.exceptions import ConflictError
from aidev_memory_engine.domain.models import (
    BehaviorRecord,
    DeriveMemoryDraft,
    MemoryItem,
    VectorDocument,
)
from aidev_memory_engine.ports import (
    EmbeddingProviderPort,
    LLMInvokerFactoryPort,
    TaskDispatcherPort,
    VectorStorePort,
)
from aidev_memory_engine.retrieval.projection import MemoryIndexProjector
from aidev_memory_engine.storage import GovernanceStore, RecordReader, RecordWriter
from aidev_memory_engine.writing.candidates import CandidateMatcher


class BehaviorReviewer:
    """后台治理 ① 行为模式提取与 ② 派生记忆复核深模块（遇 DELETED 阻断并保全 user_edited）。"""

    def __init__(
        self,
        *,
        record_reader: RecordReader,
        record_writer: RecordWriter,
        governance_store: GovernanceStore,
        projector: MemoryIndexProjector,
        vector_store: VectorStorePort,
        llm_factory: LLMInvokerFactoryPort,
        embedding_provider: EmbeddingProviderPort,
        dispatcher: TaskDispatcherPort,
        algorithm_config: AlgorithmConfig | None = None,
        dream_ready_threshold: int = 30,
    ) -> None:
        self._reader = record_reader
        self._writer = record_writer
        self._governance_store = governance_store
        self._projector = projector
        self._vector_store = vector_store
        self._llm_factory = llm_factory
        self._embedding = embedding_provider
        self._dispatcher = dispatcher
        self._algo_cfg = algorithm_config or build_algorithm_config()
        self._derivation_sdk = SdkMemoryDerivationService(self._algo_cfg)
        self._matcher = CandidateMatcher(record_reader, vector_store, embedding_provider, self._algo_cfg.resolve_top_k)
        self._dream_ready_threshold = max(2, int(dream_ready_threshold))

    def extract_behavior_for_record(
        self, *, tenant_id: str, memory_id: str, actor_id: str = "system:dream"
    ) -> BehaviorRecord | None:
        """为活跃经验源记忆（layer=source, type=experience）提取行为模式并同步 behavior 索引。"""
        record = self._reader.get_record_any_status(tenant_id=tenant_id, memory_id=memory_id)
        if record is None:
            return None
        is_eligible = (
            record.is_active and record.layer == MemoryLayer.SOURCE and record.memory_type == MemoryType.EXPERIENCE
        )
        if not is_eligible:
            self._vector_store.delete(
                scope_key=record.scope_key,
                memory_id=record.memory_id,
                index_kind=IndexKind.BEHAVIOR.value,
                tenant_id=record.tenant_id,
            )
            return None

        existing = self._governance_store.get_behavior_record(tenant_id=tenant_id, memory_id=memory_id)
        if existing is not None:
            if existing.behavior_pattern is None:
                return existing
            cached = self._vector_store.get_vectors(
                scope_key=record.scope_key,
                memory_ids=[memory_id],
                index_kind=IndexKind.BEHAVIOR.value,
                tenant_id=record.tenant_id,
            )
            if memory_id in cached:
                return existing

        invoker = self._llm_factory.make_invoker(tenant_id=tenant_id, actor_id=actor_id, caller_app_id=record.namespace)
        draft = self._derivation_sdk.extract_behavior(to_sdk_memory_input(record), llm=invoker)
        saved = self._governance_store.save_behavior_record(
            tenant_id=tenant_id,
            scope_key=record.scope_key,
            memory_id=memory_id,
            behavior_pattern=draft.behavior_pattern,
            actor_id=actor_id,
        )
        if saved.behavior_pattern:
            embedding = self._embedding.embed_one(
                saved.behavior_pattern,
                tenant_id=tenant_id,
                actor_id=actor_id,
                caller_app_id=record.namespace,
            )
            if not self._projector.project_behavior(
                record,
                VectorDocument(
                    memory_id=record.memory_id,
                    scope_key=record.scope_key,
                    tenant_id=record.tenant_id,
                    namespace=record.namespace,
                    user_id=record.user_id,
                    memory_type=record.memory_type,
                    layer=record.layer,
                    summary=saved.behavior_pattern,
                    index_generation=record.index_generation,
                    embedding=embedding,
                    index_kind=IndexKind.BEHAVIOR.value,
                ),
            ):
                raise ConflictError("投影期间记忆代次变更，重新读取后再试")
        else:
            self._vector_store.delete(
                scope_key=record.scope_key,
                memory_id=record.memory_id,
                index_kind=IndexKind.BEHAVIOR.value,
                tenant_id=record.tenant_id,
            )
        return saved

    def review_derived_after_source_change(
        self,
        *,
        tenant_id: str,
        source_memory_id: str,
        change_kind: str,
        actor_id: str = "system:dream",
    ) -> list[dict[str, Any]]:
        """查找受影响的活跃下游派生记忆并逐条执行单条复核。"""
        changed = self._reader.get_record_any_status(tenant_id=tenant_id, memory_id=source_memory_id)
        if changed is None:
            return []
        downstream = self._reader.list_downstream_derived(tenant_id=tenant_id, source_memory_id=source_memory_id)
        results: list[dict[str, Any]] = []
        affected_scopes: dict[str, tuple[str, str]] = {}
        for item in downstream:
            res = self.review_single_derived(
                tenant_id=tenant_id,
                derived_memory_id=item.memory_id,
                actor_id=actor_id,
                trigger_source_id=source_memory_id,
                change_kind=change_kind,
            )
            results.append(res)
            if res.get("decision") in ("UPDATE", "INVALIDATE"):
                affected_scopes[item.scope_key] = (item.namespace, item.user_id)

        for skey, (ns, uid) in affected_scopes.items():
            self._governance_store.enqueue_scope_work(
                tenant_id=tenant_id,
                namespace=ns,
                user_id=uid,
                scope_key=skey,
                catalog_dirty=True,
                dream_ready_threshold=self._dream_ready_threshold,
            )
            self._dispatcher.dispatch_drain_scope(tenant_id=tenant_id, scope_key=skey)
        return results

    def review_single_derived(
        self,
        *,
        tenant_id: str,
        derived_memory_id: str,
        actor_id: str = "system:dream",
        trigger_source_id: str = "",
        change_kind: str = "updated",
    ) -> dict[str, Any]:
        """单条派生记忆复核：user_edited 锁告警 -> BFS 追踪后继活跃源（遇 DELETED 阻断）-> SDK 裁决落盘。"""
        target = self._reader.get_active_record(tenant_id=tenant_id, memory_id=derived_memory_id)
        if target is None or target.layer != MemoryLayer.DERIVED:
            return {"derived_memory_id": derived_memory_id, "decision": "SKIP_INACTIVE"}

        if target.user_edited:
            self._writer.record_event(
                tenant_id=tenant_id,
                scope_key=target.scope_key,
                memory_id=target.memory_id,
                event_type=EventType.DERIVED_REVIEW_ALERT,
                actor_id=actor_id,
                payload={
                    "source_memory_id": trigger_source_id,
                    "change_kind": change_kind,
                    "reason": "派生记忆存在人工编辑保护锁（user_edited=True），已跳过自动覆盖",
                },
            )
            return {"derived_memory_id": target.memory_id, "decision": "PROTECTED_ALERT"}

        edges = self._reader.list_relations_for_memory(tenant_id=tenant_id, memory_id=target.memory_id)
        original_sources = [
            e.to_memory_id
            for e in edges
            if e.from_memory_id == target.memory_id and e.relation_type == RelationType.DERIVED_FROM
        ]
        if not original_sources:
            return {"derived_memory_id": target.memory_id, "decision": "SKIP_NO_SOURCES"}

        eligible_sources = self._trace_active_successors(tenant_id=tenant_id, seed_source_ids=original_sources)
        if not eligible_sources and self._writer.invalidate_if_sources_deleted(
            tenant_id=tenant_id, memory_id=target.memory_id, actor_id=actor_id
        ):
            self._sync_record_resilient(tenant_id=tenant_id, memory_id=target.memory_id)
            return {"derived_memory_id": target.memory_id, "decision": "INVALIDATE", "reason": "all_sources_deleted"}

        effective_mode = (
            target.derive_mode
            if target.derive_mode in (DeriveMode.IN_DOMAIN, DeriveMode.CROSS_DOMAIN)
            else DeriveMode.IN_DOMAIN.value
        )
        beh_vecs: dict[str, list[float]] | None = None
        content_vecs: dict[str, list[float]] | None = None
        if effective_mode == DeriveMode.CROSS_DOMAIN and eligible_sources:
            beh_vecs = self._vector_store.get_vectors(
                scope_key=target.scope_key,
                memory_ids=[r.memory_id for r in eligible_sources],
                index_kind=IndexKind.BEHAVIOR.value,
                tenant_id=target.tenant_id,
            )
            content_vecs = self._matcher.content_vectors(
                tenant_id=target.tenant_id,
                records=eligible_sources,
                actor_id="system:dream",
                caller_app_id=target.namespace,
            )

        sdk_derived = to_sdk_memory_input(
            target,
            from_refs=original_sources,
            derive_mode_override=str(effective_mode),
        )
        invoker = self._llm_factory.make_invoker(tenant_id=tenant_id, actor_id=actor_id, caller_app_id=target.namespace)
        plan = self._derivation_sdk.review_derived(
            sdk_derived,
            [to_sdk_memory_input(s) for s in eligible_sources],
            llm=invoker,
            behavior_vectors=beh_vecs,
            content_vectors=content_vecs,
        )
        return self._apply_review_plan(
            tenant_id=tenant_id,
            target=target,
            plan=plan,
            actor_id=actor_id,
            trigger_source_id=trigger_source_id,
        )

    def _trace_active_successors(
        self,
        *,
        tenant_id: str,
        seed_source_ids: list[str],
        max_depth: int = 20,
    ) -> list[MemoryItem]:
        """沿 SUPERSEDED_BY / MERGED_FROM 执行 ≤20 跳有界 BFS 查找活跃后继源记忆，遇 DELETED 立即停止穿透。"""
        visited: set[str] = set()
        frontier: list[str] = list(dict.fromkeys(seed_source_ids))
        active_found: dict[str, MemoryItem] = {}

        for _ in range(max_depth):
            pending = [mid for mid in frontier if mid not in visited]
            if not pending:
                break
            visited.update(pending)
            rows = self._reader.get_records_any_status_by_ids(tenant_id=tenant_id, memory_ids=pending)
            row_map = {r.memory_id: r for r in rows}
            expandable: list[str] = []
            for mid in pending:
                rec = row_map.get(mid)
                if rec is None:
                    continue
                if rec.is_active and rec.layer == MemoryLayer.SOURCE:
                    active_found[rec.memory_id] = rec
                    continue
                if rec.invalid_reason == InvalidReason.DELETED:
                    continue
                expandable.append(mid)

            if not expandable:
                break
            edges = self._reader.list_relations_for_memories(tenant_id=tenant_id, memory_ids=expandable)
            next_frontier: list[str] = []
            expand_set = set(expandable)
            for edge in edges:
                if edge.relation_type == RelationType.SUPERSEDED_BY and edge.from_memory_id in expand_set:
                    next_frontier.append(edge.to_memory_id)
                elif edge.relation_type == RelationType.MERGED_FROM and edge.to_memory_id in expand_set:
                    next_frontier.append(edge.from_memory_id)
            frontier = next_frontier

        return list(active_found.values())

    def _apply_review_plan(
        self,
        *,
        tenant_id: str,
        target: MemoryItem,
        plan: ReviewPlan,
        actor_id: str,
        trigger_source_id: str,
    ) -> dict[str, Any]:
        if plan.action == ReviewAction.INVALIDATE:
            self._writer.mark_record_inactive(
                tenant_id=tenant_id,
                memory_id=target.memory_id,
                invalid_reason=InvalidReason.REVIEW_INVALIDATED,
                event_type=EventType.DERIVED_REVIEWED,
                actor_id=actor_id,
                event_payload={
                    "decision": "INVALIDATE",
                    "source_memory_id": trigger_source_id,
                    "reason": plan.reason,
                },
            )
            self._sync_record_resilient(tenant_id=tenant_id, memory_id=target.memory_id)
            return {"derived_memory_id": target.memory_id, "decision": "INVALIDATE", "reason": plan.reason}

        if plan.action == ReviewAction.UPDATE and plan.replacement_content is not None:
            draft = DeriveMemoryDraft(
                memory_type=target.memory_type,
                summary=plan.replacement_content.strip(),
                conditions=(plan.replacement_conditions or "").strip(),
                from_refs=tuple(plan.selected_from_refs),
                derive_mode=target.derive_mode,
            )
            version = DerivedVersion.review(
                target, draft, actor_id=actor_id, trigger=trigger_source_id, reason=plan.reason
            )
            evolved = self._writer.commit_derived(version, algorithm_version=SDK_ALGORITHM_VERSION)
            self._sync_record_resilient(tenant_id=tenant_id, memory_id=evolved.memory_id)
            if version.supersede_id:
                self._sync_record_resilient(tenant_id=tenant_id, memory_id=version.supersede_id)
            return {
                "derived_memory_id": target.memory_id,
                "decision": "UPDATE",
                "new_memory_id": evolved.memory_id,
                "reason": plan.reason,
            }

        if plan.selected_from_refs:
            self._writer.replace_derived_sources(
                tenant_id=tenant_id,
                derived_memory_id=target.memory_id,
                source_memory_ids=list(plan.selected_from_refs),
            )
        return {"derived_memory_id": target.memory_id, "decision": "RETAIN", "reason": plan.reason}

    def _sync_record_resilient(self, *, tenant_id: str, memory_id: str) -> None:
        self._projector.schedule_projection(tenant_id=tenant_id, memory_id=memory_id, prefer_inline=True)
