# -*- coding: utf-8 -*-
"""独立记忆服务 REST v2 SDK 运行时、Prompt 中间件、ResourceManager 双通道与自动装配单测。"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from aidev_agent.config import settings
from aidev_agent.core.graphs.react.graph import ReActAgentBuilder
from aidev_agent.core.graphs.react.memory_middleware import PersonalMemoryPromptMiddleware
from aidev_agent.core.nodes.model.pydantic_models import ProcessorContext, PromptSlots
from aidev_agent.core.tools.memory_v2 import V2_TOOL_NAMES, MemoryV2Runtime
from aidev_agent.packages.langchain_core.models.mock import MockChatModel
from aidev_agent.packages.resource_manager.base import BaseResourceManager
from aidev_agent.pydantic_models import AgentExecutorKwargs, SecuritySettings
from aidev_agent.services.agent.memory import automatic_personal_memory


class _FakeMemoryV2Manager:
    """模拟支持独立记忆服务 v2 全部接口的 ResourceManager。"""

    tenant_id = "system"
    app_code = "agent-demo"

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.fail_on: set[str] = set()

    def _record(self, name: str, data: dict):
        self.calls.append((name, data))
        if name in self.fail_on:
            raise RuntimeError(f"boom:{name}")

    def memory_v2_context(self, payload: dict, *, username: str, agent_code: str = "", **kwargs) -> dict:
        self._record("context", {"payload": payload, "username": username, "agent_code": agent_code, **kwargs})
        return {
            "profiles": [
                {
                    "memory_id": "mem-prof-1",
                    "memory_type": "user_profile",
                    "bucket_type": "user",
                    "source_label": "我的通用记忆",
                    "summary": "回复默认使用简体中文，偏好简洁工程化风格",
                    "conditions": "",
                }
            ],
            "catalog_version": 3,
            "catalog_domains": [{"id": "d1", "name": "运维规范"}],
            "catalog_text": "d1 运维规范 (2)\n  - t1 部署约束",
            "read_buckets": ["user:alice", "agent_private:agent-demo:alice"],
        }

    def memory_v2_catalog_browse(self, payload: dict, *, username: str, agent_code: str = "", **kwargs) -> dict:
        self._record("catalog_browse", {"payload": payload, "username": username, "agent_code": agent_code})
        return {
            "snapshot_id": "snap-1",
            "level": "domains",
            "sections": [{"domain_id": "d1", "name": "运维规范", "count": 2}],
            "page": 1,
            "page_size": 20,
            "total_items": 1,
            "has_more": False,
            "truncated": False,
            "stale_snapshot": False,
            "next_hint": "",
        }

    def memory_v2_search(self, payload: dict, *, username: str, agent_code: str = "", **kwargs) -> dict:
        self._record("search", {"payload": payload, "username": username, "agent_code": agent_code})
        return {
            "items": [
                {
                    "record": {
                        "memory_id": "mem-fact-1",
                        "memory_type": "fact",
                        "bucket_type": "agent_private",
                        "source_label": "当前智能体私有记忆",
                        "summary": "bk-aidev 本地单测统一使用 MySQL 5.7 镜像",
                        "conditions": "",
                        "policy_override": False,
                    },
                    "relevance_score": 0.92,
                    "composite_score": 0.88,
                    "has_details": True,
                    "source_label": "当前智能体私有记忆",
                    "policy_override": False,
                },
                {
                    "record": {
                        "memory_id": "mem-exp-2",
                        "memory_type": "experience",
                        "bucket_type": "shared",
                        "source_label": "团队共享规则",
                        "summary": "修改 APIGW 路由后需先同步网关再做实弹联调",
                        "conditions": "变更 resources.yaml 或后端路径时",
                        "policy_override": True,
                    },
                    "relevance_score": 0.85,
                    "composite_score": 0.81,
                    "has_details": False,
                    "source_label": "团队共享规则",
                    "policy_override": True,
                },
            ]
        }

    def memory_v2_read_records(self, payload: dict, *, username: str, agent_code: str = "", **kwargs) -> dict:
        self._record("read", {"payload": payload, "username": username, "agent_code": agent_code})
        return {
            "items": [
                {
                    "memory_id": "mem-fact-1",
                    "bucket_type": "agent_private",
                    "bucket_id": "agent-demo:alice",
                    "memory_type": "fact",
                    "layer": "source",
                    "content": "bk-aidev 本地单测统一使用 MySQL 5.7 镜像",
                    "details": "Apple Silicon 显式指定 --platform linux/amd64，端口 3307",
                    "truncated": False,
                }
            ]
        }

    def memory_v2_create_record(self, payload: dict, *, username: str, agent_code: str = "", **kwargs) -> dict:
        self._record("create", {"payload": payload, "username": username, "agent_code": agent_code})
        return {"action": "ADD", "reason": "created", "record": {"memory_id": "mem-new-1"}}

    def memory_v2_update_record(
        self, memory_id: str, payload: dict, *, username: str, agent_code: str = "", **kwargs
    ) -> dict:
        self._record(
            "update", {"memory_id": memory_id, "payload": payload, "username": username, "agent_code": agent_code}
        )
        return {"memory_id": memory_id, "summary": payload["summary"], "revision": 2}

    def memory_v2_delete_record(self, memory_id: str, *, username: str, agent_code: str = "", **kwargs) -> dict:
        self._record("delete", {"memory_id": memory_id, "username": username, "agent_code": agent_code})
        return {"memory_id": memory_id, "status": "forgotten"}

    def memory_v2_cite_record(self, memory_id: str, *, username: str, agent_code: str = "", **kwargs) -> dict:
        self._record("cite", {"memory_id": memory_id, "username": username, "agent_code": agent_code})
        return {"memory_id": memory_id, "citation_count": 1}

    def memory_v2_ingest_turn(self, payload: dict, *, username: str, agent_code: str = "", **kwargs) -> dict:
        self._record("ingest", {"payload": payload, "username": username, "agent_code": agent_code})
        return {"deduplicated": False, "buffered_turns": 1, "should_flush": False, "flush_reason": ""}


def _make_runtime(manager: _FakeMemoryV2Manager, **kwargs) -> MemoryV2Runtime:
    ctx = {
        "tenant_id": "system",
        "username": "alice",
        "agent_code": "agent-demo",
        "session_id": "sess-001",
        "messages": [{"message_id": "u-1", "role": "user", "text": "本地 MySQL 用什么版本？"}],
    }
    return MemoryV2Runtime(lambda cfg: ctx, manager=manager, **kwargs)


def test_memory_v2_all_six_tools_and_search_artifact():
    manager = _FakeMemoryV2Manager()
    runtime = _make_runtime(manager, best_effort=False)
    tools = {tool.name: tool for tool in runtime.make_tools()}
    assert set(tools.keys()) == V2_TOOL_NAMES

    # 1. memory_search（验证 content 与 personal_memory_hits artifact）
    search_msg = tools["memory_search"].invoke(
        {"name": "memory_search", "args": {"query": "MySQL 版本", "top_k": 5}, "id": "tc-1", "type": "tool_call"}
    )
    assert isinstance(search_msg, ToolMessage)
    parsed = json.loads(search_msg.content)
    assert parsed["total"] == 2
    assert parsed["hits"][0]["memory_id"] == "mem-fact-1"
    assert parsed["hits"][0]["has_details"] is True
    assert len(search_msg.artifact["personal_memory_hits"]) == 2

    # 2. memory_read
    read_msg = tools["memory_read"].invoke(
        {"name": "memory_read", "args": {"memory_ids": ["mem-fact-1"]}, "id": "tc-2", "type": "tool_call"}
    )
    assert "linux/amd64" in read_msg.content

    # 3. memory_catalog_browse
    browse_msg = tools["memory_catalog_browse"].invoke(
        {"name": "memory_catalog_browse", "args": {"bucket_type": "agent_private"}, "id": "tc-3", "type": "tool_call"}
    )
    assert json.loads(browse_msg.content)["level"] == "domains"

    # 4. memory_write
    write_msg = tools["memory_write"].invoke(
        {
            "name": "memory_write",
            "args": {"memory_type": "fact", "summary": "偏好 hy4-preview 模型", "visibility_scope": "agent"},
            "id": "tc-4",
            "type": "tool_call",
        }
    )
    assert json.loads(write_msg.content)["action"] == "ADD"

    # 5. memory_update
    update_msg = tools["memory_update"].invoke(
        {
            "name": "memory_update",
            "args": {"memory_id": "mem-new-1", "summary": "固定使用 hy4-preview"},
            "id": "tc-5",
            "type": "tool_call",
        }
    )
    assert json.loads(update_msg.content)["revision"] == 2

    # 6. memory_forget
    forget_msg = tools["memory_forget"].invoke(
        {"name": "memory_forget", "args": {"memory_id": "mem-new-1"}, "id": "tc-6", "type": "tool_call"}
    )
    assert json.loads(forget_msg.content)["status"] == "forgotten"

    # 确认所有调用均由宿主绑定 username=alice 与 agent_code=agent-demo
    for _, call_data in manager.calls:
        assert call_data["username"] == "alice"
        assert call_data["agent_code"] == "agent-demo"


def test_memory_v2_prepare_middleware_and_scope_isolation():
    manager = _FakeMemoryV2Manager()
    runtime = _make_runtime(manager, max_memories=1, max_context_chars=200)
    user_msg = HumanMessage(id="u-1", content="本地 MySQL 用什么版本？")
    state = {"messages": [user_msg]}

    update = runtime.prepare(state, {})
    state.update(update)
    prepared = runtime.prepared_context(state, {})
    assert prepared is not None
    assert len(prepared["profiles"]) == 1
    assert "运维规范" in prepared["catalog_text"]
    assert len(prepared["hits"]) == 1
    assert prepared["hits"][0]["memory_id"] == "mem-fact-1"

    # 中间件应分块注入 L0（画像+目录）与 L1（本轮检索命中）
    ctx = ProcessorContext(
        state=state,
        config={},
        prompt_slots=PromptSlots(system="你是研发助手", template_format="jinja2"),
        variables={},
    )
    next_called = []
    PersonalMemoryPromptMiddleware(runtime)(ctx, lambda: next_called.append(True))
    assert next_called == [True]
    assert "{{ memory_v2_l0_context }}" in ctx.prompt_slots.system
    assert "{{ personal_memory_context }}" in ctx.prompt_slots.system
    assert "运维规范" in ctx.variables["memory_v2_l0_context"]
    assert "mem-fact-1" in ctx.variables["personal_memory_context"]

    # 跨轮消息内容变化时必须拒绝复用旧轮次预取结果
    tampered_state = {**state, "messages": [HumanMessage(id="u-2", content="另一轮新问题")]}
    assert runtime.prepared_context(tampered_state, {}) is None
    assert runtime.prepared_hits(tampered_state, {}) == []


def test_memory_v2_complete_cites_and_ingests_completed_turns():
    manager = _FakeMemoryV2Manager()
    runtime = _make_runtime(manager, best_effort=False)
    user_msg = HumanMessage(id="u-1", content="本地 MySQL 用什么版本？")
    state = {"messages": [user_msg]}
    state.update(runtime.prepare(state, {}))

    answer = AIMessage(
        id="a-1",
        content="bk-aidev 本地单测统一使用 MySQL 5.7。",
        additional_kwargs={"personal_memory_references": ["mem-fact-1"]},
        response_metadata={"finish_reason": "stop"},
    )
    state["messages"].append(answer)

    assert runtime.complete(state, {}) == {}
    cite_calls = [data for name, data in manager.calls if name == "cite"]
    ingest_calls = [data for name, data in manager.calls if name == "ingest"]
    assert len(cite_calls) == 1
    assert cite_calls[0]["memory_id"] == "mem-fact-1"
    assert len(ingest_calls) == 2
    assert ingest_calls[0]["payload"]["role"] == "user"
    assert ingest_calls[0]["payload"]["message_id"] == "u-1"
    assert ingest_calls[0]["payload"]["auto_flush_inline"] is False
    assert ingest_calls[1]["payload"]["role"] == "assistant"
    assert ingest_calls[1]["payload"]["message_id"] == "a-1"


def test_memory_v2_best_effort_degrades_gracefully():
    manager = _FakeMemoryV2Manager()
    manager.fail_on.update({"context", "search", "ingest"})
    runtime = _make_runtime(manager, best_effort=True)

    update = runtime.prepare({"messages": [HumanMessage(id="u-1", content="hi")]}, {})
    assert update["personal_memory"]["hits"] == []

    search_tool = next(t for t in runtime.make_tools() if t.name == "memory_search")
    msg = search_tool.invoke({"name": "memory_search", "args": {"query": "hi"}, "id": "tc-1", "type": "tool_call"})
    assert "temporarily unavailable" in msg.content

    complete_res = runtime.complete(
        {
            "messages": [
                HumanMessage(id="u-1", content="hi"),
                AIMessage(id="a-1", content="hello", response_metadata={"finish_reason": "stop"}),
            ]
        },
        {},
    )
    assert complete_res == {}


def test_automatic_personal_memory_routes_v2_and_preserves_phase1(monkeypatch):
    manager = _FakeMemoryV2Manager()
    history = [{"id": "u-1", "role": "user", "content": "测试 v2"}]
    messages = [HumanMessage(id="u-1", content="测试 v2")]

    # 1. protocol_version="v2" 直接路由至 MemoryV2Runtime，不调用一期 memory_schemas
    rt_explicit = automatic_personal_memory(
        manager,
        "alice",
        "sess-1",
        history,
        messages,
        agent_code="agent-demo",
        memory_settings={"enabled": True, "protocol_version": "v2", "max_memories": 4},
    )
    assert isinstance(rt_explicit, MemoryV2Runtime)
    assert rt_explicit.max_memories == 4

    # 2. 全局开关 BKAI_MEMORY_V2_ENABLED=True 且 enabled=True 时路由至 MemoryV2Runtime
    monkeypatch.setattr(settings, "BKAI_MEMORY_V2_ENABLED", True)
    rt_flag = automatic_personal_memory(
        manager,
        "alice",
        "sess-1",
        history,
        messages,
        agent_code="agent-demo",
        memory_settings={"enabled": True},
    )
    assert isinstance(rt_flag, MemoryV2Runtime)

    # 3. 平台禁用 memory_settings.enabled=False 时仍不启用
    assert (
        automatic_personal_memory(
            manager,
            "alice",
            "sess-1",
            history,
            messages,
            agent_code="agent-demo",
            memory_settings={"enabled": False, "protocol_version": "v2"},
        )
        is None
    )


def test_base_resource_manager_v2_direct_and_apigw_modes(monkeypatch):
    class _DummyRM(BaseResourceManager):
        def get_client(self, **kwargs):
            return self._mock_client

        def get_agent_code(self, **kwargs) -> str:
            return "agent-demo"

    rm = _DummyRM(app_code="agent-demo", app_secret="sec", username="alice")
    rm.tenant_id = "system"
    mock_api = MagicMock()
    mock_api.memory_v2_search.return_value = {"items": [{"record": {"memory_id": "m1"}}]}
    rm._mock_client = SimpleNamespace(api=mock_api, update_bkapi_authorization=MagicMock())

    # 1. APIGW 模式：透传 X-Memory-End-User-Id / X-Bkaidev-Agent，兼容 Ninja 裸 JSON
    monkeypatch.setattr(settings, "BKAI_MEMORY_V2_BASE_URL", "")
    res_apigw = rm.memory_v2_search({"query": "test"}, username="alice")
    assert res_apigw == {"items": [{"record": {"memory_id": "m1"}}]}
    call_kwargs = mock_api.memory_v2_search.call_args.kwargs
    assert call_kwargs["headers"]["X-Memory-End-User-Id"] == "alice"
    assert call_kwargs["headers"]["X-Bkaidev-Agent"] == "agent-demo"

    # 2. 禁止外部伪造 X-Bkapi-Authorization 头
    with pytest.raises(ValueError, match="authorization"):
        rm.memory_v2_search(
            {"query": "test"},
            username="alice",
            headers={"X-Bkapi-Authorization": "forged"},
        )

    # 3. 本地直连模式（BKAI_MEMORY_V2_BASE_URL + BKAI_MEMORY_V2_API_KEY）
    captured: dict = {}

    class _FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"profiles": [], "catalog_text": ""}

    def _fake_httpx_request(method, url, **kwargs):
        captured.update({"method": method, "url": url, **kwargs})
        return _FakeResp()

    monkeypatch.setattr(settings, "BKAI_MEMORY_V2_BASE_URL", "http://weilunli-bkaidev.bk-dev.woa.com/api/aidev/memory/v2/memory")
    monkeypatch.setattr(settings, "BKAI_MEMORY_V2_API_KEY", "bkmem_test_key")
    monkeypatch.setattr("aidev_agent.packages.resource_manager.base.httpx.request", _fake_httpx_request)

    res_direct = rm.memory_v2_context({"max_profiles": 6}, username="alice")
    assert res_direct == {"profiles": [], "catalog_text": ""}
    assert captured["method"] == "POST"
    assert captured["url"] == "http://weilunli-bkaidev.bk-dev.woa.com/api/aidev/memory/v2/memory/context"
    assert captured["headers"]["Authorization"] == "Bearer bkmem_test_key"
    assert captured["headers"]["X-Memory-End-User-Id"] == "alice"
    assert captured["headers"]["X-Bkaidev-Agent"] == "agent-demo"


class _PromptSpy(BaseCallbackHandler):
    def __init__(self):
        self.messages: list[str] = []

    def on_chat_model_start(self, serialized, messages, **kwargs):
        self.messages.extend(str(message.content) for batch in messages for message in batch)


def test_react_agent_graph_runs_v2_prepare_prompt_injection_and_complete():
    """校验 ReActAgentBuilder 完整图执行：L0/L1 注入 System Prompt、引用上报与本轮 user/assistant 摄取。"""
    manager = _FakeMemoryV2Manager()
    ref_model = MagicMock()
    ref_model.invoke.return_value = AIMessage(content='{"memory_ids": ["mem-fact-1"]}')
    runtime = _make_runtime(manager, reference_model=ref_model, best_effort=False)

    spy = _PromptSpy()
    model = MockChatModel(responses=["本地单测统一使用 MySQL 5.7。"], callbacks=[spy])
    builder = ReActAgentBuilder().set_llm(model).enable_personal_memory(runtime)
    builder.set_bkai_options(AgentExecutorKwargs(security_settings=SecuritySettings()))
    graph, config = builder.build()

    graph.invoke({"messages": [HumanMessage(id="u-1", content="本地 MySQL 用什么版本？")]}, config)

    # 验证 L0 画像+目录 和 L1 命中都被注入进模型真实 Prompt
    assert any("长期记忆画像与目录" in text and "运维规范" in text for text in spy.messages)
    assert any("本轮记忆候选命中" in text and "mem-fact-1" in text for text in spy.messages)

    call_names = [name for name, _ in manager.calls]
    assert call_names.count("context") == 1
    assert call_names.count("search") == 1
    assert call_names.count("cite") == 1
    assert call_names.count("ingest") == 2
    cited = [data["memory_id"] for name, data in manager.calls if name == "cite"]
    assert cited == ["mem-fact-1"]
