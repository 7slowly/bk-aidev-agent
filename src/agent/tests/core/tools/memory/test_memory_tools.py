# -*- coding: utf-8 -*-
"""build_memory_tools 与记忆工具参数模型独立公开接口单测。"""

from __future__ import annotations

import json
from typing import Any

import pytest
from langchain_core.messages import ToolMessage

from aidev_agent.core.tools.memory_client import MemoryClient
from aidev_agent.core.tools.memory_tools import (
    TOOL_NAMES,
    _compact_record,
    _compact_search_items,
    build_memory_tools,
)


class _RecordingTransport:
    """记录请求并返回符合 REST v2 契约的最小响应。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def memory_request(
        self,
        method: str,
        subpath: str,
        *,
        username: str,
        agent_code: str = "",
        payload: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "method": method,
                "subpath": subpath,
                "username": username,
                "agent_code": agent_code,
                "payload": payload,
                "headers": headers,
                "timeout": timeout,
            }
        )
        if method == "POST" and subpath == "search":
            return {
                "items": [
                    {
                        "record": {
                            "memory_id": "m-1",
                            "memory_type": "fact",
                            "bucket_type": "user",
                            "summary": "使用 uv 管理依赖",
                        },
                        "composite_score": 0.88,
                        "has_details": True,
                        "source_label": "[来自本智能体]",
                    }
                ]
            }
        if method == "POST" and subpath == "records/read":
            return {
                "items": [
                    {
                        "memory_id": "m-1",
                        "content": "使用 uv 管理依赖",
                        "details": "统一执行 uv run pytest",
                        "conditions": "",
                    }
                ]
            }
        if method == "POST" and subpath == "catalog/browse":
            return {"snapshot_id": "s-1", "level": "domains", "sections": [], "page": 1, "page_size": 20, "total": 0}
        if method == "POST" and subpath == "records":
            return {"record": {"memory_id": "m-new", **(payload or {})}, "action": "ADD"}
        if method == "PATCH" and subpath.startswith("records/"):
            return {"memory_id": "m-1-v2", **(payload or {})}
        if method == "DELETE" and subpath.startswith("records/"):
            return {"memory_id": subpath.split("/", 1)[1], "status": "inactive"}
        raise AssertionError(f"未预期请求: {method} {subpath}")


def _make_runner(transport: _RecordingTransport):
    client = MemoryClient(transport, "alice", "agent-a", 5.0, write_timeout=15.0)
    ctx = {"session_id": "sess-1", "username": "alice", "agent_code": "agent-a", "messages": []}

    def _run_tool(name: str, action, config):
        del name, config
        result, artifact = action(client, ctx)
        return json.dumps(result, ensure_ascii=False), artifact

    return _run_tool


@pytest.mark.parametrize("count_read_as_access", [True, False])
def test_build_memory_tools_wires_count_as_access_and_idempotency_key(count_read_as_access):
    transport = _RecordingTransport()
    seen_keys: list[tuple[str, str | None]] = []

    def _build_key(ctx, config, call_id):
        del config
        seen_keys.append((ctx["session_id"], call_id))
        return f"idem-{call_id}" if call_id else None

    tools = {
        tool.name: tool
        for tool in build_memory_tools(
            run_tool=_make_runner(transport),
            build_idempotency_key=_build_key,
            count_read_as_access=count_read_as_access,
        )
    }
    assert set(tools.keys()) == TOOL_NAMES

    # memory_read 透传 count_read_as_access，并返回 memory_hits 证据 artifact
    read_msg = tools["memory_read"].invoke(
        {"type": "tool_call", "id": "call-read", "name": "memory_read", "args": {"memory_ids": ["m-1"]}}
    )
    assert isinstance(read_msg, ToolMessage)
    assert transport.calls[-1]["subpath"] == "records/read"
    assert transport.calls[-1]["payload"]["count_as_access"] is count_read_as_access
    assert read_msg.artifact["memory_hits"][0]["details"] == "统一执行 uv run pytest"

    # memory_write 通过 MemoryWriteTool 自动绑定 tool_call.id 并传入自定义幂等键生成器
    tools["memory_write"].invoke(
        {
            "type": "tool_call",
            "id": "call-write-1",
            "name": "memory_write",
            "args": {"memory_type": "fact", "summary": "偏好简洁输出"},
        }
    )
    assert seen_keys == [("sess-1", "call-write-1")]
    assert transport.calls[-1]["payload"]["idempotency_key"] == "idem-call-write-1"

    # 其余 4 个工具均可独立通过 runner 正常工作
    search_msg = tools["memory_search"].invoke(
        {"type": "tool_call", "id": "call-search", "name": "memory_search", "args": {"query": "uv"}}
    )
    assert search_msg.artifact["memory_hits"][0]["memory_id"] == "m-1"
    assert json.loads(tools["memory_catalog_browse"].invoke({}))["snapshot_id"] == "s-1"
    assert json.loads(tools["memory_update"].invoke({"memory_id": "m-1", "summary": "新摘要"}))["memory_id"] == "m-1-v2"
    assert json.loads(tools["memory_forget"].invoke({"memory_id": "m-1"}))["status"] == "inactive"


def test_compact_helpers_enforce_budget_and_dedupe():
    rec = _compact_record({"memory_id": "m-1", "memory_type": "fact", "summary": "hello", "extra": "ignored"})
    assert set(rec.keys()) == {"memory_id", "memory_type", "bucket_type", "source_label", "summary", "conditions"}

    items = [
        {"record": {"memory_id": "m-1", "summary": "123456"}, "composite_score": 0.9, "has_details": True},
        {"record": {"memory_id": "m-1", "summary": "dup"}, "composite_score": 0.8},
        {"record": {"memory_id": "m-2", "summary": "abcdef"}, "composite_score": float("nan")},
    ]
    hits = _compact_search_items(items, max_memories=5, max_context_chars=8)
    assert [h["memory_id"] for h in hits] == ["m-1", "m-2"]
    assert hits[0]["summary"] == "123456"
    assert hits[1]["summary"] == "ab"
    assert hits[1]["score"] == 0.0
