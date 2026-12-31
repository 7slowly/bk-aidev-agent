"""CatalogService：两级记忆目录一站式增量更新/全量重建（含超限主题治理与快照定稿）及常驻摘要渲染服务。"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime

from .clustering import cluster_catalog_batches, ensure_unit_vectors
from .governor import govern_topics
from .planner import _MutableTree, plan_batch
from .renderer import ToolHandleMap, render_catalog_summary
from ...enums import CatalogMode, MemoryType
from ...exceptions import InvalidInputError, InvalidOptionsError
from ...packages.vectors import unit_vectors
from ...protocols._validation import check_bool, check_enum, check_utc_datetime
from ...protocols.catalog import (
    CatalogSnapshot,
    CatalogSnapshotResult,
    CatalogWorkTree,
    CompactCommitResult,
)
from ...protocols.config import AlgorithmConfig
from ...protocols.llm import EmbedInvoker, LLMInvoker, RuntimeHooks
from ...protocols.memory import MemoryInput, MergedSourceDraft


class CatalogService:
    """两级记忆目录（领域 -> 主题）一站式更新治理与 L0 常驻渲染无状态服务。"""

    def __init__(self, config: AlgorithmConfig | None = None) -> None:
        if config is not None and not isinstance(config, AlgorithmConfig):
            raise InvalidOptionsError("config 必须为 AlgorithmConfig 或 None")
        self._config = config or AlgorithmConfig()

    @property
    def config(self) -> AlgorithmConfig:
        return self._config

    def update(
        self,
        active_records: Sequence[MemoryInput],
        *,
        llm: LLMInvoker,
        baseline: CatalogSnapshot | None = None,
        mode: CatalogMode | str = CatalogMode.INCREMENTAL,
        vectors: Mapping[str, Sequence[float]] | None = None,
        embed: EmbedInvoker | None = None,
        recall_candidate_topics: Callable[[CatalogWorkTree, Sequence[MemoryInput]], Sequence[str]] | None = None,
        on_compact_merge: Callable[[str, Sequence[MergedSourceDraft]], CompactCommitResult] | None = None,
        enable_compact: bool = True,
        enable_split: bool = True,
        render_summary: bool = True,
        now: datetime | None = None,
        hooks: RuntimeHooks | None = None,
    ) -> CatalogSnapshotResult:
        """一站式完成两级目录更新闭环（完整对应 aidev-memory catalog_update）：

        1. 基线失效剔除 + 普通池/画像池余弦聚类分批 + 滚动归属规划（含批间新节点摘要与失败拆单重放）；
        2. 超限主题「先压后拆」治理（阶段 1 source+derived 按周压缩回调落盘 + 阶段 2 FPS 抽样 1->2..6 拆分、fixed 重分配与异常原子回滚）；
        3. 空节点裁剪 + 自底向上刷新变更主题与领域摘要 + 全量活跃记忆无重无漏覆盖校验与快照定稿（无变更时直接复用 baseline 且 changed=False）。
        """
        if isinstance(active_records, (str, bytes)) or not isinstance(active_records, Iterable):
            raise InvalidInputError("active_records 必须为 MemoryInput 序列")
        if not callable(llm):
            raise InvalidInputError("需要提供可调用的单次同步模型回调 llm")
        if baseline is not None and not isinstance(baseline, CatalogSnapshot):
            raise InvalidInputError("baseline 必须为 CatalogSnapshot 或 None")
        if recall_candidate_topics is not None and not callable(recall_candidate_topics):
            raise InvalidInputError("recall_candidate_topics 必须为可调用对象或 None")
        if on_compact_merge is not None and not callable(on_compact_merge):
            raise InvalidInputError("on_compact_merge 必须为可调用对象或 None")
        if hooks is not None and not isinstance(hooks, RuntimeHooks):
            raise InvalidOptionsError("hooks 必须为 RuntimeHooks 或 None")

        resolved_mode = check_enum(mode, CatalogMode, "mode")
        assert resolved_mode is not None
        check_bool(enable_compact, "enable_compact")
        check_bool(enable_split, "enable_split")
        check_bool(render_summary, "render_summary")
        checked_now = check_utc_datetime(now, "now", allow_none=True)

        records_by_id: dict[str, MemoryInput] = {}
        for rec in active_records:
            if not isinstance(rec, MemoryInput):
                raise InvalidInputError("active_records 元素必须为 MemoryInput")
            if rec.memory_id in records_by_id:
                raise InvalidInputError(f"active_records 包含重复记忆 ID：{rec.memory_id!r}")
            if rec.memory_type is None or not (rec.content and rec.content.strip()):
                raise InvalidInputError(f"活跃记忆 {rec.memory_id!r} 缺少 memory_type 或非空 content")
            records_by_id[rec.memory_id] = rec

        # 阶段 1：基线失效剔除与分池聚类滚动规划
        effective_baseline = baseline if resolved_mode == CatalogMode.INCREMENTAL else None
        if effective_baseline is not None:
            baseline_members = {mid for top in effective_baseline.topics for mid in top.memory_ids}
            removed_ids = baseline_members - records_by_id.keys()
            initial_work_tree = CatalogWorkTree.from_snapshot(effective_baseline, removed_ids=removed_ids)
        else:
            initial_work_tree = CatalogWorkTree()

        mtree = _MutableTree.from_work_tree(initial_work_tree)
        unit_vecs = unit_vectors(vectors, sorted(records_by_id))

        known_ids = {mid for top in mtree.topics.values() for mid in top.memory_ids}
        pending = [records_by_id[mid] for mid in sorted(records_by_id.keys() - known_ids)]
        unassigned: set[str] = set()

        if pending:
            pending_vecs = ensure_unit_vectors(pending, unit_vecs, embed)
            unit_vecs.update(pending_vecs)
            ordinary_pending = [row for row in pending if row.memory_type != MemoryType.USER_PROFILE]
            profile_pending = [row for row in pending if row.memory_type == MemoryType.USER_PROFILE]

            ordinary_batches = cluster_catalog_batches(ordinary_pending, unit_vecs, self._config)
            for idx, batch in enumerate(ordinary_batches):
                unassigned.update(
                    plan_batch(
                        mtree,
                        batch,
                        records_by_id,
                        llm,
                        self._config,
                        pool="ordinary",
                        vectors=unit_vecs,
                        embed=embed,
                        recall_candidate_topics=recall_candidate_topics,
                        hooks=hooks,
                    )
                )
                if idx + 1 < len(ordinary_batches):
                    mtree.label_nodes(records_by_id, llm, self._config, only_new=True, hooks=hooks)

            if profile_pending:
                mtree.ensure_profile_domain(self._config)
                profile_batches = cluster_catalog_batches(profile_pending, unit_vecs, self._config)
                for idx, batch in enumerate(profile_batches):
                    unassigned.update(
                        plan_batch(
                            mtree,
                            batch,
                            records_by_id,
                            llm,
                            self._config,
                            pool="profile",
                            vectors=unit_vecs,
                            embed=embed,
                            recall_candidate_topics=recall_candidate_topics,
                            hooks=hooks,
                        )
                    )
                    if idx + 1 < len(profile_batches):
                        mtree.label_nodes(records_by_id, llm, self._config, only_new=True, hooks=hooks)

        # 阶段 2：超限主题「先压后拆」闭环治理
        expected_active = set(records_by_id.keys())
        compacted_ids, split_ids = govern_topics(
            mtree,
            records_by_id,
            unit_vecs,
            expected_active,
            llm,
            self._config,
            mode=resolved_mode,
            embed=embed,
            on_compact_merge=on_compact_merge,
            enable_compact=enable_compact,
            enable_split=enable_split,
            now=checked_now,
            hooks=hooks,
        )

        # 阶段 3：空节点裁剪、自底向上摘要刷新、无重无漏覆盖校验与快照定稿
        clean_unassigned = tuple(sorted(unassigned))
        mtree.prune()
        mtree.label_nodes(records_by_id, llm, self._config, only_new=False, hooks=hooks)
        candidate = mtree.build_snapshot(clean_unassigned, expected_active, self._config)

        if baseline is not None and (candidate.domains, candidate.topics, candidate.unassigned_ids) == (
            baseline.domains,
            baseline.topics,
            baseline.unassigned_ids,
        ):
            final_snapshot = baseline
            changed = False
        else:
            final_snapshot = candidate
            changed = True

        summary_text = self.render_summary(final_snapshot) if render_summary else ""
        return CatalogSnapshotResult(
            snapshot=final_snapshot,
            changed=changed,
            rendered_summary=summary_text,
            compacted_topic_ids=compacted_ids,
            split_topic_ids=split_ids,
            unassigned_ids=clean_unassigned,
        )

    def render_summary(
        self,
        snapshot: CatalogSnapshot | None,
        *,
        ranked_domain_ids: Sequence[str] | None = None,
        max_bytes: int | None = None,
        handle_map: ToolHandleMap | None = None,
    ) -> str:
        """渲染注入给 Agent 的常驻摘要目录文本（6 级 UTF-8 渐进降级 + [N] 条数标注）。"""
        return render_catalog_summary(
            snapshot,
            self._config,
            ranked_domain_ids=ranked_domain_ids,
            max_bytes=max_bytes,
            handle_map=handle_map,
        )
