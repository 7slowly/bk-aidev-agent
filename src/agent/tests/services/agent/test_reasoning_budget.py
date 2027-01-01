"""Reasoning exhaustion is bounded with and without personal memory."""

import asyncio
import json
from uuid import uuid4

import pytest
from ag_ui.core import EventType
from aidev_agent.core.ag_ui.aidev_agent import AidevAGUIAgent
from aidev_agent.core.ag_ui.types import AgentInput
from aidev_agent.core.nodes.model.quality_gate import THINKING_EXHAUSTED_MESSAGE
from aidev_agent.pydantic_models import ExecuteKwargs
from aidev_agent.services.agent.chat import ChatCompletionAgent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from tests.services.agent.memory_runtime import ingested_messages, make_memory_manager


class CountingReasoningModel(FakeMessagesListChatModel):
    model_name: str = "reasoning-budget-test"
    invocations: int = 0

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, *args, **kwargs):
        self.invocations += 1
        return super()._generate(*args, **kwargs)


@pytest.fixture
def budget_agent(agent_enabled, user_allowed):
    manager = make_memory_manager()
    if not user_allowed:
        manager.memory_request.side_effect = PermissionError("memory disabled for user")
    model = CountingReasoningModel(
        responses=[
            AIMessage(
                content="",
                additional_kwargs={"reasoning_content": "thinking without an answer"},
                response_metadata={"finish_reason": "length"},
            )
        ]
    )
    agent = ChatCompletionAgent(
        memory_agent_code="budget-agent",
        chat_model=model,
        resource_manager=manager,
        executor_info={"executor": "alice"},
        thread_id="budget-thread",
        agent_info={"memory_settings": {"enabled": agent_enabled}},
    )
    return agent, model, manager


@pytest.mark.parametrize("agent_enabled,user_allowed", [(False, True), (True, False), (True, True)])
@pytest.mark.parametrize("asynchronous", [False, True])
def test_reasoning_exhaustion_makes_one_model_call_and_never_writes_memory(
    budget_agent, agent_enabled, user_allowed, asynchronous
):
    agent, model, manager = budget_agent
    messages = [HumanMessage(id="user-1", content="Remember my preference")]
    graph, config = agent._get_agent(messages, execute_kwargs=ExecuteKwargs())
    state = {"messages": messages}
    result = asyncio.run(graph.ainvoke(state, config)) if asynchronous else graph.invoke(state, config)
    assert result["messages"][-1].content == THINKING_EXHAUSTED_MESSAGE
    assert model.invocations == 1
    assert ingested_messages(manager) == []
    write_calls = [
        call
        for call in manager.memory_request.call_args_list
        if len(call.args) >= 2 and call.args[1].startswith("records")
    ]
    assert write_calls == []


@pytest.mark.parametrize("agent_enabled,user_allowed", [(False, True), (True, True)])
async def test_reasoning_budget_failure_reaches_the_chat_card(budget_agent):
    agent, model, _ = budget_agent
    messages = [HumanMessage(id="user-1", content="Remember my preference")]
    graph, config = agent._get_agent(messages, execute_kwargs=ExecuteKwargs())
    graph.checkpointer = InMemorySaver()
    config.setdefault("configurable", {})["thread_id"] = "budget-thread"
    adapter = AidevAGUIAgent(name="budget", graph=graph, config=config)
    request = AgentInput(
        thread_id="budget-thread",
        run_id=str(uuid4()),
        state={},
        messages=[{"id": "user-1", "role": "user", "content": "Remember my preference"}],
        stream_input={"messages": messages},
        tools=[],
        context=[],
        forwarded_props={},
    )
    events = [json.loads(frame.removeprefix("data:").strip()) async for frame in adapter.run(request)]
    text = "".join(event.get("delta", "") for event in events if event["type"] == EventType.TEXT_MESSAGE_CONTENT)
    assert text.count(THINKING_EXHAUSTED_MESSAGE) == 1
    assert model.invocations == 1
