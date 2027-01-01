"""Original source contracts survive completion and persistence across rounds."""

from __future__ import annotations

import asyncio
import copy
import json
from unittest.mock import MagicMock

import pytest
from aidev_agent.services.agent.memory import completed_history
from aidev_agent.services.event_handlers.agui_writer import AGUISessionWriter
from aidev_agent.utils.message_metadata import assistant_source_text
from langchain_core.messages import AIMessage
from tests.services.agent.memory_runtime import ingested_messages, make_memory_manager, personal_memory

from .test_memory_native_source import capture


@pytest.fixture
def contract_manager():
    return make_memory_manager()


@pytest.fixture
def source_writer():
    client, rows = MagicMock(), []

    def create(*, json, headers):
        rows.append(copy.deepcopy(json))
        return {"data": {"id": 1}}

    def update(*, path_params, json, headers, timeout=None):
        rows[0].update(copy.deepcopy(json))

    client.api.create_chat_session_content.side_effect = create
    client.api.update_chat_session_content.side_effect = update
    return AGUISessionWriter("s", client, username="alice"), rows


@pytest.mark.parametrize("structured", [False, True])
@pytest.mark.parametrize("body", ["\n  Keep Case\n\n", "    indented code  \n", "\tKeep\r\n\r\n"])
def test_verbatim_body_survives_current_writer_and_next_round(contract_manager, source_writer, structured, body):
    text = json.dumps({"action": "Final Answer", "action_input": body}) if structured else body
    events, answer = asyncio.run(capture(text, structured, False))
    writer, rows = source_writer
    for event in events:
        writer(event)
    runtime = personal_memory(contract_manager, "alice", "s", [], [], agent_code="agent")
    runtime.complete({"messages": [answer]}, {})
    current = ingested_messages(contract_manager)
    restored = completed_history(
        [{**row, "builtin_property": row["property"]["builtin_property"]} for row in rows], "s"
    )
    assert assistant_source_text(answer) == body
    assert [m["text"] for m in restored] == [m["text"] for m in current] and current[0]["text"] == body
    assert rows[0]["content"] == text.strip()


@pytest.mark.parametrize("proof", [{"status": "complete"}, {"builtin_property": {"memory_source_complete": True}}])
def test_completed_history_keeps_unknown_time_without_automatic_replay(contract_manager, proof):
    record = {"id": "old", "role": "assistant", "content": "\n Keep Case\n", **proof}
    restored = completed_history([record], "s")
    assert restored == [{"message_id": "old", "role": "assistant", "text": "\n Keep Case\n", "complete": True}]
    runtime = personal_memory(contract_manager, "alice", "s", [record], [], agent_code="agent")
    runtime.complete({"messages": [AIMessage(id="next", content="Next answer")]}, {})
    sent = ingested_messages(contract_manager)
    assert [item["message_id"] for item in sent] == ["next"]


def test_completed_host_message_without_time_is_not_replayed_in_next_round(contract_manager):
    answer = AIMessage(id="old", content="Host answer", response_metadata={"memory_source_complete": True})
    runtime = personal_memory(contract_manager, "alice", "s", [], [answer], agent_code="agent")
    runtime.complete({"messages": [AIMessage(id="next", content="Next answer")]}, {})
    sent = ingested_messages(contract_manager)
    assert [item["message_id"] for item in sent] == ["next"]


@pytest.mark.parametrize("body", ["", " \n\t", "<think>private</think>\n\n"])
def test_empty_visible_body_is_still_excluded(contract_manager, body):
    runtime = personal_memory(contract_manager, "alice", "s", [], [], agent_code="agent")
    runtime.complete({"messages": [AIMessage(id="empty", content=body)]}, {})
    assert ingested_messages(contract_manager) == []
