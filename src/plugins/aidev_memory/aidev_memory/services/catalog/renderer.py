"""常驻摘要目录 6 级 UTF-8 字节渐进降级渲染（含 [N] 记忆条数标注）与 ToolHandleMap 短句柄双向映射。"""

from __future__ import annotations

import heapq
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import Literal

from ...exceptions import InvalidInputError
from ...packages.byte_budget import result_budget, utf8_bytes
from ...protocols._validation import check_nonblank_str
from ...protocols.catalog import CatalogSnapshot
from ...protocols.config import AlgorithmConfig

_HANDLE_KIND_LABELS = {
    "d": "domain",
    "t": "topic",
    "m": "memory",
}
_SENTENCE_END_RE = re.compile(r"""(?:[。！？!?]+|\.+(?=[\s"'”’]|$))["'”’」』]*""")


class ToolHandleMap:
    """在单次会话或工具交互周期内将权威目录/记忆 ID 双向映射为带层级前缀的紧凑短句柄（d1/t1/m1）。"""

    def __init__(self) -> None:
        self._real_to_short: dict[tuple[str, str], str] = {}
        self._short_to_real: dict[str, tuple[str, str]] = {}
        self._counts: dict[str, int] = {"d": 0, "t": 0, "m": 0}

    def alias(self, prefix: Literal["d", "t", "m"], real_id: str) -> str:
        """为指定层级的权威 ID 分配或复用稳定短句柄。"""
        if prefix not in _HANDLE_KIND_LABELS:
            raise InvalidInputError(f"不支持的短句柄前缀：{prefix!r}")
        clean_id = check_nonblank_str(real_id, "real_id")
        key = (prefix, clean_id)
        existing = self._real_to_short.get(key)
        if existing is not None:
            return existing
        self._counts[prefix] += 1
        handle = f"{prefix}{self._counts[prefix]}"
        self._real_to_short[key] = handle
        self._short_to_real[handle] = key
        return handle

    def resolve(self, value: str, expected_prefix: Literal["d", "t", "m"]) -> str:
        """将短句柄还原为权威 ID；若传入了其他层级的短句柄则立即抛出明确纠错异常。"""
        if expected_prefix not in _HANDLE_KIND_LABELS:
            raise InvalidInputError(f"不支持的短句柄前缀：{expected_prefix!r}")
        clean_val = check_nonblank_str(value, "handle")
        mapped = self._short_to_real.get(clean_val)
        if mapped is not None:
            actual_prefix, real_id = mapped
            if actual_prefix != expected_prefix:
                raise InvalidInputError(
                    f"期望 {_HANDLE_KIND_LABELS[expected_prefix]} 短句柄 ({expected_prefix}*)，"
                    f"实际收到 {_HANDLE_KIND_LABELS[actual_prefix]} 短句柄 {clean_val!r}"
                )
            return real_id
        if len(clean_val) >= 2 and clean_val[0] in _HANDLE_KIND_LABELS and clean_val[1:].isdigit():
            actual_prefix = clean_val[0]
            if actual_prefix != expected_prefix:
                raise InvalidInputError(
                    f"期望 {_HANDLE_KIND_LABELS[expected_prefix]} 短句柄 ({expected_prefix}*)，"
                    f"实际收到 {_HANDLE_KIND_LABELS[actual_prefix]} 短句柄 {clean_val!r}"
                )
        return clean_val

    def resolve_many(self, values: Sequence[str], expected_prefix: Literal["d", "t", "m"]) -> list[str]:
        """批量还原同层级短句柄列表。"""
        if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
            raise InvalidInputError("values 必须为字符串序列")
        return [self.resolve(item, expected_prefix) for item in values]


def _add_summaries(headings: list[str], summaries: Mapping[int, str]) -> list[str]:
    lines = headings.copy()
    for index, summary in summaries.items():
        if summary:
            lines[index] += " " + summary
    return lines


def _summary_options(text: str, limit: int, sentence_suffix: str) -> Iterator[tuple[int, int, str]]:
    if not text:
        return
    full_size = 1 + utf8_bytes(text)
    sentence_ends = (match.end() for match in _SENTENCE_END_RE.finditer(text))
    next_end = next(sentence_ends, None)
    first_sentence_size = full_size
    if next_end is not None:
        first_sentence_size = 1 + utf8_bytes(text[:next_end]) + len(sentence_suffix)
    has_sentence = False
    size = 1
    for end, char in enumerate(text, 1):
        size += utf8_bytes(char)
        if size >= full_size or size > limit:
            break
        if end == next_end:
            has_sentence = True
            next_end = next(sentence_ends, None)
            suffix = sentence_suffix
        elif not has_sentence and not char.isspace() and size + 3 < first_sentence_size:
            suffix = "..."
        else:
            continue
        option_size = size + len(suffix)
        if option_size < full_size and option_size <= limit:
            yield option_size, end, suffix
    if full_size <= limit:
        yield full_size, len(text), ""


def _render_with_hint(
    headings: list[str],
    summaries: Mapping[int, str],
    hint: str,
    budget: int,
    sentence_suffix: str,
) -> str | None:
    base = "\n".join([*headings, hint])
    remaining = budget - utf8_bytes(base)
    if remaining < 0:
        return None
    if not remaining:
        return base
    if sum(1 + utf8_bytes(text) for text in summaries.values() if text) <= remaining:
        return "\n".join([*_add_summaries(headings, summaries), hint])

    choices: list[tuple[bool, int, int, int, str, Iterator[tuple[int, int, str]]]] = []
    for index, text in summaries.items():
        options = _summary_options(text, remaining, sentence_suffix)
        first = next(options, None)
        if first:
            size, end, suffix = first
            choices.append((False, size, index, end, suffix, options))
    heapq.heapify(choices)
    sizes: dict[int, int] = {}
    prefixes: dict[int, tuple[int, str]] = {}
    while choices and remaining:
        _, size, index, end, suffix, options = heapq.heappop(choices)
        growth = size - sizes.get(index, 0)
        if growth > remaining:
            continue
        remaining -= growth
        sizes[index] = size
        prefixes[index] = (end, suffix)
        following = next(options, None)
        if following:
            next_size, next_end, next_suffix = following
            heapq.heappush(choices, (True, next_size, index, next_end, next_suffix, options))

    fitted = {index: summaries[index][:end] + suffix for index, (end, suffix) in prefixes.items()}
    return "\n".join([*_add_summaries(headings, fitted), hint])


def render_catalog_summary(
    snapshot: CatalogSnapshot | None,
    config: AlgorithmConfig,
    *,
    ranked_domain_ids: Sequence[str] | None = None,
    max_bytes: int | None = None,
    handle_map: ToolHandleMap | None = None,
) -> str:
    """渲染注入给 Agent 的 L0 常驻目录摘要文本，标题行包含 `[N]` 记忆条数并按 UTF-8 字节预算 6 级渐进降级。"""
    if snapshot is not None and not isinstance(snapshot, CatalogSnapshot):
        raise InvalidInputError("snapshot 必须为 CatalogSnapshot 或 None")
    if handle_map is not None and not isinstance(handle_map, ToolHandleMap):
        raise InvalidInputError("handle_map 必须为 ToolHandleMap 或 None")

    budget = result_budget(max_bytes, config.catalog_max_bytes)
    if budget == 0 or snapshot is None or not snapshot.domains:
        return ""

    domains = sorted(snapshot.domains, key=lambda d: d.domain_id)
    if ranked_domain_ids is not None:
        if isinstance(ranked_domain_ids, (str, bytes)) or not isinstance(ranked_domain_ids, Iterable):
            raise InvalidInputError("ranked_domain_ids 必须为字符串序列或 None")
        ranked_list = list(ranked_domain_ids)
        order = {did: idx for idx, did in enumerate(ranked_list)}
        domains.sort(key=lambda d: (order.get(d.domain_id, len(ranked_list)), d.domain_id))

    topics_by_id = {t.topic_id: t for t in snapshot.topics}
    hint = config.text("可调用 catalog_browse 展开目录。", "Call catalog_browse to expand the catalog.")

    headings: list[str] = []
    domain_summaries: dict[int, str] = {}
    topic_summaries: dict[int, str] = {}

    for dom in domains:
        domain_summaries[len(headings)] = dom.summary
        display_did = handle_map.alias("d", dom.domain_id) if handle_map is not None else dom.domain_id
        dom_name = config.profile_domain_name if dom.is_profile else dom.name
        domain_mem_count = sum(len(topics_by_id[tid].memory_ids) for tid in dom.topic_ids if tid in topics_by_id)
        headings.append(f"{dom_name} ({display_did}) [{domain_mem_count}]")
        for tid in sorted(dom.topic_ids):
            topic = topics_by_id[tid]
            topic_summaries[len(headings)] = topic.summary
            display_tid = handle_map.alias("t", tid) if handle_map is not None else tid
            headings.append(f"  {topic.name} ({display_tid}) [{len(topic.memory_ids)}]")

    domain_descriptions = _add_summaries(headings, domain_summaries)
    complete = "\n".join(_add_summaries(domain_descriptions, topic_summaries))
    if utf8_bytes(complete) <= budget:
        return complete

    for labels, flexible, sentence_suffix in (
        (domain_descriptions, topic_summaries, ""),
        (headings, domain_summaries, "..."),
    ):
        result = _render_with_hint(labels, flexible, hint, budget, sentence_suffix)
        if result is not None:
            return result

    domain_headings = [headings[index] for index in domain_summaries]
    result = _render_with_hint(
        domain_headings,
        dict(enumerate(domain_summaries.values())),
        hint,
        budget,
        "...",
    )
    if result is not None:
        return result
    domains_only = "\n".join(domain_headings)
    if utf8_bytes(domains_only) <= budget:
        return domains_only
    return hint if utf8_bytes(hint) <= budget else ""
