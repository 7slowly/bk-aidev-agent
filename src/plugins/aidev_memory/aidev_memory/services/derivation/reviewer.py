"""源记忆更新/失效后的两阶段派生记忆复核与重写（含数量与跨域双阈值守卫）。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from functools import partial
from typing import Any

from .prompts import DREAM_REVIEW_PROMPTS, DREAM_REVIEW_REWRITE_PROMPTS
from ...enums import DeriveMode, MemoryLayer, MemoryType, PromptName, ReviewAction
from ...exceptions import InvalidInputError, PromptValidationError
from ...packages.fallbacks import record_output_fallback
from ...packages.prompting import (
    build_short_handles,
    invoke_prompt,
    require_choice,
    require_ids,
    require_object,
    require_soft_string,
    validate_draft_body,
    validate_evidence,
)
from ...packages.vectors import has_any_cross_pair, unit_vectors
from ...protocols.config import AlgorithmConfig
from ...protocols.derivation import ReviewPlan
from ...protocols.llm import LLMInvoker, RuntimeHooks
from ...protocols.memory import MemoryDraft, MemoryInput


def _validate_review_decision(
    value: object,
    *,
    sources: Sequence[Mapping[str, Any]],
    config: AlgorithmConfig,
) -> dict[str, Any]:
    obj = require_object(value, ("action", "from_refs", "reason"))
    action = require_choice(obj["action"], ("RETAIN", "UPDATE", "INVALIDATE"))
    reason = require_soft_string(obj["reason"], config.reason_max_chars, config)
    refs = require_ids(obj["from_refs"], allow_empty=True)
    if action == "INVALIDATE":
        if refs:
            raise PromptValidationError("INVALIDATE 复核结论的 from_refs 必须为空数组")
    else:
        validate_evidence(refs, sources, 1)
    return {"action": action, "from_refs": refs, "reason": reason}


def _validate_review_rewrite(
    value: object,
    *,
    target_type: str,
    config: AlgorithmConfig,
) -> dict[str, dict[str, str]]:
    obj = require_object(value, ("replacement",))
    replacement = obj["replacement"]
    if type(replacement) is dict and "type" not in replacement and "content" in replacement:
        record_output_fallback("fill_review_rewrite_type")
        replacement = {**replacement, "type": target_type}
    normalized = validate_draft_body(replacement, (target_type,), config)
    return {"replacement": normalized}


def review_derived_record(
    derived: MemoryInput,
    eligible_sources: Sequence[MemoryInput],
    llm: LLMInvoker,
    config: AlgorithmConfig,
    *,
    behavior_vectors: Mapping[str, Sequence[float]] | None = None,
    content_vectors: Mapping[str, Sequence[float]] | None = None,
    hooks: RuntimeHooks | None = None,
) -> ReviewPlan:
    """对单条活跃派生记忆执行两阶段复核判定与重写，输出 ReviewPlan。"""
    if not isinstance(derived, MemoryInput):
        raise InvalidInputError("derived 必须为 MemoryInput")
    if derived.layer is not None and derived.layer != MemoryLayer.DERIVED:
        raise InvalidInputError("review_derived 仅支持复核 derived 层记忆")
    if derived.memory_type not in (MemoryType.USER_PROFILE, MemoryType.EXPERIENCE):
        raise InvalidInputError("待复核派生记忆必须指定 user_profile 或 experience 类型")
    if not (derived.content and derived.content.strip()):
        raise InvalidInputError("待复核派生记忆必须包含非空 content")
    if isinstance(eligible_sources, (str, bytes)) or not isinstance(eligible_sources, Iterable):
        raise InvalidInputError("eligible_sources 必须为 MemoryInput 序列")

    dmode = derived.derive_mode or DeriveMode.IN_DOMAIN
    if dmode == DeriveMode.CROSS_DOMAIN and derived.memory_type != MemoryType.EXPERIENCE:
        raise InvalidInputError("cross_domain 派生复核仅支持 experience 类型")

    eligible_map: dict[str, MemoryInput] = {}
    for src in eligible_sources:
        if not isinstance(src, MemoryInput):
            raise InvalidInputError("eligible_sources 元素必须为 MemoryInput")
        if src.layer is not None and src.layer != MemoryLayer.SOURCE:
            raise InvalidInputError("eligible_sources 中的有效支撑源必须为 source 层记忆")
        if src.memory_type is None or not (src.content and src.content.strip()):
            raise InvalidInputError("eligible_sources 元素必须包含 memory_type 与非空 content")
        if src.memory_id not in eligible_map:
            eligible_map[src.memory_id] = src

    minimum = 1 if len(derived.from_refs) == 1 else config.dream_min_sources
    if len(eligible_map) < minimum:
        return ReviewPlan(
            action=ReviewAction.INVALIDATE,
            reason=config.text("不同支撑源数量不足", "Too few distinct supporting sources remain."),
        )

    b_vecs: dict[str, list[float]] = {}
    c_vecs: dict[str, list[float]] = {}
    if dmode == DeriveMode.CROSS_DOMAIN:
        if behavior_vectors is None or content_vectors is None:
            raise InvalidInputError("cross_domain 派生复核必须同时传入 behavior_vectors 与 content_vectors")
        exp_ids = sorted(mid for mid, row in eligible_map.items() if row.memory_type == MemoryType.EXPERIENCE)
        b_vecs = unit_vectors(behavior_vectors, exp_ids)
        c_vecs = unit_vectors(content_vectors, exp_ids)
        if not has_any_cross_pair(
            exp_ids,
            b_vecs,
            c_vecs,
            min_behavior_sim=config.dream_cross_behavior_min_sim,
            max_content_sim=config.dream_cross_content_max_sim,
        ):
            return ReviewPlan(
                action=ReviewAction.INVALIDATE,
                reason=config.text(
                    "支撑源不再满足跨域双相似度阈值",
                    "No supporting pair meets both cross-domain similarity thresholds.",
                ),
            )

    eligible_ids = sorted(eligible_map)
    source_to_short, short_to_source = build_short_handles(eligible_ids, "m")
    # 过滤已失效不在 eligible_map 中的历史源 ID，防止幽灵短句柄诱导模型误引
    previous_derived: dict[str, Any] = {
        **derived.prompt_fields("d1"),
        "from_refs": [source_to_short[mid] for mid in derived.from_refs if mid in source_to_short],
    }
    sources_prompt_map = {mid: eligible_map[mid].prompt_fields(source_to_short[mid]) for mid in eligible_ids}
    payload = {
        "derive_mode": dmode.value,
        "derived": previous_derived,
        "eligible_sources": list(sources_prompt_map.values()),
    }
    decision = invoke_prompt(
        llm,
        PromptName.DREAM_REVIEW,
        DREAM_REVIEW_PROMPTS,
        payload,
        config,
        validator=partial(
            _validate_review_decision,
            sources=payload["eligible_sources"],
            config=config,
        ),
        hooks=hooks,
    )

    action_str = str(decision["action"])
    refs = [short_to_source[str(handle)] for handle in decision["from_refs"]]
    reason = str(decision["reason"])

    if action_str in ("RETAIN", "UPDATE") and len(set(refs)) < minimum:
        return ReviewPlan(
            action=ReviewAction.INVALIDATE,
            reason=config.text("有效支撑源数量不足", "Too few supporting sources remain."),
        )
    if (
        action_str in ("RETAIN", "UPDATE")
        and dmode == DeriveMode.CROSS_DOMAIN
        and not has_any_cross_pair(
            refs,
            b_vecs,
            c_vecs,
            min_behavior_sim=config.dream_cross_behavior_min_sim,
            max_content_sim=config.dream_cross_content_max_sim,
        )
    ):
        return ReviewPlan(
            action=ReviewAction.INVALIDATE,
            reason=config.text(
                "支撑源不再满足跨域双相似度阈值",
                "No supporting pair meets both cross-domain similarity thresholds.",
            ),
        )

    if action_str == "INVALIDATE":
        return ReviewPlan(action=ReviewAction.INVALIDATE, reason=reason)

    if action_str == "RETAIN":
        return ReviewPlan(
            action=ReviewAction.RETAIN,
            selected_from_refs=tuple(refs),
            reason=reason,
        )

    rewrite = invoke_prompt(
        llm,
        PromptName.DREAM_REVIEW_REWRITE,
        DREAM_REVIEW_REWRITE_PROMPTS,
        {
            "derived": previous_derived,
            "reason": reason,
            "selected_sources": [sources_prompt_map[mid] for mid in refs],
        },
        config,
        content_types=(derived.memory_type.value,),
        validator=partial(
            _validate_review_rewrite,
            target_type=derived.memory_type.value,
            config=config,
        ),
        hooks=hooks,
    )
    replacement = rewrite["replacement"]
    rep_content = replacement["content"]
    rep_cond = replacement.get("conditions")

    check_draft = MemoryDraft(
        layer=MemoryLayer.DERIVED,
        memory_type=derived.memory_type,
        content=rep_content,
        conditions=rep_cond,
        derive_mode=dmode,
        from_refs=tuple(refs),
    )
    check_draft.check_limits(config)

    return ReviewPlan(
        action=ReviewAction.UPDATE,
        selected_from_refs=tuple(refs),
        replacement_content=rep_content,
        replacement_conditions=rep_cond,
        reason=reason,
    )
