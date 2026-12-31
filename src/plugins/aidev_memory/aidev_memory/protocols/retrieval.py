"""检索相关性分数与记忆活跃度重排打分的数据契约（对齐 aidev-memory search_read 口径）。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from ._validation import check_float, check_int, check_nonblank_str, check_utc_datetime
from ..exceptions import InvalidInputError, InvalidOptionsError


@dataclass(frozen=True)
class RetrievalCandidate:
    """单条待重排候选记忆（仅携带检索分数与记忆自身活跃度指标，零平台无关字段）。"""

    memory_id: str
    retrieval_score: float
    citation_count: int = 0
    created_at: datetime | None = None
    last_cited_at: datetime | None = None

    def __post_init__(self) -> None:
        check_nonblank_str(self.memory_id, "memory_id")
        score = check_float(self.retrieval_score, "retrieval_score", min_value=0.0, error_cls=InvalidInputError)
        citations = check_int(self.citation_count, "citation_count", min_value=0, error_cls=InvalidInputError)
        created = check_utc_datetime(self.created_at, "created_at", allow_none=True, error_cls=InvalidInputError)
        cited_at = check_utc_datetime(self.last_cited_at, "last_cited_at", allow_none=True, error_cls=InvalidInputError)

        object.__setattr__(self, "retrieval_score", score)
        object.__setattr__(self, "citation_count", citations)
        object.__setattr__(self, "created_at", created)
        object.__setattr__(self, "last_cited_at", cited_at)


@dataclass(frozen=True)
class RerankOptions:
    """检索等价段活跃度重排参数（对齐 aidev-memory search_read）。"""

    rel_tie_tolerance: float = 0.05
    strength_weight: float = 0.70
    recency_weight: float = 0.30
    idle_decay_days: float = 180.0
    recency_decay_days: float = 365.0

    def __post_init__(self) -> None:
        tol = check_float(
            self.rel_tie_tolerance, "rel_tie_tolerance", min_value=0.0, max_value=1.0, error_cls=InvalidOptionsError
        )
        strength_val = check_float(
            self.strength_weight, "strength_weight", min_value=0.0, error_cls=InvalidOptionsError
        )
        recency_val = check_float(self.recency_weight, "recency_weight", min_value=0.0, error_cls=InvalidOptionsError)
        if strength_val + recency_val <= 0.0:
            raise InvalidOptionsError("strength_weight 与 recency_weight 不能同时为 0")
        idle_d = check_float(
            self.idle_decay_days, "idle_decay_days", min_value=0.0, strict_min=True, error_cls=InvalidOptionsError
        )
        rec_d = check_float(
            self.recency_decay_days, "recency_decay_days", min_value=0.0, strict_min=True, error_cls=InvalidOptionsError
        )

        object.__setattr__(self, "rel_tie_tolerance", tol)
        object.__setattr__(self, "strength_weight", strength_val)
        object.__setattr__(self, "recency_weight", recency_val)
        object.__setattr__(self, "idle_decay_days", idle_d)
        object.__setattr__(self, "recency_decay_days", rec_d)


@dataclass(frozen=True)
class RankedMemory:
    """重排后的单条排序结果（透出原始检索分、活跃度分与与名次严格单调一致的重算排序分 final_score）。"""

    memory_id: str
    rank: int
    retrieval_score: float
    activity_score: float
    final_score: float

    def __post_init__(self) -> None:
        check_nonblank_str(self.memory_id, "memory_id")
        check_int(self.rank, "rank", min_value=1)
        object.__setattr__(self, "retrieval_score", check_float(self.retrieval_score, "retrieval_score", min_value=0.0))
        object.__setattr__(self, "activity_score", check_float(self.activity_score, "activity_score", min_value=0.0))
        object.__setattr__(self, "final_score", check_float(self.final_score, "final_score", min_value=0.0))
