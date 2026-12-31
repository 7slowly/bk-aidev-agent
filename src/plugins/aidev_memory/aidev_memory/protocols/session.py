"""会话压缩与会话记忆抽取的数据契约（原生兼容拆分式工具消息与内联 result_text 格式）。"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from ._validation import check_bool, check_enum, check_int, check_nonblank_str, check_optional_str, check_unique_ids
from .memory import MemoryDraft
from ..enums import SessionRole
from ..exceptions import InvalidInputError


@dataclass(frozen=True)
class SessionToolCall:
    """单次工具调用载荷：支持 dict 或原始文本参数，并支持内联携带工具执行结果 result_text。"""

    tool_name: str
    tool_call_id: str | None = None
    arguments: Mapping[str, Any] | str | None = None
    result_text: str | None = None

    def __post_init__(self) -> None:
        name = check_nonblank_str(self.tool_name, "tool_name", strip=True)
        call_id = check_optional_str(self.tool_call_id, "tool_call_id", blank_to_none=True)
        res = check_optional_str(self.result_text, "result_text", blank_to_none=True)

        args_obj: dict[str, Any] = {}
        if self.arguments is not None:
            if isinstance(self.arguments, Mapping):
                args_obj = dict(self.arguments)
            elif type(self.arguments) is str:
                raw_text = self.arguments.strip()
                if raw_text:
                    try:
                        parsed = json.loads(raw_text)
                        args_obj = parsed if isinstance(parsed, dict) else {"input": raw_text}
                    except json.JSONDecodeError:
                        args_obj = {"input": raw_text}
            else:
                raise InvalidInputError("SessionToolCall.arguments 必须为映射、字符串或 None")

        object.__setattr__(self, "tool_name", name)
        object.__setattr__(self, "tool_call_id", call_id)
        object.__setattr__(self, "arguments", args_obj)
        object.__setattr__(self, "result_text", res)


@dataclass(frozen=True)
class SessionMessage:
    """会话消息记录（兼容 system 自动忽略、assistant 工具调用及内联工具结果）。"""

    role: SessionRole
    content: str = ""
    message_id: str | None = None
    tool_calls: tuple[SessionToolCall, ...] = ()
    tool_call_id: str | None = None
    tool_name: str | None = None

    def __post_init__(self) -> None:
        role = check_enum(self.role, SessionRole, "role")
        assert role is not None
        if type(self.content) is not str:
            raise InvalidInputError("SessionMessage.content 必须为字符串")
        mid = check_optional_str(self.message_id, "message_id", blank_to_none=True)
        tc_id = check_optional_str(self.tool_call_id, "tool_call_id", blank_to_none=True)
        tname = check_optional_str(self.tool_name, "tool_name", blank_to_none=True)

        if isinstance(self.tool_calls, (str, bytes)) or not isinstance(self.tool_calls, Iterable):
            raise InvalidInputError("SessionMessage.tool_calls 必须为 SessionToolCall 序列")
        calls: list[SessionToolCall] = []
        for item in self.tool_calls:
            if not isinstance(item, SessionToolCall):
                raise InvalidInputError("tool_calls 元素必须为 SessionToolCall")
            calls.append(item)

        if role == SessionRole.TOOL and calls:
            raise InvalidInputError("role='tool' 的消息不能同时携带 tool_calls")
        if role != SessionRole.TOOL and (tc_id is not None or tname is not None):
            raise InvalidInputError("仅 role='tool' 的消息可以指定 tool_call_id 或 tool_name")

        object.__setattr__(self, "role", role)
        object.__setattr__(self, "message_id", mid)
        object.__setattr__(self, "tool_calls", tuple(calls))
        object.__setattr__(self, "tool_call_id", tc_id)
        object.__setattr__(self, "tool_name", tname)


@dataclass(frozen=True)
class CompressedSessionBatch:
    """经过脱敏、工具裁剪与轮次边界切分后的单批可抽取会话视图。"""

    history_text: str
    new_messages_text: str
    message_ids: tuple[str, ...]
    rendered_chars: int
    suppress_details: bool = False

    def __post_init__(self) -> None:
        if type(self.history_text) is not str or type(self.new_messages_text) is not str:
            raise InvalidInputError("history_text 与 new_messages_text 必须为字符串")
        ids = check_unique_ids(self.message_ids, "message_ids")
        check_int(self.rendered_chars, "rendered_chars", min_value=0)
        check_bool(self.suppress_details, "suppress_details")
        object.__setattr__(self, "message_ids", ids)


@dataclass(frozen=True)
class SessionCompressResult:
    """纯计算会话压缩与切批结果（不调用 LLM）。"""

    batches: tuple[CompressedSessionBatch, ...]
    consumed_message_ids: tuple[str, ...]
    remaining_messages: tuple[SessionMessage, ...]
    total_rendered_chars: int

    def __post_init__(self) -> None:
        if not isinstance(self.batches, tuple) or any(not isinstance(b, CompressedSessionBatch) for b in self.batches):
            raise InvalidInputError("batches 必须为 CompressedSessionBatch 元组")
        ids = check_unique_ids(self.consumed_message_ids, "consumed_message_ids")
        if not isinstance(self.remaining_messages, tuple) or any(
            not isinstance(m, SessionMessage) for m in self.remaining_messages
        ):
            raise InvalidInputError("remaining_messages 必须为 SessionMessage 元组")
        check_int(self.total_rendered_chars, "total_rendered_chars", min_value=0)
        object.__setattr__(self, "consumed_message_ids", ids)


@dataclass(frozen=True)
class SessionExtractResult:
    """一站式会话压缩与记忆抽取结果。"""

    candidates: tuple[MemoryDraft, ...]
    consumed_message_ids: tuple[str, ...]
    remaining_messages: tuple[SessionMessage, ...]
    batches: tuple[CompressedSessionBatch, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.candidates, tuple) or any(not isinstance(c, MemoryDraft) for c in self.candidates):
            raise InvalidInputError("candidates 必须为 MemoryDraft 元组")
        ids = check_unique_ids(self.consumed_message_ids, "consumed_message_ids")
        if not isinstance(self.remaining_messages, tuple) or any(
            not isinstance(m, SessionMessage) for m in self.remaining_messages
        ):
            raise InvalidInputError("remaining_messages 必须为 SessionMessage 元组")
        if not isinstance(self.batches, tuple) or any(not isinstance(b, CompressedSessionBatch) for b in self.batches):
            raise InvalidInputError("batches 必须为 CompressedSessionBatch 元组")
        object.__setattr__(self, "consumed_message_ids", ids)
