"""目录主题与领域摘要预算填充、模型刷新与业务回退。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from functools import partial
from typing import Any, Literal

from .prompts import CATALOG_UPDATE_DOMAIN_PROMPTS, CATALOG_UPDATE_TOPIC_PROMPTS
from ...enums import PromptName
from ...exceptions import InvalidInputError, MemorySDKError, PromptValidationError
from ...packages.byte_budget import utf8_bytes
from ...packages.fallbacks import fallback_catalog_summary
from ...packages.prompting import format_user_input, invoke_prompt, require_object, require_soft_string
from ...protocols.config import AlgorithmConfig
from ...protocols.llm import LLMInvoker, RuntimeHooks
from ...protocols.memory import MemoryInput


def catalog_entry(record: MemoryInput, *, memory_id: str | None = None) -> dict[str, str]:
    """提取目录归属规划与节点摘要所需的最小记忆字段。"""
    if record.memory_type is None or not (record.content and record.content.strip()):
        raise InvalidInputError(f"目录记忆 {record.memory_id!r} 缺少 memory_type 或非空 content")
    entry: dict[str, str] = {
        "memory_id": memory_id or record.memory_id,
        "layer": record.layer.value if record.layer is not None else "source",
        "type": record.memory_type.value,
        "content": record.content,
    }
    if record.conditions:
        entry["conditions"] = record.conditions
    return entry


def payload_bytes(prompt_name: PromptName, data: Mapping[str, Any], language: str) -> int:
    """按实际渲染出的用户提示词计量 UTF-8 字节大小。"""
    return utf8_bytes(format_user_input(prompt_name, data, language))


def fit_summary_payload(
    prompt_name: PromptName,
    header: Mapping[str, Any],
    key: str,
    rows: Sequence[Mapping[str, Any]],
    cap: int,
    language: str,
) -> dict[str, Any] | None:
    """按顺序向摘要/拆分输入塞入代表条目，单条首项超预算时二分截取可容纳前缀。"""
    items: list[dict[str, Any]] = []
    payload: dict[str, Any] = {**header, key: items}
    for row in rows:
        items.append(dict(row))
        if payload_bytes(prompt_name, payload, language) <= cap:
            continue
        items.pop()
        if items:
            continue
        text_key = "content" if key in ("entries", "samples") else "summary"
        text = str(row.get(text_key) or "")
        stripped = text.lstrip()
        if not stripped:
            continue
        low, high = len(text) - len(stripped) + 1, len(text)
        sample = dict(row)
        items.append(sample)
        while low < high:
            mid = (low + high + 1) // 2
            sample[text_key] = text[:mid]
            if payload_bytes(prompt_name, payload, language) <= cap:
                low = mid
            else:
                high = mid - 1
        sample[text_key] = text[:low]
        if payload_bytes(prompt_name, payload, language) > cap:
            items.pop()
    return payload if items else None


def _validate_summary_output(
    value: object,
    *,
    has_previous: bool,
    config: AlgorithmConfig,
) -> dict[str, Any]:
    obj = require_object(value, ("update",), ("summary",))
    update = obj["update"]
    if type(update) is not bool:
        raise PromptValidationError("update 必须为布尔值")
    if not update:
        if not has_previous:
            raise PromptValidationError("首次生成摘要时 update 必须为 true")
        return {"update": False, "summary": None}
    summary = require_soft_string(obj.get("summary"), config.catalog_summary_max_chars, config)
    return {"update": True, "summary": summary}


def summarize_node(
    kind: Literal["topic", "domain"],
    name: str,
    rows: Sequence[Mapping[str, Any]],
    old_summary: str | None,
    llm: LLMInvoker,
    config: AlgorithmConfig,
    *,
    fixed: bool = False,
    hooks: RuntimeHooks | None = None,
) -> str:
    """为单个主题或领域节点生成或增量刷新摘要；重试耗尽时委托确定性业务兜底。"""
    key = "entries" if kind == "topic" else "topics"
    if kind == "topic":
        short_rows = [{**row, "memory_id": f"m{idx}"} for idx, row in enumerate(rows, start=1)]
        prompt_name = PromptName.CATALOG_UPDATE_TOPIC
        templates = CATALOG_UPDATE_TOPIC_PROMPTS
    else:
        short_rows = [{**row, "topic_id": f"t{idx}"} for idx, row in enumerate(rows, start=1)]
        prompt_name = PromptName.CATALOG_UPDATE_DOMAIN
        templates = CATALOG_UPDATE_DOMAIN_PROMPTS

    header = {"name": name, "previous_summary": old_summary}
    payload = fit_summary_payload(
        prompt_name,
        header,
        key,
        short_rows,
        config.catalog_prompt_max_bytes,
        config.prompt_language.value,
    )
    fatal_types = hooks.fatal_exceptions if hooks is not None else ()
    if payload is not None:
        try:
            out = invoke_prompt(
                llm,
                prompt_name,
                templates,
                payload,
                config,
                validator=partial(_validate_summary_output, has_previous=old_summary is not None, config=config),
                hooks=hooks,
                max_payload_bytes=config.catalog_prompt_max_bytes,
            )
            if not out["update"]:
                assert old_summary is not None
                return old_summary
            return str(out["summary"])
        except (MemorySDKError, ValueError) as exc:
            if fatal_types and isinstance(exc, fatal_types):
                raise
    return fallback_catalog_summary(old_summary, rows, name, config, fixed=fixed)
