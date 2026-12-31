"""向量与词项召回共用的排名融合规则。"""

from aidev_memory.services.retrieval import RetrievalRerankService

from aidev_memory_engine.domain.models import VectorSearchHit

_RRF_K = 60
_RRF_DENSE_WEIGHT = 1.0
_RRF_BM25_WEIGHT = 0.8


def fuse_results(
    *,
    dense_scores: dict[str, float],
    bm25_scores: dict[str, float],
    top_k: int,
) -> list[VectorSearchHit]:
    """使用 RetrievalRerankService.fuse_rrf 执行 Dense 与 BM25 加权 RRF 融合，缺单路时平滑降级。"""
    has_dense = bool(dense_scores)
    has_bm25 = bool(bm25_scores)
    scored: list[VectorSearchHit] = []

    if has_dense and has_bm25:
        dense_ordered = [mid for mid, _ in sorted(dense_scores.items(), key=lambda p: (-p[1], p[0]))]
        bm25_ordered = [mid for mid, _ in sorted(bm25_scores.items(), key=lambda p: (-p[1], p[0]))]
        rrf_scores = RetrievalRerankService.fuse_rrf(
            {"dense": dense_ordered, "bm25": bm25_ordered},
            {"dense": _RRF_DENSE_WEIGHT, "bm25": _RRF_BM25_WEIGHT},
            k=_RRF_K,
        )
        max_rrf = (_RRF_DENSE_WEIGHT + _RRF_BM25_WEIGHT) / (_RRF_K + 1.0)
        for mid, rrf in rrf_scores.items():
            best_leg = max(dense_scores.get(mid, 0.0), bm25_scores.get(mid, 0.0))
            blended = 0.5 * (rrf / max_rrf) + 0.5 * best_leg
            routes: list[str] = []
            if mid in dense_scores:
                routes.append("global_dense")
            if mid in bm25_scores:
                routes.append("global_bm25")
            scored.append(
                VectorSearchHit(
                    memory_id=mid,
                    relevance_score=round(min(1.0, max(0.0, blended)), 6),
                    route_sources=tuple(routes),
                )
            )
    elif has_dense:
        for mid, score in dense_scores.items():
            scored.append(
                VectorSearchHit(
                    memory_id=mid,
                    relevance_score=round(min(1.0, max(0.0, score)), 6),
                    route_sources=("global_dense",),
                )
            )
    elif has_bm25:
        for mid, score in bm25_scores.items():
            scored.append(
                VectorSearchHit(
                    memory_id=mid,
                    relevance_score=round(min(1.0, max(0.0, score)), 6),
                    route_sources=("global_bm25",),
                )
            )

    scored.sort(key=lambda item: (-item.relevance_score, item.memory_id))
    return scored[:top_k]
