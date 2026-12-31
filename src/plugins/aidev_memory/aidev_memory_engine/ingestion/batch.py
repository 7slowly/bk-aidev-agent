"""会话切批和候选写入计划。冻结后重试必须复用同一批次和幂等键。"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, fields, replace
from typing import Any

from aidev_memory_engine.domain.delivery import WriteTicket
from aidev_memory_engine.domain.exceptions import ConflictError
from aidev_memory_engine.domain.models import SessionContextMeta, WriteMemoryCommand

_COMMAND_FIELDS = frozenset(item.name for item in fields(WriteMemoryCommand))


def _decode_command(raw: dict[str, Any]) -> WriteMemoryCommand:
    data = {k: v for k, v in raw.items() if k in _COMMAND_FIELDS}
    return WriteMemoryCommand(
        **{
            **data,
            "evidence_refs": tuple(data.get("evidence_refs") or ()),
        }
    )


def read_commands(plan: list[dict[str, Any]] | None) -> tuple[WriteMemoryCommand, ...] | None:
    if plan is None:
        return None
    return tuple(_decode_command(item.get("command", item)) for item in plan)


def expected_tickets(plan: list[dict[str, Any]], context: SessionContextMeta) -> dict[str, str]:
    expected: dict[str, str] = {}
    worker = None
    for item in plan:
        frozen = item.get("ticket") if isinstance(item, dict) else None
        if isinstance(frozen, dict) and frozen.get("key") and frozen.get("fingerprint"):
            expected[str(frozen["key"])] = str(frozen["fingerprint"])
            continue
        if worker is None:
            worker = context.to_worker_scope()
        ticket = WriteTicket.for_command(worker, _decode_command(item.get("command", item)))
        if ticket is None:
            raise ConflictError("持久命令缺少幂等键")
        expected[ticket.key] = ticket.fingerprint
    return expected


def batch_size(
    rows: Iterable[tuple[dict[str, Any], dict[str, Any], int]],
    *,
    max_turns: int,
    max_chars: int,
) -> int:
    """按上下文和完整轮次切分，不能把同一个问答分到两次抽取。"""
    size = chars = 0
    first = None
    for context, payload, length in rows:
        if size and context != first:
            break
        if size and payload.get("role") in {"round", "user"} and (size >= max_turns or chars + length > max_chars):
            break
        first = context
        size += 1
        chars += length
    if not size:
        raise ConflictError("会话计数与收件记录不一致")
    return size


def freeze_plan(
    batch_id: str,
    context: SessionContextMeta,
    commands: list[WriteMemoryCommand],
) -> list[dict[str, Any]]:
    worker = context.to_worker_scope()
    frozen_plan = []
    for i, command in enumerate(commands):
        planned = replace(command, is_auto_extract=True, idempotency_key=f"{batch_id}:{i}")
        ticket = WriteTicket.for_command(worker, planned)
        if ticket is None:
            raise ConflictError("持久命令缺少幂等键")
        frozen_plan.append({"command": asdict(planned), "ticket": asdict(ticket)})
    return frozen_plan
