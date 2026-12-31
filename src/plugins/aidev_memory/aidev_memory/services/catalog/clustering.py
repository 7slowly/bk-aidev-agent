"""目录分池聚类分批、超限主题按自然周合并分批与 FPS 向量多样性抽样。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from ...exceptions import InvalidInputError
from ...packages.vectors import (
    centroid,
    dbscan_cosine,
    dot,
    fps_select_ids,
    normalize,
    pairwise_rows,
    similarity_rows,
    unit_vectors,
)
from ...protocols.config import AlgorithmConfig
from ...protocols.llm import EmbedInvoker
from ...protocols.memory import MemoryInput

TOPIC_SPLIT_MAX_SAMPLES = 30
TOPIC_SPLIT_SAMPLE_MAX_CHARS = 180
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)


def ensure_unit_vectors(
    records: Sequence[MemoryInput],
    vectors: Mapping[str, Sequence[float]] | None,
    embed: EmbedInvoker | None,
) -> dict[str, list[float]]:
    """提取并单位化已有记忆向量；缺失且提供了 embed 回调时按需批量补算。"""
    by_id = {rec.memory_id: rec for rec in records}
    unit_map = unit_vectors(vectors, sorted(by_id))
    if embed is not None:
        if not callable(embed):
            raise InvalidInputError("embed 必须为可调用对象或 None")
        missing = [mid for mid in sorted(by_id) if mid not in unit_map]
        if missing:
            embedded = embed([by_id[mid].embed_text for mid in missing])
            for mid, raw_vec in zip(missing, embedded, strict=True):
                norm = normalize(raw_vec)
                if norm is not None:
                    unit_map[mid] = norm
    return unit_map


def cluster_catalog_batches(
    records_list: Sequence[MemoryInput],
    vectors: Mapping[str, Sequence[float]],
    config: AlgorithmConfig,
) -> list[list[MemoryInput]]:
    """对同池待归类记忆做无损余弦聚类分批：先大簇连续拆批建主干，后孤立点贪心近邻打包，零丢弃。"""
    batch_size = config.catalog_plan_batch_size
    if not records_list:
        return []
    if len(records_list) <= batch_size:
        return [list(records_list)]

    by_id = {row.memory_id: row for row in records_list}
    unit_map = unit_vectors(vectors, sorted(by_id))
    valid_ids = sorted(unit_map)
    no_vec_ids = [mid for mid in sorted(by_id) if mid not in unit_map]

    batches: list[list[MemoryInput]] = []
    if valid_ids:
        clusters, singletons = dbscan_cosine(
            unit_map,
            config.catalog_plan_cluster_sim_threshold,
            min_samples=2,
            ids=valid_ids,
        )
        for cluster in sorted(clusters, key=lambda ids: (-len(ids), ids[0])):
            center = centroid(cluster, unit_map)
            if center is not None and len(cluster) > 1:
                sim_iter = similarity_rows(cluster, unit_map, [center])
                score_map = {mid: float(row[0]) for mid, row in zip(cluster, sim_iter, strict=True)}
            else:
                score_map = {mid: 0.0 for mid in cluster}
            ordered = sorted(cluster, key=lambda mid: (-round(score_map[mid], 12), mid))
            for start in range(0, len(ordered), batch_size):
                batches.append([by_id[mid] for mid in ordered[start : start + batch_size]])

        if singletons:
            row_iter = pairwise_rows(singletons, unit_map)
            if row_iter is not None:
                sim_rows = list(row_iter)
                remaining_idx = list(range(len(singletons)))
                while remaining_idx:
                    seed_idx = remaining_idx.pop(0)
                    row_sims = sim_rows[seed_idx]
                    group = [singletons[seed_idx]]
                    while len(group) < batch_size and remaining_idx:
                        best_pos = min(
                            range(len(remaining_idx)),
                            key=lambda pos: (
                                -round(float(row_sims[remaining_idx[pos]]), 12),
                                singletons[remaining_idx[pos]],
                            ),
                        )
                        group.append(singletons[remaining_idx.pop(best_pos)])
                    batches.append([by_id[mid] for mid in group])
            else:
                remaining = list(singletons)
                while remaining:
                    seed = remaining.pop(0)
                    group = [seed]
                    while len(group) < batch_size and remaining:
                        seed_vec = unit_map[seed]
                        best_idx = min(
                            range(len(remaining)),
                            key=lambda idx: (
                                -round(dot(seed_vec, unit_map[remaining[idx]], use_numpy=False), 12),
                                remaining[idx],
                            ),
                        )
                        group.append(remaining.pop(best_idx))
                    batches.append([by_id[mid] for mid in group])

    for start in range(0, len(no_vec_ids), batch_size):
        batches.append([by_id[mid] for mid in no_vec_ids[start : start + batch_size]])
    return batches


def _rebalance_chunks(items: list[str], batch_size: int) -> list[list[str]]:
    chunks = [items[start : start + batch_size] for start in range(0, len(items), batch_size)]
    if len(chunks) >= 2 and len(chunks[-1]) == 1 and batch_size >= 3:
        chunks[-1].insert(0, chunks[-2].pop())
    return [chunk for chunk in chunks if len(chunk) >= 2]


def chunk_cluster_by_week(
    cluster_ids: Sequence[str],
    records: Mapping[str, MemoryInput],
    batch_size: int,
) -> list[list[str]]:
    """簇内按创建时间升序，优先保持 ISO 自然周连续打包分批（每批 2..batch_size 条，尾单条自动借位平衡）。"""
    ordered = sorted(
        cluster_ids,
        key=lambda mid: (records[mid].created_at or _EPOCH_UTC, mid),
    )
    if len(ordered) < 2:
        return []
    if len(ordered) <= batch_size:
        return [ordered]

    week_groups: list[list[str]] = []
    last_week: tuple[int, int] | None = None
    for mid in ordered:
        created_ts = records[mid].created_at or _EPOCH_UTC
        iso = created_ts.isocalendar()
        week_key = (iso.year, iso.week)
        if week_key != last_week:
            week_groups.append([mid])
            last_week = week_key
        else:
            week_groups[-1].append(mid)

    batches: list[list[str]] = []
    current: list[str] = []
    for group in week_groups:
        if len(group) > batch_size:
            if current:
                batches.append(current)
                current = []
            batches.extend(_rebalance_chunks(group, batch_size))
        elif current and len(current) + len(group) > batch_size:
            batches.append(current)
            current = list(group)
        else:
            current.extend(group)
    if current:
        batches.append(current)
    if len(batches) >= 2 and len(batches[-1]) == 1 and len(batches[-2]) >= 3:
        batches[-1].insert(0, batches[-2].pop())
    return [batch for batch in batches if len(batch) >= 2]


def sample_topic_members(
    member_ids: Sequence[str],
    records: Mapping[str, MemoryInput],
    *,
    vectors: Mapping[str, Sequence[float]] | None = None,
) -> list[dict[str, Any]]:
    """优先使用向量最远点采样（FPS）覆盖语义分支抽取至多 30 条样本；无向量时回退时间等距抽样。"""
    ordered = sorted(
        (mid for mid in member_ids if mid in records),
        key=lambda mid: (records[mid].created_at or _EPOCH_UTC, mid),
    )
    unit_map = unit_vectors(vectors, ordered) if vectors else {}
    if len(ordered) <= TOPIC_SPLIT_MAX_SAMPLES:
        picked = ordered
    elif len(unit_map) >= 2:
        fps_picked = fps_select_ids(ordered, unit_map, TOPIC_SPLIT_MAX_SAMPLES)
        picked_set = set(fps_picked)
        if len(picked_set) < TOPIC_SPLIT_MAX_SAMPLES:
            for mid in ordered:
                if mid not in picked_set:
                    picked_set.add(mid)
                    if len(picked_set) >= TOPIC_SPLIT_MAX_SAMPLES:
                        break
        picked = [mid for mid in ordered if mid in picked_set]
    else:
        span = len(ordered) - 1
        denom = TOPIC_SPLIT_MAX_SAMPLES - 1
        picked = [ordered[(idx * span) // denom] for idx in range(TOPIC_SPLIT_MAX_SAMPLES)]

    samples: list[dict[str, Any]] = []
    for idx, mid in enumerate(picked, start=1):
        rec = records[mid]
        assert rec.memory_type is not None and rec.content is not None
        content = rec.content
        if len(content) > TOPIC_SPLIT_SAMPLE_MAX_CHARS:
            content = content[:TOPIC_SPLIT_SAMPLE_MAX_CHARS].rstrip() + "…"
        samples.append(
            {
                "memory_id": f"m{idx}",
                "layer": rec.layer.value if rec.layer is not None else "source",
                "type": rec.memory_type.value,
                "content": content,
            }
        )
    return samples
