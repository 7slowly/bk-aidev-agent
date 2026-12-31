# -*- coding: utf-8 -*-
"""手动派生应用服务（MemoryDerivationService）：纯三维坐标，支持两步预览与草稿编辑直存。"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from contextlib import ExitStack
from datetime import datetime, timezone

from aidev_memory.protocols import AlgorithmConfig
from aidev_memory.services.derivation import MemoryDerivationService as SdkMemoryDerivationService

from aidev_memory_engine.algorithm import SDK_ALGORITHM_VERSION, build_algorithm_config, to_sdk_memory_input
from aidev_memory_engine.domain.derivation import DerivedVersion
from aidev_memory_engine.domain.enums import DeriveMode, MemoryLayer, MemoryType
from aidev_memory_engine.domain.exceptions import MemoryNotFoundError, ValidationError
from aidev_memory_engine.domain.models import (
    DeriveMemoryDraft,
    DeriveMemoryOutcome,
    MemoryItem,
    MemoryScope,
)
from aidev_memory_engine.domain.visibility import assert_can_mutate_record, is_record_readable
from aidev_memory_engine.ingestion.redactor import GatewayRedactor
from aidev_memory_engine.ports import LLMInvokerFactoryPort, OwnerLockPort, TaskDispatcherPort
from aidev_memory_engine.retrieval.projection import MemoryIndexProjector
from aidev_memory_engine.storage import RecordReader, RecordWriter
from aidev_memory_engine.writing.commit import schedule_downstream_scopes, schedule_scope_drain


class MemoryDerivationService:
    """手动派生服务：支持 2–20 条可读源记忆归纳并落入当前可写主作用域，严禁失效只读记忆。"""

    def __init__(
        self,
        *,
        record_reader: RecordReader,
        record_writer: RecordWriter,
        projector: MemoryIndexProjector,
        owner_lock: OwnerLockPort,
        llm_factory: LLMInvokerFactoryPort,
        redactor: GatewayRedactor,
        dispatcher: TaskDispatcherPort,
        algorithm_config: AlgorithmConfig | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._reader = record_reader
        self._writer = record_writer
        self._projector = projector
        self._owner_lock = owner_lock
        self._llm_factory = llm_factory
        self._redactor = redactor
        self._dispatcher = dispatcher
        self._algo_cfg = algorithm_config or build_algorithm_config()
        self._derivation_sdk = SdkMemoryDerivationService(self._algo_cfg)
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def derive_memories(
        self,
        scope: MemoryScope,
        *,
        source_memory_ids: list[str],
        preview: bool = False,
        invalidate_sources: bool = False,
        edited_drafts: list[DeriveMemoryDraft] | None = None,
    ) -> DeriveMemoryOutcome:
        """手动派生（2–20 条可读活跃源记忆）：支持两步预览、编辑草稿提交与可选失效本人源记忆。"""
        scope.require_scope("memory:write")
        dedup_ids, ordered = self._validate_derive_sources(
            scope, source_memory_ids=source_memory_ids, invalidate_sources=invalidate_sources
        )
        default_domain, default_topic = self._infer_dominant_catalog_label(ordered)

        if not preview and edited_drafts:
            drafts = self._normalize_edited_drafts(
                edited_drafts,
                dedup_ids=dedup_ids,
                default_domain=default_domain,
                default_topic=default_topic,
            )
            return self._persist_derived_drafts(
                scope=scope,
                ordered=ordered,
                dedup_ids=dedup_ids,
                drafts=drafts,
                invalidate_ids=dedup_ids if invalidate_sources else None,
            )

        target_types = (
            (MemoryType.USER_PROFILE.value,)
            if all(r.memory_type == MemoryType.USER_PROFILE for r in ordered)
            else (MemoryType.EXPERIENCE.value,)
        )
        invoker = self._llm_factory.make_invoker(
            tenant_id=scope.tenant_id, actor_id=scope.actor_id, caller_app_id=scope.caller_app_id
        )
        result = self._derivation_sdk.derive_manually(
            [to_sdk_memory_input(rec) for rec in ordered],
            llm=invoker,
            invalidate_sources=invalidate_sources,
            target_types=target_types,
            min_sources=2,
            now=self._clock(),
        )
        drafts = tuple(
            DeriveMemoryDraft(
                memory_type=cand.memory_type.value,
                summary=cand.content,
                conditions=cand.conditions or "",
                from_refs=cand.from_refs,
                derive_mode=cand.derive_mode.value if cand.derive_mode else DeriveMode.IN_DOMAIN.value,
                domain_name=default_domain,
                topic_name=default_topic,
                layer=cand.layer.value,
                details=cand.details or "",
            )
            for cand in result.drafts
        )
        if preview or not drafts:
            return DeriveMemoryOutcome(
                preview=preview,
                source_memory_ids=tuple(dedup_ids),
                drafts=drafts,
            )

        invalidate_ids = list(result.invalidated_ids) if invalidate_sources else None
        return self._persist_derived_drafts(
            scope=scope,
            ordered=ordered,
            dedup_ids=dedup_ids,
            drafts=drafts,
            invalidate_ids=invalidate_ids,
        )

    def _validate_derive_sources(
        self, scope: MemoryScope, *, source_memory_ids: list[str], invalidate_sources: bool
    ) -> tuple[list[str], list[MemoryItem]]:
        dedup_ids = list(
            dict.fromkeys(mid.strip() for mid in source_memory_ids if isinstance(mid, str) and mid.strip())
        )
        if not (2 <= len(dedup_ids) <= 20):
            raise ValidationError("手动派生需要选择 2 到 20 条不同的活跃源记忆")

        records = self._reader.get_active_by_ids(tenant_id=scope.tenant_id, memory_ids=dedup_ids)
        rec_map = {rec.memory_id: rec for rec in records}
        if len(rec_map) != len(dedup_ids):
            raise MemoryNotFoundError("所选记忆中存在不存在或已失效的条目")

        ordered = [rec_map[mid] for mid in dedup_ids]
        for rec in ordered:
            if not is_record_readable(rec, scope):
                raise MemoryNotFoundError("所选记忆不存在或无权访问")
            if rec.layer != MemoryLayer.SOURCE:
                raise ValidationError("手动派生仅允许选择源记忆（layer=source）作为支撑依据")
            if invalidate_sources:
                assert_can_mutate_record(rec, scope)
        scope.resolve_derivation_target(ordered, ())
        return dedup_ids, ordered

    @staticmethod
    def _infer_dominant_catalog_label(records: list[MemoryItem]) -> tuple[str, str]:
        pairs = [(r.domain_name.strip(), r.topic_name.strip()) for r in records if r.domain_name.strip()]
        if not pairs:
            return "", ""
        return Counter(pairs).most_common(1)[0][0]

    def _normalize_edited_drafts(
        self,
        edited_drafts: list[DeriveMemoryDraft],
        *,
        dedup_ids: list[str],
        default_domain: str,
        default_topic: str,
    ) -> tuple[DeriveMemoryDraft, ...]:
        valid_types = {mt.value for mt in MemoryType}
        dedup_set = set(dedup_ids)
        cleaned: list[DeriveMemoryDraft] = []
        for draft in edited_drafts:
            mtype = str(draft.memory_type or MemoryType.EXPERIENCE.value).strip()
            if mtype not in valid_types:
                raise ValidationError(f"不支持的派生记忆类型：{mtype}")
            redacted_summary = self._redactor.redact(draft.summary, strict_team=False)
            if redacted_summary.dropped or not redacted_summary.text.strip():
                raise ValidationError("提交的派生记忆正文为空或命中私密块规则")
            raw_cond = draft.conditions.strip() if draft.conditions else ""
            if raw_cond and mtype != MemoryType.EXPERIENCE:
                raise ValidationError("conditions（适用条件）仅允许用于 experience 类型记忆")
            redacted_cond = self._redactor.redact(raw_cond, strict_team=False).text.strip()[:400] if raw_cond else ""
            refs = tuple(r for r in draft.from_refs if r in dedup_set) or tuple(dedup_ids)
            cleaned.append(
                DeriveMemoryDraft(
                    memory_type=mtype,
                    summary=redacted_summary.text.strip(),
                    conditions=redacted_cond,
                    from_refs=refs,
                    derive_mode=draft.derive_mode or DeriveMode.IN_DOMAIN.value,
                    domain_name=(draft.domain_name.strip() or default_domain)[:128],
                    topic_name=(draft.topic_name.strip() or default_topic)[:128],
                    layer=MemoryLayer.SOURCE.value if mtype == MemoryType.FACT else MemoryLayer.DERIVED.value,
                )
            )
        if not cleaned:
            raise ValidationError("至少需要提交一条派生记忆草稿")
        return tuple(cleaned)

    def _persist_derived_drafts(
        self,
        *,
        scope: MemoryScope,
        ordered: list[MemoryItem],
        dedup_ids: list[str],
        drafts: tuple[DeriveMemoryDraft, ...],
        invalidate_ids: list[str] | None,
    ) -> DeriveMemoryOutcome:
        target = scope.resolve_derivation_target(ordered, drafts)
        versions = [DerivedVersion.manual(scope, draft, target=target) for draft in drafts]

        lock_key_set = {target.scope_key}
        if invalidate_ids:
            lock_key_set.update(rec.scope_key for rec in ordered if rec.memory_id in set(invalidate_ids))
        with ExitStack() as stack:
            for owner_key in sorted(lock_key_set):
                stack.enter_context(self._owner_lock.acquire_owner_lock(owner_key=owner_key))
            created_records, invalidated_ids = self._writer.commit_manual_derivation_batch(
                versions=versions,
                algorithm_version=SDK_ALGORITHM_VERSION,
                tenant_id=scope.tenant_id,
                actor_id=scope.actor_id,
                invalidate_source_ids=invalidate_ids,
            )

        for rec in created_records:
            self._projector.schedule_projection(tenant_id=scope.tenant_id, memory_id=rec.memory_id)
        for mid in invalidated_ids:
            self._projector.schedule_projection(tenant_id=scope.tenant_id, memory_id=mid)
        schedule_scope_drain(
            self._dispatcher,
            tenant_id=scope.tenant_id,
            scope_key=target.scope_key,
        )
        schedule_downstream_scopes(
            self._reader,
            self._dispatcher,
            tenant_id=scope.tenant_id,
            retired_ids=invalidated_ids,
            exclude_scope_keys={target.scope_key},
        )
        return DeriveMemoryOutcome(
            preview=False,
            source_memory_ids=tuple(dedup_ids),
            drafts=drafts,
            created_records=tuple(created_records),
            invalidated_source_ids=tuple(invalidated_ids),
        )
