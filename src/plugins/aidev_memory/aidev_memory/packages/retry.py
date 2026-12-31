"""单次外部模型调用的重试、线性退避、取消检查、致命异常透传与调用指标上报编排。"""

from __future__ import annotations

import time
from collections.abc import Callable
from types import TracebackType
from typing import TypeVar

from .byte_budget import utf8_bytes
from .fallbacks import parse_json_with_fallbacks, track_output_fallbacks, unwrap_singleton_object
from ..enums import AttemptStatus
from ..exceptions import InvalidInputError, PromptValidationError, UpstreamCallError
from ..protocols.config import AlgorithmConfig
from ..protocols.llm import LLMInvoker, LLMRequest, RuntimeHooks
from ..telemetry.attempt import LLMAttempt

T = TypeVar("T")


class _AttemptGuard:
    """隔离单次模型调用与结果校验：取消检查与致命异常原样穿透，不计入普通失败重试。"""

    def __init__(self, hooks: RuntimeHooks) -> None:
        self.hooks = hooks
        self.calling = True
        self.error: Exception | None = None

    def __enter__(self) -> _AttemptGuard:
        if self.hooks.check_cancelled:
            self.hooks.check_cancelled()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool:
        if error is None or not isinstance(error, Exception) or isinstance(error, self.hooks.fatal_exceptions):
            return False
        if not self.calling and not isinstance(error, (ValueError, PromptValidationError, RecursionError)):
            return False
        self.error = error
        return True


def invoke_validated(
    llm: LLMInvoker,
    request: LLMRequest,
    config: AlgorithmConfig,
    validator: Callable[[object], T],
    hooks: RuntimeHooks | None = None,
) -> T:
    """执行带 JSON 兜底解析与协议校验的模型请求，网络异常与格式错误共享重试预算。"""
    if not callable(llm):
        raise InvalidInputError("需要提供可调用的单次同步模型回调 llm")
    active_hooks = hooks or RuntimeHooks()
    prompt_bytes = utf8_bytes(request.system_prompt) + utf8_bytes(request.user_prompt)

    for number in range(1, config.max_retries + 2):
        started = time.perf_counter()
        with track_output_fallbacks() as trace, _AttemptGuard(active_hooks) as attempt:
            raw = llm(request)
            attempt.calling = False
            if type(raw) is not str:
                raise PromptValidationError("模型回调须返回字符串文本")
            decoded = parse_json_with_fallbacks(raw)
            result = validator(unwrap_singleton_object(decoded, request.prompt_name.value))

        if active_hooks.on_llm_attempt:
            active_hooks.on_llm_attempt(
                LLMAttempt(
                    prompt_name=request.prompt_name,
                    attempt=number,
                    status=AttemptStatus.FAILED if attempt.error else AttemptStatus.SUCCEEDED,
                    duration_seconds=time.perf_counter() - started,
                    prompt_bytes=prompt_bytes,
                    raw_valid=attempt.error is None and trace.raw_valid,
                    fallbacks_applied=tuple(trace.applied),
                )
            )
        if active_hooks.check_cancelled:
            active_hooks.check_cancelled()
        if attempt.error is None:
            return result
        if number > config.max_retries:
            raise UpstreamCallError(request.prompt_name.value, attempt.error) from attempt.error
        if config.retry_backoff_seconds > 0:
            time.sleep(config.retry_backoff_seconds * number)

    raise InvalidInputError("重试预算配置无效")
