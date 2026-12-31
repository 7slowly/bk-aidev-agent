# -*- coding: utf-8 -*-
"""查询侧应用服务（CQRS Query）：纯三维 scope_key 联合召回、统一前缀目录浏览与 ≤20 跳 BFS 血缘。"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from aidev_memory.exceptions import InvalidInputError

from aidev_memory_engine.domain.enums import (
    IndexKind,
    MemoryLayer,
    MemoryType,
    RelationType,
)
from aidev_memory_engine.domain.exceptions import MemoryNotFoundError, ValidationError
from aidev_memory_engine.domain.models import (
    CatalogBrowseResult,
    ContextBundle,
    MemoryEventRecord,
    MemoryItem,
    MemoryLineageBundle,
    MemoryReadResult,
    MemoryRelationEdge,
    MemoryScope,
    ScoreWeights,
    SearchResultItem,
)
from aidev_memory_engine.domain.visibility import filter_readable_items
from aidev_memory_engine.ports import (
    EmbeddingProviderPort,
    VectorStorePort,
)
from aidev_memory_engine.retrieval.byte_budget import fit_text_fields, json_bytes, result_budget, utf8_bytes
from aidev_memory_engine.retrieval.catalog_tree import (
    attach_unassigned_groups,
    decode_browse_cursor,
    extract_catalog_tree,
    merge_scope_catalogs,
    page_members,
    render_browse_result,
)
from aidev_memory_engine.retrieval.scoring import rank_visible_memories
from aidev_memory_engine.storage import GovernanceStore, RecordReader, RecordWriter


class MemoryQueryService:
    """只读查询应用服务：纯三维坐标，按 read_scopes 授权的定长 scope_key 执行 L0/L1/L2 读取。"""

    def __init__(
        self,
        *,
        record_reader: RecordReader,
        record_writer: RecordWriter,
        governance_store: GovernanceStore,
        vector_store: VectorStorePort,
        embedding_provider: EmbeddingProviderPort,
        score_weights: ScoreWeights | None = None,
        catalog_max_bytes: int = 8000,
        browse_max_bytes: int = 8000,
        read_max_bytes: int = 16000,
        read_max_ids: int = 20,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._reader = record_reader
        self._writer = record_writer
        self._governance_store = governance_store
        self._vector_store = vector_store
        self._embedding = embedding_provider
        self._weights = score_weights or ScoreWeights()
        self._catalog_max_bytes = catalog_max_bytes
        self._browse_max_bytes = browse_max_bytes
        self._read_max_bytes = read_max_bytes
        self._read_max_ids = read_max_ids
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def get_static_context(
        self,
        scope: MemoryScope,
        *,
        max_profiles: int = 12,
        max_bytes: int | None = None,
    ) -> ContextBundle:
        """L0 静态上下文：为个人画像预留 25% 预算，再按 read_scopes 顺序合并统一前缀目录树。"""
        scope.require_scope("memory:read")
        budget = result_budget(max_bytes, self._catalog_max_bytes)

        profile_budget = max(256, budget // 4)
        profiles, used_profile_bytes = self._load_budgeted_profiles(
            scope, max_profiles=max_profiles, profile_budget=profile_budget
        )

        catalog_budget = min(budget, max(256, budget - min(used_profile_bytes, profile_budget)))
        snapshots = self._governance_store.get_catalogs_by_scope_keys(scope_keys=list(scope.read_scope_keys))
        catalog_version, catalog_domains, catalog_text, snapshot_ids, truncated = merge_scope_catalogs(
            snapshots=snapshots,
            ordered_targets=scope.read_scopes,
            budget_bytes=catalog_budget,
        )

        return ContextBundle(
            profiles=profiles,
            catalog_version=catalog_version,
            catalog_domains=catalog_domains,
            catalog_text=catalog_text,
            catalog_snapshot_ids=snapshot_ids,
            truncated=truncated,
        )

    def _load_budgeted_profiles(
        self, scope: MemoryScope, *, max_profiles: int, profile_budget: int
    ) -> tuple[list[MemoryItem], int]:
        personal_keys = scope.profile_scope_keys
        if not personal_keys:
            return [], 0
        raw_profiles = self._reader.list_active_profiles_by_scope_keys(
            scope_keys=personal_keys,
            limit=max_profiles * 2,
        )
        readable = filter_readable_items(raw_profiles, scope)
        readable.sort(key=lambda item: (scope.priority_rank(item.scope_key), -item.citation_count, -item.id))
        profiles: list[MemoryItem] = []
        used_bytes = 0
        for item in readable:
            item_size = utf8_bytes(item.summary) + 16
            if profiles and (used_bytes + item_size) > profile_budget:
                break
            profiles.append(item)
            used_bytes += item_size
            if len(profiles) >= max_profiles:
                break
        return profiles, used_bytes

    def browse_catalog(
        self,
        scope: MemoryScope,
        *,
        node_id: str = "",
        cursor: str = "",
        page: int = 1,
        page_size: int = 20,
        max_bytes: int | None = None,
    ) -> CatalogBrowseResult:
        """路 B 目录渐进探索：node_id 为空列出顶层领域，传领域 ID 列出主题，传主题 ID 列出条目预览。"""
        scope.require_scope("memory:read")
        if page < 1 or page_size < 1:
            raise ValidationError("page 与 page_size 必须为正整数")

        page_size = min(page_size, 20)
        try:
            budget = result_budget(max_bytes, self._browse_max_bytes)
        except (ValueError, InvalidInputError) as exc:
            raise ValidationError(str(exc)) from exc

        clean_node_id = (node_id or "").strip()
        expected_snapshot_id: str | None = None
        if cursor and cursor.strip():
            expected_snapshot_id, page = decode_browse_cursor(cursor)
        offset = (page - 1) * page_size

        if not scope.read_scopes:
            return CatalogBrowseResult(
                snapshot_id=None,
                level="domains",
                sections=[],
                page=page,
                page_size=page_size,
                total_items=0,
                has_more=False,
                truncated=False,
                stale_snapshot=False,
                next_hint="当前作用域暂无可读记忆目录。",
                next_cursor="",
            )

        snapshots = self._governance_store.get_catalogs_by_scope_keys(scope_keys=list(scope.read_scope_keys))
        current_snapshot_id, domains_map, topics_map, unassigned_ids = extract_catalog_tree(
            snapshots=snapshots,
            ordered_targets=scope.read_scopes,
        )
        if unassigned_ids and (not clean_node_id or "@unassigned" in clean_node_id):
            raw_unassigned = self._reader.get_active_by_ids(tenant_id=scope.tenant_id, memory_ids=unassigned_ids)
            attach_unassigned_groups(
                scope=scope,
                domains_map=domains_map,
                topics_map=topics_map,
                unassigned_records=filter_readable_items(raw_unassigned, scope),
            )

        stale = bool(expected_snapshot_id and current_snapshot_id and expected_snapshot_id != current_snapshot_id)
        if not clean_node_id:
            level = "domains"
            groups: list[tuple[str | None, list[str]]] = [(None, list(domains_map.keys()))]
        elif clean_node_id in domains_map:
            level = "topics"
            groups = [(clean_node_id, list(domains_map[clean_node_id]["topic_ids"]))]
        elif clean_node_id in topics_map:
            level = "memories"
            groups = [(clean_node_id, list(topics_map[clean_node_id]["memory_ids"]))]
        else:
            level = "domains"
            groups = []
            stale = True

        total_items = sum(len(ids) for _, ids in groups)
        selected = page_members(groups, offset, page_size)
        has_more = offset + len(selected) < total_items

        records_map: dict[str, MemoryItem] = {}
        if level == "memories" and selected:
            raw_recs = self._reader.get_active_by_ids(
                tenant_id=scope.tenant_id, memory_ids=[mid for _, mid in selected]
            )
            records_map = {rec.memory_id: rec for rec in filter_readable_items(raw_recs, scope)}

        return render_browse_result(
            scope=scope,
            level=level,
            selected=selected,
            domains_map=domains_map,
            topics_map=topics_map,
            records_map=records_map,
            snapshot_id=current_snapshot_id,
            stale_snapshot=stale,
            page=page,
            page_size=page_size,
            total_items=total_items,
            has_more=has_more,
            budget=budget,
        )

    def read_records(
        self,
        scope: MemoryScope,
        *,
        memory_ids: list[str],
        include_details: bool = True,
        count_as_access: bool = True,
        max_bytes: int | None = None,
    ) -> list[MemoryReadResult]:
        """按 ID 批量精读完整正文与明细（纯三维 scope_key 权威过滤，零 N+1）。"""
        scope.require_scope("memory:read")
        dedup_ids = list(dict.fromkeys(mid.strip() for mid in memory_ids if isinstance(mid, str) and mid.strip()))[
            : self._read_max_ids
        ]
        if not dedup_ids:
            return []
        try:
            budget = result_budget(max_bytes, self._read_max_bytes)
        except (ValueError, InvalidInputError) as exc:
            raise ValidationError(str(exc)) from exc

        raw_records = self._reader.get_active_by_ids(tenant_id=scope.tenant_id, memory_ids=dedup_ids)
        readable = filter_readable_items(raw_records, scope)
        visible_map = {rec.memory_id: rec for rec in readable}
        results = self._pack_read_results(
            scope=scope,
            dedup_ids=dedup_ids,
            visible_map=visible_map,
            include_details=include_details,
            budget=budget,
        )
        if results and count_as_access:
            self._writer.increment_citation_counts(
                tenant_id=scope.tenant_id,
                memory_ids=[item.memory_id for item in results],
                cited_at=self._clock(),
            )
        return results

    @staticmethod
    def _pack_read_results(
        *,
        scope: MemoryScope,
        dedup_ids: list[str],
        visible_map: dict[str, MemoryItem],
        include_details: bool,
        budget: int,
    ) -> list[MemoryReadResult]:
        rows: list[dict[str, Any]] = []
        fields: list[tuple[dict[str, Any], str, str, dict[str, Any]]] = []
        for mid in dedup_ids:
            rec = visible_map.get(mid)
            if rec is None:
                continue
            orig_body = {
                "content": rec.summary,
                "details": rec.details if (include_details and rec.details.strip()) else None,
                "conditions": rec.conditions
                if (rec.memory_type == MemoryType.EXPERIENCE and rec.conditions.strip())
                else None,
            }
            body: dict[str, Any] = {k: (v.lstrip()[:1] if v else None) for k, v in orig_body.items()}
            body["content"] = orig_body["content"].lstrip()[:1] if orig_body["content"] else ""
            row: dict[str, Any] = {
                "memory_id": rec.memory_id,
                "namespace": rec.namespace,
                "user_id": rec.user_id,
                "scope_key": rec.scope_key,
                "source_label": scope.label_for(rec.scope_key),
                "memory_type": rec.memory_type,
                "layer": rec.layer,
                "body": body,
                "truncated": body != orig_body,
            }
            rows.append(row)
            if json_bytes(rows) > budget:
                rows.pop()
                break
            for key, value in orig_body.items():
                if value:
                    fields.append((body, key, value, row))

        if not rows and visible_map:
            raise ValidationError("max_bytes 小于返回精读结果最小结构所需字节数")
        for row in rows:
            row["truncated"] = False
        if fields:
            try:
                fit_text_fields(rows, fields, budget)
            except (ValueError, InvalidInputError) as exc:
                raise ValidationError(str(exc)) from exc

        return [
            MemoryReadResult(
                memory_id=row["memory_id"],
                namespace=row["namespace"],
                user_id=row["user_id"],
                scope_key=row["scope_key"],
                source_label=row["source_label"],
                memory_type=row["memory_type"],
                layer=row["layer"],
                content=row["body"]["content"],
                details=row["body"]["details"],
                conditions=row["body"]["conditions"],
                truncated=bool(row["truncated"]),
            )
            for row in rows
        ]

    def search_memories(
        self,
        scope: MemoryScope,
        *,
        query: str,
        memory_types: list[str] | None = None,
        layers: list[str] | None = None,
        top_k: int = 8,
    ) -> list[SearchResultItem]:
        """L1 联合召回：按可读 scope_key 执行 Dense + 原生 BM25 双路 RRF，再按真相源二次校验重排。"""
        scope.require_scope("memory:read")
        query_clean = query.strip()
        if not query_clean:
            return []

        scope_keys = list(scope.read_scope_keys)
        if not scope_keys:
            return []

        query_embedding = self._embedding.embed_one(
            query_clean,
            tenant_id=scope.tenant_id,
            actor_id=scope.actor_id,
            caller_app_id=scope.caller_app_id,
        )
        recall_k = max(top_k * 4, 30)

        hits = self._vector_store.search(
            scope_keys=scope_keys,
            query=query_clean,
            query_embedding=query_embedding or None,
            memory_types=memory_types,
            layers=layers,
            index_kind=IndexKind.MEMORY.value,
            channel="hybrid",
            top_k=recall_k,
            tenant_id=scope.tenant_id,
        )
        hit_map = {hit.memory_id: hit for hit in hits}
        if not hit_map:
            return []

        candidate_records = self._reader.get_active_by_ids(tenant_id=scope.tenant_id, memory_ids=list(hit_map.keys()))
        visible_records = filter_readable_items(candidate_records, scope)
        final_items = self._rank_search_hits(visible_records, hit_map=hit_map, top_k=top_k, scope=scope)

        if final_items:
            self._writer.increment_retrieval_counts(
                tenant_id=scope.tenant_id, memory_ids=[item.record.memory_id for item in final_items]
            )
        return final_items

    def _assert_record_visible(self, scope: MemoryScope, record: MemoryItem | None) -> MemoryItem:
        if record is None or not filter_readable_items([record], scope):
            raise MemoryNotFoundError("记忆不存在或无权访问")
        return record

    def _hydrate_derived_source_counts(self, tenant_id: str, items: list[MemoryItem]) -> list[MemoryItem]:
        """批量回填派生记忆的直接支撑源数量到领域对象（单次 GROUP BY，零 N+1）。"""
        derived_ids = [item.memory_id for item in items if item.layer == MemoryLayer.DERIVED]
        if not derived_ids:
            return items
        counts = self._reader.count_derived_sources_by_memory_ids(tenant_id=tenant_id, memory_ids=derived_ids)
        return [
            replace(item, derived_source_count=counts.get(item.memory_id, 0)) if item.memory_id in counts else item
            for item in items
        ]

    def _rank_search_hits(
        self,
        visible_records: list[MemoryItem],
        *,
        hit_map: dict[str, Any],
        top_k: int,
        scope: MemoryScope,
    ) -> list[SearchResultItem]:
        reranked = rank_visible_memories(
            [(rec, hit_map[rec.memory_id].relevance_score) for rec in visible_records if rec.memory_id in hit_map],
            top_k=top_k,
            now=self._clock(),
            weights=self._weights,
            scope=scope,
        )
        return [
            SearchResultItem(
                record=rec,
                relevance_score=rel,
                composite_score=composite,
                route_sources=hit_map[rec.memory_id].route_sources,
                has_details=rec.has_details,
                source_label=scope.label_for(rec.scope_key),
            )
            for rec, rel, composite in reranked
        ]

    def list_records(
        self,
        scope: MemoryScope,
        *,
        role: str | None = None,
        memory_types: list[str] | None = None,
        layers: list[str] | None = None,
        include_inactive: bool = False,
        limit: int = 50,
    ) -> list[MemoryItem]:
        """按当前作用域可读 scope_key 集合查询记忆（可选按角色筛选）。"""
        scope.require_scope("memory:read")
        target_keys = self._resolve_read_scope_keys(scope, role=role)
        if not target_keys:
            return []

        records = self._reader.list_records_by_scope_keys(
            scope_keys=target_keys,
            memory_types=memory_types,
            layers=layers,
            include_inactive=include_inactive,
            limit=limit,
        )
        return self._hydrate_derived_source_counts(scope.tenant_id, filter_readable_items(records, scope)[:limit])

    def get_record_detail(self, scope: MemoryScope, *, memory_id: str) -> MemoryItem:
        """L2 单条记忆详情读取（支持有效与历史失效版本，附带派生来源计数）。"""
        scope.require_scope("memory:read")
        raw = self._reader.get_record_any_status(tenant_id=scope.tenant_id, memory_id=memory_id)
        record = self._assert_record_visible(scope, raw)
        return self._hydrate_derived_source_counts(scope.tenant_id, [record])[0]

    def get_record_versions(self, scope: MemoryScope, *, memory_id: str, max_depth: int = 20) -> list[MemoryItem]:
        """沿 SUPERSEDED_BY 双向遍历构造按时间倒序的完整版本历史链。"""
        scope.require_scope("memory:read")
        raw = self._reader.get_record_any_status(tenant_id=scope.tenant_id, memory_id=memory_id)
        self._assert_record_visible(scope, raw)

        visited: set[str] = {memory_id}
        frontier: list[str] = [memory_id]
        hops = max(1, min(int(max_depth), 20))
        for _ in range(hops):
            if not frontier:
                break
            batch_edges = self._reader.list_relations_for_memories(tenant_id=scope.tenant_id, memory_ids=frontier)
            next_frontier: list[str] = []
            for edge in batch_edges:
                if edge.relation_type != RelationType.SUPERSEDED_BY:
                    continue
                for node_id in (edge.from_memory_id, edge.to_memory_id):
                    if node_id not in visited:
                        visited.add(node_id)
                        next_frontier.append(node_id)
            frontier = next_frontier

        all_rows = self._reader.get_records_any_status_by_ids(tenant_id=scope.tenant_id, memory_ids=sorted(visited))
        visible = filter_readable_items(all_rows, scope)
        visible.sort(key=lambda item: (item.created_at, item.id), reverse=True)
        return self._hydrate_derived_source_counts(scope.tenant_id, visible)

    def list_record_events(self, scope: MemoryScope, *, memory_id: str, limit: int = 50) -> list[MemoryEventRecord]:
        """查询单条记忆的不可变审计事件链。"""
        scope.require_scope("memory:read")
        raw = self._reader.get_record_any_status(tenant_id=scope.tenant_id, memory_id=memory_id)
        self._assert_record_visible(scope, raw)
        return self._reader.list_record_events(tenant_id=scope.tenant_id, memory_id=memory_id, limit=limit)

    def get_record_lineage(self, scope: MemoryScope, *, memory_id: str, max_depth: int = 20) -> MemoryLineageBundle:
        """多跳有界 BFS 血缘溯源（≤20 跳，按层批量查边零 N+1）。"""
        scope.require_scope("memory:read")
        raw = self._reader.get_record_any_status(tenant_id=scope.tenant_id, memory_id=memory_id)
        self._assert_record_visible(scope, raw)

        visited: set[str] = {memory_id}
        frontier: list[str] = [memory_id]
        edge_map: dict[tuple[str, str, str], MemoryRelationEdge] = {}
        hops = max(1, min(int(max_depth), 20))

        for _ in range(hops):
            if not frontier:
                break
            batch_edges = self._reader.list_relations_for_memories(tenant_id=scope.tenant_id, memory_ids=frontier)
            next_frontier: list[str] = []
            for edge in batch_edges:
                key = (edge.from_memory_id, edge.to_memory_id, edge.relation_type)
                if key not in edge_map:
                    edge_map[key] = edge
                for node_id in (edge.from_memory_id, edge.to_memory_id):
                    if node_id not in visited:
                        visited.add(node_id)
                        next_frontier.append(node_id)
            frontier = next_frontier

        related_ids = sorted(visited - {memory_id})
        if not related_ids:
            return MemoryLineageBundle(
                memory_id=memory_id,
                upstream_sources=[],
                downstream_derived=[],
                superseded_from=[],
                superseded_by=[],
                merged_from=[],
                edges=[],
            )

        related_records = self._reader.get_records_any_status_by_ids(tenant_id=scope.tenant_id, memory_ids=related_ids)
        visible_related = self._hydrate_derived_source_counts(
            scope.tenant_id, filter_readable_items(related_records, scope)
        )
        visible_map = {item.memory_id: item for item in visible_related}
        visible_node_ids = set(visible_map.keys()) | {memory_id}
        visible_edges = [
            edge
            for edge in edge_map.values()
            if edge.from_memory_id in visible_node_ids and edge.to_memory_id in visible_node_ids
        ]
        return self._assemble_lineage_bundle(
            memory_id=memory_id,
            edges=visible_edges,
            visible_map=visible_map,
        )

    @staticmethod
    def _assemble_lineage_bundle(
        *,
        memory_id: str,
        edges: list[MemoryRelationEdge],
        visible_map: dict[str, MemoryItem],
    ) -> MemoryLineageBundle:
        """从有界 BFS 边集分别汇总上下游直达与多跳血缘节点列表。"""
        buckets: dict[str, dict[str, MemoryItem]] = {
            "upstream": {},
            "downstream": {},
            "sup_from": {},
            "sup_by": {},
            "merged_from": {},
        }
        out_adj: dict[str, list[MemoryRelationEdge]] = {}
        in_adj: dict[str, list[MemoryRelationEdge]] = {}
        for edge in edges:
            out_adj.setdefault(edge.from_memory_id, []).append(edge)
            in_adj.setdefault(edge.to_memory_id, []).append(edge)

        def _walk(start: str, rel_types: set[str], forward: bool) -> list[MemoryItem]:
            seen: set[str] = {start}
            q: deque[str] = deque([start])
            found: list[MemoryItem] = []
            while q:
                curr = q.popleft()
                for e in (out_adj if forward else in_adj).get(curr, ()):
                    if e.relation_type not in rel_types:
                        continue
                    nxt = e.to_memory_id if forward else e.from_memory_id
                    if nxt in seen:
                        continue
                    seen.add(nxt)
                    if nxt in visible_map:
                        found.append(visible_map[nxt])
                    q.append(nxt)
            return found

        for item in _walk(memory_id, {RelationType.DERIVED_FROM.value}, forward=True):
            buckets["upstream"][item.memory_id] = item
        for item in _walk(memory_id, {RelationType.DERIVED_FROM.value}, forward=False):
            buckets["downstream"][item.memory_id] = item
        for item in _walk(memory_id, {RelationType.SUPERSEDED_BY.value}, forward=False):
            buckets["sup_from"][item.memory_id] = item
        for item in _walk(memory_id, {RelationType.SUPERSEDED_BY.value}, forward=True):
            buckets["sup_by"][item.memory_id] = item
        for item in _walk(memory_id, {RelationType.MERGED_FROM.value}, forward=True):
            buckets["merged_from"][item.memory_id] = item
        for item in _walk(memory_id, {RelationType.MERGED_FROM.value}, forward=False):
            buckets["sup_by"][item.memory_id] = item

        return MemoryLineageBundle(
            memory_id=memory_id,
            upstream_sources=list(buckets["upstream"].values()),
            downstream_derived=list(buckets["downstream"].values()),
            superseded_from=list(buckets["sup_from"].values()),
            superseded_by=list(buckets["sup_by"].values()),
            merged_from=list(buckets["merged_from"].values()),
            edges=edges,
        )

    @staticmethod
    def _resolve_read_scope_keys(scope: MemoryScope, *, role: str | None) -> list[str]:
        if role is None:
            return list(scope.read_scope_keys)
        return [t.scope_key for t in scope.read_scopes if t.role == role]
