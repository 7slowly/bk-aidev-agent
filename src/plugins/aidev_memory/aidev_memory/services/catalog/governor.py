"""超限二级主题「先压后拆」闭环治理：按周压缩（含 source 与 derived）、1->2..N FPS 拆分、fixed 重分配、原子回滚与递归。"""

from __future__ import annotations

import math
import re
from collections import deque
from collections.abc import Callable, Sequence
from datetime import datetime
from functools import partial
from typing import Any
from uuid import uuid4

from .clustering import (
    chunk_cluster_by_week,
    cluster_catalog_batches,
    ensure_unit_vectors,
    sample_topic_members,
)
from .planner import _MutableTopic, _MutableTree, plan_batch
from .prompts import CATALOG_SPLIT_TOPIC_PROMPTS, SOURCE_MEMORY_MERGE_PROMPTS
from .summary import fit_summary_payload
from ...enums import CatalogMode, MemoryType, PromptName
from ...exceptions import InvalidInputError, MemorySDKError, PromptValidationError
from ...packages.prompting import invoke_prompt, normalize_catalog_name, require_object, require_soft_string
from ...packages.source_merge import merge_source_records
from ...packages.vectors import dbscan_cosine, normalize
from ...protocols.catalog import CompactCommitResult
from ...protocols.config import AlgorithmConfig
from ...protocols.llm import EmbedInvoker, LLMInvoker, RuntimeHooks
from ...protocols.memory import MemoryInput, MergedSourceDraft

_TOPIC_SPLIT_MIN_EXPECTED_SIZE = 10
_TOPIC_SPLIT_MAX_SUBTOPICS = 6
_TOPIC_SPLIT_MAX_DEPTH = 2
_TOPIC_COMPACT_DETAILS_SKIP_RATIO = 0.6

_SPLIT_HARD_CONNECTOR_RE = re.compile(r"(?:[、&/]|(?:\s+-\s+)|(?:\band\b))", re.IGNORECASE)
_SPLIT_ZH_CONJUNCTION_RE = re.compile(r"[\u4e00-\u9fff][与和及][\u4e00-\u9fff]")
_SPLIT_ZH_SAFE_WORDS = (
    "参与",
    "赋予",
    "给予",
    "授予",
    "平和",
    "温和",
    "亲和",
    "和谐",
    "总和",
    "求和",
    "饱和",
    "中和",
    "融合",
    "及格",
    "普及",
    "涉及",
    "触及",
    "及时",
    "提及",
    "波及",
)


def has_forbidden_split_connector(name: str) -> bool:
    """拦截将两类概念拼盘的连接符或并列连词，保留常规词内字样与英文复合词连字符。"""
    if _SPLIT_HARD_CONNECTOR_RE.search(name):
        return True
    cleaned = name
    for safe in _SPLIT_ZH_SAFE_WORDS:
        cleaned = cleaned.replace(safe, "")
    return bool(_SPLIT_ZH_CONJUNCTION_RE.search(cleaned))


def _validate_split_topic(
    value: object,
    *,
    sibling_norm_names: set[str],
    parent_norm_name: str,
    max_subtopics: int,
    config: AlgorithmConfig,
) -> dict[str, Any]:
    obj = require_object(value, ("split",), ("topics",))
    split = obj["split"]
    if type(split) is not bool:
        raise PromptValidationError("split 必须为布尔值")
    if not split:
        return {"split": False}
    raw_topics = obj.get("topics")
    if type(raw_topics) is not list:
        raise PromptValidationError("split 为 true 时 topics 必须为 JSON 数组")
    if len(raw_topics) < 2 or len(raw_topics) > max_subtopics:
        raise PromptValidationError(f"topics 数量必须介于 2 与 {max_subtopics} 之间")

    topics: list[dict[str, str]] = []
    seen_norms: set[str] = set()
    for raw_spec in raw_topics:
        spec = require_object(raw_spec, ("name", "summary"))
        name = require_soft_string(spec["name"], config.catalog_name_max_chars, config, short=True)
        summary = require_soft_string(spec["summary"], config.catalog_summary_max_chars, config)
        if has_forbidden_split_connector(name):
            raise PromptValidationError("拆分子主题名称禁止使用并列连词或拼盘连接符")
        norm = normalize_catalog_name(name)
        if norm in seen_norms:
            raise PromptValidationError("拆分子主题名称不能重复")
        if norm in sibling_norm_names:
            raise PromptValidationError("拆分子主题名称不能与同域已有兄弟主题重名")
        if parent_norm_name and norm == parent_norm_name:
            raise PromptValidationError("拆分子主题名称不能重复父领域名称")
        seen_norms.add(norm)
        topics.append({"name": name, "summary": summary})
    return {"split": True, "topics": topics}


def _compact_topic(
    tid: str,
    topic: _MutableTopic,
    is_profile: bool,
    records: dict[str, MemoryInput],
    unit_vecs: dict[str, list[float]],
    expected_active: set[str],
    llm: LLMInvoker,
    config: AlgorithmConfig,
    *,
    embed: EmbedInvoker | None,
    on_compact_merge: Callable[[str, Sequence[MergedSourceDraft]], CompactCommitResult],
    now: datetime | None,
    hooks: RuntimeHooks | None,
) -> bool:
    """阶段 1：对超限主题内高相似活跃记忆（含 source 与 derived）按自然周分批合并，跳过超长明细汇总项。"""
    details_skip_chars = int(config.fact_details_max_chars * _TOPIC_COMPACT_DETAILS_SKIP_RATIO)
    allowed_merge_types = (MemoryType.USER_PROFILE,) if is_profile else (MemoryType.FACT, MemoryType.EXPERIENCE)
    candidates = [
        records[mid]
        for mid in topic.memory_ids
        if mid in records and len(records[mid].details or "") <= details_skip_chars
    ]
    if len(candidates) < 2:
        return False

    fatal_types = hooks.fatal_exceptions if hooks is not None else ()
    cand_vecs = ensure_unit_vectors(candidates, unit_vecs, embed)
    unit_vecs.update(cand_vecs)
    valid_ids = sorted(cand_vecs)
    if len(valid_ids) < 2:
        return False

    clusters, _ = dbscan_cosine(
        cand_vecs,
        config.catalog_topic_merge_sim,
        min_samples=2,
        ids=valid_ids,
    )
    changed = False
    for cluster in sorted(clusters, key=lambda ids: (-len(ids), ids[0])):
        for batch_ids in chunk_cluster_by_week(cluster, records, config.catalog_topic_merge_batch_size):
            active_batch = [(mid, records[mid]) for mid in batch_ids if mid in records]
            if len(active_batch) < 2:
                continue
            try:
                drafts = merge_source_records(
                    active_batch,
                    llm,
                    SOURCE_MEMORY_MERGE_PROMPTS,
                    config,
                    target_type=None,
                    allowed_types=allowed_merge_types,
                    now=now,
                    hooks=hooks,
                )
            except MemorySDKError as exc:
                if fatal_types and isinstance(exc, fatal_types):
                    raise
                continue
            if not drafts:
                continue

            commit = on_compact_merge(tid, tuple(drafts))
            if not isinstance(commit, CompactCommitResult):
                raise InvalidInputError("on_compact_merge 回调必须返回 CompactCommitResult")
            if not commit.removed_ids and not commit.added_records:
                continue

            removed_set = set(commit.removed_ids)
            for mid in removed_set:
                records.pop(mid, None)
                unit_vecs.pop(mid, None)
            for added_rec in commit.added_records:
                records[added_rec.memory_id] = added_rec
            for added_id, raw_vec in commit.added_vectors.items():
                norm = normalize(raw_vec)
                if norm is not None:
                    unit_vecs[added_id] = norm

            created_ids = [rec.memory_id for rec in commit.added_records]
            kept = [mid for mid in topic.memory_ids if mid not in removed_set]
            kept_set = set(kept)
            kept.extend(mid for mid in created_ids if mid not in kept_set)
            topic.memory_ids = kept
            topic.refresh = True
            expected_active.difference_update(removed_set)
            expected_active.update(created_ids)
            changed = True
    return changed


def _split_topic(
    tree: _MutableTree,
    tid: str,
    records: dict[str, MemoryInput],
    unit_vecs: dict[str, list[float]],
    llm: LLMInvoker,
    config: AlgorithmConfig,
    *,
    embed: EmbedInvoker | None,
    hooks: RuntimeHooks | None,
) -> list[str]:
    """阶段 2：1->2..N FPS 抽样提案拆分 + 临时子主题 fixed 锁定重分配 + 异常/遗漏整主题原子回滚。"""
    topic = tree.topics.get(tid)
    if topic is None:
        return []
    domain = tree.domains[topic.domain_id]
    total_count = len(topic.memory_ids)
    threshold = config.catalog_topic_compact_threshold

    if domain.is_profile:
        hard_cap = min(total_count // _TOPIC_SPLIT_MIN_EXPECTED_SIZE, _TOPIC_SPLIT_MAX_SUBTOPICS)
    else:
        remaining_slots = config.catalog_domain_max_topics - len(domain.topic_ids)
        if remaining_slots <= 0:
            return []
        hard_cap = min(
            remaining_slots + 1,
            total_count // _TOPIC_SPLIT_MIN_EXPECTED_SIZE,
            _TOPIC_SPLIT_MAX_SUBTOPICS,
        )
    if hard_cap < 2:
        return []

    target_min_subtopics = min(hard_cap, max(2, math.ceil(total_count / max(1, threshold))))
    max_subtopics = min(hard_cap, target_min_subtopics + 1)

    sibling_names = [
        tree.topics[other_tid].name for other_tid in domain.topic_ids if other_tid != tid and other_tid in tree.topics
    ]
    sibling_norm_names = {normalize_catalog_name(name) for name in sibling_names}
    domain_name = config.profile_domain_name if domain.is_profile else domain.name
    parent_norm_name = normalize_catalog_name(domain_name)

    member_records = [records[mid] for mid in topic.memory_ids if mid in records]
    member_vecs = ensure_unit_vectors(member_records, unit_vecs, embed)
    unit_vecs.update(member_vecs)

    header = {
        "domain_name": domain_name,
        "is_profile": domain.is_profile,
        "topic_name": topic.name,
        "topic_summary": topic.summary or "",
        "total_count": total_count,
        "threshold": threshold,
        "target_min_subtopics": target_min_subtopics,
        "max_subtopics": max_subtopics,
        "sibling_names": sibling_names,
    }
    payload = fit_summary_payload(
        PromptName.CATALOG_SPLIT_TOPIC,
        header,
        "samples",
        sample_topic_members(topic.memory_ids, records, vectors=member_vecs),
        config.catalog_prompt_max_bytes,
        config.prompt_language.value,
    )
    if payload is None:
        return []

    fatal_types = hooks.fatal_exceptions if hooks is not None else ()
    try:
        decision = invoke_prompt(
            llm,
            PromptName.CATALOG_SPLIT_TOPIC,
            CATALOG_SPLIT_TOPIC_PROMPTS,
            payload,
            config,
            validator=partial(
                _validate_split_topic,
                sibling_norm_names=sibling_norm_names,
                parent_norm_name=parent_norm_name,
                max_subtopics=max_subtopics,
                config=config,
            ),
            hooks=hooks,
            max_payload_bytes=config.catalog_prompt_max_bytes,
        )
    except MemorySDKError as exc:
        if fatal_types and isinstance(exc, fatal_types):
            raise
        return []

    if not decision["split"]:
        return []

    orig_topic_ids = list(domain.topic_ids)
    orig_domain_refresh = domain.refresh
    orig_was_new = tid in tree.new_topics
    orig_new_vec = tree.new_topic_vectors.get(tid)
    orig_was_grown = tid in tree.grown_topics
    orig_topic_obj = tree.topics.pop(tid)
    tree.new_topics.discard(tid)
    tree.new_topic_vectors.pop(tid, None)
    tree.grown_topics.discard(tid)

    new_tids: list[str] = []
    for spec in decision["topics"]:
        new_tid = uuid4().hex
        tree.topics[new_tid] = _MutableTopic(
            domain_id=orig_topic_obj.domain_id,
            memory_ids=[],
            name=spec["name"],
            summary=spec["summary"],
            refresh=False,
        )
        new_tids.append(new_tid)
    pos = orig_topic_ids.index(tid)
    domain.topic_ids = [*orig_topic_ids[:pos], *new_tids, *orig_topic_ids[pos + 1 :]]

    def _rollback_split() -> list[str]:
        domain.topic_ids = orig_topic_ids
        domain.refresh = orig_domain_refresh
        for new_tid in new_tids:
            tree.topics.pop(new_tid, None)
            tree.new_topics.discard(new_tid)
            tree.new_topic_vectors.pop(new_tid, None)
            tree.grown_topics.discard(new_tid)
        tree.topics[tid] = orig_topic_obj
        if orig_was_new:
            tree.new_topics.add(tid)
        if orig_new_vec is not None:
            tree.new_topic_vectors[tid] = orig_new_vec
        if orig_was_grown:
            tree.grown_topics.add(tid)
        return []

    pool = "profile" if domain.is_profile else "ordinary"
    scoped_set = set(new_tids)
    split_unassigned: set[str] = set()
    try:
        reassign_batches = cluster_catalog_batches(member_records, member_vecs, config)
        for batch in reassign_batches:
            split_unassigned.update(
                plan_batch(
                    tree,
                    batch,
                    records,
                    llm,
                    config,
                    pool=pool,
                    scoped_domain_id=orig_topic_obj.domain_id,
                    scoped_topic_ids=scoped_set,
                    allow_new_nodes=False,
                    vectors=member_vecs,
                    embed=embed,
                    hooks=hooks,
                )
            )
    except MemorySDKError as exc:
        if fatal_types and isinstance(exc, fatal_types):
            raise
        return _rollback_split()

    if split_unassigned:
        return _rollback_split()

    active_new_tids: list[str] = []
    for new_tid in new_tids:
        child = tree.topics.get(new_tid)
        if child is None or not child.memory_ids:
            tree.topics.pop(new_tid, None)
            tree.new_topics.discard(new_tid)
            tree.new_topic_vectors.pop(new_tid, None)
            tree.grown_topics.discard(new_tid)
        else:
            child.refresh = False
            active_new_tids.append(new_tid)
    if not active_new_tids:
        return _rollback_split()

    domain.topic_ids = [*orig_topic_ids[:pos], *active_new_tids, *orig_topic_ids[pos + 1 :]]
    domain.refresh = True
    tree.new_topics.update(active_new_tids)
    return active_new_tids


def govern_topics(
    tree: _MutableTree,
    records: dict[str, MemoryInput],
    unit_vecs: dict[str, list[float]],
    expected_active: set[str],
    llm: LLMInvoker,
    config: AlgorithmConfig,
    *,
    mode: CatalogMode,
    embed: EmbedInvoker | None = None,
    on_compact_merge: Callable[[str, Sequence[MergedSourceDraft]], CompactCommitResult] | None = None,
    enable_compact: bool = True,
    enable_split: bool = True,
    now: datetime | None = None,
    hooks: RuntimeHooks | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """执行队列式超限主题先压后拆治理（最大递归深度 2，单主题异常隔离不丢整棵目录）。"""
    if not config.catalog_topic_govern_enabled or (not enable_compact and not enable_split):
        return (), ()

    threshold = config.catalog_topic_compact_threshold
    fatal_types = hooks.fatal_exceptions if hooks is not None else ()
    queue: deque[tuple[str, int]] = deque()
    for tid in list(tree.topics):
        topic = tree.topics.get(tid)
        if topic is None or len(topic.memory_ids) <= threshold:
            continue
        if mode == CatalogMode.INCREMENTAL and tid not in tree.grown_topics:
            continue
        queue.append((tid, 0))

    compacted_ids: list[str] = []
    split_ids: list[str] = []

    while queue:
        tid, depth = queue.popleft()
        topic = tree.topics.get(tid)
        if topic is None or len(topic.memory_ids) <= threshold:
            continue
        try:
            dead = [mid for mid in topic.memory_ids if mid not in records]
            if dead:
                dead_set = set(dead)
                topic.memory_ids = [mid for mid in topic.memory_ids if mid not in dead_set]
                expected_active.difference_update(dead_set)
                topic.refresh = True
            if len(topic.memory_ids) <= threshold:
                continue

            if depth == 0 and enable_compact and on_compact_merge is not None:
                is_profile = tree.domains[topic.domain_id].is_profile
                if _compact_topic(
                    tid,
                    topic,
                    is_profile,
                    records,
                    unit_vecs,
                    expected_active,
                    llm,
                    config,
                    embed=embed,
                    on_compact_merge=on_compact_merge,
                    now=now,
                    hooks=hooks,
                ):
                    compacted_ids.append(tid)

            if len(topic.memory_ids) <= threshold or not enable_split:
                continue

            active_new_tids = _split_topic(
                tree,
                tid,
                records,
                unit_vecs,
                llm,
                config,
                embed=embed,
                hooks=hooks,
            )
            if active_new_tids:
                split_ids.append(tid)
            if len(active_new_tids) >= 2 and depth + 1 < _TOPIC_SPLIT_MAX_DEPTH:
                for child_tid in active_new_tids:
                    child = tree.topics.get(child_tid)
                    if child is not None and len(child.memory_ids) > threshold:
                        queue.append((child_tid, depth + 1))
        except MemorySDKError as exc:
            if fatal_types and isinstance(exc, fatal_types):
                raise
            continue

    return tuple(dict.fromkeys(compacted_ids)), tuple(dict.fromkeys(split_ids))
