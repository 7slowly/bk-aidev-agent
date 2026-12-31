"""SessionMemoryService 单元测试：内联/拆分工具消息压缩、首尾裁剪、轮次封批与一站式记忆抽取。"""

from __future__ import annotations

import pytest
from aidev_memory.enums import MemoryLayer, MemoryType, SessionRole, SessionTrigger
from aidev_memory.exceptions import InvalidInputError
from aidev_memory.protocols import AlgorithmConfig, RuntimeHooks, SessionMessage, SessionToolCall
from aidev_memory.services.session import SessionMemoryService

from ...conftest import ScriptedLLM


def test_compress_inline_tool_results_system_skip_and_leading_trim() -> None:
    cfg = AlgorithmConfig(
        batch_turn_threshold=2,
        tool_result_max_bytes=60,
        tool_result_head_bytes=20,
        tool_result_tail_bytes=15,
    )
    svc = SessionMemoryService(cfg)

    messages = [
        SessionMessage(role=SessionRole.SYSTEM, content="You are a helpful agent.", message_id="sys-1"),
        SessionMessage(role=SessionRole.ASSISTANT, content="残留首部助手消息", message_id="orphan-a1"),
        SessionMessage(role=SessionRole.USER, content="帮我查一下网关集群的状态", message_id="u-1"),
        SessionMessage(
            role=SessionRole.ASSISTANT,
            content="",
            message_id="a-mem-only",
            tool_calls=(SessionToolCall(tool_name="memory_search", arguments={"q": "gateway"}, result_text="hit"),),
        ),
        SessionMessage(
            role=SessionRole.ASSISTANT,
            content="正在执行检查",
            message_id="a-1",
            tool_calls=(
                SessionToolCall(
                    tool_name="check_gateway",
                    tool_call_id="tc-1",
                    arguments='{"host": "gw.internal"}',
                    result_text="HEAD_OK_" + ("x" * 100) + "_TAIL_DONE",
                ),
            ),
        ),
        SessionMessage(role=SessionRole.USER, content="第二轮问题", message_id="u-2"),
        SessionMessage(role=SessionRole.ASSISTANT, content="第二轮回答", message_id="a-2"),
        SessionMessage(role=SessionRole.USER, content="第三轮未满批尾部", message_id="u-3"),
        SessionMessage(role=SessionRole.ASSISTANT, content="第三轮回答", message_id="a-3"),
    ]

    res = svc.compress(
        messages,
        trigger_reason=SessionTrigger.TURN_THRESHOLD,
        memory_tool_names=("memory_search",),
        drop_leading_non_user=True,
    )
    assert len(res.batches) == 1
    batch = res.batches[0]
    assert batch.message_ids == ("u-1", "a-1", "u-2", "a-2")
    assert res.consumed_message_ids == ("u-1", "a-1", "u-2", "a-2")
    assert [m.message_id for m in res.remaining_messages] == ["u-3", "a-3"]

    assert "memory_search" not in batch.new_messages_text
    assert "tool(check_gateway): HEAD_OK_" in batch.new_messages_text
    assert "bytes omitted by truncate" in batch.new_messages_text

    with pytest.raises(InvalidInputError):
        svc.compress(messages[1:4], drop_leading_non_user=False)


def test_extract_end_to_end_with_ordered_map_and_detail_suppression() -> None:
    cfg = AlgorithmConfig(batch_turn_threshold=1, max_concurrency=2)
    svc = SessionMemoryService(cfg)

    messages = [
        SessionMessage(role=SessionRole.USER, content="我的职业是云原生架构师", message_id="m-u1"),
        SessionMessage(role=SessionRole.ASSISTANT, content="已记录", message_id="m-a1"),
        SessionMessage(role=SessionRole.USER, content="部署集群配置如下", message_id="m-u2"),
        SessionMessage(role=SessionRole.ASSISTANT, content="收到配置", message_id="m-a2"),
    ]

    llm = ScriptedLLM(
        {
            "extract_session_memories": [
                {
                    "memories": [
                        {"type": "user_profile", "content": "用户的职业是云原生架构师。"},
                        {"type": "invalid_type", "content": "应被单条丢弃"},
                    ]
                },
                {
                    "memories": [
                        {
                            "type": "fact",
                            "content": "2026-06-15，用户提交了集群配置。",
                            "details": "replicas: 3\nregion: ap-guangzhou",
                        }
                    ]
                },
            ]
        }
    )

    map_calls: list[int] = []

    def fake_map(func, items, max_conc):  # type: ignore[no-untyped-def]
        map_calls.append(max_conc)
        return [func(item) for item in items]

    out = svc.extract(
        messages,
        llm=llm,
        session_date="2026-06-15",
        trigger_reason=SessionTrigger.MANUAL,
        hooks=RuntimeHooks(map_ordered=fake_map),
    )
    assert map_calls == [2]
    assert len(out.batches) == 2
    assert len(out.candidates) == 2
    assert out.candidates[0] == out.candidates[0].__class__(
        layer=MemoryLayer.SOURCE,
        memory_type=MemoryType.USER_PROFILE,
        content="用户的职业是云原生架构师。",
    )
    assert out.candidates[1].memory_type == MemoryType.FACT
    assert out.candidates[1].details == "replicas: 3\nregion: ap-guangzhou"
    assert out.remaining_messages == ()

    llm.push(
        "extract_session_memories",
        {"memories": [{"type": "fact", "content": "2026-06-15，用户执行了私密变更。", "details": "不得落盘的原文"}]},
    )
    suppressed = svc.extract(
        messages[2:],
        llm=llm,
        no_detail_message_ids=("m-u2", "m-a2"),
    )
    assert len(suppressed.candidates) == 1
    assert suppressed.candidates[0].details is None
