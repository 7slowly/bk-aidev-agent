"""持久化协议。单次写入的版本、关系、待办和幂等回执必须原子提交。"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Any, Protocol, TypeVar

from aidev_memory_engine.domain.delivery import AppliedWrite, WriteTicket
from aidev_memory_engine.domain.derivation import DerivedVersion
from aidev_memory_engine.domain.enums import DeriveMode, InvalidReason, MemoryOrigin
from aidev_memory_engine.domain.models import (
    BehaviorRecord,
    BufferAppendResult,
    CatalogSnapshot,
    MemoryEventRecord,
    MemoryItem,
    MemoryRelationEdge,
    ScopeMaintenanceState,
    SessionBatch,
    SessionContextMeta,
    WriteMemoryCommand,
)

_T = TypeVar("_T")


class RecordReader(Protocol):
    def list_active_profiles_by_scope_keys(self, *, scope_keys: list[str], limit: int) -> list[MemoryItem]: ...

    def list_active_by_scope_key(self, *, scope_key: str) -> list[MemoryItem]: ...

    def list_records_by_scope_keys(
        self,
        *,
        scope_keys: list[str],
        memory_types: list[str] | None = None,
        layers: list[str] | None = None,
        include_inactive: bool = False,
        limit: int = 100,
    ) -> list[MemoryItem]: ...

    def count_derived_sources_by_memory_ids(self, *, tenant_id: str, memory_ids: list[str]) -> dict[str, int]: ...

    def get_active_by_ids(self, *, tenant_id: str, memory_ids: list[str]) -> list[MemoryItem]: ...

    def get_records_any_status_by_ids(self, *, tenant_id: str, memory_ids: list[str]) -> list[MemoryItem]: ...

    def get_active_record(self, *, tenant_id: str, memory_id: str) -> MemoryItem | None: ...

    def get_record_any_status(self, *, tenant_id: str, memory_id: str) -> MemoryItem | None: ...

    def list_downstream_derived(self, *, tenant_id: str, source_memory_id: str) -> list[MemoryItem]: ...

    def list_downstream_derived_for_sources(
        self, *, tenant_id: str, source_memory_ids: list[str]
    ) -> list[MemoryItem]: ...

    def list_relations_for_memory(self, *, tenant_id: str, memory_id: str) -> list[MemoryRelationEdge]: ...

    def list_relations_for_memories(self, *, tenant_id: str, memory_ids: list[str]) -> list[MemoryRelationEdge]: ...

    def list_record_events(self, *, tenant_id: str, memory_id: str, limit: int = 50) -> list[MemoryEventRecord]: ...


class RecordWriter(Protocol):
    def increment_retrieval_counts(self, *, tenant_id: str, memory_ids: list[str]) -> None: ...

    def increment_citation_counts(self, *, tenant_id: str, memory_ids: list[str], cited_at: datetime) -> None: ...

    def increment_citation_count(self, *, tenant_id: str, memory_id: str, cited_at: datetime) -> MemoryItem | None: ...

    def commit_derived(self, version: DerivedVersion, *, algorithm_version: str) -> MemoryItem: ...

    def commit_manual_derivation_batch(
        self,
        *,
        versions: list[DerivedVersion],
        algorithm_version: str,
        tenant_id: str,
        actor_id: str,
        invalidate_source_ids: list[str] | None = None,
    ) -> tuple[list[MemoryItem], list[str]]: ...

    def create_record(
        self,
        *,
        tenant_id: str,
        namespace: str,
        user_id: str,
        actor_id: str,
        source_type: str,
        source_id: str,
        memory_type: str,
        layer: str,
        summary: str,
        details: str,
        metadata: dict[str, Any],
        algorithm_version: str,
        scope_key: str = "",
        origin_type: str = MemoryOrigin.USER_WRITE.value,
        domain_name: str = "",
        topic_name: str = "",
        conditions: str = "",
        derive_mode: str = DeriveMode.NONE.value,
        evidence_refs: list[dict[str, str]] | None = None,
        user_edited: bool = False,
        supersede_memory_id: str | None = None,
        supersede_memory_ids: list[str] | None = None,
        supersede_invalid_reason: str = InvalidReason.UPDATED.value,
        silent_rebind_derived: bool = False,
        update_mode: str = "",
        action_label: str = "ADD",
        memory_id: str | None = None,
    ) -> MemoryItem: ...

    def update_record_content(
        self,
        *,
        tenant_id: str,
        memory_id: str,
        summary: str,
        details: str | None,
        actor_id: str,
        conditions: str | None = None,
        mark_user_edited: bool = True,
        event_type: str | None = None,
        origin_type: str | None = None,
    ) -> tuple[MemoryItem | None, MemoryItem | None]: ...

    def invalidate_if_sources_deleted(self, *, tenant_id: str, memory_id: str, actor_id: str) -> bool: ...

    def mark_record_inactive(
        self,
        *,
        tenant_id: str,
        memory_id: str,
        invalid_reason: str,
        event_type: str,
        actor_id: str,
        event_payload: dict[str, Any] | None = None,
        exclude_reviews: tuple[str, ...] = (),
    ) -> MemoryItem | None: ...

    def record_event(
        self,
        *,
        tenant_id: str,
        scope_key: str,
        memory_id: str,
        event_type: str,
        actor_id: str,
        payload: dict[str, Any] | None = None,
    ) -> None: ...

    def replace_derived_sources(
        self,
        *,
        tenant_id: str,
        derived_memory_id: str,
        source_memory_ids: list[str],
    ) -> None: ...

    def update_catalog_labels(
        self,
        *,
        tenant_id: str,
        labels_by_memory_id: dict[str, tuple[str, str]],
    ) -> None: ...


class GovernanceStore(Protocol):
    def get_catalogs_by_scope_keys(self, *, scope_keys: list[str]) -> list[CatalogSnapshot]: ...

    def save_catalog(
        self,
        *,
        tenant_id: str,
        namespace: str,
        user_id: str,
        tree: dict[str, Any],
        rendered_text: str,
        algorithm_version: str,
        actor_id: str,
        active_count: int,
        scope_key: str = "",
        snapshot_id: str | None = None,
    ) -> CatalogSnapshot: ...

    def get_behavior_record(self, *, tenant_id: str, memory_id: str) -> BehaviorRecord | None: ...

    def save_behavior_record(
        self,
        *,
        tenant_id: str,
        scope_key: str,
        memory_id: str,
        behavior_pattern: str | None,
        actor_id: str = "system:dream",
    ) -> BehaviorRecord: ...

    def enqueue_scope_work(
        self,
        *,
        tenant_id: str,
        namespace: str,
        user_id: str,
        scope_key: str = "",
        behavior_ids: list[str] | None = None,
        review_ids: list[str] | None = None,
        ready_source_ids: list[str] | None = None,
        catalog_dirty: bool = False,
        dream_ready_threshold: int | None = None,
    ) -> ScopeMaintenanceState: ...

    def get_scope_state(self, *, scope_key: str) -> ScopeMaintenanceState | None: ...

    def save_scope_state(
        self,
        state: ScopeMaintenanceState,
        *,
        dream_ready_threshold: int | None = None,
    ) -> ScopeMaintenanceState: ...

    def list_pending_scope_states(self, *, limit: int = 100) -> list[ScopeMaintenanceState]: ...


class ProjectionQueue(Protocol):
    def begin_projection(self, record: MemoryItem, *, expires_at: datetime) -> int | None: ...

    def finish_projection(
        self,
        record: MemoryItem,
        *,
        attempt_id: int,
        now: datetime,
        primary: bool = True,
        retry_at: datetime | None = None,
        error: str = "",
    ) -> bool: ...

    def recover_expired(self, *, now: datetime, limit: int) -> None: ...

    def list_pending_outbox_records(self, *, now: datetime, limit: int) -> list[MemoryItem]: ...


class SessionJournal(Protocol):
    def append_turn(
        self,
        *,
        session_key: str,
        turn_hash: str,
        turn_payload: dict[str, Any],
        char_length: int,
        now_ts: float | None = None,
        session_meta: SessionContextMeta | None = None,
    ) -> BufferAppendResult: ...

    def processing(self, *, session_key: str) -> AbstractContextManager[str]: ...

    def peek_batch(self, *, session_key: str, reference_window: int = 5, lease: str = "") -> SessionBatch: ...

    def checkpoint(self, batch: SessionBatch, commands: list[WriteMemoryCommand]) -> tuple[WriteMemoryCommand, ...]: ...

    def commit_batch(self, batch: SessionBatch) -> bool: ...

    def get_session_meta(self, *, session_key: str) -> SessionContextMeta | None: ...

    def claim_idle_sessions(self, *, now_ts: float | None = None, limit: int = 100) -> list[SessionContextMeta]: ...


class WriteReceipts(Protocol):
    def lookup(self, ticket: WriteTicket | None) -> AppliedWrite | None: ...

    def run_idempotent(
        self,
        ticket: WriteTicket | None,
        operation: Callable[[], tuple[_T, AppliedWrite]],
    ) -> tuple[_T | None, AppliedWrite | None]: ...
