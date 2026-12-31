"""源记忆与多选记忆合并底层组件（供 ingestion、derivation 手动失效合并与 catalog 超限主题压缩共用，零服务横向依赖）。"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from functools import partial

from .prompting import (
    TYPES,
    build_short_handles,
    invoke_prompt,
    is_empty_optional,
    require_ids,
    require_object,
    require_string,
    validate_draft_body,
)
from .text_utils import DETAIL_SEPARATOR, join_details, normalize_whitespace
from ..enums import MemoryType, PromptName, UpdateMode
from ..exceptions import InvalidInputError, PromptValidationError
from ..protocols._validation import check_enum, check_utc_datetime
from ..protocols.config import AlgorithmConfig
from ..protocols.llm import LLMInvoker, RuntimeHooks
from ..protocols.memory import MemoryDraft, MemoryInput, MergedSourceDraft

_APPEND_DETAILS_PREVIEW_BLOCKS = 3
_APPEND_DETAILS_PREVIEW_MAX_CHARS = 300

MergeableItem = MemoryInput | MemoryDraft


def _validate_source_merge(
    value: object,
    *,
    target_type: str | None,
    allowed_types: Sequence[str],
    valid_handles: set[str],
    config: AlgorithmConfig,
) -> list[dict[str, object]]:
    """校验 source_memory_merge 输出 `{"memories": [...]}`：核对目标类型、互斥 from_refs(>=2) 与字段约束。"""
    obj = require_object(value, ("memories",))
    rows = obj["memories"]
    if type(rows) is not list:
        raise PromptValidationError("memories 必须是 JSON 数组")
    if target_type is not None and len(rows) != 1:
        raise PromptValidationError("定向合并必须且只能返回 1 条记忆")

    permitted_types = (target_type,) if target_type is not None else tuple(allowed_types)
    used_handles: set[str] = set()
    normalized_rows: list[dict[str, object]] = []
    for draft in rows:
        if type(draft) is not dict:
            raise PromptValidationError("合并子项必须是 JSON 对象")
        require_object(draft, ("type", "content", "from_refs"), ("details", "conditions"))
        refs = require_ids(draft["from_refs"], deduplicate=True)
        if len(refs) < 2 or not set(refs) <= valid_handles:
            raise PromptValidationError("from_refs 必须包含至少 2 个有效输入短句柄")
        if target_type is not None and set(refs) != valid_handles:
            raise PromptValidationError("定向合并必须引用全部输入条目")
        if used_handles.intersection(refs):
            raise PromptValidationError("同一输入句柄不能同时出现在多条合并结果中")
        used_handles.update(refs)

        details: str | None = None
        if "details" in draft and not is_empty_optional(draft["details"]):
            if draft.get("type") != "fact":
                raise PromptValidationError("仅 fact 类型记忆允许携带 details")
            details = require_string(draft["details"])
        body_dict = validate_draft_body(
            {key: item for key, item in draft.items() if key not in ("details", "from_refs")},
            permitted_types,
            config,
        )
        normalized: dict[str, object] = dict(body_dict)
        if details is not None:
            normalized["details"] = details
        normalized["from_refs"] = refs
        normalized_rows.append(normalized)
    return normalized_rows


def format_created_at(value: datetime) -> str:
    """将时间规范为紧凑 UTC ISO 秒级时间戳，供模型判断新旧先后。"""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def sort_merge_items(
    items: Sequence[tuple[str, MergeableItem]],
    *,
    now: datetime | None = None,
) -> list[tuple[str, MergeableItem, datetime]]:
    """按创建时间从旧到新排序待合并项；无 created_at 的新候选统一记为基准 UTC 时间并排在末尾。"""
    effective_now = now.astimezone(UTC) if now is not None else datetime.now(UTC)
    tagged: list[tuple[int, datetime, int, str, MergeableItem]] = []
    for idx, (memory_id, memory) in enumerate(items):
        raw_created = getattr(memory, "created_at", None)
        if isinstance(raw_created, datetime):
            created_at = raw_created.astimezone(UTC)
            tagged.append((0, created_at, idx, memory_id, memory))
        else:
            tagged.append((1, effective_now, idx, memory_id, memory))
    tagged.sort(key=lambda row: (row[0], row[1], row[2]))
    return [(memory_id, memory, created_at) for _, created_at, _, memory_id, memory in tagged]


def _retention_metrics(
    memory: MergeableItem,
    created_at: datetime,
    reference_now: datetime,
    config: AlgorithmConfig,
) -> tuple[int, float]:
    """计算单条待合并记忆的引用次数与「引用度 + 时间衰减」综合保留分。"""
    raw_citations = getattr(memory, "citation_count", 0)
    citation_count = int(raw_citations) if type(raw_citations) is int and raw_citations > 0 else 0
    raw_last = getattr(memory, "last_cited_at", None)
    last_cited = raw_last.astimezone(UTC) if isinstance(raw_last, datetime) else None
    idle_anchor = last_cited or created_at
    idle_days = max(0.0, (reference_now - idle_anchor).total_seconds() / 86400.0)
    age_days = max(0.0, (reference_now - created_at).total_seconds() / 86400.0)
    strength = math.log1p(citation_count) * math.exp(-idle_days / config.idle_decay_days)
    recency = math.exp(-age_days / config.recency_decay_days)
    score = (
        config.tie_break_weights["strength"] * strength / (1.0 + strength)
        + config.tie_break_weights["recency"] * recency
    )
    return citation_count, round(score, 2)


def format_details_tail_preview(old_details: str, config: AlgorithmConfig) -> str:
    """为 append 增量追加模式构造旧目标 details 的尾部参考预览，避免重复送入全量历史明细。"""
    blocks = [block.strip() for block in old_details.split(DETAIL_SEPARATOR) if block.strip()]
    n_blocks = max(1, len(blocks))
    n_chars = len(old_details)

    chosen: list[str] = []
    total = 0
    for block in reversed(blocks[-_APPEND_DETAILS_PREVIEW_BLOCKS:]):
        sep_len = len(DETAIL_SEPARATOR) if chosen else 0
        if chosen and total + sep_len + len(block) > _APPEND_DETAILS_PREVIEW_MAX_CHARS:
            break
        chosen.append(block)
        total += sep_len + len(block)
    chosen.reverse()

    tail = DETAIL_SEPARATOR.join(chosen) if chosen else old_details
    if len(tail) > _APPEND_DETAILS_PREVIEW_MAX_CHARS:
        tail = "..." + tail[-_APPEND_DETAILS_PREVIEW_MAX_CHARS:].lstrip()

    if config.prompt_language.value == "en":
        header = (
            f"[Existing details: {n_blocks} block(s) / {n_chars} chars preserved verbatim by server; "
            "trailing block(s) shown for format alignment only—do not repeat]"
        )
    else:
        header = f"（已有明细共 {n_blocks} 段 / {n_chars} 字，由服务端完整保留，以下仅展示末尾参考格式，请勿重抄）"
    return f"{header}\n{tail}"


def merge_append_details(
    old_details: str,
    inc_raw: str | None,
    candidate_details: str | None,
    config: AlgorithmConfig,
) -> str | None:
    """在 append 增量追加模式下将模型新增明细段经双护栏校验后拼接至旧明细尾部。"""
    old_blocks = [block for block in old_details.split(DETAIL_SEPARATOR) if block.strip()]

    def _fallback_old_plus_candidate() -> str | None:
        if candidate_details and candidate_details.strip():
            cand_blocks = [block for block in candidate_details.split(DETAIL_SEPARATOR) if block.strip()]
            return join_details([*old_blocks, *cand_blocks], config, deduplicate=True)
        return join_details(old_blocks, config, deduplicate=False)

    if inc_raw is None:
        return _fallback_old_plus_candidate()

    inc = inc_raw.strip()
    if not inc:
        return _fallback_old_plus_candidate()

    # 护栏 1：若模型仍惯性重抄了整段旧明细，按全量重写结果处理，避免内容双拼。
    norm_old = normalize_whitespace(old_details)
    norm_inc = normalize_whitespace(inc)
    old_head = normalize_whitespace(old_details[:80])
    if norm_old and (
        norm_old in norm_inc
        or (len(norm_old) >= 40 and len(norm_inc) >= len(norm_old) * 0.8 and old_head and old_head in norm_inc)
    ):
        return join_details([inc], config, deduplicate=False)

    # 护栏 2：剥离模型误抄到首段开头的末尾参考行，再统一按 "\n---\n" 块级去重拼接与截断。
    inc_blocks = [block.strip() for block in inc.split(DETAIL_SEPARATOR) if block.strip()]
    if old_blocks and inc_blocks:
        last_old_lines = {normalize_whitespace(line) for line in old_blocks[-1].splitlines() if line.strip()}
        first_lines = inc_blocks[0].splitlines()
        trim_idx = 0
        while (
            trim_idx < len(first_lines)
            and first_lines[trim_idx].strip()
            and normalize_whitespace(first_lines[trim_idx]) in last_old_lines
        ):
            trim_idx += 1
        if trim_idx:
            rem = "\n".join(first_lines[trim_idx:]).strip()
            if rem:
                inc_blocks[0] = rem
            else:
                inc_blocks.pop(0)

    if not inc_blocks:
        return _fallback_old_plus_candidate()

    return join_details([*old_blocks, *inc_blocks], config, deduplicate=True)


def merge_source_records(
    items: Sequence[tuple[str, MergeableItem]],
    llm: LLMInvoker,
    templates: Mapping[str, str],
    config: AlgorithmConfig,
    *,
    target_type: MemoryType | str | None = None,
    allowed_types: Sequence[MemoryType | str] | None = None,
    update_mode: UpdateMode | str | None = None,
    now: datetime | None = None,
    hooks: RuntimeHooks | None = None,
) -> list[MergedSourceDraft]:
    """将待合并记忆列表整合成完整无损的 MergedSourceDraft 列表（支持 append_details 免重写增量拼接）。"""
    if len(items) < 2:
        raise InvalidInputError("合并至少需要 2 条记忆")
    raw_ids = [memory_id for memory_id, _ in items]
    if any(type(mid) is not str or not mid.strip() for mid in raw_ids) or len(set(raw_ids)) != len(raw_ids):
        raise InvalidInputError("待合并条目的标识符必须非空且互不重复")

    checked_now = check_utc_datetime(now, "now", allow_none=True)
    ttype = check_enum(target_type, MemoryType, "target_type", allow_none=True)
    umode = check_enum(update_mode, UpdateMode, "update_mode", allow_none=True, blank_to_none=True)

    for _, memory in items:
        if not isinstance(memory, (MemoryInput, MemoryDraft)):
            raise InvalidInputError("待合并条目必须为 MemoryInput 或 MemoryDraft")
        if memory.layer is None or memory.memory_type is None or not (memory.content and memory.content.strip()):
            raise InvalidInputError("待合并记忆必须提供 layer、memory_type 与非空 content")
        if ttype is not None and memory.memory_type != ttype:
            raise InvalidInputError("定向合并要求所有输入记忆均具有相同的 target_type")

    if ttype is not None:
        effective_allowed: tuple[str, ...] = (ttype.value,)
    elif allowed_types is not None:
        parsed_allowed: list[str] = []
        for raw_mt in allowed_types:
            mem_type = check_enum(raw_mt, MemoryType, "allowed_types")
            assert mem_type is not None
            if mem_type.value not in parsed_allowed:
                parsed_allowed.append(mem_type.value)
        if not parsed_allowed:
            raise InvalidInputError("allowed_types 不能为空")
        effective_allowed = tuple(parsed_allowed)
    else:
        effective_allowed = TYPES

    ordered_items = sort_merge_items(items, now=checked_now)
    real_to_short, short_to_real = build_short_handles(
        [memory_id for memory_id, _, _ in ordered_items if memory_id != "candidate"],
        "m",
    )
    handle_to_real = dict(short_to_real)
    if any(memory_id == "candidate" for memory_id, _, _ in ordered_items):
        handle_to_real["candidate"] = "candidate"

    ordered_by_id = {memory_id: memory for memory_id, memory, _ in ordered_items}
    order_index = {memory_id: idx for idx, (memory_id, _, _) in enumerate(ordered_items)}

    reference_now = (
        checked_now
        if checked_now is not None
        else max(datetime.now(UTC), *(created_at for _, _, created_at in ordered_items))
    )

    non_candidates = [(memory_id, memory) for memory_id, memory, _ in ordered_items if memory_id != "candidate"]
    candidates = [memory for memory_id, memory, _ in ordered_items if memory_id == "candidate"]
    append_target_id: str | None = None
    append_target: MergeableItem | None = None
    append_candidate: MergeableItem | None = None
    if (
        umode == UpdateMode.APPEND
        and ttype == MemoryType.FACT
        and len(non_candidates) == 1
        and len(candidates) == 1
        and non_candidates[0][1].details
    ):
        append_target_id, append_target = non_candidates[0]
        append_candidate = candidates[0]

    rendered_items: list[dict[str, object]] = []
    for memory_id, memory, created_at in ordered_items:
        assert memory.layer is not None and memory.memory_type is not None and memory.content is not None
        access_count, score = _retention_metrics(memory, created_at, reference_now, config)
        row_payload: dict[str, object] = {
            "layer": memory.layer.value,
            "type": memory.memory_type.value,
            "created_at": format_created_at(created_at),
            "access_count": access_count,
            "score": score,
            "content": memory.content,
            "memory_id": "candidate" if memory_id == "candidate" else real_to_short[memory_id],
        }
        if memory.conditions:
            row_payload["conditions"] = memory.conditions
        if append_target_id is not None and memory_id == append_target_id:
            assert append_target is not None and append_target.details is not None
            row_payload["details"] = format_details_tail_preview(append_target.details, config)
        elif memory.details:
            row_payload["details"] = memory.details
        rendered_items.append(row_payload)

    payload: dict[str, object] = {
        "target_type": ttype.value if ttype is not None else None,
        "items": rendered_items,
    }
    if append_target_id is not None:
        payload["merge_mode"] = "append_details"

    rows = invoke_prompt(
        llm,
        PromptName.SOURCE_MEMORY_MERGE,
        templates,
        payload,
        config,
        content_types=effective_allowed,
        validator=partial(
            _validate_source_merge,
            target_type=ttype.value if ttype is not None else None,
            allowed_types=effective_allowed,
            valid_handles=set(handle_to_real),
            config=config,
        ),
        hooks=hooks,
    )

    drafts: list[MergedSourceDraft] = []
    for draft in rows:
        kind = MemoryType(str(draft["type"]))
        raw_refs = draft["from_refs"]
        assert isinstance(raw_refs, list)
        real_refs = sorted(
            (handle_to_real[str(handle)] for handle in raw_refs),
            key=lambda mid: order_index[mid],
        )
        content_str = str(draft["content"])
        cond_str = str(draft["conditions"]) if "conditions" in draft and draft["conditions"] is not None else None
        details_str: str | None = None
        if kind == MemoryType.FACT:
            if append_target is not None and append_target.details is not None:
                raw_inc = str(draft["details"]) if "details" in draft and draft["details"] is not None else None
                details_str = merge_append_details(
                    append_target.details,
                    raw_inc,
                    append_candidate.details if append_candidate else None,
                    config,
                )
            elif "details" in draft and draft["details"] is not None:
                details_str = join_details([str(draft["details"])], config, deduplicate=False)
            else:
                parts = [
                    part
                    for mid in real_refs
                    if ordered_by_id[mid].details
                    for part in (ordered_by_id[mid].details or "").split(DETAIL_SEPARATOR)
                ]
                details_str = join_details(parts, config, deduplicate=True)

        check_draft = MemoryDraft(
            layer="source",
            memory_type=kind,
            content=content_str,
            details=details_str,
            conditions=cond_str,
        )
        check_draft.check_limits(config)
        drafts.append(
            MergedSourceDraft(
                memory_type=kind,
                content=content_str,
                details=details_str,
                conditions=cond_str,
                from_refs=tuple(real_refs),
            )
        )
    return drafts
