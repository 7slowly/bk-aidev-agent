# -*- coding: utf-8 -*-
"""独立记忆服务 REST v2 智能体运行时（兼容 ReActAgentBuilder 与 PersonalMemoryPromptMiddleware）。

职责：
1. 开局 L0 静态上下文（用户画像 + 只读目录）与 L1 轻量预检索（`prepare`）；
2. 提供 6 个渐进披露与读写工具（`memory_search` / `memory_read` / `memory_catalog_browse` /
   `memory_write` / `memory_update` / `memory_forget`），宿主绑定身份，模型参数无法篡改；
3. 回答完成后执行引用审计上报（`/records/{id}/cite`）与本轮 user/assistant 增量摄取（`/sessions/ingest`）。
"""

import hashlib
import json
import logging
import math
from collections.abc import Callable
from typing import Any, Literal

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from aidev_agent.core.tools.memory import audit_model, is_complete_ai_message
from aidev_agent.packages.resource_manager import resource_manager
from aidev_agent.utils.message_metadata import assistant_source_text

logger = logging.getLogger(__name__)

V2_TOOL_NAMES = {
    "memory_search",
    "memory_read",
    "memory_catalog_browse",
    "memory_write",
    "memory_update",
    "memory_forget",
}

MemoryTypeLiteral = Literal["user_profile", "fact", "experience"]
MemoryLayerLiteral = Literal["source", "derived"]
BucketTypeLiteral = Literal["user", "agent_private", "shared"]
VisibilityScopeLiteral = Literal["agent", "agents", "space"]


class MemorySearchArgs(BaseModel):
    """按语义与关键词混合检索相关记忆。"""

    query: str = Field(..., min_length=1, max_length=2000, description="检索查询语句")
    memory_types: list[MemoryTypeLiteral] | None = Field(
        default=None, description="可选记忆类型过滤（user_profile / fact / experience）"
    )
    layers: list[MemoryLayerLiteral] | None = Field(default=None, description="可选层级过滤（source / derived）")
    top_k: int = Field(default=8, ge=1, le=20, description="返回最大条数")


class MemoryReadArgs(BaseModel):
    """按记忆 ID 批量精读完整详情（用于当检索摘要显示 has_details=True 时按需深挖）。"""

    memory_ids: list[str] = Field(..., min_length=1, max_length=20, description="待精读的 memory_id 列表")
    include_details: bool = Field(default=True, description="是否返回完整详情 details")
    max_bytes: int | None = Field(default=None, ge=256, le=65536, description="可选 UTF-8 字节预算上限")


class MemoryCatalogBrowseArgs(BaseModel):
    """按三级目录（域 -> 主题 -> 记忆列表）渐进探索已有记忆。"""

    bucket_type: BucketTypeLiteral | None = Field(default=None, description="可选桶类型过滤（user / agent_private / shared）")
    domain_ids: list[str] | None = Field(default=None, description="可选领域 ID 列表（下钻主题层）")
    topic_ids: list[str] | None = Field(default=None, description="可选主题 ID 列表（下钻记忆层）")
    page: int = Field(default=1, ge=1, description="页码")
    page_size: int = Field(default=20, ge=1, le=20, description="每页条数")
    snapshot_id: str | None = Field(default=None, description="上一页返回的目录快照 ID")


class MemoryWriteArgs(BaseModel):
    """显式记住用户明确要求保存的长期偏好、关键事实或可复用经验。"""

    memory_type: MemoryTypeLiteral = Field(..., description="记忆类型（user_profile / fact / experience）")
    summary: str = Field(..., min_length=1, max_length=4000, description="精炼结论或事实摘要")
    details: str = Field(default="", max_length=20000, description="可选详细说明或背景步骤")
    conditions: str = Field(default="", max_length=400, description="可选适用条件（experience 类型建议填写）")
    visibility_scope: VisibilityScopeLiteral | None = Field(
        default=None, description="可选可见范围（agent / agents / space）"
    )


class MemoryUpdateArgs(BaseModel):
    """修订已存在记忆的内容，保持单一事实源最新。"""

    memory_id: str = Field(..., min_length=1, max_length=128, description="待修订的记忆 ID")
    summary: str = Field(..., min_length=1, max_length=4000, description="修订后的摘要")
    details: str = Field(default="", max_length=20000, description="修订后的详情")
    conditions: str | None = Field(default=None, max_length=400, description="可选修订后的适用条件")


class MemoryForgetArgs(BaseModel):
    """遗忘已失效或用户要求删除的记忆。"""

    memory_id: str = Field(..., min_length=1, max_length=128, description="待遗忘的记忆 ID")


def _compact_record(record: dict[str, Any]) -> dict[str, Any]:
    """将服务端完整 MemoryRecordOut 裁剪为适合注入上下文的精简结构。"""
    return {
        "memory_id": str(record.get("memory_id") or ""),
        "memory_type": str(record.get("memory_type") or ""),
        "bucket_type": str(record.get("bucket_type") or ""),
        "source_label": str(record.get("source_label") or ""),
        "summary": str(record.get("summary") or ""),
        "conditions": str(record.get("conditions") or ""),
    }


def _compact_search_items(
    items: list[dict[str, Any]],
    *,
    max_memories: int | None = None,
    max_context_chars: int | None = None,
) -> list[dict[str, Any]]:
    """将 L1 混合检索响应裁剪为带来源标签与 has_details 标记的受控命中列表。"""
    hits: list[dict[str, Any]] = []
    seen: set[str] = set()
    remaining = max_context_chars if max_context_chars is not None else 10**9

    for item in items or []:
        record = item.get("record") if isinstance(item, dict) else None
        if not isinstance(record, dict):
            continue
        memory_id = str(record.get("memory_id") or "").strip()
        summary = str(record.get("summary") or "").strip()
        if not memory_id or memory_id in seen or not summary:
            continue
        score = item.get("composite_score", item.get("relevance_score", 0.0))
        if type(score) not in (int, float) or not math.isfinite(score):
            score = 0.0
        clipped_summary = summary[:remaining]
        if not clipped_summary:
            break
        hit: dict[str, Any] = {
            "memory_id": memory_id,
            "memory_type": str(record.get("memory_type") or ""),
            "bucket_type": str(record.get("bucket_type") or ""),
            "source_label": str(item.get("source_label") or record.get("source_label") or ""),
            "summary": clipped_summary,
            "score": round(float(score), 4),
            "has_details": bool(item.get("has_details", False)),
            "policy_override": bool(item.get("policy_override", record.get("policy_override", False))),
        }
        conditions = str(record.get("conditions") or "").strip()
        if conditions:
            hit["conditions"] = conditions
        hits.append(hit)
        seen.add(memory_id)
        remaining -= len(clipped_summary)
        if (max_memories is not None and len(hits) >= max_memories) or remaining <= 0:
            break
    return hits


class MemoryV2Runtime:
    """独立记忆服务 REST v2 运行时，接口形状与 `PersonalMemoryRuntime` 对齐。"""

    def __init__(
        self,
        context_provider: Callable[[RunnableConfig], dict],
        *,
        manager=None,
        reference_model=None,
        best_effort: bool = True,
        request_timeout: float = 5.0,
        reference_timeout: float = 2.0,
        max_profiles: int = 12,
        max_memories: int = 5,
        max_context_chars: int = 4000,
        max_query_chars: int = 2000,
        enable_prefetch_search: bool = True,
    ):
        if type(reference_timeout) not in (int, float) or not math.isfinite(reference_timeout) or reference_timeout <= 0:
            raise ValueError("reference_timeout must be a positive finite number")
        self.context_provider = context_provider
        self.manager = manager if manager is not None else resource_manager()
        self.reference_model = reference_model
        self.best_effort = best_effort
        self.request_timeout = request_timeout
        self.reference_timeout = reference_timeout
        self.max_profiles = max(1, int(max_profiles))
        self.max_memories = max(1, int(max_memories))
        self.max_context_chars = max(1, int(max_context_chars))
        self.max_query_chars = max(1, int(max_query_chars))
        self.enable_prefetch_search = enable_prefetch_search

    def _request_options(self) -> dict[str, Any]:
        return {"timeout": self.request_timeout} if self.request_timeout is not None else {}

    def context(self, config: RunnableConfig | None = None) -> tuple[str, dict[str, Any]]:
        """从宿主回调解析认证身份与会话元数据，确保调用不依赖模型入参。"""
        raw = self.context_provider(config or {})
        if not isinstance(raw, dict):
            raise ValueError("Memory v2 context must be a dict")
        username = str(raw.get("username") or "").strip()
        agent_code = str(raw.get("agent_code") or "").strip()
        session_id = str(raw.get("session_id") or "").strip()
        if not username:
            raise ValueError("Memory v2 requires a non-empty username")
        if not session_id:
            raise ValueError("Memory v2 requires a non-empty session_id")
        return username, {
            "tenant_id": str(raw.get("tenant_id") or "").strip(),
            "username": username,
            "agent_code": agent_code,
            "session_id": session_id,
            "messages": list(raw.get("messages") or []),
        }

    def input_scope(self, state: dict, config: RunnableConfig) -> tuple[list, str]:
        """用认证身份与本轮用户输入绑定预取上下文，避免跨用户、会话或轮次复用。"""
        username, ctx = self.context(config)
        message = next((item for item in reversed(state.get("messages", [])) if isinstance(item, HumanMessage)), None)
        if message is None or not isinstance(message.content, str):
            return [], ""
        msg_id = str(message.id or hashlib.sha256(message.content.encode("utf-8")).hexdigest()[:16])
        scope = [
            ctx.get("tenant_id"),
            username,
            ctx["agent_code"],
            ctx["session_id"],
            msg_id,
            hashlib.sha256(message.content.encode("utf-8")).hexdigest(),
        ]
        current = next((item for item in reversed(ctx["messages"]) if item.get("role") == "user"), None)
        query_text = str(current.get("text")) if isinstance(current, dict) and current.get("text") else message.content
        return scope, query_text

    def make_tools(self, config: RunnableConfig | None = None) -> list[StructuredTool]:
        """构造 6 个独立记忆服务 v2 渐进披露与读写工具。"""
        del config

        def _run_tool(name: str, action: Callable[[str, str], tuple[Any, dict[str, Any]]], cfg: RunnableConfig):
            try:
                username, ctx = self.context(cfg)
                result, artifact = action(username, ctx["agent_code"])
                return json.dumps(result, ensure_ascii=False), artifact
            except Exception as exc:  # noqa: BLE001 - best-effort 模式下工具失败降级返回文本提示
                if not self.best_effort:
                    raise
                logger.warning("Memory v2 tool %s unavailable: %s", name, type(exc).__name__)
                return f"Memory service ({name}) is temporarily unavailable.", {}

        def invoke_search(
            query: str,
            memory_types: list[MemoryTypeLiteral] | None = None,
            layers: list[MemoryLayerLiteral] | None = None,
            top_k: int = 8,
            config: RunnableConfig = None,
        ):
            def _call(username: str, agent_code: str):
                payload: dict[str, Any] = {"query": query, "top_k": top_k}
                if memory_types:
                    payload["memory_types"] = list(memory_types)
                if layers:
                    payload["layers"] = list(layers)
                resp = self.manager.memory_v2_search(
                    payload, username=username, agent_code=agent_code, **self._request_options()
                )
                hits = _compact_search_items(resp.get("items", []))
                return {"hits": hits, "total": len(hits)}, {"personal_memory_hits": hits}

            return _run_tool("memory_search", _call, config)

        def invoke_read(
            memory_ids: list[str],
            include_details: bool = True,
            max_bytes: int | None = None,
            config: RunnableConfig = None,
        ):
            def _call(username: str, agent_code: str):
                payload: dict[str, Any] = {"memory_ids": list(memory_ids), "include_details": include_details}
                if max_bytes is not None:
                    payload["max_bytes"] = max_bytes
                resp = self.manager.memory_v2_read_records(
                    payload, username=username, agent_code=agent_code, **self._request_options()
                )
                return resp, {}

            return _run_tool("memory_read", _call, config)

        def invoke_catalog_browse(
            bucket_type: BucketTypeLiteral | None = None,
            domain_ids: list[str] | None = None,
            topic_ids: list[str] | None = None,
            page: int = 1,
            page_size: int = 20,
            snapshot_id: str | None = None,
            config: RunnableConfig = None,
        ):
            def _call(username: str, agent_code: str):
                payload: dict[str, Any] = {"page": page, "page_size": page_size}
                if bucket_type:
                    payload["bucket_type"] = bucket_type
                if domain_ids:
                    payload["domain_ids"] = list(domain_ids)
                if topic_ids:
                    payload["topic_ids"] = list(topic_ids)
                if snapshot_id:
                    payload["snapshot_id"] = snapshot_id
                resp = self.manager.memory_v2_catalog_browse(
                    payload, username=username, agent_code=agent_code, **self._request_options()
                )
                return resp, {}

            return _run_tool("memory_catalog_browse", _call, config)

        def invoke_write(
            memory_type: MemoryTypeLiteral,
            summary: str,
            details: str = "",
            conditions: str = "",
            visibility_scope: VisibilityScopeLiteral | None = None,
            config: RunnableConfig = None,
        ):
            def _call(username: str, agent_code: str):
                payload: dict[str, Any] = {
                    "memory_type": memory_type,
                    "summary": summary,
                    "details": details,
                    "conditions": conditions,
                }
                if visibility_scope:
                    payload["visibility_scope"] = visibility_scope
                resp = self.manager.memory_v2_create_record(
                    payload, username=username, agent_code=agent_code, **self._request_options()
                )
                return resp, {}

            return _run_tool("memory_write", _call, config)

        def invoke_update(
            memory_id: str,
            summary: str,
            details: str = "",
            conditions: str | None = None,
            config: RunnableConfig = None,
        ):
            def _call(username: str, agent_code: str):
                payload: dict[str, Any] = {"summary": summary, "details": details}
                if conditions is not None:
                    payload["conditions"] = conditions
                resp = self.manager.memory_v2_update_record(
                    memory_id, payload, username=username, agent_code=agent_code, **self._request_options()
                )
                return resp, {}

            return _run_tool("memory_update", _call, config)

        def invoke_forget(memory_id: str, config: RunnableConfig = None):
            def _call(username: str, agent_code: str):
                resp = self.manager.memory_v2_delete_record(
                    memory_id, username=username, agent_code=agent_code, **self._request_options()
                )
                return resp, {}

            return _run_tool("memory_forget", _call, config)

        return [
            StructuredTool.from_function(
                func=invoke_search,
                name="memory_search",
                description=(
                    "按语义与关键词混合检索个人与团队长期记忆。当问题涉及历史约定、用户偏好、系统约束或过往经验时调用；"
                    "若结果中 has_details=true 且需完整细节，再调用 memory_read。"
                ),
                args_schema=MemorySearchArgs,
                response_format="content_and_artifact",
            ),
            StructuredTool.from_function(
                func=invoke_read,
                name="memory_read",
                description="按 memory_id 批量精读完整记忆详情（details 与 conditions），用于渐进披露 L2 深挖。",
                args_schema=MemoryReadArgs,
                response_format="content_and_artifact",
            ),
            StructuredTool.from_function(
                func=invoke_catalog_browse,
                name="memory_catalog_browse",
                description="按域（domains）-> 主题（topics）-> 记忆（memories）三级目录渐进浏览长期记忆，适合宽泛盘点类问题。",
                args_schema=MemoryCatalogBrowseArgs,
                response_format="content_and_artifact",
            ),
            StructuredTool.from_function(
                func=invoke_write,
                name="memory_write",
                description="显式保存用户明确要求记住的长期偏好（user_profile）、稳定事实（fact）或排障经验（experience）。",
                args_schema=MemoryWriteArgs,
                response_format="content_and_artifact",
            ),
            StructuredTool.from_function(
                func=invoke_update,
                name="memory_update",
                description="修订已有记忆的摘要、详情或适用条件。",
                args_schema=MemoryUpdateArgs,
                response_format="content_and_artifact",
            ),
            StructuredTool.from_function(
                func=invoke_forget,
                name="memory_forget",
                description="遗忘已过时或用户明确要求删除的记忆。",
                args_schema=MemoryForgetArgs,
                response_format="content_and_artifact",
            ),
        ]

    def prepare(self, state: dict, config: RunnableConfig) -> dict:
        """开局加载 L0 静态上下文（画像 + 只读目录）并按需执行 L1 轻量预检索；失败时降级清空。"""
        prepared: dict[str, Any] = {
            "protocol": "v2",
            "scope": [],
            "profiles": [],
            "catalog_text": "",
            "hits": [],
        }
        try:
            scope, query = self.input_scope(state, config)
            if not scope:
                return {"personal_memory": prepared}
            username, ctx = self.context(config)
            options = self._request_options()

            context_bundle = self.manager.memory_v2_context(
                {"max_profiles": self.max_profiles},
                username=username,
                agent_code=ctx["agent_code"],
                **options,
            )
            prepared["scope"] = scope
            prepared["profiles"] = [
                _compact_record(item)
                for item in (context_bundle.get("profiles") or [])
                if isinstance(item, dict) and item.get("memory_id")
            ]
            prepared["catalog_text"] = str(context_bundle.get("catalog_text") or "").strip()

            if self.enable_prefetch_search and query.strip():
                search_resp = self.manager.memory_v2_search(
                    {"query": query[: self.max_query_chars], "top_k": self.max_memories},
                    username=username,
                    agent_code=ctx["agent_code"],
                    **options,
                )
                prepared["hits"] = _compact_search_items(
                    search_resp.get("items", []),
                    max_memories=self.max_memories,
                    max_context_chars=self.max_context_chars,
                )
        except Exception as exc:  # noqa: BLE001 - best-effort 预取失败不阻断对话
            if not self.best_effort:
                raise
            logger.warning("Memory v2 prepare unavailable: %s", type(exc).__name__)
            prepared = {"protocol": "v2", "scope": [], "profiles": [], "catalog_text": "", "hits": []}
        return {"personal_memory": prepared}

    def prepared_context(self, state: dict, config: RunnableConfig) -> dict[str, Any] | None:
        """返回经本轮作用域校验的 L0+L1 预备上下文，供 Prompt 中间件分块注入。"""
        try:
            scope, _ = self.input_scope(state, config)
            prepared = state.get("personal_memory") or {}
            if not scope or prepared.get("scope") != scope:
                return None
            profiles = prepared.get("profiles") or []
            catalog_text = str(prepared.get("catalog_text") or "").strip()
            hits = prepared.get("hits") or []
            if not profiles and not catalog_text and not hits:
                return None
            return {"profiles": profiles, "catalog_text": catalog_text, "hits": hits}
        except Exception:  # noqa: BLE001
            if not self.best_effort:
                raise
            return None

    def prepared_hits(self, state: dict, config: RunnableConfig) -> list[dict]:
        """兼容一期 `prepared_hits` 接口，返回本轮作用域校验通过的 L1 命中列表。"""
        ctx = self.prepared_context(state, config)
        return list(ctx["hits"]) if ctx else []

    @staticmethod
    def round_hits(messages: list) -> list[dict]:
        """收集本轮（最后一条 HumanMessage 之后）工具调用 artifact 产出的记忆检索命中。"""
        start = max((index for index, message in enumerate(messages) if isinstance(message, HumanMessage)), default=-1)
        hits: list[dict] = []
        for message in messages[start + 1 :]:
            if isinstance(message, ToolMessage) and isinstance(message.artifact, dict):
                hits.extend(message.artifact.get("personal_memory_hits", []))
        return hits

    def referenced_ids(self, answer: AIMessage, candidates: list[dict[str, Any]]) -> list[str]:
        """识别本轮回答实际引用的记忆 ID，避免把单纯检索命中误记为真实引用。"""
        allowed = {str(item.get("memory_id") or "") for item in candidates if item.get("memory_id")}
        if not allowed:
            return []
        explicit = answer.additional_kwargs.get("personal_memory_references")
        if explicit is not None:
            selected = explicit
        elif self.reference_model is not None:
            payload = {"answer": assistant_source_text(answer), "memories": candidates}
            result = audit_model(self.reference_model, timeout=self.reference_timeout).invoke(
                [
                    SystemMessage(
                        content=(
                            'Return JSON {"memory_ids": [...]}. Select only supplied memories whose concrete facts '
                            "or instructions are actually used in the completed answer. Mere retrieval or topic "
                            "overlap does not count. Return an empty list when uncertain."
                        )
                    ),
                    HumanMessage(content=json.dumps(payload, ensure_ascii=False)),
                ],
                config={"callbacks": [], "tags": ["memory-v2-reference-audit"]},
            )
            raw = str(result.content or "").strip()
            if raw.startswith("```") and raw.endswith("```"):
                raw = raw.split("\n", 1)[1].rsplit("```", 1)[0]
            selected = json.loads(raw)["memory_ids"]
        else:
            return []
        if not isinstance(selected, list) or any(not isinstance(key, str) or key not in allowed for key in selected):
            raise ValueError("Memory references must be IDs retrieved in this answer round")
        return sorted(set(selected))

    def complete(self, state: dict, config: RunnableConfig) -> dict:
        """图结束节点：上报实际引用记忆并将本轮完整 user/assistant 对话增量摄取到 memory-service。"""
        try:
            return self._complete(state, config)
        except Exception as exc:  # noqa: BLE001 - best-effort 结算失败不阻断对话返回
            if not self.best_effort:
                raise
            logger.warning("Memory v2 completion unavailable: %s", type(exc).__name__)
            return {}

    def _complete(self, state: dict, config: RunnableConfig) -> dict:
        messages = state.get("messages", [])
        if not messages or not is_complete_ai_message(messages[-1]):
            return {}
        answer = messages[-1]
        answer_text = assistant_source_text(answer).strip()
        if not answer_text:
            return {}

        username, ctx = self.context(config)
        options = self._request_options()
        session_id = ctx["session_id"]
        agent_code = ctx["agent_code"]

        # 1. 引用审计上报（仅对本轮真实用到的记忆计数续期）
        prepared = self.prepared_context(state, config) or {}
        candidates = list(prepared.get("profiles") or []) + list(prepared.get("hits") or []) + self.round_hits(messages)
        cited_ids: list[str] = []
        if candidates:
            try:
                cited_ids = self.referenced_ids(answer, candidates)
            except Exception as exc:  # noqa: BLE001 - 引用审计失败按无引用处理，不阻断增量摄取
                if not self.best_effort:
                    raise
                logger.warning("Memory v2 reference audit unavailable: %s", type(exc).__name__)
        for memory_id in cited_ids:
            try:
                self.manager.memory_v2_cite_record(
                    memory_id, username=username, agent_code=agent_code, **options
                )
            except Exception as exc:  # noqa: BLE001
                if not self.best_effort:
                    raise
                logger.warning("Memory v2 cite failed for %s: %s", memory_id, type(exc).__name__)

        # 2. 增量上报本轮最新用户输入与完整助手回答（后端按 message_id 幂等去重）
        last_human = next((item for item in reversed(messages) if isinstance(item, HumanMessage)), None)
        if last_human is not None and isinstance(last_human.content, str) and last_human.content.strip():
            user_text = last_human.content.strip()
            user_msg_id = str(
                last_human.id or f"u-{hashlib.sha256(f'{session_id}:{user_text}'.encode('utf-8')).hexdigest()[:16]}"
            )
            self.manager.memory_v2_ingest_turn(
                {
                    "session_id": session_id,
                    "message_id": user_msg_id,
                    "role": "user",
                    "content": user_text,
                    "auto_flush_inline": False,
                },
                username=username,
                agent_code=agent_code,
                **options,
            )

        assistant_msg_id = str(
            answer.id or f"a-{hashlib.sha256(f'{session_id}:{answer_text}'.encode('utf-8')).hexdigest()[:16]}"
        )
        self.manager.memory_v2_ingest_turn(
            {
                "session_id": session_id,
                "message_id": assistant_msg_id,
                "role": "assistant",
                "content": answer_text,
                "auto_flush_inline": False,
            },
            username=username,
            agent_code=agent_code,
            **options,
        )
        return {}
