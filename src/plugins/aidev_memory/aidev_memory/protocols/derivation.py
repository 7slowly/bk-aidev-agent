"""行为提取、手动派生、自动派生与派生复核的数据契约。"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from ._validation import check_enum, check_nonblank_str, check_optional_str, check_unique_ids
from .memory import MemoryDraft
from ..enums import DeriveMode, MemoryType, OrganizeRoute, ReviewAction
from ..exceptions import InvalidInputError


@dataclass(frozen=True)
class BehaviorDraft:
    """经验源行为模式提取结果（无可提取通用行为时 behavior_pattern 为 None）。"""

    memory_id: str
    behavior_pattern: str | None = None

    def __post_init__(self) -> None:
        check_nonblank_str(self.memory_id, "memory_id")
        pattern = check_optional_str(self.behavior_pattern, "behavior_pattern", blank_to_none=True)
        object.__setattr__(self, "behavior_pattern", pattern)


@dataclass(frozen=True)
class DreamSourceGroup:
    """单组待归纳的有序源记忆证据簇及允许的目标派生类型。"""

    derive_mode: DeriveMode
    target_types: tuple[MemoryType, ...]
    sources: tuple[str, ...]

    def __post_init__(self) -> None:
        dmode = check_enum(self.derive_mode, DeriveMode, "derive_mode")
        assert dmode is not None
        if isinstance(self.target_types, (str, bytes)) or not isinstance(self.target_types, Iterable):
            raise InvalidInputError("target_types 必须为记忆类型序列")
        parsed_types: list[MemoryType] = []
        for raw in self.target_types:
            mem_type = check_enum(raw, MemoryType, "target_types")
            assert mem_type is not None
            if mem_type == MemoryType.FACT:
                raise InvalidInputError("派生目标类型不能包含 fact")
            if mem_type in parsed_types:
                raise InvalidInputError("派生目标类型不能重复")
            parsed_types.append(mem_type)
        if not parsed_types:
            raise InvalidInputError("target_types 不能为空")
        if dmode == DeriveMode.CROSS_DOMAIN and parsed_types != [MemoryType.EXPERIENCE]:
            raise InvalidInputError("cross_domain 派生仅允许目标类型 [experience]")

        srcs = check_unique_ids(self.sources, "sources", min_len=2)
        object.__setattr__(self, "derive_mode", dmode)
        object.__setattr__(self, "target_types", tuple(parsed_types))
        object.__setattr__(self, "sources", srcs)


@dataclass(frozen=True)
class ManualDeriveResult:
    """手动整理/派生结果：原记忆不失效时走 derive（0..N 条 derived 草稿），置为失效时走 merge（0..N 条 source 草稿）。"""

    drafts: tuple[MemoryDraft, ...]
    source_memory_ids: tuple[str, ...]
    route: OrganizeRoute = OrganizeRoute.DERIVE
    invalidated_ids: tuple[str, ...] = ()
    untouched_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        resolved_route = check_enum(self.route, OrganizeRoute, "route")
        assert resolved_route is not None
        if not isinstance(self.drafts, tuple) or any(not isinstance(d, MemoryDraft) for d in self.drafts):
            raise InvalidInputError("drafts 必须为 MemoryDraft 元组")
        srcs = check_unique_ids(self.source_memory_ids, "source_memory_ids", min_len=2)
        invalidated = check_unique_ids(self.invalidated_ids, "invalidated_ids")
        untouched = check_unique_ids(self.untouched_ids, "untouched_ids")
        if resolved_route == OrganizeRoute.DERIVE and invalidated:
            raise InvalidInputError("derive 路由保留原记忆有效，invalidated_ids 必须为空")
        object.__setattr__(self, "route", resolved_route)
        object.__setattr__(self, "source_memory_ids", srcs)
        object.__setattr__(self, "invalidated_ids", invalidated)
        object.__setattr__(self, "untouched_ids", untouched)


@dataclass(frozen=True)
class FailedDeriveGroup:
    """自动派生中单组隔离记录的异常摘要。"""

    group: DreamSourceGroup
    error_message: str

    def __post_init__(self) -> None:
        if not isinstance(self.group, DreamSourceGroup):
            raise InvalidInputError("group 必须为 DreamSourceGroup")
        check_nonblank_str(self.error_message, "error_message")


@dataclass(frozen=True)
class AutoDeriveResult:
    """自动 Dream 派生结果（包含同域与跨域聚类证据组、全部候选及隔离失败组）。"""

    groups: tuple[DreamSourceGroup, ...]
    candidates: tuple[MemoryDraft, ...]
    failed_groups: tuple[FailedDeriveGroup, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.groups, tuple) or any(not isinstance(g, DreamSourceGroup) for g in self.groups):
            raise InvalidInputError("groups 必须为 DreamSourceGroup 元组")
        if not isinstance(self.candidates, tuple) or any(not isinstance(c, MemoryDraft) for c in self.candidates):
            raise InvalidInputError("candidates 必须为 MemoryDraft 元组")
        if not isinstance(self.failed_groups, tuple) or any(
            not isinstance(f, FailedDeriveGroup) for f in self.failed_groups
        ):
            raise InvalidInputError("failed_groups 必须为 FailedDeriveGroup 元组")


@dataclass(frozen=True)
class ReviewPlan:
    """源记忆失效后的下游派生复核计划。"""

    action: ReviewAction
    selected_from_refs: tuple[str, ...] = ()
    replacement_content: str | None = None
    replacement_conditions: str | None = None
    reason: str = ""

    def __post_init__(self) -> None:
        action = check_enum(self.action, ReviewAction, "action")
        assert action is not None
        refs = check_unique_ids(self.selected_from_refs, "selected_from_refs")
        rep_content = check_optional_str(self.replacement_content, "replacement_content", blank_to_none=True)
        rep_cond = check_optional_str(self.replacement_conditions, "replacement_conditions", blank_to_none=True)
        reason = check_nonblank_str(self.reason, "reason")

        if action == ReviewAction.INVALIDATE:
            if refs or rep_content is not None or rep_cond is not None:
                raise InvalidInputError("INVALIDATE 复核结论不能携带支撑源或替换正文")
        elif action == ReviewAction.RETAIN:
            if not refs or rep_content is not None or rep_cond is not None:
                raise InvalidInputError("RETAIN 复核结论必须包含支撑源且不能携带替换正文")
        elif action == ReviewAction.UPDATE and (not refs or rep_content is None):
            raise InvalidInputError("UPDATE 复核结论必须同时包含支撑源与 replacement_content")

        object.__setattr__(self, "action", action)
        object.__setattr__(self, "selected_from_refs", refs)
        object.__setattr__(self, "replacement_content", rep_content)
        object.__setattr__(self, "replacement_conditions", rep_cond)
        object.__setattr__(self, "reason", reason)
