"""检索相关性与记忆活跃度等价段重排及 RRF 多通道融合底层算法（严格对齐 aidev-memory search_read）。"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime

from ...exceptions import InvalidInputError
from ...protocols._validation import check_float, check_int, check_nonblank_str, check_utc_datetime
from ...protocols.retrieval import RankedMemory, RerankOptions, RetrievalCandidate


def compute_activity_score(
    *,
    citation_count: int = 0,
    created_at: datetime | None = None,
    last_cited_at: datetime | None = None,
    now: datetime | None = None,
    options: RerankOptions,
) -> float:
    """按 search_read 衰减口径计算单条记忆活跃度得分（范围 [0, 1]，无创建时间时退化为 0.0）。"""
    citations = check_int(citation_count, "citation_count", min_value=0)
    created = check_utc_datetime(created_at, "created_at", allow_none=True)
    if created is None:
        return 0.0
    cited_at = check_utc_datetime(last_cited_at, "last_cited_at", allow_none=True)
    current = check_utc_datetime(now, "now", allow_none=True) or datetime.now(UTC)

    idle_anchor = cited_at or created
    idle_days = max(0.0, (current - idle_anchor).total_seconds() / 86400.0)
    age_days = max(0.0, (current - created).total_seconds() / 86400.0)

    strength = (1.0 + math.log(max(1, citations))) * math.exp(-idle_days / options.idle_decay_days)
    recency = math.exp(-age_days / options.recency_decay_days)
    total_weight = options.strength_weight + options.recency_weight
    score = (options.strength_weight * (strength / (1.0 + strength)) + options.recency_weight * recency) / total_weight
    return round(score, 6)


def rerank_candidates(
    candidates: Sequence[RetrievalCandidate],
    *,
    options: RerankOptions,
    top_k: int | None = None,
    now: datetime | None = None,
) -> tuple[RankedMemory, ...]:
    """按 aidev-memory search_read 口径执行相关性等价段活跃度重排，并输出与排序严格单调一致的 final_score。"""
    if isinstance(candidates, (str, bytes)) or not isinstance(candidates, Iterable):
        raise InvalidInputError("candidates 必须为 RetrievalCandidate 序列")
    items = list(candidates)
    if top_k is not None:
        check_int(top_k, "top_k", min_value=1)
    current = check_utc_datetime(now, "now", allow_none=True) or datetime.now(UTC)
    if not items:
        return ()

    seen_ids: set[str] = set()
    activity_map: dict[str, float] = {}
    for item in items:
        if not isinstance(item, RetrievalCandidate):
            raise InvalidInputError("candidates 元素必须为 RetrievalCandidate")
        if item.memory_id in seen_ids:
            raise InvalidInputError(f"candidates 包含重复 memory_id：{item.memory_id!r}")
        seen_ids.add(item.memory_id)
        activity_map[item.memory_id] = compute_activity_score(
            citation_count=item.citation_count,
            created_at=item.created_at,
            last_cited_at=item.last_cited_at,
            now=current,
            options=options,
        )

    limit = len(items) if top_k is None else min(top_k, len(items))
    by_rel = sorted(items, key=lambda cand: (-cand.retrieval_score, cand.memory_id))

    ordered_entries: list[tuple[RetrievalCandidate, float, float]] = []
    start = 0
    tol = options.rel_tie_tolerance
    while start < len(by_rel) and len(ordered_entries) < limit:
        end = start + 1
        anchor = by_rel[start].retrieval_score
        tol_band = tol * anchor
        while end < len(by_rel) and anchor - by_rel[end].retrieval_score <= tol_band:
            end += 1
        group = sorted(
            by_rel[start:end],
            key=lambda cand: (-activity_map[cand.memory_id], -cand.retrieval_score, cand.memory_id),
        )
        for cand in group[: limit - len(ordered_entries)]:
            activity = activity_map[cand.memory_id]
            # 等价段保序重算分：段内由 activity 破平，跨段与检索分同量纲且严格单调不越界
            final_score = round(anchor * (1.0 - tol + tol * activity), 9)
            ordered_entries.append((cand, activity, final_score))
        start = end

    return tuple(
        RankedMemory(
            memory_id=cand.memory_id,
            rank=rank,
            retrieval_score=cand.retrieval_score,
            activity_score=activity,
            final_score=final_score,
        )
        for rank, (cand, activity, final_score) in enumerate(ordered_entries, start=1)
    )


def fuse_rrf_scores(
    channels: Mapping[str, Sequence[str]],
    weights: Mapping[str, float] | None = None,
    *,
    k: int = 60,
) -> dict[str, float]:
    """多召回通道倒数排名融合（RRF）：单通道先保序去重，再按通道权重累加 `weight / (k + rank)`。"""
    check_int(k, "k", min_value=1)
    if not isinstance(channels, Mapping):
        raise InvalidInputError("channels 必须为映射")
    if weights is not None and not isinstance(weights, Mapping):
        raise InvalidInputError("weights 必须为映射或 None")

    scores: dict[str, float] = {}
    for channel_name, raw_ids in channels.items():
        check_nonblank_str(channel_name, "channel_name")
        if isinstance(raw_ids, (str, bytes)) or not isinstance(raw_ids, Iterable):
            raise InvalidInputError(f"通道 {channel_name!r} 的命中列表必须为字符串序列")
        weight = 1.0
        if weights is not None:
            if channel_name not in weights:
                raise InvalidInputError(f"weights 缺少通道 {channel_name!r} 的权重配置")
            weight = check_float(weights[channel_name], f"weights[{channel_name!r}]", min_value=0.0)
        dedup_ids: list[str] = []
        seen: set[str] = set()
        for mid in raw_ids:
            check_nonblank_str(mid, "memory_id")
            if mid not in seen:
                seen.add(mid)
                dedup_ids.append(mid)
        if weight == 0.0:
            continue
        for rank, mid in enumerate(dedup_ids, start=1):
            scores[mid] = scores.get(mid, 0.0) + weight / (k + rank)
    return scores
