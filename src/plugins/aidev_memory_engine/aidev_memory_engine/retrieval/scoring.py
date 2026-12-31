# -*- coding: utf-8 -*-
"""纯领域薄适配：复用 aidev_memory.services.retrieval.RetrievalRerankService 完成活跃度与等价段重排。"""

from __future__ import annotations

from datetime import datetime, timezone

from aidev_memory.protocols import RerankOptions, RetrievalCandidate
from aidev_memory.services.retrieval import RetrievalRerankService

from aidev_memory_engine.domain.models import MemoryItem, MemoryScope, ScoreWeights

_DEFAULT_RERANK_SERVICE = RetrievalRerankService()


def _ensure_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _to_rerank_options(weights: ScoreWeights | None) -> RerankOptions:
    w = weights or ScoreWeights()
    return RerankOptions(
        rel_tie_tolerance=w.rel_tie_tolerance,
        strength_weight=w.strength_tie_weight,
        recency_weight=w.recency_tie_weight,
        idle_decay_days=w.idle_decay_days,
        recency_decay_days=w.recency_decay_days,
    )


def compute_activity_score(
    *,
    citation_count: int,
    created_at: datetime,
    last_cited_at: datetime | None = None,
    now: datetime | None = None,
    weights: ScoreWeights | None = None,
) -> float:
    """计算近似同分组内活跃度得分（委托 RetrievalRerankService.compute_activity）。"""
    return _DEFAULT_RERANK_SERVICE.compute_activity(
        citation_count=max(0, int(citation_count)),
        created_at=_ensure_utc(created_at),
        last_cited_at=_ensure_utc(last_cited_at),
        now=_ensure_utc(now) or datetime.now(tz=timezone.utc),
        options=_to_rerank_options(weights),
    )


def compute_composite_score(
    *,
    relevance: float,
    citation_count: int,
    updated_at: datetime,
    last_cited_at: datetime | None = None,
    now: datetime | None = None,
    weights: ScoreWeights | None = None,
) -> float:
    """计算单条综合检索得分（保留给单测与观测）。"""
    w = weights or ScoreWeights()
    activity = compute_activity_score(
        citation_count=citation_count,
        created_at=updated_at,
        last_cited_at=last_cited_at,
        now=now,
        weights=w,
    )
    rel = max(0.0, min(1.0, relevance))
    return round(w.relevance * rel + (1.0 - w.relevance) * activity, 6)


def rerank_with_tie_break(
    items: list[tuple[MemoryItem, float]],
    *,
    top_k: int,
    now: datetime | None = None,
    weights: ScoreWeights | None = None,
) -> list[tuple[MemoryItem, float, float]]:
    """按相关性等价段（rel_tie_tolerance=0.05）委托 RetrievalRerankService.rerank 执行活跃度重排。"""
    if not items or top_k <= 0:
        return []
    current = _ensure_utc(now) or datetime.now(tz=timezone.utc)
    options = _to_rerank_options(weights)

    dedup: dict[str, tuple[MemoryItem, float]] = {}
    for rec, rel in items:
        clamped_rel = max(0.0, float(rel))
        existing = dedup.get(rec.memory_id)
        if existing is None or clamped_rel > existing[1]:
            dedup[rec.memory_id] = (rec, clamped_rel)

    candidates = [
        RetrievalCandidate(
            memory_id=rec.memory_id,
            retrieval_score=rel,
            citation_count=max(0, int(rec.citation_count)),
            created_at=_ensure_utc(rec.created_at),
            last_cited_at=_ensure_utc(rec.last_cited_at),
        )
        for rec, rel in dedup.values()
    ]
    ranked = _DEFAULT_RERANK_SERVICE.rerank(
        candidates,
        top_k=top_k,
        now=current,
        options=options,
    )
    return [(dedup[item.memory_id][0], item.retrieval_score, item.final_score) for item in ranked]


def rank_visible_memories(
    candidates: list[tuple[MemoryItem, float]],
    *,
    scope: MemoryScope,
    top_k: int,
    now: datetime,
    weights: ScoreWeights,
) -> list[tuple[MemoryItem, float, float]]:
    """先取相关性与活跃度窗口，再在同分窗口内按 read_scopes 顺序破平。"""
    if top_k <= 0:
        return []
    reranked = rerank_with_tie_break(candidates, top_k=2 * top_k, now=now, weights=weights)
    reranked.sort(
        key=lambda entry: (
            -round(entry[2], 2),
            scope.priority_rank(entry[0].scope_key),
            -entry[2],
            entry[0].memory_id,
        )
    )
    return reranked[:top_k]
