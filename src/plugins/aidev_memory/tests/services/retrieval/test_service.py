"""RetrievalRerankService 单元测试：对齐 aidev-memory search_read 的相关性等价段活跃度重排与 RRF 多路融合。"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

from aidev_memory.protocols import RerankOptions, RetrievalCandidate
from aidev_memory.services.retrieval import RetrievalRerankService


def test_rerank_equivalence_band_and_monotonic_final_score(base_now: datetime) -> None:
    svc = RetrievalRerankService()

    # m-low-active：相关性 0.90，但创建较久且 0 引用
    # m-high-active：相关性 0.88（在 5% 等价段容忍度 0.90*0.05=0.045 内），刚创建且高频引用
    # m-far-active：相关性 0.60（超出等价段），即使超高频引用也不能越级压过 0.88/0.90
    candidates = [
        RetrievalCandidate(
            memory_id="m-low-active",
            retrieval_score=0.90,
            citation_count=0,
            created_at=base_now - timedelta(days=300),
        ),
        RetrievalCandidate(
            memory_id="m-high-active",
            retrieval_score=0.88,
            citation_count=20,
            created_at=base_now - timedelta(days=2),
            last_cited_at=base_now - timedelta(hours=6),
        ),
        RetrievalCandidate(
            memory_id="m-far-active",
            retrieval_score=0.60,
            citation_count=100,
            created_at=base_now,
            last_cited_at=base_now,
        ),
        RetrievalCandidate(
            memory_id="m-no-time",
            retrieval_score=0.20,
            citation_count=5,
            created_at=None,
        ),
    ]

    ranked = svc.rerank(candidates, now=base_now)
    assert [row.memory_id for row in ranked] == [
        "m-high-active",
        "m-low-active",
        "m-far-active",
        "m-no-time",
    ]
    assert [row.rank for row in ranked] == [1, 2, 3, 4]
    assert ranked[0].activity_score > ranked[1].activity_score
    assert ranked[3].activity_score == 0.0
    # final_score 与最终名次严格单调递减，且与原检索分保持同一量纲
    assert ranked[0].final_score > ranked[1].final_score > ranked[2].final_score > ranked[3].final_score

    # top_k 截断
    top2 = svc.rerank(candidates, top_k=2, now=base_now)
    assert len(top2) == 2
    assert top2[0].memory_id == "m-high-active"

    # RRF 小尺度分数（~0.016）下无需额外归一化即可按 5% 相对等价段准确破平并保持 final_score 单调
    rrf_candidates = [
        RetrievalCandidate(
            memory_id="old-item",
            retrieval_score=0.0160,
            citation_count=0,
            created_at=base_now - timedelta(days=365),
        ),
        RetrievalCandidate(
            memory_id="active-item",
            retrieval_score=0.0154,  # 0.0160 - 0.0154 = 0.0006 <= 0.0160 * 0.05 = 0.0008
            citation_count=50,
            created_at=base_now,
            last_cited_at=base_now,
        ),
        RetrievalCandidate(
            memory_id="distant-item",
            retrieval_score=0.0120,  # 超出 5% 等价段
            citation_count=200,
            created_at=base_now,
            last_cited_at=base_now,
        ),
    ]
    rrf_ranked = svc.rerank(rrf_candidates, now=base_now, options=RerankOptions(rel_tie_tolerance=0.05))
    assert [row.memory_id for row in rrf_ranked] == ["active-item", "old-item", "distant-item"]
    assert rrf_ranked[0].final_score > rrf_ranked[1].final_score > rrf_ranked[2].final_score


def test_compute_activity_and_fuse_rrf(base_now: datetime) -> None:
    svc = RetrievalRerankService()
    act = svc.compute_activity(citation_count=1, created_at=base_now, last_cited_at=base_now, now=base_now)
    # citation_count=1, idle=0, age=0 => strength=1+ln(1)=1.0 => 0.7*(1/2) + 0.3*1.0 = 0.65
    assert math.isclose(act, 0.65, rel_tol=1e-6)

    rrf = svc.fuse_rrf(
        {
            "dense": ["m1", "m2", "m1"],  # 单通道重复项自动保序去重
            "bm25": ["m2", "m3"],
        },
        weights={"dense": 1.0, "bm25": 0.5},
        k=60,
    )
    assert math.isclose(rrf["m1"], 1.0 / 61, rel_tol=1e-9)
    assert math.isclose(rrf["m2"], 1.0 / 62 + 0.5 / 61, rel_tol=1e-9)
    assert math.isclose(rrf["m3"], 0.5 / 62, rel_tol=1e-9)
