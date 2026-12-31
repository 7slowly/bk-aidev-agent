"""同域两阶段余弦 DBSCAN 聚类与跨域经验行为碰撞图连通分量构建。"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence

from ...enums import DeriveMode, MemoryType
from ...packages.vectors import (
    centroid,
    dbscan_cosine,
    deduplicate,
    dot,
    has_cross_pair,
    rank_by_centroid,
    similarity_rows,
    unit_vectors,
)
from ...protocols.config import AlgorithmConfig
from ...protocols.derivation import DreamSourceGroup
from ...protocols.memory import MemoryInput


def cluster_in_domain(
    seed_ids: Sequence[str],
    records_by_id: Mapping[str, MemoryInput],
    content_vectors: Mapping[str, Sequence[float]],
    config: AlgorithmConfig,
    *,
    min_sources: int,
) -> list[DreamSourceGroup]:
    """同域聚类：两阶段余弦 DBSCAN（粗聚 0.55 + 超 12 条大簇细分 0.65）+ 0.92 簇内近重复折叠 + 组容量封顶。"""
    pool_vecs = unit_vectors(content_vectors, sorted(records_by_id))
    valid_seeds = sorted(sid for sid in set(seed_ids) if sid in records_by_id and sid in pool_vecs)
    pool_ids = sorted(pool_vecs)
    if not valid_seeds or len(pool_ids) < min_sources:
        return []

    coarse_clusters, _ = dbscan_cosine(
        pool_vecs,
        config.dream_in_domain_sim_threshold,
        config.dream_in_domain_min_samples,
        ids=pool_ids,
    )

    refined_clusters: list[list[str]] = []
    for cluster in coarse_clusters:
        if len(cluster) > config.dream_in_domain_refine_min_size:
            sub_clusters, noise = dbscan_cosine(
                pool_vecs,
                config.dream_in_domain_refine_sim_threshold,
                config.dream_in_domain_min_samples,
                ids=cluster,
            )
            if sub_clusters:
                valid_centers = [
                    (idx, center)
                    for idx, sub in enumerate(sub_clusters)
                    if (center := centroid(sub, pool_vecs)) is not None
                ]
                if noise and valid_centers:
                    center_rows = [center for _, center in valid_centers]
                    for mid, sim_row in zip(noise, similarity_rows(noise, pool_vecs, center_rows), strict=True):
                        best_idx: int | None = None
                        best_sim = config.dream_in_domain_sim_threshold
                        for col_idx, (sub_idx, _) in enumerate(valid_centers):
                            sim = float(sim_row[col_idx])
                            if sim >= best_sim:
                                best_sim = sim
                                best_idx = sub_idx
                        if best_idx is not None:
                            sub_clusters[best_idx].append(mid)
                refined_clusters.extend(sub_clusters)
            else:
                refined_clusters.append(cluster)
        else:
            refined_clusters.append(cluster)

    seed_set = set(valid_seeds)
    groups: list[DreamSourceGroup] = []
    seen: set[frozenset[str]] = set()
    for cluster in refined_clusters:
        if not seed_set.intersection(cluster):
            continue
        ranked = rank_by_centroid(cluster, pool_vecs, seed_set)
        deduped = deduplicate(ranked, pool_vecs, config.dream_in_domain_dedup_sim_threshold)
        if len(deduped) > config.dream_in_domain_max_group_size:
            capped = rank_by_centroid(deduped, pool_vecs, seed_set)[: config.dream_in_domain_max_group_size]
        else:
            capped = deduped
        if len(capped) < min_sources or not seed_set.intersection(capped):
            continue
        cluster_key = frozenset(capped)
        if cluster_key in seen:
            continue
        seen.add(cluster_key)
        groups.append(
            DreamSourceGroup(
                derive_mode=DeriveMode.IN_DOMAIN,
                target_types=(MemoryType.USER_PROFILE, MemoryType.EXPERIENCE),
                sources=tuple(sorted(capped)),
            )
        )
    return groups


def cluster_cross_domain(
    seed_ids: Sequence[str],
    records_by_id: Mapping[str, MemoryInput],
    content_vectors: Mapping[str, Sequence[float]],
    behavior_vectors: Mapping[str, Sequence[float]],
    config: AlgorithmConfig,
    *,
    cross_seed_neighbors: Mapping[str, Sequence[str]] | None = None,
    min_sources: int,
) -> list[DreamSourceGroup]:
    """跨域聚类：围绕经验种子构建「高行为相似（> 0.70）+ 低正文相似（< 0.60）」无向碰撞图并提取连通分量。"""
    exp_ids = sorted(mid for mid, rec in records_by_id.items() if rec.memory_type == MemoryType.EXPERIENCE)
    if len(exp_ids) < min_sources:
        return []

    b_vecs = unit_vectors(behavior_vectors, exp_ids)
    c_vecs = unit_vectors(content_vectors, exp_ids)
    ready_exp_set = set(b_vecs) & set(c_vecs)
    exp_seeds = sorted(sid for sid in set(seed_ids) if sid in ready_exp_set)
    if not exp_seeds or len(ready_exp_set) < min_sources:
        return []

    edges: dict[str, set[str]] = defaultdict(set)
    for seed in exp_seeds:
        if cross_seed_neighbors is not None:
            raw_neighbors = cross_seed_neighbors.get(seed, ())
            candidates = [nid for nid in dict.fromkeys(raw_neighbors) if nid != seed and nid in ready_exp_set][
                : config.dream_cross_ann_top_k
            ]
        else:
            candidates = [nid for nid in sorted(ready_exp_set) if nid != seed]

        for neighbor in candidates:
            if has_cross_pair(
                seed,
                neighbor,
                b_vecs,
                c_vecs,
                min_behavior_sim=config.dream_cross_behavior_min_sim,
                max_content_sim=config.dream_cross_content_max_sim,
            ):
                edges[seed].add(neighbor)
                edges[neighbor].add(seed)

    groups: list[DreamSourceGroup] = []
    visited: set[str] = set()
    for seed in sorted(set(exp_seeds) & edges.keys()):
        if seed in visited:
            continue
        component: set[str] = set()
        stack = [seed]
        while stack:
            mid = stack.pop()
            if mid not in component:
                component.add(mid)
                stack.extend(edges[mid] - component)
        visited.update(component)
        neighbors = sorted(
            component - {seed},
            key=lambda m: (-round(dot(b_vecs[seed], b_vecs[m]), 12), m),
        )
        sources = (seed, *neighbors[: config.dream_cross_domain_max_group_size - 1])
        if len(sources) >= min_sources:
            groups.append(
                DreamSourceGroup(
                    derive_mode=DeriveMode.CROSS_DOMAIN,
                    target_types=(MemoryType.EXPERIENCE,),
                    sources=sources,
                )
            )
    return groups
