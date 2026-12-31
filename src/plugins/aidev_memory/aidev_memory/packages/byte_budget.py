"""按 UTF-8 字节计量文本与结构化回包预算（纯标准库，多字节字符边界安全）。"""

from __future__ import annotations

import heapq
import json
from typing import Any

from ..exceptions import InvalidInputError


def utf8_bytes(text: str) -> int:
    """计算字符串按 UTF-8 编码后的字节长度。"""
    return len(text.encode("utf-8"))


def json_bytes(value: Any) -> int:
    """计算任意可 JSON 序列化对象经紧凑编码后的 UTF-8 字节长度。"""
    return utf8_bytes(json.dumps(value, ensure_ascii=False))


def result_budget(requested: int | None, configured: int) -> int:
    """解析有效字节预算：调用方传入的 requested 不能大于配置上限 configured。"""
    if requested is not None and (type(requested) is not int or requested < 0):
        raise InvalidInputError("max_bytes 必须为非负整数")
    if requested == 0:
        return 0
    return min(requested or configured, configured)


def truncate_utf8(text: str, max_bytes: int, suffix: str = "") -> str:
    """按 UTF-8 字节上限在完整字符边界安全截断，并为 suffix 预留字节空间。"""
    if type(max_bytes) is not int or max_bytes < 0:
        raise InvalidInputError("max_bytes 必须为非负整数")
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    available = max_bytes - utf8_bytes(suffix)
    if available < 0:
        return suffix.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")
    return encoded[:available].decode("utf-8", errors="ignore") + suffix


def fit_text_fields(
    root: Any,
    fields: list[tuple[dict[str, Any], str, str, dict[str, Any]]],
    budget: int,
) -> None:
    """使用最小堆将剩余 UTF-8 字节预算公平分配给多条目的可变文本字段，并维护 truncated 标记。"""
    used = json_bytes(root)
    if used > budget:
        raise InvalidInputError("max_bytes 小于返回最小骨架所需字节数")
    remaining = budget - used
    heap: list[tuple[int, int]] = []
    cursors: list[int] = []
    for idx, (target, key, full_text, _) in enumerate(fields):
        current = str(target.get(key) or "")
        pos = len(current)
        cursors.append(pos)
        if pos < len(full_text):
            heapq.heappush(heap, (utf8_bytes(current), idx))

    while heap and remaining > 0:
        cur_bytes, idx = heapq.heappop(heap)
        target, key, full_text, marker_owner = fields[idx]
        pos = cursors[idx]
        if pos >= len(full_text):
            continue
        next_char = full_text[pos]
        prev_val = str(target.get(key) or "")
        next_val = prev_val + next_char
        cost = utf8_bytes(json.dumps(next_val, ensure_ascii=False)) - utf8_bytes(
            json.dumps(prev_val, ensure_ascii=False)
        )
        if cost <= remaining:
            target[key] = next_val
            remaining -= cost
            cursors[idx] = pos + 1
            if pos + 1 < len(full_text):
                heapq.heappush(heap, (cur_bytes + utf8_bytes(next_char), idx))
        else:
            marker_owner["truncated"] = True

    for idx, (target, key, full_text, marker_owner) in enumerate(fields):
        if str(target.get(key) or "") != full_text:
            marker_owner["truncated"] = True
