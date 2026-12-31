"""LLMAttempt 调用监控指标事件模型单元测试。"""

from dataclasses import FrozenInstanceError

import pytest
from aidev_memory.enums import AttemptStatus, PromptName
from aidev_memory.telemetry import LLMAttempt


def test_llm_attempt_is_frozen_and_contains_no_raw_text_fields() -> None:
    attempt = LLMAttempt(
        prompt_name=PromptName.MEMORY_RESOLVE,
        attempt=1,
        status=AttemptStatus.SUCCEEDED,
        duration_seconds=0.125,
        prompt_bytes=2048,
        raw_valid=False,
        fallbacks_applied=("strip_markdown_fence",),
    )
    assert attempt.prompt_name == "memory_resolve"
    assert attempt.status == "succeeded"
    assert attempt.fallbacks_applied == ("strip_markdown_fence",)
    assert not hasattr(attempt, "system_prompt")
    assert not hasattr(attempt, "user_prompt")
    assert not hasattr(attempt, "raw_output")

    with pytest.raises(FrozenInstanceError):
        attempt.attempt = 2  # type: ignore[misc]
