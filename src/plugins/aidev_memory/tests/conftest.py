"""离线单元测试共享夹具与脚本化假模型回调。"""

from __future__ import annotations

import json
from collections import defaultdict, deque
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from aidev_memory.protocols import LLMRequest

ReplyEntry = str | dict[str, Any] | list[Any] | Exception | Callable[[LLMRequest], str | dict[str, Any]]


class ScriptedLLM:
    """按 prompt_name 队列化返回离线模拟模型输出，并完整记录所有 LLMRequest 请求。"""

    def __init__(self, scripts: dict[str, list[ReplyEntry]] | None = None) -> None:
        self.requests: list[LLMRequest] = []
        self._queues: dict[str, deque[ReplyEntry]] = defaultdict(deque)
        for key, items in (scripts or {}).items():
            self._queues[str(key)].extend(items)

    def push(self, prompt_name: str, *replies: ReplyEntry) -> None:
        self._queues[str(prompt_name)].extend(replies)

    def __call__(self, request: LLMRequest) -> str:
        self.requests.append(request)
        key = request.prompt_name.value
        if not self._queues[key]:
            raise AssertionError(f"未配置 {key} 的离线模拟响应")
        entry = self._queues[key].popleft()
        if isinstance(entry, Exception):
            raise entry
        if callable(entry):
            out = entry(request)
            return out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)
        if isinstance(entry, str):
            return entry
        return json.dumps(entry, ensure_ascii=False)


@pytest.fixture
def base_now() -> datetime:
    return datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
