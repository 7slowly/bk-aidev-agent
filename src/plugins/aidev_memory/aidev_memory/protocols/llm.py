"""外部回调协议与运行钩子契约（LLM、Embedding 与运行期观测/取消）。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol, TypeVar

from ._validation import check_enum
from ..enums import PromptName
from ..exceptions import InvalidInputError, InvalidOptionsError
from ..telemetry.attempt import LLMAttempt

T = TypeVar("T")
R = TypeVar("R")


@dataclass(frozen=True)
class LLMRequest:
    """SDK 构造好的单次同步模型调用请求（使用局部短句柄，不暴露真实 UUID）。"""

    prompt_name: PromptName
    system_prompt: str
    user_prompt: str

    def __post_init__(self) -> None:
        pname = check_enum(self.prompt_name, PromptName, "prompt_name", error_cls=InvalidInputError)
        assert pname is not None
        object.__setattr__(self, "prompt_name", pname)
        if type(self.system_prompt) is not str or type(self.user_prompt) is not str:
            raise InvalidInputError("system_prompt 与 user_prompt 必须为字符串")


LLMInvoker = Callable[[LLMRequest], str]
EmbedInvoker = Callable[[Sequence[str]], Sequence[Sequence[float]]]


class OrderedMap(Protocol):
    """由宿主提供的有序并发执行器，返回值顺序必须与 items 输入顺序严格一致。"""

    def __call__(self, func: Callable[[T], R], items: list[T], max_concurrency: int, /) -> list[R]: ...


@dataclass(frozen=True)
class RuntimeHooks:
    """可选运行钩子：取消检查与致命异常原样上抛，不参与重试或业务降级。"""

    check_cancelled: Callable[[], None] | None = None
    fatal_exceptions: tuple[type[BaseException], ...] = ()
    map_ordered: OrderedMap | None = None
    on_llm_attempt: Callable[[LLMAttempt], None] | None = None

    def __post_init__(self) -> None:
        if self.check_cancelled is not None and not callable(self.check_cancelled):
            raise InvalidOptionsError("check_cancelled 必须为可调用对象或 None")
        if self.map_ordered is not None and not callable(self.map_ordered):
            raise InvalidOptionsError("map_ordered 必须为可调用对象或 None")
        if self.on_llm_attempt is not None and not callable(self.on_llm_attempt):
            raise InvalidOptionsError("on_llm_attempt 必须为可调用对象或 None")
        if not isinstance(self.fatal_exceptions, tuple) or any(
            not isinstance(exc, type) or not issubclass(exc, BaseException) for exc in self.fatal_exceptions
        ):
            raise InvalidOptionsError("fatal_exceptions 必须为异常类组成的 tuple")
