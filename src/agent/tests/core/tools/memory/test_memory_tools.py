# -*- coding: utf-8 -*-
"""build_memory_tools、静态固定 5/2 工具扁平 Schema 与紧凑纯文本格式化器单测。"""

from __future__ import annotations

import json
from typing import Any

import pytest
from aidev_agent.core.tools.memory_client import MemoryClient, MemoryValidationError
from aidev_agent.core.tools.memory_tools import (
    READ_ONLY_TOOL_NAMES,
    TOOL_NAMES,
    MemorySaveArgs,
    _compact_record,
    _compact_search_items,
    build_memory_tools,
    format_save_result,
)
from langchain_core.messages import ToolMessage


class _RecordingTransport:
    """记录请求并返回符合纯三维 REST v1 契约的最小响应。"""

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
                            "summary": "使用 uv 管理依赖",
                        },
                        "composite_score": 0.88,
                        "has_details": True,
                        "source_label": "当前助手",
                    }
                ]
            }
        if method == "POST" and subpath == "records/read":
            return {
                "items": [
                    {
                        "memory_id": "m-1",
                        "source_label": "当前助手",
                        "memory_type": "fact",
                        "content": "使用 uv 管理依赖",
                        "details": "统一执行 uv run pytest",
                        "conditions": "",
                    }
                ]
            }
        if method == "POST" and subpath == "catalog/browse":
            return {
                "snapshot_id": "s-1",
                "level": "domains",
                "sections": [
                    {
                        "node_id": "app:d-1",
                        "domain_id": "app:d-1",
                        "source_label": "当前助手",
                        "name": "工程规范",
                        "summary": "常用开发基线",
                        "topic_count": 2,
                    }
                ],
                "page": 1,
                "page_size": 20,
                "total_items": 1,
                "has_more": True,
                "next_cursor": "s-1:2",
                "truncated": False,
                "stale_snapshot": False,
                "next_hint": "传入 domain_id 到 node_id 展开主题。",
            }
        if method == "POST" and subpath == "records":
            replace_id = (payload or {}).get("replace_memory_id") or ""
            return {
                "record": {
                    "memory_id": "m-replaced" if replace_id else "m-new",
                    "summary": (payload or {}).get("summary", ""),
                },
                "action": "UPDATE" if replace_id else "ADD",
                "reason": "",
            }
        if method == "DELETE" and subpath.startswith("records/"):
            return {"memory_id": subpath.split("/", 1)[1], "status": "inactive"}
        raise AssertionError(f"未预期请求: {method} {subpath}")


def _make_runner(transport: _RecordingTransport):
    client = MemoryClient(transport, "alice", "agent-a", 5.0, write_timeout=15.0)
    ctx = {"session_id": "sess-1", "username": "alice", "agent_code": "agent-a", "messages": []}

    def _run_tool(name: str, action, config):
        del name, config
        result, artifact = action(client, ctx)
        return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False), artifact

    return _run_tool


def _assert_no_anyof_or_null(schema: dict[str, Any]) -> None:
    """递归断言工具入参 JSON Schema 扁平无 anyOf/null。"""
    assert "anyOf" not in schema
    assert "oneOf" not in schema
    assert schema.get("type") != "null"
    for val in schema.values():
        if isinstance(val, dict):
            _assert_no_anyof_or_null(val)
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, dict):
                    _assert_no_anyof_or_null(item)


def test_five_flat_tools_schemas_have_zero_anyof_null_and_ignore_extra_fields():
    transport = _RecordingTransport()
    tools = build_memory_tools(run_tool=_make_runner(transport))
    assert {t.name for t in tools} == TOOL_NAMES
    assert len(tools) == 5

    for tool in tools:
        schema = tool.args_schema.model_json_schema()
        _assert_no_anyof_or_null(schema)
        assert tool.args_schema.model_config.get("extra") == "ignore"

    # 只读态固定暴露 2 工具（memory_search + memory_read）
    ro_tools = build_memory_tools(run_tool=_make_runner(transport), read_only=True)
    assert {t.name for t in ro_tools} == READ_ONLY_TOOL_NAMES
    assert len(ro_tools) == 2


@pytest.mark.parametrize("count_read_as_access", [True, False])
def test_build_memory_tools_wires_count_as_access_idempotency_and_plain_text(count_read_as_access):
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

    # memory_read 兼容逗号分隔字符串与列表，透传 count_as_access，返回紧凑纯文本与 evidence artifact
    read_msg = tools["memory_read"].invoke(
        {"type": "tool_call", "id": "call-read", "name": "memory_read", "args": {"memory_ids": ["m-1"]}}
    )
    assert isinstance(read_msg, ToolMessage)
    assert transport.calls[-1]["subpath"] == "records/read"
    assert transport.calls[-1]["payload"]["count_as_access"] is count_read_as_access
    assert read_msg.artifact["memory_hits"][0]["details"] == "统一执行 uv run pytest"
    assert "统一执行 uv run pytest" in read_msg.content
    assert not read_msg.content.lstrip().startswith("{")

    # memory_save 通过 MemorySaveTool 自动绑定 tool_call.id 并支持 replace_memory_id 原子替换
    save_msg = tools["memory_save"].invoke(
        {
            "type": "tool_call",
            "id": "call-save-1",
            "name": "memory_save",
            "args": {
                "summary": "偏好简洁输出",
                "memory_type": "fact",
                "replace_memory_id": "m-old",
                "hallucinated_extra_key": "ignored",
            },
        }
    )
    assert seen_keys == [("sess-1", "call-save-1")]
    assert transport.calls[-1]["payload"]["idempotency_key"] == "idem-call-save-1"
    assert transport.calls[-1]["payload"]["replace_memory_id"] == "m-old"
    assert "m-replaced" in save_msg.content
    assert "UPDATE" in save_msg.content

    # memory_search / memory_browse / memory_forget 全部输出紧凑纯文本
    search_msg = tools["memory_search"].invoke(
        {"type": "tool_call", "id": "call-search", "name": "memory_search", "args": {"query": "uv"}}
    )
    assert search_msg.artifact["memory_hits"][0]["memory_id"] == "m-1"
    assert "[m-1]" in search_msg.content
    assert "有详情" in search_msg.content

    browse_text = tools["memory_browse"].invoke({"node_id": "", "cursor": ""})
    assert "node_id=app:d-1" in browse_text
    assert "cursor=s-1:2" in browse_text

    forget_text = tools["memory_forget"].invoke({"memory_id": "m-1"})
    assert "m-1" in forget_text and "inactive" in forget_text


def test_compact_helpers_enforce_budget_and_dedupe():
    rec = _compact_record({"memory_id": "m-1", "memory_type": "fact", "summary": "hello", "extra": "ignored"})
    assert set(rec.keys()) == {"memory_id", "memory_type", "source_label", "summary", "conditions"}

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


def test_format_save_result_distinguishes_skip_and_noop_from_saved():
    """服务端消解去重或私密块丢弃返回 action=SKIP 时，严禁误报“已保存记忆”。"""
    skip_text = format_save_result({"action": "SKIP", "record": None, "reason": "语义完全重复，已由消解跳过"})
    assert "记忆未变更" in skip_text
    assert "SKIP" in skip_text
    assert "语义完全重复" in skip_text
    assert "已保存" not in skip_text

    noop_text = format_save_result({"action": "NOOP", "record": {"memory_id": "m-1"}, "reason": "idempotent"})
    assert "记忆未变更" in noop_text
    assert "[m-1]" in noop_text
    assert "已保存" not in noop_text


def test_memory_save_share_scope_passthrough_and_flat_schema():
    """验证 memory_save 仅在显式指定 local/shared 时透传 share_scope，且入参 Schema 保持扁平无 anyOf/null。"""
    transport = _RecordingTransport()
    tools = {t.name: t for t in build_memory_tools(run_tool=_make_runner(transport), read_only=False)}

    schema = MemorySaveArgs.model_json_schema()
    _assert_no_anyof_or_null(schema)
    assert schema["properties"]["share_scope"]["enum"] == ["auto", "local", "shared"]

    tools["memory_save"].invoke({"summary": "默认落点记忆"})
    assert "share_scope" not in transport.calls[-1]["payload"]

    tools["memory_save"].invoke({"summary": "同空间共享经验", "memory_type": "experience", "share_scope": "shared"})
    assert transport.calls[-1]["payload"]["share_scope"] == "shared"

    client = MemoryClient(transport, username="alice", agent_code="demo-agent", timeout=5.0)
    with pytest.raises(MemoryValidationError):
        client.save(summary="非法范围", share_scope="global")


def test_explicit_contribution_is_separate_from_personal_tools():
    transport = _RecordingTransport()
    client = MemoryClient(transport, "alice", "agent-a", 5.0)
    with pytest.raises(MemoryValidationError):
        client.contribute(target_library="", summary="团队约定")
    assert not transport.calls
    client.contribute(target_library="docs", summary="周五评审", idempotency_key="submit")
    assert transport.calls[-1]["payload"] == {
        "visibility": "team",
        "target_library": "docs",
        "summary": "周五评审",
        "details": "",
        "idempotency_key": "submit",
    }
    assert "target_library" not in MemorySaveArgs.model_json_schema()["properties"]
