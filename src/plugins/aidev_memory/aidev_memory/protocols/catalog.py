"""两级目录快照、不可变工作树与目录治理数据契约（剥离 user_id 等平台归属字段）。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from ._validation import (
    check_bool,
    check_nonblank_str,
    check_optional_str,
    check_unique_ids,
    check_utc_datetime,
)
from .config import PROFILE_DOMAIN_NAMES
from .memory import MemoryInput
from ..enums import MemoryType
from ..exceptions import InvalidInputError


@dataclass(frozen=True)
class CatalogDomain:
    """发布快照中的一级领域节点。"""

    domain_id: str
    name: str
    summary: str
    topic_ids: tuple[str, ...]
    is_profile: bool = False

    def __post_init__(self) -> None:
        check_nonblank_str(self.domain_id, "domain_id")
        check_nonblank_str(self.name, "name")
        if type(self.summary) is not str:
            raise InvalidInputError("CatalogDomain.summary 必须为字符串")
        tids = check_unique_ids(self.topic_ids, "topic_ids", min_len=1)
        check_bool(self.is_profile, "is_profile")
        object.__setattr__(self, "topic_ids", tids)


@dataclass(frozen=True)
class CatalogTopic:
    """发布快照中的二级主题节点。"""

    topic_id: str
    domain_id: str
    name: str
    summary: str
    memory_ids: tuple[str, ...]
    is_profile: bool = False

    def __post_init__(self) -> None:
        check_nonblank_str(self.topic_id, "topic_id")
        check_nonblank_str(self.domain_id, "domain_id")
        check_nonblank_str(self.name, "name")
        if type(self.summary) is not str:
            raise InvalidInputError("CatalogTopic.summary 必须为字符串")
        mids = check_unique_ids(self.memory_ids, "memory_ids", min_len=1)
        check_bool(self.is_profile, "is_profile")
        object.__setattr__(self, "memory_ids", mids)


@dataclass(frozen=True)
class CatalogSnapshot:
    """单桶完整两级目录快照（不含 user_id/bucket_id，主题成员与未归类成员全局互斥）。"""

    snapshot_id: str
    domains: tuple[CatalogDomain, ...]
    topics: tuple[CatalogTopic, ...]
    unassigned_ids: tuple[str, ...] = ()
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        check_nonblank_str(self.snapshot_id, "snapshot_id")
        if isinstance(self.domains, (str, bytes)) or not isinstance(self.domains, Iterable):
            raise InvalidInputError("domains 必须为 CatalogDomain 序列")
        if isinstance(self.topics, (str, bytes)) or not isinstance(self.topics, Iterable):
            raise InvalidInputError("topics 必须为 CatalogTopic 序列")
        doms = tuple(self.domains)
        tops = tuple(self.topics)
        if any(not isinstance(d, CatalogDomain) for d in doms):
            raise InvalidInputError("domains 元素必须为 CatalogDomain")
        if any(not isinstance(t, CatalogTopic) for t in tops):
            raise InvalidInputError("topics 元素必须为 CatalogTopic")
        unassigned = check_unique_ids(self.unassigned_ids, "unassigned_ids")
        created = check_utc_datetime(self.created_at, "created_at", allow_none=False)
        assert created is not None

        if len({d.domain_id for d in doms}) != len(doms) or len({t.topic_id for t in tops}) != len(tops):
            raise InvalidInputError("同层目录节点的 ID 不能重复")
        profile_domains = [d for d in doms if d.is_profile]
        if len(profile_domains) > 1 or any(d.name not in PROFILE_DOMAIN_NAMES.values() for d in profile_domains):
            raise InvalidInputError("画像领域最多只能有一个且须使用固定画像域名")

        topic_map = {t.topic_id: t for t in tops}
        for dom in doms:
            for tid in dom.topic_ids:
                top = topic_map.pop(tid, None)
                if top is None or top.domain_id != dom.domain_id or top.is_profile != dom.is_profile:
                    raise InvalidInputError("主题归属与领域不一致或被重复引用")
        if topic_map:
            raise InvalidInputError("存在未被任何领域引用的孤立主题")

        all_members = [*unassigned, *(mid for t in tops for mid in t.memory_ids)]
        if len(all_members) != len(set(all_members)):
            raise InvalidInputError("同一条记忆在目录快照中重复出现")

        object.__setattr__(self, "domains", doms)
        object.__setattr__(self, "topics", tops)
        object.__setattr__(self, "unassigned_ids", unassigned)
        object.__setattr__(self, "created_at", created)


@dataclass(frozen=True)
class CatalogWorkDomain:
    """目录整理期间的不可变工作领域节点。"""

    domain_id: str
    name: str
    is_profile: bool = False
    topic_ids: tuple[str, ...] = ()
    summary: str | None = None
    refresh: bool = False

    def __post_init__(self) -> None:
        check_nonblank_str(self.domain_id, "domain_id")
        check_nonblank_str(self.name, "name")
        check_bool(self.is_profile, "is_profile")
        tids = check_unique_ids(self.topic_ids, "topic_ids")
        summary = check_optional_str(self.summary, "summary", blank_to_none=True)
        check_bool(self.refresh, "refresh")
        object.__setattr__(self, "topic_ids", tids)
        object.__setattr__(self, "summary", summary)


@dataclass(frozen=True)
class CatalogWorkTopic:
    """目录整理期间的不可变工作主题节点。"""

    topic_id: str
    domain_id: str
    name: str
    is_profile: bool = False
    memory_ids: tuple[str, ...] = ()
    summary: str | None = None
    refresh: bool = False

    def __post_init__(self) -> None:
        check_nonblank_str(self.topic_id, "topic_id")
        check_nonblank_str(self.domain_id, "domain_id")
        check_nonblank_str(self.name, "name")
        check_bool(self.is_profile, "is_profile")
        mids = check_unique_ids(self.memory_ids, "memory_ids")
        summary = check_optional_str(self.summary, "summary", blank_to_none=True)
        check_bool(self.refresh, "refresh")
        object.__setattr__(self, "memory_ids", mids)
        object.__setattr__(self, "summary", summary)

    @property
    def size(self) -> int:
        return len(self.memory_ids)

    @property
    def allowed_merge_types(self) -> tuple[MemoryType, ...]:
        return (MemoryType.USER_PROFILE,) if self.is_profile else (MemoryType.FACT, MemoryType.EXPERIENCE)


@dataclass(frozen=True)
class CatalogWorkTree:
    """目录整理各阶段间传递的不可变工作树快照。"""

    baseline_snapshot_id: str | None = None
    domains: tuple[CatalogWorkDomain, ...] = ()
    topics: tuple[CatalogWorkTopic, ...] = ()
    new_topic_ids: frozenset[str] = field(default_factory=frozenset)
    grown_topic_ids: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        bsid = check_optional_str(self.baseline_snapshot_id, "baseline_snapshot_id", blank_to_none=True)
        if isinstance(self.domains, (str, bytes)) or not isinstance(self.domains, Iterable):
            raise InvalidInputError("domains 必须为 CatalogWorkDomain 序列")
        if isinstance(self.topics, (str, bytes)) or not isinstance(self.topics, Iterable):
            raise InvalidInputError("topics 必须为 CatalogWorkTopic 序列")
        doms = tuple(self.domains)
        tops = tuple(self.topics)
        if any(not isinstance(d, CatalogWorkDomain) for d in doms):
            raise InvalidInputError("domains 元素必须为 CatalogWorkDomain")
        if any(not isinstance(t, CatalogWorkTopic) for t in tops):
            raise InvalidInputError("topics 元素必须为 CatalogWorkTopic")
        new_ids = frozenset(check_unique_ids(self.new_topic_ids, "new_topic_ids", deduplicate=True))
        grown_ids = frozenset(check_unique_ids(self.grown_topic_ids, "grown_topic_ids", deduplicate=True))

        object.__setattr__(self, "baseline_snapshot_id", bsid)
        object.__setattr__(self, "domains", doms)
        object.__setattr__(self, "topics", tops)
        object.__setattr__(self, "new_topic_ids", new_ids)
        object.__setattr__(self, "grown_topic_ids", grown_ids)

    @classmethod
    def from_snapshot(
        cls,
        snapshot: CatalogSnapshot | None,
        *,
        removed_ids: Iterable[str] = (),
    ) -> CatalogWorkTree:
        """从已发布基线快照构造工作树并剔除失效成员。"""
        if snapshot is None:
            return cls()
        removed = set(removed_ids)
        doms = tuple(
            CatalogWorkDomain(
                domain_id=d.domain_id,
                name=d.name,
                is_profile=d.is_profile,
                topic_ids=d.topic_ids,
                summary=d.summary,
                refresh=False,
            )
            for d in snapshot.domains
        )
        tops: list[CatalogWorkTopic] = []
        for top in snapshot.topics:
            kept = tuple(mid for mid in top.memory_ids if mid not in removed)
            tops.append(
                CatalogWorkTopic(
                    topic_id=top.topic_id,
                    domain_id=top.domain_id,
                    name=top.name,
                    is_profile=top.is_profile,
                    memory_ids=kept,
                    summary=top.summary,
                    refresh=len(kept) != len(top.memory_ids),
                )
            )
        return cls(
            baseline_snapshot_id=snapshot.snapshot_id,
            domains=doms,
            topics=tuple(tops),
        )


@dataclass(frozen=True)
class CompactCommitResult:
    """宿主执行超限主题阶段 1 合并落盘后的回调返回结果。"""

    added_records: tuple[MemoryInput, ...]
    removed_ids: tuple[str, ...]
    added_vectors: Mapping[str, Sequence[float]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if isinstance(self.added_records, (str, bytes)) or not isinstance(self.added_records, Iterable):
            raise InvalidInputError("added_records 必须为 MemoryInput 序列")
        added = tuple(self.added_records)
        if any(not isinstance(rec, MemoryInput) for rec in added):
            raise InvalidInputError("added_records 元素必须为 MemoryInput")
        removed = check_unique_ids(self.removed_ids, "removed_ids", deduplicate=True)
        if not isinstance(self.added_vectors, Mapping):
            raise InvalidInputError("added_vectors 必须为映射")
        object.__setattr__(self, "added_records", added)
        object.__setattr__(self, "removed_ids", removed)


@dataclass(frozen=True)
class CatalogSnapshotResult:
    """目录一站式更新与快照定稿结果（无实质变化时复用基线快照且 changed=False）。"""

    snapshot: CatalogSnapshot
    changed: bool
    rendered_summary: str = ""
    compacted_topic_ids: tuple[str, ...] = ()
    split_topic_ids: tuple[str, ...] = ()
    unassigned_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.snapshot, CatalogSnapshot):
            raise InvalidInputError("snapshot 必须为 CatalogSnapshot")
        check_bool(self.changed, "changed")
        if type(self.rendered_summary) is not str:
            raise InvalidInputError("rendered_summary 必须为字符串")
        compacted = check_unique_ids(self.compacted_topic_ids, "compacted_topic_ids", deduplicate=True)
        split_ids = check_unique_ids(self.split_topic_ids, "split_topic_ids", deduplicate=True)
        unassigned = check_unique_ids(self.unassigned_ids, "unassigned_ids", deduplicate=True)
        object.__setattr__(self, "compacted_topic_ids", compacted)
        object.__setattr__(self, "split_topic_ids", split_ids)
        object.__setattr__(self, "unassigned_ids", unassigned)
