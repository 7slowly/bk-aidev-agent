"""标准 SDK 对话入口 `automatic_memory` / `completed_history` / `session_date` 单测。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from aidev_agent.config import settings
from aidev_agent.packages.langchain_core.models.mock import MockChatModel
from aidev_agent.packages.resource_manager.base import BaseResourceManager
from aidev_agent.pydantic_models import ExecuteKwargs
from aidev_agent.services.agent.chat import ChatCompletionAgent
from aidev_agent.services.agent.memory import (
    automatic_memory,
    completed_history,
    reset_memory_runtime_caches,
    session_date,
)
from tests.services.agent.memory_runtime import ingested_messages, make_memory_manager


@pytest.fixture
def manager():
    return make_memory_manager(
        search_items=[
            {
                "record": {
                    "memory_id": f"m-{i}",
                    "memory_type": "fact",
                    "bucket_type": "user",
                    "summary": f"fact-{i}",
                },
                "composite_score": 0.9 - i * 0.05,
                "has_details": False,
                "source_label": "[来自本智能体]",
            }
            for i in range(6)
        ]
    )


@pytest.mark.parametrize("settings", [None, {}, {"enabled": False}])
def test_disabled_or_missing_settings_returns_none(manager, settings):
    runtime = automatic_memory(manager, "alice", "s", [], [], agent_code="agent-a", memory_settings=settings)
    assert runtime is None
    manager.memory_request.assert_not_called()


def test_unprivileged_user_returns_none_with_zero_tools_and_zero_rtt():
    unprivileged = make_memory_manager(enabled_for_user=False)
    runtime = automatic_memory(
        unprivileged,
        "bob",
        "s",
        [],
        [HumanMessage(id="u-1", content="Hello")],
        agent_code="agent-a",
        memory_settings={"enabled": True},
    )
    assert runtime is None
    unprivileged.memory_enabled_for_user.assert_called_once_with("bob")
    unprivileged.memory_request.assert_not_called()

    # 端到端通过 ChatCompletionAgent 确认零记忆工具与零记忆图节点注入
    agent = ChatCompletionAgent(
        memory_agent_code="agent-a",
        chat_model=MockChatModel(responses=["No memory."]),
        resource_manager=unprivileged,
        executor_info={"executor": "bob"},
        thread_id="session-denied",
        agent_info={"memory_settings": {"enabled": True}},
    )
    messages = [HumanMessage(id="u-1", content="Hello")]
    graph, config = agent._get_agent(messages, execute_kwargs=ExecuteKwargs())
    node_names = set(graph.get_graph().nodes.keys())
    assert "memory_prepare" not in node_names
    assert "memory_complete" not in node_names
    assert graph.invoke({"messages": messages}, config)["messages"][-1].content == "No memory."
    unprivileged.memory_request.assert_not_called()


def test_missing_transport_seam_or_identity_returns_none():
    enabled = {"enabled": True}
    assert automatic_memory(object(), "alice", "s", [], [], agent_code="agent-a", memory_settings=enabled) is None
    mgr = make_memory_manager()
    assert automatic_memory(mgr, "", "s", [], [], agent_code="agent-a", memory_settings=enabled) is None
    assert automatic_memory(mgr, "alice", "", [], [], agent_code="agent-a", memory_settings=enabled) is None
    assert automatic_memory(mgr, "alice", "s", [], [], agent_code="", memory_settings=enabled) is None


@pytest.mark.parametrize(
    "bad_settings",
    [
        {"enabled": True, "max_memories": 0},
        {"enabled": True, "max_memories": True},
        {"enabled": True, "max_profiles": 0},
        {"enabled": True, "max_query_chars": -10},
        {"enabled": True, "max_context_chars": -1},
    ],
)
def test_invalid_agent_limits_degrade_to_none(manager, bad_settings):
    assert automatic_memory(manager, "alice", "s", [], [], agent_code="agent-a", memory_settings=bad_settings) is None


def test_agent_memory_settings_limits_apply_and_clamp_to_backend_schema(manager):
    runtime = automatic_memory(
        manager,
        "alice",
        "s",
        [],
        [HumanMessage(id="u-1", content="Remember my environment")],
        agent_code="agent-a",
        memory_settings={
            "enabled": True,
            "max_memories": 2,
            "max_profiles": 999,
            "max_query_chars": 9999,
            "max_context_chars": 120,
        },
    )
    assert runtime is not None
    assert runtime.write_timeout == 15.0
    assert runtime.reference_timeout == 2.0
    assert runtime.max_memories == 2
    assert runtime.max_profiles == 50
    assert runtime.max_query_chars == 2000
    _, ctx = runtime.context({})
    assert "session_date" not in ctx
    state = {"messages": [HumanMessage(id="u-1", content="Remember my environment")]}
    state.update(runtime.prepare(state, {}))
    prepared = runtime.prepared_context(state, {})
    assert prepared is not None
    assert len(prepared["hits"]) == 2

    # 超出服务端上限的 max_memories 也会被限幅到 50
    clamped = automatic_memory(
        manager,
        "alice",
        "s",
        [],
        [],
        agent_code="agent-a",
        memory_settings={"enabled": True, "max_memories": 500},
    )
    assert clamped is not None
    assert clamped.max_memories == 50


def test_chat_completion_agent_wires_memory_end_to_end_and_degrades_on_failure(manager):
    agent = ChatCompletionAgent(
        memory_agent_code="agent-a",
        chat_model=MockChatModel(responses=["Done."]),
        resource_manager=manager,
        executor_info={"executor": "alice"},
        thread_id="session-1",
        agent_info={"memory_settings": {"enabled": True}},
    )
    messages = [HumanMessage(id="u-1", content="Save this")]
    graph, config = agent._get_agent(messages, execute_kwargs=ExecuteKwargs())
    result = graph.invoke({"messages": messages}, config)
    assert result["messages"][-1].content == "Done."
    assert [m["role"] for m in ingested_messages(manager)] == ["user", "assistant"]

    # 远端故障时 best-effort 降级，普通对话不受阻断
    broken = make_memory_manager()
    broken.memory_request.side_effect = ConnectionError("service down")
    agent_broken = ChatCompletionAgent(
        memory_agent_code="agent-a",
        chat_model=MockChatModel(responses=["Still works."]),
        resource_manager=broken,
        executor_info={"executor": "alice"},
        thread_id="session-2",
        agent_info={"memory_settings": {"enabled": True}},
    )
    graph2, config2 = agent_broken._get_agent(messages, execute_kwargs=ExecuteKwargs())
    assert graph2.invoke({"messages": messages}, config2)["messages"][-1].content == "Still works."


def test_completed_history_and_session_date_filtering():
    history = [
        {"id": 1, "role": "user", "content": "Hello", "created_at": "2026-10-20T08:00:00Z"},
        {
            "id": 2,
            "role": "assistant",
            "content": "Completed answer",
            "status": "complete",
            "created_at": "2026-10-20T08:01:00Z",
        },
        {
            "id": 3,
            "role": "assistant",
            "content": "Draft incomplete",
            "status": "loading",
            "created_at": "2026-10-20T08:02:00Z",
        },
    ]
    assert session_date(history) == "2026-10-20"
    assert session_date([]) == datetime.now(timezone.utc).date().isoformat()
    restored = completed_history(history, "session-1")
    assert [item["role"] for item in restored] == ["user", "assistant"]
    assert restored[1]["text"] == "Completed answer"


def test_automatic_memory_reference_audit_defaults_and_overrides(manager, monkeypatch):
    """默认关闭引用审计，缺省回退至全局配置，显式 memory_settings 优先覆盖。"""
    # 默认配置为 False
    monkeypatch.setitem(settings._resolved, "BKAI_MEMORY_V1_ENABLE_REFERENCE_AUDIT", False)
    default_runtime = automatic_memory(
        manager, "alice", "s", [], [], agent_code="agent-a", memory_settings={"enabled": True}
    )
    assert default_runtime is not None
    assert default_runtime.enable_reference_audit is False

    # memory_settings 显式开启覆盖全局 False
    explicit_on = automatic_memory(
        manager,
        "alice",
        "s",
        [],
        [],
        agent_code="agent-a",
        memory_settings={"enabled": True, "enable_reference_audit": True},
    )
    assert explicit_on is not None
    assert explicit_on.enable_reference_audit is True

    # 全局配置为 True 或布尔字符串时，缺省继承为 True，但显式 False 可强制关闭
    monkeypatch.setitem(settings._resolved, "BKAI_MEMORY_V1_ENABLE_REFERENCE_AUDIT", "yes")
    inherited_on = automatic_memory(
        manager, "alice", "s", [], [], agent_code="agent-a", memory_settings={"enabled": True}
    )
    assert inherited_on is not None
    assert inherited_on.enable_reference_audit is True

    explicit_off = automatic_memory(
        manager,
        "alice",
        "s",
        [],
        [],
        agent_code="agent-a",
        memory_settings={"enabled": True, "enable_reference_audit": False},
    )
    assert explicit_off is not None
    assert explicit_off.enable_reference_audit is False

    # 非法布尔值安全降级返回 None
    assert (
        automatic_memory(
            manager,
            "alice",
            "s",
            [],
            [],
            agent_code="agent-a",
            memory_settings={"enabled": True, "enable_reference_audit": "not-a-bool"},
        )
        is None
    )


def test_host_memory_scopes_isolate_snapshots_prepared_state_and_cooldown():
    class Manager(BaseResourceManager):
        def __init__(self, scope):
            self.tenant_id = "t"
            self.memory_cache_scope = scope

        def memory_request(self, method, subpath, **kwargs):
            if self.memory_cache_scope == "unavailable":
                raise RuntimeError("暂时不可用")
            return {"catalog_text": self.memory_cache_scope} if subpath == "context" else {"items": []}

    state = {"messages": [HumanMessage(id="m", content="列出偏好")]}

    def runtime(scope):
        return automatic_memory(Manager(scope), "alice", "s", [], [], agent_code="a", memory_settings={"enabled": True})

    reset_memory_runtime_caches()
    try:
        assert not runtime("unavailable").prepare(state)["memory"]["scope"]
        preview = runtime("preview")
        prepared = preview.prepare(state)
        assert prepared["memory"]["catalog_text"] == "preview"
        live = runtime("live")
        assert live.prepared_context({**state, **prepared}) is None
        assert live.prepare(state)["memory"]["catalog_text"] == "live"
        assert runtime("preview").prepared_context({**state, **prepared})["catalog_text"] == "preview"
    finally:
        reset_memory_runtime_caches()


def test_stateless_http_turns_share_frozen_l0_and_cooldown_across_resource_manager_instances():
    """模拟生产多轮无状态 HTTP 对话：每轮新建 BaseResourceManager 子类实例，仍跨轮复用 Turn-0 L0 与故障冷却。"""
    context_calls: list[str] = []
    search_calls: list[str] = []
    profiles_state = [
        {"memory_id": "p-1", "memory_type": "user_profile", "summary": "初始画像", "source_label": "空间画像"}
    ]
    fail_mode = {"context": False}

    class _StatelessHttpManager(BaseResourceManager):
        def __init__(self) -> None:
            self.tenant_id = "tenant-prod"

        def memory_enabled_for_user(self, username: str) -> bool:
            return bool(username)

        def memory_request(self, method: str, subpath: str, *, username: str, agent_code: str = "", payload=None, **kw):
            del method, username, agent_code, payload, kw
            if subpath == "context":
                context_calls.append("context")
                if fail_mode["context"]:
                    raise RuntimeError("503 down")
                return {"profiles": list(profiles_state), "catalog_text": "- 目录 A"}
            if subpath == "search":
                search_calls.append("search")
                return {"items": []}
            return {}

    reset_memory_runtime_caches()
    try:
        # Turn 0（HTTP 请求 1）：首次拉取并冻结 L0
        rt0 = automatic_memory(
            _StatelessHttpManager(),
            "alice",
            "http-sess-1",
            [],
            [HumanMessage(id="u-1", content="第一轮")],
            agent_code="agent-prod",
            memory_settings={"enabled": True},
        )
        assert rt0 is not None
        res0 = rt0.prepare({"messages": [HumanMessage(id="u-1", content="第一轮")]}, {})
        assert res0["memory"]["profiles"][0]["summary"] == "初始画像"
        assert len(context_calls) == 1
        assert len(search_calls) == 1

        # 服务端画像中途变更；Turn 1（HTTP 请求 2，全新 Manager + MemoryRuntime）必须命中冻结快照且不再调用 context
        profiles_state[0] = {
            "memory_id": "p-2",
            "memory_type": "user_profile",
            "summary": "中途变更画像",
            "source_label": "空间画像",
        }
        rt1 = automatic_memory(
            _StatelessHttpManager(),
            "alice",
            "http-sess-1",
            [],
            [HumanMessage(id="u-2", content="第二轮")],
            agent_code="agent-prod",
            memory_settings={"enabled": True},
        )
        assert rt1 is not None
        res1 = rt1.prepare({"messages": [HumanMessage(id="u-2", content="第二轮")]}, {})
        assert res1["memory"]["profiles"][0]["summary"] == "初始画像"
        assert len(context_calls) == 1
        assert len(search_calls) == 2

        # 故障冷却同样跨无状态 HTTP 请求生效（新用户/会话首次 503 后，第二次新请求不再重打 context）
        fail_mode["context"] = True
        rt_err1 = automatic_memory(
            _StatelessHttpManager(),
            "bob",
            "http-sess-err",
            [],
            [HumanMessage(id="u-e1", content="问")],
            agent_code="agent-prod",
            memory_settings={"enabled": True},
        )
        assert rt_err1 is not None
        rt_err1.prepare({"messages": [HumanMessage(id="u-e1", content="问")]}, {})
        calls_after_err = len(context_calls)
        assert calls_after_err == 2

        rt_err2 = automatic_memory(
            _StatelessHttpManager(),
            "bob",
            "http-sess-err",
            [],
            [HumanMessage(id="u-e2", content="再问")],
            agent_code="agent-prod",
            memory_settings={"enabled": True},
        )
        assert rt_err2 is not None
        rt_err2.prepare({"messages": [HumanMessage(id="u-e2", content="再问")]}, {})
        assert len(context_calls) == calls_after_err
    finally:
        reset_memory_runtime_caches()


def test_team_directory_is_reloaded_after_access_changes():
    class Manager(BaseResourceManager):
        def __init__(self):
            self.tenant_id = "tenant"
            self.app_code = "helper"
            self.catalog = "团队目录"

        def memory_request(self, method, subpath, **kwargs):
            if subpath == "context":
                return {"catalog_text": self.catalog, "cacheable": False}
            return {"items": []}

    manager = Manager()
    state = {"messages": [HumanMessage(id="grant", content="查资料")]}

    def build():
        return automatic_memory(
            manager, "alice", "grant", [], [], agent_code="helper", memory_settings={"enabled": True}
        )

    runtime = build()
    prepared = {**state, **runtime.prepare(state)}
    assert runtime.prepared_context(prepared)["catalog_text"] == "团队目录"
    manager.catalog = ""
    assert build().prepared_context(prepared) is None
    assert runtime.prepare(state)["memory"]["catalog_text"] == ""
    assert runtime.prepared_context(prepared) is None
    assert build().prepare(state)["memory"]["catalog_text"] == ""


def test_independent_read_save_and_learning(manager):
    def runtime(**settings):
        return automatic_memory(manager, "alice", "s", [], [], agent_code="a", memory_settings=settings)

    reader = runtime(enabled=False, can_read=True)
    assert {tool.name for tool in reader.make_tools()} == {"memory_read", "memory_search"}
    assert not reader.allow_auto_write
    reader.complete({"messages": [HumanMessage(id="question", content="你好"), AIMessage(id="answer", content="你好")]})
    manager.memory_request.assert_not_called()
    writer = runtime(enabled=True, can_read=False, can_save=True, allow_auto_write=False)
    assert [tool.name for tool in writer.make_tools()] == ["memory_save"]
    assert not writer.allow_auto_write
    writer.prepare({})
    manager.memory_request.assert_not_called()


def test_chat_uses_published_memory_revision_for_reads_and_learning(manager):
    agent = ChatCompletionAgent(
        memory_agent_code="helper",
        chat_model=MockChatModel(responses=["已完成"]),
        resource_manager=manager,
        executor_info={"executor": "alice"},
        thread_id="revision",
        agent_info={"memory_settings": {"enabled": True, "max_memories": 7}, "memory_revision": "helper:3"},
    )
    messages = [HumanMessage(id="request", content="记住我的偏好")]
    graph, config = agent._get_agent(messages, execute_kwargs=ExecuteKwargs())
    graph.invoke({"messages": messages}, config)
    requests = {c.args[1]: c.kwargs for c in manager.memory_request.call_args_list}
    assert {"context", "search", "sessions/rounds"} <= requests.keys()
    assert requests["search"]["payload"]["top_k"] == 7
    assert all(req["headers"] == {"X-Memory-Revision": "helper:3"} for req in requests.values())


@pytest.mark.parametrize("revision", ["helper:2", "helper:3", "helper:4", "other:3", ""])
def test_only_same_revision_reuses_prepared_memory(manager, revision):
    msg = HumanMessage(id="q", content="发布流程")
    state = {"messages": [msg]}

    def build(revision):
        return automatic_memory(
            manager,
            "alice",
            "same",
            [],
            [msg],
            agent_code="helper",
            memory_settings={"enabled": True},
            memory_revision=revision,
        )

    state.update(build("helper:3").prepare(state, {}))
    assert (build(revision).prepared_context(state, {}) is not None) == (revision == "helper:3")
