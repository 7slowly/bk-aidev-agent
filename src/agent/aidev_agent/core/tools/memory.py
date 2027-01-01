# -*- coding: utf-8 -*-
"""独立记忆服务 REST v1 智能体运行时（深度编排模块）。

设计要点：
- **唯一外部接缝（Port）**：`MemoryTransport.memory_request(method, subpath, ...)`，生产默认直接使用
  `BaseResourceManager`（满足协议，无需二次包装），单测注入内存适配器即可覆盖完整行为。
- **Turn-0 L0 冻结**：仅对服务允许缓存的画像与目录冻结首轮快照，多轮对话保持 `system` 前缀字节不变，
  既保护 KV prefix cache，又省去后续每轮重复 `POST /api/aidev/memory/v1/context`。
- **静态固定工具集**：默认暴露固定 5 扁平工具，只读态暴露固定 2 工具；返回紧凑纯文本，无嵌套 Schema。
- **工具过程采集**：`_ingest_round` 采集本轮非记忆工具调用（`tool_call_id` / `tool_name` / 参数 / 结果）并
  随 `assistant.tool_calls` 上报 `sessions/rounds`，严格过滤所有记忆工具名。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import StructuredTool

from aidev_agent.core.tools.memory_adoption import (
    FAILURE_COOLDOWN_SECONDS,
    L0_CACHE_TTL_SECONDS,
    PERMISSION_COOLDOWN_SECONDS,
    CooldownKey,
    CooldownKind,
    FailureCooldown,
    L0CacheKey,
    L0SnapshotCache,
    MemoryAdoptionAuditor,
    _validate_non_negative_finite,
    _validate_positive_finite,
    audit_model,
    extract_message_text,
    is_complete_ai_message,
)
from aidev_agent.core.tools.memory_client import (
    MemoryClient,
    MemoryTransport,
    extract_read_only_record_error,
    extract_validation_error,
    is_permission_denied_error,
)
from aidev_agent.core.tools.memory_tools import (
    READ_ONLY_TOOL_NAMES,
    TOOL_NAMES,
    MemoryBrowseArgs,
    MemoryForgetArgs,
    MemoryReadArgs,
    MemorySaveArgs,
    MemorySaveTool,
    MemorySearchArgs,
    MemoryTypeLiteral,
    _compact_record,
    _compact_search_items,
    build_memory_tools,
)
from aidev_agent.packages.resource_manager import resource_manager
from aidev_agent.utils.message_metadata import assistant_source_text, message_timestamp

logger = logging.getLogger(__name__)

_TURN_CACHE_MAX_ENTRIES = 4096
_TOOL_CALL_ARGS_MAX_CHARS = 2000
_TOOL_CALL_RESULT_MAX_CHARS = 4000
_TOOL_CALLS_MAX_PER_ROUND = 16
# 采集本轮业务工具过程时，必须过滤全部记忆工具名，防止提取循环自引用
_EXCLUDED_TOOL_NAMES = TOOL_NAMES | frozenset({"memory_write", "memory_update", "memory_catalog_browse"})

MAX_PROFILES_LIMIT = 50
MAX_MEMORIES_LIMIT = 50
MAX_QUERY_CHARS_LIMIT = 2000

__all__ = [
    "CooldownKey",
    "CooldownKind",
    "FAILURE_COOLDOWN_SECONDS",
    "FailureCooldown",
    "L0_CACHE_TTL_SECONDS",
    "L0CacheKey",
    "L0SnapshotCache",
    "MAX_MEMORIES_LIMIT",
    "MAX_PROFILES_LIMIT",
    "MAX_QUERY_CHARS_LIMIT",
    "MemoryAdoptionAuditor",
    "MemoryBrowseArgs",
    "MemoryForgetArgs",
    "MemoryReadArgs",
    "MemoryRuntime",
    "MemorySaveArgs",
    "MemorySaveTool",
    "MemorySearchArgs",
    "MemoryTransport",
    "MemoryTypeLiteral",
    "PERMISSION_COOLDOWN_SECONDS",
    "READ_ONLY_TOOL_NAMES",
    "TOOL_NAMES",
    "audit_model",
    "build_memory_tools",
    "extract_message_text",
    "is_complete_ai_message",
    "message_timestamp",
]


def _serialize_tool_arguments(raw_args: Any) -> str:
    """将工具调用入参规范化为截断纯文本，避免巨型参数撑爆会话缓冲。"""
    if raw_args is None:
        return ""
    if isinstance(raw_args, str):
        text = raw_args
    else:
        try:
            text = json.dumps(raw_args, ensure_ascii=False, sort_keys=True, default=str)
        except Exception:  # noqa: BLE001 - 兜底字符串化
            text = str(raw_args)
    return text[:_TOOL_CALL_ARGS_MAX_CHARS]


def _extract_round_tool_calls(messages: list) -> list[dict[str, str]] | None:
    """提取本轮业务工具调用。遇到限定范围的保存或原位更新时跳过整轮自动学习。"""
    start = max((idx for idx, msg in enumerate(messages) if isinstance(msg, HumanMessage)), default=-1)
    round_messages = messages[start + 1 :]
    if not round_messages:
        return []

    results_by_id: dict[str, str] = {}
    for msg in round_messages:
        if isinstance(msg, ToolMessage):
            call_id = str(getattr(msg, "tool_call_id", "") or "").strip()
            if call_id:
                results_by_id[call_id] = extract_message_text(msg.content)[:_TOOL_CALL_RESULT_MAX_CHARS]

    collected: list[dict[str, str]] = []
    for msg in round_messages:
        if not isinstance(msg, AIMessage) or not msg.tool_calls:
            continue
        for call in msg.tool_calls:
            if not isinstance(call, dict):
                continue
            tool_name = str(call.get("name") or "").strip()
            if tool_name == "memory_save":
                args = call.get("args") or {}
                # 局部保存与原位更新的范围可能小于默认写入范围，不能再次从原文抽取。
                if args.get("share_scope") == "local" or args.get("replace_memory_id"):
                    return None
            if not tool_name or tool_name in _EXCLUDED_TOOL_NAMES or len(collected) >= _TOOL_CALLS_MAX_PER_ROUND:
                continue
            call_id = str(call.get("id") or "").strip()
            collected.append(
                {
                    "tool_call_id": call_id,
                    "tool_name": tool_name,
                    "arguments_text": _serialize_tool_arguments(call.get("args")),
                    "result_text": results_by_id.get(call_id, ""),
                }
            )
    return collected


class MemoryRuntime:
    """记忆运行时（覆盖纯三维个人与只读团队记忆，支持 Turn-0 L0 冻结与业务工具过程采集）。"""

    def __init__(
        self,
        context_provider: Callable[[RunnableConfig], dict],
        *,
        transport: MemoryTransport | None = None,
        reference_model: Any = None,
        enable_reference_audit: bool = False,
        read_only: bool = False,
        can_read: bool = True,
        allow_auto_write: bool = True,
        cooldown: FailureCooldown | None = None,
        l0_cache: L0SnapshotCache | None = None,
        cache_scope: int | str | None = None,
        best_effort: bool = True,
        request_timeout: float = 5.0,
        write_timeout: float | None = 15.0,
        reference_timeout: float = 2.0,
        max_profiles: int = 12,
        max_memories: int = 5,
        max_context_chars: int = 4000,
        revision: str = "",
        max_query_chars: int = 2000,
        enable_prefetch_search: bool = True,
        failure_cooldown_seconds: float = FAILURE_COOLDOWN_SECONDS,
        permission_cooldown_seconds: float = PERMISSION_COOLDOWN_SECONDS,
    ):
        self.request_timeout = _validate_positive_finite("request_timeout", request_timeout)
        self.reference_timeout = _validate_positive_finite("reference_timeout", reference_timeout)
        self.write_timeout = (
            self.request_timeout if write_timeout is None else _validate_positive_finite("write_timeout", write_timeout)
        )
        self.failure_cooldown_seconds = _validate_non_negative_finite(
            "failure_cooldown_seconds", failure_cooldown_seconds
        )
        self.permission_cooldown_seconds = _validate_non_negative_finite(
            "permission_cooldown_seconds", permission_cooldown_seconds
        )
        self.context_provider = context_provider
        self.transport: MemoryTransport = transport if transport is not None else resource_manager()
        self.reference_model = reference_model
        self.enable_reference_audit = bool(enable_reference_audit)
        self.read_only = bool(read_only)
        self.can_read = can_read
        self.allow_auto_write = allow_auto_write and not self.read_only
        self.cooldown: FailureCooldown = cooldown if cooldown is not None else FailureCooldown()
        self.l0_cache: L0SnapshotCache = l0_cache if l0_cache is not None else L0SnapshotCache()
        self._context_id: str | None = None
        self._cache_scope: int | str = cache_scope if cache_scope is not None else id(self.transport)
        self.revision = revision
        if revision:
            self._cache_scope = f"{self._cache_scope}:{revision}"
        self.best_effort = best_effort
        self.max_profiles = min(MAX_PROFILES_LIMIT, max(1, int(max_profiles)))
        self.max_memories = min(MAX_MEMORIES_LIMIT, max(1, int(max_memories)))
        self.max_context_chars = max(1, int(max_context_chars))
        self.max_query_chars = min(MAX_QUERY_CHARS_LIMIT, max(1, int(max_query_chars)))
        self.enable_prefetch_search = enable_prefetch_search
        self._auditor = MemoryAdoptionAuditor(
            reference_model=reference_model,
            reference_timeout=self.reference_timeout,
            cooldown=self.cooldown,
            permission_cooldown_seconds=self.permission_cooldown_seconds,
            best_effort=best_effort,
        )
        # 记录每个会话最近一次 prepare() 观察到的轮次标识，用于防御跨轮重置 tool_call.id="call_0"
        self._turn_lock = threading.Lock()
        self._turn_tokens: dict[str, tuple[int, str]] = {}

    def _client(self, username: str, agent_code: str) -> MemoryClient:
        return MemoryClient(
            self.transport,
            username,
            agent_code,
            self.request_timeout,
            write_timeout=self.write_timeout,
            revision=self.revision,
        )

    def _cooldown_key(self, ctx: dict[str, Any], username: str) -> CooldownKey:
        return (self._cache_scope, str(ctx.get("tenant_id") or ""), str(ctx["agent_code"]), username)

    def _l0_cache_key(self, ctx: dict[str, Any], username: str) -> L0CacheKey:
        return (
            self._cache_scope,
            str(ctx.get("tenant_id") or ""),
            username,
            str(ctx["agent_code"]),
            str(ctx["session_id"]),
        )

    def _get_frozen_l0(self, key: L0CacheKey) -> dict[str, Any] | None:
        return self.l0_cache.get(key)

    def _freeze_l0(self, key: L0CacheKey, *, profiles: list[dict[str, Any]], catalog_text: str) -> None:
        self.l0_cache.freeze(key, profiles=profiles, catalog_text=catalog_text)

    def _record_turn_token(self, session_id: str, state: dict[str, Any], msg_id: str) -> None:
        human_count = sum(1 for item in state.get("messages", []) if isinstance(item, HumanMessage))
        with self._turn_lock:
            self._turn_tokens.pop(session_id, None)
            while len(self._turn_tokens) >= _TURN_CACHE_MAX_ENTRIES:
                del self._turn_tokens[next(iter(self._turn_tokens))]
            self._turn_tokens[session_id] = (human_count, msg_id)

    def _write_idempotency_key(
        self, ctx: dict[str, Any], config: RunnableConfig | None, call_id: str | None
    ) -> str | None:
        if not call_id:
            return None
        configurable = (config or {}).get("configurable") or {}
        run_id = str(
            configurable.get("memory_save_run_id") or (config or {}).get("run_id") or configurable.get("run_id") or ""
        )
        ctx_user = next(
            (
                item
                for item in reversed(ctx.get("messages") or [])
                if isinstance(item, dict) and item.get("role") == "user"
            ),
            None,
        )
        user_msg_id = str((ctx_user or {}).get("message_id") or "")
        with self._turn_lock:
            turn_count, prepared_msg_id = self._turn_tokens.get(ctx["session_id"], (0, ""))
        raw = json.dumps(
            [ctx["session_id"], run_id, user_msg_id, turn_count, prepared_msg_id, str(call_id)],
            ensure_ascii=False,
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def context(self, config: RunnableConfig | None = None) -> tuple[str, dict[str, Any]]:
        """解析宿主注入的认证身份与会话元数据；模型参数无法覆盖或伪造。"""
        raw = self.context_provider(config or {})
        if not isinstance(raw, dict):
            raise ValueError("Personal memory context must be a dict")
        username = str(raw.get("username") or "").strip()
        agent_code = str(raw.get("agent_code") or "").strip()
        session_id = str(raw.get("session_id") or "").strip()
        if not username:
            raise ValueError("Personal memory requires a non-empty username")
        if not session_id:
            raise ValueError("Personal memory requires a non-empty session_id")
        return username, {
            "tenant_id": str(raw.get("tenant_id") or "").strip(),
            "username": username,
            "agent_code": agent_code,
            "session_id": session_id,
            "messages": list(raw.get("messages") or []),
        }

    def input_scope(self, state: dict, config: RunnableConfig | None = None) -> tuple[list, str]:
        """将预取上下文严格绑定到当前认证身份、会话与用户消息指纹（兼容多模态消息），防跨用户/跨轮串扰。"""
        username, ctx = self.context(config)
        message = next((item for item in reversed(state.get("messages", [])) if isinstance(item, HumanMessage)), None)
        if message is None:
            return [], ""
        if isinstance(message.content, str):
            text = message.content
            fingerprint_payload = message.content
        elif isinstance(message.content, list):
            text = extract_message_text(message.content)
            fingerprint_payload = json.dumps(message.content, ensure_ascii=False, sort_keys=True, default=str)
        else:
            return [], ""
        content_hash = hashlib.sha256(fingerprint_payload.encode("utf-8")).hexdigest()
        msg_id = str(message.id or content_hash[:16])
        scope = [ctx.get("tenant_id"), username, ctx["agent_code"], ctx["session_id"], msg_id, content_hash]
        # 恢复图状态时也校验宿主场景，避免复用另一场景已准备的上下文。
        if isinstance(self._cache_scope, str):
            scope.append(self._cache_scope)
        current = next((item for item in reversed(ctx["messages"]) if item.get("role") == "user"), None)
        query_text = str(current.get("text")) if isinstance(current, dict) and current.get("text") else text
        return scope, query_text

    def _run_tool(
        self,
        name: str,
        action: Callable[[MemoryClient, dict[str, Any]], tuple[str, dict[str, Any]]],
        config: RunnableConfig | None,
    ) -> tuple[str, dict[str, Any]]:
        cooldown_key: CooldownKey | None = None
        try:
            username, ctx = self.context(config)
            cooldown_key = self._cooldown_key(ctx, username)
            if self.best_effort and self.cooldown.is_suppressed(cooldown_key, include_outage=False):
                return f"Personal memory ({name}) is not permitted for this user.", {}
            result, artifact = action(self._client(username, ctx["agent_code"]), ctx)
            content = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
            return content, artifact
        except Exception as exc:  # noqa: BLE001 - best-effort 模式下返回降级文案不中断对话
            if not self.best_effort:
                raise
            read_only_msg = extract_read_only_record_error(exc)
            if read_only_msg:
                logger.warning("Personal-memory tool %s target record read-only: %s", name, type(exc).__name__)
                return f"无法变更该记忆（仅可读）：{read_only_msg}", {}
            if is_permission_denied_error(exc):
                if cooldown_key is not None:
                    self.cooldown.record(cooldown_key, self.permission_cooldown_seconds, kind="permission")
                logger.warning("Personal-memory tool %s permission denied: %s", name, type(exc).__name__)
                return f"Personal memory ({name}) is not permitted for this user.", {}
            validation_msg = extract_validation_error(exc)
            if validation_msg:
                logger.warning("Personal-memory tool %s rejected invalid input: %s", name, type(exc).__name__)
                return f"Personal memory ({name}) input invalid: {validation_msg}", {}
            logger.warning("Personal-memory tool %s unavailable: %s", name, type(exc).__name__)
            return f"Personal memory ({name}) is temporarily unavailable.", {}

    def make_tools(self, config: RunnableConfig | None = None) -> list[StructuredTool]:
        """构造静态固定记忆工具（默认 5 工具；只读态 2 工具），宿主锁定身份。"""
        del config
        return build_memory_tools(
            run_tool=self._run_tool,
            build_idempotency_key=self._write_idempotency_key,
            count_read_as_access=not self.enable_reference_audit,
            read_only=self.read_only,
            can_read=self.can_read,
        )

    def _load_prefetch_data(
        self,
        client: MemoryClient,
        query: str,
        *,
        skip_context: bool = False,
    ) -> tuple[dict[str, Any] | None, Exception | None, list[dict[str, Any]], Exception | None]:
        """按需执行 L0 上下文加载与 L1 预检索；命中 Turn-0 L0 冻结快照时仅执行 L1 检索。"""
        run_search = self.enable_prefetch_search and bool(query.strip())
        if skip_context:
            if not run_search:
                return None, None, [], None
            try:
                return None, None, client.search(query[: self.max_query_chars], self.max_memories), None
            except Exception as exc:  # noqa: BLE001
                return None, None, [], exc

        if not run_search:
            try:
                return client.context(self.max_profiles), None, [], None
            except Exception as exc:  # noqa: BLE001
                return None, exc, [], None

        clipped_query = query[: self.max_query_chars]
        with ThreadPoolExecutor(max_workers=2) as pool:
            ctx_future = pool.submit(client.context, self.max_profiles)
            search_future = pool.submit(client.search, clipped_query, self.max_memories)

            ctx_bundle: dict[str, Any] | None = None
            ctx_error: Exception | None = None
            try:
                ctx_bundle = ctx_future.result()
            except Exception as exc:  # noqa: BLE001
                ctx_error = exc

            search_items: list[dict[str, Any]] = []
            search_error: Exception | None = None
            try:
                search_items = search_future.result()
            except Exception as exc:  # noqa: BLE001
                search_error = exc

        return ctx_bundle, ctx_error, search_items, search_error

    def prepare(self, state: dict, config: RunnableConfig | None = None) -> dict:
        """按服务端缓存策略复用静态上下文，动态授权的目录每轮重新获取。"""
        self._context_id = None
        empty: dict[str, Any] = {"scope": [], "profiles": [], "catalog_text": "", "hits": []}
        cooldown_key: CooldownKey | None = None
        try:
            scope, query = self.input_scope(state, config)
            if not scope or not self.can_read:
                return {"memory": empty}
            username, ctx = self.context(config)
            self._record_turn_token(ctx["session_id"], state, str(scope[4]))
            cooldown_key = self._cooldown_key(ctx, username)
            if self.best_effort and self.cooldown.is_suppressed(cooldown_key, include_outage=True):
                return {"memory": empty}

            l0_key = self._l0_cache_key(ctx, username)
            frozen_l0 = self._get_frozen_l0(l0_key)
            client = self._client(username, ctx["agent_code"])
            context_bundle, ctx_error, search_items, search_error = self._load_prefetch_data(
                client,
                query,
                skip_context=frozen_l0 is not None,
            )

            if frozen_l0 is None:
                if ctx_error is not None:
                    if not self.best_effort:
                        raise ctx_error
                    if is_permission_denied_error(ctx_error) or (
                        search_error is not None and is_permission_denied_error(search_error)
                    ):
                        self.cooldown.record(cooldown_key, self.permission_cooldown_seconds, kind="permission")
                    elif extract_validation_error(ctx_error) is None:
                        self.cooldown.record(cooldown_key, self.failure_cooldown_seconds, kind="outage")
                    logger.warning("Memory prepare unavailable: %s", type(ctx_error).__name__)
                    return {"memory": empty}

                profiles = [
                    _compact_record(item)
                    for item in ((context_bundle or {}).get("profiles") or [])
                    if isinstance(item, dict) and item.get("memory_id")
                ]
                catalog_text = str((context_bundle or {}).get("catalog_text") or "").strip()
                if (context_bundle or {}).get("cacheable", True) is True:
                    self._freeze_l0(l0_key, profiles=profiles, catalog_text=catalog_text)
                else:
                    # 动态授权的目录和命中只在本次预取内有效，不能随会话快照跨轮复用。
                    self._context_id = uuid.uuid4().hex
            else:
                profiles = frozen_l0["profiles"]
                catalog_text = frozen_l0["catalog_text"]

            prepared: dict[str, Any] = {
                "scope": scope,
                "profiles": profiles,
                "catalog_text": catalog_text,
                "hits": [],
            }
            if self._context_id:
                prepared["context_id"] = self._context_id
            if search_error is not None:
                if not self.best_effort:
                    raise search_error
                if is_permission_denied_error(search_error):
                    self.cooldown.record(cooldown_key, self.permission_cooldown_seconds, kind="permission")
                logger.warning("Memory prefetch search unavailable: %s", type(search_error).__name__)
                return {"memory": prepared}

            if search_items:
                prepared["hits"] = _compact_search_items(
                    search_items,
                    max_memories=self.max_memories,
                    max_context_chars=self.max_context_chars,
                )
            self.cooldown.clear_key(cooldown_key)
            return {"memory": prepared}
        except Exception as exc:  # noqa: BLE001 - best-effort 预取失败不阻断对话
            if not self.best_effort:
                raise
            if cooldown_key is not None:
                if is_permission_denied_error(exc):
                    self.cooldown.record(cooldown_key, self.permission_cooldown_seconds, kind="permission")
                elif extract_validation_error(exc) is None:
                    self.cooldown.record(cooldown_key, self.failure_cooldown_seconds, kind="outage")
            logger.warning("Memory prepare unavailable: %s", type(exc).__name__)
            return {"memory": empty}

    def prepared_context(self, state: dict, config: RunnableConfig | None = None) -> dict[str, Any] | None:
        """返回经本轮作用域校验通过的 L0+L1 预备上下文（含冷启动空记忆态以稳定注入工具指引）。"""
        try:
            scope, _ = self.input_scope(state, config)
            prepared = state.get("memory") or {}
            if not scope or prepared.get("scope") != scope or prepared.get("context_id") != self._context_id:
                return None
            profiles = prepared.get("profiles") or []
            catalog_text = str(prepared.get("catalog_text") or "").strip()
            hits = prepared.get("hits") or []
            return {"profiles": profiles, "catalog_text": catalog_text, "hits": hits}
        except Exception:  # noqa: BLE001
            if not self.best_effort:
                raise
            return None

    @staticmethod
    def round_hits(messages: list) -> list[dict]:
        """收集本轮（最后一条 HumanMessage 之后）工具调用 artifact 产出的记忆检索命中。"""
        start = max((index for index, message in enumerate(messages) if isinstance(message, HumanMessage)), default=-1)
        hits: list[dict] = []
        for message in messages[start + 1 :]:
            if isinstance(message, ToolMessage) and isinstance(message.artifact, dict):
                hits.extend(message.artifact.get("memory_hits", []))
        return hits

    def referenced_ids(
        self,
        answer: AIMessage,
        candidates: list[dict[str, Any]],
        *,
        reference_model: Any = None,
    ) -> list[str]:
        """识别本轮回答实际引用的记忆 ID；候选按 ID 去重截断，拒绝返回伪造 ID。"""
        effective_model = reference_model if reference_model is not None else self.reference_model
        return self._auditor.referenced_ids(answer, candidates, reference_model=effective_model)

    def complete(
        self,
        state: dict,
        config: RunnableConfig | None = None,
        *,
        reference_model: Any = None,
    ) -> dict:
        """图结束节点：回答完整且未受权限抑制时执行可选引用审计与本轮增量摄取。"""
        try:
            return self._complete(state, config, reference_model=reference_model)
        except Exception as exc:  # noqa: BLE001 - best-effort 结算失败不阻断对话返回
            if not self.best_effort:
                raise
            logger.warning("Memory completion unavailable: %s", type(exc).__name__)
            return {}

    def _complete(
        self,
        state: dict,
        config: RunnableConfig | None = None,
        *,
        reference_model: Any = None,
    ) -> dict:
        messages = state.get("messages", [])
        if not messages or not is_complete_ai_message(messages[-1]):
            return {}
        answer = messages[-1]
        answer_text = assistant_source_text(answer)
        if not answer_text or not answer_text.strip():
            return {}

        username, ctx = self.context(config)
        cooldown_key = self._cooldown_key(ctx, username)
        if self.best_effort and self.cooldown.is_suppressed(cooldown_key, include_outage=False):
            return {}

        client = self._client(username, ctx["agent_code"])
        # 仅在显式开启引用审计时调用 LLM 审计与 cite；默认关闭，由 memory_read 的 count_as_access=True 直接计入采纳
        if self.enable_reference_audit:
            prepared = self.prepared_context(state, config) or {}
            # 仅审计 L1 检索命中与工具返回的记忆证据，排除 L0 静态画像以节省无谓审计开销
            candidates = list(prepared.get("hits") or []) + self.round_hits(messages)
            effective_model = reference_model if reference_model is not None else self.reference_model
            self._auditor.report_adoption(
                client,
                answer,
                candidates,
                cooldown_key=cooldown_key,
                reference_model=effective_model,
            )
            if self.best_effort and self.cooldown.is_suppressed(cooldown_key, include_outage=False):
                return {}
        if not self.allow_auto_write:
            return {}
        try:
            self._ingest_round(client, ctx, messages, answer, answer_text)
        except Exception as exc:  # noqa: BLE001
            if is_permission_denied_error(exc):
                self.cooldown.record(cooldown_key, self.permission_cooldown_seconds, kind="permission")
            raise
        return {}

    @staticmethod
    def _ingest_round(
        client: MemoryClient, ctx: dict[str, Any], messages: list, answer: AIMessage, answer_text: str
    ) -> None:
        session_id = ctx["session_id"]
        # 优先复用 automatic_memory 解析出的规范用户消息（含账本 canonical message_id），
        # 缺失时再回退到 state["messages"] 最后一条 HumanMessage（含轮次位置防同会话重复短语误去重）。
        user_msg_id: str | None = None
        user_text: str | None = None
        ctx_user = next(
            (
                item
                for item in reversed(ctx.get("messages") or [])
                if isinstance(item, dict)
                and item.get("role") == "user"
                and isinstance(item.get("text"), str)
                and item["text"].strip()
            ),
            None,
        )
        if ctx_user is not None:
            user_text = ctx_user["text"]
            turn_index = len(messages) or len(ctx.get("messages") or [])
            user_msg_id = str(
                ctx_user.get("message_id")
                or "u-"
                + hashlib.sha256(
                    json.dumps([session_id, turn_index, user_text], ensure_ascii=False).encode("utf-8")
                ).hexdigest()[:16]
            )
        else:
            last_human_pair = next(
                ((idx, item) for idx, item in reversed(list(enumerate(messages))) if isinstance(item, HumanMessage)),
                None,
            )
            if last_human_pair is not None:
                human_idx, last_human = last_human_pair
                extracted = extract_message_text(last_human.content)
                if extracted.strip():
                    user_text = extracted
                    user_msg_id = str(
                        last_human.id
                        or "u-"
                        + hashlib.sha256(
                            json.dumps([session_id, human_idx, user_text], ensure_ascii=False).encode("utf-8")
                        ).hexdigest()[:16]
                    )

        answer_index = max(0, len(messages) - 1)
        assistant_msg_id = str(
            answer.id
            or "a-"
            + hashlib.sha256(
                json.dumps([session_id, answer_index, user_msg_id, answer_text], ensure_ascii=False).encode("utf-8")
            ).hexdigest()
        )
        round_tool_calls = _extract_round_tool_calls(messages)
        if round_tool_calls is None:
            return
        if user_text is not None and user_msg_id is not None:
            client.ingest_round(
                session_id,
                user_msg_id,
                user_text,
                assistant_msg_id,
                answer_text,
                tool_calls=round_tool_calls or None,
            )
        else:
            client.ingest(session_id, assistant_msg_id, "assistant", answer_text)
