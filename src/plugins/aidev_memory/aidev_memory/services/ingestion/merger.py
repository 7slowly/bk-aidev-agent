"""记忆消解内部合并子流程：封装源记忆合并与派生记忆支撑源精简重选（含跨域双阈值守卫）。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from functools import partial
from typing import Any

from .prompts import DERIVE_MEMORY_MERGE_PROMPTS, SOURCE_MEMORY_MERGE_PROMPTS
from ...enums import DeriveMode, MemoryLayer, MemoryType, PromptName, UpdateMode
from ...exceptions import InvalidInputError, PromptValidationError
from ...packages.prompting import (
    build_short_handles,
    invoke_prompt,
    require_ids,
    require_object,
    validate_draft_body,
    validate_evidence,
)
from ...packages.source_merge import MergeableItem, format_created_at, merge_source_records, sort_merge_items
from ...packages.vectors import has_any_cross_pair, unit_vectors
from ...protocols._validation import check_enum, check_int, check_utc_datetime
from ...protocols.config import AlgorithmConfig
from ...protocols.ingestion import DerivedSourceBundle
from ...protocols.llm import LLMInvoker, RuntimeHooks
from ...protocols.memory import MemoryDraft, MemoryInput, MergedSourceDraft


def merge_source_items(
    items: Sequence[tuple[str, MergeableItem]],
    llm: LLMInvoker,
    config: AlgorithmConfig,
    *,
    target_type: MemoryType | str | None = None,
    allowed_types: Sequence[MemoryType | str] | None = None,
    update_mode: UpdateMode | str | None = None,
    now: datetime | None = None,
    hooks: RuntimeHooks | None = None,
) -> list[MergedSourceDraft]:
    """执行源记忆合并（委托公共 source_merge 组件并注入 ingestion 提示词）。"""
    return merge_source_records(
        items,
        llm,
        SOURCE_MEMORY_MERGE_PROMPTS,
        config,
        target_type=target_type,
        allowed_types=allowed_types,
        update_mode=update_mode,
        now=now,
        hooks=hooks,
    )


def _validate_derive_draft(
    value: object,
    *,
    target_type: str,
    sources: Sequence[dict[str, Any]],
    minimum: int,
    config: AlgorithmConfig,
) -> dict[str, Any]:
    obj = require_object(value, ("merged_memory",))
    draft = obj["merged_memory"]
    if type(draft) is not dict:
        raise PromptValidationError("merged_memory 必须是 JSON 对象")
    require_object(draft, ("type", "content", "from_refs"), ("conditions",))
    normalized: dict[str, Any] = dict(
        validate_draft_body(
            {key: item for key, item in draft.items() if key != "from_refs"},
            (target_type,),
            config,
        )
    )
    refs = require_ids(draft["from_refs"], deduplicate=True)
    validate_evidence(refs, sources, minimum)
    normalized["from_refs"] = refs
    return {"merged_memory": normalized}


def merge_derived_items(
    target_type: MemoryType | str,
    derive_mode: DeriveMode | str,
    items: Sequence[tuple[str, MergeableItem]],
    bundle: DerivedSourceBundle,
    llm: LLMInvoker,
    config: AlgorithmConfig,
    *,
    default_min_sources: int | None = None,
    fallback_refs: Sequence[str] = (),
    now: datetime | None = None,
    hooks: RuntimeHooks | None = None,
) -> MemoryDraft:
    """合并同类型派生记忆并从候选活跃支撑源池中重新遴选最小充分的 from_refs，直接返回 MemoryDraft。"""
    ttype = check_enum(target_type, MemoryType, "target_type")
    dmode = check_enum(derive_mode, DeriveMode, "derive_mode")
    assert ttype is not None and dmode is not None
    if ttype not in (MemoryType.USER_PROFILE, MemoryType.EXPERIENCE):
        raise InvalidInputError("派生记忆合并仅支持 user_profile 或 experience")
    if dmode == DeriveMode.CROSS_DOMAIN and ttype != MemoryType.EXPERIENCE:
        raise InvalidInputError("cross_domain 派生记忆合并仅支持 experience")
    if not isinstance(bundle, DerivedSourceBundle):
        raise InvalidInputError("bundle 必须为 DerivedSourceBundle")
    checked_now = check_utc_datetime(now, "now", allow_none=True)

    if len(items) < 2:
        raise InvalidInputError("派生记忆合并至少需要 2 条记忆")
    for _, mem in items:
        if not isinstance(mem, (MemoryInput, MemoryDraft)):
            raise InvalidInputError("待合并派生项必须为 MemoryInput 或 MemoryDraft")
        if mem.layer != MemoryLayer.DERIVED or mem.memory_type != ttype or not (mem.content and mem.content.strip()):
            raise InvalidInputError("待合并项必须均为具有相同 target_type 的非空 derived 层记忆")

    dedup_sources: list[MemoryInput] = []
    seen_src_ids: set[str] = set()
    for src in bundle.sources:
        if src.layer is not None and src.layer != MemoryLayer.SOURCE:
            raise InvalidInputError("派生支撑源必须为 source 层记忆")
        if src.memory_type is None or not (src.content and src.content.strip()):
            raise InvalidInputError("派生支撑源必须包含 memory_type 与非空 content")
        if src.memory_id not in seen_src_ids:
            seen_src_ids.add(src.memory_id)
            dedup_sources.append(src)

    raw_min = (
        bundle.min_sources
        if bundle.min_sources is not None
        else (default_min_sources if default_min_sources is not None else config.dream_min_sources)
    )
    minimum = check_int(raw_min, "min_sources", min_value=1)
    if len(dedup_sources) < minimum:
        raise InvalidInputError(f"活跃支撑源数量不足（需要至少 {minimum} 条，当前 {len(dedup_sources)} 条）")

    if dmode == DeriveMode.CROSS_DOMAIN and (bundle.behavior_vectors is None or bundle.content_vectors is None):
        raise InvalidInputError("cross_domain 派生合并必须提供 behavior_vectors 与 content_vectors")

    ordered_items = sort_merge_items(items, now=checked_now)
    derived_to_short, _ = build_short_handles(
        [memory_id for memory_id, _, _ in ordered_items if memory_id != "candidate"],
        "d",
    )
    source_to_short, short_to_source = build_short_handles([src.memory_id for src in dedup_sources], "m")

    rendered_items: list[dict[str, Any]] = []
    for memory_id, memory, created_at in ordered_items:
        assert memory.content is not None
        row: dict[str, Any] = {
            "layer": "derived",
            "type": ttype.value,
            "created_at": format_created_at(created_at),
            "content": memory.content,
            "memory_id": "candidate" if memory_id == "candidate" else derived_to_short[memory_id],
        }
        if memory.conditions:
            row["conditions"] = memory.conditions
        rendered_items.append(row)

    rendered_sources = [src.prompt_fields(source_to_short[src.memory_id]) for src in dedup_sources]
    payload = {
        "target_type": ttype.value,
        "derive_mode": dmode.value,
        "items": rendered_items,
        "sources": rendered_sources,
    }
    result = invoke_prompt(
        llm,
        PromptName.DERIVE_MEMORY_MERGE,
        DERIVE_MEMORY_MERGE_PROMPTS,
        payload,
        config,
        content_types=(ttype.value,),
        validator=partial(
            _validate_derive_draft,
            target_type=ttype.value,
            sources=rendered_sources,
            minimum=minimum,
            config=config,
        ),
        hooks=hooks,
    )

    draft = result["merged_memory"]
    selected_refs = [short_to_source[str(handle)] for handle in draft["from_refs"]]

    if dmode == DeriveMode.CROSS_DOMAIN:
        exp_ids = [src.memory_id for src in dedup_sources if src.memory_type == MemoryType.EXPERIENCE]
        b_vecs = unit_vectors(bundle.behavior_vectors, exp_ids)
        c_vecs = unit_vectors(bundle.content_vectors, exp_ids)
        if not has_any_cross_pair(
            selected_refs,
            b_vecs,
            c_vecs,
            min_behavior_sim=config.dream_cross_behavior_min_sim,
            max_content_sim=config.dream_cross_content_max_sim,
        ):
            valid_fallback = [mid for mid in dict.fromkeys(fallback_refs) if mid in seen_src_ids]
            if len(valid_fallback) >= minimum and has_any_cross_pair(
                valid_fallback,
                b_vecs,
                c_vecs,
                min_behavior_sim=config.dream_cross_behavior_min_sim,
                max_content_sim=config.dream_cross_content_max_sim,
            ):
                selected_refs = valid_fallback

    content_str = str(draft["content"])
    cond_str = str(draft["conditions"]) if "conditions" in draft and draft["conditions"] is not None else None
    final_draft = MemoryDraft(
        layer=MemoryLayer.DERIVED,
        memory_type=ttype,
        content=content_str,
        conditions=cond_str,
        derive_mode=dmode,
        from_refs=tuple(selected_refs),
    )
    final_draft.check_limits(config)
    return final_draft
