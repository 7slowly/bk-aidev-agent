"""单次模型调用尝试的监控指标事件模型（仅含结构化指标，不含提示词或记忆原文）。"""

from dataclasses import dataclass

from ..enums import AttemptStatus, PromptName


@dataclass(frozen=True)
class LLMAttempt:
    """单次模型调用尝试的监控指标；仅当未经任何兜底修复即通过校验时 raw_valid 为 True。"""

    prompt_name: PromptName
    attempt: int
    status: AttemptStatus
    duration_seconds: float
    prompt_bytes: int
    raw_valid: bool
    fallbacks_applied: tuple[str, ...] = ()
