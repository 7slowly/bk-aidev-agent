"""记忆输入投影与输出草稿数据契约（纯算法字段，剥离全部平台/存储无关字段）。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from ._validation import (
    check_enum,
    check_int,
    check_nonblank_str,
    check_optional_str,
    check_unique_ids,
    check_utc_datetime,
)
from .config import AlgorithmConfig
from ..enums import DeriveMode, MemoryLayer, MemoryType
from ..exceptions import InvalidInputError


def embed_memory_text(content: str, memory_type: MemoryType | str | None, conditions: str | None) -> str:
    """生成统一向量化文本：经验记忆拼接适用条件，绝不混入事实原文明细。"""
    if memory_type == MemoryType.EXPERIENCE and conditions:
        return f"{content}\n{conditions}"
    return content


def _validate_type_fields(
    memory_type: MemoryType | None,
    details: str | None,
    conditions: str | None,
) -> None:
    if memory_type is None:
        return
    if details is not None and memory_type != MemoryType.FACT:
        raise InvalidInputError("仅 fact 类型记忆允许携带 details")
    if conditions is not None and memory_type != MemoryType.EXPERIENCE:
        raise InvalidInputError("仅 experience 类型记忆允许携带 conditions")


@dataclass(frozen=True)
class MemoryInput:
    """已有活跃记忆的扁平最小算法投影（空串自动归一化为 None，按所调服务按需提供字段）。"""

    memory_id: str
    layer: MemoryLayer | None = None
    memory_type: MemoryType | None = None
    content: str | None = None
    details: str | None = None
    conditions: str | None = None
    derive_mode: DeriveMode | None = None
    from_refs: tuple[str, ...] = ()
    created_at: datetime | None = None
    citation_count: int = 0
    last_cited_at: datetime | None = None

    def __post_init__(self) -> None:
        check_nonblank_str(self.memory_id, "memory_id")
        layer = check_enum(self.layer, MemoryLayer, "layer", allow_none=True, blank_to_none=True)
        mtype = check_enum(self.memory_type, MemoryType, "memory_type", allow_none=True, blank_to_none=True)
        content = check_optional_str(self.content, "content", blank_to_none=False)
        details = check_optional_str(self.details, "details", blank_to_none=True)
        conditions = check_optional_str(self.conditions, "conditions", blank_to_none=True)
        dmode = check_enum(self.derive_mode, DeriveMode, "derive_mode", allow_none=True, blank_to_none=True)
        refs = check_unique_ids(self.from_refs, "from_refs", deduplicate=True)
        created = check_utc_datetime(self.created_at, "created_at", allow_none=True)
        citations = check_int(self.citation_count, "citation_count", min_value=0)
        cited_at = check_utc_datetime(self.last_cited_at, "last_cited_at", allow_none=True)

        _validate_type_fields(mtype, details, conditions)
        if layer == MemoryLayer.DERIVED and mtype == MemoryType.FACT:
            raise InvalidInputError("fact 类型记忆不能属于 derived 层")
        if layer == MemoryLayer.SOURCE and dmode is not None:
            raise InvalidInputError("source 层记忆不能指定 derive_mode")
        if dmode == DeriveMode.CROSS_DOMAIN and mtype not in (None, MemoryType.EXPERIENCE):
            raise InvalidInputError("cross_domain 派生模式仅支持 experience 类型")

        object.__setattr__(self, "layer", layer)
        object.__setattr__(self, "memory_type", mtype)
        object.__setattr__(self, "content", content)
        object.__setattr__(self, "details", details)
        object.__setattr__(self, "conditions", conditions)
        object.__setattr__(self, "derive_mode", dmode)
        object.__setattr__(self, "from_refs", refs)
        object.__setattr__(self, "created_at", created)
        object.__setattr__(self, "citation_count", citations)
        object.__setattr__(self, "last_cited_at", cited_at)

    @property
    def embed_text(self) -> str:
        """获取供宿主向量化的标准文本。"""
        if self.content is None:
            raise InvalidInputError("生成 embed_text 需要提供 content")
        return embed_memory_text(self.content, self.memory_type, self.conditions)

    def prompt_fields(self, handle: str | None = None) -> dict[str, str]:
        """投影供模型提示词渲染的字段字典（不含原文明细与平台元数据）。"""
        if self.memory_type is None or self.content is None:
            raise InvalidInputError("构造模型提示词需要提供 memory_type 与 content")
        fields = {
            "memory_id": handle or self.memory_id,
            "type": self.memory_type.value,
            "content": self.content,
        }
        if self.conditions:
            fields["conditions"] = self.conditions
        return fields


@dataclass(frozen=True)
class MemoryDraft:
    """抽取、显式写入、派生与消解合并产出的统一待落库记忆草稿（零平台字段）。"""

    layer: MemoryLayer
    memory_type: MemoryType
    content: str
    details: str | None = None
    conditions: str | None = None
    derive_mode: DeriveMode | None = None
    from_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        layer = check_enum(self.layer, MemoryLayer, "layer")
        mtype = check_enum(self.memory_type, MemoryType, "memory_type")
        assert layer is not None and mtype is not None
        content = check_nonblank_str(self.content, "content")
        details = check_optional_str(self.details, "details", blank_to_none=True)
        conditions = check_optional_str(self.conditions, "conditions", blank_to_none=True)
        dmode = check_enum(self.derive_mode, DeriveMode, "derive_mode", allow_none=True, blank_to_none=True)
        refs = check_unique_ids(self.from_refs, "from_refs", deduplicate=True)

        _validate_type_fields(mtype, details, conditions)
        if layer == MemoryLayer.DERIVED:
            if mtype == MemoryType.FACT:
                raise InvalidInputError("derived 层草稿仅支持 user_profile 或 experience")
            if dmode is None:
                raise InvalidInputError("derived 层草稿必须指定 derive_mode")
            if dmode == DeriveMode.CROSS_DOMAIN and mtype != MemoryType.EXPERIENCE:
                raise InvalidInputError("cross_domain 派生草稿仅支持 experience")
            if not refs:
                raise InvalidInputError("derived 层草稿必须携带非空 from_refs")
        else:
            if dmode is not None:
                raise InvalidInputError("source 层草稿不能指定 derive_mode")

        object.__setattr__(self, "layer", layer)
        object.__setattr__(self, "memory_type", mtype)
        object.__setattr__(self, "content", content)
        object.__setattr__(self, "details", details)
        object.__setattr__(self, "conditions", conditions)
        object.__setattr__(self, "derive_mode", dmode)
        object.__setattr__(self, "from_refs", refs)

    def check_limits(self, config: AlgorithmConfig) -> None:
        """校验正文、明细与适用条件不超过当前环境的软截断上限。"""
        for text, target_limit, label in (
            (self.content, config.max_chars_by_type[self.memory_type.value], "content"),
            (self.details, config.fact_details_max_chars, "details"),
            (self.conditions, config.experience_conditions_max_chars, "conditions"),
        ):
            if text is not None and len(text) > config.soft_char_limit(target_limit):
                raise InvalidInputError(f"记忆字段 {label} 超过软字符上限")

    @property
    def embed_text(self) -> str:
        """获取供宿主向量化的标准文本。"""
        return embed_memory_text(self.content, self.memory_type, self.conditions)

    def prompt_fields(self, handle: str = "candidate") -> dict[str, str]:
        """投影供模型提示词渲染的候选字段字典。"""
        fields = {
            "memory_id": handle,
            "type": self.memory_type.value,
            "content": self.content,
        }
        if self.conditions:
            fields["conditions"] = self.conditions
        return fields


@dataclass(frozen=True)
class MergedSourceDraft:
    """源记忆合并产出的单条成稿及实际消费的输入记忆 ID。"""

    memory_type: MemoryType
    content: str
    details: str | None = None
    conditions: str | None = None
    from_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        mtype = check_enum(self.memory_type, MemoryType, "memory_type")
        assert mtype is not None
        content = check_nonblank_str(self.content, "content")
        details = check_optional_str(self.details, "details", blank_to_none=True)
        conditions = check_optional_str(self.conditions, "conditions", blank_to_none=True)
        refs = check_unique_ids(self.from_refs, "from_refs", min_len=2, deduplicate=True)
        _validate_type_fields(mtype, details, conditions)

        object.__setattr__(self, "memory_type", mtype)
        object.__setattr__(self, "content", content)
        object.__setattr__(self, "details", details)
        object.__setattr__(self, "conditions", conditions)
        object.__setattr__(self, "from_refs", refs)
