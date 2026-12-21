"""MemoryRuntime 与 MemoryTransport 接缝的接口级测试。"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from pydantic import ValidationError

from aidev_agent.config import settings
from aidev_agent.core.graphs.react.graph import ReActAgentBuilder
from aidev_agent.core.graphs.react.memory_middleware import MemoryPromptMiddleware
from aidev_agent.core.tools.memory import (
    TOOL_NAMES,
    MemoryReadArgs,
    MemoryRuntime,
    MemoryTransport,
    audit_model,
    clear_memory_cooldowns,
    is_complete_ai_message,
)
from aidev_agent.core.tools.memory_client import MemoryValidationError
from aidev_agent.packages.resource_manager.base import BaseResourceManager
from aidev_agent.pydantic_models import AgentExecutorKwargs, SecuritySettings


class InMemoryMemoryTransport:
    """满足 MemoryTransport 协议的内存测试适配器。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.profiles: list[dict] = [
            {
                "memory_id": "mem-prof-1",
                "memory_type": "profile",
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
                "has_details": True,
                "score": 0.92,
            }
        }
        self.cited: list[str] = []
        self.ingested: list[dict] = []
        self.fail_on: dict[str, Exception] = {}

    def request(
        self,
        method: str,
        subpath: str,
        *,
        username: str,
        agent_code: str = "",
        payload: dict | None = None,
        timeout: float | None = None,
    ) -> dict:
        self.calls.append(
            {
                "method": method,
                "subpath": subpath,
                "username": username,
                "agent_code": agent_code,
                "payload": payload,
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
                        "score": rec.get("score", 0.9),
                        "source_label": rec.get("source_label", "[来自本智能体]"),
                    }
                    for rec in self.records.values()
                ]
            }
        if method == "POST" and subpath == "catalog/browse":
            return {"nodes": [{"node_id": "n-1", "name": "preferences", "record_count": 1}]}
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
            return {"deleted": True, "memory_id": mid}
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


@pytest.fixture(autouse=True)
def _reset_cooldowns():
    clear_memory_cooldowns()
    yield
    clear_memory_cooldowns()


def _make_runtime(
    transport: InMemoryMemoryTransport,
    *,
    ctx: dict | None = None,
    reference_model=None,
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
        "session_date": "2026-12-18",
        "messages": [],
    }
    if ctx:
        base_ctx.update(ctx)
    return MemoryRuntime(
        lambda config: dict(base_ctx),
        transport=transport,
        reference_model=reference_model,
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
        manager=object(),
        best_effort=False,
    )
    with pytest.raises((TypeError, AttributeError)):
        bad_runtime.prepare({"messages": [HumanMessage(content="hi")]}, {})


def test_all_six_tools_dispatch_through_transport_seam():
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport)
    tools = {tool.name: tool for tool in runtime.make_tools()}
    assert set(tools.keys()) == TOOL_NAMES

    # 1. memory_search 返回 content + memory_hits artifact
    search_msg = tools["memory_search"].invoke(
        {
            "name": "memory_search",
            "args": {"query": "Python 版本", "memory_types": ["fact"], "top_k": 3},
            "id": "call-search",
            "type": "tool_call",
        }
    )
    assert isinstance(search_msg, ToolMessage)
    assert search_msg.artifact["memory_hits"][0]["memory_id"] == "mem-fact-1"
    assert search_msg.artifact["memory_hits"][0]["source_label"] == "[来自本智能体]"

    # 2. memory_catalog_browse
    cat = json.loads(tools["memory_catalog_browse"].invoke({"bucket_type": "shared", "page": 1, "page_size": 10}))
    assert cat["nodes"][0]["name"] == "preferences"

    # 3. memory_read
    read = json.loads(tools["memory_read"].invoke({"memory_ids": ["mem-fact-1"]}))
    assert "MySQL 5.7" in read["items"][0]["details"]

    # 4. memory_write（支持 visibility_scope 指定共享可见域）
    created = json.loads(
        tools["memory_write"].invoke(
            {
                "memory_type": "experience",
                "summary": "Helm 变更先过 dry-run",
                "details": "每次修改 values.yaml 前执行 helm template dry-run",
                "visibility_scope": "space",
            }
        )
    )
    mid = created["record"]["memory_id"]
    assert transport.records[mid]["visibility_scope"] == "space"

    # 5. memory_update
    updated = json.loads(tools["memory_update"].invoke({"memory_id": mid, "summary": "Helm 变更必须先过 dry-run"}))
    assert updated["summary"] == "Helm 变更必须先过 dry-run"

    assert updated["memory_id"] != mid
    assert updated["details"] == created["record"]["details"]
    mid = updated["memory_id"]

    # 6. memory_forget
    deleted = json.loads(tools["memory_forget"].invoke({"memory_id": mid}))
    assert deleted["deleted"] is True
    assert mid not in transport.records


def test_prepare_injects_l0_l1_and_enforces_scope_and_budget():
    transport = InMemoryMemoryTransport()
    transport.records["mem-fact-2"] = {
        "memory_id": "mem-fact-2",
        "memory_type": "fact",
        "summary": "x" * 300,
        "bucket_type": "user",
        "has_details": True,
    }
    runtime = _make_runtime(transport, max_memories=1, max_context_chars=200)
    state = {"messages": [HumanMessage(id="u-1", content="我们的环境基线是什么？")]}
    update = runtime.prepare(state, {})
    assert "memory" in update
    state.update(update)

    prepared = runtime.prepared_context(state, {})
    assert prepared is not None
    assert len(prepared["profiles"]) == 1
    assert "preferences" in prepared["catalog_text"]
    assert len(prepared["hits"]) == 1
    assert prepared["hits"][0]["memory_id"] == "mem-fact-1"
    assert runtime.prepared_hits(state, {}) == prepared["hits"]

    # 下一轮换了用户问题 -> scope 变更，旧预取不得串用
    next_round_state = {**state, "messages": [*state["messages"], HumanMessage(id="u-2", content="新问题")]}
    assert runtime.prepared_context(next_round_state, {}) is None


def test_prefetch_cooldown_does_not_suppress_completed_turns():
    transport = InMemoryMemoryTransport()
    transport.fail_on["context"] = RuntimeError("memory service 503")
    runtime = _make_runtime(transport, failure_cooldown_seconds=60.0)

    state = {"messages": [HumanMessage(id="u-1", content="Hi")]}
    first = runtime.prepare(state, {})
    assert first["memory"]["hits"] == []
    assert len(transport.calls) == 1

    # 冷却窗口内不再重复打远端
    second = runtime.prepare(state, {})
    assert second["memory"]["hits"] == []
    assert len(transport.calls) == 1

    runtime.complete({"messages": [HumanMessage(id="u-1", content="Hi"), AIMessage(id="a-1", content="Hello")]}, {})
    assert [item["role"] for item in transport.ingested] == ["user", "assistant"]

    # 重置冷却后恢复
    clear_memory_cooldowns()
    transport.fail_on.clear()
    third = runtime.prepare(state, {})
    assert len(third["memory"]["profiles"]) == 1


@pytest.mark.parametrize(
    "template_format,l0_marker,l1_marker",
    [
        ("jinja2", "{{ memory_l0_context }}", "{{ memory_l1_context }}"),
        ("f-string", "{memory_l0_context}", "{memory_l1_context}"),
    ],
)
def test_prompt_middleware_injects_l0_and_l1_and_calls_next(template_format, l0_marker, l1_marker):
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport)
    state = {"messages": [HumanMessage(id="u-1", content="MySQL 版本")]}
    state.update(runtime.prepare(state, {}))

    ctx = SimpleNamespace(
        state=state,
        config={},
        prompt_slots=SimpleNamespace(system="Base system", template_format=template_format),
        variables={},
    )
    called_next = []
    MemoryPromptMiddleware(runtime)(ctx, lambda: called_next.append(True))

    assert called_next == [True]
    assert l0_marker in ctx.prompt_slots.system
    assert l1_marker in ctx.prompt_slots.system
    assert "mem-prof-1" in ctx.variables["memory_l0_context"]
    assert "mem-fact-1" in ctx.variables["memory_l1_context"]


def test_complete_audits_references_cites_and_ingests_verbatim_round():
    transport = InMemoryMemoryTransport()
    auditor = MagicMock()
    auditor.with_config.return_value = auditor
    auditor.invoke.return_value = AIMessage(content='{"memory_ids": ["mem-fact-1"]}')
    runtime = _make_runtime(transport, reference_model=auditor)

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
    # 确认审计调用清空 callbacks，不向前端流式泄露审计输出
    assert auditor.invoke.call_args.kwargs["config"]["callbacks"] == []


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


def test_base_resource_manager_memory_request_apigw_and_direct_modes(monkeypatch):
    # APIGW 模式：单一接缝方法分发 4 个 subpath Operation 并自动附带防伪造头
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
    monkeypatch.setitem(settings._resolved, "BKAI_MEMORY_V2_BASE_URL", "")

    res_post = manager.memory_request(
        "POST",
        "search",
        username="alice",
        agent_code="ag-1",
        payload={"query": "hello"},
        headers={"X-BKAIDEV-USER": "mallory"},
        timeout=3.0,
    )
    assert res_post == {"items": [{"memory_id": "m1"}]}
    assert auth_calls[-1]["bk_username"] == "alice"
    post_kwargs = api.memory_v2_post.call_args.kwargs
    assert post_kwargs["path_params"] == {"subpath": "search"}
    assert post_kwargs["json"] == {"query": "hello"}
    assert "X-BKAIDEV-USER" not in post_kwargs["headers"]
    assert post_kwargs["headers"]["X-Bkaidev-Agent"] == "ag-1"
    assert post_kwargs["timeout"] == 3.0

    with pytest.raises(ValueError, match="authorization"):
        manager.memory_request("GET", "context", username="alice", headers={"X-Bkapi-Authorization": "forged"})

    res_get = manager.memory_request("GET", "context", username="alice", agent_code="ag-1", payload={"max_profiles": 5})
    assert res_get == {"profiles": [], "catalog_text": "ok"}
    assert api.memory_v2_get.call_args.kwargs["params"] == {"max_profiles": 5}

    with pytest.raises(ValueError, match="Unsupported"):
        manager.memory_request("PUT", "records/1", username="alice")

    # 直连模式（BKAI_MEMORY_V2_BASE_URL）
    monkeypatch.setitem(
        settings._resolved, "BKAI_MEMORY_V2_BASE_URL", "http://mem.internal:8080/api/aidev/memory/v2/memory"
    )
    monkeypatch.setitem(settings._resolved, "BKAI_MEMORY_V2_API_KEY", "sk-test")
    resp = MagicMock()
    resp.json.return_value = {"profiles": [], "catalog_text": "direct"}
    resp.raise_for_status.return_value = None
    mock_http = MagicMock()
    mock_http.request.return_value = resp
    monkeypatch.setattr("aidev_agent.packages.resource_manager.base.httpx", mock_http)

    direct = manager.memory_request("POST", "context", username="alice", agent_code="ag-1", payload={"max_profiles": 4})
    assert direct["catalog_text"] == "direct"
    req_args = mock_http.request.call_args.args
    req_kwargs = mock_http.request.call_args.kwargs
    assert req_args == ("POST", "http://mem.internal:8080/api/aidev/memory/v2/memory/context")
    assert req_kwargs["headers"]["Authorization"] == "Bearer sk-test"
    assert req_kwargs["headers"]["X-Memory-End-User-Id"] == "alice"
    assert req_kwargs["headers"]["X-Bk-Tenant-Id"] == "t-1"


def test_react_builder_full_graph_runs_prepare_model_and_complete():
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport)
    model = ScriptedChatModel(
        responses=[
            AIMessage(
                id="ans-1",
                content="已按你的偏好（Python 3.11 + MySQL 5.7）准备完毕。",
                additional_kwargs={"memory_references": ["mem-fact-1"]},
            )
        ]
    )
    graph, config = (
        ReActAgentBuilder()
        .set_llm(model)
        .set_bkai_options(AgentExecutorKwargs(memory_runtime=runtime, security_settings=SecuritySettings()))
        .set_enable_ask_user_question_tool(False)
        .build()
    )
    assert runtime.reference_model is model

    result = graph.invoke({"messages": [HumanMessage(id="q-1", content="按我的环境偏好配置")]}, config)
    assert "Python 3.11" in result["messages"][-1].content
    assert transport.cited == ["mem-fact-1"]
    assert [item["role"] for item in transport.ingested] == ["user", "assistant"]
    assert time.monotonic() > 0


@pytest.mark.parametrize("adopted", [False, True])
def test_agent_reads_are_evidence_only_and_adoption_is_counted_once(adopted):
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport)
    read = next(t for t in runtime.make_tools() if t.name == "memory_read")
    mid = "mem-fact-1"
    tool_msg = read.invoke({"type": "tool_call", "name": "memory_read", "id": "read1", "args": {"memory_ids": [mid]}})
    assert transport.calls[-1]["payload"]["count_as_access"] is False
    assert tool_msg.artifact["memory_hits"][0]["details"] == transport.records[mid]["details"]
    assert not transport.cited
    answer = AIMessage(content="答复", additional_kwargs={"memory_references": [mid, mid] if adopted else []})
    runtime.complete({"messages": [HumanMessage(content="查询"), tool_msg, answer]}, {})
    assert transport.cited == ([mid] if adopted else [])


def test_search_failure_keeps_loaded_profile_and_completed_turn():
    transport = InMemoryMemoryTransport()
    transport.fail_on["search"] = TimeoutError()
    runtime = _make_runtime(transport)
    state = {"messages": [HumanMessage(content="环境？")]}
    state.update(runtime.prepare(state, {}))
    assert state["memory"]["profiles"][0]["memory_id"] == "mem-prof-1"
    assert not state["memory"]["hits"]
    state["messages"].append(AIMessage(content="答复"))
    runtime.complete(state, {})
    assert [item["role"] for item in transport.ingested] == ["user", "assistant"]


def test_explicit_empty_details_are_not_omitted():
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport)
    update = next(t for t in runtime.make_tools() if t.name == "memory_update")
    update.invoke({"memory_id": "mem-fact-1", "summary": "新内容", "details": ""})
    assert transport.calls[-1]["payload"]["details"] == ""


def test_write_for_selected_agents_passes_targets_to_backend():
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport)
    write = next(tool for tool in runtime.make_tools() if tool.name == "memory_write")
    write.invoke(
        {
            "memory_type": "fact",
            "summary": "shared fact",
            "visibility_scope": "agents",
            "visibility_agent_ids": ["peer-a", "peer-b", "peer-a"],
        }
    )
    assert transport.calls[-1]["payload"]["visibility_agent_ids"] == ["peer-a", "peer-b"]


def test_tool_call_replay_keeps_request_identity():
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport)
    write = next(tool for tool in runtime.make_tools() if tool.name == "memory_write")
    assert "idempotency_key" not in write.args
    for call_id in ["call-a", "call-a", "call-b"]:
        write.invoke(
            {
                "type": "tool_call",
                "id": call_id,
                "name": "memory_write",
                "args": {"memory_type": "fact", "summary": "project name"},
            }
        )
    first, replay, distinct = [c["payload"]["idempotency_key"] for c in transport.calls if c["subpath"] == "records"]
    assert first == replay and first != distinct


def test_async_tool_call_replay_keeps_request_identity():
    """异步 LangGraph ainvoke 同样须保留 tool_call.id 派生的幂等键。"""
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
                }
            )

    asyncio.run(_run())
    first, replay, distinct = [c["payload"]["idempotency_key"] for c in transport.calls if c["subpath"] == "records"]
    assert first == replay and first != distinct


def test_read_write_timeouts_are_split_and_validated():
    """读写超时独立分档：查询沿用 request_timeout，写入/更新使用 write_timeout。"""
    transport = InMemoryMemoryTransport()
    runtime = _make_runtime(transport, request_timeout=4.0, write_timeout=18.0)
    assert runtime.reference_timeout == 8.0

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


def test_report_adoption_short_circuits_on_transport_outage_but_skips_404():
    """cite 遇到传输故障或 5xx 时立即熔断后续上报；单条 404 不影响其余记录上报。"""
    transport = InMemoryMemoryTransport()
    transport.fail_on["records/m-1/cite"] = TimeoutError("upstream timeout")
    runtime = _make_runtime(transport, best_effort=True)
    answer = AIMessage(content="答复", additional_kwargs={"memory_references": ["m-1", "m-2", "m-3"]})
    candidates = [{"memory_id": mid, "summary": mid} for mid in ("m-1", "m-2", "m-3")]
    runtime._report_adoption(runtime._client("alice", "helper"), answer, candidates)
    cite_paths = [c["subpath"] for c in transport.calls if c["subpath"].endswith("/cite")]
    assert cite_paths == ["records/m-1/cite"]

    # 单条 404 仅跳过自身，继续上报其余被采纳记忆
    transport2 = InMemoryMemoryTransport()
    err_404 = RuntimeError("not found")
    err_404.response = SimpleNamespace(status_code=404)
    transport2.fail_on["records/m-1/cite"] = err_404
    runtime2 = _make_runtime(transport2, best_effort=True)
    runtime2._report_adoption(runtime2._client("alice", "helper"), answer, candidates)
    assert transport2.cited == ["m-2", "m-3"]
