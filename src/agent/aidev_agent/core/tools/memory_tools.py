# -*- coding: utf-8 -*-
"""记忆工具参数模型、结果裁剪器与 6 工具构建器。

职责聚焦：
- 定义 6 个记忆工具的 Pydantic 入参契约与幂等写入工具包装（`MemoryWriteTool`）。
- 提供 L0/L1 上下文精简裁剪函数（`_compact_record`、`_compact_search_items`）。
- 通过 `build_memory_tools` 将工具定义与 `MemoryRuntime` 编排解耦，只依赖精简的执行与幂等回调。
"""

import math
from collections.abc import Callable
from typing import Any, Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, model_validator

from aidev_agent.core.tools.memory_client import MemoryClient

TOOL_NAMES = {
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

ToolAction = Callable[[MemoryClient, dict[str, Any]], tuple[Any, dict[str, Any]]]
ToolRunner = Callable[[str, ToolAction, RunnableConfig | None], tuple[str, dict[str, Any]]]
IdempotencyKeyBuilder = Callable[[dict[str, Any], RunnableConfig | None, str | None], str | None]

__all__ = [
    "BucketTypeLiteral",
    "IdempotencyKeyBuilder",
    "MemoryCatalogBrowseArgs",
    "MemoryForgetArgs",
    "MemoryLayerLiteral",
    "MemoryReadArgs",
    "MemorySearchArgs",
    "MemoryTypeLiteral",
    "MemoryUpdateArgs",
    "MemoryWriteArgs",
    "MemoryWriteTool",
    "TOOL_NAMES",
    "ToolAction",
    "ToolRunner",
    "build_memory_tools",
]


class MemorySearchArgs(BaseModel):
    """按语义与关键词混合检索相关记忆。"""

    query: str = Field(..., min_length=1, max_length=2000, description="检索查询语句")
    memory_types: list[MemoryTypeLiteral] | None = Field(
        default=None, description="可选记忆类型过滤（user_profile / fact / experience）"
    )
    layers: list[MemoryLayerLiteral] | None = Field(default=None, description="可选层级过滤（source / derived）")
    top_k: int = Field(default=8, ge=1, le=20, description="返回最大条数")


class MemoryReadArgs(BaseModel):
    """按记忆 ID 批量精读完整详情（当检索摘要显示 has_details=True 时按需深挖）。"""

    memory_ids: list[str] = Field(..., min_length=1, max_length=20, description="待精读的 memory_id 列表")
    include_details: bool = Field(default=True, description="是否返回完整详情 details")
    max_bytes: int | None = Field(default=None, ge=512, le=65536, description="可选 UTF-8 字节预算上限")


class MemoryCatalogBrowseArgs(BaseModel):
    """按三级目录（域 -> 主题 -> 记忆列表）渐进探索已有记忆。"""

    bucket_type: BucketTypeLiteral | None = Field(
        default=None, description="可选桶类型过滤（user / agent_private / shared）"
    )
    domain_ids: list[str] | None = Field(default=None, description="可选领域 ID 列表（下钻主题层）")
    topic_ids: list[str] | None = Field(default=None, description="可选主题 ID 列表（下钻记忆层）")
    page: int = Field(default=1, ge=1, description="页码")
    page_size: int = Field(default=20, ge=1, le=20, description="每页条数")
    snapshot_id: str | None = Field(default=None, description="上一页返回的目录快照 ID")

    @model_validator(mode="after")
    def _reject_conflicting_levels(self) -> "MemoryCatalogBrowseArgs":
        if self.domain_ids and self.topic_ids:
            raise ValueError("domain_ids 与 topic_ids 不能同时传入，请按目录层级逐层下钻")
        return self


class MemoryWriteTool(StructuredTool):
    """绑定宿主工具调用标识与运行轮次标识，该标识不出现在模型可生成的参数中。"""

    @staticmethod
    def _bind_call_context(input: Any, config: RunnableConfig | None) -> RunnableConfig | None:
        configurable = dict((config or {}).get("configurable") or {})
        updated = False
        if isinstance(input, dict) and input.get("type") == "tool_call" and input.get("id"):
            configurable["memory_write_call_id"] = str(input["id"])
            updated = True
        run_id = (config or {}).get("run_id") or configurable.get("run_id")
        if run_id:
            configurable["memory_write_run_id"] = str(run_id)
            updated = True
        if not updated:
            return config
        merged = dict(config or {})
        merged["configurable"] = configurable
        return merged

    def invoke(self, input: Any, config: RunnableConfig | None = None, **kwargs: Any) -> Any:
        return super().invoke(input, config=self._bind_call_context(input, config), **kwargs)

    async def ainvoke(self, input: Any, config: RunnableConfig | None = None, **kwargs: Any) -> Any:
        return await super().ainvoke(input, config=self._bind_call_context(input, config), **kwargs)


class MemoryWriteArgs(BaseModel):
    """显式记住用户明确要求保存的长期偏好、关键事实或可复用经验（可见范围由控制面策略统一裁决）。"""

    model_config = ConfigDict(extra="forbid")

    memory_type: MemoryTypeLiteral = Field(..., description="记忆类型（user_profile / fact / experience）")
    summary: str = Field(..., min_length=1, max_length=4000, description="精炼结论或事实摘要")
    details: str = Field(default="", max_length=20000, description="可选详细说明或背景步骤")
    conditions: str = Field(
        default="",
        max_length=400,
        description="可选适用条件；仅 memory_type='experience' 允许填写，user_profile 与 fact 必须留空",
    )


class MemoryUpdateArgs(BaseModel):
    """修订已存在记忆的内容，保持单一事实源最新。"""

    memory_id: str = Field(..., min_length=1, max_length=128, description="待修订的记忆 ID")
    summary: str = Field(..., min_length=1, max_length=4000, description="修订后的摘要")
    details: str | None = Field(default=None, max_length=20000, description="省略保留原详情，空字符串清空详情")
    conditions: str | None = Field(
        default=None,
        max_length=400,
        description="可选修订后的适用条件；仅 experience 类型记忆允许填写",
    )


class MemoryForgetArgs(BaseModel):
    """遗忘已失效或用户要求删除的记忆。"""

    memory_id: str = Field(..., min_length=1, max_length=128, description="待遗忘的记忆 ID")


def _compact_record(record: dict[str, Any]) -> dict[str, Any]:
    """裁剪服务端完整记忆记录为适合注入 L0 上下文的精简结构。"""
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
    """裁剪 L1 混合检索命中为带来源标签、has_details 与字符预算约束的受控列表。"""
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
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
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


def _build_search_tool(run_tool: ToolRunner) -> StructuredTool:
    def invoke_search(
        query: str,
        memory_types: list[MemoryTypeLiteral] | None = None,
        layers: list[MemoryLayerLiteral] | None = None,
        top_k: int = 8,
        *,
        # langchain-core 仅对精确标注 RunnableConfig 的形参执行运行态注入
        config: RunnableConfig,
    ):
        def _call(client: MemoryClient, _ctx: dict[str, Any]):
            hits = _compact_search_items(client.search(query, top_k, memory_types, layers))
            return {"hits": hits, "total": len(hits)}, {"memory_hits": hits}

        return run_tool("memory_search", _call, config)

    return StructuredTool.from_function(
        func=invoke_search,
        name="memory_search",
        description=(
            "按语义与关键词混合检索个人与团队长期记忆。当问题涉及历史约定、用户偏好、系统约束或过往经验时调用；"
            "若结果中 has_details=true 且需完整细节，再调用 memory_read。"
        ),
        args_schema=MemorySearchArgs,
        response_format="content_and_artifact",
    )


def _build_read_tool(run_tool: ToolRunner, *, count_as_access: bool) -> StructuredTool:
    def invoke_read(
        memory_ids: list[str],
        include_details: bool = True,
        max_bytes: int | None = None,
        *,
        config: RunnableConfig,
    ):
        def _call(client: MemoryClient, _ctx: dict[str, Any]):
            response = client.read(memory_ids, include_details, max_bytes, count_as_access=count_as_access)
            # 从目录直接精读的条目也能作为证据参与可选审计，只记录实际返回给模型的内容
            evidence = [
                {
                    "memory_id": item["memory_id"],
                    "summary": item.get("content") or item.get("summary", ""),
                    "details": item.get("details") or "",
                    "conditions": item.get("conditions") or "",
                }
                for item in response.get("items") or []
                if isinstance(item, dict) and item.get("memory_id")
            ]
            return response, {"memory_hits": evidence}

        return run_tool("memory_read", _call, config)

    return StructuredTool.from_function(
        func=invoke_read,
        name="memory_read",
        description="按 memory_id 批量精读完整记忆详情（details 与 conditions），用于渐进披露 L2 深挖。",
        args_schema=MemoryReadArgs,
        response_format="content_and_artifact",
    )


def _build_catalog_browse_tool(run_tool: ToolRunner) -> StructuredTool:
    def invoke_catalog_browse(
        bucket_type: BucketTypeLiteral | None = None,
        domain_ids: list[str] | None = None,
        topic_ids: list[str] | None = None,
        page: int = 1,
        page_size: int = 20,
        snapshot_id: str | None = None,
        *,
        config: RunnableConfig,
    ):
        def _call(client: MemoryClient, _ctx: dict[str, Any]):
            return (
                client.browse(
                    page=page,
                    page_size=page_size,
                    bucket_type=bucket_type,
                    domain_ids=domain_ids,
                    topic_ids=topic_ids,
                    snapshot_id=snapshot_id,
                ),
                {},
            )

        return run_tool("memory_catalog_browse", _call, config)

    return StructuredTool.from_function(
        func=invoke_catalog_browse,
        name="memory_catalog_browse",
        description=(
            "按域（domains）-> 主题（topics）-> 记忆（memories）三级目录渐进浏览长期记忆，适合宽泛盘点类问题。"
        ),
        args_schema=MemoryCatalogBrowseArgs,
        response_format="content_and_artifact",
    )


def _build_write_tool(
    run_tool: ToolRunner,
    *,
    build_idempotency_key: IdempotencyKeyBuilder | None,
) -> StructuredTool:
    def invoke_write(
        memory_type: MemoryTypeLiteral,
        summary: str,
        details: str = "",
        conditions: str = "",
        *,
        config: RunnableConfig,
    ):
        def _call(client: MemoryClient, ctx: dict[str, Any]):
            call_id = ((config or {}).get("configurable") or {}).get("memory_write_call_id")
            key = build_idempotency_key(ctx, config, call_id) if build_idempotency_key is not None else None
            return (
                client.write(
                    memory_type=memory_type,
                    summary=summary,
                    details=details,
                    conditions=conditions,
                    idempotency_key=key,
                ),
                {},
            )

        return run_tool("memory_write", _call, config)

    return MemoryWriteTool.from_function(
        func=invoke_write,
        name="memory_write",
        description="显式保存用户明确要求记住的长期偏好（user_profile）、稳定事实（fact）或排障经验（experience）。",
        args_schema=MemoryWriteArgs,
        response_format="content_and_artifact",
    )


def _build_update_tool(run_tool: ToolRunner) -> StructuredTool:
    def invoke_update(
        memory_id: str,
        summary: str,
        details: str | None = None,
        conditions: str | None = None,
        *,
        config: RunnableConfig,
    ):
        def _call(client: MemoryClient, _ctx: dict[str, Any]):
            return client.update(memory_id, summary=summary, details=details, conditions=conditions), {}

        return run_tool("memory_update", _call, config)

    return StructuredTool.from_function(
        func=invoke_update,
        name="memory_update",
        description="修订已有记忆的摘要、详情或适用条件。",
        args_schema=MemoryUpdateArgs,
        response_format="content_and_artifact",
    )


def _build_forget_tool(run_tool: ToolRunner) -> StructuredTool:
    def invoke_forget(memory_id: str, *, config: RunnableConfig):
        def _call(client: MemoryClient, _ctx: dict[str, Any]):
            return client.forget(memory_id), {}

        return run_tool("memory_forget", _call, config)

    return StructuredTool.from_function(
        func=invoke_forget,
        name="memory_forget",
        description="遗忘已过时或用户明确要求删除的记忆。",
        args_schema=MemoryForgetArgs,
        response_format="content_and_artifact",
    )


def build_memory_tools(
    *,
    run_tool: ToolRunner,
    build_idempotency_key: IdempotencyKeyBuilder | None = None,
    count_read_as_access: bool = True,
) -> list[StructuredTool]:
    """构造 6 个渐进披露与读写记忆工具（`content_and_artifact` 格式，宿主锁定身份）。"""
    return [
        _build_search_tool(run_tool),
        _build_read_tool(run_tool, count_as_access=count_read_as_access),
        _build_catalog_browse_tool(run_tool),
        _build_write_tool(run_tool, build_idempotency_key=build_idempotency_key),
        _build_update_tool(run_tool),
        _build_forget_tool(run_tool),
    ]
