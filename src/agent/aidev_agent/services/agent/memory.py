# -*- coding: utf-8 -*-
"""标准 SDK 对话入口的记忆自动装配（单轨直连独立记忆服务 REST v1）。"""

import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Any

from langchain_core.messages import HumanMessage

from aidev_agent.config import settings
from aidev_agent.core.tools.memory import (
    MAX_MEMORIES_LIMIT,
    MAX_PROFILES_LIMIT,
    MAX_QUERY_CHARS_LIMIT,
    FailureCooldown,
    L0SnapshotCache,
    MemoryRuntime,
    extract_message_text,
    message_timestamp,
)
from aidev_agent.packages.resource_manager.base import BaseResourceManager
from aidev_agent.utils.message_metadata import is_complete_finish_reason
from aidev_agent.utils.message_text import strip_think_blocks

logger = logging.getLogger(__name__)

# 进程级共享的 Turn-0 L0 冻结缓存与故障/权限冷却表，避免每轮无状态 HTTP 请求重建实例导致缓存与熔断失效
_PROCESS_L0_CACHE = L0SnapshotCache()
_PROCESS_COOLDOWN = FailureCooldown()


def reset_memory_runtime_caches() -> None:
    """清空进程级共享的 L0 冻结快照与故障冷却状态（供测试隔离或运维重置）。"""
    _PROCESS_L0_CACHE.clear()
    _PROCESS_COOLDOWN.clear()


def _resolve_cache_scope(manager: Any) -> int | str:
    """同类资源管理器按宿主指定的场景复用快照与冷却状态。"""
    if isinstance(manager, BaseResourceManager):
        owner = f"{type(manager).__module__}.{type(manager).__qualname__}"
        scope = getattr(manager, "memory_cache_scope", "") or getattr(manager, "app_code", "")
        return f"{owner}:{scope}" if isinstance(scope, str) and scope else owner
    return id(manager)


def history_timestamp(data: dict) -> str | None:
    """从宿主历史记录解析消息时间：优先 source_timestamp，非 assistant 可回退 created_at，最后回退 timestamp。"""
    return (
        message_timestamp((data.get("builtin_property") or {}).get("source_timestamp"))
        or (message_timestamp(data.get("created_at")) if data.get("role") != "assistant" else None)
        or message_timestamp(data.get("timestamp"))
    )


def completed_history(history, session_id: str) -> list[dict]:
    """把宿主会话历史转换为记忆模块可用的已完成消息快照，过滤未完成回答、工具中间态与思考块。"""
    snapshot = []
    for index, record in enumerate(history or []):
        data = record.model_dump() if hasattr(record, "model_dump") else record
        if not isinstance(data, dict) or data.get("role") not in {"user", "assistant"}:
            continue
        text = data.get("content")
        if not isinstance(text, str) or not text:
            continue
        builtin = data.get("builtin_property") or {}
        if data["role"] == "assistant" and (
            data.get("status") not in {None, "", "complete"}
            or builtin.get("tool_calls")
            or builtin.get("memory_source_complete") is False
            or not is_complete_finish_reason(builtin.get("finish_reason"))
        ):
            continue
        identity = json.dumps([session_id, index, data["role"], text], ensure_ascii=False)
        message_id = str(
            builtin.get("message_id") or data.get("id") or "host-" + hashlib.sha256(identity.encode()).hexdigest()
        )
        if data["role"] == "assistant" and isinstance(builtin.get("source_text"), str):
            text = builtin["source_text"]
        if data["role"] == "assistant":
            text = strip_think_blocks(text, preserve_whitespace=True)
            if not text.strip():
                continue
        item = {"message_id": message_id, "role": data["role"], "text": text, "complete": True}
        stamp = history_timestamp(data)
        if (
            data["role"] == "assistant"
            and stamp is None
            and data.get("status") != "complete"
            and builtin.get("memory_source_complete") is not True
        ):
            continue
        if stamp is not None:
            item["timestamp"] = stamp
        snapshot.append(item)
    return snapshot


def current_input(history, messages, session_id) -> list[dict]:
    """只取本轮最后一条用户输入；优先按 ID 回查宿主原文，兼容多模态文本提取。"""
    current = next((message for message in reversed(messages) if isinstance(message, HumanMessage)), None)
    if current is None:
        return (
            completed_history(history[-1:], session_id)
            if history and isinstance(history[-1], dict) and history[-1].get("role") == "user"
            else []
        )
    for record in reversed(history):
        if not isinstance(record, dict) or record.get("role") != "user":
            continue
        ids = {
            str(value)
            for value in (record.get("id"), (record.get("builtin_property") or {}).get("message_id"))
            if value
        }
        if current.id and str(current.id) in ids:
            return completed_history([record], session_id)
    text = extract_message_text(current.content)
    if not current.id or not text:
        return []
    item = {"message_id": current.id, "role": "user", "text": text, "complete": True}
    stamp = (
        message_timestamp(current.response_metadata.get("source_timestamp"))
        or history_timestamp(current.response_metadata)
        or history_timestamp(current.additional_kwargs)
    )
    if stamp is not None:
        item["timestamp"] = stamp
    return [item]


def session_date(history) -> str:
    """返回会话日期（YYYY-MM-DD）：取历史中第一条可解析时间的消息日期，缺失时取当前 UTC 日期。"""
    for record in history or []:
        data = record.model_dump() if hasattr(record, "model_dump") else record
        if isinstance(data, dict):
            stamp = history_timestamp(data)
            if stamp is not None:
                return datetime.fromisoformat(stamp).date().isoformat()
    return datetime.now(timezone.utc).date().isoformat()


def _resolve_bool_setting(value: Any, *, default: bool = False) -> bool:
    """将布尔配置项（含环境变量/配置字符串形态）安全规范化为 bool。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "y", "on"}:
            return True
        if normalized in {"false", "0", "no", "n", "off", ""}:
            return False
    raise ValueError(f"Invalid boolean memory setting: {value!r}")


def automatic_memory(
    manager,
    username: str,
    session_id: str,
    history,
    messages,
    *,
    agent_code: str = "",
    memory_settings: dict | None = None,
    memory_revision: str = "",
    l0_cache: L0SnapshotCache | None = None,
    cooldown: FailureCooldown | None = None,
) -> MemoryRuntime | None:
    """为标准 SDK 对话入口自动构建记忆运行时；未开启、无权限或传输接缝缺失时直接返回 None（零工具暴露）。"""
    if not memory_settings:
        return None
    personal = memory_settings.get("enabled") is True
    can_read = memory_settings.get("can_read", personal) is True
    can_save = personal and memory_settings.get("can_save", True) is True
    if not (can_read or can_save):
        return None
    if not isinstance(agent_code, str) or not agent_code.strip():
        return None
    if not manager or not isinstance(username, str) or not username.strip() or not session_id:
        return None
    if not callable(getattr(manager, "memory_request", None)):
        return None
    clean_username = username.strip()
    try:
        # 入口权限预检：宿主明确判定用户无记忆权限时直接返回 None，零工具注入、零图节点、零额外 RTT
        enabled_check = getattr(manager, "memory_enabled_for_user", None)
        if callable(enabled_check) and not enabled_check(clean_username):
            return None

        overrides = {
            field: memory_settings[field]
            for field in ("max_memories", "max_profiles", "max_context_chars", "max_query_chars")
            if memory_settings is not None and memory_settings.get(field) is not None
        }
        if any(type(value) is not int or value <= 0 for value in overrides.values()):
            raise ValueError("Memory agent limits must be positive integers")

        raw_enable_audit = (
            memory_settings.get("enable_reference_audit")
            if memory_settings is not None and memory_settings.get("enable_reference_audit") is not None
            else settings.BKAI_MEMORY_V1_ENABLE_REFERENCE_AUDIT
        )
        enable_reference_audit = _resolve_bool_setting(raw_enable_audit, default=False)
        read_only = _resolve_bool_setting(
            memory_settings.get("read_only") if memory_settings is not None else None,
            default=False,
        )

        records = [record.model_dump() if hasattr(record, "model_dump") else record for record in history or []]
        snapshot = current_input(records, messages, session_id)
        context = {
            "tenant_id": str(getattr(manager, "tenant_id", "") or "").strip(),
            "username": clean_username,
            "agent_code": agent_code.strip(),
            "session_id": str(session_id).strip(),
            "messages": snapshot,
        }
        return MemoryRuntime(
            lambda config: context,
            transport=manager,
            revision=memory_revision,
            enable_reference_audit=enable_reference_audit,
            read_only=read_only or not can_save,
            can_read=can_read,
            allow_auto_write=memory_settings.get("allow_auto_write", True) is True,
            cooldown=cooldown if cooldown is not None else _PROCESS_COOLDOWN,
            l0_cache=l0_cache if l0_cache is not None else _PROCESS_L0_CACHE,
            cache_scope=_resolve_cache_scope(manager),
            best_effort=True,
            request_timeout=float(settings.BKAI_MEMORY_V1_TIMEOUT),
            write_timeout=float(settings.BKAI_MEMORY_V1_WRITE_TIMEOUT),
            reference_timeout=float(settings.BKAI_MEMORY_V1_REFERENCE_TIMEOUT),
            max_memories=min(overrides.get("max_memories", 5), MAX_MEMORIES_LIMIT),
            max_profiles=min(overrides.get("max_profiles", 12), MAX_PROFILES_LIMIT),
            max_context_chars=overrides.get("max_context_chars", 4000),
            max_query_chars=min(overrides.get("max_query_chars", MAX_QUERY_CHARS_LIMIT), MAX_QUERY_CHARS_LIMIT),
        )
    except Exception as error:  # noqa: BLE001 - 任何配置或装配异常均记录告警并降级普通对话
        logger.warning("Memory runtime unavailable; continuing chat: %s", type(error).__name__)
        return None
