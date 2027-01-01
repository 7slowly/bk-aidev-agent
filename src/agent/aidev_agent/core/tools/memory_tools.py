# -*- coding: utf-8 -*-
"""记忆工具扁平参数模型、紧凑纯文本格式化器与静态固定 5 工具（只读态固定 2 工具）构建器。

设计约定：
- 全部工具入参扁平，零 `anyOf`/`null` 嵌套，禁止 `extra="forbid"`（忽略弱模型误传字段）。
- 全部工具返回面向大模型阅读优化的紧凑纯文本，不泄漏原始 JSON 或内部元数据噪声。
- 读写态固定暴露 5 工具：`memory_search`、`memory_read`、`memory_browse`、`memory_save`、`memory_forget`；
  只读态固定暴露 2 工具：`memory_search`、`memory_read`。
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from typing import Any, Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, field_validator

from aidev_agent.core.tools.memory_client import MemoryClient, MemoryValidationError

TOOL_NAMES: frozenset[str] = frozenset(
    {
        "memory_search",
        "memory_read",
        "memory_browse",
        "memory_save",
        "memory_forget",
    }
)
READ_ONLY_TOOL_NAMES: frozenset[str] = frozenset({"memory_search", "memory_read"})
_MEMORY_ID_SPLIT_RE = re.compile(r"[\s,，;；]+")
_MAX_READ_IDS = 20

MemoryTypeLiteral = Literal["fact", "user_profile", "experience"]
ShareScopeLiteral = Literal["auto", "local", "shared"]

ToolAction = Callable[[MemoryClient, dict[str, Any]], tuple[str, dict[str, Any]]]
ToolRunner = Callable[[str, ToolAction, RunnableConfig | None], tuple[str, dict[str, Any]]]
IdempotencyKeyBuilder = Callable[[dict[str, Any], RunnableConfig | None, str | None], str | None]

__all__ = [
    "IdempotencyKeyBuilder",
    "MemoryBrowseArgs",
    "MemoryForgetArgs",
    "MemoryReadArgs",
    "MemorySaveArgs",
    "MemorySaveTool",
    "MemorySearchArgs",
    "MemoryTypeLiteral",
    "READ_ONLY_TOOL_NAMES",
    "ShareScopeLiteral",
    "TOOL_NAMES",
    "ToolAction",
    "ToolRunner",
    "build_memory_tools",
    "format_browse_result",
    "format_forget_result",
    "format_hits_text",
    "format_profiles_text",
    "format_read_result",
    "format_save_result",
    "format_search_result",
]


def _parse_memory_ids(raw: str | list[str]) -> list[str]:
    """解析单个、逗号分隔或列表形态的 memory_id，去重保序并限制上限。"""
    tokens: list[str] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                tokens.extend(seg for seg in _MEMORY_ID_SPLIT_RE.split(item.strip()) if seg)
    elif isinstance(raw, str):
        tokens.extend(seg for seg in _MEMORY_ID_SPLIT_RE.split(raw.strip()) if seg)
    deduped = list(dict.fromkeys(tokens))
    if not deduped:
        raise MemoryValidationError("memory_ids 不能为空，请提供至少一个 memory_id")
    return deduped[:_MAX_READ_IDS]


class MemorySearchArgs(BaseModel):
    """按语义与关键词混合检索相关记忆。"""

    model_config = ConfigDict(extra="ignore")

    query: str = Field(..., min_length=1, max_length=2000, description="检索关键词或自然语言问题")
    top_k: int = Field(default=5, ge=1, le=20, description="最多返回条数，默认 5")


class MemoryReadArgs(BaseModel):
    """按记忆 ID 批量精读完整详情（支持单个 ID、逗号分隔多 ID 或字符串列表）。"""

    model_config = ConfigDict(extra="ignore")

    memory_ids: str = Field(
        ...,
        min_length=1,
        max_length=2000,
        description="待精读的 memory_id；多个 ID 用英文逗号分隔，例如 'm1,m2'",
    )

    @field_validator("memory_ids", mode="before")
    @classmethod
    def _coerce_memory_ids(cls, value: Any) -> str:
        """兼容模型传入列表或字符串，保持对外入参 Schema 扁平无 anyOf/null。"""
        if isinstance(value, list):
            parts = [str(item).strip() for item in value if isinstance(item, str) and item.strip()]
            return ",".join(parts)
        return value


class MemoryBrowseArgs(BaseModel):
    """按统一目录节点与游标渐进浏览长期记忆。"""

    model_config = ConfigDict(extra="ignore")

    node_id: str = Field(
        default="",
        max_length=256,
        description="要展开的目录节点 ID（来自 L0 记忆目录或上次浏览结果）；留空查看顶层域列表",
    )
    cursor: str = Field(
        default="",
        max_length=256,
        description="翻页游标（来自上次浏览返回的 next_cursor）；浏览首页留空",
    )


class MemorySaveTool(StructuredTool):
    """绑定宿主工具调用标识与运行轮次标识，用于幂等保存，该标识不暴露给模型参数。"""

    @staticmethod
    def _bind_call_context(input: Any, config: RunnableConfig | None) -> RunnableConfig | None:
        configurable = dict((config or {}).get("configurable") or {})
        updated = False
        if isinstance(input, dict) and input.get("type") == "tool_call" and input.get("id"):
            configurable["memory_save_call_id"] = str(input["id"])
            updated = True
        run_id = (config or {}).get("run_id") or configurable.get("run_id")
        if run_id:
            configurable["memory_save_run_id"] = str(run_id)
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


class MemorySaveArgs(BaseModel):
    """保存或原子替换单条个人长期记忆（团队记忆仅只读，不可写入）。"""

    model_config = ConfigDict(extra="ignore")

    summary: str = Field(..., min_length=1, max_length=4000, description="精炼结论、用户偏好或稳定事实摘要")
    details: str = Field(default="", max_length=20000, description="可选详细背景、步骤或适用条件")
    replace_memory_id: str = Field(
        default="",
        max_length=128,
        description="可选：若要更新替换某条已有个人记忆，填其 memory_id；新增则留空",
    )
    memory_type: MemoryTypeLiteral = Field(
        default="fact",
        description="记忆类型：fact（默认）/ user_profile / experience（传 replace_memory_id 时自动沿用原记录类型）",
    )
    share_scope: ShareScopeLiteral = Field(
        default="auto",
        description="个人记忆默认保存到指定库。工作台可用 local 限定当前项目或用 shared 跨项目共享",
    )


class MemoryForgetArgs(BaseModel):
    """遗忘已失效或用户要求删除的个人记忆。"""

    model_config = ConfigDict(extra="ignore")

    memory_id: str = Field(..., min_length=1, max_length=128, description="待遗忘的个人记忆 ID")


def _compact_record(record: dict[str, Any]) -> dict[str, Any]:
    """裁剪服务端完整记忆记录为适合缓存与格式化输出的精简结构。"""
    return {
        "memory_id": str(record.get("memory_id") or ""),
        "memory_type": str(record.get("memory_type") or ""),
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
    """裁剪 L1 混合检索命中为带来源标签、详情标记与字符预算约束的精简列表。"""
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
            "source_label": str(item.get("source_label") or record.get("source_label") or ""),
            "summary": clipped_summary,
            "score": round(float(score), 4),
            "has_details": bool(item.get("has_details", False)),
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


def _format_tag(source_label: str, memory_type: str = "") -> str:
    parts = [part.strip() for part in (source_label, memory_type) if str(part or "").strip()]
    return f" ({' | '.join(parts)})" if parts else ""


def format_profiles_text(profiles: list[dict[str, Any]]) -> str:
    """将 L0 长期画像格式化为紧凑纯文本列表。"""
    lines: list[str] = []
    for item in profiles or []:
        mid = str(item.get("memory_id") or "").strip()
        summary = str(item.get("summary") or "").strip()
        if not mid or not summary:
            continue
        tag = _format_tag(str(item.get("source_label") or ""))
        lines.append(f"- [{mid}]{tag} {summary}")
    return "\n".join(lines)


def format_hits_text(hits: list[dict[str, Any]]) -> str:
    """将 L1 预检索命中格式化为紧凑纯文本列表。"""
    lines: list[str] = []
    for item in hits or []:
        mid = str(item.get("memory_id") or "").strip()
        summary = str(item.get("summary") or "").strip()
        if not mid or not summary:
            continue
        tag = _format_tag(str(item.get("source_label") or ""), str(item.get("memory_type") or ""))
        detail_hint = " [有详情，可调用 memory_read]" if item.get("has_details") else ""
        lines.append(f"- [{mid}]{tag} {summary}{detail_hint}")
        conditions = str(item.get("conditions") or "").strip()
        if conditions:
            lines.append(f"  适用条件: {conditions}")
    return "\n".join(lines)


def format_search_result(hits: list[dict[str, Any]]) -> str:
    """将 memory_search 结果格式化为紧凑纯文本。"""
    if not hits:
        return "未检索到相关记忆。"
    return f"检索到 {len(hits)} 条相关记忆：\n" + format_hits_text(hits)


def format_read_result(response: dict[str, Any]) -> str:
    """将 memory_read 精读结果格式化为紧凑纯文本。"""
    items = [item for item in (response.get("items") or []) if isinstance(item, dict) and item.get("memory_id")]
    if not items:
        return "未找到指定的记忆条目。"
    blocks: list[str] = []
    for item in items:
        mid = str(item.get("memory_id") or "").strip()
        tag = _format_tag(str(item.get("source_label") or ""), str(item.get("memory_type") or ""))
        lines = [f"[{mid}]{tag}"]
        content = str(item.get("content") or item.get("summary") or "").strip()
        if content:
            lines.append(f"摘要: {content}")
        details = str(item.get("details") or "").strip()
        if details:
            lines.append(f"详情: {details}")
        conditions = str(item.get("conditions") or "").strip()
        if conditions:
            lines.append(f"适用条件: {conditions}")
        if item.get("truncated"):
            lines.append("（该条目已按字节预算截断）")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def format_browse_result(response: dict[str, Any]) -> str:
    """将 memory_browse 目录浏览结果格式化为紧凑纯文本，精确匹配服务端三层结构并保留 node_id 与 next_cursor。"""
    level = str(response.get("level") or "domains")
    sections = response.get("sections") or []
    if not sections:
        hint = str(response.get("next_hint") or "").strip()
        return hint or "当前目录下暂无记忆条目。"

    lines: list[str] = [f"目录层级: {level}"]
    for section in sections:
        if not isinstance(section, dict):
            continue
        entries = section.get("items")
        if isinstance(entries, list):
            sec_name = str(section.get("name") or section.get("title") or "").strip()
            sec_label = str(section.get("source_label") or "").strip()
            header = f"{sec_name} ({sec_label})" if sec_name and sec_label else (sec_name or sec_label)
            if header:
                lines.append(f"\n[{header}]")
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                node_id = str(entry.get("node_id") or entry.get("topic_id") or "").strip()
                memory_id = str(entry.get("memory_id") or "").strip()
                if memory_id:
                    text = str(entry.get("preview") or entry.get("summary") or entry.get("name") or "").strip()
                    tag = _format_tag(str(entry.get("source_label") or ""), str(entry.get("memory_type") or ""))
                    detail_hint = " [有详情，可调用 memory_read]" if entry.get("has_details") else ""
                    lines.append(f"- [{memory_id}]{tag} {text}{detail_hint}")
                elif node_id:
                    name = str(entry.get("name") or entry.get("title") or "").strip()
                    summary = str(entry.get("summary") or "").strip()
                    count = entry.get("memory_count")
                    count_suffix = f" ({count}条)" if isinstance(count, int) else ""
                    summary_suffix = f" — {summary}" if summary else ""
                    lines.append(f"- {name}{count_suffix} [node_id={node_id}]{summary_suffix}")
        else:
            node_id = str(section.get("node_id") or section.get("domain_id") or section.get("section_id") or "").strip()
            name = str(section.get("name") or section.get("title") or "").strip()
            label = str(section.get("source_label") or "").strip()
            summary = str(section.get("summary") or "").strip()
            topic_count = section.get("topic_count")
            mem_count = section.get("memory_count")
            if isinstance(topic_count, int):
                count_suffix = f" ({topic_count}个主题)"
            elif isinstance(mem_count, int):
                count_suffix = f" ({mem_count}条)"
            else:
                count_suffix = ""
            tag = _format_tag(label)
            id_suffix = f" [node_id={node_id}]" if node_id else ""
            summary_suffix = f" — {summary}" if summary else ""
            if name or node_id:
                lines.append(f"- {name}{tag}{count_suffix}{id_suffix}{summary_suffix}")

    if response.get("has_more") and response.get("next_cursor"):
        lines.append(f"\n还有更多结果，翻页请传 cursor={response['next_cursor']}")
    if response.get("stale_snapshot"):
        lines.append("提示: 目录快照已刷新，建议重新从顶层浏览。")
    next_hint = str(response.get("next_hint") or "").strip()
    if next_hint:
        lines.append(f"提示: {next_hint}")
    return "\n".join(lines)


def format_save_result(response: dict[str, Any]) -> str:
    """将 memory_save 写入结果格式化为紧凑纯文本。"""
    action = str(response.get("action") or "ADD").upper()
    record = response.get("record") if isinstance(response.get("record"), dict) else {}
    memory_id = str(record.get("memory_id") or "").strip()
    summary = str(record.get("summary") or "").strip()
    reason = str(response.get("reason") or "").strip()

    if action in {"NOOP", "SKIP"}:
        suffix = f"：{reason}" if reason else ""
        id_part = f" [{memory_id}]" if memory_id else ""
        return f"记忆未变更{id_part}（{action}）{suffix}。"
    verb = "已更新替换记忆" if action == "UPDATE" else "已保存记忆"
    id_part = f" [{memory_id}]" if memory_id else ""
    summary_part = f"：{summary}" if summary else ""
    return f"{verb}{id_part}（动作: {action}）{summary_part}"


def format_forget_result(response: dict[str, Any]) -> str:
    """将 memory_forget 遗忘结果格式化为紧凑纯文本。"""
    memory_id = str(response.get("memory_id") or "").strip()
    status = str(response.get("status") or "inactive").strip()
    return f"已遗忘记忆 [{memory_id}]（状态: {status}）。"


def _build_search_tool(run_tool: ToolRunner) -> StructuredTool:
    def invoke_search(
        query: str,
        top_k: int = 5,
        *,
        config: RunnableConfig,
    ):
        def _call(client: MemoryClient, _ctx: dict[str, Any]):
            hits = _compact_search_items(client.search(query, top_k))
            return format_search_result(hits), {"memory_hits": hits}

        return run_tool("memory_search", _call, config)

    return StructuredTool.from_function(
        func=invoke_search,
        name="memory_search",
        description=(
            "按语义与关键词混合检索个人与团队长期记忆。涉及历史约定、用户偏好、系统约束或过往经验时调用；"
            "若结果提示有详情且需深挖，再调用 memory_read。"
        ),
        args_schema=MemorySearchArgs,
        response_format="content_and_artifact",
    )


def _build_read_tool(run_tool: ToolRunner, *, count_as_access: bool) -> StructuredTool:
    def invoke_read(
        memory_ids: str,
        *,
        config: RunnableConfig,
    ):
        def _call(client: MemoryClient, _ctx: dict[str, Any]):
            parsed_ids = _parse_memory_ids(memory_ids)
            response = client.read(parsed_ids, include_details=True, max_bytes=None, count_as_access=count_as_access)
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
            return format_read_result(response), {"memory_hits": evidence}

        return run_tool("memory_read", _call, config)

    return StructuredTool.from_function(
        func=invoke_read,
        name="memory_read",
        description="按 memory_id 批量精读记忆的完整摘要、详情与适用条件（多 ID 用英文逗号分隔）。",
        args_schema=MemoryReadArgs,
        response_format="content_and_artifact",
    )


def _build_browse_tool(run_tool: ToolRunner) -> StructuredTool:
    def invoke_browse(
        node_id: str = "",
        cursor: str = "",
        *,
        config: RunnableConfig,
    ):
        def _call(client: MemoryClient, _ctx: dict[str, Any]):
            response = client.browse(node_id=node_id, cursor=cursor)
            return format_browse_result(response), {}

        return run_tool("memory_browse", _call, config)

    return StructuredTool.from_function(
        func=invoke_browse,
        name="memory_browse",
        description=(
            "按目录节点渐进浏览长期记忆（使用 L0 目录或上次浏览返回的 node_id 下钻，使用 cursor 翻页），"
            "适合宽泛盘点类问题。"
        ),
        args_schema=MemoryBrowseArgs,
        response_format="content_and_artifact",
    )


def _build_save_tool(
    run_tool: ToolRunner,
    *,
    build_idempotency_key: IdempotencyKeyBuilder | None,
) -> StructuredTool:
    def invoke_save(
        summary: str,
        details: str = "",
        replace_memory_id: str = "",
        memory_type: MemoryTypeLiteral = "fact",
        share_scope: ShareScopeLiteral = "auto",
        *,
        config: RunnableConfig,
    ):
        def _call(client: MemoryClient, ctx: dict[str, Any]):
            call_id = ((config or {}).get("configurable") or {}).get("memory_save_call_id")
            key = build_idempotency_key(ctx, config, call_id) if build_idempotency_key is not None else None
            response = client.save(
                summary=summary,
                details=details,
                memory_type=memory_type,
                replace_memory_id=replace_memory_id,
                share_scope=share_scope,
                idempotency_key=key,
            )
            return format_save_result(response), {}

        return run_tool("memory_save", _call, config)

    return MemorySaveTool.from_function(
        func=invoke_save,
        name="memory_save",
        description=(
            "保存或更新个人长期记忆（团队记忆仅只读，不可修改）。"
            "更新已有个人记忆时传入 replace_memory_id 实现原子替换。"
        ),
        args_schema=MemorySaveArgs,
        response_format="content_and_artifact",
    )


def _build_forget_tool(run_tool: ToolRunner) -> StructuredTool:
    def invoke_forget(memory_id: str, *, config: RunnableConfig):
        def _call(client: MemoryClient, _ctx: dict[str, Any]):
            return format_forget_result(client.forget(memory_id)), {}

        return run_tool("memory_forget", _call, config)

    return StructuredTool.from_function(
        func=invoke_forget,
        name="memory_forget",
        description="遗忘已过时或用户明确要求删除的个人记忆（无法删除团队记忆）。",
        args_schema=MemoryForgetArgs,
        response_format="content_and_artifact",
    )


def build_memory_tools(
    *,
    run_tool: ToolRunner,
    build_idempotency_key: IdempotencyKeyBuilder | None = None,
    count_read_as_access: bool = True,
    read_only: bool = False,
    can_read: bool = True,
) -> list[StructuredTool]:
    """按读写权限提供对应工具，自动学习独立控制。"""
    if not can_read:
        return [] if read_only else [_build_save_tool(run_tool, build_idempotency_key=build_idempotency_key)]
    read_tools = [
        _build_search_tool(run_tool),
        _build_read_tool(run_tool, count_as_access=count_read_as_access),
    ]
    if read_only:
        return read_tools
    return [
        *read_tools,
        _build_browse_tool(run_tool),
        _build_save_tool(run_tool, build_idempotency_key=build_idempotency_key),
        _build_forget_tool(run_tool),
    ]
