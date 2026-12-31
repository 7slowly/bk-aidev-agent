"""记忆写入与消解的数据契约。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from ._validation import check_enum, check_int, check_optional_str
from .memory import MemoryDraft, MemoryInput
from ..enums import DeriveMode, MemoryLayer, ResolveAction, UpdateMode
from ..exceptions import InvalidInputError


@dataclass(frozen=True)
class DerivedSourceBundle:
    """派生记忆合并所需的活跃支撑源集合与可选跨域双向量（支持按需延迟加载）。"""

    sources: tuple[MemoryInput, ...]
    derive_mode: DeriveMode = DeriveMode.IN_DOMAIN
    behavior_vectors: Mapping[str, Sequence[float]] | None = None
    content_vectors: Mapping[str, Sequence[float]] | None = None
    min_sources: int | None = None

    def __post_init__(self) -> None:
        if isinstance(self.sources, (str, bytes)) or not isinstance(self.sources, Iterable):
            raise InvalidInputError("sources 必须为 MemoryInput 序列")
        srcs = tuple(self.sources)
        if any(not isinstance(item, MemoryInput) for item in srcs):
            raise InvalidInputError("sources 元素必须为 MemoryInput")
        dmode = check_enum(self.derive_mode, DeriveMode, "derive_mode")
        assert dmode is not None
        if self.min_sources is not None:
            check_int(self.min_sources, "min_sources", min_value=1)
        if dmode == DeriveMode.CROSS_DOMAIN and (self.behavior_vectors is None or self.content_vectors is None):
            raise InvalidInputError("cross_domain 派生合并必须同时传入 behavior_vectors 与 content_vectors")
        object.__setattr__(self, "sources", srcs)
        object.__setattr__(self, "derive_mode", dmode)


@dataclass(frozen=True)
class ResolveResult:
    """记忆消解决策与最终入库草稿结果（命中 UPDATE 时已在内部完成源/派生合并子流程）。"""

    action: ResolveAction
    target_memory_id: str | None = None
    update_mode: UpdateMode | None = None
    final_draft: MemoryDraft | None = None

    def __post_init__(self) -> None:
        action = check_enum(self.action, ResolveAction, "action")
        assert action is not None
        target = check_optional_str(self.target_memory_id, "target_memory_id", blank_to_none=True)
        umode = check_enum(self.update_mode, UpdateMode, "update_mode", allow_none=True, blank_to_none=True)
        if self.final_draft is not None and not isinstance(self.final_draft, MemoryDraft):
            raise InvalidInputError("final_draft 必须为 MemoryDraft 或 None")

        if action == ResolveAction.ADD:
            if target is not None or umode is not None or self.final_draft is None:
                raise InvalidInputError("ADD 结果不能携带 target_memory_id/update_mode，且必须包含 final_draft")
        elif action == ResolveAction.SKIP:
            if umode is not None or self.final_draft is not None:
                raise InvalidInputError("SKIP 结果不能携带 update_mode 或 final_draft")
        elif action == ResolveAction.UPDATE:
            if target is None or self.final_draft is None:
                raise InvalidInputError("UPDATE 结果必须同时包含 target_memory_id 与合并后的 final_draft")
            if self.final_draft.layer == MemoryLayer.SOURCE and umode is None:
                raise InvalidInputError("source 层 UPDATE 结果必须明确 update_mode")
            if self.final_draft.layer == MemoryLayer.DERIVED and umode is not None:
                raise InvalidInputError("derived 层 UPDATE 结果不能携带 update_mode")

        object.__setattr__(self, "action", action)
        object.__setattr__(self, "target_memory_id", target)
        object.__setattr__(self, "update_mode", umode)
