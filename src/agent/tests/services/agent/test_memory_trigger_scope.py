"""单轮只含当前问答，重新开启不补抽取历史，自定义运行时也不合并整段图历史。"""

from __future__ import annotations

import copy

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from aidev_agent.core.tools.memory import MemoryRuntime
from tests.services.agent.memory_runtime import ingested_messages, make_memory_manager, personal_memory


@pytest.fixture
def scope_manager():
    return make_memory_manager()


def history_pair(prefix, eligible=True):
    return [
        {"id": prefix + "-u", "role": "user", "content": prefix + " user"},
        {
            "id": prefix + "-a",
            "role": "assistant",
            "content": prefix + " answer",
            "builtin_property": {"memory_source_complete": eligible},
        },
    ]


@pytest.mark.parametrize("eligible", [False, True])
@pytest.mark.parametrize("history_size", [1, 40])
def test_reenable_only_submits_new_question_and_answer(scope_manager, eligible, history_size):
    history = sum([history_pair(str(i), eligible) for i in range(history_size)], [])
    original = copy.deepcopy(history)
    messages = [HumanMessage(id="new-u", content="New question")]
    assert (
        personal_memory(
            scope_manager, "alice", "s", history, messages, agent_code="agent", memory_settings={"enabled": False}
        )
        is None
    )
    scope_manager.memory_request.assert_not_called()
    runtime = personal_memory(
        scope_manager, "alice", "s", history, messages, agent_code="agent", memory_settings={"enabled": True}
    )
    assert [item["message_id"] for item in runtime.context({})[1]["messages"]] == ["new-u"]
    runtime.complete({"messages": [AIMessage(id="new-a", content="New answer")]}, {})
    assert [item["message_id"] for item in ingested_messages(scope_manager)] == ["new-u", "new-a"]
    assert history == original


def test_explicit_memory_write_never_uploads_history(scope_manager):
    runtime = personal_memory(
        scope_manager,
        "alice",
        "s",
        history_pair("old"),
        [HumanMessage(id="new-u", content="Remember Python")],
        agent_code="agent",
        memory_settings={"enabled": True},
    )
    tools = {tool.name: tool for tool in runtime.make_tools()}
    tools["memory_write"].invoke({"memory_type": "fact", "summary": "The user prefers Python"})
    assert ingested_messages(scope_manager) == []
    write_call = scope_manager.memory_request.call_args
    assert write_call.args == ("POST", "records")
    assert write_call.kwargs["payload"]["summary"] == "The user prefers Python"
    assert "messages" not in write_call.kwargs["payload"]


def test_custom_runtime_cannot_merge_all_graph_history_into_round(scope_manager):
    context = {
        "username": "alice",
        "agent_code": "agent",
        "session_id": "s",
        "session_date": "2026-10-26",
        "messages": [],
    }
    runtime = MemoryRuntime(lambda _: context, transport=scope_manager)
    old = [HumanMessage(id="old-u", content="Old question"), AIMessage(id="old-a", content="Old answer")]
    current = [
        HumanMessage(id="new-u", content="New question", response_metadata={"timestamp": "2026-10-26T00:00:00Z"}),
        AIMessage(id="new-a", content="New answer"),
    ]
    runtime.complete({"messages": old + current}, {})
    assert [item["message_id"] for item in ingested_messages(scope_manager)] == ["new-u", "new-a"]
