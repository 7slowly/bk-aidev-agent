"""算法阈值、长度预算与调用运行配置契约。"""

from __future__ import annotations

import math
from dataclasses import dataclass, fields
from typing import Any

from ._validation import check_bool, check_enum, check_float, check_int
from ..enums import PromptLanguage
from ..exceptions import InvalidOptionsError

PROFILE_DOMAIN_NAMES: dict[str, str] = {
    "zh": "用户画像",
    "en": "User Profile",
}

_EN_CHAR_LIMIT_DEFAULTS: dict[str, int] = {
    "profile_content_max_chars": 600,
    "fact_content_max_chars": 2400,
    "experience_content_max_chars": 3600,
    "fact_details_max_chars": 6000,
    "experience_conditions_max_chars": 800,
    "behavior_pattern_max_chars": 600,
    "catalog_name_max_chars": 60,
    "catalog_summary_max_chars": 240,
    "reason_max_chars": 600,
}

_MIN_CATALOG_NAME_CHARS = max(len(name) for name in PROFILE_DOMAIN_NAMES.values())
_RUNTIME_ONLY_FIELDS = frozenset({"max_retries", "retry_backoff_seconds", "max_concurrency"})


@dataclass(frozen=True)
class AlgorithmConfig:
    """单次算法执行的不可变配置，构造时严格校验数值边界与跨字段约束。"""

    # 运行与重试参数（不影响算法产物语义指纹）
    max_retries: int = 2
    retry_backoff_seconds: float = 0.0
    max_concurrency: int = 1

    # 一、Prompt 语言与各字段字符/字节上限
    prompt_language: PromptLanguage = PromptLanguage.ZH
    profile_content_max_chars: int = 300
    fact_content_max_chars: int = 1200
    experience_content_max_chars: int = 2000
    fact_details_max_chars: int = 4000
    experience_conditions_max_chars: int = 400
    catalog_name_max_chars: int = 24
    catalog_summary_max_chars: int = 120
    reason_max_chars: int = 300
    behavior_pattern_max_chars: int = 300
    char_limit_soft_multiplier: float = 1.5
    catalog_prompt_max_bytes: int = 18000

    # 二、会话压缩预处理与封批窗口
    batch_turn_threshold: int = 10
    extract_max_chars: int = 14000
    batch_idle_seconds: int = 600
    history_turn_window: int = 5
    assistant_head_chars: int = 3000
    assistant_tail_chars: int = 3000
    tool_args_max_chars: int = 600
    tool_result_max_bytes: int = 2048
    tool_result_head_bytes: int = 1024
    tool_result_tail_bytes: int = 512

    # 三、写入消解与 RRF 基础常数
    resolve_top_k: int = 10
    resolve_min_sim: float = 0.50
    rrf_k: int = 60

    # 四、行为模式提取与 Dream 同域/跨域派生参数
    dream_recall_top_k: int = 50
    dream_cross_ann_top_k: int = 50
    dream_in_domain_sim_threshold: float = 0.55
    dream_in_domain_refine_sim_threshold: float = 0.65
    dream_in_domain_refine_min_size: int = 12
    dream_in_domain_dedup_sim_threshold: float = 0.92
    dream_in_domain_min_samples: int = 2
    dream_cross_behavior_min_sim: float = 0.70
    dream_cross_content_max_sim: float = 0.60
    dream_in_domain_max_group_size: int = 20
    dream_cross_domain_max_group_size: int = 20
    dream_min_sources: int = 2

    # 五、目录维护与超大主题治理预算
    catalog_plan_batch_size: int = 8
    catalog_plan_cluster_sim_threshold: float = 0.50
    catalog_plan_max_prompt_bytes: int = 18000
    catalog_plan_candidate_topics: int = 30
    catalog_topic_govern_enabled: bool = True
    catalog_topic_compact_threshold: int = 40
    catalog_topic_merge_sim: float = 0.80
    catalog_topic_merge_batch_size: int = 12
    catalog_domain_max_topics: int = 15

    # 六、活跃度衰减、检索重排与常驻目录渲染预算
    rel_tie_tolerance: float = 0.05
    strength_tie_weight: float = 0.70
    recency_tie_weight: float = 0.30
    idle_decay_days: float = 180.0
    recency_decay_days: float = 365.0
    catalog_max_bytes: int = 8000

    def __post_init__(self) -> None:
        check_int(self.max_retries, "max_retries", min_value=0, error_cls=InvalidOptionsError)
        object.__setattr__(
            self,
            "retry_backoff_seconds",
            check_float(
                self.retry_backoff_seconds, "retry_backoff_seconds", min_value=0.0, error_cls=InvalidOptionsError
            ),
        )
        check_int(self.max_concurrency, "max_concurrency", min_value=1, error_cls=InvalidOptionsError)

        lang = check_enum(self.prompt_language, PromptLanguage, "prompt_language", error_cls=InvalidOptionsError)
        assert lang is not None
        object.__setattr__(self, "prompt_language", lang)

        for field_name in (
            "profile_content_max_chars",
            "fact_content_max_chars",
            "experience_content_max_chars",
            "fact_details_max_chars",
            "experience_conditions_max_chars",
            "catalog_summary_max_chars",
            "reason_max_chars",
            "behavior_pattern_max_chars",
            "catalog_prompt_max_bytes",
            "batch_turn_threshold",
            "extract_max_chars",
            "batch_idle_seconds",
            "tool_args_max_chars",
            "tool_result_max_bytes",
            "resolve_top_k",
            "rrf_k",
            "dream_recall_top_k",
            "dream_cross_ann_top_k",
            "dream_in_domain_refine_min_size",
            "dream_in_domain_min_samples",
            "dream_in_domain_max_group_size",
            "dream_cross_domain_max_group_size",
            "catalog_plan_batch_size",
            "catalog_plan_max_prompt_bytes",
            "catalog_plan_candidate_topics",
            "catalog_topic_compact_threshold",
            "catalog_domain_max_topics",
        ):
            check_int(getattr(self, field_name), field_name, min_value=1, error_cls=InvalidOptionsError)

        check_int(
            self.catalog_name_max_chars,
            "catalog_name_max_chars",
            min_value=_MIN_CATALOG_NAME_CHARS,
            error_cls=InvalidOptionsError,
        )
        for field_name in (
            "history_turn_window",
            "assistant_head_chars",
            "assistant_tail_chars",
            "tool_result_head_bytes",
            "tool_result_tail_bytes",
            "catalog_max_bytes",
        ):
            check_int(getattr(self, field_name), field_name, min_value=0, error_cls=InvalidOptionsError)

        check_int(self.dream_min_sources, "dream_min_sources", min_value=2, error_cls=InvalidOptionsError)
        check_int(
            self.catalog_topic_merge_batch_size,
            "catalog_topic_merge_batch_size",
            min_value=2,
            error_cls=InvalidOptionsError,
        )
        check_bool(self.catalog_topic_govern_enabled, "catalog_topic_govern_enabled", error_cls=InvalidOptionsError)

        object.__setattr__(
            self,
            "char_limit_soft_multiplier",
            check_float(
                self.char_limit_soft_multiplier,
                "char_limit_soft_multiplier",
                min_value=1.0,
                error_cls=InvalidOptionsError,
            ),
        )
        for cosine_field in (
            "resolve_min_sim",
            "dream_in_domain_sim_threshold",
            "dream_in_domain_refine_sim_threshold",
            "dream_in_domain_dedup_sim_threshold",
            "dream_cross_behavior_min_sim",
            "dream_cross_content_max_sim",
            "catalog_plan_cluster_sim_threshold",
            "catalog_topic_merge_sim",
        ):
            object.__setattr__(
                self,
                cosine_field,
                check_float(
                    getattr(self, cosine_field),
                    cosine_field,
                    min_value=-1.0,
                    max_value=1.0,
                    error_cls=InvalidOptionsError,
                ),
            )

        object.__setattr__(
            self,
            "rel_tie_tolerance",
            check_float(
                self.rel_tie_tolerance, "rel_tie_tolerance", min_value=0.0, max_value=1.0, error_cls=InvalidOptionsError
            ),
        )
        strength_val = check_float(
            self.strength_tie_weight, "strength_tie_weight", min_value=0.0, error_cls=InvalidOptionsError
        )
        recency_val = check_float(
            self.recency_tie_weight, "recency_tie_weight", min_value=0.0, error_cls=InvalidOptionsError
        )
        if strength_val + recency_val <= 0.0:
            raise InvalidOptionsError("strength_tie_weight 与 recency_tie_weight 不能同时为 0")
        object.__setattr__(self, "strength_tie_weight", strength_val)
        object.__setattr__(self, "recency_tie_weight", recency_val)

        object.__setattr__(
            self,
            "idle_decay_days",
            check_float(
                self.idle_decay_days, "idle_decay_days", min_value=0.0, strict_min=True, error_cls=InvalidOptionsError
            ),
        )
        object.__setattr__(
            self,
            "recency_decay_days",
            check_float(
                self.recency_decay_days,
                "recency_decay_days",
                min_value=0.0,
                strict_min=True,
                error_cls=InvalidOptionsError,
            ),
        )

        if self.tool_result_head_bytes + self.tool_result_tail_bytes > self.tool_result_max_bytes:
            raise InvalidOptionsError("工具回执首尾字节数超过 tool_result_max_bytes 总预算")
        if self.dream_min_sources > min(self.dream_in_domain_max_group_size, self.dream_cross_domain_max_group_size):
            raise InvalidOptionsError("dream_min_sources 不能超过单组最大容量")
        if self.dream_in_domain_refine_sim_threshold < self.dream_in_domain_sim_threshold:
            raise InvalidOptionsError("同域细分阈值不能低于粗聚阈值")
        if self.dream_in_domain_dedup_sim_threshold <= self.dream_in_domain_refine_sim_threshold:
            raise InvalidOptionsError("同域去重阈值必须严格大于细分阈值")
        if self.dream_in_domain_min_samples > self.dream_in_domain_max_group_size:
            raise InvalidOptionsError("dream_in_domain_min_samples 不能超过同域分组容量")

    @classmethod
    def for_language(cls, language: PromptLanguage | str = PromptLanguage.ZH, **overrides: Any) -> AlgorithmConfig:
        """按语言预设构造配置：英文自动应用约 2 倍字符预算，调用方显式 overrides 优先级最高。"""
        lang = check_enum(language, PromptLanguage, "language", error_cls=InvalidOptionsError)
        assert lang is not None
        params: dict[str, Any] = {"prompt_language": lang}
        if lang == PromptLanguage.EN:
            params.update(_EN_CHAR_LIMIT_DEFAULTS)
        params.update(overrides)
        return cls(**params)

    @property
    def profile_domain_name(self) -> str:
        """当前语言对应的固定用户画像一级领域名称。"""
        return PROFILE_DOMAIN_NAMES[self.prompt_language.value]

    @property
    def tie_break_weights(self) -> dict[str, float]:
        """返回归一化后的活跃度强度与时效权重字典。"""
        total = self.strength_tie_weight + self.recency_tie_weight
        return {
            "strength": self.strength_tie_weight / total,
            "recency": self.recency_tie_weight / total,
        }

    def text(self, zh_text: str, en_text: str) -> str:
        """按当前语言返回算法固定提示文案。"""
        return en_text if self.prompt_language == PromptLanguage.EN else zh_text

    def soft_char_limit(self, limit: int) -> int:
        """计算指定目标字符数的软截断上限（向上取整，至少为 1）。"""
        return max(1, math.ceil(limit * self.char_limit_soft_multiplier))

    @property
    def max_chars_by_type(self) -> dict[str, int]:
        """返回三类记忆的正文目标字符数映射。"""
        return {
            "user_profile": self.profile_content_max_chars,
            "fact": self.fact_content_max_chars,
            "experience": self.experience_content_max_chars,
        }

    def strategy(self, service_name: str) -> dict[str, Any]:
        """生成策略快照，仅包含影响算法产物的非默认参数（排除重试与并发等纯运行参数）。"""
        default_cfg = AlgorithmConfig()
        diff: dict[str, Any] = {}
        for field_info in fields(self):
            if field_info.name in _RUNTIME_ONLY_FIELDS or field_info.name == "prompt_language":
                continue
            val = getattr(self, field_info.name)
            if val != getattr(default_cfg, field_info.name):
                diff[field_info.name] = val
        result: dict[str, Any] = {
            "service": service_name,
            "prompt_language": self.prompt_language.value,
        }
        if diff:
            result["params"] = diff
        return result
