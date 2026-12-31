# -*- coding: utf-8 -*-
"""运行态与团队写命令应用服务（CQRS Command）：纯三维坐标、显式替换、锁外消解 + 短锁提交。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from aidev_memory.enums import ResolveAction, UpdateMode
from aidev_memory.exceptions import InvalidInputError
from aidev_memory.protocols import AlgorithmConfig, MemoryDraft
from aidev_memory.services.derivation import MemoryDerivationService as SdkMemoryDerivationService
from aidev_memory.services.ingestion import MemoryIngestionService as SdkMemoryIngestionService

from aidev_memory_engine.algorithm import (
    SDK_ALGORITHM_VERSION,
    build_algorithm_config,
    to_sdk_memory_draft,
    to_sdk_memory_input,
)
from aidev_memory_engine.domain.delivery import WriteTicket
from aidev_memory_engine.domain.enums import (
    EventType,
    InvalidReason,
    MemoryLayer,
    MemoryOrigin,
    MemoryType,
    SourceType,
)
from aidev_memory_engine.domain.exceptions import (
    ConflictError,
    MemoryNotFoundError,
    PermissionDeniedError,
    RecordReadOnlyError,
    ValidationError,
)
from aidev_memory_engine.domain.models import (
    MemoryItem,
    MemoryScope,
    MergeMemoryDraft,
    MergeMemoryOutcome,
    ScopedTarget,
    WriteMemoryCommand,
    WriteOutcome,
    merge_evidence_refs,
    normalize_details,
)
from aidev_memory_engine.domain.visibility import (
    assert_can_mutate_record,
    classify_write_target,
    is_record_readable,
)
from aidev_memory_engine.ingestion.redactor import GatewayRedactor
from aidev_memory_engine.ports import (
    EmbeddingProviderPort,
    LLMInvokerFactoryPort,
    OwnerLockPort,
    TaskDispatcherPort,
    VectorStorePort,
)
from aidev_memory_engine.retrieval.projection import MemoryIndexProjector
from aidev_memory_engine.storage import RecordReader, RecordWriter, WriteReceipts
from aidev_memory_engine.writing.candidates import CandidateMatcher
from aidev_memory_engine.writing.commit import (
    WriteCommitter,
    apply_content_update,
    assert_edit_has_changes,
    dispatch_post_write,
    schedule_downstream_scopes,
    schedule_scope_drain,
)


class MemoryWriteService:
    """运行态与团队写命令应用服务：锁外完成向量化与 LLM 消解合并，短锁仅校验乐观版本并落盘。"""

    def __init__(
        self,
        *,
        record_reader: RecordReader,
        receipts: WriteReceipts,
        record_writer: RecordWriter,
        projector: MemoryIndexProjector,
        vector_store: VectorStorePort,
        owner_lock: OwnerLockPort,
        llm_factory: LLMInvokerFactoryPort,
        redactor: GatewayRedactor,
        embedding_provider: EmbeddingProviderPort,
        dispatcher: TaskDispatcherPort,
        algorithm_config: AlgorithmConfig | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._committer = WriteCommitter(receipts, record_reader)
        self._reader = record_reader
        self._writer = record_writer
        self._projector = projector
        self._owner_lock = owner_lock
        self._llm_factory = llm_factory
        self._redactor = redactor
        self._dispatcher = dispatcher
        self._algo_cfg = algorithm_config or build_algorithm_config()
        self._ingestion_sdk = SdkMemoryIngestionService(self._algo_cfg)
        self._derivation_sdk = SdkMemoryDerivationService(self._algo_cfg)
        self._matcher = CandidateMatcher(record_reader, vector_store, embedding_provider, self._algo_cfg.resolve_top_k)
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def write_memory(self, scope: MemoryScope, command: WriteMemoryCommand) -> WriteOutcome:
        """运行态个人写入：支持显式 replace_memory_id 覆盖或锁外消解自动去重，绝不允许写入团队作用域。"""
        scope.require_scope("memory:write")
        if command.is_auto_extract and not scope.allow_auto_write:
            raise PermissionDeniedError("当前会话已禁用自动记忆写入")
        if command.replace_memory_id.strip():
            return self._write_explicit_replace(scope, command)

        if command.conditions.strip() and command.memory_type != MemoryType.EXPERIENCE:
            raise ValidationError("conditions（适用条件）仅允许用于 experience 类型记忆")

        target = classify_write_target(
            scope,
            memory_type=command.memory_type,
            share_scope=command.share_scope,
            is_auto_extract=command.is_auto_extract,
        )
        return self._write_to_target(
            scope,
            command=command,
            target=target,
            strict_team=False,
            origin_type=self._resolve_write_origin(scope, command),
        )

    def write_team_memory(
        self, scope: MemoryScope, command: WriteMemoryCommand, *, target_namespace: str = ""
    ) -> WriteOutcome:
        """团队共享记忆显式写入（仅管理员/应用服务端授权通道，严格脱敏并落 user_id=''）。"""
        scope.require_scope("memory:write")
        if command.is_auto_extract:
            raise PermissionDeniedError("自动学习只允许写入个人记忆")
        if scope.team_append_only and (not target_namespace.strip() or command.replace_memory_id.strip()):
            raise PermissionDeniedError("仅允许向明确指定的团队目标新增记忆")
        target = scope.resolve_team_write_target(target_namespace)
        if command.replace_memory_id.strip():
            return self._write_explicit_replace(scope, command, team_scope_key=target.scope_key)

        if command.conditions.strip() and command.memory_type != MemoryType.EXPERIENCE:
            raise ValidationError("conditions（适用条件）仅允许用于 experience 类型记忆")

        return self._write_to_target(
            scope,
            command=command,
            target=target,
            strict_team=True,
            origin_type=MemoryOrigin.TEAM_WRITE.value,
        )

    def _write_explicit_replace(
        self,
        scope: MemoryScope,
        command: WriteMemoryCommand,
        *,
        team_scope_key: str = "",
    ) -> WriteOutcome:
        """显式指定 replace_memory_id 时，在原记忆所属 scope_key 内原子 CoW 替换，沿用原类型与未传字段。"""
        replace_id = command.replace_memory_id.strip()
        # 成功替换后原记录已停用，仍需用原类型和目标核对同一请求的回执。
        old_record = self._reader.get_record_any_status(tenant_id=scope.tenant_id, memory_id=replace_id)
        if old_record is None:
            raise MemoryNotFoundError("待替换的记忆不存在或已失效")
        if team_scope_key:
            if old_record.scope_key != team_scope_key:
                raise PermissionDeniedError("无权替换该团队共享记忆")
        else:
            assert_can_mutate_record(old_record, scope)
            if old_record.is_team:
                raise RecordReadOnlyError("团队记忆请通过团队写入入口替换")
            if command.share_scope not in ("", "auto"):
                requested = scope.resolve_write_target(old_record.memory_type, share_scope=command.share_scope)
                if requested.scope_key != old_record.scope_key:
                    raise ValidationError("更新不能更改原记忆的共享范围，请在目标范围内另存新记忆")

        # 显式替换强制继承原记录类型与层级，避免调用方沿用默认 fact 误改 user_profile / experience 归属
        effective_type = old_record.memory_type
        effective_layer = old_record.layer
        if command.conditions.strip() and effective_type != MemoryType.EXPERIENCE:
            raise ValidationError("conditions（适用条件）仅允许用于 experience 类型记忆")

        effective_command = replace(command, memory_type=effective_type, layer=effective_layer)
        ticket = WriteTicket.for_command(scope, effective_command, target_scope_key=old_record.scope_key)
        replay = self._committer.replay(scope, ticket)
        if replay is not None:
            return replay

        if not old_record.is_active:
            raise MemoryNotFoundError("待替换的记忆不存在或已失效")
        prepared = self._prepare_candidate(effective_command, strict_team=old_record.is_team)
        if prepared is None:
            return self._committer.execute(
                scope, ticket, lambda: WriteOutcome(action="SKIP", record=None, reason="内容命中私密块规则，已安全丢弃")
            )
        sdk_draft, raw_details, metadata, evidence_refs = prepared
        final_summary = sdk_draft.content.strip()
        if command.details.strip():
            final_details = (
                normalize_details(sdk_draft.details or "")
                if effective_type == MemoryType.FACT
                else normalize_details(raw_details)
            )
        else:
            final_details = old_record.details

        if effective_type == MemoryType.EXPERIENCE:
            final_conditions = (
                (sdk_draft.conditions or "").strip()[:400] if command.conditions.strip() else old_record.conditions
            )
        else:
            final_conditions = ""

        origin = MemoryOrigin.TEAM_WRITE.value if old_record.is_team else self._resolve_write_origin(scope, command)
        expected_revision = old_record.revision
        retired: list[str] = []

        def save() -> WriteOutcome:
            latest = self._reader.get_active_record(tenant_id=scope.tenant_id, memory_id=replace_id)
            if latest is None or latest.revision != expected_revision:
                raise ConflictError("待替换的记忆已发生并发变更，请重试")
            created = self._writer.create_record(
                tenant_id=latest.tenant_id,
                namespace=latest.namespace,
                user_id=latest.user_id,
                scope_key=latest.scope_key,
                actor_id=scope.actor_id,
                origin_type=origin,
                source_type=scope.source_type,
                source_id=scope.source_id or scope.caller_app_id or scope.actor_id,
                memory_type=effective_type,
                layer=effective_layer,
                summary=final_summary,
                details=final_details,
                conditions=final_conditions,
                evidence_refs=list(merge_evidence_refs(latest.evidence_refs, evidence_refs)),
                metadata=metadata,
                user_edited=not command.is_auto_extract,
                algorithm_version=SDK_ALGORITHM_VERSION,
                supersede_memory_id=latest.memory_id,
                supersede_invalid_reason=InvalidReason.UPDATED.value,
                action_label="UPDATE",
            )
            retired.append(latest.memory_id)
            return WriteOutcome(action="UPDATE", record=created, reason="explicit_replace")

        with self._owner_lock.acquire_owner_lock(owner_key=old_record.scope_key):
            outcome = self._committer.execute(scope, ticket, save)
        if outcome.action == "SKIP" or outcome.record is None:
            return outcome
        scheduled = dispatch_post_write(
            reader=self._reader,
            projector=self._projector,
            dispatcher=self._dispatcher,
            tenant_id=scope.tenant_id,
            created=outcome.record,
            retired_ids=retired,
        )
        return replace(outcome, catalog_rebuild_scheduled=scheduled)

    def _write_to_target(
        self,
        scope: MemoryScope,
        *,
        command: WriteMemoryCommand,
        target: ScopedTarget,
        strict_team: bool,
        origin_type: str,
    ) -> WriteOutcome:
        ticket = WriteTicket.for_command(scope, command, target_scope_key=target.scope_key)
        replay = self._committer.replay(scope, ticket)
        if replay is not None:
            return replay

        prepared = self._prepare_candidate(command, strict_team=strict_team)
        if prepared is None:
            return self._committer.execute(
                scope, ticket, lambda: WriteOutcome(action="SKIP", record=None, reason="内容命中私密块规则，已安全丢弃")
            )
        sdk_draft, raw_details, metadata, evidence_refs = prepared

        # 1. 锁外向量化 + 同作用域 Top-10 召回 + aidev_memory 消解与合并
        matches = self._matcher.for_write(
            scope,
            target=target,
            text=sdk_draft.embed_text,
            memory_type=command.memory_type,
            layer=command.layer,
        )
        similar_records = matches.records
        invoker = self._llm_factory.make_invoker(
            tenant_id=scope.tenant_id,
            actor_id=scope.actor_id,
            caller_app_id=scope.caller_app_id,
        )
        resolved = self._ingestion_sdk.resolve(
            sdk_draft,
            [to_sdk_memory_input(rec) for rec in similar_records],
            llm=invoker,
            candidate_vector=matches.query_vector,
            match_vectors=matches.vectors,
            now=self._clock(),
        )
        if resolved.action == ResolveAction.SKIP or resolved.final_draft is None:
            return self._committer.execute(
                scope, ticket, lambda: WriteOutcome(action="SKIP", record=None, reason="语义完全重复，已由消解跳过")
            )

        target_record = next((r for r in similar_records if r.memory_id == resolved.target_memory_id), None)
        final_draft = resolved.final_draft
        final_summary = final_draft.content.strip()
        final_details = (
            normalize_details(final_draft.details or "")
            if command.memory_type == MemoryType.FACT
            else normalize_details(
                raw_details
                or (target_record.details if target_record and resolved.action == ResolveAction.UPDATE else "")
            )
        )
        final_conditions = (
            (final_draft.conditions or "").strip()[:400] if command.memory_type == MemoryType.EXPERIENCE else ""
        )
        is_silent_append = (
            resolved.action == ResolveAction.UPDATE
            and resolved.update_mode == UpdateMode.APPEND
            and command.layer == MemoryLayer.SOURCE
        )
        expected_revision = target_record.revision if target_record is not None else None

        # 2. 短锁内仅校验乐观版本并提交真相源 + Outbox + ScopeState
        retired: list[str] = []

        def save() -> WriteOutcome:
            created, supersede_memory_id = self._commit_resolved_write(
                scope=scope,
                target=target,
                command=command,
                origin_type=origin_type,
                action=resolved.action.value,
                target_record=target_record,
                expected_revision=expected_revision,
                final_summary=final_summary,
                final_details=final_details,
                final_conditions=final_conditions,
                evidence_refs=evidence_refs,
                metadata=metadata,
                silent_rebind_derived=is_silent_append,
                update_mode=resolved.update_mode.value if resolved.update_mode else "",
            )
            if supersede_memory_id:
                retired.append(supersede_memory_id)
            return WriteOutcome(
                action=resolved.action.value, record=created, reason=f"sdk_resolve:{resolved.action.value}"
            )

        with self._owner_lock.acquire_owner_lock(owner_key=target.scope_key):
            outcome = self._committer.execute(scope, ticket, save)
        if outcome.action == "SKIP" or outcome.record is None:
            return outcome
        scheduled = dispatch_post_write(
            reader=self._reader,
            projector=self._projector,
            dispatcher=self._dispatcher,
            tenant_id=scope.tenant_id,
            created=outcome.record,
            retired_ids=retired,
            skip_downstream_drain=is_silent_append,
        )
        return replace(outcome, catalog_rebuild_scheduled=scheduled)

    def _commit_resolved_write(
        self,
        *,
        scope: MemoryScope,
        target: ScopedTarget,
        command: WriteMemoryCommand,
        origin_type: str,
        action: str,
        target_record: MemoryItem | None,
        expected_revision: int | None,
        final_summary: str,
        final_details: str,
        final_conditions: str,
        evidence_refs: tuple[dict[str, str], ...],
        metadata: dict,
        silent_rebind_derived: bool = False,
        update_mode: str = "",
    ) -> tuple[MemoryItem, str | None]:
        supersede_memory_id: str | None = None
        if action == "UPDATE" and target_record is not None:
            latest = self._reader.get_active_record(tenant_id=scope.tenant_id, memory_id=target_record.memory_id)
            if latest is None or latest.revision != expected_revision:
                raise ConflictError("目标记忆在消解期间已发生并发变更，请重试写入")
            supersede_memory_id = latest.memory_id

        merged_evidence = list(
            merge_evidence_refs(
                target_record.evidence_refs if target_record is not None else (),
                evidence_refs,
            )
        )
        created = self._writer.create_record(
            tenant_id=scope.tenant_id,
            namespace=target.namespace,
            user_id=target.user_id,
            scope_key=target.scope_key,
            actor_id=scope.actor_id,
            origin_type=origin_type,
            source_type=scope.source_type,
            source_id=scope.source_id or scope.caller_app_id or scope.actor_id,
            memory_type=command.memory_type,
            layer=command.layer,
            summary=final_summary,
            details=final_details,
            conditions=final_conditions,
            evidence_refs=merged_evidence,
            metadata=metadata,
            algorithm_version=SDK_ALGORITHM_VERSION,
            supersede_memory_id=supersede_memory_id,
            supersede_invalid_reason=InvalidReason.UPDATED.value,
            silent_rebind_derived=silent_rebind_derived,
            update_mode=update_mode,
            action_label=action,
        )
        return created, supersede_memory_id

    @staticmethod
    def _resolve_write_origin(scope: MemoryScope, command: WriteMemoryCommand) -> str:
        """按写入链路区分业务产生来源（自动抽取 / 接口写入 / 用户写入）。"""
        if command.is_auto_extract:
            return MemoryOrigin.AUTO_EXTRACT.value
        if scope.source_type in (SourceType.OPENAPI, SourceType.MCP, SourceType.HOOK):
            return MemoryOrigin.API_WRITE.value
        return MemoryOrigin.USER_WRITE.value

    def _prepare_candidate(
        self, command: WriteMemoryCommand, *, strict_team: bool = False
    ) -> tuple[MemoryDraft, str, dict, tuple[dict[str, str], ...]] | None:
        redacted_summary = self._redactor.redact(command.summary, strict_team=strict_team)
        if redacted_summary.dropped or not redacted_summary.text.strip():
            return None
        redacted_details = self._redactor.redact(command.details, strict_team=strict_team)
        redacted_conditions = self._redactor.redact(command.conditions, strict_team=strict_team)

        metadata = dict(command.metadata)
        redaction_hits = sorted(set(redacted_summary.hits + redacted_details.hits + redacted_conditions.hits))
        if redaction_hits:
            metadata["redaction_hits"] = redaction_hits

        summary = redacted_summary.text.strip()
        raw_details = normalize_details(redacted_details.text)
        details = raw_details if command.memory_type == MemoryType.FACT else ""
        conditions = redacted_conditions.text.strip()[:400] if command.memory_type == MemoryType.EXPERIENCE else ""
        evidence_refs = merge_evidence_refs(command.evidence_refs)

        try:
            if command.layer == MemoryLayer.SOURCE:
                (sdk_draft,) = self._ingestion_sdk.prepare_write(
                    summary,
                    memory_type=str(command.memory_type),
                    details=details or None,
                    conditions=conditions or None,
                )
            else:
                sdk_draft = to_sdk_memory_draft(
                    layer=str(command.layer),
                    memory_type=str(command.memory_type),
                    content=summary,
                    details=details,
                    conditions=conditions,
                )
        except InvalidInputError as exc:
            raise ValidationError(str(exc)) from exc
        return sdk_draft, raw_details, metadata, evidence_refs

    def update_record_content(
        self,
        scope: MemoryScope,
        *,
        memory_id: str,
        summary: str | None = None,
        details: str | None = None,
        conditions: str | None = None,
    ) -> MemoryItem:
        """人工修订记忆正文（写时新建并加锁防 TOCTOU，团队记忆仅允许授权管理员修订）。"""
        scope.require_scope("memory:write")
        assert_edit_has_changes(summary=summary, details=details, conditions=conditions)
        record = self._reader.get_active_record(tenant_id=scope.tenant_id, memory_id=memory_id)
        if record is None:
            raise MemoryNotFoundError("记忆不存在或无权访问")
        assert_can_mutate_record(record, scope)

        with self._owner_lock.acquire_owner_lock(owner_key=record.scope_key):
            latest = self._reader.get_active_record(tenant_id=scope.tenant_id, memory_id=memory_id)
            if latest is None:
                raise MemoryNotFoundError("记忆不存在或无权访问")
            assert_can_mutate_record(latest, scope)
            result_item, old_item = apply_content_update(
                writer=self._writer,
                redactor=self._redactor,
                scope=scope,
                record=latest,
                summary=summary,
                details=details,
                conditions=conditions,
                event_type=EventType.UPDATED.value,
            )

        dispatch_post_write(
            reader=self._reader,
            projector=self._projector,
            dispatcher=self._dispatcher,
            tenant_id=scope.tenant_id,
            created=result_item,
            retired_ids=[old_item.memory_id],
        )
        return result_item

    def merge_memories(
        self,
        scope: MemoryScope,
        *,
        memory_ids: list[str],
        reason: str = "",
        preview: bool = False,
    ) -> MergeMemoryOutcome:
        """安全合并同作用域同类型多条活跃记忆（支持 preview 两步确认）。"""
        scope.require_scope("memory:write")
        dedup_ids, ordered = self._validate_merge_sources(scope, memory_ids=memory_ids)
        first = ordered[0]

        invoker = self._llm_factory.make_invoker(
            tenant_id=scope.tenant_id, actor_id=scope.actor_id, caller_app_id=scope.caller_app_id
        )
        draft = self._run_sdk_merge(ordered=ordered, invoker=invoker)
        if draft is None or not draft.summary.strip():
            return MergeMemoryOutcome(
                merge_assessment="block",
                warnings=("算法未产出有效合并草稿",),
                merged_record=None,
                source_memory_ids=tuple(dedup_ids),
                catalog_rebuild_scheduled=False,
            )

        strict_team = first.is_team
        redacted_summary = self._redactor.redact(draft.summary, strict_team=strict_team)
        if redacted_summary.dropped or not redacted_summary.text.strip():
            raise ValidationError("合并后的记忆正文为空或命中私密块规则")
        redacted_details = self._redactor.redact(draft.details, strict_team=strict_team)
        redacted_conditions = self._redactor.redact(draft.conditions, strict_team=strict_team)
        consumed_ids = list(draft.from_refs) if draft.from_refs else list(dedup_ids)
        clean_draft = MergeMemoryDraft(
            memory_type=draft.memory_type,
            summary=redacted_summary.text.strip(),
            details=normalize_details(redacted_details.text) if draft.memory_type == MemoryType.FACT else "",
            conditions=redacted_conditions.text.strip()[:400] if draft.memory_type == MemoryType.EXPERIENCE else "",
            from_refs=tuple(consumed_ids),
        )
        if preview:
            return MergeMemoryOutcome(
                merge_assessment="safe",
                warnings=(),
                merged_record=None,
                source_memory_ids=tuple(consumed_ids),
                catalog_rebuild_scheduled=False,
                preview_draft=clean_draft,
            )

        merge_meta: dict[str, object] = {"merge_assessment": "safe", "merge_reason": reason}
        consumed_recs = [rec for rec in ordered if rec.memory_id in set(consumed_ids)]

        with self._owner_lock.acquire_owner_lock(owner_key=first.scope_key):
            latest_active = self._reader.get_active_by_ids(tenant_id=scope.tenant_id, memory_ids=consumed_ids)
            if len(latest_active) != len(consumed_ids):
                raise ConflictError("部分待合并记忆已发生并发变更或失效，请刷新后重试")

            created = self._writer.create_record(
                tenant_id=scope.tenant_id,
                namespace=first.namespace,
                user_id=first.user_id,
                scope_key=first.scope_key,
                actor_id=scope.actor_id,
                origin_type=MemoryOrigin.TEAM_WRITE.value if first.is_team else MemoryOrigin.USER_WRITE.value,
                source_type=scope.source_type,
                source_id=scope.source_id or scope.caller_app_id or scope.actor_id,
                memory_type=clean_draft.memory_type,
                layer=MemoryLayer.SOURCE,
                summary=clean_draft.summary,
                details=clean_draft.details,
                conditions=clean_draft.conditions,
                evidence_refs=list(merge_evidence_refs(*(rec.evidence_refs for rec in consumed_recs))),
                user_edited=True,
                metadata=merge_meta,
                algorithm_version=SDK_ALGORITHM_VERSION,
                supersede_memory_ids=consumed_ids,
                supersede_invalid_reason=InvalidReason.MERGED.value,
                action_label="MERGE",
            )

        catalog_scheduled = dispatch_post_write(
            reader=self._reader,
            projector=self._projector,
            dispatcher=self._dispatcher,
            tenant_id=scope.tenant_id,
            created=created,
            retired_ids=consumed_ids,
        )
        return MergeMemoryOutcome(
            merge_assessment="safe",
            warnings=(),
            merged_record=created,
            source_memory_ids=tuple(consumed_ids),
            catalog_rebuild_scheduled=catalog_scheduled,
            preview_draft=clean_draft,
        )

    def _run_sdk_merge(self, *, ordered: list[MemoryItem], invoker: Any) -> MergeMemoryDraft | None:
        first = ordered[0]
        result = self._derivation_sdk.derive_manually(
            [to_sdk_memory_input(rec) for rec in ordered],
            llm=invoker,
            invalidate_sources=True,
            allowed_merge_types=(str(first.memory_type),),
            now=self._clock(),
        )
        if not result.drafts:
            return None
        merged = result.drafts[0]
        return MergeMemoryDraft(
            memory_type=merged.memory_type.value,
            summary=merged.content,
            details=merged.details or "",
            conditions=merged.conditions or "",
            from_refs=merged.from_refs,
        )

    def _validate_merge_sources(
        self, scope: MemoryScope, *, memory_ids: list[str]
    ) -> tuple[list[str], list[MemoryItem]]:
        dedup_ids = list(dict.fromkeys(mid.strip() for mid in memory_ids if isinstance(mid, str) and mid.strip()))
        if not (2 <= len(dedup_ids) <= 20):
            raise ValidationError("合并操作需要选择 2 到 20 条不同的活跃记忆")
        records = self._reader.get_active_by_ids(tenant_id=scope.tenant_id, memory_ids=dedup_ids)
        rec_map = {rec.memory_id: rec for rec in records}
        if len(rec_map) != len(dedup_ids):
            raise MemoryNotFoundError("待合并记忆中存在不存在或已失效的条目")
        ordered = [rec_map[mid] for mid in dedup_ids]
        for rec in ordered:
            assert_can_mutate_record(rec, scope)
        if len({rec.scope_key for rec in ordered}) != 1:
            raise ValidationError("禁止跨作用域合并记忆，请仅选择同一作用域内的条目")
        if len({rec.memory_type for rec in ordered}) != 1:
            raise ValidationError("合并要求全部记忆具有相同的记忆类型（user_profile / fact / experience）")
        if len({rec.layer for rec in ordered}) != 1:
            raise ValidationError("合并要求全部记忆具有相同的记忆层级（source 或 derived）")
        return dedup_ids, ordered

    def forget_record(self, scope: MemoryScope, *, memory_id: str) -> dict:
        """遗忘个人可写作用域内的指定记忆（团队记忆在运行态禁止通过本入口删除）。"""
        scope.require_scope("memory:write")
        record = self._reader.get_active_record(tenant_id=scope.tenant_id, memory_id=memory_id)
        if record is None:
            raise MemoryNotFoundError("记忆不存在或无权访问")
        if record.is_team:
            raise RecordReadOnlyError("团队共享记忆需通过专用团队管理接口删除")
        assert_can_mutate_record(record, scope)
        return self._execute_forget(scope, record=record)

    def forget_team_memory(self, scope: MemoryScope, *, memory_id: str) -> dict:
        """删除已授权命名空间的团队共享记忆。"""
        scope.require_scope("memory:write")
        if not scope.writable_team_scope_keys:
            raise PermissionDeniedError("当前调用方无团队共享记忆删除权限")
        record = self._reader.get_active_record(tenant_id=scope.tenant_id, memory_id=memory_id)
        if record is None or record.scope_key not in scope.writable_team_scope_keys:
            raise MemoryNotFoundError("团队共享记忆不存在或无权访问")
        return self._execute_forget(scope, record=record)

    def _execute_forget(self, scope: MemoryScope, *, record: MemoryItem) -> dict:
        with self._owner_lock.acquire_owner_lock(owner_key=record.scope_key):
            updated = self._writer.mark_record_inactive(
                tenant_id=scope.tenant_id,
                memory_id=record.memory_id,
                invalid_reason=InvalidReason.DELETED,
                event_type=EventType.FORGOTTEN,
                actor_id=scope.actor_id,
            )
        if updated is None:
            raise MemoryNotFoundError("记忆不存在或已失效")

        self._projector.schedule_projection(tenant_id=scope.tenant_id, memory_id=record.memory_id)
        schedule_scope_drain(
            self._dispatcher,
            tenant_id=scope.tenant_id,
            scope_key=updated.scope_key,
        )
        schedule_downstream_scopes(
            self._reader,
            self._dispatcher,
            tenant_id=scope.tenant_id,
            retired_ids=[record.memory_id],
            exclude_scope_keys={updated.scope_key},
        )
        return {"memory_id": record.memory_id, "status": updated.status}

    def record_citation(self, scope: MemoryScope, *, memory_id: str) -> MemoryItem:
        """记录被回答有效采纳的正反馈引用（仅对当前可读记忆生效）。"""
        scope.require_scope("memory:read")
        record = self._reader.get_active_record(tenant_id=scope.tenant_id, memory_id=memory_id)
        if record is None or not is_record_readable(record, scope):
            raise MemoryNotFoundError("记忆不存在或无权访问")
        updated = self._writer.increment_citation_count(
            tenant_id=scope.tenant_id, memory_id=memory_id, cited_at=self._clock()
        )
        if updated is None:
            raise MemoryNotFoundError("记忆不存在或已失效")
        return updated
