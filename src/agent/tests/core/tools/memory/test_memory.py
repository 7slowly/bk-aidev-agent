"""MemoryRuntime 与 MemoryTransport 接缝的接口级与安全回归测试。"""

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
from pydantic import ValidationError

from aidev_agent.core.graphs.react.graph import ReActAgentBuilder
from aidev_agent.core.graphs.react.memory_middleware import MemoryPromptMiddleware
from aidev_agent.core.nodes.model.context_assembly import ContextAssembly
from aidev_agent.core.nodes.model.pydantic_models import ProcessorContext, PromptSlots
from aidev_agent.core.tools.memory import (
    TOOL_NAMES,
    FailureCooldown,
    MemoryCatalogBrowseArgs,
    MemoryReadArgs,
    MemoryRuntime,
    MemoryTransport,
    MemoryWriteArgs,
    audit_model,
    is_complete_ai_message,
)
from aidev_agent.core.tools.memory_client import MemoryClient, MemoryValidationError
from aidev_agent.packages.resource_manager.base import BaseResourceManager
from aidev_agent.pydantic_models import AgentExecutorKwargs, SecuritySettings


class MemoryDisabled(Exception):
    """模拟控制面或服务端返回的记忆权限禁用异常。"""


class InMemoryMemoryTransport:
    """满足 MemoryTransport 协议且贴合真实 `src/memory` REST v2 schema 的内存测试适配器。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.profiles: list[dict] = [
            {
                "memory_id": "mem-prof-1",
                "memory_type": "user_profile",
                "summary": "偏好简体中文、简洁列表回答",
                "bucket_type": "user",
                "source_label": "[个人偏好]",
            }
        ]
        self.catalog_text: str = "- preferences (1)\n- shared/runbooks (1)"
        self.records: dict[str, dict] = {
            "mem-fact-1": {
                "memory_id": "mem-fact-1",
                "memory_type": "fact",
                "summary": "默认使用 Python 3.11 + uv，数据库基线 MySQL 5.7",
                "details": "完整细节：本机开发与测试统一 Python 3.11 + uv，MySQL 5.7 端口 3307。",
                "bucket_type": "user",
                "source_label": "[来自本智能体]",
                "composite_score": 0.92,
            }
        }
        self.cited: list[str] = []
        self.ingested: list[dict] = []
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
                        "source_label": rec.get("source_label", "[来自本智能体]"),
                    }
                    for rec in self.records.values()
                ]
            }
        if method == "POST" and subpath == "catalog/browse":
            return {
                "snapshot_id": "snap-1",
                "level": "domains",
                "sections": [{"section_id": "sec-1", "name": "preferences", "memory_count": 1}],
                "page": (payload or {}).get("page", 1),
                "page_size": (payload or {}).get("page_size", 20),
                "total": 1,
            }
        if method == "POST" and subpath == "records/read":
            ids = (payload or {}).get("memory_ids") or []
            return {
                "items": [
                    {
                        "memory_id": mid,
                        "content": self.records[mid]["summary"],
                        "details": self.records[mid].get("details"),
                    }
                    for mid in ids
                    if mid in self.records
                ]
            }
        if method == "POST" and subpath == "records":
            new_id = f"mem-new-{len(self.records) + 1}"
            rec = {"memory_id": new_id, **(payload or {})}
            self.records[new_id] = rec
            return {"record": rec, "action": "ADD", "reason": "", "catalog_rebuild_scheduled": True}
        if method == "PATCH" and subpath.startswith("records/"):
            mid = subpath.split("/", 1)[1]
            new_id = f"{mid}-edited"
            self.records[new_id] = {**self.records[mid], **(payload or {}), "memory_id": new_id}
            return self.records[new_id]
        if method == "DELETE" and subpath.startswith("records/"):
            mid = subpath.split("/", 1)[1]
            self.records.pop(mid, None)
            return {"memory_id": mid, "status": "inactive"}
        if method == "POST" and subpath.endswith("/cite"):
            mid = subpath.split("/")[1]
            self.cited.append(mid)
            return {"cited": True, "memory_id": mid}
        if method == "POST" and subpath == "sessions/rounds":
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


def test_all_six_tools_dispatch_through_transport_seam():
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport)
    tools = {tool.name: tool for tool in runtime.make_tools()}
    assert set(tools.keys()) == TOOL_NAMES

    # 1. memory_search 返回 content + memory_hits artifact（含 composite_score 与 has_details）
    search_msg = tools["memory_search"].invoke(
        {
            "name": "memory_search",
            "args": {"query": "Python 版本", "memory_types": ["fact"], "top_k": 3},
            "id": "call-search",
            "type": "tool_call",
        }
    )
    assert isinstance(search_msg, ToolMessage)
    first_hit = search_msg.artifact["memory_hits"][0]
    assert first_hit["memory_id"] == "mem-fact-1"
    assert first_hit["source_label"] == "[来自本智能体]"
    assert first_hit["score"] == 0.92
    assert first_hit["has_details"] is True

    # 2. memory_catalog_browse（真实 CatalogBrowseOut 契约）
    cat = json.loads(tools["memory_catalog_browse"].invoke({"bucket_type": "shared", "page": 1, "page_size": 10}))
    assert cat["snapshot_id"] == "snap-1"
    assert cat["level"] == "domains"
    assert cat["sections"][0]["name"] == "preferences"

    # 3. memory_read
    read = json.loads(tools["memory_read"].invoke({"memory_ids": ["mem-fact-1"]}))
    assert "MySQL 5.7" in read["items"][0]["details"]

    # 4. memory_write（不含 visibility_scope，可见性由控制面统一决定）
    created = json.loads(
        tools["memory_write"].invoke(
            {
                "memory_type": "experience",
                "summary": "Helm 变更先过 dry-run",
                "details": "每次修改 values.yaml 前执行 helm template dry-run",
                "conditions": "修改 Helm values 时",
            }
        )
    )
    mid = created["record"]["memory_id"]
    assert "visibility_scope" not in transport.records[mid]
    assert "visibility_agent_ids" not in transport.records[mid]

    # 5. memory_update
    updated = json.loads(tools["memory_update"].invoke({"memory_id": mid, "summary": "Helm 变更必须先过 dry-run"}))
    assert updated["summary"] == "Helm 变更必须先过 dry-run"
    assert updated["memory_id"] != mid
    assert updated["details"] == created["record"]["details"]
    mid = updated["memory_id"]

    # 6. memory_forget（真实 DELETE 响应 {memory_id, status: "inactive"}）
    deleted = json.loads(tools["memory_forget"].invoke({"memory_id": mid}))
    assert deleted == {"memory_id": mid, "status": "inactive"}
    assert mid not in transport.records


def test_write_args_rejects_and_hides_visibility_scope():
    assert "visibility_scope" not in MemoryWriteArgs.model_fields
    assert "visibility_agent_ids" not in MemoryWriteArgs.model_fields
    with pytest.raises(ValidationError):
        MemoryWriteArgs(memory_type="fact", summary="secret", visibility_scope="space")
    with pytest.raises(ValidationError):
        MemoryWriteArgs(memory_type="fact", summary="secret", visibility_agent_ids=["peer-a"])


def test_catalog_browse_args_rejects_simultaneous_domain_and_topic_ids():
    with pytest.raises(ValidationError, match="domain_ids"):
        MemoryCatalogBrowseArgs(domain_ids=["d-1"], topic_ids=["t-1"])
    assert MemoryCatalogBrowseArgs(domain_ids=["d-1"]).domain_ids == ["d-1"]
    assert MemoryCatalogBrowseArgs(topic_ids=["t-1"]).topic_ids == ["t-1"]


def test_prepare_injects_l0_l1_and_enforces_scope_and_budget():
    transport = InMemoryMemoryTransport()
    transport.records["mem-fact-2"] = {
        "memory_id": "mem-fact-2",
        "memory_type": "fact",
        "summary": "x" * 300,
        "bucket_type": "user",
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
    assert "preferences" in prepared["catalog_text"]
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

    # 纯图无文本消息：仍须加载 L0 画像，仅跳过空查询 L1
    transport.calls.clear()
    img_only = HumanMessage(
        id="u-mm-2",
        content=[{"type": "image_url", "image_url": {"url": "https://example.com/b.png"}}],
    )
    state2 = {"messages": [img_only]}
    state2.update(runtime.prepare(state2, {}))
    prepared2 = runtime.prepared_context(state2, {})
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

    # 重置冷却后恢复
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

    # L1 局部失败不得毒化冷却表：下一轮仍能正常加载 L0 与恢复后的 L1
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
    write_tool = next(t for t in runtime.make_tools() if t.name == "memory_write")
    hint = write_tool.invoke({"memory_type": "fact", "summary": "ok"})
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
def test_prompt_middleware_places_l0_in_system_and_l1_in_human_with_fallback(template_format, l0_marker, l1_marker):
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport)
    state = {"messages": [HumanMessage(id="u-1", content="MySQL 版本")]}
    state.update(runtime.prepare(state, {}))

    # 存在 human 槽位时：L0 留驻静态 system，动态 L1 注入 human 槽位保护 KV prefix cache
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
    assert "mem-prof-1" in ctx.variables["memory_l0_context"]
    assert "mem-fact-1" in ctx.variables["memory_l1_context"]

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
    transport.records.clear()  # 无 L1 检索命中，仅保留 L0 profiles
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


def test_base_resource_manager_memory_request_hardening():
    api = MagicMock()
    api.memory_v2_post.return_value = {"result": True, "data": {"items": [{"memory_id": "m1"}]}}
    api.memory_v2_get.return_value = {"profiles": [], "catalog_text": "ok"}

    auth_calls = []

    class _StubResourceManager(BaseResourceManager):
        def get_client(self, **kwargs):
            return SimpleNamespace(
                api=api,
                session=SimpleNamespace(headers={}),
                update_bkapi_authorization=lambda **kw: auth_calls.append(kw),
            )

    manager = _StubResourceManager(tenant_id="t-1")

    # 严格请求头白名单：放行追踪/语言头，剔除伪造身份/提权/JWT 头，强制覆写权威身份头
    res_post = manager.memory_request(
        "POST",
        "/search",
        username="alice",
        agent_code="ag-1",
        payload={"query": "hello"},
        headers={
            "X-Request-Id": "req-123",
            "traceparent": "00-abc-def-01",
            "Accept-Language": "zh-CN",
            "X-BKAIDEV-USER": "mallory",
            "X-Memory-Admin-Agent-Mode": "true",
            "X-Bkapi-JWT": "forged-jwt",
            "x-memory-end-user-id": "mallory",
            "X-Bkaidev-Agent": "other-agent",
            "X-Bk-Tenant-Id": "evil-tenant",
        },
        timeout=3.0,
    )
    assert res_post == {"items": [{"memory_id": "m1"}]}
    assert auth_calls[-1]["bk_username"] == "alice"
    post_kwargs = api.memory_v2_post.call_args.kwargs
    assert post_kwargs["path_params"] == {"subpath": "search"}
    assert post_kwargs["json"] == {"query": "hello"}
    sent_headers = post_kwargs["headers"]
    assert sent_headers == {
        "X-Request-Id": "req-123",
        "traceparent": "00-abc-def-01",
        "Accept-Language": "zh-CN",
        "X-Memory-End-User-Id": "alice",
        "X-Bkaidev-Agent": "ag-1",
    }
    assert post_kwargs["timeout"] == 3.0

    # 认证头严禁由调用方透传（大小写不敏感）
    for forbidden_auth in ("X-Bkapi-Authorization", "x-bkapi-authorization", "Authorization", "authorization"):
        with pytest.raises(ValueError, match="authorization"):
            manager.memory_request("GET", "context", username="alice", headers={forbidden_auth: "forged"})

    res_get = manager.memory_request("GET", "context", username="alice", agent_code="ag-1", payload={"max_profiles": 5})
    assert res_get == {"profiles": [], "catalog_text": "ok"}
    assert api.memory_v2_get.call_args.kwargs["params"] == {"max_profiles": 5}

    with pytest.raises(ValueError, match="Unsupported"):
        manager.memory_request("PUT", "records/1", username="alice")

    # _unwrap_memory_response 对 result=False 显式抛 RuntimeError
    api.memory_v2_post.return_value = {"result": False, "data": {}}
    with pytest.raises(RuntimeError, match="Memory request failed"):
        manager.memory_request("POST", "context", username="alice")
    api.memory_v2_post.return_value = {"result": False, "data": {}, "message": "policy denied"}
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
        "outbox/events",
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
    api.memory_v2_get.assert_not_called()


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
    with pytest.raises(MemoryValidationError):
        client.update(bad_id, summary="x")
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

    # build() 不得原地改写共享 runtime.reference_model
    assert runtime.reference_model is None

    result = graph.invoke({"messages": [HumanMessage(id="q-1", content="按我的环境偏好配置")]}, config)
    assert "Python 3.11" in result["messages"][-1].content
    assert transport.cited == ["mem-fact-1"]
    assert fast_llm.invoke.call_count == 1
    non_thinking_llm.invoke.assert_not_called()
    assert [item["role"] for item in transport.ingested] == ["user", "assistant"]
    assert time.monotonic() > 0

    # 未配置 fast_llm 时优先选用 non_thinking_llm，且仍不改写共享 runtime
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
    read_default.invoke({"memory_ids": ["mem-fact-1"]})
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
    tool_msg = read.invoke({"type": "tool_call", "name": "memory_read", "id": "read1", "args": {"memory_ids": [mid]}})
    assert transport.calls[-1]["payload"]["count_as_access"] is False
    assert tool_msg.artifact["memory_hits"][0]["details"] == transport.records[mid]["details"]
    assert not transport.cited
    answer = AIMessage(content="答复", additional_kwargs={"memory_references": [mid, mid] if adopted else []})
    runtime.complete({"messages": [HumanMessage(content="查询"), tool_msg, answer]}, {})
    assert transport.cited == ([mid] if adopted else [])


def test_explicit_empty_details_are_not_omitted():
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport)
    update = next(t for t in runtime.make_tools() if t.name == "memory_update")
    update.invoke({"memory_id": "mem-fact-1", "summary": "新内容", "details": ""})
    assert transport.calls[-1]["payload"]["details"] == ""


def test_tool_call_replay_and_cross_turn_call_0_idempotency():
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport)
    write = next(tool for tool in runtime.make_tools() if tool.name == "memory_write")
    assert "idempotency_key" not in write.args

    # 同轮重放相同 call_id 产生相同幂等键；不同 call_id 产生不同键
    for call_id in ["call-a", "call-a", "call-b"]:
        write.invoke(
            {
                "type": "tool_call",
                "id": call_id,
                "name": "memory_write",
                "args": {"memory_type": "fact", "summary": "project name"},
            },
            config={"run_id": "run-1"},
        )
    first, replay, distinct = [c["payload"]["idempotency_key"] for c in transport.calls if c["subpath"] == "records"]
    assert first == replay and first != distinct

    # 跨轮重置 tool_call.id="call_0" 时（run_id 或轮次变化）必须产生不同幂等键，避免永久 HTTP 409
    transport.calls.clear()
    write.invoke(
        {"type": "tool_call", "id": "call_0", "name": "memory_write", "args": {"memory_type": "fact", "summary": "t1"}},
        config={"run_id": "run-turn-1"},
    )
    write.invoke(
        {"type": "tool_call", "id": "call_0", "name": "memory_write", "args": {"memory_type": "fact", "summary": "t2"}},
        config={"run_id": "run-turn-2"},
    )
    turn1_key, turn2_key = [c["payload"]["idempotency_key"] for c in transport.calls if c["subpath"] == "records"]
    assert turn1_key != turn2_key

    # 无 run_id 时通过 prepare() 轮次推进同样区分跨轮 call_0，且同轮重试保持一致
    transport.calls.clear()
    runtime.prepare({"messages": [HumanMessage(content="保存")]}, {})
    write.invoke(
        {"type": "tool_call", "id": "call_0", "name": "memory_write", "args": {"memory_type": "fact", "summary": "a"}}
    )
    write.invoke(
        {"type": "tool_call", "id": "call_0", "name": "memory_write", "args": {"memory_type": "fact", "summary": "a"}}
    )
    runtime.prepare(
        {"messages": [HumanMessage(content="保存"), AIMessage(content="好"), HumanMessage(content="保存")]}, {}
    )
    write.invoke(
        {"type": "tool_call", "id": "call_0", "name": "memory_write", "args": {"memory_type": "fact", "summary": "b"}}
    )
    p_t1, p_t1_retry, p_t2 = [c["payload"]["idempotency_key"] for c in transport.calls if c["subpath"] == "records"]
    assert p_t1 == p_t1_retry and p_t1 != p_t2


def test_async_tool_call_replay_keeps_request_identity():
    """异步 LangGraph ainvoke 同样须保留 tool_call.id 与 run_id 派生的幂等键。"""
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport)
    write = next(tool for tool in runtime.make_tools() if tool.name == "memory_write")

    async def _run():
        for call_id in ["async-call-a", "async-call-a", "async-call-b"]:
            await write.ainvoke(
                {
                    "type": "tool_call",
                    "id": call_id,
                    "name": "memory_write",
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
    """读写超时独立分档：查询沿用 request_timeout，写入/更新使用 write_timeout。"""
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport, request_timeout=4.0, write_timeout=18.0)
    assert runtime.reference_timeout == 2.0

    tools = {t.name: t for t in runtime.make_tools()}
    tools["memory_search"].invoke({"query": "env"})
    tools["memory_write"].invoke({"memory_type": "fact", "summary": "split timeout"})
    tools["memory_update"].invoke({"memory_id": "mem-fact-1", "summary": "updated"})

    by_subpath = {c["subpath"]: c["timeout"] for c in transport.calls}
    assert by_subpath["search"] == 4.0
    assert by_subpath["records"] == 18.0
    assert by_subpath["records/mem-fact-1"] == 18.0

    with pytest.raises(ValueError, match="write_timeout"):
        _make_runtime(transport, write_timeout=0)


def test_validation_error_surfaces_actionable_hint_distinct_from_outage():
    """客户端参数校验失败（本地快速失败或 400/422）不误报服务不可用。"""
    transport = InMemoryMemoryTransport()
    strict_runtime = _make_runtime(transport, best_effort=False)
    strict_write = next(t for t in strict_runtime.make_tools() if t.name == "memory_write")
    with pytest.raises(MemoryValidationError, match="experience"):
        strict_write.invoke({"memory_type": "fact", "summary": "bad", "conditions": "仅限 prod"})
    assert not transport.calls

    runtime = _make_runtime(transport, best_effort=True)
    write = next(t for t in runtime.make_tools() if t.name == "memory_write")
    hint = write.invoke({"memory_type": "fact", "summary": "bad", "conditions": "仅限 prod"})
    assert "input invalid" in hint and "experience" in hint
    assert not transport.calls

    # 后端 422 也应透出可自纠错的提示，而 503 仍归类为暂时不可用
    err_422 = RuntimeError("unprocessable")
    err_422.response = SimpleNamespace(status_code=422, json=lambda: {"message": "summary 超长"})
    transport.fail_on["records"] = err_422
    hint_422 = write.invoke({"memory_type": "fact", "summary": "ok"})
    assert "input invalid" in hint_422 and "summary 超长" in hint_422

    err_503 = RuntimeError("upstream unavailable")
    err_503.response = SimpleNamespace(status_code=503, json=lambda: {"message": "down"})
    transport.fail_on["records"] = err_503
    outage_msg = write.invoke({"memory_type": "fact", "summary": "ok"})
    assert "temporarily unavailable" in outage_msg


def test_memory_read_args_max_bytes_floor_aligned_with_backend():
    with pytest.raises(ValidationError):
        MemoryReadArgs(memory_ids=["m1"], max_bytes=256)
    assert MemoryReadArgs(memory_ids=["m1"], max_bytes=512).max_bytes == 512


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
