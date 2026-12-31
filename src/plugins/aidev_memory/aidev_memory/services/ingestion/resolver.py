"""候选记忆召回过滤、长度占比渲染与 memory_resolve 决策校验。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from functools import partial

from .prompts import MEMORY_RESOLVE_PROMPTS
from ...enums import MemoryLayer, MemoryType, PromptName, ResolveAction, UpdateMode
from ...exceptions import InvalidInputError, PromptValidationError
from ...packages.fallbacks import record_output_fallback
from ...packages.prompting import build_short_handles, invoke_prompt, require_choice, require_object, require_string
from ...packages.text_utils import normalize_whitespace
from ...packages.vectors import dot, normalize, unit_vectors
from ...protocols.config import AlgorithmConfig
from ...protocols.llm import EmbedInvoker, LLMInvoker, RuntimeHooks
from ...protocols.memory import MemoryDraft, MemoryInput

_IGNORABLE_RESOLVE_EXTRA_KEYS = frozenset(
    {
        "content",
        "thought",
        "thoughts",
        "thinking",
        "reason",
        "reasoning",
        "explanation",
        "details",
        "conditions",
    }
)


def _body_tuple(content: str | None, conditions: str | None, details: str | None) -> tuple[str, str, str]:
    return (
        normalize_whitespace(content or ""),
        normalize_whitespace(conditions or ""),
        normalize_whitespace(details or ""),
    )


def format_length_usage(record: MemoryInput, fallback_type: MemoryType, config: AlgorithmConfig) -> str:
    """按记忆类型的各字段字符上限计算当前长度占比字符串，供 memory_resolve 判断合并或拆分新增。"""
    mtype = record.memory_type or fallback_type
    content_limit = max(1, config.max_chars_by_type[mtype.value])
    content_pct = round(len(record.content or "") * 100 / content_limit)
    is_en = config.prompt_language.value == "en"
    if mtype == MemoryType.FACT:
        details_limit = max(1, config.fact_details_max_chars)
        details_pct = round(len(record.details or "") * 100 / details_limit)
        return (
            f"content {content_pct}%, details {details_pct}%" if is_en else f"正文 {content_pct}%、明细 {details_pct}%"
        )
    if mtype == MemoryType.EXPERIENCE:
        cond_limit = max(1, config.experience_conditions_max_chars)
        cond_pct = round(len(record.conditions or "") * 100 / cond_limit)
        return (
            f"content {content_pct}%, conditions {cond_pct}%" if is_en else f"正文 {content_pct}%、适用条件 {cond_pct}%"
        )
    return f"content {content_pct}%" if is_en else f"正文 {content_pct}%"


def filter_recalled_matches(
    candidate: MemoryDraft,
    recalled_matches: Sequence[MemoryInput],
    config: AlgorithmConfig,
    *,
    candidate_vector: Sequence[float] | None = None,
    match_vectors: Mapping[str, Sequence[float]] | None = None,
    embed: EmbedInvoker | None = None,
) -> tuple[list[MemoryInput], str | None]:
    """清洗同层同类型召回项并按 resolve_min_sim 过滤无关项；命中归一化完全一致时返回快路径 SKIP 目标 ID。"""
    if isinstance(recalled_matches, (str, bytes)) or not isinstance(recalled_matches, Iterable):
        raise InvalidInputError("recalled_matches 必须为 MemoryInput 序列")

    valid_records: list[MemoryInput] = []
    seen_ids: set[str] = set()
    for item in recalled_matches:
        if not isinstance(item, MemoryInput):
            raise InvalidInputError("recalled_matches 元素必须为 MemoryInput")
        if item.memory_id in seen_ids:
            continue
        seen_ids.add(item.memory_id)
        if item.layer is not None and item.layer != candidate.layer:
            continue
        if item.memory_type is not None and item.memory_type != candidate.memory_type:
            continue
        if not (item.content and item.content.strip()):
            raise InvalidInputError(f"召回记忆 {item.memory_id!r} 缺少非空 content")
        valid_records.append(item)
        if len(valid_records) >= config.resolve_top_k:
            break

    if not valid_records:
        return [], None

    expected = _body_tuple(candidate.content, candidate.conditions, candidate.details)
    cand_unit: list[float] | None = None
    if candidate_vector is not None:
        cand_unit = normalize(candidate_vector)
    elif embed is not None and match_vectors:
        if not callable(embed):
            raise InvalidInputError("embed 必须为可调用对象或 None")
        embedded = embed([candidate.embed_text])
        if embedded:
            cand_unit = normalize(embedded[0])

    hit_units = unit_vectors(match_vectors, [rec.memory_id for rec in valid_records])
    selected: list[MemoryInput] = []
    for rec in valid_records:
        rec_tuple = _body_tuple(rec.content, rec.conditions, rec.details)
        if rec_tuple == expected:
            selected.append(rec)
            continue
        rec_unit = hit_units.get(rec.memory_id)
        if cand_unit is not None and rec_unit is not None and dot(cand_unit, rec_unit) < config.resolve_min_sim:
            continue
        selected.append(rec)

    for rec in selected:
        if _body_tuple(rec.content, rec.conditions, rec.details) == expected:
            return selected, rec.memory_id

    return selected, None


def _validate_resolve_decision(
    value: object,
    *,
    match_ids: set[str],
    layer: MemoryLayer,
) -> dict[str, str | None]:
    if type(value) is not dict:
        raise PromptValidationError("要求 JSON 对象")
    required_keys = ("action", "target", "update_mode")
    extra_keys = [key for key in value if key not in required_keys]
    if extra_keys and all(
        isinstance(key, str) and key.strip().lower() in _IGNORABLE_RESOLVE_EXTRA_KEYS for key in extra_keys
    ):
        record_output_fallback("ignore_resolve_extra_keys")
        value = {key: val for key, val in value.items() if key in required_keys}

    require_object(value, required_keys)
    action = require_choice(value["action"], ("ADD", "UPDATE", "SKIP"))
    target = value["target"]
    if target is None:
        if action == "UPDATE":
            raise PromptValidationError("UPDATE 必须指定已召回的目标 target")
    elif action == "ADD" or require_string(target) not in match_ids:
        raise PromptValidationError("target 取值无效或不在本次召回列表中")

    raw_mode = value["update_mode"]
    if action == "UPDATE" and layer == MemoryLayer.SOURCE:
        update_mode: str | None = require_choice(raw_mode, ("append", "modify"))
    else:
        if raw_mode is None:
            update_mode = None
        elif raw_mode in ("append", "modify"):
            record_output_fallback("normalize_non_source_update_mode")
            update_mode = None
        else:
            raise PromptValidationError("非 source UPDATE 场景下 update_mode 必须为 null")
    return {"action": action, "target": target, "update_mode": update_mode}


def decide_resolution(
    candidate: MemoryDraft,
    matches: Sequence[MemoryInput],
    llm: LLMInvoker,
    config: AlgorithmConfig,
    *,
    hooks: RuntimeHooks | None = None,
) -> tuple[ResolveAction, str | None, UpdateMode | None]:
    """注入 length_usage 并调用 memory_resolve 模型决策 ADD / UPDATE / SKIP 及 update_mode。"""
    real_to_short, short_to_real = build_short_handles([item.memory_id for item in matches], "m")

    cand_dict: dict[str, object] = {
        "type": candidate.memory_type.value,
        "content": candidate.content,
    }
    if candidate.conditions:
        cand_dict["conditions"] = candidate.conditions
    if candidate.details:
        cand_dict["details"] = candidate.details

    rendered_matches: list[dict[str, object]] = []
    for item in matches:
        mtype = item.memory_type or candidate.memory_type
        row: dict[str, object] = {
            "type": mtype.value,
            "length_usage": format_length_usage(item, candidate.memory_type, config),
            "content": item.content,
            "memory_id": real_to_short[item.memory_id],
        }
        if item.conditions:
            row["conditions"] = item.conditions
        if item.details:
            row["details"] = item.details
        rendered_matches.append(row)

    payload = {
        "layer": candidate.layer.value,
        "candidate": cand_dict,
        "matches": rendered_matches,
    }
    decision = invoke_prompt(
        llm,
        PromptName.MEMORY_RESOLVE,
        MEMORY_RESOLVE_PROMPTS,
        payload,
        config,
        validator=partial(
            _validate_resolve_decision,
            match_ids=set(short_to_real),
            layer=candidate.layer,
        ),
        hooks=hooks,
    )
    action = ResolveAction(str(decision["action"]))
    resolved_target = short_to_real[str(decision["target"])] if decision["target"] is not None else None
    umode = UpdateMode(str(decision["update_mode"])) if decision["update_mode"] is not None else None
    return action, resolved_target, umode
