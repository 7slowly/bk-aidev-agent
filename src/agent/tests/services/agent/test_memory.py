"""标准 SDK 对话入口 `automatic_memory` / `completed_history` / `session_date` 单测。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from langchain_core.messages import HumanMessage

from aidev_agent.config import settings
from aidev_agent.packages.langchain_core.models.mock import MockChatModel
from aidev_agent.pydantic_models import ExecuteKwargs
from aidev_agent.services.agent.chat import ChatCompletionAgent
from aidev_agent.services.agent.memory import automatic_memory, completed_history, session_date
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
    monkeypatch.setitem(settings._resolved, "BKAI_MEMORY_V2_ENABLE_REFERENCE_AUDIT", False)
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
    monkeypatch.setitem(settings._resolved, "BKAI_MEMORY_V2_ENABLE_REFERENCE_AUDIT", "yes")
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
