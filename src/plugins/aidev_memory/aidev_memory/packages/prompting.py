"""纯标准库提示词渲染、紧凑结构化输入拼装、短句柄双向映射与输出校验基元。"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from typing import Any, TypeVar

from .byte_budget import utf8_bytes
from .fallbacks import apply_soft_char_limit, record_output_fallback
from .memory_types import MEMORY_TYPE_SPECS
from .retry import invoke_validated
from .text_utils import truncate_details
from ..enums import MemoryLayer, MemoryType, PromptName
from ..exceptions import InvalidInputError, PromptValidationError
from ..protocols.config import PROFILE_DOMAIN_NAMES, AlgorithmConfig
from ..protocols.llm import LLMInvoker, LLMRequest, RuntimeHooks
from ..protocols.memory import MemoryDraft

T = TypeVar("T")

TYPES = ("user_profile", "fact", "experience")
DERIVED_TYPES = ("user_profile", "experience")

_HEADINGS = {
    "zh": ("## 角色", "## 任务", "## 执行标准", "## 禁止事项", "## 数据格式", "## 当前输入"),
    "en": ("## Role", "## Task", "## Guidelines", "## Prohibitions", "## Data Format", "## Current Input"),
}
_LIMITS = frozenset(
    {
        "profile_content_max_chars",
        "fact_content_max_chars",
        "experience_content_max_chars",
        "fact_details_max_chars",
        "experience_conditions_max_chars",
        "reason_max_chars",
        "behavior_pattern_max_chars",
        "catalog_name_max_chars",
        "catalog_summary_max_chars",
    }
)
_CONTENT_FORMAT_KEYS = ("common", "user_profile", "fact", "experience")
_PLACEHOLDER_RE = re.compile(r"\{([a-z][a-z0-9_]*)\}")
_BLANK_LINES_RE = re.compile(r"\n{3,}")
_BACKTICK_RUN_RE = re.compile(r"`+")
_CATALOG_SEP_CHARS = frozenset("-_/·、，,.:：'\"`()（）[]【】;；")
_FIXED_PROFILE_DOMAIN_NAMES = frozenset(PROFILE_DOMAIN_NAMES.values())


def require_object(
    value: Any,
    required: Sequence[str],
    optional: Sequence[str] = (),
) -> dict[str, Any]:
    """要求 JSON 对象包含全部必填键，且仅允许本阶段列出的可选键。"""
    if type(value) is not dict:
        raise PromptValidationError("要求 JSON 对象")
    req_set = set(required)
    opt_set = set(optional)
    if not req_set <= value.keys() or (value.keys() - req_set - opt_set):
        raise PromptValidationError("缺少必填字段或包含未知字段")
    return value


def require_string(value: Any, limit: int | None = None) -> str:
    """校验非空文本及可选字符硬上限。"""
    if type(value) is not str or not value.strip() or (limit is not None and len(value) > limit):
        raise PromptValidationError("要求非空字符串且不超过字符上限")
    return value


def is_empty_optional(value: Any) -> bool:
    """可选文本字段为 None 或纯空白字符串时均视作未提供。"""
    return value is None or (type(value) is str and not value.strip())


def require_soft_string(
    value: Any,
    limit: int,
    config: AlgorithmConfig,
    *,
    short: bool = False,
) -> str:
    """校验非空文本并应用软字符上限截断兜底。"""
    return apply_soft_char_limit(
        value,
        limit,
        config,
        short=short,
        error_cls=PromptValidationError,
    )


def require_choice(value: Any, choices: Sequence[str]) -> str:
    """校验字符串属于当前阶段允许的枚举集合。"""
    if type(value) is not str or value not in choices:
        raise PromptValidationError("不支持该枚举值")
    return value


def require_ids(value: Any, *, allow_empty: bool = False, deduplicate: bool = False) -> list[str]:
    """校验 ID 数组，按调用约定拒绝重复项或保序去重。"""
    if type(value) is not list or (not allow_empty and not value):
        raise PromptValidationError("标识符列表无效")
    ids = list(dict.fromkeys(require_string(item) for item in value))
    if not deduplicate and len(ids) != len(value):
        raise PromptValidationError("标识符重复")
    return ids


def validate_draft_body(
    row: Any,
    allowed_types: Sequence[str],
    config: AlgorithmConfig,
) -> dict[str, str]:
    """校验成稿类型、正文软上限以及经验适用条件，返回归一化字典。"""
    require_object(row, ("type", "content"), ("conditions",))
    kind = require_choice(row["type"], allowed_types)
    normalized: dict[str, str] = {
        "type": kind,
        "content": require_soft_string(row["content"], config.max_chars_by_type[kind], config),
    }
    if "conditions" in row and not is_empty_optional(row["conditions"]):
        if kind != "experience":
            raise PromptValidationError("仅 experience 允许携带适用条件")
        normalized["conditions"] = require_soft_string(
            row["conditions"],
            config.experience_conditions_max_chars,
            config,
        )
    return normalized


def build_short_handles(ids: Sequence[str], prefix: str = "m") -> tuple[dict[str, str], dict[str, str]]:
    """为单次 LLM 调用建立真实 ID 与紧凑短句柄（如 m1/d1/t1）的确定性双向映射。"""
    real_to_short: dict[str, str] = {}
    short_to_real: dict[str, str] = {}
    for item_id in ids:
        if item_id in real_to_short:
            continue
        handle = f"{prefix}{len(real_to_short) + 1}"
        real_to_short[item_id] = handle
        short_to_real[handle] = item_id
    return real_to_short, short_to_real


def validate_evidence(
    refs: Sequence[str],
    sources: Sequence[Mapping[str, Any]],
    minimum: int,
) -> None:
    """校验模型返回的支撑源短句柄均在当前可用源池内，且去重数量达标。"""
    if not set(refs) <= {row["memory_id"] for row in sources}:
        raise PromptValidationError("引用不在本次可用源记忆中")
    if len(set(refs)) < minimum:
        raise PromptValidationError("不同支撑源数量未达门槛")


def normalize_catalog_name(name: str) -> str:
    """比较目录名称时执行 NFKC 归一化、忽略拉丁大小写、将 & 等价为 and 并剔除空白与分隔符。"""
    text = unicodedata.normalize("NFKC", name).replace("&", " and ")
    parts = [
        char.casefold() if "LATIN" in unicodedata.name(char, "") else char
        for char in text
        if not char.isspace() and char not in _CATALOG_SEP_CHARS
    ]
    if parts:
        return "".join(parts)
    return "".join(
        char.casefold() if "LATIN" in unicodedata.name(char, "") else char for char in text if not char.isspace()
    )


class PartialCatalogPlan(PromptValidationError):
    """保留部分已通过校验的目录归属分组，供上层对残余项拆单重放或应用重复项首归属兜底。"""

    def __init__(
        self,
        valid: list[dict[str, Any]],
        *,
        unknown_ids: bool = False,
        first_duplicate_valid: Sequence[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__("存在遗漏、重复或非法的目录归属分组")
        self.valid = valid
        self.unknown_ids = unknown_ids
        self.first_duplicate_valid = list(first_duplicate_valid or ())


def _is_ignorable_empty_catalog_group(row: Any) -> bool:
    return (
        type(row) is dict
        and {"topic", "memory_ids"} <= row.keys()
        and not (row.keys() - {"domain", "topic", "memory_ids"})
        and type(row.get("memory_ids")) is list
        and len(row["memory_ids"]) == 0
    )


def validate_catalog_plan(
    value: Any,
    *,
    payload: Mapping[str, Any],
    config: AlgorithmConfig | None = None,
    allow_new_nodes: bool = True,
    allow_single_dedup_fallback: bool = False,
) -> dict[str, list[dict[str, Any]]]:
    """按统一分组列表校验目录归属规划，支持常态增量模式与 fixed 锁定重分配模式。"""
    require_object(value, ("assignments",))
    rows = value["assignments"]
    if type(rows) is not list:
        raise PromptValidationError("assignments 必须是 JSON 数组")
    items = {r["memory_id"]: r["type"] == "user_profile" for r in payload["new_memories"]}
    pool = payload.get("pool")
    existing_catalog = payload["existing_catalog"]
    domain_handles = {d["domain_id"]: d["is_profile"] for d in existing_catalog}
    domain_id_to_name = {d["domain_id"]: d["name"] for d in existing_catalog}
    domain_norm_to_name = {normalize_catalog_name(d["name"]): d["name"] for d in existing_catalog}
    topics_by_domain_norm = {
        normalize_catalog_name(d["name"]): {normalize_catalog_name(t["name"]): t["name"] for t in d["topics"]}
        for d in existing_catalog
    }
    topic_handles = {
        t["topic_id"]: (d["domain_id"], d["is_profile"], d["name"], t["name"])
        for d in existing_catalog
        for t in d["topics"]
    }
    profile_name = config.profile_domain_name if config is not None else None
    name_limit = config.catalog_name_max_chars if config is not None else 60
    profile_norm_names = {normalize_catalog_name(n) for n in _FIXED_PROFILE_DOMAIN_NAMES}
    if profile_name:
        profile_norm_names.add(normalize_catalog_name(profile_name))
    for dom in existing_catalog:
        if dom["is_profile"]:
            profile_norm_names.add(normalize_catalog_name(dom["name"]))

    def _clean_name(raw: Any) -> str:
        if config is not None:
            return require_soft_string(raw, name_limit, config, short=True)
        text = require_string(raw)
        return text[:name_limit].strip() if len(text) > name_limit else text

    counts: dict[str, int] = {}
    unknown_ids = False
    ignored_empty_group = False
    for row in rows:
        if _is_ignorable_empty_catalog_group(row):
            ignored_empty_group = True
            continue
        if type(row) is not dict:
            unknown_ids = True
            continue
        raw_ids = row.get("memory_ids")
        if type(raw_ids) is not list or not raw_ids:
            unknown_ids = True
            continue
        for mid in raw_ids:
            if type(mid) is not str or mid not in items:
                unknown_ids = True
            else:
                counts[mid] = counts.get(mid, 0) + 1
    if ignored_empty_group:
        record_output_fallback("ignore_empty_catalog_group")

    valid: list[dict[str, Any]] = []
    first_duplicate_valid: list[dict[str, Any]] = []
    assigned_ids: set[str] = set()
    seen_dup_ids: set[str] = set()
    for row in rows:
        if type(row) is not dict or _is_ignorable_empty_catalog_group(row):
            continue
        try:
            require_object(row, ("topic", "memory_ids"), ("domain",))
            raw_ids = row["memory_ids"]
            if type(raw_ids) is not list or not raw_ids:
                raise PromptValidationError("memory_ids 必须是非空数组")
            known_profiles = {items[mid] for mid in raw_ids if type(mid) is str and mid in items}
            if len(known_profiles) != 1:
                raise PromptValidationError("单组归属不能混含画像与普通记忆")
            is_profile_group = next(iter(known_profiles))
            if pool == "profile" and not is_profile_group:
                raise PromptValidationError("画像池不能包含普通记忆")
            if pool == "ordinary" and is_profile_group:
                raise PromptValidationError("普通池不能包含画像记忆")

            raw_domain = row.get("domain")
            if is_profile_group:
                if raw_domain is not None and not is_empty_optional(raw_domain):
                    domain_text = _clean_name(raw_domain)
                    if domain_text in domain_handles:
                        if not domain_handles[domain_text]:
                            raise PromptValidationError("画像记忆不能归入普通领域")
                        resolved_domain = domain_text
                    elif normalize_catalog_name(domain_text) not in profile_norm_names:
                        raise PromptValidationError("画像记忆必须归入固定用户画像领域")
                    else:
                        resolved_domain = profile_name or next(
                            (d["name"] for d in existing_catalog if d["is_profile"]),
                            "用户画像",
                        )
                else:
                    resolved_domain = profile_name or next(
                        (d["name"] for d in existing_catalog if d["is_profile"]),
                        "用户画像",
                    )
            else:
                if raw_domain is None or is_empty_optional(raw_domain):
                    raise PromptValidationError("普通记忆归属必须指定 domain")
                domain_text = _clean_name(raw_domain)
                if domain_text in domain_handles:
                    if domain_handles[domain_text]:
                        raise PromptValidationError("普通记忆不能归入画像领域")
                elif normalize_catalog_name(domain_text) in profile_norm_names:
                    raise PromptValidationError("普通记忆不能使用固定画像领域名称")
                resolved_domain = domain_text

            topic_text = _clean_name(row["topic"])
            if topic_text in topic_handles:
                _, topic_is_profile, _, _ = topic_handles[topic_text]
                if topic_is_profile != is_profile_group:
                    raise PromptValidationError("主题句柄与规划池不匹配")

            if not allow_new_nodes:
                if resolved_domain in domain_id_to_name:
                    matched_dom_name: str | None = domain_id_to_name[resolved_domain]
                elif is_profile_group and any(d["is_profile"] for d in existing_catalog):
                    matched_dom_name = next(d["name"] for d in existing_catalog if d["is_profile"])
                else:
                    matched_dom_name = domain_norm_to_name.get(normalize_catalog_name(resolved_domain))
                if matched_dom_name is None:
                    raise PromptValidationError("fixed 模式禁止新建领域")
                matched_dom_norm = normalize_catalog_name(matched_dom_name)
                allowed_topic_norms = topics_by_domain_norm.get(matched_dom_norm, {})
                if topic_text in topic_handles:
                    _, _, handle_dom_name, _ = topic_handles[topic_text]
                    if normalize_catalog_name(handle_dom_name) != matched_dom_norm:
                        raise PromptValidationError("fixed 模式主题不属于目标领域")
                elif normalize_catalog_name(topic_text) not in allowed_topic_norms:
                    raise PromptValidationError("fixed 模式禁止新建主题")

            kept = [mid for mid in raw_ids if type(mid) is str and mid in items and counts.get(mid) == 1]
            if kept:
                valid.append({"domain": resolved_domain, "topic": topic_text, "memory_ids": kept})
                assigned_ids.update(kept)

            dup_kept: list[str] = []
            for mid in raw_ids:
                if type(mid) is str and mid in items and counts.get(mid, 0) > 1 and mid not in seen_dup_ids:
                    dup_kept.append(mid)
                    seen_dup_ids.add(mid)
            if dup_kept:
                first_duplicate_valid.append({"domain": resolved_domain, "topic": topic_text, "memory_ids": dup_kept})
        except PromptValidationError:
            continue

    if unknown_ids or len(assigned_ids) != len(items):
        if allow_single_dedup_fallback and not unknown_ids and len(items) == 1 and first_duplicate_valid:
            record_output_fallback("dedup_single_catalog_assignment")
            return {"assignments": first_duplicate_valid}
        raise PartialCatalogPlan(valid, unknown_ids=unknown_ids, first_duplicate_valid=first_duplicate_valid)
    return {"assignments": valid}


def _compact_text(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in text.split("\n")]
    return _BLANK_LINES_RE.sub("\n\n", "\n".join(lines)).strip("\n")


def _empty(language: str) -> str:
    return "(none)" if language == "en" else "（无）"


def _section(title: str, body: str) -> str:
    return f"### {title}\n{body}"


def _labeled_field(label: str, value: str, language: str) -> str:
    compact = _compact_text(value) or _empty(language)
    if language == "en":
        return f"{label}:\n{compact}" if "\n" in compact else f"{label}: {compact}"
    return f"{label}：\n{compact}" if "\n" in compact else f"{label}：{compact}"


def _format_memory_item(item: Mapping[str, Any], language: str, *, default_id: str | None = None) -> str:
    parts: list[str] = []
    memory_id = item.get("memory_id") or default_id
    if memory_id:
        parts.append(str(memory_id))
    if item.get("layer"):
        parts.append(f"layer={item['layer']}")
    if item.get("type"):
        parts.append(f"type={item['type']}")
    if item.get("length_usage"):
        usage_key = "length_usage" if language == "en" else "长度占比"
        parts.append(f"{usage_key}={item['length_usage']}")
    if item.get("created_at"):
        parts.append(f"created_at={item['created_at']}")
    if item.get("access_count") is not None:
        parts.append(f"access_count={item['access_count']}")
    if item.get("score") is not None:
        parts.append(f"score={float(item['score']):.2f}")
    refs = item.get("from_refs")
    if isinstance(refs, Sequence) and not isinstance(refs, str) and refs:
        parts.append(f"from_refs={','.join(str(ref) for ref in refs)}")

    lines: list[str] = []
    if parts:
        lines.append("[" + " | ".join(parts) + "]")
    content_label = "Content" if language == "en" else "正文"
    cond_label = "Conditions" if language == "en" else "适用条件"
    details_label = "Details" if language == "en" else "原文明细"

    if "content" in item and item["content"] is not None:
        lines.append(_labeled_field(content_label, str(item["content"]), language))
    if item.get("conditions"):
        lines.append(_labeled_field(cond_label, str(item["conditions"]), language))
    if item.get("details"):
        lines.append(_labeled_field(details_label, str(item["details"]), language))
    return "\n".join(lines) if lines else _empty(language)


def _format_name_list(names: Any, language: str) -> str:
    if not isinstance(names, Sequence) or isinstance(names, str) or not names:
        return _empty(language)
    sep = ", " if language == "en" else "、"
    return sep.join(str(name) for name in names)


def format_catalog_tree(domains: Sequence[Mapping[str, Any]], language: str) -> str:
    """将目录轮廓渲染为紧凑的两级树列表文本。"""
    lines: list[str] = []
    is_en = language == "en"
    sep = ": " if is_en else "："
    domain_prefix = "Domain" if is_en else "领域"
    topic_prefix = "Topic" if is_en else "主题"
    for domain in domains:
        profile = " [profile]" if domain["is_profile"] else ""
        lines.append(f"- {domain_prefix}[{domain['domain_id']}]{profile} {domain['name']}{sep}{domain['summary']}")
        for topic in domain["topics"]:
            lines.append(f"  - {topic_prefix}[{topic['topic_id']}] {topic['name']}{sep}{topic['summary']}")
    return "\n".join(lines) or _empty(language)


def _wrap_example_io(body: str, language: str) -> str:
    longest = max((len(match.group(0)) for match in _BACKTICK_RUN_RE.finditer(body)), default=0)
    fence = "`" * max(3, longest + 1)
    if language == "en":
        return f"Input:\n{fence}text\n{body}\n{fence}\n\nOutput:"
    return f"输入：\n{fence}text\n{body}\n{fence}\n\n输出："


def format_user_input(
    prompt_name: PromptName | str,
    payload: Mapping[str, Any] | str,
    language: str = "zh",
) -> str:
    """将各记忆任务的业务输入压缩为结构化紧凑用户消息文本。"""
    if language not in _HEADINGS:
        raise InvalidInputError(f"不支持的提示词语言：{language}")
    body = _format_user_input_body(str(prompt_name), payload, language)
    return _wrap_example_io(body, language)


def _format_user_input_body(prompt_name: str, payload: Mapping[str, Any] | str, language: str) -> str:
    if isinstance(payload, str):
        return _compact_text(payload) or _empty(language)
    if not isinstance(payload, Mapping):
        raise InvalidInputError("提示词输入 payload 必须为映射或字符串")

    empty = _empty(language)
    is_en = language == "en"

    if prompt_name == "extract_session_memories":
        session_date = _compact_text(payload.get("session_date")) or empty
        history = _compact_text(payload.get("history")) or empty
        new_messages = _compact_text(payload.get("new_messages")) or empty
        return "\n\n".join(
            (
                _section("Session Date" if is_en else "会话日期", session_date),
                _section(
                    "History (context and reference resolution only; do not re-extract)"
                    if is_en
                    else "历史消息（仅作上下文与指代消解，不要重复抽取）",
                    history,
                ),
                _section(
                    "New Messages (extract new information or explicit corrections only from here)"
                    if is_en
                    else "本批新增消息（仅从中抽取新增信息或明确修正）",
                    new_messages,
                ),
            )
        )

    if prompt_name == "extract_write_memories":
        write_date = _compact_text(payload.get("write_date")) or empty
        content = _compact_text(payload.get("content")) or empty
        return "\n\n".join(
            (
                _section("Write Date" if is_en else "写入日期", write_date),
                _section("Text to Write" if is_en else "待写入文本", content),
            )
        )

    if prompt_name == "memory_resolve":
        layer = _compact_text(payload.get("layer")) or empty
        candidate = payload.get("candidate")
        candidate_text = (
            _format_memory_item(candidate, language, default_id="candidate")
            if isinstance(candidate, Mapping)
            else (_compact_text(candidate) or empty)
        )
        matches = payload.get("matches") or []
        matches_text = "\n\n".join(_format_memory_item(row, language) for row in matches) if matches else empty
        return "\n\n".join(
            (
                _section("Memory Layer" if is_en else "记忆层级", layer),
                _section("Candidate Memory" if is_en else "待判定候选记忆", candidate_text),
                _section(
                    "Retrieved Existing Memories (in retrieval order)" if is_en else "召回的已有记忆（按召回顺序）",
                    matches_text,
                ),
            )
        )

    if prompt_name == "source_memory_merge":
        target_type = _compact_text(payload.get("target_type")) or empty
        items = payload.get("items") or []
        items_text = "\n\n".join(_format_memory_item(row, language) for row in items) if items else empty
        sections = [_section("Target Memory Type" if is_en else "目标记忆类型", target_type)]
        if payload.get("merge_mode") == "append_details":
            sections.append(
                _section(
                    "Merge Mode" if is_en else "合并模式",
                    (
                        "append (incremental append: existing details are preserved verbatim by the server; output only the newly added detail block(s) for the candidate in details, and never repeat existing details)"
                        if is_en
                        else "append（增量追加：已有原文明细由服务端原样保留，details 字段仅输出本次候选新增的增量明细段，严禁重抄历史明细）"
                    ),
                )
            )
        sections.append(_section("Memories to Merge" if is_en else "待合并记忆列表", items_text))
        return "\n\n".join(sections)

    if prompt_name == "derive_memory_merge":
        target_type = _compact_text(payload.get("target_type")) or empty
        derive_mode = _compact_text(payload.get("derive_mode")) or empty
        items = payload.get("items") or []
        items_text = "\n\n".join(_format_memory_item(row, language) for row in items) if items else empty
        sources = payload.get("sources") or []
        sources_text = "\n\n".join(_format_memory_item(row, language) for row in sources) if sources else empty
        return "\n\n".join(
            (
                _section("Target Memory Type" if is_en else "目标记忆类型", target_type),
                _section("Derive Mode" if is_en else "派生模式", derive_mode),
                _section("Derived Memories to Merge" if is_en else "待合并派生记忆列表", items_text),
                _section(
                    "Candidate Supporting Source Memories" if is_en else "候选支撑源记忆列表",
                    sources_text,
                ),
            )
        )

    if prompt_name == "extract_behavior_pattern":
        src = payload.get("source")
        src_text = _format_memory_item(src, language) if isinstance(src, Mapping) else empty
        return _section("Source Memory" if is_en else "源记忆", src_text)

    if prompt_name == "dream_derive":
        derive_mode = _compact_text(payload.get("derive_mode")) or empty
        target_types_text = _format_name_list(payload.get("target_types"), language)
        sources = payload.get("sources") or []
        sources_text = "\n\n".join(_format_memory_item(row, language) for row in sources) if sources else empty
        return "\n\n".join(
            (
                _section("Derive Mode" if is_en else "派生模式", derive_mode),
                _section("Target Memory Types" if is_en else "允许的目标记忆类型", target_types_text),
                _section("Candidate Source Memories" if is_en else "候选源记忆列表", sources_text),
            )
        )

    if prompt_name == "dream_review":
        derive_mode = _compact_text(payload.get("derive_mode")) or empty
        derived = payload.get("derived")
        derived_text = (
            _format_memory_item(derived, language)
            if isinstance(derived, Mapping)
            else (_compact_text(derived) or empty)
        )
        sources = payload.get("eligible_sources") or []
        sources_text = "\n\n".join(_format_memory_item(row, language) for row in sources) if sources else empty
        return "\n\n".join(
            (
                _section("Derive Mode" if is_en else "派生模式", derive_mode),
                _section("Derived Memory Under Review" if is_en else "待复核派生记忆", derived_text),
                _section("Current Eligible Source Memories" if is_en else "当前可见有效支撑源", sources_text),
            )
        )

    if prompt_name == "dream_review_rewrite":
        derived = payload.get("derived")
        derived_text = (
            _format_memory_item(derived, language)
            if isinstance(derived, Mapping)
            else (_compact_text(derived) or empty)
        )
        reason = _compact_text(payload.get("reason")) or empty
        sources = payload.get("selected_sources") or []
        sources_text = "\n\n".join(_format_memory_item(row, language) for row in sources) if sources else empty
        return "\n\n".join(
            (
                _section("Original Derived Memory" if is_en else "原派生记忆", derived_text),
                _section("Review Revision Rationale" if is_en else "复核修订依据", reason),
                _section("Selected Source Memories" if is_en else "已选定支撑源", sources_text),
            )
        )

    if prompt_name == "catalog_update_plan":
        require_object(payload, ("existing_catalog", "new_memories"), ("pool", "catalog_state"))
        tree = payload["existing_catalog"]
        if type(tree) is not list:
            raise PromptValidationError("existing_catalog 必须是列表")
        entries = payload["new_memories"]
        if type(entries) is not list or not entries:
            raise PromptValidationError("new_memories 必须是非空列表")
        pool = payload.get("pool")
        catalog_state = payload.get("catalog_state")
        if catalog_state not in (None, "empty", "existing", "fixed"):
            raise PromptValidationError("catalog_state 不合法")
        resolved_state = catalog_state or ("existing" if tree else "empty")
        is_fixed = resolved_state == "fixed"
        sections: list[str] = []
        if pool == "profile":
            if is_fixed:
                pool_text = (
                    (
                        "profile (user_profile memories only: assign every memory strictly "
                        "to one of the listed topics under the fixed [profile] domain; "
                        "never create new domains or topics)"
                    )
                    if is_en
                    else (
                        "profile（画像池：仅含 user_profile，全部归入固定的 [profile] 用户画像领域，"
                        "仅从目录树已列出的主题中选择归属，严禁新建任何领域或主题）"
                    )
                )
            else:
                pool_text = (
                    (
                        "profile (user_profile memories only: all items belong to the fixed "
                        "[profile] domain; output domain as the fixed profile domain name "
                        "and reuse or create topic names under it)"
                    )
                    if is_en
                    else (
                        "profile（画像池：仅含 user_profile，全部归入固定的 [profile] 用户画像领域，"
                        "domain 固定填写「用户画像」，复用或新建该领域下的主题名称）"
                    )
                )
            sections.append(_section("Planning Pool" if is_en else "规划池", pool_text))
        elif pool == "ordinary":
            if is_fixed:
                pool_text = (
                    (
                        "ordinary (fact/experience only: assign every memory strictly to "
                        "an existing domain and topic listed in the catalog tree; "
                        "never create new domains or topics)"
                    )
                    if is_en
                    else (
                        "ordinary（普通池：仅含 fact/experience，仅从目录树已列出的普通领域与主题中"
                        "选择归属，严禁新建任何领域或主题）"
                    )
                )
            else:
                pool_text = (
                    (
                        "ordinary (fact/experience only: assign every memory to an existing "
                        "or new ordinary domain name and topic name; never target [profile])"
                    )
                    if is_en
                    else (
                        "ordinary（普通池：仅含 fact/experience，为每条记忆指定已有或新建的"
                        "普通领域名称与主题名称，禁止归入 [profile] 画像领域）"
                    )
                )
            sections.append(_section("Planning Pool" if is_en else "规划池", pool_text))
        sections.extend(
            (
                _section("Catalog State" if is_en else "现有目录状态", resolved_state),
                _section("Existing Catalog Tree" if is_en else "现有目录树", format_catalog_tree(tree, language)),
                _section(
                    "New Memories to Assign" if is_en else "待归类新记忆",
                    "\n\n".join(_format_memory_item(row, language) for row in entries),
                ),
            )
        )
        return "\n\n".join(sections)

    if prompt_name == "catalog_update_topic":
        name = _compact_text(payload.get("name")) or empty
        prev_summary = _compact_text(payload.get("previous_summary")) or empty
        entries = payload.get("entries") or []
        entries_text = "\n\n".join(_format_memory_item(row, language) for row in entries) if entries else empty
        return "\n\n".join(
            (
                _section("Topic Name" if is_en else "主题名称", name),
                _section("Previous Summary" if is_en else "当前主题摘要", prev_summary),
                _section("Current Topic Entries" if is_en else "当前主题成员记忆", entries_text),
            )
        )

    if prompt_name == "catalog_update_domain":
        name = _compact_text(payload.get("name")) or empty
        prev_summary = _compact_text(payload.get("previous_summary")) or empty
        topics = payload.get("topics") or []
        if topics:
            sep = ": " if is_en else "："
            topic_prefix = "Topic" if is_en else "主题"
            topics_text = "\n".join(
                f"- {topic_prefix}[{row.get('topic_id', '')}] {_compact_text(row.get('name'))}{sep}{_compact_text(row.get('summary'))}"
                for row in topics
            )
        else:
            topics_text = empty
        return "\n\n".join(
            (
                _section("Domain Name" if is_en else "领域名称", name),
                _section("Previous Summary" if is_en else "当前领域摘要", prev_summary),
                _section("Current Domain Topics" if is_en else "当前领域包含的子主题", topics_text),
            )
        )

    if prompt_name == "catalog_split_topic":
        domain_name = _compact_text(payload.get("domain_name")) or empty
        is_profile = bool(payload.get("is_profile"))
        profile_flag = "true" if is_profile else "false"
        domain_text = (
            f"{domain_name} (is_profile={profile_flag})" if is_en else f"{domain_name}（is_profile={profile_flag}）"
        )
        topic_name = _compact_text(payload.get("topic_name")) or empty
        topic_summary = _compact_text(payload.get("topic_summary")) or empty
        meta_parts: list[str] = []
        total_count = payload.get("total_count")
        if type(total_count) is int and total_count >= 0:
            meta_parts.append(f"{total_count} items" if is_en else f"当前 {total_count} 条")
        for key in ("threshold", "target_min_subtopics", "max_subtopics"):
            val = payload.get(key)
            if type(val) is int and val > 0:
                meta_parts.append(f"{key}={val}")
        count_suffix = ""
        if meta_parts:
            count_suffix = f" ({', '.join(meta_parts)})" if is_en else f"（{'，'.join(meta_parts)}）"
        topic_info = "\n".join(
            (
                f"Name: {topic_name}{count_suffix}" if is_en else f"名称：{topic_name}{count_suffix}",
                f"Summary: {topic_summary}" if is_en else f"摘要：{topic_summary}",
            )
        )
        siblings_text = _format_name_list(payload.get("sibling_names"), language)
        samples = payload.get("samples") or []
        samples_text = "\n\n".join(_format_memory_item(row, language) for row in samples) if samples else empty
        return "\n\n".join(
            (
                _section("Parent Domain" if is_en else "所属领域", domain_text),
                _section("Original Topic" if is_en else "原主题信息", topic_info),
                _section("Existing Sibling Topics" if is_en else "同域已有其他主题", siblings_text),
                _section("Representative Memory Samples" if is_en else "代表记忆样本", samples_text),
            )
        )

    blocks: list[str] = []
    for key, val in payload.items():
        rendered = (
            json.dumps(val, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            if isinstance(val, Mapping)
            else (_compact_text(val) or empty)
        )
        blocks.append(_section(str(key), rendered))
    return "\n\n".join(blocks) or empty


def render_memory_type_specs(
    content_types: Sequence[str],
    config: AlgorithmConfig,
) -> str:
    """按配置语言与字符上限展开共享记忆类型规范（common + 指定类型列表），与提示词渲染保持完全同源。"""
    language = config.prompt_language.value
    if language not in MEMORY_TYPE_SPECS:
        raise InvalidInputError(f"记忆类型规范缺少语言 {language}")
    specs = MEMORY_TYPE_SPECS[language]
    require_object(specs, _CONTENT_FORMAT_KEYS)
    text = "\n\n".join(specs[key] for key in ("common", *content_types))
    for placeholder in set(_PLACEHOLDER_RE.findall(text)):
        if placeholder not in _LIMITS:
            raise InvalidInputError(f"未知提示词占位符：{placeholder}")
        text = text.replace("{" + placeholder + "}", str(getattr(config, placeholder)))
    return text


def render_prompt_messages(
    prompt_name: PromptName,
    templates: Mapping[str, str],
    payload: Mapping[str, Any] | str,
    config: AlgorithmConfig,
    *,
    content_types: Sequence[str] = (),
    max_payload_bytes: int | None = None,
) -> tuple[str, str]:
    """渲染指定记忆任务的 (system_prompt, user_prompt) 并校验输入 UTF-8 字节预算。"""
    language = config.prompt_language.value
    if language not in templates:
        raise InvalidInputError(f"模板 {prompt_name.value} 缺少语言 {language}")
    template = templates[language]
    if tuple(re.findall(r"^## .*?$", template, re.M)) != _HEADINGS[language]:
        raise InvalidInputError(f"模板 {prompt_name.value} ({language}) 二级章节结构不合法")

    if template.count("{memory_content_format}") != int(bool(content_types)):
        raise InvalidInputError(f"模板 {prompt_name.value} 的 memory_content_format 占位符数量与 content_types 不匹配")
    if content_types:
        specs = MEMORY_TYPE_SPECS[language]
        require_object(specs, _CONTENT_FORMAT_KEYS)
        format_text = "\n\n".join(specs[key] for key in ("common", *content_types))
        template = template.replace("{memory_content_format}", format_text)

    for placeholder in set(_PLACEHOLDER_RE.findall(template)):
        if placeholder not in _LIMITS:
            raise InvalidInputError(f"未知提示词占位符：{placeholder}")
        limit = getattr(config, placeholder)
        template = template.replace("{" + placeholder + "}", str(limit))

    rendered_user = format_user_input(prompt_name, payload, language)
    if max_payload_bytes is not None and utf8_bytes(rendered_user) > max_payload_bytes:
        raise InvalidInputError(f"{prompt_name.value} 用户提示词超出字节预算 {max_payload_bytes}")
    return template, rendered_user


def invoke_prompt(
    llm: LLMInvoker,
    prompt_name: PromptName,
    templates: Mapping[str, str],
    payload: Mapping[str, Any] | str,
    config: AlgorithmConfig,
    *,
    validator: Callable[[object], T],
    hooks: RuntimeHooks | None = None,
    content_types: Sequence[str] = (),
    max_payload_bytes: int | None = None,
) -> T:
    """渲染双消息并发起受重试、取消和校验保护的模型请求。"""
    system_prompt, user_prompt = render_prompt_messages(
        prompt_name,
        templates,
        payload,
        config,
        content_types=content_types,
        max_payload_bytes=max_payload_bytes,
    )
    request = LLMRequest(prompt_name=prompt_name, system_prompt=system_prompt, user_prompt=user_prompt)
    return invoke_validated(llm, request, config, validator, hooks)


def validate_extracted_memories(
    value: object,
    *,
    suppress_details: bool,
    config: AlgorithmConfig,
    min_items: int = 0,
) -> list[dict[str, str]]:
    """校验会话抽取或纯文本写入抽取的 `{"memories": [...]}` 输出，按单条粒度剔除不合规项。"""
    obj = require_object(value, ("memories",))
    rows = obj["memories"]
    if type(rows) is not list:
        raise PromptValidationError("memories 必须是 JSON 数组")
    approved: list[dict[str, str]] = []
    for row in rows:
        try:
            require_object(row, ("type", "content"), ("details", "conditions"))
            kind = require_choice(row["type"], TYPES)
            body_input: dict[str, Any] = {"type": kind, "content": row["content"]}
            if "conditions" in row and not is_empty_optional(row["conditions"]):
                body_input["conditions"] = row["conditions"]
            body = validate_draft_body(body_input, TYPES, config)
            if "details" in row and not is_empty_optional(row["details"]):
                if kind != "fact":
                    raise PromptValidationError("仅 fact 允许携带 details")
                text = require_string(row["details"])
                if not suppress_details:
                    body["details"] = text
            approved.append(body)
        except PromptValidationError:
            record_output_fallback("drop_invalid_items")
    if len(approved) < min_items:
        raise PromptValidationError(f"抽取结果至少需要 {min_items} 条有效记忆")
    return approved


def rows_to_source_drafts(
    rows: Sequence[Mapping[str, str]],
    *,
    config: AlgorithmConfig,
) -> tuple[MemoryDraft, ...]:
    """将抽取校验通过的行列表截断 fact.details 并封装为不可变源记忆草稿元组。"""
    drafts: list[MemoryDraft] = []
    for row in rows:
        raw_details = row.get("details")
        details: str | None = None
        if isinstance(raw_details, str):
            cleaned = raw_details.strip()
            if cleaned:
                details = truncate_details(cleaned, config.fact_details_max_chars, config.prompt_language.value)
        draft = MemoryDraft(
            layer=MemoryLayer.SOURCE,
            memory_type=MemoryType(row["type"]),
            content=row["content"],
            details=details,
            conditions=row.get("conditions"),
        )
        draft.check_limits(config)
        drafts.append(draft)
    return tuple(drafts)
