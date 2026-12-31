"""统一管理记忆链路 13 项 LLM 输出解析、结构与字段兜底策略及单次调用上下文追踪。"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..protocols.config import AlgorithmConfig

OUTPUT_FALLBACK_STRATEGIES: dict[str, str] = {
    "strip_markdown_fence": "剥离外层或代码块围栏（```json ... ```）提取 JSON",
    "extract_trailing_json": "剥离前置非 JSON 说明文本，提取直达末尾的完整 JSON",
    "append_missing_closing_brace": "单行或顶层 JSON 对象末尾漏写单个闭合右花括号 } 时自动补全",
    "unwrap_singleton_list": "将顶层单元素对象数组 [{...}] 解包为单个 JSON 对象 {...}",
    "wrap_list_container": "单列表容器步骤返回裸 JSON 数组 [...] 时自动补齐顶层容器根键",
    "wrap_singleton_memory": 'source_memory_merge 返回单条裸记忆对象 {...} 时自动包装为 {"memories": [{...}]}',
    "fill_review_rewrite_type": "dream_review_rewrite 省略已知固定 type 字段时自动回填原派生记忆类型",
    "ignore_resolve_extra_keys": "memory_resolve 忽略模型多余回显的 Content/thought 等解释或回显字段",
    "normalize_non_source_update_mode": "memory_resolve 在非 source UPDATE 场景下误填 append/modify 时自动归一化为 null",
    "ignore_empty_catalog_group": "目录归属规划中静默忽略 memory_ids 为空数组的冗余分组",
    "dedup_single_catalog_assignment": "目录规划单条重放仍遇重复归类时采用首个合法分组兜底落位",
    "soft_truncate_chars": "字段超出软字符上限时按句末/换行/空格边界软截断",
    "drop_invalid_items": "列表型输出中剔除不合规单条并保留同批其余合法子项",
}

SINGLE_LIST_CONTAINER_ROOTS: dict[str, str] = {
    "extract_session_memories": "memories",
    "extract_write_memories": "memories",
    "source_memory_merge": "memories",
    "dream_derive": "memories",
    "catalog_update_plan": "assignments",
}

_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*\n?(.*?)\n?```", re.DOTALL | re.IGNORECASE)
_OPEN_FENCE_RE = re.compile(r"```(?:json)?[ \t]*\r?\n", re.IGNORECASE)


@dataclass
class OutputFallbackTrace:
    """记录单次 LLM 调用尝试在解析与校验期间命中的兜底策略序列（按首次触发顺序去重）。"""

    applied: list[str] = field(default_factory=list)

    def record(self, strategy: str) -> None:
        if strategy not in self.applied:
            self.applied.append(strategy)

    @property
    def raw_valid(self) -> bool:
        """未经任何兜底修复即通过校验时为 True。"""
        return not self.applied


_ACTIVE_TRACE: ContextVar[OutputFallbackTrace | None] = ContextVar(
    "aidev_memory_output_fallback_trace",
    default=None,
)


@contextmanager
def track_output_fallbacks() -> Iterator[OutputFallbackTrace]:
    """在单次 LLM 调用尝试周期内开启线程/协程隔离的兜底命中追踪。"""
    trace = OutputFallbackTrace()
    token = _ACTIVE_TRACE.set(trace)
    try:
        yield trace
    finally:
        _ACTIVE_TRACE.reset(token)


def record_output_fallback(strategy: str) -> None:
    """在当前活跃的 LLM 调用追踪上下文中登记一次兜底策略命中；无上下文时安全忽略。"""
    trace = _ACTIVE_TRACE.get()
    if trace is not None:
        trace.record(strategy)


def unique_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """在 JSON 对象转为字典前检查重复键，防止后值静默覆盖已解析字段。"""
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"重复的 JSON 字段 {key!r}")
        obj[key] = value
    return obj


def reject_json_constant(value: str) -> Any:
    """拒绝响应中的 NaN 和无穷大字面量。"""
    raise ValueError(f"非法 JSON 数字 {value}")


def _loads_strict(candidate: str) -> Any:
    return json.loads(
        candidate,
        object_pairs_hook=unique_json_keys,
        parse_constant=reject_json_constant,
    )


def _loads_or_repair_closing_brace(candidate: str) -> tuple[Any, bool]:
    try:
        return _loads_strict(candidate), False
    except json.JSONDecodeError:
        if candidate.startswith("{"):
            return _loads_strict(candidate + "}"), True
        raise


def parse_json_with_fallbacks(raw: str) -> Any:
    """优先严格解析原始 JSON；失败时依次尝试漏写末尾 `}` 补全、代码块围栏剥离与末尾 JSON 提取兜底。"""
    text = raw.strip()
    try:
        return _loads_strict(text)
    except json.JSONDecodeError as first_err:
        if text.startswith("{"):
            try:
                parsed = _loads_strict(text + "}")
                record_output_fallback("append_missing_closing_brace")
                return parsed
            except json.JSONDecodeError:
                pass
        last_close = text.rfind("```")
        if last_close > 0:
            for match in _OPEN_FENCE_RE.finditer(text, 0, last_close):
                candidate = text[match.end() : last_close].strip()
                if not candidate:
                    continue
                try:
                    parsed, repaired = _loads_or_repair_closing_brace(candidate)
                    record_output_fallback("strip_markdown_fence")
                    if repaired:
                        record_output_fallback("append_missing_closing_brace")
                    return parsed
                except json.JSONDecodeError:
                    continue
        fenced = _FENCED_JSON_RE.findall(text)
        for block in reversed(fenced):
            candidate = block.strip()
            if not candidate:
                continue
            try:
                parsed, repaired = _loads_or_repair_closing_brace(candidate)
                record_output_fallback("strip_markdown_fence")
                if repaired:
                    record_output_fallback("append_missing_closing_brace")
                return parsed
            except json.JSONDecodeError:
                continue
        decoder = json.JSONDecoder(
            object_pairs_hook=unique_json_keys,
            parse_constant=reject_json_constant,
        )
        for index, char in enumerate(text):
            if char not in ("{", "["):
                continue
            try:
                value, end = decoder.raw_decode(text, index)
            except json.JSONDecodeError:
                continue
            if end == len(text):
                record_output_fallback("extract_trailing_json")
                return value
        for index, char in enumerate(text):
            if char != "{":
                continue
            try:
                parsed = _loads_strict(text[index:] + "}")
                record_output_fallback("extract_trailing_json")
                record_output_fallback("append_missing_closing_brace")
                return parsed
            except json.JSONDecodeError:
                continue
        raise first_err


def unwrap_singleton_object(decoded: Any, prompt_name: str | None = None) -> Any:
    """单列表容器步骤返回裸数组或单条裸对象时补齐根键；其余步骤返回单元素对象数组时解包。"""
    if (
        prompt_name == "source_memory_merge"
        and type(decoded) is dict
        and "memories" not in decoded
        and "content" in decoded
        and "from_refs" in decoded
    ):
        record_output_fallback("wrap_singleton_memory")
        return {"memories": [decoded]}
    if type(decoded) is not list:
        return decoded
    root_key = SINGLE_LIST_CONTAINER_ROOTS.get(prompt_name or "")
    if root_key is not None:
        if len(decoded) == 1 and type(decoded[0]) is dict and set(decoded[0].keys()) == {root_key}:
            record_output_fallback("unwrap_singleton_list")
            return decoded[0]
        record_output_fallback("wrap_list_container")
        return {root_key: decoded}
    if len(decoded) == 1 and type(decoded[0]) is dict:
        record_output_fallback("unwrap_singleton_list")
        return decoded[0]
    return decoded


def soft_truncate_text(
    text: str,
    limit: int,
    language: str = "zh",
    *,
    short: bool = False,
) -> str:
    """超出软截断上限时优先按句末/换行/空格边界截断并附省略标记。"""
    if len(text) <= limit:
        return text
    suffix = "..." if short else ("...[truncated]" if language == "en" else "...[截断]")
    budget = limit - len(suffix)
    if budget <= 0:
        return text[:limit]
    head = text[:budget]
    floor = int(budget * 0.8)
    cut = head
    for sep, keep_sep in (
        ("\n", False),
        ("。", True),
        ("！", True),
        ("？", True),
        (". ", True),
        ("! ", True),
        ("? ", True),
        (" ", False),
    ):
        pos = head.rfind(sep)
        if pos >= floor:
            end = pos + (len(sep.rstrip()) if keep_sep else 0)
            candidate = head[:end].rstrip()
            if candidate:
                cut = candidate
                break
    return cut.rstrip() + suffix


def apply_soft_char_limit(
    value: Any,
    limit: int,
    config: AlgorithmConfig,
    *,
    short: bool = False,
    error_cls: type[Exception] = ValueError,
) -> str:
    """校验非空文本；<= 软上限原样保留，超出软上限时按边界软截断并登记兜底策略。"""
    if type(value) is not str or not value.strip():
        raise error_cls("要求非空字符串")
    soft_limit = config.soft_char_limit(limit)
    if len(value) <= soft_limit:
        return value
    record_output_fallback("soft_truncate_chars")
    return soft_truncate_text(value, soft_limit, config.prompt_language.value, short=short)


def fallback_catalog_summary(
    old_summary: str | None,
    rows: Sequence[Mapping[str, Any]],
    name: str,
    config: AlgorithmConfig,
    *,
    fixed: bool = False,
) -> str:
    """重试耗尽后的目录摘要业务兜底：优先保留旧摘要，首次创建时回退固定画像文案或首条成员截断。"""
    if old_summary is not None:
        return old_summary
    if fixed:
        summary = config.text("用户的身份、偏好和习惯。", "The user's identity, preferences, and habits.")
        return summary[: config.catalog_summary_max_chars]
    first = rows[0] if rows else {}
    source = first.get("content") or first.get("summary") or first.get("name") or name
    short = " ".join(str(source).split())
    return short[: config.catalog_summary_max_chars]
