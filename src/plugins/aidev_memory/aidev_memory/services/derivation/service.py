"""MemoryDerivationService：经验源行为提炼、手动记忆整理（派生/失效合并）、自动 Dream 聚类派生与下游复核服务。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from functools import partial
from typing import Any

from .clustering import cluster_cross_domain, cluster_in_domain
from .prompts import (
    DREAM_DERIVE_PROMPTS,
    EXTRACT_BEHAVIOR_PATTERN_PROMPTS,
    SOURCE_MEMORY_MERGE_PROMPTS,
)
from .reviewer import review_derived_record
from ...enums import DeriveMode, MemoryLayer, MemoryType, OrganizeRoute, PromptName
from ...exceptions import InvalidInputError, InvalidOptionsError, MemorySDKError, PromptValidationError
from ...packages.fallbacks import record_output_fallback
from ...packages.prompting import (
    build_short_handles,
    invoke_prompt,
    require_ids,
    require_object,
    require_soft_string,
    validate_draft_body,
    validate_evidence,
)
from ...packages.source_merge import merge_source_records
from ...packages.vectors import normalize, unit_vectors
from ...protocols._validation import check_bool, check_enum, check_int, check_unique_ids, check_utc_datetime
from ...protocols.config import AlgorithmConfig
from ...protocols.derivation import (
    AutoDeriveResult,
    BehaviorDraft,
    DreamSourceGroup,
    FailedDeriveGroup,
    ManualDeriveResult,
    ReviewPlan,
)
from ...protocols.llm import EmbedInvoker, LLMInvoker, RuntimeHooks
from ...protocols.memory import MemoryDraft, MemoryInput

_MANUAL_DERIVE_MAX_SOURCES = 20
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)


def _validate_behavior_output(value: object, *, config: AlgorithmConfig) -> dict[str, str | None]:
    obj = require_object(value, ("behavior_pattern",))
    raw_pattern = obj["behavior_pattern"]
    if raw_pattern is None or (type(raw_pattern) is str and not raw_pattern.strip()):
        return {"behavior_pattern": None}
    pattern = require_soft_string(raw_pattern, config.behavior_pattern_max_chars, config)
    return {"behavior_pattern": pattern}


def _validate_derivation_output(
    value: object,
    *,
    sources: Sequence[Mapping[str, Any]],
    allowed_types: Sequence[str],
    minimum: int,
    config: AlgorithmConfig,
) -> list[dict[str, Any]]:
    obj = require_object(value, ("memories",))
    rows = obj["memories"]
    if type(rows) is not list:
        raise PromptValidationError("dream_derive 的 memories 必须是 JSON 数组")
    approved: list[dict[str, Any]] = []
    for item in rows:
        try:
            require_object(item, ("type", "content", "from_refs"), ("conditions",))
            normalized: dict[str, Any] = dict(
                validate_draft_body(
                    {key: val for key, val in item.items() if key != "from_refs"},
                    allowed_types,
                    config,
                )
            )
            refs = require_ids(item["from_refs"])
            validate_evidence(refs, sources, minimum)
            normalized["from_refs"] = refs
            approved.append(normalized)
        except PromptValidationError:
            record_output_fallback("drop_invalid_items")
    return approved


def _derive_single_group(
    group: DreamSourceGroup,
    records_by_id: Mapping[str, MemoryInput],
    llm: LLMInvoker,
    config: AlgorithmConfig,
    *,
    min_sources: int,
    hooks: RuntimeHooks | None,
) -> tuple[MemoryDraft, ...]:
    if len(group.sources) < min_sources:
        return ()
    type_strs = tuple(mem_type.value for mem_type in group.target_types)
    real_to_short, short_to_real = build_short_handles(group.sources, "m")
    rendered_sources = [records_by_id[mid].prompt_fields(real_to_short[mid]) for mid in group.sources]
    payload = {
        "derive_mode": group.derive_mode.value,
        "target_types": list(type_strs),
        "sources": rendered_sources,
    }
    conclusions = invoke_prompt(
        llm,
        PromptName.DREAM_DERIVE,
        DREAM_DERIVE_PROMPTS,
        payload,
        config,
        content_types=type_strs,
        validator=partial(
            _validate_derivation_output,
            sources=rendered_sources,
            allowed_types=type_strs,
            minimum=min_sources,
            config=config,
        ),
        hooks=hooks,
    )
    drafts: list[MemoryDraft] = []
    for row in conclusions:
        real_refs = tuple(short_to_real[str(handle)] for handle in row["from_refs"])
        draft = MemoryDraft(
            layer=MemoryLayer.DERIVED,
            memory_type=MemoryType(str(row["type"])),
            content=str(row["content"]),
            conditions=str(row["conditions"]) if row.get("conditions") is not None else None,
            derive_mode=group.derive_mode,
            from_refs=real_refs,
        )
        draft.check_limits(config)
        drafts.append(draft)
    return tuple(drafts)


class MemoryDerivationService:
    """行为模式提炼、手动记忆整理（派生/失效合并）、自动 Dream 聚类派生与下游派生复核无状态服务。"""

    def __init__(self, config: AlgorithmConfig | None = None) -> None:
        if config is not None and not isinstance(config, AlgorithmConfig):
            raise InvalidOptionsError("config 必须为 AlgorithmConfig 或 None")
        self._config = config or AlgorithmConfig()

    @property
    def config(self) -> AlgorithmConfig:
        return self._config

    def extract_behavior(
        self,
        source: MemoryInput,
        *,
        llm: LLMInvoker,
        hooks: RuntimeHooks | None = None,
    ) -> BehaviorDraft:
        """为活跃经验源记忆提炼去领域化的通用行为模式短句；非 experience 类型直接返回 None 模式且不调 LLM。"""
        if not isinstance(source, MemoryInput):
            raise InvalidInputError("source 必须为 MemoryInput")
        if not callable(llm):
            raise InvalidInputError("需要提供可调用的单次同步模型回调 llm")
        if hooks is not None and not isinstance(hooks, RuntimeHooks):
            raise InvalidOptionsError("hooks 必须为 RuntimeHooks 或 None")
        if source.layer is not None and source.layer != MemoryLayer.SOURCE:
            raise InvalidInputError("extract_behavior 仅支持 source 层记忆")
        if source.memory_type != MemoryType.EXPERIENCE:
            return BehaviorDraft(memory_id=source.memory_id, behavior_pattern=None)
        if not (source.content and source.content.strip()):
            raise InvalidInputError("经验源记忆必须提供非空 content")

        result = invoke_prompt(
            llm,
            PromptName.EXTRACT_BEHAVIOR_PATTERN,
            EXTRACT_BEHAVIOR_PATTERN_PROMPTS,
            {"source": source.prompt_fields("m1")},
            self._config,
            validator=partial(_validate_behavior_output, config=self._config),
            hooks=hooks,
        )
        return BehaviorDraft(
            memory_id=source.memory_id,
            behavior_pattern=result["behavior_pattern"],
        )

    def derive_manually(
        self,
        selected_sources: Sequence[MemoryInput],
        *,
        llm: LLMInvoker,
        invalidate_sources: bool = False,
        target_types: Sequence[MemoryType | str] | None = None,
        allowed_merge_types: Sequence[MemoryType | str] | None = None,
        derived_to_sources: Mapping[str, Sequence[MemoryInput]] | None = None,
        min_sources: int | None = None,
        now: datetime | None = None,
        hooks: RuntimeHooks | None = None,
    ) -> ManualDeriveResult:
        """手动记忆整理专用接口（对齐 aidev-memory memory_organize，选择 2..20 条活跃记忆）：

        - invalidate_sources=False（默认，原记忆保留有效）：执行派生（dream_derive），产出 0..N 条 derived 草稿；
        - invalidate_sources=True（原记忆置为失效）：执行自由合并（source_memory_merge，target_type=None），按同事项分组产出 0..N 条 source 草稿，并仅将实际参与合并的输入 ID 列入 invalidated_ids。
        """
        if isinstance(selected_sources, (str, bytes)) or not isinstance(selected_sources, Iterable):
            raise InvalidInputError("selected_sources 必须为 MemoryInput 序列")
        items = list(selected_sources)
        if not (2 <= len(items) <= _MANUAL_DERIVE_MAX_SOURCES):
            raise InvalidInputError(f"手动整理/派生需要选择 2 到 {_MANUAL_DERIVE_MAX_SOURCES} 条不同的活跃记忆")
        if not callable(llm):
            raise InvalidInputError("需要提供可调用的单次同步模型回调 llm")
        if hooks is not None and not isinstance(hooks, RuntimeHooks):
            raise InvalidOptionsError("hooks 必须为 RuntimeHooks 或 None")
        check_bool(invalidate_sources, "invalidate_sources")
        checked_now = check_utc_datetime(now, "now", allow_none=True)

        selected_by_id: dict[str, MemoryInput] = {}
        selected_ids_list: list[str] = []
        for rec in items:
            if not isinstance(rec, MemoryInput):
                raise InvalidInputError("selected_sources 元素必须为 MemoryInput")
            if rec.memory_id in selected_by_id:
                raise InvalidInputError(f"selected_sources 包含重复记忆 ID：{rec.memory_id!r}")
            if rec.memory_type is None or not (rec.content and rec.content.strip()):
                raise InvalidInputError("所选记忆必须包含 memory_type 与非空 content")
            selected_by_id[rec.memory_id] = rec
            selected_ids_list.append(rec.memory_id)
        selected_ids = tuple(selected_ids_list)

        # 路径 B：勾选原记忆失效（invalidate_sources=True）-> 走 source_memory_merge(target_type=None) 合并为 0..N 条 source 草稿
        if invalidate_sources:
            normalized_pairs = [
                (
                    rec.memory_id,
                    rec
                    if rec.layer is not None
                    else MemoryInput(
                        memory_id=rec.memory_id,
                        layer=MemoryLayer.SOURCE,
                        memory_type=rec.memory_type,
                        content=rec.content,
                        details=rec.details,
                        conditions=rec.conditions,
                        derive_mode=rec.derive_mode,
                        from_refs=rec.from_refs,
                        created_at=rec.created_at,
                        citation_count=rec.citation_count,
                        last_cited_at=rec.last_cited_at,
                    ),
                )
                for rec in items
            ]
            merged_rows = merge_source_records(
                normalized_pairs,
                llm,
                SOURCE_MEMORY_MERGE_PROMPTS,
                self._config,
                target_type=None,
                allowed_types=allowed_merge_types,
                now=checked_now,
                hooks=hooks,
            )
            merge_drafts = tuple(
                MemoryDraft(
                    layer=MemoryLayer.SOURCE,
                    memory_type=row.memory_type,
                    content=row.content,
                    details=row.details,
                    conditions=row.conditions,
                    from_refs=row.from_refs,
                )
                for row in merged_rows
            )
            consumed_set = {ref for row in merged_rows for ref in row.from_refs}
            invalidated_ids = tuple(mid for mid in selected_ids if mid in consumed_set)
            untouched_ids = tuple(mid for mid in selected_ids if mid not in consumed_set)
            return ManualDeriveResult(
                route=OrganizeRoute.MERGE,
                drafts=merge_drafts,
                source_memory_ids=selected_ids,
                invalidated_ids=invalidated_ids,
                untouched_ids=untouched_ids,
            )

        # 路径 A：保留原记忆有效（invalidate_sources=False）-> 召回/校验活跃底层源记忆并执行 dream_derive
        effective_min = (
            self._config.dream_min_sources
            if min_sources is None
            else check_int(min_sources, "min_sources", min_value=2)
        )

        source_by_id: dict[str, MemoryInput] = {}
        recalled_order: list[str] = []
        for rec in items:
            if rec.layer in (None, MemoryLayer.SOURCE):
                if rec.memory_id not in source_by_id:
                    source_by_id[rec.memory_id] = rec
                    recalled_order.append(rec.memory_id)
            else:
                if derived_to_sources is None or rec.memory_id not in derived_to_sources:
                    raise InvalidInputError(
                        "未勾选 invalidate_sources 时，若选集中包含 derived 记忆，须通过 derived_to_sources 提供其关联活跃源记忆"
                    )
                traced_list = list(derived_to_sources[rec.memory_id])
                for t_src in sorted(traced_list, key=lambda src: (src.created_at or _EPOCH_UTC, src.memory_id)):
                    if not isinstance(t_src, MemoryInput):
                        raise InvalidInputError("derived_to_sources 元素必须为 MemoryInput")
                    if t_src.layer is not None and t_src.layer != MemoryLayer.SOURCE:
                        raise InvalidInputError("derived_to_sources 中的支撑记忆必须属于 source 层")
                    if t_src.memory_type is None or not (t_src.content and t_src.content.strip()):
                        raise InvalidInputError("derived_to_sources 中的支撑源必须包含 memory_type 与非空 content")
                    if t_src.memory_id not in source_by_id:
                        source_by_id[t_src.memory_id] = t_src
                        recalled_order.append(t_src.memory_id)

        if target_types is None:
            resolved_targets: tuple[MemoryType, ...] = (MemoryType.USER_PROFILE, MemoryType.EXPERIENCE)
        else:
            if isinstance(target_types, (str, bytes)) or not isinstance(target_types, Iterable):
                raise InvalidInputError("target_types 必须为记忆类型序列")
            parsed_targets: list[MemoryType] = []
            for raw_t in target_types:
                mem_type = check_enum(raw_t, MemoryType, "target_types")
                assert mem_type is not None
                if mem_type == MemoryType.FACT:
                    raise InvalidInputError("派生目标类型不能包含 fact")
                if mem_type not in parsed_targets:
                    parsed_targets.append(mem_type)
            if not parsed_targets:
                raise InvalidInputError("target_types 不能为空")
            resolved_targets = tuple(parsed_targets)

        if len(recalled_order) < effective_min:
            return ManualDeriveResult(
                route=OrganizeRoute.DERIVE,
                drafts=(),
                source_memory_ids=selected_ids,
                invalidated_ids=(),
                untouched_ids=selected_ids,
            )

        group = DreamSourceGroup(
            derive_mode=DeriveMode.IN_DOMAIN,
            target_types=resolved_targets,
            sources=tuple(recalled_order),
        )
        drafts = _derive_single_group(
            group,
            source_by_id,
            llm,
            self._config,
            min_sources=effective_min,
            hooks=hooks,
        )
        return ManualDeriveResult(
            route=OrganizeRoute.DERIVE,
            drafts=drafts,
            source_memory_ids=selected_ids,
            invalidated_ids=(),
            untouched_ids=selected_ids,
        )

    def derive_automatically(
        self,
        seed_source_ids: Sequence[str],
        pool_sources: Sequence[MemoryInput],
        *,
        llm: LLMInvoker,
        content_vectors: Mapping[str, Sequence[float]] | None = None,
        behavior_vectors: Mapping[str, Sequence[float]] | None = None,
        cross_seed_neighbors: Mapping[str, Sequence[str]] | None = None,
        embed: EmbedInvoker | None = None,
        enable_in_domain: bool = True,
        enable_cross_domain: bool = True,
        isolate_group_errors: bool = True,
        min_sources: int | None = None,
        hooks: RuntimeHooks | None = None,
    ) -> AutoDeriveResult:
        """自动 Dream 派生专用接口：严格对齐 aidev-memory，内聚同域两阶段 DBSCAN + 跨域经验碰撞 + 逐组容错归纳。"""
        if not callable(llm):
            raise InvalidInputError("需要提供可调用的单次同步模型回调 llm")
        if hooks is not None and not isinstance(hooks, RuntimeHooks):
            raise InvalidOptionsError("hooks 必须为 RuntimeHooks 或 None")
        check_bool(enable_in_domain, "enable_in_domain")
        check_bool(enable_cross_domain, "enable_cross_domain")
        check_bool(isolate_group_errors, "isolate_group_errors")
        effective_min = (
            self._config.dream_min_sources
            if min_sources is None
            else check_int(min_sources, "min_sources", min_value=2)
        )

        seed_ids = check_unique_ids(seed_source_ids, "seed_source_ids", deduplicate=True)
        if isinstance(pool_sources, (str, bytes)) or not isinstance(pool_sources, Iterable):
            raise InvalidInputError("pool_sources 必须为 MemoryInput 序列")

        by_id: dict[str, MemoryInput] = {}
        for src in pool_sources:
            if not isinstance(src, MemoryInput):
                raise InvalidInputError("pool_sources 元素必须为 MemoryInput")
            if src.layer is not None and src.layer != MemoryLayer.SOURCE:
                continue
            if src.memory_type is None or not (src.content and src.content.strip()):
                raise InvalidInputError(f"候选池源记忆 {src.memory_id!r} 缺少 memory_type 或非空 content")
            if src.memory_id not in by_id:
                by_id[src.memory_id] = src

        valid_seeds = [sid for sid in seed_ids if sid in by_id]
        if not valid_seeds or len(by_id) < effective_min or (not enable_in_domain and not enable_cross_domain):
            return AutoDeriveResult(groups=(), candidates=(), failed_groups=())

        c_vecs = unit_vectors(content_vectors, sorted(by_id))
        if embed is not None:
            if not callable(embed):
                raise InvalidInputError("embed 必须为可调用对象或 None")
            missing_ids = [mid for mid in sorted(by_id) if mid not in c_vecs]
            if missing_ids:
                embedded = embed([by_id[mid].embed_text for mid in missing_ids])
                for mid, vec in zip(missing_ids, embedded, strict=True):
                    unit = normalize(vec)
                    if unit is not None:
                        c_vecs[mid] = unit

        groups: list[DreamSourceGroup] = []
        if enable_in_domain and c_vecs:
            groups.extend(
                cluster_in_domain(
                    valid_seeds,
                    by_id,
                    c_vecs,
                    self._config,
                    min_sources=effective_min,
                )
            )

        if enable_cross_domain and behavior_vectors and c_vecs:
            groups.extend(
                cluster_cross_domain(
                    valid_seeds,
                    by_id,
                    c_vecs,
                    behavior_vectors,
                    self._config,
                    cross_seed_neighbors=cross_seed_neighbors,
                    min_sources=effective_min,
                )
            )

        if not groups:
            return AutoDeriveResult(groups=(), candidates=(), failed_groups=())

        fatal_types = hooks.fatal_exceptions if hooks is not None else ()

        def _run_group(
            grp: DreamSourceGroup,
        ) -> tuple[tuple[MemoryDraft, ...], FailedDeriveGroup | None]:
            try:
                drafts = _derive_single_group(
                    grp,
                    by_id,
                    llm,
                    self._config,
                    min_sources=effective_min,
                    hooks=hooks,
                )
                return drafts, None
            except MemorySDKError as exc:
                if fatal_types and isinstance(exc, fatal_types):
                    raise
                if not isolate_group_errors:
                    raise
                return (), FailedDeriveGroup(group=grp, error_message=str(exc))

        if len(groups) > 1 and hooks is not None and hooks.map_ordered is not None and self._config.max_concurrency > 1:
            outcomes = hooks.map_ordered(_run_group, groups, self._config.max_concurrency)
        else:
            outcomes = [_run_group(grp) for grp in groups]

        all_candidates: list[MemoryDraft] = []
        failed_groups: list[FailedDeriveGroup] = []
        for drafts, failed in outcomes:
            all_candidates.extend(drafts)
            if failed is not None:
                failed_groups.append(failed)

        return AutoDeriveResult(
            groups=tuple(groups),
            candidates=tuple(all_candidates),
            failed_groups=tuple(failed_groups),
        )

    def review_derived(
        self,
        derived: MemoryInput,
        eligible_sources: Sequence[MemoryInput],
        *,
        llm: LLMInvoker,
        behavior_vectors: Mapping[str, Sequence[float]] | None = None,
        content_vectors: Mapping[str, Sequence[float]] | None = None,
        hooks: RuntimeHooks | None = None,
    ) -> ReviewPlan:
        """源记忆失效后的下游派生复核（两阶段判定与重写 + 数量/跨域双阈值守卫）。"""
        if not callable(llm):
            raise InvalidInputError("需要提供可调用的单次同步模型回调 llm")
        if hooks is not None and not isinstance(hooks, RuntimeHooks):
            raise InvalidOptionsError("hooks 必须为 RuntimeHooks 或 None")
        return review_derived_record(
            derived,
            eligible_sources,
            llm,
            self._config,
            behavior_vectors=behavior_vectors,
            content_vectors=content_vectors,
            hooks=hooks,
        )
