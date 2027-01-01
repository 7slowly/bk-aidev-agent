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
    if dense_scores and bm25_scores:
        ranks = {
            route: sorted(scores, key=lambda mid: (-scores[mid], mid))
            for route, scores in (("dense", dense_scores), ("bm25", bm25_scores))
        }
        weights = {"dense": _RRF_DENSE_WEIGHT, "bm25": _RRF_BM25_WEIGHT}
        rrf = RetrievalRerankService.fuse_rrf(ranks, weights, k=_RRF_K)
        ceiling = sum(weights.values()) / (_RRF_K + 1.0)
        scores = {
            mid: 0.5 * (value / ceiling) + 0.5 * max(dense_scores.get(mid, 0.0), bm25_scores.get(mid, 0.0))
            for mid, value in rrf.items()
        }
    else:
        scores = dense_scores or bm25_scores

    ranked = [(mid, round(min(1.0, max(0.0, score)), 6)) for mid, score in scores.items()]
    ranked.sort(key=lambda item: (-item[1], item[0]))
    routes = (("global_dense", dense_scores), ("global_bm25", bm25_scores))
    return [
        VectorSearchHit(memory_id=mid, relevance_score=score, route_sources=tuple(r for r, leg in routes if mid in leg))
        for mid, score in ranked[:top_k]
    ]
