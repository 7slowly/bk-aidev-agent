# -*- coding: utf-8 -*-
"""纯领域实体与值对象：落实纯三维坐标 (tenant_id, namespace, user_id) 与单一 64B scope_key。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from types import MappingProxyType
from typing import Any

from .enums import (
    DeriveMode,
    IndexKind,
    MemoryLayer,
    MemoryOrigin,
    MemoryStatus,
    MemoryType,
    SourceType,
)
from .exceptions import PermissionDeniedError, ValidationError

DEFAULT_APP_ID = "default"
MAX_READ_SCOPES = 16
MAX_DETAILS_CHARS = 20_000

_VALID_SHARE_SCOPES = frozenset({"", "auto", "local", "shared"})


def normalize_details(text: str) -> str:
    """脱敏后的详情按写入契约校验。超限必须明确失败，避免静默保存半段原文。"""
    value = text.strip()
    if len(value) > MAX_DETAILS_CHARS:
        raise ValidationError(f"记忆详情不能超过 {MAX_DETAILS_CHARS} 个字符")
    return value


def compute_scope_key(tenant_id: str, namespace: str, user_id: str = "") -> str:
    """对规范化的三维坐标生成固定长度的作用域标识。"""
    canonical = json.dumps(
        [str(tenant_id).strip(), str(namespace).strip(), str(user_id).strip()],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def merge_evidence_refs(*ref_lists: Any) -> tuple[dict[str, str], ...]:
    """按首次出现顺序保序去重合并原始会话证据引用。"""
    seen: set[tuple[str, str]] = set()
    merged: list[dict[str, str]] = []
    for refs in ref_lists:
        if not refs:
            continue
        for item in refs:
            if not isinstance(item, dict):
                continue
            sid = str(item.get("session_id", "")).strip()
            mid = str(item.get("message_id", "")).strip()
            if not sid or not mid:
                continue
            key = (sid, mid)
            if key not in seen:
                seen.add(key)
                merged.append({"session_id": sid, "message_id": mid})
    return tuple(merged)


@dataclass(frozen=True)
class ScopedTarget:
    """单个三维坐标物理作用域值对象（user_id == '' 严格表示该 namespace 的团队共享记忆）。"""

    tenant_id: str
    namespace: str
    user_id: str
    scope_key: str
    role: str = "personal"
    label: str = ""
    node_prefix: str = ""
    local_only: bool = False

    def __post_init__(self) -> None:
        tenant = str(self.tenant_id or "").strip()
        ns = str(self.namespace or "").strip()
        uid = str(self.user_id or "").strip()
        if not tenant:
            raise ValueError("tenant_id 不能为空")
        if not ns:
            raise ValueError("namespace 不能为空")
        expected_key = compute_scope_key(tenant, ns, uid)
        object.__setattr__(self, "tenant_id", tenant)
        object.__setattr__(self, "namespace", ns)
        object.__setattr__(self, "user_id", uid)
        if self.scope_key and self.scope_key != expected_key:
            raise ValueError("作用域标识与坐标不一致")
        object.__setattr__(self, "scope_key", expected_key)
        if not self.label:
            object.__setattr__(self, "label", "团队记忆" if self.is_team else "个人记忆")
        if not self.node_prefix:
            object.__setattr__(self, "node_prefix", "team" if self.is_team else "personal")

    @classmethod
    def of(
        cls,
        *,
        tenant_id: str,
        namespace: str,
        user_id: str = "",
        role: str = "personal",
        label: str = "",
        node_prefix: str = "",
        local_only: bool = False,
    ) -> ScopedTarget:
        return cls(
            tenant_id=tenant_id,
            namespace=namespace,
            user_id=user_id,
            scope_key=compute_scope_key(tenant_id, namespace, user_id),
            role=role,
            label=label,
            node_prefix=node_prefix,
            local_only=local_only,
        )

    @property
    def is_team(self) -> bool:
        """是否属于团队共享记忆层（user_id 为空串）。"""
        return self.user_id == ""

    def to_payload(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "namespace": self.namespace,
            "user_id": self.user_id,
            "scope_key": self.scope_key,
            "role": self.role,
            "label": self.label,
            "node_prefix": self.node_prefix,
            "local_only": self.local_only,
        }

    @classmethod
    def from_payload(cls, data: dict[str, Any]) -> ScopedTarget:
        return cls.of(
            tenant_id=str(data.get("tenant_id") or ""),
            namespace=str(data.get("namespace") or ""),
            user_id=str(data.get("user_id") or ""),
            role=str(data.get("role") or "personal"),
            label=str(data.get("label") or ""),
            node_prefix=str(data.get("node_prefix") or ""),
            local_only=bool(data.get("local_only", False)),
        )


@dataclass(frozen=True)
class MemoryScope:
    """调用方提供的可读范围、个人写入路由和显式团队授权。"""

    tenant_id: str
    actor_id: str
    caller_app_id: str = DEFAULT_APP_ID
    user_id: str = ""
    read_scopes: tuple[ScopedTarget, ...] = ()
    write_targets: Mapping[str, ScopedTarget] = field(default_factory=dict)
    team_write_targets: tuple[ScopedTarget, ...] = ()
    team_append_only: bool = False
    allow_auto_write: bool = True
    extraction_guidance: str = ""
    source_type: str = SourceType.AGENT.value
    source_id: str = ""
    scopes: tuple[str, ...] = ("memory:read", "memory:write")

    def __post_init__(self) -> None:
        tenant = str(self.tenant_id or "").strip()
        if not tenant:
            raise ValueError("tenant_id 不能为空")
        object.__setattr__(self, "tenant_id", tenant)
        object.__setattr__(self, "caller_app_id", str(self.caller_app_id or "").strip() or DEFAULT_APP_ID)
        object.__setattr__(self, "user_id", str(self.user_id or "").strip())

        object.__setattr__(self, "scopes", tuple(self.scopes))

        dedup_read: list[ScopedTarget] = []
        seen_read: set[str] = set()
        for target in self.read_scopes:
            if target.tenant_id != tenant:
                raise ValueError("read_scopes 中所有目标必须属于同一 tenant_id")
            if not target.is_team and target.user_id != self.user_id:
                raise ValueError("个人读取目标必须属于当前用户")
            if target.scope_key not in seen_read:
                seen_read.add(target.scope_key)
                dedup_read.append(target)
        if len(dedup_read) > MAX_READ_SCOPES:
            raise ValueError(f"单次可读作用域数量不能超过 {MAX_READ_SCOPES} 个")
        object.__setattr__(self, "read_scopes", tuple(dedup_read))

        # 自动学习和个人写入共用同一份不可变的授权范围。
        clean_write: dict[str, ScopedTarget] = {}
        for key, target in dict(self.write_targets or {}).items():
            if target.tenant_id != tenant:
                raise ValueError("write_targets 中目标必须属于同一 tenant_id")
            if target.is_team:
                raise ValueError("普通写目标严禁指向团队共享层（user_id 不能为空）")
            if target.user_id != self.user_id:
                raise ValueError("个人写入目标必须属于当前用户")
            clean_write[str(key)] = target
        object.__setattr__(self, "write_targets", MappingProxyType(clean_write))

        dedup_team: list[ScopedTarget] = []
        seen_team: set[str] = set()
        for target in self.team_write_targets:
            if target.tenant_id != tenant:
                raise ValueError("team_write_targets 中目标必须属于同一 tenant_id")
            if not target.is_team:
                raise ValueError("team_write_targets 仅允许包含团队共享目标（user_id 必须为空串）")
            if target.scope_key not in seen_team:
                seen_team.add(target.scope_key)
                dedup_team.append(target)
        object.__setattr__(self, "team_write_targets", tuple(dedup_team))

        if not self.read_scopes and not self.write_targets and not self.team_write_targets:
            raise ValueError("MemoryScope 至少需要包含一个有效作用域目标")

    @property
    def read_scope_keys(self) -> tuple[str, ...]:
        return tuple(target.scope_key for target in self.read_scopes)

    @property
    def read_scope_map(self) -> dict[str, ScopedTarget]:
        return {target.scope_key: target for target in self.read_scopes}

    @property
    def writable_personal_scope_keys(self) -> frozenset[str]:
        return frozenset(target.scope_key for target in self.write_targets.values())

    @property
    def writable_team_scope_keys(self) -> frozenset[str]:
        if self.team_append_only:
            return frozenset()
        return frozenset(target.scope_key for target in self.team_write_targets)

    @property
    def primary_target(self) -> ScopedTarget:
        """默认个人写目标。会话、手动派生和个人治理只能使用可写的个人范围。"""
        if "default" in self.write_targets:
            return self.write_targets["default"]
        if self.write_targets:
            return next(iter(self.write_targets.values()))
        raise PermissionDeniedError("当前作用域缺少个人记忆写入目标")

    @property
    def _local_target(self) -> ScopedTarget | None:
        target = self.write_targets.get("local")
        return target if target and target.local_only else None

    @property
    def session_scope_key(self) -> str:
        """同一用户共享画像时，仍可单独隔离会话和消息去重。"""
        target = self._local_target or self.primary_target
        return compute_scope_key(self.tenant_id, self.caller_app_id, target.scope_key)

    @property
    def profile_scope_keys(self) -> list[str]:
        return [t.scope_key for t in self.read_scopes if not t.is_team and not t.local_only]

    def resolve_derivation_target(
        self, sources: list[MemoryItem], drafts: tuple[DeriveMemoryDraft, ...]
    ) -> ScopedTarget:
        """派生只能写回全部来源所属的同一可写范围。"""
        if not sources:
            raise PermissionDeniedError("缺少可写的派生来源")
        keys = {item.scope_key for item in sources}
        local = self._local_target
        if local and local.scope_key in keys and keys <= self.writable_personal_scope_keys:
            if any(d.memory_type == MemoryType.USER_PROFILE for d in drafts):
                raise ValidationError("局部资料不能生成共享画像")
            return local
        if len(keys) != 1:
            raise ValidationError("派生来源必须属于同一作用域")
        for target in (*self.write_targets.values(), *self.team_write_targets):
            if target.is_team and self.team_append_only:
                continue
            if target.scope_key == sources[0].scope_key:
                return target
        raise PermissionDeniedError("无权在来源作用域中派生记忆")

    def resolve_write_target(self, memory_type: str, *, share_scope: str = "auto") -> ScopedTarget:
        """按记忆类型与显式共享层级路由普通个人写落点（严禁落团队层）。"""
        clean_share = str(share_scope or "auto").strip().lower()
        if clean_share not in _VALID_SHARE_SCOPES:
            raise ValidationError(f"不支持的个人共享范围：{share_scope}（仅允许 auto / local / shared）")
        if clean_share == "shared":
            target = self.write_targets.get("shared")
            if target is None or target.is_team:
                raise PermissionDeniedError("当前作用域未开启共享写入")
            return target
        if clean_share == "local":
            target = self.write_targets.get("local") or self.write_targets.get("default")
            if self._local_target and memory_type == MemoryType.USER_PROFILE:
                raise ValidationError("局部信息请保存为事实或经验，不能写入共享画像")
        else:
            target = self.write_targets.get(memory_type) or self.write_targets.get("default")
        if target is None or target.is_team:
            raise PermissionDeniedError("当前作用域缺少可用的个人记忆写入目标")
        return target

    def resolve_team_write_target(self, namespace: str = "") -> ScopedTarget:
        """解析管理员/应用服务端显式团队写入目标（强制 user_id == ''）。"""
        if not self.team_write_targets:
            raise PermissionDeniedError("当前凭证未获得团队共享记忆写入权限")
        clean_ns = str(namespace or "").strip()
        if not clean_ns:
            if len(self.team_write_targets) != 1:
                raise ValidationError("存在多个可写团队，请指定目标命名空间")
            return self.team_write_targets[0]
        for target in self.team_write_targets:
            if target.namespace == clean_ns:
                return target
        raise PermissionDeniedError(f"无权写入命名空间 {clean_ns} 的团队共享记忆")

    def priority_rank(self, scope_key: str) -> int:
        """返回多作用域同分破平优先级（数字越小越优先，与 read_scopes 顺序一致）。"""
        for idx, target in enumerate(self.read_scopes):
            if target.scope_key == scope_key:
                return idx
        return len(self.read_scopes) + 1

    def label_for(self, scope_key: str) -> str:
        """返回面向模型展示的透明来源标签。"""
        target = self.read_scope_map.get(scope_key)
        return target.label if target is not None else "记忆"

    def require_scope(self, scope: str) -> None:
        """校验调用凭证是否具备指定动作权限。"""
        if "*" in self.scopes or scope in self.scopes:
            return
        raise PermissionDeniedError(f"当前凭证缺少权限范围：{scope}")


@dataclass(frozen=True)
class MemoryItem:
    """领域层不可变记忆主实体快照（纯三维坐标 + 定长 64B scope_key）。"""

    id: int
    tenant_id: str
    namespace: str
    user_id: str
    scope_key: str
    memory_id: str
    source_type: str
    source_id: str
    memory_type: str
    layer: str
    user_edited: bool
    summary: str
    details: str
    metadata: dict[str, Any]
    status: str
    invalid_reason: str
    revision: int
    algorithm_version: str
    retrieval_count: int
    citation_count: int
    last_cited_at: datetime | None
    index_pending: bool
    index_generation: int
    created_at: datetime
    updated_at: datetime
    domain_name: str = ""
    topic_name: str = ""
    origin_type: str = MemoryOrigin.USER_WRITE.value
    conditions: str = ""
    derive_mode: str = DeriveMode.NONE.value
    evidence_refs: tuple[dict[str, str], ...] = ()
    derived_source_count: int = 0

    @property
    def partition_key(self) -> str:
        """全栈唯一 64B 物理隔离键。"""
        return self.scope_key or compute_scope_key(self.tenant_id, self.namespace, self.user_id)

    @property
    def is_team(self) -> bool:
        """是否属于团队共享记忆层。"""
        return self.user_id == ""

    @property
    def is_active(self) -> bool:
        return self.status == MemoryStatus.ACTIVE

    @property
    def embed_text(self) -> str:
        """向量化与 BM25 检索文本（经验拼接适用条件，绝不混入事实明细）。"""
        if self.memory_type == MemoryType.EXPERIENCE and self.conditions.strip():
            return f"{self.summary}\n{self.conditions.strip()}"
        return self.summary

    @property
    def has_details(self) -> bool:
        return bool(self.details.strip())


@dataclass(frozen=True)
class BehaviorRecord:
    """源记忆行为模式提取记录（用于跨域 Dream 行为碰撞聚类）。"""

    tenant_id: str
    scope_key: str
    memory_id: str
    behavior_pattern: str | None
    updated_at: datetime


@dataclass(frozen=True)
class CatalogSnapshot:
    """单作用域两层只读目录快照（按 scope_key 唯一隔离）。"""

    tenant_id: str
    namespace: str
    user_id: str
    scope_key: str
    catalog_version: int
    tree: dict[str, Any]
    rendered_text: str
    algorithm_version: str
    rebuilt_at: datetime
    snapshot_id: str = ""


@dataclass(frozen=True)
class CatalogBrowseResult:
    """受 UTF-8 字节预算控制的两级目录浏览结果（统一节点 ID 与游标分页）。"""

    snapshot_id: str | None
    level: str
    sections: list[dict[str, Any]]
    page: int
    page_size: int
    total_items: int
    has_more: bool
    next_cursor: str
    truncated: bool
    stale_snapshot: bool
    next_hint: str


@dataclass(frozen=True)
class MemoryReadResult:
    """按 ID 批量受控精读单条结果（附带透明来源标签）。"""

    memory_id: str
    namespace: str
    scope_key: str
    memory_type: str
    layer: str
    content: str
    user_id: str = ""
    details: str | None = None
    conditions: str | None = None
    truncated: bool = False
    source_label: str = ""


@dataclass(frozen=True)
class MergeMemoryDraft:
    """合并预览草稿。"""

    memory_type: str
    summary: str
    details: str = ""
    conditions: str = ""
    from_refs: tuple[str, ...] = ()


@dataclass(frozen=True)
class MergeMemoryOutcome:
    """同作用域同类型记忆合并执行结果。"""

    merge_assessment: str
    warnings: tuple[str, ...]
    merged_record: MemoryItem | None
    source_memory_ids: tuple[str, ...]
    catalog_rebuild_scheduled: bool = False
    preview_draft: MergeMemoryDraft | None = None


@dataclass(frozen=True)
class DeriveMemoryDraft:
    """手动派生候选草稿。"""

    memory_type: str
    summary: str
    conditions: str = ""
    from_refs: tuple[str, ...] = ()
    derive_mode: str = DeriveMode.IN_DOMAIN.value
    domain_name: str = ""
    topic_name: str = ""
    layer: str = MemoryLayer.DERIVED.value
    details: str = ""


@dataclass(frozen=True)
class DeriveMemoryOutcome:
    """手动派生结果。"""

    preview: bool
    source_memory_ids: tuple[str, ...]
    drafts: tuple[DeriveMemoryDraft, ...] = ()
    created_records: tuple[MemoryItem, ...] = ()
    invalidated_source_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScopeMaintenanceState:
    """单作用域后台优先级状态机持久化快照（① behavior → ② review → ③ catalog → ④ dream）。"""

    tenant_id: str
    namespace: str
    user_id: str
    scope_key: str
    work_revision: int = 0
    behavior_pending_ids: tuple[str, ...] = ()
    review_pending_ids: tuple[str, ...] = ()
    review_revisions: tuple[tuple[str, int], ...] = ()
    catalog_dirty: bool = False
    ready_source_ids: tuple[str, ...] = ()
    last_error: str = ""
    updated_at: datetime | None = None

    def review_revision_for(self, memory_id: str) -> int:
        for mid, rev in self.review_revisions:
            if mid == memory_id:
                return rev
        return 0


@dataclass(frozen=True)
class MemoryEventRecord:
    """不可变审计日志值对象。"""

    id: int
    tenant_id: str
    scope_key: str
    memory_id: str
    event_type: str
    actor_id: str
    payload: dict[str, Any]
    created_at: datetime


@dataclass(frozen=True)
class SessionContextMeta:
    """会话聚批上下文元数据，供静默超时巡检异步派发抽取时无损往返还原三维作用域。"""

    tenant_id: str
    caller_app_id: str
    user_id: str
    read_scopes: tuple[ScopedTarget, ...]
    write_targets: dict[str, ScopedTarget]
    allow_auto_write: bool = True
    extraction_guidance: str = ""
    source_type: str = SourceType.AGENT.value
    source_id: str = ""
    session_id: str = ""

    @classmethod
    def from_scope(cls, scope: MemoryScope, *, session_id: str) -> SessionContextMeta:
        return cls(
            tenant_id=scope.tenant_id,
            caller_app_id=scope.caller_app_id,
            user_id=scope.user_id,
            read_scopes=scope.read_scopes,
            write_targets=dict(scope.write_targets),
            allow_auto_write=scope.allow_auto_write,
            extraction_guidance=scope.extraction_guidance,
            source_type=scope.source_type,
            source_id=scope.source_id or scope.caller_app_id or scope.user_id,
            session_id=session_id,
        )

    def to_worker_scope(self) -> MemoryScope:
        """还原异步摄取 Worker 使用的受限作用域（不授予团队写或管理权）。"""
        return MemoryScope(
            tenant_id=self.tenant_id,
            caller_app_id=self.caller_app_id,
            actor_id=f"worker:{self.source_id or self.caller_app_id or self.user_id}",
            user_id=self.user_id,
            read_scopes=self.read_scopes,
            write_targets=dict(self.write_targets),
            team_write_targets=(),
            allow_auto_write=self.allow_auto_write,
            extraction_guidance=self.extraction_guidance,
            source_type=self.source_type,
            source_id=self.source_id,
            scopes=("memory:read", "memory:write"),
        )

    @classmethod
    def from_payload(cls, data: dict[str, Any]) -> SessionContextMeta:
        read_scopes = tuple(ScopedTarget.from_payload(item) for item in (data.get("read_scopes") or []))
        write_targets = {
            str(key): ScopedTarget.from_payload(val) for key, val in (data.get("write_targets") or {}).items()
        }
        return cls(
            tenant_id=str(data.get("tenant_id") or ""),
            caller_app_id=str(data.get("caller_app_id") or DEFAULT_APP_ID),
            user_id=str(data.get("user_id") or ""),
            read_scopes=read_scopes,
            write_targets=write_targets,
            allow_auto_write=bool(data.get("allow_auto_write", True)),
            extraction_guidance=str(data.get("extraction_guidance") or ""),
            source_type=str(data.get("source_type") or SourceType.AGENT.value),
            source_id=str(data.get("source_id") or ""),
            session_id=str(data.get("session_id") or ""),
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "caller_app_id": self.caller_app_id,
            "user_id": self.user_id,
            "read_scopes": [target.to_payload() for target in self.read_scopes],
            "write_targets": {key: target.to_payload() for key, target in self.write_targets.items()},
            "allow_auto_write": self.allow_auto_write,
            "extraction_guidance": self.extraction_guidance,
            "source_type": self.source_type,
            "source_id": self.source_id,
            "session_id": self.session_id,
        }


@dataclass(frozen=True)
class RawToolCallInput:
    """上报的原始工具调用数据（仅作抽取输入，不原样作为记忆落库）。"""

    tool_name: str
    arguments_text: str = ""
    result_text: str = ""
    tool_call_id: str = ""


@dataclass(frozen=True)
class RawTurnInput:
    """上报的原始对话轮次数据（1:1 对齐 aidev_memory.SessionMessage）。"""

    message_id: str
    role: str
    content: str = ""
    tool_calls: tuple[RawToolCallInput, ...] = ()
    tool_call_id: str = ""
    tool_name: str = ""


@dataclass(frozen=True)
class VectorDocument:
    """向量投影快照，按作用域分区。"""

    memory_id: str
    scope_key: str
    tenant_id: str
    namespace: str
    user_id: str
    memory_type: str
    layer: str
    summary: str
    index_generation: int
    embedding: list[float] = field(default_factory=list)
    index_kind: str = IndexKind.MEMORY.value


@dataclass(frozen=True)
class VectorSearchHit:
    """向量与 BM25 混合粗排命中项（携带命中通道来源供融合与观测）。"""

    memory_id: str
    relevance_score: float
    route_sources: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SessionBatch:
    """只确认这次读取的连续前缀。追加消息不改变已有前缀。"""

    session_key: str
    history: tuple[dict[str, Any], ...]
    turns: tuple[dict[str, Any], ...]
    reference_window: int
    batch_id: str = ""
    context: SessionContextMeta | None = None
    commands: tuple[WriteMemoryCommand, ...] | None = None
    lease: str = ""

    def for_extraction(self) -> SessionBatch:
        """整轮是一个持久化单元。只在交给抽取器时展开成有序消息。"""

        def messages(items):
            return tuple(
                message for item in items for message in (item["messages"] if item.get("role") == "round" else [item])
            )

        return replace(self, turns=messages(self.turns), history=messages(self.history))

    @property
    def next_history(self) -> tuple[dict[str, Any], ...]:
        return (self.history + self.turns)[-self.reference_window :] if self.reference_window else ()


@dataclass(frozen=True)
class BufferAppendResult:
    """追加一轮压缩对话后的缓冲状态。"""

    deduplicated: bool
    buffered_turns: int
    buffered_chars: int
    should_flush: bool
    flush_reason: str = ""

    @classmethod
    def measure(
        cls, turns: int, chars: int, *, max_turns: int, max_chars: int, duplicate: bool = False
    ) -> BufferAppendResult:
        if duplicate:
            return cls(True, turns, chars, False, "duplicate")
        reason = "max_turns" if turns >= max_turns else "max_chars" if chars >= max_chars else ""
        return cls(False, turns, chars, bool(reason), reason)


@dataclass(frozen=True)
class ContextBundle:
    """L0 静态注入数据包（放入 System Prompt，跨轮次冻结保缓存）。"""

    profiles: list[MemoryItem]
    catalog_version: int
    catalog_domains: list[dict[str, Any]]
    catalog_text: str
    catalog_snapshot_ids: dict[str, str] = field(default_factory=dict)
    truncated: bool = False


@dataclass(frozen=True)
class SearchResultItem:
    """L1 混合检索与多作用域复核后的单条命中结果（带透明归属标签）。"""

    record: MemoryItem
    relevance_score: float
    composite_score: float
    route_sources: tuple[str, ...] = ()
    has_details: bool = False
    source_label: str = ""


@dataclass(frozen=True)
class WriteOutcome:
    """前置写入消解落盘结果（3 态：ADD / UPDATE / SKIP）。"""

    action: str
    record: MemoryItem | None
    reason: str
    catalog_rebuild_scheduled: bool = False


@dataclass(frozen=True)
class WriteMemoryCommand:
    """显式写入或抽取落盘的领域命令（replace_memory_id 统一收口 CoW 修订与消歧合并）。"""

    memory_type: str
    summary: str
    details: str = ""
    conditions: str = ""
    layer: str = MemoryLayer.SOURCE.value
    replace_memory_id: str = ""
    share_scope: str = "auto"
    is_auto_extract: bool = False
    idempotency_key: str = ""
    evidence_refs: tuple[dict[str, str], ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ScoreWeights:
    """检索排序与近似同分活跃度 Tie-Break 权重值对象。"""

    relevance: float = 0.55
    citation: float = 0.30
    recency: float = 0.15
    rel_tie_tolerance: float = 0.05
    strength_tie_weight: float = 0.70
    recency_tie_weight: float = 0.30
    idle_decay_days: float = 180.0
    recency_decay_days: float = 365.0


@dataclass(frozen=True)
class MemoryRelationEdge:
    """单条显式记忆血缘边值对象。"""

    from_memory_id: str
    to_memory_id: str
    relation_type: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class MemoryLineageBundle:
    """单条记忆的上下游血缘溯源视图。"""

    memory_id: str
    upstream_sources: list[MemoryItem]
    downstream_derived: list[MemoryItem]
    superseded_from: list[MemoryItem]
    superseded_by: list[MemoryItem]
    merged_from: list[MemoryItem] = field(default_factory=list)
    edges: list[MemoryRelationEdge] = field(default_factory=list)
