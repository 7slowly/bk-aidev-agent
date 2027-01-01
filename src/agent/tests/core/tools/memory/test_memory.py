# -*- coding: utf-8 -*-
"""MemoryRuntime 与 MemoryTransport 接缝的接口级、Turn-0 L0 冻结、工具过程采集与安全回归测试。"""

from __future__ import annotations

import asyncio
import json
import math
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from aidev_agent.api.bk_aidev import BKAidevApi
from aidev_agent.core.graphs.react.graph import ReActAgentBuilder
from aidev_agent.core.graphs.react.memory_middleware import MemoryPromptMiddleware
from aidev_agent.core.nodes.model.context_assembly import ContextAssembly
from aidev_agent.core.nodes.model.pydantic_models import ProcessorContext, PromptSlots
from aidev_agent.core.tools.memory import (
    READ_ONLY_TOOL_NAMES,
    TOOL_NAMES,
    FailureCooldown,
    MemoryBrowseArgs,
    MemoryReadArgs,
    MemoryRuntime,
    MemorySaveArgs,
    MemoryTransport,
    audit_model,
    is_complete_ai_message,
)
from aidev_agent.core.tools.memory_client import MemoryClient, MemoryValidationError
from aidev_agent.packages.resource_manager.base import BaseResourceManager
from aidev_agent.pydantic_models import AgentExecutorKwargs, SecuritySettings


class MemoryDisabled(Exception):
    """模拟控制面或服务端返回的记忆权限禁用异常。"""


class InMemoryMemoryTransport:
    """满足 MemoryTransport 协议且贴合真实 `src/memory` 纯三维 REST v1 契约的内存测试适配器。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.profiles: list[dict] = [
            {
                "memory_id": "mem-prof-1",
                "memory_type": "user_profile",
                "summary": "偏好简体中文、简洁列表回答",
                "source_label": "空间画像",
            }
        ]
        self.catalog_text: str = "- 偏好与约束 [node_id=app:d-pref] (1)"
        self.records: dict[str, dict] = {
            "mem-fact-1": {
                "memory_id": "mem-fact-1",
                "memory_type": "fact",
                "summary": "默认使用 Python 3.11 + uv，数据库基线 MySQL 5.7",
                "details": "完整细节：本机开发与测试统一 Python 3.11 + uv，MySQL 5.7 端口 3307。",
                "source_label": "当前助手",
                "composite_score": 0.92,
            }
        }
        self.cited: list[str] = []
        self.ingested: list[dict] = []
        self.ingested_rounds: list[dict] = []
        self.fail_on: dict[str, Exception] = {}

    def memory_request(
        self,
        method: str,
        subpath: str,
        *,
        username: str,
        agent_code: str = "",
        payload: dict | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> dict:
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
        if subpath in self.fail_on:
            raise self.fail_on[subpath]

        if method == "POST" and subpath == "context":
            return {"profiles": list(self.profiles), "catalog_text": self.catalog_text}
        if method == "POST" and subpath == "search":
            return {
                "items": [
                    {
                        "record": rec,
                        "composite_score": rec.get("composite_score", 0.9),
                        "has_details": bool(rec.get("details")),
                        "source_label": rec.get("source_label", "当前助手"),
                    }
                    for rec in self.records.values()
                ]
            }
        if method == "POST" and subpath == "catalog/browse":
            node_id = (payload or {}).get("node_id") or ""
            return {
                "snapshot_id": "snap-1",
                "level": "topics" if node_id else "domains",
                "sections": [
                    {
                        "node_id": "app:d-pref",
                        "domain_id": "app:d-pref",
                        "name": "偏好与约束",
                        "source_label": "当前助手",
                        "summary": "个人习惯",
                        "topic_count": 1,
                    }
                ],
                "page": (payload or {}).get("page", 1),
                "page_size": (payload or {}).get("page_size", 20),
                "total_items": 1,
                "has_more": False,
                "next_cursor": "",
                "truncated": False,
                "stale_snapshot": False,
                "next_hint": "传入 domain_id 到 node_id 展开主题。",
            }
        if method == "POST" and subpath == "records/read":
            ids = (payload or {}).get("memory_ids") or []
            return {
                "items": [
                    {
                        "memory_id": mid,
                        "source_label": self.records[mid].get("source_label", "当前助手"),
                        "memory_type": self.records[mid].get("memory_type", "fact"),
                        "content": self.records[mid]["summary"],
                        "details": self.records[mid].get("details") or "",
                        "conditions": self.records[mid].get("conditions") or "",
                    }
                    for mid in ids
                    if mid in self.records
                ]
            }
        if method == "POST" and subpath == "records":
            replace_id = str((payload or {}).get("replace_memory_id") or "").strip()
            new_id = f"mem-new-{len(self.records) + 1}"
            rec = {"memory_id": new_id, **(payload or {})}
            if replace_id and replace_id in self.records:
                self.records.pop(replace_id, None)
                action = "UPDATE"
            else:
                action = "ADD"
            self.records[new_id] = rec
            return {"record": rec, "action": action, "reason": "", "catalog_rebuild_scheduled": True}
        if method == "DELETE" and subpath.startswith("records/"):
            mid = subpath.split("/", 1)[1]
            self.records.pop(mid, None)
            return {"memory_id": mid, "status": "inactive"}
        if method == "POST" and subpath.endswith("/cite"):
            mid = subpath.split("/")[1]
            self.cited.append(mid)
            return {"cited": True, "memory_id": mid}
        if method == "POST" and subpath == "sessions/rounds":
            self.ingested_rounds.append(dict(payload or {}))
            for role in ("user", "assistant"):
                self.ingested.append({"session_id": payload["session_id"], "role": role, **payload[role]})
            return {"buffered": True}
        if method == "POST" and subpath == "sessions/ingest":
            self.ingested.append(dict(payload or {}))
            return {"buffered": True}
        raise AssertionError(f"未预期请求: {method} {subpath}")


class ScriptedChatModel(FakeMessagesListChatModel):
    model_name: str = "scripted-memory-test"

    def bind_tools(self, tools, **kwargs):
        return self


def _make_runtime(
    transport: InMemoryMemoryTransport,
    *,
    ctx: dict | None = None,
    reference_model=None,
    enable_reference_audit: bool = False,
    read_only: bool = False,
    cooldown: FailureCooldown | None = None,
    best_effort: bool = True,
    max_memories: int = 5,
    max_context_chars: int = 4000,
    failure_cooldown_seconds: float = 30.0,
    **extra,
) -> MemoryRuntime:
    base_ctx = {
        "tenant_id": "t-1",
        "username": "alice",
        "agent_code": "agent-alpha",
        "session_id": "sess-1",
        "messages": [],
    }
    if ctx:
        base_ctx.update(ctx)
    return MemoryRuntime(
        lambda config: dict(base_ctx),
        transport=transport,
        reference_model=reference_model,
        enable_reference_audit=enable_reference_audit,
        read_only=read_only,
        cooldown=cooldown,
        best_effort=best_effort,
        max_memories=max_memories,
        max_context_chars=max_context_chars,
        failure_cooldown_seconds=failure_cooldown_seconds,
        **extra,
    )


def test_in_memory_transport_satisfies_protocol():
    assert isinstance(InMemoryMemoryTransport(), MemoryTransport)
    bad_runtime = MemoryRuntime(
        lambda _: {"username": "alice", "agent_code": "a", "session_id": "s"},
        transport=object(),
        best_effort=False,
    )
    with pytest.raises((TypeError, AttributeError)):
        bad_runtime.prepare({"messages": [HumanMessage(content="hi")]}, {})


def test_all_five_flat_tools_dispatch_and_return_compact_plain_text():
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport)
    tools = {tool.name: tool for tool in runtime.make_tools()}
    assert set(tools.keys()) == TOOL_NAMES

    # 只读模式固定仅暴露 2 个工具
    ro_runtime = _make_runtime(transport, read_only=True)
    assert {t.name for t in ro_runtime.make_tools()} == READ_ONLY_TOOL_NAMES

    # 1. memory_search 返回紧凑纯文本 + memory_hits artifact
    search_msg = tools["memory_search"].invoke(
        {
            "name": "memory_search",
            "args": {"query": "Python 版本", "top_k": 3},
            "id": "call-search",
            "type": "tool_call",
        }
    )
    assert isinstance(search_msg, ToolMessage)
    first_hit = search_msg.artifact["memory_hits"][0]
    assert first_hit["memory_id"] == "mem-fact-1"
    assert first_hit["source_label"] == "当前助手"
    assert first_hit["score"] == 0.92
    assert first_hit["has_details"] is True
    assert "[mem-fact-1]" in search_msg.content
    assert not search_msg.content.lstrip().startswith("{")

    # 2. memory_browse（统一 node_id + cursor）
    browse_text = tools["memory_browse"].invoke({"node_id": "", "cursor": ""})
    assert "偏好与约束" in browse_text
    assert "node_id=app:d-pref" in browse_text

    # 3. memory_read（支持字符串、逗号分隔与列表）
    read_text_str = tools["memory_read"].invoke({"memory_ids": "mem-fact-1"})
    assert "MySQL 5.7" in read_text_str
    read_text_list = tools["memory_read"].invoke({"memory_ids": ["mem-fact-1"]})
    assert "MySQL 5.7" in read_text_list

    # 4. memory_save（新增 + replace_memory_id 原子替换）
    created_text = tools["memory_save"].invoke(
        {
            "memory_type": "experience",
            "summary": "Helm 变更先过 dry-run",
            "details": "每次修改 values.yaml 前执行 helm template dry-run",
        }
    )
    assert "ADD" in created_text
    created_id = next(mid for mid in transport.records if mid.startswith("mem-new-"))

    replaced_text = tools["memory_save"].invoke(
        {
            "memory_type": "experience",
            "summary": "Helm 变更必须先过 dry-run",
            "replace_memory_id": created_id,
        }
    )
    assert "UPDATE" in replaced_text
    assert created_id not in transport.records
    replaced_id = next(mid for mid in transport.records if mid.startswith("mem-new-"))

    # 5. memory_forget
    deleted_text = tools["memory_forget"].invoke({"memory_id": replaced_id})
    assert replaced_id in deleted_text and "inactive" in deleted_text
    assert replaced_id not in transport.records


def test_flat_args_ignore_extra_fields_and_hide_visibility_scope():
    assert "visibility_scope" not in MemorySaveArgs.model_fields
    assert "visibility_agent_ids" not in MemorySaveArgs.model_fields
    parsed = MemorySaveArgs(memory_type="fact", summary="ok", visibility_scope="space", unknown_field="ignored")
    assert parsed.summary == "ok"
    assert not hasattr(parsed, "visibility_scope")
    assert MemoryBrowseArgs().node_id == ""
    assert MemoryBrowseArgs().cursor == ""
    assert MemoryReadArgs(memory_ids=["m1", "m2"]).memory_ids == "m1,m2"


def test_turn_0_l0_freeze_preserves_kv_prefix_cache_across_multi_turn_session():
    """同一会话仅在首轮拉取并冻结 L0 快照，后续轮次复用冻结 L0 且跳过重复 POST context。"""
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport)

    # Turn 0：首次 prepare 拉取 L0 + L1 并冻结 L0
    state_t0 = {"messages": [HumanMessage(id="u-1", content="第一轮提问")]}
    state_t0.update(runtime.prepare(state_t0, {}))
    assert [c["subpath"] for c in transport.calls if c["subpath"] == "context"] == ["context"]
    assert state_t0["memory"]["profiles"][0]["summary"] == "偏好简体中文、简洁列表回答"

    # 服务端数据在会话中途变化，Turn 1 不得重拉或改动 L0（保证 system 前缀字节不变）
    transport.profiles = [
        {
            "memory_id": "mem-prof-2",
            "memory_type": "user_profile",
            "summary": "中途变更的画像",
            "source_label": "空间画像",
        }
    ]
    transport.catalog_text = "- 变更后的目录"

    state_t1 = {
        "messages": [
            HumanMessage(id="u-1", content="第一轮提问"),
            AIMessage(id="a-1", content="第一轮回答"),
            HumanMessage(id="u-2", content="第二轮提问"),
        ]
    }
    state_t1.update(runtime.prepare(state_t1, {}))
    assert len([c for c in transport.calls if c["subpath"] == "context"]) == 1
    assert state_t1["memory"]["profiles"] == state_t0["memory"]["profiles"]
    assert state_t1["memory"]["catalog_text"] == state_t0["memory"]["catalog_text"]
    assert len([c for c in transport.calls if c["subpath"] == "search"]) == 2

    # 新会话（不同 session_id）独立拉取最新 L0
    runtime_new_sess = _make_runtime(transport, ctx={"session_id": "sess-2"})
    state_s2 = {"messages": [HumanMessage(id="u-s2", content="新会话")]}
    state_s2.update(runtime_new_sess.prepare(state_s2, {}))
    assert state_s2["memory"]["profiles"][0]["summary"] == "中途变更的画像"


def test_ingest_round_collects_non_memory_tool_calls_and_filters_memory_tools():
    """_ingest_round 须采集本轮业务工具调用参数与结果并过滤全部记忆工具。"""
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport)

    messages = [
        HumanMessage(id="u-old", content="上一轮"),
        AIMessage(
            id="a-old-tc",
            content="",
            tool_calls=[{"id": "tc-old", "name": "legacy_tool", "args": {"k": "old"}}],
        ),
        ToolMessage(content="old result", tool_call_id="tc-old"),
        AIMessage(id="a-old", content="上一轮回复"),
        HumanMessage(id="u-cur", content="帮我排查订单超时"),
        AIMessage(
            id="a-tc-1",
            content="",
            tool_calls=[
                {"id": "tc-mem", "name": "memory_search", "args": {"query": "订单超时"}},
                {"id": "tc-biz", "name": "query_order_logs", "args": {"order_id": "ORD-42", "limit": 5}},
                {"id": "tc-save", "name": "memory_save", "args": {"summary": "不应被再提取"}},
            ],
        ),
        ToolMessage(content="检索到 1 条记忆", tool_call_id="tc-mem"),
        ToolMessage(content="ERROR 504 upstream gateway timeout on shard-3", tool_call_id="tc-biz"),
        ToolMessage(content="已保存记忆", tool_call_id="tc-save"),
        AIMessage(id="a-cur", content="排查完毕：shard-3 网关 504 超时。"),
    ]
    runtime.complete({"messages": messages}, {})

    assert len(transport.ingested_rounds) == 1
    assistant_payload = transport.ingested_rounds[0]["assistant"]
    tool_calls = assistant_payload["tool_calls"]
    assert len(tool_calls) == 1
    assert tool_calls[0]["tool_call_id"] == "tc-biz"
    assert tool_calls[0]["tool_name"] == "query_order_logs"
    assert '"order_id": "ORD-42"' in tool_calls[0]["arguments_text"]
    assert "shard-3" in tool_calls[0]["result_text"]


@pytest.mark.parametrize("args", [{"share_scope": "local"}, {"replace_memory_id": "m"}])
def test_scoped_save_does_not_relearn_the_same_turn_into_default_scope(args):
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport)
    messages = [
        HumanMessage(id="u1", content="请只在本项目保存部署配置"),
        AIMessage(content="", tool_calls=[{"id": "save", "name": "memory_save", "args": args}]),
        ToolMessage(content="已保存", tool_call_id="save"),
        AIMessage(id="a1", content="已保存到本项目"),
    ]
    runtime.complete({"messages": messages}, {})
    assert not any(call["subpath"].startswith("sessions/") for call in transport.calls)
    messages.extend([HumanMessage(id="u2", content="下一轮"), AIMessage(id="a2", content="继续")])
    runtime.complete({"messages": messages}, {})
    assert [call["subpath"] for call in transport.calls].count("sessions/rounds") == 1


def test_prepare_injects_l0_l1_and_enforces_scope_and_budget():
    transport = InMemoryMemoryTransport()
    transport.records["mem-fact-2"] = {
        "memory_id": "mem-fact-2",
        "memory_type": "fact",
        "summary": "x" * 300,
        "details": "detail text",
    }
    runtime = _make_runtime(transport, max_memories=1, max_context_chars=200)
    state = {"messages": [HumanMessage(id="u-1", content="我们的环境基线是什么？")]}
    update = runtime.prepare(state, {})
    assert "memory" in update
    state.update(update)

    prepared = runtime.prepared_context(state, {})
    assert prepared is not None
    assert len(prepared["profiles"]) == 1
    assert prepared["profiles"][0]["memory_type"] == "user_profile"
    assert "偏好与约束" in prepared["catalog_text"]
    assert len(prepared["hits"]) == 1
    assert prepared["hits"][0]["memory_id"] == "mem-fact-1"

    # 下一轮换了用户问题 -> scope 变更，旧预取不得串用
    next_round_state = {**state, "messages": [*state["messages"], HumanMessage(id="u-2", content="新问题")]}
    assert runtime.prepared_context(next_round_state, {}) is None


def test_multimodal_human_message_loads_l0_and_l1_and_ingests_text():
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport)

    # 图文混合消息：加载 L0 画像并提取文本块驱动 L1 检索与轮次摄取
    mixed_msg = HumanMessage(
        id="u-mm-1",
        content=[
            {"type": "text", "text": "帮我看下这张图的 MySQL 版本"},
            {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
        ],
    )
    state = {"messages": [mixed_msg]}
    state.update(runtime.prepare(state, {}))
    prepared = runtime.prepared_context(state, {})
    assert prepared is not None
    assert len(prepared["profiles"]) == 1
    assert len(prepared["hits"]) == 1
    search_call = next(c for c in transport.calls if c["subpath"] == "search")
    assert search_call["payload"]["query"] == "帮我看下这张图的 MySQL 版本"

    state["messages"].append(AIMessage(id="a-mm-1", content="图中是 MySQL 5.7。"))
    runtime.complete(state, {})
    assert transport.ingested[0]["role"] == "user"
    assert transport.ingested[0]["content"] == "帮我看下这张图的 MySQL 版本"

    # 新会话纯图无文本消息：仍须加载 L0 画像，仅跳过空查询 L1
    transport.calls.clear()
    runtime2 = _make_runtime(transport, ctx={"session_id": "sess-mm-img"})
    img_only = HumanMessage(
        id="u-mm-2",
        content=[{"type": "image_url", "image_url": {"url": "https://example.com/b.png"}}],
    )
    state2 = {"messages": [img_only]}
    state2.update(runtime2.prepare(state2, {}))
    prepared2 = runtime2.prepared_context(state2, {})
    assert prepared2 is not None
    assert len(prepared2["profiles"]) == 1
    assert prepared2["hits"] == []
    assert [c["subpath"] for c in transport.calls] == ["context"]


def test_prefetch_cooldown_does_not_suppress_completed_turns():
    transport = InMemoryMemoryTransport()
    transport.fail_on["context"] = RuntimeError("memory service 503")
    cooldown = FailureCooldown()
    runtime = _make_runtime(transport, cooldown=cooldown, failure_cooldown_seconds=60.0)

    state = {"messages": [HumanMessage(id="u-1", content="Hi")]}
    first = runtime.prepare(state, {})
    assert first["memory"]["hits"] == []
    calls_after_first = len(transport.calls)
    assert calls_after_first >= 1

    # 冷却窗口内不再重复打远端
    second = runtime.prepare(state, {})
    assert second["memory"]["hits"] == []
    assert len(transport.calls) == calls_after_first

    # 瞬时故障冷却不得抑制正常完成轮次的摄取
    runtime.complete({"messages": [HumanMessage(id="u-1", content="Hi"), AIMessage(id="a-1", content="Hello")]}, {})
    assert [item["role"] for item in transport.ingested] == ["user", "assistant"]

    # 重置冷却后恢复（首轮失败不冻结空 L0，恢复后立即正常加载）
    cooldown.clear()
    transport.fail_on.clear()
    third = runtime.prepare(state, {})
    assert len(third["memory"]["profiles"]) == 1

    # 验证有界容量上限淘汰最旧条目，不会无界增长
    bounded = FailureCooldown(max_entries=2)
    bounded.record((1, "t", "a", "u1"), 60.0)
    bounded.record((1, "t", "a", "u2"), 60.0)
    bounded.record((1, "t", "a", "u3"), 60.0)
    assert not bounded.is_suppressed((1, "t", "a", "u1"))
    assert bounded.is_suppressed((1, "t", "a", "u2"))
    assert bounded.is_suppressed((1, "t", "a", "u3"))


def test_l1_search_failure_keeps_loaded_profile_and_does_not_poison_future_l0():
    transport = InMemoryMemoryTransport()
    transport.fail_on["search"] = TimeoutError("search timed out")
    runtime = _make_runtime(transport, failure_cooldown_seconds=60.0)

    state = {"messages": [HumanMessage(id="u-1", content="环境？")]}
    state.update(runtime.prepare(state, {}))
    assert state["memory"]["profiles"][0]["memory_id"] == "mem-prof-1"
    assert not state["memory"]["hits"]

    # L1 局部失败不得毒化冷却表：下一轮复用冻结 L0 并正常恢复 L1
    transport.fail_on.clear()
    state2 = {"messages": [HumanMessage(id="u-2", content="再次查询环境")]}
    state2.update(runtime.prepare(state2, {}))
    assert state2["memory"]["profiles"][0]["memory_id"] == "mem-prof-1"
    assert state2["memory"]["hits"][0]["memory_id"] == "mem-fact-1"

    state2["messages"].append(AIMessage(id="a-2", content="答复"))
    runtime.complete(state2, {})
    assert [item["role"] for item in transport.ingested] == ["user", "assistant"]


@pytest.mark.parametrize("denied_kind", ["403", "MemoryDisabled"])
def test_permission_denial_suppresses_prepare_complete_and_tools_with_clear_message(denied_kind):
    transport = InMemoryMemoryTransport()
    if denied_kind == "403":
        err = RuntimeError("forbidden")
        err.response = SimpleNamespace(status_code=403)
    else:
        err = MemoryDisabled("disabled by policy")
    transport.fail_on["context"] = err
    transport.fail_on["search"] = err
    runtime = _make_runtime(transport, failure_cooldown_seconds=30.0, permission_cooldown_seconds=60.0)

    state = {"messages": [HumanMessage(id="u-1", content="查偏好")]}
    res = runtime.prepare(state, {})
    assert res["memory"]["profiles"] == []
    calls_after_prepare = len(transport.calls)

    # 权限拒绝后：后续 prepare、complete 与工具均被抑制，不再发远端请求
    runtime.prepare(state, {})
    runtime.complete({"messages": [HumanMessage(id="u-1", content="查偏好"), AIMessage(id="a-1", content="好")]}, {})
    assert len(transport.calls) == calls_after_prepare
    assert transport.ingested == []

    # 工具返回明确权限提示，而非误报服务暂时不可用
    search_tool = next(t for t in runtime.make_tools() if t.name == "memory_search")
    msg = search_tool.invoke({"query": "env"})
    assert "not permitted" in msg
    assert "temporarily unavailable" not in msg
    assert len(transport.calls) == calls_after_prepare

    # 工具首次直接命中 403 时同样返回权限提示并进入权限抑制
    transport2 = InMemoryMemoryTransport()
    transport2.fail_on["search"] = err
    runtime2 = _make_runtime(transport2)
    tool2 = next(t for t in runtime2.make_tools() if t.name == "memory_search")
    msg2 = tool2.invoke({"query": "env"})
    assert "not permitted" in msg2
    assert "temporarily unavailable" not in msg2
    runtime2.complete({"messages": [HumanMessage(id="u-1", content="x"), AIMessage(id="a-1", content="y")]}, {})
    assert transport2.ingested == []


def test_read_only_team_record_403_never_trips_global_permission_cooldown():
    """单条只读/团队记忆返回 403 MEMORY_RECORD_READ_ONLY 时，仅提示不可变更，绝不连带抑制后续正常读写。"""
    transport = InMemoryMemoryTransport()
    ro_err = RuntimeError("read-only team record")
    ro_err.response = SimpleNamespace(
        status_code=403,
        json=lambda: {
            "error_code": "MEMORY_RECORD_READ_ONLY",
            "message": "团队共享记忆在对话运行态仅支持只读召回，禁止修改或删除",
        },
    )
    transport.fail_on["records/mem-team-1"] = ro_err
    runtime = _make_runtime(transport, permission_cooldown_seconds=60.0)
    tools = {t.name: t for t in runtime.make_tools()}

    msg = tools["memory_forget"].invoke({"memory_id": "mem-team-1"})
    assert "仅可读" in msg and "团队共享记忆" in msg

    # 紧接着调用 memory_search 必须畅通，不能被误拉黑 60 秒
    search_res = tools["memory_search"].invoke({"query": "Python"})
    assert "mem-fact-1" in search_res
    assert "not permitted" not in search_res


def test_client_validation_error_never_trips_cooldown_and_formats_ninja_422():
    transport = InMemoryMemoryTransport()
    err_422 = RuntimeError("unprocessable")
    err_422.response = SimpleNamespace(
        status_code=422,
        json=lambda: {
            "detail": [
                {"loc": ["body", "summary"], "msg": "String should have at least 1 character"},
                {"loc": ["body", "memory_type"], "msg": "Input should be 'user_profile', 'fact' or 'experience'"},
            ]
        },
    )
    transport.fail_on["context"] = err_422
    runtime = _make_runtime(transport, failure_cooldown_seconds=60.0)

    state = {"messages": [HumanMessage(id="u-1", content="hi")]}
    runtime.prepare(state, {})
    # 422 客户端校验错误绝不触发故障冷却，恢复后立即可拉取
    transport.fail_on.clear()
    recovered = runtime.prepare(state, {})
    assert len(recovered["memory"]["profiles"]) == 1

    # 工具端正确格式化 Django Ninja 422 detail 列表为可读字段提示
    transport.fail_on["records"] = err_422
    save_tool = next(t for t in runtime.make_tools() if t.name == "memory_save")
    hint = save_tool.invoke({"memory_type": "fact", "summary": "ok"})
    assert "input invalid" in hint
    assert "summary: String should have at least 1 character" in hint
    assert "memory_type: Input should be" in hint


@pytest.mark.parametrize(
    "template_format,l0_marker,l1_marker",
    [
        ("jinja2", "{{ memory_l0_context }}", "{{ memory_l1_context }}"),
        ("f-string", "{memory_l0_context}", "{memory_l1_context}"),
    ],
)
def test_prompt_middleware_places_plain_text_l0_in_system_and_l1_in_human_with_fallback(
    template_format, l0_marker, l1_marker
):
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport)
    state = {"messages": [HumanMessage(id="u-1", content="MySQL 版本")]}
    state.update(runtime.prepare(state, {}))

    # 存在 human 槽位时：L0 留驻静态 system，动态 L1 注入 human 槽位且采用紧凑纯文本（非原始 JSON）
    ctx = ProcessorContext(
        state=state,
        config={},
        prompt_slots=PromptSlots(
            system="Base system",
            human="以下是用户最新提问：{{query}}" if template_format == "jinja2" else "以下是用户最新提问：{query}",
            template_format=template_format,
        ),
        variables={},
    )
    called_next = []
    MemoryPromptMiddleware(runtime)(ctx, lambda: called_next.append(True))

    assert called_next == [True]
    assert l0_marker in ctx.prompt_slots.system
    assert l1_marker not in ctx.prompt_slots.system
    assert l1_marker in ctx.prompt_slots.human
    assert "memory_save" in ctx.prompt_slots.system
    assert "团队记忆" in ctx.prompt_slots.system
    assert "[mem-prof-1]" in ctx.variables["memory_l0_context"]
    assert not ctx.variables["memory_l0_context"].lstrip().startswith("[")
    assert "[mem-fact-1]" in ctx.variables["memory_l1_context"]
    assert not ctx.variables["memory_l1_context"].lstrip().startswith("[")

    # 无 human 槽位时回落到 system 末尾，确保不丢失 L1
    ctx_no_human = SimpleNamespace(
        state=state,
        config={},
        prompt_slots=SimpleNamespace(system="Base system", template_format=template_format),
        variables={},
    )
    MemoryPromptMiddleware(runtime)(ctx_no_human, lambda: None)
    assert l0_marker in ctx_no_human.prompt_slots.system
    assert l1_marker in ctx_no_human.prompt_slots.system


@pytest.mark.parametrize("template_format", ["jinja2", "f-string"])
def test_prompt_template_injection_safety_treats_memory_as_literal_data(template_format):
    """记忆内容中包含 `{user_input}` 与 `{{7*7}}` 时只作纯数据替换，不得被模板引擎执行或抛 KeyError。"""
    transport = InMemoryMemoryTransport()
    payload_text = "注意保留字面量 {user_input} 与 {{7*7}} 以及 {% raw %}"
    transport.profiles[0]["summary"] = payload_text
    transport.catalog_text = "- 规则 {missing_var} {{ 6 * 7 }}"
    transport.records["mem-fact-1"]["summary"] = payload_text
    runtime = _make_runtime(transport)
    state = {"messages": [HumanMessage(id="u-1", content="查看规则")]}
    state.update(runtime.prepare(state, {}))

    slots = PromptSlots(
        system="Base system",
        human="提问：{{query}}" if template_format == "jinja2" else "提问：{query}",
        chat_history_slot=False,
        agent_scratchpad_slot=False,
        template_format=template_format,
    )
    ctx = ProcessorContext(state=state, config={}, prompt_slots=slots, variables={"query": "hello"})
    MemoryPromptMiddleware(runtime)(ctx, lambda: None)
    template = ContextAssembly._assemble_template(ctx.prompt_slots, prompt_mode="tool_calling")
    rendered = template.invoke(ctx.variables).to_messages()

    assert payload_text in rendered[0].content
    assert "{{ 6 * 7 }}" in rendered[0].content
    assert "49" not in rendered[0].content
    assert payload_text in rendered[1].content
    assert "49" not in rendered[1].content


def test_complete_audits_references_cites_and_ingests_verbatim_round():
    transport = InMemoryMemoryTransport()
    auditor = MagicMock()
    auditor.with_config.return_value = auditor
    auditor.invoke.return_value = AIMessage(content='{"memory_ids": ["mem-fact-1"]}')
    runtime = _make_runtime(transport, reference_model=auditor, enable_reference_audit=True)

    user_msg = HumanMessage(id="u-1", content="  开发环境怎么配？\n")
    state = {"messages": [user_msg]}
    state.update(runtime.prepare(state, {}))
    answer = AIMessage(id="a-1", content="  请使用 Python 3.11 + MySQL 5.7。\n")
    state["messages"].append(answer)

    runtime.complete(state, {})

    assert transport.cited == ["mem-fact-1"]
    assert len(transport.ingested) == 2
    assert transport.ingested[0] == {
        "session_id": "sess-1",
        "message_id": "u-1",
        "role": "user",
        "content": "  开发环境怎么配？\n",
    }
    requests = [call for call in transport.calls if call["subpath"].startswith("sessions/")]
    assert [call["subpath"] for call in requests] == ["sessions/rounds"]
    assert requests[0]["payload"]["assistant"]["message_id"] == "a-1"
    assert transport.ingested[1]["role"] == "assistant"
    assert transport.ingested[1]["content"] == "  请使用 Python 3.11 + MySQL 5.7。\n"
    # 确认审计调用清空 callbacks 且排除 L0 profiles（只含 L1 hit）
    assert auditor.invoke.call_args.kwargs["config"]["callbacks"] == []
    audit_payload = json.loads(auditor.invoke.call_args.args[0][1].content)
    assert [item["memory_id"] for item in audit_payload["memories"]] == ["mem-fact-1"]


def test_default_runtime_skips_reference_audit_and_still_ingests_round():
    """默认关闭每轮引用审计：即使存在 L1 命中与工具证据，也零额外 LLM 与 /cite 调用，并照常摄取对话轮次。"""
    transport = InMemoryMemoryTransport()
    auditor = MagicMock()
    auditor.invoke.return_value = AIMessage(content='{"memory_ids": ["mem-fact-1"]}')
    runtime = _make_runtime(transport, reference_model=auditor)
    assert runtime.enable_reference_audit is False

    state = {"messages": [HumanMessage(id="u-1", content="开发环境怎么配？")]}
    state.update(runtime.prepare(state, {}))
    assert len(state["memory"]["hits"]) == 1

    tool_msg = ToolMessage(
        content="hit",
        tool_call_id="c-1",
        artifact={"memory_hits": [{"memory_id": "mem-fact-1", "summary": "Python 3.11"}]},
    )
    answer = AIMessage(
        id="a-1",
        content="请使用 Python 3.11 + MySQL 5.7。",
        additional_kwargs={"memory_references": ["mem-fact-1"]},
    )
    state["messages"].extend([tool_msg, answer])

    runtime.complete(state, {}, reference_model=auditor)

    auditor.invoke.assert_not_called()
    assert transport.cited == []
    assert [c for c in transport.calls if c["subpath"].endswith("/cite")] == []
    assert [item["role"] for item in transport.ingested] == ["user", "assistant"]


def test_l0_profiles_alone_never_trigger_reference_model_audit():
    transport = InMemoryMemoryTransport()
    transport.records.clear()
    auditor = MagicMock()
    runtime = _make_runtime(transport, reference_model=auditor, enable_reference_audit=True)

    state = {"messages": [HumanMessage(id="u-1", content="打个招呼")]}
    state.update(runtime.prepare(state, {}))
    assert len(state["memory"]["profiles"]) == 1
    assert state["memory"]["hits"] == []

    state["messages"].append(AIMessage(id="a-1", content="你好！"))
    runtime.complete(state, {})
    auditor.invoke.assert_not_called()
    assert transport.cited == []


def test_reference_audit_strips_think_and_fences_and_dedupes_truncates_candidates():
    transport = InMemoryMemoryTransport()
    auditor = MagicMock()
    auditor.invoke.return_value = AIMessage(
        content='<think>分析中：只有 mem-1 被直接采用。</think>\n```json\n{"memory_ids": ["mem-1", "mem-1"]}\n```'
    )
    runtime = _make_runtime(transport, reference_model=auditor)
    long_text = "A" * 1200
    candidates = [
        {"memory_id": "mem-1", "summary": long_text},
        {"memory_id": "mem-1", "summary": "dup-summary", "details": "B" * 900},
        {"memory_id": "mem-2", "summary": "short"},
    ]
    cited = runtime.referenced_ids(AIMessage(id="a-1", content="使用 A"), candidates)
    assert cited == ["mem-1"]

    sent = json.loads(auditor.invoke.call_args.args[0][1].content)["memories"]
    assert [item["memory_id"] for item in sent] == ["mem-1", "mem-2"]
    assert len(sent[0]["summary"]) == 600
    assert len(sent[0]["details"]) == 600


def test_referenced_ids_rejects_hallucinated_id():
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport, best_effort=False)
    answer = AIMessage(id="a-1", content="ok", additional_kwargs={"memory_references": ["mem-fake-999"]})
    with pytest.raises(ValueError, match="retrieved in this answer round"):
        runtime.referenced_ids(answer, [{"memory_id": "mem-fact-1"}])


def test_audit_model_passes_timeout_and_clears_callbacks():
    base = ScriptedChatModel(responses=[AIMessage(content='{"memory_ids": []}')], callbacks=[BaseCallbackHandler()])
    bound = base.bind(stream=True, timeout=10.0)
    isolated = audit_model(bound, timeout=1.5)
    assert isolated.config["callbacks"] == []
    assert isolated.kwargs["stream"] is False
    assert isolated.kwargs["timeout"] == 1.5
    assert isolated.bound.callbacks == []
    assert base.callbacks != []


@pytest.mark.parametrize("bad_timeout", [0, -1, True, False, math.nan, math.inf, -math.inf, "2"])
def test_invalid_reference_timeout_values_are_rejected(bad_timeout):
    transport = InMemoryMemoryTransport()
    with pytest.raises(ValueError, match="reference_timeout"):
        _make_runtime(transport, reference_timeout=bad_timeout)


@pytest.mark.parametrize(
    "msg,expected",
    [
        (AIMessage(content="完成回答"), True),
        (AIMessage(content="工具调用中", tool_calls=[{"id": "1", "name": "t", "args": {}}]), False),
        (AIMessage(content="被截断", response_metadata={"finish_reason": "length"}), False),
        (AIMessage(content="未定稿", response_metadata={"memory_source_complete": False}), False),
        (AIMessage(content="<think>仅思考</think>"), False),
        (HumanMessage(content="非助手消息"), False),
    ],
)
def test_is_complete_ai_message_rules(msg, expected):
    assert is_complete_ai_message(msg) is expected


def test_config_discards_legacy_grant():
    client = MagicMock()
    client.api.retrieve_agent_config.return_value = {"data": {"name": "helper", "memory_space_grant": "legacy"}}
    manager = BaseResourceManager(app_code="helper", app_secret="fixture")
    manager.get_client = MagicMock(return_value=client)
    assert manager.retrieve_agent_config("helper") == {"name": "helper"}


@pytest.mark.parametrize("method", ["GET", "POST", "PATCH", "DELETE"])
def test_memory_gateway_operations_use_v1(method):
    client = BKAidevApi.get_client(app_code="helper", app_secret="fixture")
    operation = getattr(client.api, f"memory_v1_{method.lower()}")
    assert operation.method == method
    assert operation.path == "/openapi/aidev/memory/v1/{subpath}"


def test_base_resource_manager_memory_request_hardening():
    api = MagicMock()
    api.memory_v1_post.return_value = {"result": True, "data": {"items": [{"memory_id": "m1"}]}}
    api.memory_v1_get.return_value = {"profiles": [], "catalog_text": "ok"}

    auth_calls = []

    class _StubResourceManager(BaseResourceManager):
        def get_client(self, **kwargs):
            return SimpleNamespace(
                api=api,
                session=SimpleNamespace(headers={}),
                update_bkapi_authorization=lambda **kw: auth_calls.append(kw),
            )

    manager = _StubResourceManager(tenant_id="t-1")

    res_post = manager.memory_request(
        "POST",
        "/search",
        username="alice",
        agent_code="ag-1",
        payload={"query": "hello"},
        headers={
            "X-Request-Id": "req-123",
            "X-Memory-Revision": "ag-1:4",
            "traceparent": "00-abc-def-01",
            "Accept-Language": "zh-CN",
            "X-BKAIDEV-USER": "mallory",
            "X-Memory-Team-Write": "1",
            "X-Memory-Space-Grant": "ignored",
            "X-Memory-Admin-Agent-Mode": "true",
            "X-Bkapi-JWT": "forged-jwt",
            "x-memory-end-user-id": "mallory",
            "x-memory-user": "mallory",
            "X-Bkaidev-Agent": "other-agent",
            "X-Bk-Tenant-Id": "evil-tenant",
        },
        timeout=3.0,
    )
    assert res_post == {"items": [{"memory_id": "m1"}]}
    assert auth_calls[-1]["bk_username"] == "alice"
    post_kwargs = api.memory_v1_post.call_args.kwargs
    assert post_kwargs["path_params"] == {"subpath": "search"}
    assert post_kwargs["json"] == {"query": "hello"}
    sent_headers = post_kwargs["headers"]
    assert sent_headers == {
        "X-Request-Id": "req-123",
        "traceparent": "00-abc-def-01",
        "Accept-Language": "zh-CN",
        "X-Memory-User": "alice",
        "X-Memory-Revision": "ag-1:4",
    }
    assert post_kwargs["timeout"] == 3.0

    for forbidden_auth in ("X-Bkapi-Authorization", "x-bkapi-authorization", "Authorization", "authorization"):
        with pytest.raises(ValueError, match="authorization"):
            manager.memory_request("GET", "context", username="alice", headers={forbidden_auth: "forged"})

    res_get = manager.memory_request("GET", "context", username="alice", agent_code="ag-1", payload={"max_profiles": 5})
    assert res_get == {"profiles": [], "catalog_text": "ok"}
    assert api.memory_v1_get.call_args.kwargs["params"] == {"max_profiles": 5}

    with pytest.raises(ValueError, match="Unsupported"):
        manager.memory_request("PUT", "records/1", username="alice")

    api.memory_v1_post.return_value = {"result": False, "data": {}}
    with pytest.raises(RuntimeError, match="Memory request failed"):
        manager.memory_request("POST", "context", username="alice")
    api.memory_v1_post.return_value = {"result": False, "data": {}, "message": "policy denied"}
    with pytest.raises(RuntimeError, match="policy denied"):
        manager.memory_request("POST", "context", username="alice")


@pytest.mark.parametrize(
    "bad_subpath",
    [
        "",
        "/",
        "../api-keys/1",
        "records/../api-keys/1",
        "records/%2e%2e/api-keys/1",
        "records/%252e%252e/api-keys/1",
        "https://evil.internal/steal",
        "records\\m1",
        "records/m1?admin=1",
        "records/m1#frag",
        "admin/users",
        "internal/metrics",
        "api-keys",
        "api-keys/1",
        "buckets/b1",
        "scopes/s1",
        "outbox/events",
        "team/records",
        "%61dmin/users",
    ],
)
def test_base_resource_manager_rejects_traversal_and_privileged_subpaths(bad_subpath):
    api = MagicMock()

    class _StubResourceManager(BaseResourceManager):
        def get_client(self, **kwargs):
            return SimpleNamespace(api=api, update_bkapi_authorization=lambda **kw: None)

    manager = _StubResourceManager(tenant_id="t-1")
    with pytest.raises(ValueError):
        manager.memory_request("GET", bad_subpath, username="alice")
    api.memory_v1_get.assert_not_called()


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        "../api-keys/1",
        "m1/promote",
        "m1?foo=bar",
        "m1#frag",
        "m1\\x",
        "%2e%2e%2fapi-keys",
        "m1 with space",
        "m1\nheader",
        "..",
    ],
)
def test_memory_client_rejects_malicious_memory_ids_across_endpoints(bad_id):
    transport = InMemoryMemoryTransport()
    client = MemoryClient(transport, "alice", "agent-a", 5.0)

    with pytest.raises(MemoryValidationError):
        client.read([bad_id], True, None)
    if bad_id:
        with pytest.raises(MemoryValidationError):
            client.save(summary="x", replace_memory_id=bad_id)
    with pytest.raises(MemoryValidationError):
        client.forget(bad_id)
    with pytest.raises(MemoryValidationError):
        client.cite(bad_id)
    assert not transport.calls


def test_react_builder_full_graph_does_not_mutate_runtime_and_prefers_fast_llm():
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport, enable_reference_audit=True)
    main_llm = ScriptedChatModel(
        responses=[
            AIMessage(
                id="ans-1",
                content="已按你的偏好（Python 3.11 + MySQL 5.7）准备完毕。",
            )
        ]
    )
    fast_llm = MagicMock()
    fast_llm.invoke.return_value = AIMessage(content='{"memory_ids": ["mem-fact-1"]}')
    non_thinking_llm = MagicMock()

    builder = (
        ReActAgentBuilder()
        .set_llm(main_llm)
        .set_non_thinking_llm(non_thinking_llm)
        .set_bkai_options(
            AgentExecutorKwargs(memory_runtime=runtime, fast_llm=fast_llm, security_settings=SecuritySettings())
        )
        .set_enable_ask_user_question_tool(False)
    )
    graph, config = builder.build()

    assert runtime.reference_model is None

    result = graph.invoke({"messages": [HumanMessage(id="q-1", content="按我的环境偏好配置")]}, config)
    assert "Python 3.11" in result["messages"][-1].content
    assert transport.cited == ["mem-fact-1"]
    assert fast_llm.invoke.call_count == 1
    non_thinking_llm.invoke.assert_not_called()
    assert [item["role"] for item in transport.ingested] == ["user", "assistant"]
    assert time.monotonic() > 0

    builder_nt = ReActAgentBuilder().set_llm(main_llm).set_non_thinking_llm(non_thinking_llm).enable_memory(runtime)
    assert builder_nt._resolve_memory_reference_model() is non_thinking_llm
    assert runtime.reference_model is None


def test_react_builder_default_memory_skips_reference_model_resolution_and_audit():
    """默认关闭引用审计时，图构建不解析审计模型，也不额外调用 fast_llm 或 /cite。"""
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport)
    main_llm = ScriptedChatModel(responses=[AIMessage(id="ans-1", content="已按你的偏好准备完毕。")])
    fast_llm = MagicMock()
    non_thinking_llm = MagicMock()

    builder = (
        ReActAgentBuilder()
        .set_llm(main_llm)
        .set_non_thinking_llm(non_thinking_llm)
        .set_bkai_options(
            AgentExecutorKwargs(memory_runtime=runtime, fast_llm=fast_llm, security_settings=SecuritySettings())
        )
        .set_enable_ask_user_question_tool(False)
    )
    assert builder._resolve_memory_reference_model() is None
    graph, config = builder.build()

    result = graph.invoke({"messages": [HumanMessage(id="q-1", content="按我的环境偏好配置")]}, config)
    assert "准备完毕" in result["messages"][-1].content
    fast_llm.invoke.assert_not_called()
    non_thinking_llm.invoke.assert_not_called()
    assert transport.cited == []
    assert [item["role"] for item in transport.ingested] == ["user", "assistant"]


def test_memory_read_count_as_access_matches_reference_audit_mode():
    """默认关闭审计时 memory_read 传 count_as_access=True；开启审计时传 False 避免双重计数。"""
    transport_default = InMemoryMemoryTransport()
    default_runtime = _make_runtime(transport_default)
    read_default = next(t for t in default_runtime.make_tools() if t.name == "memory_read")
    read_default.invoke({"memory_ids": "mem-fact-1"})
    assert transport_default.calls[-1]["subpath"] == "records/read"
    assert transport_default.calls[-1]["payload"]["count_as_access"] is True

    transport_opt_in = InMemoryMemoryTransport()
    opt_in_runtime = _make_runtime(transport_opt_in, enable_reference_audit=True)
    read_opt_in = next(t for t in opt_in_runtime.make_tools() if t.name == "memory_read")
    read_opt_in.invoke({"memory_ids": ["mem-fact-1"]})
    assert transport_opt_in.calls[-1]["subpath"] == "records/read"
    assert transport_opt_in.calls[-1]["payload"]["count_as_access"] is False


@pytest.mark.parametrize("adopted", [False, True])
def test_agent_reads_are_evidence_only_and_adoption_is_counted_once(adopted):
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport, enable_reference_audit=True)
    read = next(t for t in runtime.make_tools() if t.name == "memory_read")
    mid = "mem-fact-1"
    tool_msg = read.invoke({"type": "tool_call", "name": "memory_read", "id": "read1", "args": {"memory_ids": mid}})
    assert transport.calls[-1]["payload"]["count_as_access"] is False
    assert tool_msg.artifact["memory_hits"][0]["details"] == transport.records[mid]["details"]
    assert not transport.cited
    answer = AIMessage(content="答复", additional_kwargs={"memory_references": [mid, mid] if adopted else []})
    runtime.complete({"messages": [HumanMessage(content="查询"), tool_msg, answer]}, {})
    assert transport.cited == ([mid] if adopted else [])


def test_tool_call_replay_and_cross_turn_call_0_idempotency():
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport)
    save = next(tool for tool in runtime.make_tools() if tool.name == "memory_save")
    assert "idempotency_key" not in save.args

    # 同轮重放相同 call_id 产生相同幂等键；不同 call_id 产生不同键
    for call_id in ["call-a", "call-a", "call-b"]:
        save.invoke(
            {
                "type": "tool_call",
                "id": call_id,
                "name": "memory_save",
                "args": {"memory_type": "fact", "summary": "project name"},
            },
            config={"run_id": "run-1"},
        )
    first, replay, distinct = [c["payload"]["idempotency_key"] for c in transport.calls if c["subpath"] == "records"]
    assert first == replay and first != distinct

    # 跨轮重置 tool_call.id="call_0" 时（run_id 或轮次变化）必须产生不同幂等键，避免永久 HTTP 409
    transport.calls.clear()
    save.invoke(
        {"type": "tool_call", "id": "call_0", "name": "memory_save", "args": {"memory_type": "fact", "summary": "t1"}},
        config={"run_id": "run-turn-1"},
    )
    save.invoke(
        {"type": "tool_call", "id": "call_0", "name": "memory_save", "args": {"memory_type": "fact", "summary": "t2"}},
        config={"run_id": "run-turn-2"},
    )
    turn1_key, turn2_key = [c["payload"]["idempotency_key"] for c in transport.calls if c["subpath"] == "records"]
    assert turn1_key != turn2_key

    # 无 run_id 时通过 prepare() 轮次推进同样区分跨轮 call_0，且同轮重试保持一致
    transport.calls.clear()
    runtime.prepare({"messages": [HumanMessage(content="保存")]}, {})
    save.invoke(
        {"type": "tool_call", "id": "call_0", "name": "memory_save", "args": {"memory_type": "fact", "summary": "a"}}
    )
    save.invoke(
        {"type": "tool_call", "id": "call_0", "name": "memory_save", "args": {"memory_type": "fact", "summary": "a"}}
    )
    runtime.prepare(
        {"messages": [HumanMessage(content="保存"), AIMessage(content="好"), HumanMessage(content="保存")]}, {}
    )
    save.invoke(
        {"type": "tool_call", "id": "call_0", "name": "memory_save", "args": {"memory_type": "fact", "summary": "b"}}
    )
    p_t1, p_t1_retry, p_t2 = [c["payload"]["idempotency_key"] for c in transport.calls if c["subpath"] == "records"]
    assert p_t1 == p_t1_retry and p_t1 != p_t2


def test_async_tool_call_replay_keeps_request_identity():
    """异步 LangGraph ainvoke 同样须保留 tool_call.id 与 run_id 派生的幂等键。"""
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport)
    save = next(tool for tool in runtime.make_tools() if tool.name == "memory_save")

    async def _run():
        for call_id in ["async-call-a", "async-call-a", "async-call-b"]:
            await save.ainvoke(
                {
                    "type": "tool_call",
                    "id": call_id,
                    "name": "memory_save",
                    "args": {"memory_type": "fact", "summary": "async fact"},
                },
                config={"run_id": "async-run-1"},
            )

    asyncio.run(_run())
    first, replay, distinct = [c["payload"]["idempotency_key"] for c in transport.calls if c["subpath"] == "records"]
    assert first == replay and first != distinct


def test_ingest_round_fallback_ids_distinguish_repeated_phrases_across_turns():
    """缺省 message.id 时，同会话重复短语（如“继续”->“好的”）跨轮不得被误去重。"""
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport)

    turn1 = [HumanMessage(content="继续"), AIMessage(content="好的")]
    runtime.complete({"messages": turn1}, {})
    turn2 = [*turn1, HumanMessage(content="继续"), AIMessage(content="好的")]
    runtime.complete({"messages": turn2}, {})

    assert len(transport.ingested) == 4
    u1_id, a1_id, u2_id, a2_id = [item["message_id"] for item in transport.ingested]
    assert u1_id != u2_id
    assert a1_id != a2_id


def test_read_write_timeouts_are_split_and_validated():
    """读写超时独立分档：查询沿用 request_timeout，写入/替换使用 write_timeout。"""
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport, request_timeout=4.0, write_timeout=18.0)
    assert runtime.reference_timeout == 2.0

    tools = {t.name: t for t in runtime.make_tools()}
    tools["memory_search"].invoke({"query": "env"})
    tools["memory_save"].invoke({"memory_type": "fact", "summary": "split timeout"})
    tools["memory_save"].invoke({"memory_type": "fact", "summary": "replaced", "replace_memory_id": "mem-fact-1"})

    by_subpath = {c["subpath"]: c["timeout"] for c in transport.calls}
    assert by_subpath["search"] == 4.0
    assert by_subpath["records"] == 18.0

    with pytest.raises(ValueError, match="write_timeout"):
        _make_runtime(transport, write_timeout=0)


def test_validation_error_surfaces_actionable_hint_distinct_from_outage():
    """客户端参数校验失败（本地快速失败或 400/422）不误报服务不可用。"""
    transport = InMemoryMemoryTransport()
    strict_runtime = _make_runtime(transport, best_effort=False)
    strict_save = next(t for t in strict_runtime.make_tools() if t.name == "memory_save")
    with pytest.raises(MemoryValidationError, match="非法路径"):
        strict_save.invoke({"summary": "bad", "replace_memory_id": "../secret"})
    assert not transport.calls

    runtime = _make_runtime(transport, best_effort=True)
    save = next(t for t in runtime.make_tools() if t.name == "memory_save")
    hint = save.invoke({"summary": "bad", "replace_memory_id": "../secret"})
    assert "input invalid" in hint and "非法路径" in hint
    assert not transport.calls

    # 后端 422 也应透出可自纠错的提示，而 503 仍归类为暂时不可用
    err_422 = RuntimeError("unprocessable")
    err_422.response = SimpleNamespace(status_code=422, json=lambda: {"message": "summary 超长"})
    transport.fail_on["records"] = err_422
    hint_422 = save.invoke({"memory_type": "fact", "summary": "ok"})
    assert "input invalid" in hint_422 and "summary 超长" in hint_422

    err_503 = RuntimeError("upstream unavailable")
    err_503.response = SimpleNamespace(status_code=503, json=lambda: {"message": "down"})
    transport.fail_on["records"] = err_503
    outage_msg = save.invoke({"memory_type": "fact", "summary": "ok"})
    assert "temporarily unavailable" in outage_msg


def test_complete_cite_short_circuits_on_transport_outage_but_skips_404():
    """通过公开 complete() 验证：cite 遇传输故障立即熔断，单条 404 仅跳过自身。"""
    candidates = [{"memory_id": mid, "summary": mid} for mid in ("m-1", "m-2", "m-3")]
    tool_msg = ToolMessage(content="hits", tool_call_id="c-1", artifact={"memory_hits": candidates})
    answer = AIMessage(id="a-1", content="答复", additional_kwargs={"memory_references": ["m-1", "m-2", "m-3"]})
    messages = [HumanMessage(id="u-1", content="问"), tool_msg, answer]

    transport = InMemoryMemoryTransport()
    transport.fail_on["records/m-1/cite"] = TimeoutError("upstream timeout")
    runtime = _make_runtime(transport, best_effort=True, enable_reference_audit=True)
    runtime.complete({"messages": messages}, {})
    cite_paths = [c["subpath"] for c in transport.calls if c["subpath"].endswith("/cite")]
    assert cite_paths == ["records/m-1/cite"]

    # 单条 404 仅跳过自身，继续上报其余被采纳记忆
    transport2 = InMemoryMemoryTransport()
    err_404 = RuntimeError("not found")
    err_404.response = SimpleNamespace(status_code=404)
    transport2.fail_on["records/m-1/cite"] = err_404
    runtime2 = _make_runtime(transport2, best_effort=True, enable_reference_audit=True)
    runtime2.complete({"messages": messages}, {})
    assert transport2.cited == ["m-2", "m-3"]


def test_cold_start_zero_memory_still_injects_stable_tool_guidance_and_blocks_privileged_subpaths():
    """冷启动 0 记忆用户仍应获得工具使用指引与团队只读约定；预取失败时则完全不注入。"""
    transport = InMemoryMemoryTransport()
    transport.profiles = []
    transport.catalog_text = ""
    transport.records = {}
    runtime = _make_runtime(transport)

    state = {"messages": [HumanMessage(id="u-cold", content="你好")]}
    state.update(runtime.prepare(state, {}))
    ctx = ProcessorContext(
        state=state,
        config={},
        prompt_slots=PromptSlots(system="Base system", human="{query}", template_format="f-string"),
        variables={},
    )
    MemoryPromptMiddleware(runtime)(ctx, lambda: None)
    assert "memory_save" in ctx.prompt_slots.system
    assert "团队记忆" in ctx.prompt_slots.system
    assert ctx.variables["memory_l0_context"] == "暂无已沉淀的长期记忆。"
    assert "memory_l1_context" not in ctx.variables

    # 预取失败（scope 未绑定）时不注入任何记忆块
    broken = InMemoryMemoryTransport()
    broken.fail_on["context"] = RuntimeError("down")
    broken_runtime = _make_runtime(broken)
    failed_state = {"messages": [HumanMessage(id="u-fail", content="你好")]}
    failed_state.update(broken_runtime.prepare(failed_state, {}))
    failed_ctx = ProcessorContext(
        state=failed_state,
        config={},
        prompt_slots=PromptSlots(system="Base system", human="{query}", template_format="f-string"),
        variables={},
    )
    MemoryPromptMiddleware(broken_runtime)(failed_ctx, lambda: None)
    assert failed_ctx.prompt_slots.system == "Base system"

    # 运行时路径校验拦截 dream/* 与 catalog/rebuild，但放行 catalog/browse
    assert BaseResourceManager._validate_memory_subpath("catalog/browse") == "catalog/browse"
    for forbidden in ("dream/run", "catalog/rebuild", "scopes/drain", "team/records"):
        with pytest.raises(ValueError, match="Forbidden memory subpath"):
            BaseResourceManager._validate_memory_subpath(forbidden)


@pytest.mark.parametrize("limit", [1, 7, 80, 4000])
def test_total_memory_prompt_budget_includes_profiles_catalog_conditions_and_labels(limit):
    runtime = _make_runtime(InMemoryMemoryTransport(), max_context_chars=limit)
    state = {"messages": [HumanMessage(id="q", content="MySQL 版本")]}
    state.update(runtime.prepare(state, {}))
    state["memory"]["hits"][0]["conditions"] = "上线前" * 40
    state["memory"]["catalog_text"] = "目录内容" * 50
    ctx = SimpleNamespace(
        state=state,
        config={},
        prompt_slots=SimpleNamespace(system="", human="", template_format="f-string"),
        variables={},
    )
    MemoryPromptMiddleware(runtime)(ctx, lambda: None)
    l0 = ctx.variables["memory_l0_context"]
    l1 = ctx.variables["memory_l1_context"]
    assert l1 and len(l0) + len(l1) <= limit
    if limit == 4000:
        assert "目录内容" in l0 and "上线前" in l1
