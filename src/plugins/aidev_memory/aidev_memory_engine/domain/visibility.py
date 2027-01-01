# -*- coding: utf-8 -*-
"""纯三维作用域授权与落层策略引擎：零数据库依赖，落实单作用域写入、只读团队层防投毒与权限边界。"""

from __future__ import annotations

from collections.abc import Iterable

from aidev_memory_engine.domain.exceptions import MemoryNotFoundError, PermissionDeniedError, RecordReadOnlyError
from aidev_memory_engine.domain.models import MemoryItem, MemoryScope, ScopedTarget


def classify_write_target(
    scope: MemoryScope,
    *,
    memory_type: str,
    share_scope: str = "auto",
    is_auto_extract: bool = False,
) -> ScopedTarget:
    """判定单条个人记忆的唯一落点作用域（严禁写入团队层 user_id==''）。"""
    if is_auto_extract and not scope.allow_auto_write:
        raise PermissionDeniedError("当前会话已禁用自动记忆写入（allow_auto_write=false）")
    target = scope.resolve_write_target(memory_type, share_scope=share_scope)
    if target.is_team:
        raise PermissionDeniedError("自动抽取与普通对话写入禁止落入团队共享记忆层")
    return target


def is_record_readable(record: MemoryItem, scope: MemoryScope) -> bool:
    """判定单条记忆对当前作用域是否可读（纯三维 scope_key 精确集合匹配）。"""
    if record.tenant_id != scope.tenant_id:
        return False
    return record.scope_key in scope.read_scope_map


def filter_readable_items(records: Iterable[MemoryItem], scope: MemoryScope) -> list[MemoryItem]:
    """批量过滤当前作用域允许读取的记忆列表（纯内存判定，零额外 SQL）。"""
    allowed = scope.read_scope_map
    return [rec for rec in records if rec.tenant_id == scope.tenant_id and rec.scope_key in allowed]


def assert_can_mutate_record(record: MemoryItem, scope: MemoryScope) -> None:
    """校验当前作用域是否有权编辑或遗忘该记忆；团队共享记忆禁止在普通对话中修改或删除。"""
    if record.tenant_id != scope.tenant_id:
        raise MemoryNotFoundError("记忆不存在或无权访问")

    if record.is_team:
        if record.scope_key in scope.writable_team_scope_keys:
            return
        if record.scope_key in scope.read_scope_map:
            raise RecordReadOnlyError("团队共享记忆在对话运行态仅支持只读召回，禁止修改或删除")
        raise MemoryNotFoundError("记忆不存在或无权访问")

    if record.scope_key in scope.read_scope_map and record.scope_key in scope.writable_personal_scope_keys:
        return
    if record.scope_key in scope.read_scope_map:
        raise RecordReadOnlyError("当前作用域对该记忆仅具备只读权限")
    raise MemoryNotFoundError("记忆不存在或无权访问")


def resolve_governance_target(
    scope: MemoryScope,
    *,
    namespace: str = "",
    team: bool = False,
) -> ScopedTarget:
    """解析手工触发目录重建、状态机排空或 Dream 归纳的授权单作用域。"""
    scope.require_scope("memory:write")
    clean_ns = str(namespace or "").strip()
    if team:
        if scope.team_append_only:
            raise PermissionDeniedError("仅允许新增团队记忆")
        return scope.resolve_team_write_target(clean_ns)
    if clean_ns:
        for target in scope.write_targets.values():
            if target.namespace == clean_ns:
                return target
        raise PermissionDeniedError(f"无权对命名空间 {clean_ns} 执行治理操作")
    return scope.primary_target
