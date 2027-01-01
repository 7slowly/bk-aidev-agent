"""本地记录、来源和审计信息的批量读侧。"""

from __future__ import annotations

import json
from datetime import datetime

from aidev_memory_engine.domain.enums import MemoryLayer, MemoryType, RelationType
from aidev_memory_engine.domain.models import MemoryEventRecord, MemoryItem, MemoryRelationEdge

from .database import Database, placeholders, record


class SQLiteReader:
    def __init__(self, db: Database) -> None:
        self.db = db

    def list_active_profiles_by_scope_keys(self, *, scope_keys: list[str], limit: int) -> list[MemoryItem]:
        rows = self.db.rows(
            f"SELECT * FROM records WHERE scope IN ({placeholders(scope_keys)}) AND active=1 "
            "AND json_extract(data,'$.memory_type')=? "
            "ORDER BY json_extract(data,'$.citation_count') DESC, json_extract(data,'$.updated_at') DESC LIMIT ?",
            (*scope_keys, MemoryType.USER_PROFILE, limit),
        )
        return [record(row) for row in rows]

    def list_active_by_scope_key(self, *, scope_key: str) -> list[MemoryItem]:
        return self.list_records_by_scope_keys(scope_keys=[scope_key], limit=-1)

    def list_records_by_scope_keys(
        self,
        *,
        scope_keys: list[str],
        memory_types: list[str] | None = None,
        layers: list[str] | None = None,
        include_inactive: bool = False,
        limit: int = 100,
    ) -> list[MemoryItem]:
        if not scope_keys:
            return []
        terms = [f"scope IN ({placeholders(scope_keys)})"]
        params = [*scope_keys]
        if not include_inactive:
            terms.append("active=1")
        for name, values in (("memory_type", memory_types), ("layer", layers)):
            if values:
                terms.append(f"json_extract(data,'$.{name}') IN ({placeholders(values)})")
                params.extend(values)
        rows = self.db.rows(
            f"SELECT * FROM records WHERE {' AND '.join(terms)} "
            "ORDER BY json_extract(data,'$.updated_at') DESC, id DESC LIMIT ?",
            (*params, limit),
        )
        return [record(row) for row in rows]

    def count_derived_sources_by_memory_ids(self, *, tenant_id: str, memory_ids: list[str]) -> dict[str, int]:
        rows = self.db.rows(
            f"SELECT src, COUNT(*) FROM relations WHERE tenant=? AND kind=? AND src IN ({placeholders(memory_ids)}) GROUP BY src",
            (tenant_id, RelationType.DERIVED_FROM, *memory_ids),
        )
        return dict(rows)

    def get_active_by_ids(self, *, tenant_id: str, memory_ids: list[str]) -> list[MemoryItem]:
        items = self.get_records_any_status_by_ids(tenant_id=tenant_id, memory_ids=memory_ids)
        return [item for item in items if item.is_active]

    def get_records_any_status_by_ids(self, *, tenant_id: str, memory_ids: list[str]) -> list[MemoryItem]:
        if not memory_ids:
            return []
        return [
            record(row)
            for row in self.db.rows(
                f"SELECT * FROM records WHERE tenant=? AND mid IN ({placeholders(memory_ids)})",
                (tenant_id, *memory_ids),
            )
        ]

    def get_active_record(self, *, tenant_id: str, memory_id: str) -> MemoryItem | None:
        item = self.get_record_any_status(tenant_id=tenant_id, memory_id=memory_id)
        return item if item and item.is_active else None

    def get_record_any_status(self, *, tenant_id: str, memory_id: str) -> MemoryItem | None:
        row = self.db.one("SELECT * FROM records WHERE tenant=? AND mid=?", (tenant_id, memory_id))
        return record(row) if row else None

    def list_downstream_derived(self, *, tenant_id: str, source_memory_id: str) -> list[MemoryItem]:
        return self.list_downstream_derived_for_sources(tenant_id=tenant_id, source_memory_ids=[source_memory_id])

    def list_downstream_derived_for_sources(self, *, tenant_id: str, source_memory_ids: list[str]) -> list[MemoryItem]:
        rows = self.db.rows(
            "SELECT * FROM records WHERE tenant=? AND active=1 AND json_extract(data,'$.layer')=? AND mid IN "
            f"(SELECT src FROM relations WHERE tenant=? AND kind=? AND dst IN ({placeholders(source_memory_ids)}))",
            (tenant_id, MemoryLayer.DERIVED, tenant_id, RelationType.DERIVED_FROM, *source_memory_ids),
        )
        return [record(row) for row in rows]

    def list_relations_for_memory(self, *, tenant_id: str, memory_id: str) -> list[MemoryRelationEdge]:
        return self.list_relations_for_memories(tenant_id=tenant_id, memory_ids=[memory_id])

    def list_relations_for_memories(self, *, tenant_id: str, memory_ids: list[str]) -> list[MemoryRelationEdge]:
        keys = placeholders(memory_ids)
        rows = self.db.rows(
            f"SELECT src,dst,kind,metadata FROM relations WHERE tenant=? AND (src IN ({keys}) OR dst IN ({keys})) ORDER BY rowid",
            (tenant_id, *memory_ids, *memory_ids),
        )
        return [MemoryRelationEdge(src, dst, kind, json.loads(meta)) for src, dst, kind, meta in rows]

    def list_record_events(self, *, tenant_id: str, memory_id: str, limit: int = 50) -> list[MemoryEventRecord]:
        rows = self.db.rows(
            "SELECT id,data FROM events WHERE tenant=? AND mid=? ORDER BY id DESC LIMIT ?",
            (tenant_id, memory_id, limit),
        )
        events = []
        for event_id, payload in rows:
            data = json.loads(payload)
            data["created_at"] = datetime.fromisoformat(data["created_at"])
            events.append(MemoryEventRecord(id=event_id, **data))
        return events
