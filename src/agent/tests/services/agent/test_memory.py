"""标准 SDK 对话入口 `automatic_memory` / `completed_history` / `session_date` 单测。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from langchain_core.messages import HumanMessage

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
        {"enabled": True, "max_context_chars": -1},
    ],
)
def test_invalid_agent_limits_degrade_to_none(manager, bad_settings):
    assert automatic_memory(manager, "alice", "s", [], [], agent_code="agent-a", memory_settings=bad_settings) is None


def test_agent_memory_settings_limits_apply_to_prefetch(manager):
    runtime = automatic_memory(
        manager,
        "alice",
        "s",
        [],
        [HumanMessage(id="u-1", content="Remember my environment")],
        agent_code="agent-a",
        memory_settings={"enabled": True, "max_memories": 2, "max_context_chars": 120},
    )
    assert runtime is not None
    assert runtime.write_timeout == 15.0
    assert runtime.reference_timeout == 8.0
    state = {"messages": [HumanMessage(id="u-1", content="Remember my environment")]}
    state.update(runtime.prepare(state, {}))
    assert len(runtime.prepared_hits(state, {})) == 2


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
