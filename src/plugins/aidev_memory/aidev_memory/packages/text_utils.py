"""空白归一化与事实原文明细（fact.details）分块拼接及截断工具（脱敏由宿主后台统一负责）。"""

from __future__ import annotations

from collections.abc import Sequence

from ..protocols.config import AlgorithmConfig

DETAIL_SEPARATOR = "\n---\n"


def truncate_details(text: str, limit: int, language: str = "zh") -> str:
    """超出明细上限时保留前缀并追加对应语言的截断标记。"""
    if len(text) <= limit:
        return text
    marker = "...[truncated]" if language == "en" else "...[截断]"
    return text[: max(0, limit - len(marker))] + marker[:limit]


def normalize_whitespace(value: str) -> str:
    """折叠连续空白，供去重与重抄比对使用。"""
    return " ".join(value.split())


def join_details(parts: Sequence[str], config: AlgorithmConfig, *, deduplicate: bool) -> str | None:
    """按输入顺序使用统一块分隔符拼接非空明细，按需块级去重并施加总字符数护栏。"""
    seen: set[str] = set()
    kept: list[str] = []
    for part in parts:
        norm = normalize_whitespace(part)
        if norm and (not deduplicate or norm not in seen):
            seen.add(norm)
            kept.append(part)
    if not kept:
        return None
    return truncate_details(
        DETAIL_SEPARATOR.join(kept),
        config.fact_details_max_chars,
        config.prompt_language.value,
    )
