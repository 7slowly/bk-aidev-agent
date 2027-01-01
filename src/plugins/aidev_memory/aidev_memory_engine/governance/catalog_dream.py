# -*- coding: utf-8 -*-
"""目录增量整理与 Dream 派生执行器（CatalogDreamRunner）：纯三维 scope_key，直连 aidev_memory。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import Any

from aidev_memory.enums import CatalogMode, ResolveAction
from aidev_memory.protocols import (
    AlgorithmConfig,
    CompactCommitResult,
    DerivedSourceBundle,
    MemoryDraft,
    MemoryInput,
    MergedSourceDraft,
)
from aidev_memory.services.catalog import CatalogService as SdkCatalogService
from aidev_memory.services.derivation import MemoryDerivationService as SdkMemoryDerivationService
from aidev_memory.services.ingestion import MemoryIngestionService as SdkMemoryIngestionService

from aidev_memory_engine.algorithm import (
    SDK_ALGORITHM_VERSION,
    build_algorithm_config,
    sdk_snapshot_to_tree_dict,
    to_sdk_catalog_snapshot,
    to_sdk_memory_input,
)
from aidev_memory_engine.domain.derivation import DerivedVersion
from aidev_memory_engine.domain.enums import (
    DeriveMode,
    IndexKind,
    InvalidReason,
    MemoryLayer,
    MemoryOrigin,
    MemoryType,
    RelationType,
)
from aidev_memory_engine.domain.exceptions import ConflictError
from aidev_memory_engine.domain.models import (
    CatalogSnapshot,
    DeriveMemoryDraft,
    MemoryItem,
    compute_scope_key,
    merge_evidence_refs,
)
from aidev_memory_engine.governance.behavior import BehaviorReviewer
from aidev_memory_engine.ports import (
    EmbeddingProviderPort,
    LLMInvokerFactoryPort,
    OwnerLockPort,
    VectorStorePort,
)
from aidev_memory_engine.retrieval.projection import MemoryIndexProjector
from aidev_memory_engine.storage import GovernanceStore, RecordReader, RecordWriter
from aidev_memory_engine.writing.candidates import CandidateMatcher


def _build_lightweight_catalog_tree(
    active_records: list[MemoryItem],
) -> tuple[dict[str, Any], str, dict[str, tuple[str, str]]]:
    """稀疏作用域（活跃记录 < min_governance_sources）走零 LLM 确定性结构化直拼。"""
    if not active_records:
        return {"domains": [], "topics": [], "unassigned_ids": []}, "", {}

    grouped: dict[str, list[MemoryItem]] = {}
    for rec in active_records:
        grouped.setdefault(rec.memory_type, []).append(rec)

    label_map = {
        MemoryType.USER_PROFILE.value: ("dom_profile", "用户画像", "top_profile", "个人偏好与风格", True),
        MemoryType.FACT.value: ("dom_fact", "核心事实", "top_fact", "事实与环境约束", False),
        MemoryType.EXPERIENCE.value: ("dom_exp", "实践经验", "top_exp", "操作经验与排障方法", False),
    }
    domains: list[dict[str, Any]] = []
    topics: list[dict[str, Any]] = []
    lines: list[str] = []
    labels: dict[str, tuple[str, str]] = {}

    for mtype, recs in grouped.items():
        dom_id, dom_name, top_id, top_name, is_prof = label_map.get(
            mtype, (f"dom_{mtype}", mtype, f"top_{mtype}", mtype, False)
        )
        mids = [r.memory_id for r in recs]
        for mid in mids:
            labels[mid] = (dom_name, top_name)
        brief = "；".join(r.summary[:60] for r in recs[:3])
        topic_node = {
            "topic_id": top_id,
            "domain_id": dom_id,
            "name": top_name,
            "topic": top_name,
            "summary": brief,
            "memory_ids": mids,
            "is_profile": is_prof,
        }
        topics.append(topic_node)
        domains.append(
            {
                "domain_id": dom_id,
                "name": dom_name,
                "domain": dom_name,
                "summary": brief,
                "topic_ids": [top_id],
                "is_profile": is_prof,
                "topics": [topic_node],
            }
        )
        lines.append(f"- [{dom_id}] {dom_name} / [{top_id}] {top_name}（{len(mids)} 条）：{brief}")

    return {"domains": domains, "topics": topics, "unassigned_ids": []}, "\n".join(lines), labels


def _extract_labels_from_tree(tree: dict[str, Any]) -> dict[str, tuple[str, str]]:
    """从目录树提取 memory_id -> (domain_name, topic_name) 映射并反写主表。"""
    domain_names = {
        str(d.get("domain_id", "")): str(d.get("name") or d.get("domain") or "未分类")
        for d in (tree.get("domains") or [])
    }
    labels: dict[str, tuple[str, str]] = {}
    for topic in tree.get("topics") or []:
        dname = domain_names.get(str(topic.get("domain_id", "")), "未分类")
        tname = str(topic.get("name") or topic.get("topic") or "待整理")
        for mid in topic.get("memory_ids") or []:
            labels[str(mid)] = (dname, tname)
    return labels


class CatalogDreamRunner:
    """后台治理 ③ 目录增量整理与 ④ Dream 双模式派生执行器（按定长 scope_key 隔离）。"""

    def __init__(
        self,
        *,
        record_reader: RecordReader,
        record_writer: RecordWriter,
        governance_store: GovernanceStore,
        projector: MemoryIndexProjector,
        vector_store: VectorStorePort,
        owner_lock: OwnerLockPort,
        llm_factory: LLMInvokerFactoryPort,
        embedding_provider: EmbeddingProviderPort,
        behavior_reviewer: BehaviorReviewer,
        algorithm_config: AlgorithmConfig | None = None,
        catalog_max_bytes: int = 8000,
        min_governance_sources: int = 5,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._reader = record_reader
        self._writer = record_writer
        self._governance_store = governance_store
        self._projector = projector
        self._vector_store = vector_store
        self._owner_lock = owner_lock
        self._llm_factory = llm_factory
        self._embedding = embedding_provider
        self._behavior_reviewer = behavior_reviewer
        self._algo_cfg = algorithm_config or build_algorithm_config(catalog_max_bytes=catalog_max_bytes)
        self._catalog_sdk = SdkCatalogService(self._algo_cfg)
        self._derivation_sdk = SdkMemoryDerivationService(self._algo_cfg)
        self._ingestion_sdk = SdkMemoryIngestionService(self._algo_cfg)
        self._matcher = CandidateMatcher(record_reader, vector_store, embedding_provider, self._algo_cfg.resolve_top_k)
        self._min_governance_sources = max(1, int(min_governance_sources))
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def rebuild_scope_catalog(
        self,
        *,
        tenant_id: str,
        namespace: str,
        user_id: str,
        scope_key: str = "",
        actor_id: str = "system:dream",
        force_llm: bool = False,
    ) -> CatalogSnapshot:
        """单作用域两级目录增量整理：稀疏作用域直拼，常规作用域走 CatalogService.update。"""
        snapshot, _ = self.rebuild_scope_catalog_with_bumps(
            tenant_id=tenant_id,
            namespace=namespace,
            user_id=user_id,
            scope_key=scope_key or compute_scope_key(tenant_id, namespace, user_id),
            actor_id=actor_id,
            force_llm=force_llm,
        )
        return snapshot

    def rebuild_scope_catalog_with_bumps(
        self,
        *,
        tenant_id: str,
        namespace: str,
        user_id: str,
        scope_key: str,
        actor_id: str,
        force_llm: bool,
    ) -> tuple[CatalogSnapshot, int]:
        """执行单作用域目录整理并返回内部主题压缩产生的 work_revision 增量。"""
        active_records = self._reader.list_active_by_scope_key(scope_key=scope_key)
        if not force_llm and len(active_records) < self._min_governance_sources:
            tree_payload, rendered_text, labels = _build_lightweight_catalog_tree(active_records)
            snapshot = self._governance_store.save_catalog(
                tenant_id=tenant_id,
                namespace=namespace,
                user_id=user_id,
                scope_key=scope_key,
                tree=tree_payload,
                rendered_text=rendered_text,
                algorithm_version="v3.0.0-direct-lightweight",
                actor_id=actor_id,
                active_count=len(active_records),
            )
            self._writer.update_catalog_labels(tenant_id=tenant_id, labels_by_memory_id=labels)
            return snapshot, 0

        return self._run_sdk_incremental_catalog(
            tenant_id=tenant_id,
            namespace=namespace,
            user_id=user_id,
            scope_key=scope_key,
            active_records=active_records,
            actor_id=actor_id,
        )

    def _run_sdk_incremental_catalog(
        self,
        *,
        tenant_id: str,
        namespace: str,
        user_id: str,
        scope_key: str,
        active_records: list[MemoryItem],
        actor_id: str,
    ) -> tuple[CatalogSnapshot, int]:
        invoker = self._llm_factory.make_invoker(tenant_id=tenant_id, actor_id=actor_id, caller_app_id=namespace)
        records_by_id = {rec.memory_id: rec for rec in active_records}
        snaps = self._governance_store.get_catalogs_by_scope_keys(scope_keys=[scope_key])
        baseline = to_sdk_catalog_snapshot(snaps[0]) if snaps else None
        vectors = self._matcher.content_vectors(
            tenant_id=tenant_id, records=active_records, actor_id=actor_id, caller_app_id=namespace
        )
        bump_counter = [0]

        def _embed_texts(texts: Sequence[str]) -> list[list[float]]:
            return self._embedding.embed_batch(
                list(texts), tenant_id=tenant_id, actor_id=actor_id, caller_app_id=namespace
            )

        def _on_compact_merge(topic_id: str, drafts: Sequence[MergedSourceDraft]) -> CompactCommitResult:
            del topic_id
            return self._commit_compact_drafts(
                drafts=drafts,
                records_by_id=records_by_id,
                tenant_id=tenant_id,
                namespace=namespace,
                user_id=user_id,
                scope_key=scope_key,
                actor_id=actor_id,
                bump_counter=bump_counter,
            )

        result = self._catalog_sdk.update(
            [to_sdk_memory_input(rec) for rec in active_records],
            llm=invoker,
            baseline=baseline,
            mode=CatalogMode.INCREMENTAL,
            vectors=vectors,
            embed=_embed_texts,
            on_compact_merge=_on_compact_merge,
            enable_compact=True,
            enable_split=True,
            render_summary=False,
            now=self._clock(),
        )
        tree_payload = sdk_snapshot_to_tree_dict(result.snapshot)
        rendered_text = self._catalog_sdk.render_summary(result.snapshot, handle_map=None)
        snapshot = self._governance_store.save_catalog(
            tenant_id=tenant_id,
            namespace=namespace,
            user_id=user_id,
            scope_key=scope_key,
            tree=tree_payload,
            rendered_text=rendered_text,
            algorithm_version=SDK_ALGORITHM_VERSION,
            actor_id=actor_id,
            active_count=len(records_by_id),
            snapshot_id=result.snapshot.snapshot_id,
        )
        self._writer.update_catalog_labels(
            tenant_id=tenant_id, labels_by_memory_id=_extract_labels_from_tree(tree_payload)
        )
        return snapshot, bump_counter[0]

    def _commit_compact_drafts(
        self,
        *,
        drafts: Sequence[MergedSourceDraft],
        records_by_id: dict[str, MemoryItem],
        tenant_id: str,
        namespace: str,
        user_id: str,
        scope_key: str,
        actor_id: str,
        bump_counter: list[int],
    ) -> CompactCommitResult:
        """超限主题阶段 1 压缩回调。"""
        added_records: list[MemoryInput] = []
        removed_ids: list[str] = []
        added_vectors: dict[str, list[float]] = {}

        for draft in drafts:
            valid_refs = [mid for mid in draft.from_refs if mid in records_by_id]
            if len(valid_refs) < 2:
                continue
            first_rec = records_by_id[valid_refs[0]]
            merged_evidence = list(merge_evidence_refs(*(records_by_id[mid].evidence_refs for mid in valid_refs)))
            compacted_layers = sorted({records_by_id[mid].layer for mid in valid_refs})
            try:
                with self._owner_lock.acquire_owner_lock(owner_key=scope_key):
                    before_st = self._governance_store.get_scope_state(scope_key=scope_key)
                    before_rev = before_st.work_revision if before_st is not None else 0
                    created = self._writer.create_record(
                        tenant_id=tenant_id,
                        namespace=namespace,
                        user_id=user_id,
                        scope_key=scope_key,
                        actor_id=actor_id,
                        origin_type=MemoryOrigin.AUTO_DERIVE.value,
                        source_type=first_rec.source_type,
                        source_id="catalog_compact",
                        memory_type=draft.memory_type.value,
                        layer=MemoryLayer.SOURCE,
                        summary=draft.content,
                        details=draft.details or "",
                        conditions=draft.conditions or "",
                        evidence_refs=merged_evidence,
                        metadata={"catalog_topic_compact": True, "compacted_layers": compacted_layers},
                        algorithm_version=SDK_ALGORITHM_VERSION,
                        supersede_memory_ids=valid_refs,
                        supersede_invalid_reason=InvalidReason.MERGED.value,
                        action_label="MERGE",
                    )
                    after_st = self._governance_store.get_scope_state(scope_key=scope_key)
                    after_rev = after_st.work_revision if after_st is not None else before_rev
                    bump_counter[0] += max(0, after_rev - before_rev)
            except ConflictError:
                continue

            self._sync_record_resilient(tenant_id=tenant_id, memory_id=created.memory_id)
            for old_id in valid_refs:
                self._sync_record_resilient(tenant_id=tenant_id, memory_id=old_id)
                records_by_id.pop(old_id, None)
                removed_ids.append(old_id)
            records_by_id[created.memory_id] = created
            added_records.append(to_sdk_memory_input(created))
            vec = self._embedding.embed_one(
                created.embed_text, tenant_id=tenant_id, actor_id=actor_id, caller_app_id=namespace
            )
            if vec:
                added_vectors[created.memory_id] = vec

        return CompactCommitResult(
            added_records=tuple(added_records),
            removed_ids=tuple(removed_ids),
            added_vectors=added_vectors,
        )

    def run_scope_dream(
        self,
        *,
        tenant_id: str,
        namespace: str,
        user_id: str,
        scope_key: str = "",
        actor_id: str = "system:dream",
        source_type: str = "agent",
        source_id: str = "dream_worker",
        seed_source_ids: list[str] | None = None,
        force: bool = False,
        rebuild_catalog: bool = True,
    ) -> list[MemoryItem]:
        """单作用域双模式 Dream：委托 MemoryDerivationService.derive_automatically + resolve。"""
        skey = scope_key or compute_scope_key(tenant_id, namespace, user_id)
        active_records = self._reader.list_active_by_scope_key(scope_key=skey)
        source_records = [rec for rec in active_records if rec.layer == MemoryLayer.SOURCE]
        if len(source_records) < self._algo_cfg.dream_min_sources:
            return []
        if not force and len(source_records) < self._min_governance_sources:
            return []

        exp_sources = [rec for rec in source_records if rec.memory_type == MemoryType.EXPERIENCE]
        for exp in exp_sources:
            self._behavior_reviewer.extract_behavior_for_record(
                tenant_id=tenant_id, memory_id=exp.memory_id, actor_id=actor_id
            )

        content_vectors = self._matcher.content_vectors(
            tenant_id=tenant_id, records=source_records, actor_id=actor_id, caller_app_id=namespace
        )
        behavior_vectors = self._load_behavior_vectors_for_scope(
            tenant_id=tenant_id, scope_key=skey, exp_records=exp_sources
        )
        seeds = list(dict.fromkeys(seed_source_ids)) if seed_source_ids else [rec.memory_id for rec in source_records]
        source_map = {rec.memory_id: rec for rec in source_records}
        sdk_by_id = {rec.memory_id: to_sdk_memory_input(rec) for rec in source_records}
        invoker = self._llm_factory.make_invoker(tenant_id=tenant_id, actor_id=actor_id, caller_app_id=namespace)

        if content_vectors:
            auto_result = self._derivation_sdk.derive_automatically(
                seeds,
                list(sdk_by_id.values()),
                llm=invoker,
                content_vectors=content_vectors,
                behavior_vectors=behavior_vectors or None,
                enable_in_domain=True,
                enable_cross_domain=bool(behavior_vectors),
                isolate_group_errors=True,
            )
            candidates = list(auto_result.candidates)
        else:
            fallback_ids = [mid for mid in sorted(seeds) if mid in sdk_by_id][
                : min(self._algo_cfg.dream_in_domain_max_group_size, 20)
            ]
            if len(fallback_ids) < self._algo_cfg.dream_min_sources:
                return []
            manual_result = self._derivation_sdk.derive_manually(
                [sdk_by_id[mid] for mid in fallback_ids],
                llm=invoker,
                invalidate_sources=False,
                target_types=(MemoryType.USER_PROFILE.value, MemoryType.EXPERIENCE.value),
                now=self._clock(),
            )
            candidates = list(manual_result.drafts)

        created_items: list[MemoryItem] = []
        for cand in candidates:
            persisted = self._resolve_and_persist_derived(
                tenant_id=tenant_id,
                scope_key=skey,
                actor_id=actor_id,
                source_type=source_type,
                source_id=source_id,
                cand=cand,
                source_map=source_map,
                behavior_vectors=behavior_vectors,
                content_vectors=content_vectors,
                invoker=invoker,
            )
            if persisted is not None:
                created_items.append(persisted)

        if created_items and rebuild_catalog:
            self.rebuild_scope_catalog(
                tenant_id=tenant_id,
                namespace=namespace,
                user_id=user_id,
                scope_key=skey,
                actor_id=actor_id,
            )
        return created_items

    def _resolve_and_persist_derived(
        self,
        *,
        tenant_id: str,
        scope_key: str,
        actor_id: str,
        source_type: str,
        source_id: str,
        cand: MemoryDraft,
        source_map: dict[str, MemoryItem],
        behavior_vectors: dict[str, list[float]],
        content_vectors: dict[str, list[float]],
        invoker: Any,
    ) -> MemoryItem | None:
        valid_sources = [sid for sid in cand.from_refs if sid in source_map]
        if len(valid_sources) < 2:
            return None

        matches = self._matcher.for_dream(
            source_map[valid_sources[0]],
            actor_id=actor_id,
            text=cand.embed_text,
            memory_type=cand.memory_type.value,
        )

        def _load_derived_sources(target_id: str) -> DerivedSourceBundle:
            old_edges = self._reader.list_relations_for_memory(tenant_id=tenant_id, memory_id=target_id)
            old_refs = [
                e.to_memory_id
                for e in old_edges
                if e.from_memory_id == target_id and e.relation_type == RelationType.DERIVED_FROM
            ]
            union_ids = list(dict.fromkeys([*old_refs, *valid_sources]))
            union_sources = tuple(to_sdk_memory_input(source_map[sid]) for sid in union_ids if sid in source_map)
            eff_mode = cand.derive_mode or DeriveMode.IN_DOMAIN.value
            return DerivedSourceBundle(
                sources=union_sources,
                derive_mode=eff_mode,
                behavior_vectors=behavior_vectors if eff_mode == DeriveMode.CROSS_DOMAIN else None,
                content_vectors=content_vectors if eff_mode == DeriveMode.CROSS_DOMAIN else None,
            )

        resolved = self._ingestion_sdk.resolve(
            cand,
            [to_sdk_memory_input(rec) for rec in matches.records],
            llm=invoker,
            candidate_vector=matches.query_vector,
            match_vectors=matches.vectors,
            load_derived_sources=_load_derived_sources,
            now=self._clock(),
        )
        if resolved.action == ResolveAction.SKIP or resolved.final_draft is None:
            return None

        final_draft = resolved.final_draft
        final_refs = [sid for sid in final_draft.from_refs if sid in source_map] or valid_sources
        supersede_id = resolved.target_memory_id if resolved.action == ResolveAction.UPDATE else None
        first_src = source_map[final_refs[0]]
        draft = DeriveMemoryDraft(
            memory_type=final_draft.memory_type.value,
            summary=final_draft.content.strip(),
            conditions=(final_draft.conditions or "").strip(),
            from_refs=tuple(final_refs),
            derive_mode=final_draft.derive_mode.value if final_draft.derive_mode else DeriveMode.IN_DOMAIN.value,
        )
        version = DerivedVersion.dream(
            first_src,
            draft,
            actor_id=actor_id,
            source_type=source_type,
            source_id=source_id,
            action=resolved.action.value,
            supersede_id=supersede_id,
        )
        with self._owner_lock.acquire_owner_lock(owner_key=scope_key):
            created = self._writer.commit_derived(version, algorithm_version=SDK_ALGORITHM_VERSION)

        self._sync_record_resilient(tenant_id=tenant_id, memory_id=created.memory_id)
        if supersede_id:
            self._sync_record_resilient(tenant_id=tenant_id, memory_id=supersede_id)
        return created

    def _load_behavior_vectors_for_scope(
        self, *, tenant_id: str, scope_key: str, exp_records: list[MemoryItem]
    ) -> dict[str, list[float]]:
        if not exp_records:
            return {}
        return self._vector_store.get_vectors(
            scope_key=scope_key,
            memory_ids=[r.memory_id for r in exp_records],
            index_kind=IndexKind.BEHAVIOR.value,
            tenant_id=tenant_id,
        )

    def _sync_record_resilient(self, *, tenant_id: str, memory_id: str) -> None:
        self._projector.schedule_projection(tenant_id=tenant_id, memory_id=memory_id, prefer_inline=True)
