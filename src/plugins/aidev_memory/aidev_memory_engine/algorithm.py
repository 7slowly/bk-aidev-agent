# -*- coding: utf-8 -*-
"""纯内存领域 <-> aidev_memory 0.0.1rc3 扁平数据契约映射（零 I/O，提供单一局部性转换点）。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import Any

from aidev_memory.enums import PromptLanguage, SessionRole
from aidev_memory.protocols import (
    AlgorithmConfig,
    CatalogDomain,
    CatalogTopic,
    MemoryDraft,
    MemoryInput,
    SessionMessage,
    SessionToolCall,
)
from aidev_memory.protocols import (
    CatalogSnapshot as SdkCatalogSnapshot,
)

from aidev_memory_engine.domain.enums import DeriveMode, MemoryLayer, MemoryType
from aidev_memory_engine.domain.models import MAX_DETAILS_CHARS, CatalogSnapshot, MemoryItem

SDK_ALGORITHM_VERSION = "aidev-memory-0.0.1rc3"


def build_algorithm_config(
    *,
    catalog_max_bytes: int = 8000,
    batch_turn_threshold: int = 10,
    extract_max_chars: int = 14000,
    batch_idle_seconds: int = 600,
    fact_details_max_chars: int = MAX_DETAILS_CHARS,
    max_retries: int = 2,
    prompt_language: str = "zh",
) -> AlgorithmConfig:
    """按宿主运行时配置构造 aidev_memory 0.0.1rc3 AlgorithmConfig。"""
    lang = PromptLanguage.EN if prompt_language == "en" else PromptLanguage.ZH
    return AlgorithmConfig(
        prompt_language=lang,
        max_retries=max(0, int(max_retries)),
        fact_details_max_chars=max(1, int(fact_details_max_chars)),
        catalog_max_bytes=max(512, int(catalog_max_bytes)),
        batch_turn_threshold=max(1, int(batch_turn_threshold)),
        extract_max_chars=max(500, int(extract_max_chars)),
        batch_idle_seconds=max(1, int(batch_idle_seconds)),
    )


def _ensure_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def to_sdk_memory_input(
    record: MemoryItem,
    *,
    from_refs: Sequence[str] | None = None,
    derive_mode_override: str | None = None,
) -> MemoryInput:
    """将领域 MemoryItem 投影为 aidev_memory.protocols.MemoryInput（扁平无嵌套）。"""
    conditions = (
        record.conditions.strip() if record.memory_type == MemoryType.EXPERIENCE and record.conditions.strip() else None
    )
    details = record.details.strip() if record.memory_type == MemoryType.FACT and record.details.strip() else None
    raw_mode = derive_mode_override if derive_mode_override is not None else record.derive_mode
    derive_mode: Any = (
        raw_mode
        if record.layer == MemoryLayer.DERIVED
        and raw_mode in (DeriveMode.IN_DOMAIN.value, DeriveMode.CROSS_DOMAIN.value)
        else None
    )
    if derive_mode == DeriveMode.CROSS_DOMAIN.value and record.memory_type != MemoryType.EXPERIENCE:
        derive_mode = DeriveMode.IN_DOMAIN.value
    return MemoryInput(
        memory_id=str(record.memory_id),
        layer=str(record.layer),  # type: ignore[arg-type]
        memory_type=str(record.memory_type),  # type: ignore[arg-type]
        content=record.summary.strip(),
        details=details,
        conditions=conditions,
        derive_mode=str(derive_mode) if derive_mode is not None else None,
        from_refs=tuple(str(ref) for ref in (from_refs or ())),
        created_at=_ensure_utc(record.created_at),
        citation_count=max(0, int(record.citation_count)),
        last_cited_at=_ensure_utc(record.last_cited_at),
    )


# 兼容旧调用名称别名
to_sdk_memory_item = to_sdk_memory_input


def to_sdk_memory_draft(
    *,
    layer: str,
    memory_type: str,
    content: str,
    details: str = "",
    conditions: str = "",
    derive_mode: str = "",
    from_refs: Sequence[str] | None = None,
) -> MemoryDraft:
    """构造 aidev_memory.protocols.MemoryDraft（扁平草稿契约，无平台归属字段）。"""
    eff_derive_mode: Any = (
        derive_mode
        if layer == MemoryLayer.DERIVED and derive_mode in (DeriveMode.IN_DOMAIN.value, DeriveMode.CROSS_DOMAIN.value)
        else None
    )
    if eff_derive_mode == DeriveMode.CROSS_DOMAIN.value and memory_type != MemoryType.EXPERIENCE:
        eff_derive_mode = DeriveMode.IN_DOMAIN.value
    return MemoryDraft(
        layer=str(layer),  # type: ignore[arg-type]
        memory_type=str(memory_type),  # type: ignore[arg-type]
        content=content.strip(),
        details=details.strip() if (memory_type == MemoryType.FACT and details.strip()) else None,
        conditions=conditions.strip() if (memory_type == MemoryType.EXPERIENCE and conditions.strip()) else None,
        derive_mode=str(eff_derive_mode) if eff_derive_mode is not None else None,
        from_refs=tuple(str(ref) for ref in (from_refs or ())),
    )


def to_sdk_catalog_snapshot(snapshot: CatalogSnapshot | None) -> SdkCatalogSnapshot | None:
    """将领域目录快照还原为 aidev_memory.protocols.CatalogSnapshot（结构不合法时返回 None 触发重算）。"""
    if snapshot is None or not snapshot.snapshot_id:
        return None
    tree = snapshot.tree or {}
    raw_domains = tree.get("domains") or []
    raw_topics = tree.get("topics") or []
    raw_unassigned = tree.get("unassigned_ids") or []
    if not raw_domains and not raw_topics and not raw_unassigned:
        return None

    domains: list[CatalogDomain] = []
    topics: list[CatalogTopic] = []
    try:
        for dom in raw_domains:
            did = str(dom.get("domain_id", "")).strip()
            name = str(dom.get("name") or dom.get("domain") or "").strip()
            if not did or not name:
                continue
            tids = tuple(str(tid).strip() for tid in (dom.get("topic_ids") or []) if str(tid).strip())
            domains.append(
                CatalogDomain(
                    domain_id=did,
                    name=name,
                    summary=str(dom.get("summary") or name).strip(),
                    topic_ids=tids,
                    is_profile=bool(dom.get("is_profile", False)),
                )
            )
        for top in raw_topics:
            tid = str(top.get("topic_id", "")).strip()
            did = str(top.get("domain_id", "")).strip()
            name = str(top.get("name") or top.get("topic") or "").strip()
            if not tid or not did or not name:
                continue
            mids = tuple(str(mid).strip() for mid in (top.get("memory_ids") or []) if str(mid).strip())
            topics.append(
                CatalogTopic(
                    topic_id=tid,
                    domain_id=did,
                    name=name,
                    summary=str(top.get("summary") or name).strip(),
                    memory_ids=mids,
                    is_profile=bool(top.get("is_profile", False)),
                )
            )
        unassigned = tuple(str(mid).strip() for mid in raw_unassigned if str(mid).strip())
        return SdkCatalogSnapshot(
            snapshot_id=snapshot.snapshot_id,
            domains=tuple(domains),
            topics=tuple(topics),
            unassigned_ids=unassigned,
            created_at=_ensure_utc(snapshot.rebuilt_at) or datetime.now(timezone.utc),
        )
    except Exception:  # noqa: BLE001 - 旧轻量快照与 SDK 强校验不兼容时视作无基线重新归类
        return None


def sdk_snapshot_to_tree_dict(snapshot: SdkCatalogSnapshot) -> dict[str, Any]:
    """将 aidev_memory.protocols.CatalogSnapshot 转为持久化 JSON 树（同时兼容 domains[].topics 嵌套视图）。"""
    topics_by_domain: dict[str, list[dict[str, Any]]] = {}
    topics_list: list[dict[str, Any]] = []
    for top in snapshot.topics:
        node = {
            "topic_id": top.topic_id,
            "domain_id": top.domain_id,
            "name": top.name,
            "topic": top.name,
            "summary": top.summary,
            "memory_ids": list(top.memory_ids),
            "is_profile": top.is_profile,
        }
        topics_list.append(node)
        topics_by_domain.setdefault(top.domain_id, []).append(node)

    domains_list: list[dict[str, Any]] = []
    for dom in snapshot.domains:
        domains_list.append(
            {
                "domain_id": dom.domain_id,
                "name": dom.name,
                "domain": dom.name,
                "summary": dom.summary,
                "topic_ids": list(dom.topic_ids),
                "is_profile": dom.is_profile,
                "topics": topics_by_domain.get(dom.domain_id, []),
            }
        )
    return {
        "domains": domains_list,
        "topics": topics_list,
        "unassigned_ids": list(snapshot.unassigned_ids),
    }


def _redact_value(value: Any, redact_text: Callable[[str], str] | None) -> Any:
    if redact_text is None:
        return value
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {str(k): _redact_value(v, redact_text) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_value(item, redact_text) for item in value]
    return value


def raw_dict_to_session_messages(
    raw_turns: list[dict[str, Any]],
    *,
    redact_text: Callable[[str], str] | None = None,
) -> list[SessionMessage]:
    """将缓冲字典列表脱敏并转为 aidev_memory 0.0.1rc3 SessionMessage 序列（支持内联工具结果）。"""
    messages: list[SessionMessage] = []
    for idx, item in enumerate(raw_turns, start=1):
        role = str(item.get("role", "user")).strip().lower()
        if role not in (SessionRole.USER.value, SessionRole.ASSISTANT.value, SessionRole.TOOL.value):
            continue
        msg_id = str(item.get("message_id") or "").strip() or f"msg_{idx}"
        raw_content = str(item.get("content") or "")
        content = redact_text(raw_content) if redact_text is not None else raw_content
        raw_tcs = item.get("tool_calls") or []
        sdk_tcs: list[SessionToolCall] = []
        for tc_idx, tc in enumerate(raw_tcs, start=1):
            tname = str(tc.get("tool_name") or tc.get("name") or "").strip()
            if not tname:
                continue
            tc_id = str(tc.get("tool_call_id") or tc.get("id") or f"{msg_id}_tc_{tc_idx}").strip()
            args_raw = tc.get("arguments")
            if isinstance(args_raw, dict):
                args_payload: Any = _redact_value(args_raw, redact_text)
            else:
                args_text = str(tc.get("arguments_text") or "").strip()
                args_payload = redact_text(args_text) if (redact_text is not None and args_text) else args_text
            raw_res = str(tc.get("result_text") or "")
            res_text = redact_text(raw_res) if (redact_text is not None and raw_res) else raw_res
            sdk_tcs.append(
                SessionToolCall(
                    tool_name=tname,
                    tool_call_id=tc_id,
                    arguments=args_payload or None,
                    result_text=res_text or None,
                )
            )

        if role == SessionRole.TOOL.value:
            messages.append(
                SessionMessage(
                    message_id=msg_id,
                    role=SessionRole.TOOL,
                    content=content,
                    tool_call_id=str(item.get("tool_call_id") or "").strip() or None,
                    tool_name=str(item.get("tool_name") or "").strip() or None,
                )
            )
        elif role == SessionRole.ASSISTANT.value:
            messages.append(
                SessionMessage(
                    message_id=msg_id,
                    role=SessionRole.ASSISTANT,
                    content=content,
                    tool_calls=tuple(sdk_tcs),
                )
            )
        else:
            messages.append(SessionMessage(message_id=msg_id, role=SessionRole.USER, content=content))
            if sdk_tcs:
                messages.append(
                    SessionMessage(
                        message_id=f"{msg_id}_assist_tc",
                        role=SessionRole.ASSISTANT,
                        content="",
                        tool_calls=tuple(sdk_tcs),
                    )
                )
    return messages
