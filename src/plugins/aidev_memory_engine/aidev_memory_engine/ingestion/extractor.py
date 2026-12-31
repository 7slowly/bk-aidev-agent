# -*- coding: utf-8 -*-
"""算法适配器只把会话快照转换为候选写入命令，不负责分批、确认或持久化。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone

from aidev_memory.enums import SessionTrigger
from aidev_memory.protocols import AlgorithmConfig, LLMRequest
from aidev_memory.services.session import SessionMemoryService

from aidev_memory_engine.algorithm import raw_dict_to_session_messages
from aidev_memory_engine.domain.models import MemoryScope, SessionBatch, WriteMemoryCommand
from aidev_memory_engine.ingestion.redactor import GatewayRedactor
from aidev_memory_engine.ports import LLMInvokerFactoryPort


@dataclass(frozen=True, slots=True)
class SessionExtractor:
    """宿主先脱敏再委托 SessionMemoryService 压缩切批并抽取会话源记忆。"""

    llm_factory: LLMInvokerFactoryPort
    redactor: GatewayRedactor
    config: AlgorithmConfig
    memory_tool_names: tuple[str, ...] = ()

    def __call__(self, scope: MemoryScope, session_id: str, batch: SessionBatch) -> list[WriteMemoryCommand]:
        messages = raw_dict_to_session_messages(list(batch.turns), redact_text=self.redactor.redact_text)
        history = raw_dict_to_session_messages(list(batch.history), redact_text=self.redactor.redact_text)
        if not messages:
            return []

        invoker = self.llm_factory.make_invoker(
            tenant_id=scope.tenant_id,
            actor_id=scope.actor_id,
            caller_app_id=scope.caller_app_id,
        )
        guidance = scope.extraction_guidance

        def extract_memories(request: LLMRequest) -> str:
            if guidance:
                request = replace(request, system_prompt=f"{request.system_prompt}\n{guidance}")
            return invoker(request)

        extract_result = SessionMemoryService(self.config).extract(
            messages,
            llm=extract_memories,
            session_date=datetime.now(timezone.utc).date().isoformat(),
            history=history,
            trigger_reason=SessionTrigger.MANUAL,
            memory_tool_names=self.memory_tool_names,
            drop_leading_non_user=True,
        )

        refs = tuple(
            {"session_id": session_id, "message_id": mid} for mid in extract_result.consumed_message_ids if mid
        )
        return [
            WriteMemoryCommand(
                memory_type=cand.memory_type.value,
                summary=cand.content,
                details=cand.details or "",
                conditions=cand.conditions or "",
                is_auto_extract=True,
                evidence_refs=refs,
                metadata={"session_id": session_id, "source_message_ids": list(extract_result.consumed_message_ids)},
            )
            for cand in extract_result.candidates
        ]
