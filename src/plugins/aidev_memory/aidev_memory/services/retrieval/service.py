"""RetrievalRerankService：由宿主传入检索分数与记忆活跃度指标，重算排序分数与名次。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime

from .scorer import compute_activity_score, fuse_rrf_scores, rerank_candidates
from ...exceptions import InvalidOptionsError
from ...protocols.config import AlgorithmConfig
from ...protocols.retrieval import RankedMemory, RerankOptions, RetrievalCandidate


class RetrievalRerankService:
    """检索结果活跃度重排与 RRF 多路融合无状态服务（纯计算，不调用 LLM）。"""

    def __init__(self, config: AlgorithmConfig | None = None) -> None:
        if config is not None and not isinstance(config, AlgorithmConfig):
            raise InvalidOptionsError("config 必须为 AlgorithmConfig 或 None")
        self._config = config or AlgorithmConfig()

    @property
    def config(self) -> AlgorithmConfig:
        return self._config

    def _default_options(self) -> RerankOptions:
        return RerankOptions(
            rel_tie_tolerance=self._config.rel_tie_tolerance,
            strength_weight=self._config.strength_tie_weight,
            recency_weight=self._config.recency_tie_weight,
            idle_decay_days=self._config.idle_decay_days,
            recency_decay_days=self._config.recency_decay_days,
        )

    def _resolve_options(self, options: RerankOptions | None) -> RerankOptions:
        if options is None:
            return self._default_options()
        if not isinstance(options, RerankOptions):
            raise InvalidOptionsError("options 必须为 RerankOptions 或 None")
        return options

    def rerank(
        self,
        candidates: Sequence[RetrievalCandidate],
        *,
        top_k: int | None = None,
        now: datetime | None = None,
        options: RerankOptions | None = None,
    ) -> tuple[RankedMemory, ...]:
        """根据检索分数与记忆活跃度指标（引用次数、创建时间、最近引用时间）重算综合分与排序名次。"""
        opts = self._resolve_options(options)
        return rerank_candidates(candidates, options=opts, top_k=top_k, now=now)

    def compute_activity(
        self,
        *,
        citation_count: int = 0,
        created_at: datetime | None = None,
        last_cited_at: datetime | None = None,
        now: datetime | None = None,
        options: RerankOptions | None = None,
    ) -> float:
        """计算单条记忆的无 TTL 活跃度得分（范围 [0, 1]）。"""
        opts = self._resolve_options(options)
        return compute_activity_score(
            citation_count=citation_count,
            created_at=created_at,
            last_cited_at=last_cited_at,
            now=now,
            options=opts,
        )

    @staticmethod
    def fuse_rrf(
        channels: Mapping[str, Sequence[str]],
        weights: Mapping[str, float] | None = None,
        *,
        k: int = 60,
    ) -> dict[str, float]:
        """多通道倒数排名融合（RRF）。"""
        return fuse_rrf_scores(channels, weights, k=k)
