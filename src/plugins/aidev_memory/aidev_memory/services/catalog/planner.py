"""目录工作树内部状态机、滚动分批归属规划、fixed 锁定重分配与失败拆单重放。"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from typing import Any
from uuid import uuid4

from .prompts import CATALOG_UPDATE_PLAN_PROMPTS
from .summary import catalog_entry, payload_bytes, summarize_node
from ...enums import MemoryType, PromptName
from ...exceptions import CatalogCoverageError, InvalidInputError, MemorySDKError, UpstreamCallError
from ...packages.byte_budget import truncate_utf8, utf8_bytes
from ...packages.prompting import (
    PartialCatalogPlan,
    build_short_handles,
    format_catalog_tree,
    invoke_prompt,
    normalize_catalog_name,
    validate_catalog_plan,
)
from ...packages.vectors import normalize, similarity_rows
from ...protocols.catalog import (
    CatalogDomain,
    CatalogSnapshot,
    CatalogTopic,
    CatalogWorkDomain,
    CatalogWorkTopic,
    CatalogWorkTree,
)
from ...protocols.config import AlgorithmConfig
from ...protocols.llm import EmbedInvoker, LLMInvoker, RuntimeHooks
from ...protocols.memory import MemoryInput


class _PlanBudgetExceeded(Exception):
    """单批完整记忆加最小目录骨架超出 catalog_plan_max_prompt_bytes，需对半拆分批次。"""


@dataclass
class _MutableTopic:
    domain_id: str
    memory_ids: list[str]
    name: str
    summary: str | None = None
    refresh: bool = False


@dataclass
class _MutableDomain:
    is_profile: bool
    name: str
    topic_ids: list[str] = field(default_factory=list)
    summary: str | None = None
    refresh: bool = False


class _MutableTree:
    """单次目录阶段执行内的可变工作树，阶段边界与不可变 CatalogWorkTree 双向无损转换。"""

    def __init__(self, baseline_snapshot_id: str | None = None) -> None:
        self.baseline_snapshot_id = baseline_snapshot_id
        self.domains: dict[str, _MutableDomain] = {}
        self.topics: dict[str, _MutableTopic] = {}
        self.new_topics: set[str] = set()
        self.grown_topics: set[str] = set()
        self.new_topic_vectors: dict[str, list[float]] = {}

    @classmethod
    def from_work_tree(cls, tree: CatalogWorkTree) -> _MutableTree:
        work_tree = cls(baseline_snapshot_id=tree.baseline_snapshot_id)
        for dom in tree.domains:
            work_tree.domains[dom.domain_id] = _MutableDomain(
                is_profile=dom.is_profile,
                name=dom.name,
                topic_ids=list(dom.topic_ids),
                summary=dom.summary,
                refresh=dom.refresh,
            )
        for top in tree.topics:
            if top.domain_id not in work_tree.domains:
                raise InvalidInputError(f"工作树主题 {top.topic_id!r} 引用了不存在的领域 {top.domain_id!r}")
            work_tree.topics[top.topic_id] = _MutableTopic(
                domain_id=top.domain_id,
                memory_ids=list(top.memory_ids),
                name=top.name,
                summary=top.summary,
                refresh=top.refresh,
            )
        work_tree.new_topics = set(tree.new_topic_ids) & work_tree.topics.keys()
        work_tree.grown_topics = set(tree.grown_topic_ids) & work_tree.topics.keys()
        return work_tree

    def to_work_tree(self) -> CatalogWorkTree:
        doms = tuple(
            CatalogWorkDomain(
                domain_id=did,
                name=dom.name,
                is_profile=dom.is_profile,
                topic_ids=tuple(tid for tid in dom.topic_ids if tid in self.topics),
                summary=dom.summary,
                refresh=dom.refresh,
            )
            for did, dom in self.domains.items()
        )
        tops = tuple(
            CatalogWorkTopic(
                topic_id=tid,
                domain_id=top.domain_id,
                name=top.name,
                is_profile=self.domains[top.domain_id].is_profile,
                memory_ids=tuple(top.memory_ids),
                summary=top.summary,
                refresh=top.refresh,
            )
            for tid, top in self.topics.items()
        )
        return CatalogWorkTree(
            baseline_snapshot_id=self.baseline_snapshot_id,
            domains=doms,
            topics=tops,
            new_topic_ids=frozenset(self.new_topics & self.topics.keys()),
            grown_topic_ids=frozenset(self.grown_topics & self.topics.keys()),
        )

    def ensure_profile_domain(self, config: AlgorithmConfig) -> str:
        for did, dom in self.domains.items():
            if dom.is_profile:
                return did
        did = uuid4().hex
        default_summary = config.text(
            "用户的身份、偏好和习惯。",
            "The user's identity, preferences, and habits.",
        )[: config.catalog_summary_max_chars]
        self.domains[did] = _MutableDomain(
            is_profile=True,
            name=config.profile_domain_name,
            topic_ids=[],
            summary=default_summary,
            refresh=True,
        )
        return did

    def outline(
        self,
        selected: Sequence[str] | set[str] | None = None,
        *,
        pool: str = "all",
        scoped_domain_id: str | None = None,
        scoped_topic_ids: set[str] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, str]]:
        if scoped_domain_id is not None:
            visible_dids = [scoped_domain_id] if scoped_domain_id in self.domains else []
        else:
            visible_dids = [
                did
                for did, dom in self.domains.items()
                if not (pool == "profile" and not dom.is_profile) and not (pool == "ordinary" and dom.is_profile)
            ]
        dom_real_to_short, dom_short_to_real = build_short_handles(visible_dids, "d")
        selected_set = set(selected) if selected is not None else None

        def _topic_visible(tid: str) -> bool:
            if tid not in self.topics:
                return False
            if scoped_topic_ids is not None and tid not in scoped_topic_ids:
                return False
            return selected_set is None or tid in selected_set

        visible_tids = [tid for did in visible_dids for tid in self.domains[did].topic_ids if _topic_visible(tid)]
        top_real_to_short, top_short_to_real = build_short_handles(visible_tids, "t")

        tree_nodes: list[dict[str, Any]] = []
        for did in visible_dids:
            dom = self.domains[did]
            children = [
                {
                    "topic_id": top_real_to_short[tid],
                    "name": self.topics[tid].name,
                    "summary": self.topics[tid].summary or "",
                }
                for tid in dom.topic_ids
                if _topic_visible(tid)
            ]
            tree_nodes.append(
                {
                    "domain_id": dom_real_to_short[did],
                    "name": dom.name,
                    "summary": dom.summary or "",
                    "is_profile": dom.is_profile,
                    "topics": children,
                }
            )
        return tree_nodes, dom_short_to_real, top_short_to_real

    def apply_assignments(
        self,
        assignments: Sequence[Mapping[str, Any]],
        records: Mapping[str, MemoryInput],
        config: AlgorithmConfig,
        *,
        dom_short_to_real: Mapping[str, str] | None = None,
        top_short_to_real: Mapping[str, str] | None = None,
    ) -> None:
        dom_handles = dom_short_to_real or {}
        top_handles = top_short_to_real or {}
        for item in assignments:
            memory_ids = list(item["memory_ids"])
            if not memory_ids:
                continue
            is_profile = records[memory_ids[0]].memory_type == MemoryType.USER_PROFILE
            dom_ref = str(item["domain"])
            top_ref = str(item["topic"])

            if is_profile:
                did = self.ensure_profile_domain(config)
            else:
                did: str | None = None
                if dom_ref in dom_handles:
                    cand_did = dom_handles[dom_ref]
                    if cand_did in self.domains and not self.domains[cand_did].is_profile:
                        did = cand_did
                if did is None:
                    norm_dom = normalize_catalog_name(dom_ref)
                    for existing_did, existing_dom in self.domains.items():
                        if not existing_dom.is_profile and normalize_catalog_name(existing_dom.name) == norm_dom:
                            did = existing_did
                            break
                if did is None:
                    did = uuid4().hex
                    self.domains[did] = _MutableDomain(
                        is_profile=False,
                        name=dom_ref,
                        topic_ids=[],
                        summary=None,
                        refresh=True,
                    )

            domain = self.domains[did]
            tid: str | None = None
            topic_name_candidate = top_ref
            if top_ref in top_handles:
                cand_tid = top_handles[top_ref]
                if cand_tid in self.topics:
                    if self.topics[cand_tid].domain_id == did:
                        tid = cand_tid
                    else:
                        topic_name_candidate = self.topics[cand_tid].name
            if tid is None:
                norm_top = normalize_catalog_name(topic_name_candidate)
                for existing_tid in domain.topic_ids:
                    if (
                        existing_tid in self.topics
                        and normalize_catalog_name(self.topics[existing_tid].name) == norm_top
                    ):
                        tid = existing_tid
                        break
            if tid is None:
                tid = uuid4().hex
                self.topics[tid] = _MutableTopic(
                    domain_id=did,
                    memory_ids=[],
                    name=topic_name_candidate,
                    summary=None,
                    refresh=True,
                )
                self.new_topics.add(tid)
                domain.topic_ids.append(tid)
                domain.refresh = True

            topic = self.topics[tid]
            existing_members = set(topic.memory_ids)
            added = [mid for mid in memory_ids if mid not in existing_members]
            if added:
                topic.memory_ids.extend(added)
                topic.refresh = True
                self.grown_topics.add(tid)

    def prune(self) -> None:
        for tid, topic in list(self.topics.items()):
            if not topic.memory_ids:
                domain = self.domains.get(topic.domain_id)
                if domain is not None and tid in domain.topic_ids:
                    domain.topic_ids.remove(tid)
                    domain.refresh = True
                del self.topics[tid]
                self.new_topics.discard(tid)
                self.grown_topics.discard(tid)
                self.new_topic_vectors.pop(tid, None)
        self.domains = {
            did: dom for did, dom in self.domains.items() if [tid for tid in dom.topic_ids if tid in self.topics]
        }
        for dom in self.domains.values():
            dom.topic_ids = [tid for tid in dom.topic_ids if tid in self.topics]

    def label_nodes(
        self,
        records: Mapping[str, MemoryInput],
        llm: LLMInvoker,
        config: AlgorithmConfig,
        *,
        only_new: bool = False,
        hooks: RuntimeHooks | None = None,
    ) -> None:
        for tid, topic in self.topics.items():
            if topic.summary is not None and (only_new or not topic.refresh):
                continue
            members = sorted(topic.memory_ids)
            missing = [mid for mid in members if mid not in records]
            if missing:
                raise InvalidInputError(f"刷新主题 {topic.name!r} 摘要时缺少成员记忆记录：{missing[:3]!r}")
            domain = self.domains[topic.domain_id]
            new_summary = summarize_node(
                "topic",
                topic.name,
                [catalog_entry(records[mid]) for mid in members],
                topic.summary,
                llm,
                config,
                hooks=hooks,
            )
            if new_summary != topic.summary:
                domain.refresh = True
                self.new_topic_vectors.pop(tid, None)
            topic.summary = new_summary
            topic.refresh = False

        for domain in self.domains.values():
            if domain.summary is not None and (only_new or not domain.refresh):
                continue
            children = [
                {
                    "topic_id": tid,
                    "name": self.topics[tid].name,
                    "summary": self.topics[tid].summary or "",
                }
                for tid in domain.topic_ids
                if tid in self.topics
            ]
            domain_name = config.profile_domain_name if domain.is_profile else domain.name
            domain.summary = summarize_node(
                "domain",
                domain_name,
                children,
                domain.summary,
                llm,
                config,
                fixed=domain.is_profile,
                hooks=hooks,
            )
            domain.refresh = False

    def build_snapshot(
        self,
        unassigned_ids: Sequence[str] | set[str],
        expected_active_ids: Sequence[str] | set[str],
        config: AlgorithmConfig,
    ) -> CatalogSnapshot:
        topics = tuple(
            CatalogTopic(
                topic_id=tid,
                domain_id=top.domain_id,
                name=top.name,
                summary=top.summary or "",
                memory_ids=tuple(sorted(top.memory_ids)),
                is_profile=self.domains[top.domain_id].is_profile,
            )
            for tid, top in self.topics.items()
        )
        domains = tuple(
            CatalogDomain(
                domain_id=did,
                name=config.profile_domain_name if dom.is_profile else dom.name,
                summary=dom.summary or "",
                topic_ids=tuple(dom.topic_ids),
                is_profile=dom.is_profile,
            )
            for did, dom in self.domains.items()
        )
        sorted_unassigned = tuple(sorted(set(unassigned_ids)))
        all_members = [*sorted_unassigned, *(mid for t in topics for mid in t.memory_ids)]
        expected_set = set(expected_active_ids)
        if len(all_members) != len(set(all_members)) or set(all_members) != expected_set:
            raise CatalogCoverageError("目录快照的主题成员与未归类成员未能无重无漏覆盖预期活跃记忆集合")

        return CatalogSnapshot(
            snapshot_id=uuid4().hex,
            domains=domains,
            topics=topics,
            unassigned_ids=sorted_unassigned,
            created_at=datetime.now(UTC),
        )


def _shorten_outline(nodes: Sequence[Mapping[str, Any]], field_bytes: int) -> list[dict[str, Any]]:
    def _shorten(text: str) -> str:
        return truncate_utf8(text, field_bytes) or text[:1]

    def _label(node: Mapping[str, Any]) -> dict[str, Any]:
        return {
            **node,
            "name": _shorten(str(node["name"])),
            "summary": _shorten(str(node["summary"])),
        }

    return [{**_label(d), "topics": [_label(t) for t in d["topics"]]} for d in nodes]


def _fit_outline(
    tree: _MutableTree,
    ranked: list[str],
    cap: int,
    language: str,
    *,
    pool: str = "all",
    scoped_domain_id: str | None = None,
    scoped_topic_ids: set[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, str]]:
    def _size(nodes: Sequence[Mapping[str, Any]]) -> int:
        return utf8_bytes(format_catalog_tree(nodes, language))

    ranked_copy = list(ranked)
    nodes, dom_map, top_map = tree.outline(
        ranked_copy,
        pool=pool,
        scoped_domain_id=scoped_domain_id,
        scoped_topic_ids=scoped_topic_ids,
    )
    if _size(nodes) <= cap:
        return nodes, dom_map, top_map
    while _size(_shorten_outline(nodes, 0)) > cap:
        if not ranked_copy:
            raise _PlanBudgetExceeded()
        ranked_copy.pop()
        nodes, dom_map, top_map = tree.outline(
            ranked_copy,
            pool=pool,
            scoped_domain_id=scoped_domain_id,
            scoped_topic_ids=scoped_topic_ids,
        )
    low, high = 0, cap
    while low < high:
        mid = (low + high + 1) // 2
        if _size(_shorten_outline(nodes, mid)) <= cap:
            low = mid
        else:
            high = mid - 1
    return _shorten_outline(nodes, low), dom_map, top_map


def _planning_context(
    tree: _MutableTree,
    batch: Sequence[MemoryInput],
    config: AlgorithmConfig,
    *,
    pool: str = "all",
    scoped_domain_id: str | None = None,
    scoped_topic_ids: set[str] | None = None,
    allow_new_nodes: bool = True,
    vectors: Mapping[str, Sequence[float]] | None = None,
    embed: EmbedInvoker | None = None,
    recall_candidate_topics: Callable[[CatalogWorkTree, Sequence[MemoryInput]], Sequence[str]] | None = None,
) -> tuple[dict[str, Any], dict[str, str], dict[str, str], dict[str, str]]:
    outline, dom_short_to_real, top_short_to_real = tree.outline(
        pool=pool,
        scoped_domain_id=scoped_domain_id,
        scoped_topic_ids=scoped_topic_ids,
    )
    mem_real_to_short, mem_short_to_real = build_short_handles([r.memory_id for r in batch], "m")
    language = config.prompt_language.value
    payload: dict[str, Any] = {
        "existing_catalog": outline,
        "new_memories": [catalog_entry(r, memory_id=mem_real_to_short[r.memory_id]) for r in batch],
    }
    if pool in ("profile", "ordinary"):
        payload["pool"] = pool
    if not allow_new_nodes:
        payload["catalog_state"] = "fixed"

    size = payload_bytes(PromptName.CATALOG_UPDATE_PLAN, payload, language)
    if size <= config.catalog_plan_max_prompt_bytes:
        return payload, mem_short_to_real, dom_short_to_real, top_short_to_real

    tree_budget = config.catalog_plan_max_prompt_bytes - size + utf8_bytes(format_catalog_tree(outline, language))
    empty_outline, _, _ = tree.outline(
        [],
        pool=pool,
        scoped_domain_id=scoped_domain_id,
        scoped_topic_ids=scoped_topic_ids,
    )
    skeleton = _shorten_outline(empty_outline, 0)
    if utf8_bytes(format_catalog_tree(skeleton, language)) > tree_budget:
        raise _PlanBudgetExceeded()

    limit = config.catalog_plan_candidate_topics
    allowed_topics = {
        tid
        for tid, topic in tree.topics.items()
        if (scoped_domain_id is None or topic.domain_id == scoped_domain_id)
        and (scoped_topic_ids is None or tid in scoped_topic_ids)
        and (pool == "all" or (tree.domains[topic.domain_id].is_profile == (pool == "profile")))
    }

    ranks: Counter[str] = Counter()
    if recall_candidate_topics is not None:
        recalled = recall_candidate_topics(tree.to_work_tree(), batch)
        for rank, tid in enumerate(dict.fromkeys(recalled), start=1):
            if tid in allowed_topics:
                ranks[tid] += 1.0 / rank

    pool_new_topics = sorted(tree.new_topics & allowed_topics)
    if pool_new_topics and embed is not None:
        missing = [t for t in pool_new_topics if t not in tree.new_topic_vectors]
        if missing:
            raw_t_vecs = embed([f"{tree.topics[t].name}\n{tree.topics[t].summary or ''}".strip() for t in missing])
            for tid, raw_vec in zip(missing, raw_t_vecs, strict=True):
                norm = normalize(raw_vec)
                if norm is not None:
                    tree.new_topic_vectors[tid] = norm
        ready_new_topics = [t for t in pool_new_topics if t in tree.new_topic_vectors]
        if ready_new_topics:
            query_vecs: dict[str, list[float]] = {}
            for rec in batch:
                if vectors and rec.memory_id in vectors:
                    norm = normalize(vectors[rec.memory_id])
                    if norm is not None:
                        query_vecs[rec.memory_id] = norm
            missing_q = [rec for rec in batch if rec.memory_id not in query_vecs]
            if missing_q:
                for rec, raw_q in zip(missing_q, embed([r.embed_text for r in missing_q]), strict=True):
                    norm = normalize(raw_q)
                    if norm is not None:
                        query_vecs[rec.memory_id] = norm
            q_ids = [rec.memory_id for rec in batch if rec.memory_id in query_vecs]
            target_vecs = [tree.new_topic_vectors[t] for t in ready_new_topics]
            for sim_row in similarity_rows(q_ids, query_vecs, target_vecs):
                scored = sorted(
                    ((float(sim_row[idx]), tid) for idx, tid in enumerate(ready_new_topics)),
                    key=lambda pair: (-pair[0], pair[1]),
                )
                for rank, (_, tid) in enumerate(scored[:limit], start=1):
                    ranks[tid] += 1.0 / rank

    if ranks:
        selected = sorted(ranks, key=lambda tid: (-ranks[tid], tid))[:limit]
    else:
        selected = sorted(allowed_topics, key=lambda tid: (-len(tree.topics[tid].memory_ids), tid))[:limit]

    fitted, dom_short_to_real, top_short_to_real = _fit_outline(
        tree,
        selected,
        tree_budget,
        language,
        pool=pool,
        scoped_domain_id=scoped_domain_id,
        scoped_topic_ids=scoped_topic_ids,
    )
    payload["existing_catalog"] = fitted
    return payload, mem_short_to_real, dom_short_to_real, top_short_to_real


def plan_batch(
    tree: _MutableTree,
    batch: Sequence[MemoryInput],
    records: Mapping[str, MemoryInput],
    llm: LLMInvoker,
    config: AlgorithmConfig,
    *,
    pool: str = "all",
    scoped_domain_id: str | None = None,
    scoped_topic_ids: set[str] | None = None,
    allow_new_nodes: bool = True,
    allow_single_retry: bool = True,
    vectors: Mapping[str, Sequence[float]] | None = None,
    embed: EmbedInvoker | None = None,
    recall_candidate_topics: Callable[[CatalogWorkTree, Sequence[MemoryInput]], Sequence[str]] | None = None,
    hooks: RuntimeHooks | None = None,
) -> set[str]:
    """规划单批待归类记忆：部分失败时先落位合法分组、刷新新节点摘要，再逐条拆单重放。"""
    pending = {r.memory_id: r for r in batch}
    if not pending:
        return set()

    mem_short_to_real: dict[str, str] = {}
    dom_short_to_real: dict[str, str] = {}
    top_short_to_real: dict[str, str] = {}
    first_duplicate_valid: list[dict[str, Any]] = []
    partial_failed = False
    fatal_types = hooks.fatal_exceptions if hooks is not None else ()
    single_dedup_ok = len(batch) == 1 and not allow_single_retry

    try:
        payload, mem_short_to_real, dom_short_to_real, top_short_to_real = _planning_context(
            tree,
            list(pending.values()),
            config,
            pool=pool,
            scoped_domain_id=scoped_domain_id,
            scoped_topic_ids=scoped_topic_ids,
            allow_new_nodes=allow_new_nodes,
            vectors=vectors,
            embed=embed,
            recall_candidate_topics=recall_candidate_topics,
        )
        out = invoke_prompt(
            llm,
            PromptName.CATALOG_UPDATE_PLAN,
            CATALOG_UPDATE_PLAN_PROMPTS,
            payload,
            config,
            max_payload_bytes=config.catalog_plan_max_prompt_bytes,
            validator=partial(
                validate_catalog_plan,
                payload=payload,
                config=config,
                allow_new_nodes=allow_new_nodes,
                allow_single_dedup_fallback=single_dedup_ok,
            ),
            hooks=hooks,
        )
        valid = out["assignments"]
    except _PlanBudgetExceeded:
        remaining = list(pending.values())
        if len(remaining) == 1:
            return set(pending)
        middle = len(remaining) // 2
        common_kwargs: dict[str, Any] = {
            "pool": pool,
            "scoped_domain_id": scoped_domain_id,
            "scoped_topic_ids": scoped_topic_ids,
            "allow_new_nodes": allow_new_nodes,
            "allow_single_retry": allow_single_retry,
            "vectors": vectors,
            "embed": embed,
            "recall_candidate_topics": recall_candidate_topics,
            "hooks": hooks,
        }
        unassigned = plan_batch(tree, remaining[:middle], records, llm, config, **common_kwargs)
        if allow_new_nodes:
            tree.label_nodes(records, llm, config, only_new=True, hooks=hooks)
        return unassigned | plan_batch(tree, remaining[middle:], records, llm, config, **common_kwargs)
    except UpstreamCallError as exc:
        if isinstance(exc.last_error, PartialCatalogPlan):
            valid = exc.last_error.valid
            first_duplicate_valid = exc.last_error.first_duplicate_valid
            partial_failed = True
        else:
            valid = []
    except PartialCatalogPlan as exc:
        valid = exc.valid
        first_duplicate_valid = exc.first_duplicate_valid
        partial_failed = True
    except MemorySDKError as exc:
        if fatal_types and isinstance(exc, fatal_types):
            raise
        valid = []

    def _apply_groups(groups: Sequence[Mapping[str, Any]]) -> None:
        resolved_assignments = [
            {
                "domain": item["domain"],
                "topic": item["topic"],
                "memory_ids": [
                    mem_short_to_real[h]
                    for h in item["memory_ids"]
                    if h in mem_short_to_real and mem_short_to_real[h] in pending
                ],
            }
            for item in groups
        ]
        resolved_assignments = [a for a in resolved_assignments if a["memory_ids"]]
        if not resolved_assignments:
            return
        tree.apply_assignments(
            resolved_assignments,
            records,
            config,
            dom_short_to_real=dom_short_to_real,
            top_short_to_real=top_short_to_real,
        )
        for item in resolved_assignments:
            for mid in item["memory_ids"]:
                pending.pop(mid, None)

    _apply_groups(valid)
    if not pending:
        return set()

    if partial_failed and len(batch) > 1 and allow_single_retry:
        if allow_new_nodes:
            tree.label_nodes(records, llm, config, only_new=True, hooks=hooks)
        remaining_unassigned: set[str] = set()
        for item in list(pending.values()):
            remaining_unassigned.update(
                plan_batch(
                    tree,
                    [item],
                    records,
                    llm,
                    config,
                    pool=pool,
                    scoped_domain_id=scoped_domain_id,
                    scoped_topic_ids=scoped_topic_ids,
                    allow_new_nodes=allow_new_nodes,
                    allow_single_retry=False,
                    vectors=vectors,
                    embed=embed,
                    recall_candidate_topics=recall_candidate_topics,
                    hooks=hooks,
                )
            )
        return remaining_unassigned

    if partial_failed and len(batch) == 1 and first_duplicate_valid:
        _apply_groups(first_duplicate_valid)

    return set(pending)
