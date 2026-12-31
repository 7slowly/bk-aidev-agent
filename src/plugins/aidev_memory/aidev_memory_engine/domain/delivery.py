"""收件标识和写入回执只表达业务语义，不依赖具体的存储实现。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass

from aidev_memory_engine.domain.models import MemoryScope, WriteMemoryCommand


def digest(*values: object) -> str:
    serialized = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(serialized.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class WriteTicket:
    key: str
    fingerprint: str

    @classmethod
    def for_command(
        cls,
        scope: MemoryScope,
        command: WriteMemoryCommand,
        *,
        target_scope_key: str = "",
    ) -> WriteTicket | None:
        if not command.idempotency_key:
            return None
        if target_scope_key:
            scope_key = target_scope_key
        elif scope.write_targets:
            scope_key = scope.resolve_write_target(command.memory_type, share_scope=command.share_scope).scope_key
        else:
            scope_key = scope.primary_target.scope_key
        key = digest(
            "extracted" if command.is_auto_extract else "explicit",
            scope.tenant_id,
            scope_key,
            scope.caller_app_id,
            scope.user_id,
            scope.actor_id,
            command.idempotency_key,
        )
        return cls(key, digest(asdict(command)))


@dataclass(frozen=True, slots=True)
class AppliedWrite:
    action: str
    memory_id: str
