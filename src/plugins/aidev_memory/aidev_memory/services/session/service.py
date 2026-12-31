"""SessionMemoryService：会话清洗压缩与一站式会话记忆抽取服务。"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import date
from functools import partial

from .compressor import compress_session_messages
from .prompts import EXTRACT_SESSION_MEMORIES_PROMPTS
from ...enums import PromptName, SessionTrigger
from ...exceptions import InvalidInputError, InvalidOptionsError
from ...packages.prompting import TYPES, invoke_prompt, rows_to_source_drafts, validate_extracted_memories
from ...protocols.config import AlgorithmConfig
from ...protocols.llm import LLMInvoker, RuntimeHooks
from ...protocols.memory import MemoryDraft
from ...protocols.session import (
    CompressedSessionBatch,
    SessionCompressResult,
    SessionExtractResult,
    SessionMessage,
)


def _normalize_session_date(session_date: str | None) -> str | None:
    if session_date is None or session_date == "":
        return None
    if type(session_date) is not str:
        raise InvalidInputError("session_date 必须为 YYYY-MM-DD 字符串或 None")
    try:
        if date.fromisoformat(session_date).isoformat() != session_date:
            raise ValueError(session_date)
    except ValueError as exc:
        raise InvalidInputError("session_date 必须为 YYYY-MM-DD 格式") from exc
    return session_date


class SessionMemoryService:
    """会话记忆压缩与抽取无状态服务（脱敏由宿主后台统一负责）。"""

    def __init__(self, config: AlgorithmConfig | None = None) -> None:
        if config is not None and not isinstance(config, AlgorithmConfig):
            raise InvalidOptionsError("config 必须为 AlgorithmConfig 或 None")
        self._config = config or AlgorithmConfig()

    @property
    def config(self) -> AlgorithmConfig:
        return self._config

    def compress(
        self,
        messages: Sequence[SessionMessage],
        *,
        history: Sequence[SessionMessage] = (),
        trigger_reason: SessionTrigger | str = SessionTrigger.MANUAL,
        elapsed_idle_seconds: float | None = None,
        internal_message_ids: Iterable[str] = (),
        memory_tool_names: Iterable[str] = (),
        no_detail_message_ids: Iterable[str] = (),
        drop_leading_non_user: bool = True,
    ) -> SessionCompressResult:
        """纯计算会话清洗、工具回执首尾裁剪与完整轮次封批（不调用 LLM）。"""
        return compress_session_messages(
            messages,
            self._config,
            history=history,
            trigger_reason=trigger_reason,
            elapsed_idle_seconds=elapsed_idle_seconds,
            internal_message_ids=internal_message_ids,
            memory_tool_names=memory_tool_names,
            no_detail_message_ids=no_detail_message_ids,
            drop_leading_non_user=drop_leading_non_user,
        )

    def extract(
        self,
        messages: Sequence[SessionMessage],
        *,
        llm: LLMInvoker,
        session_date: str | None = None,
        history: Sequence[SessionMessage] = (),
        trigger_reason: SessionTrigger | str = SessionTrigger.MANUAL,
        elapsed_idle_seconds: float | None = None,
        internal_message_ids: Iterable[str] = (),
        memory_tool_names: Iterable[str] = (),
        no_detail_message_ids: Iterable[str] = (),
        drop_leading_non_user: bool = True,
        hooks: RuntimeHooks | None = None,
    ) -> SessionExtractResult:
        """一站式会话压缩与源记忆抽取（支持通过 hooks.map_ordered 按序并发抽取多批次）。"""
        if not callable(llm):
            raise InvalidInputError("需要提供可调用的单次同步模型回调 llm")
        if hooks is not None and not isinstance(hooks, RuntimeHooks):
            raise InvalidOptionsError("hooks 必须为 RuntimeHooks 或 None")
        effective_date = _normalize_session_date(session_date)

        compressed = self.compress(
            messages,
            history=history,
            trigger_reason=trigger_reason,
            elapsed_idle_seconds=elapsed_idle_seconds,
            internal_message_ids=internal_message_ids,
            memory_tool_names=memory_tool_names,
            no_detail_message_ids=no_detail_message_ids,
            drop_leading_non_user=drop_leading_non_user,
        )
        if not compressed.batches:
            return SessionExtractResult(
                candidates=(),
                consumed_message_ids=compressed.consumed_message_ids,
                remaining_messages=compressed.remaining_messages,
                batches=(),
            )

        def _extract_batch(batch: CompressedSessionBatch) -> tuple[MemoryDraft, ...]:
            payload = {
                "session_date": effective_date,
                "history": batch.history_text,
                "new_messages": batch.new_messages_text,
            }
            rows = invoke_prompt(
                llm,
                PromptName.EXTRACT_SESSION_MEMORIES,
                EXTRACT_SESSION_MEMORIES_PROMPTS,
                payload,
                self._config,
                content_types=TYPES,
                validator=partial(
                    validate_extracted_memories,
                    suppress_details=batch.suppress_details,
                    config=self._config,
                ),
                hooks=hooks,
            )
            return rows_to_source_drafts(rows, config=self._config)

        if (
            len(compressed.batches) > 1
            and hooks is not None
            and hooks.map_ordered is not None
            and self._config.max_concurrency > 1
        ):
            batch_results = hooks.map_ordered(_extract_batch, list(compressed.batches), self._config.max_concurrency)
        else:
            batch_results = [_extract_batch(batch) for batch in compressed.batches]

        candidates = tuple(draft for group in batch_results for draft in group)
        return SessionExtractResult(
            candidates=candidates,
            consumed_message_ids=compressed.consumed_message_ids,
            remaining_messages=compressed.remaining_messages,
            batches=compressed.batches,
        )
