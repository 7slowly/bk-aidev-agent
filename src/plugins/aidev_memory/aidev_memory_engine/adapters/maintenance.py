"""本地目录、行为和治理进度。"""

from __future__ import annotations

import json
from dataclasses import asdict, fields, replace
from datetime import datetime
from typing import Any
from uuid import uuid4

from aidev_memory_engine.domain.models import (
    BehaviorRecord,
    CatalogSnapshot,
    ScopeMaintenanceState,
    compute_scope_key,
)
from aidev_memory_engine.writing.lifecycle import Retirement, enqueue, has_pending

from .database import Database, encode, placeholders, utcnow


def _state(payload: str) -> ScopeMaintenanceState:
    data = json.loads(payload)
    data["updated_at"] = datetime.fromisoformat(data["updated_at"])
    for name in ("behavior_pending_ids", "review_pending_ids", "ready_source_ids"):
        data[name] = tuple(data[name])
    data["review_revisions"] = tuple((mid, rev) for mid, rev in data["review_revisions"])
    return ScopeMaintenanceState(**data)


class SQLiteMaintenance:
    def __init__(self, db: Database, dream_ready_threshold: int) -> None:
        self.db = db
        self.threshold = dream_ready_threshold

    def get_catalogs_by_scope_keys(self, *, scope_keys: list[str]) -> list[CatalogSnapshot]:
        catalogs = []
        for row in self.db.rows(f"SELECT data FROM catalogs WHERE scope IN ({placeholders(scope_keys)})", scope_keys):
            data = json.loads(row["data"])
            data["rebuilt_at"] = datetime.fromisoformat(data["rebuilt_at"])
            catalogs.append(CatalogSnapshot(**data))
        return catalogs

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
    ) -> CatalogSnapshot:
        key = scope_key or compute_scope_key(tenant_id, namespace, user_id)
        with self.db.transaction() as conn:
            existing = self.get_catalogs_by_scope_keys(scope_keys=[key])
            version = existing[0].catalog_version + 1 if existing else 1
            snapshot = CatalogSnapshot(
                tenant_id,
                namespace,
                user_id,
                key,
                version,
                tree,
                rendered_text,
                algorithm_version,
                utcnow(),
                snapshot_id or f"snap_{uuid4().hex}",
            )
            conn.execute("INSERT OR REPLACE INTO catalogs VALUES (?,?)", (key, encode(asdict(snapshot))))
            return snapshot

    def get_behavior_record(self, *, tenant_id: str, memory_id: str) -> BehaviorRecord | None:
        row = self.db.one("SELECT data FROM behavior WHERE tenant=? AND mid=?", (tenant_id, memory_id))
        if not row:
            return None
        data = json.loads(row["data"])
        data["updated_at"] = datetime.fromisoformat(data["updated_at"])
        return BehaviorRecord(**data)

    def save_behavior_record(
        self,
        *,
        tenant_id: str,
        scope_key: str,
        memory_id: str,
        behavior_pattern: str | None,
        actor_id: str = "system:dream",
    ) -> BehaviorRecord:
        behavior = BehaviorRecord(tenant_id, scope_key, memory_id, behavior_pattern, utcnow())
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO behavior VALUES (?,?,?)", (tenant_id, memory_id, encode(asdict(behavior)))
            )
        return behavior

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
    ) -> ScopeMaintenanceState:
        key = scope_key or compute_scope_key(tenant_id, namespace, user_id)
        with self.db.transaction():
            current = self.get_scope_state(scope_key=key) or ScopeMaintenanceState(tenant_id, namespace, user_id, key)
            planned = enqueue(
                current,
                behavior_ids=behavior_ids,
                review_ids=review_ids,
                ready_source_ids=ready_source_ids,
                catalog_dirty=catalog_dirty,
            )
            return self._persist(planned, dream_ready_threshold)

    def enqueue_retirements(self, changes: dict[str, Retirement]) -> None:
        with self.db.transaction():
            current = self.db.rows(
                f"SELECT scope,data FROM maintenance WHERE scope IN ({placeholders(list(changes))})", list(changes)
            )
            states = {row["scope"]: _state(row["data"]) for row in current}
            for key, change in changes.items():
                state = states.get(key) or ScopeMaintenanceState(
                    change.tenant_id, change.namespace, change.user_id, key
                )
                self._persist(change.apply(state), None)

    def get_scope_state(self, *, scope_key: str) -> ScopeMaintenanceState | None:
        row = self.db.one("SELECT data FROM maintenance WHERE scope=?", (scope_key,))
        return _state(row["data"]) if row else None

    def save_scope_state(
        self,
        state: ScopeMaintenanceState,
        *,
        dream_ready_threshold: int | None = None,
    ) -> ScopeMaintenanceState:
        with self.db.transaction():
            current = self.get_scope_state(scope_key=state.scope_key)
            if current and current.work_revision != state.work_revision:
                return current
            return self._persist(state, dream_ready_threshold)

    def _persist(self, state: ScopeMaintenanceState, threshold: int | None) -> ScopeMaintenanceState:
        now = utcnow()
        pending_ids = set(state.review_pending_ids)
        revisions = tuple((mid, rev) for mid, rev in state.review_revisions if mid in pending_ids)
        state = replace(state, updated_at=now, work_revision=state.work_revision + 1, review_revisions=revisions)
        pending = has_pending(state, threshold if threshold is not None else self.threshold)
        # 进度只包含标量和不可变元组，序列化时无需逐条深拷贝。
        payload = encode({field.name: getattr(state, field.name) for field in fields(state)})
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO maintenance VALUES (?,?,?,?)",
                (state.scope_key, pending, now.timestamp(), payload),
            )
        return state

    def list_pending_scope_states(self, *, limit: int = 100) -> list[ScopeMaintenanceState]:
        rows = self.db.rows("SELECT data FROM maintenance WHERE pending=1 ORDER BY updated LIMIT ?", (limit,))
        return [_state(row["data"]) for row in rows]
