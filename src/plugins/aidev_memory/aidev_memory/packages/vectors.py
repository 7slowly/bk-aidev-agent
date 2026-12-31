"""向量聚类与多样性采样公共底层组件（优先启用 NumPy float64 矩阵加速，未安装时自动回退纯 Python）。"""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Iterable, Iterator, Mapping, Sequence
from itertools import combinations, combinations_with_replacement

from ..exceptions import InvalidInputError

try:
    import numpy as _np
except ImportError:  # pragma: no cover
    _np = None

_BLOCK_ELEMENTS = 1024 * 1024


def has_numpy() -> bool:
    """返回当前环境是否已加载 NumPy 加速后端。"""
    return _np is not None


def _matrix(rows: Sequence[Sequence[float]]) -> _np.ndarray:
    assert _np is not None
    if any(len(row) != len(rows[0]) for row in rows):
        raise InvalidInputError("向量维度不一致")
    matrix = _np.asarray(rows, dtype=_np.float64)
    if matrix.ndim != 2:
        raise InvalidInputError("向量必须为一维序列")
    return matrix


def _score_blocks(matrix: _np.ndarray, targets: _np.ndarray) -> Iterator[_np.ndarray]:
    if matrix.shape[1] != targets.shape[1]:
        raise InvalidInputError("向量维度不一致")
    step = max(1, _BLOCK_ELEMENTS // len(targets))
    for start in range(0, len(matrix), step):
        yield matrix[start : start + step] @ targets.T


def similarity_rows(
    ids: Sequence[str],
    vectors: Mapping[str, Sequence[float]],
    targets: Sequence[Sequence[float]],
) -> Iterator[Sequence[float]]:
    """按给定顺序生成成员与各目标向量的点积得分（输入向量均已单位化）。"""
    if not ids or not targets:
        return
    if _np is not None:
        matrix = _matrix([vectors[mid] for mid in ids])
        for block in _score_blocks(matrix, _matrix(targets)):
            yield from block
    else:
        for mid in ids:
            yield [dot(vectors[mid], target) for target in targets]


def pairwise_rows(ids: Sequence[str], vectors: Mapping[str, Sequence[float]]) -> Iterator[Sequence[float]] | None:
    """为贪心孤立点打包提供按块两两相似度行迭代器。"""
    if _np is None or not ids:
        return None
    matrix = _matrix([vectors[mid] for mid in ids])
    return (row for block in _score_blocks(matrix, matrix) for row in block)


def _numpy_unit(row: _np.ndarray) -> _np.ndarray | None:
    assert _np is not None
    if row.ndim != 1 or not _np.isfinite(row).all():
        return None
    norm = float(_np.linalg.norm(row))
    return row / norm if norm > 0 and math.isfinite(norm) else None


def normalize(vector: Sequence[float], *, use_numpy: bool = True) -> list[float] | None:
    """将一维向量 L2 单位化；空向量、零向量或含非有限值时返回 None。"""
    if not vector:
        return None
    if any(type(v) is bool or not isinstance(v, (int, float)) for v in vector):
        raise InvalidInputError("向量元素必须为数值（不接受布尔值）")
    if use_numpy and _np is not None:
        unit = _numpy_unit(_np.asarray(vector, dtype=_np.float64))
        return None if unit is None else unit.tolist()
    vals = [float(v) for v in vector]
    if any(not math.isfinite(v) for v in vals):
        return None
    norm = math.hypot(*vals)
    if not norm or not math.isfinite(norm):
        return None
    return [v / norm for v in vals]


def unit_vectors(
    vectors: Mapping[str, Sequence[float]] | None,
    ids: Iterable[str] | None = None,
) -> dict[str, list[float]]:
    """提取指定 ID 集合内可成功单位化且维度一致的向量字典。"""
    if not vectors:
        return {}
    selected = list(vectors.keys()) if ids is None else list(ids)
    result: dict[str, list[float]] = {}
    expected_dim: int | None = None
    for mid in selected:
        raw = vectors.get(mid)
        if not raw:
            continue
        unit = normalize(raw)
        if unit is None:
            continue
        if expected_dim is None:
            expected_dim = len(unit)
        elif len(unit) != expected_dim:
            raise InvalidInputError("向量维度不一致")
        result[mid] = unit
    return result


def dot(left_vec: Sequence[float], right_vec: Sequence[float], *, use_numpy: bool = True) -> float:
    """计算等维向量点积。"""
    if len(left_vec) != len(right_vec):
        raise InvalidInputError("向量维度不一致")
    if use_numpy and _np is not None:
        return float(_np.dot(_np.asarray(left_vec, dtype=_np.float64), _np.asarray(right_vec, dtype=_np.float64)))
    return math.fsum(float(x) * float(y) for x, y in zip(left_vec, right_vec, strict=True))


def cosine(left_vec: Sequence[float], right_vec: Sequence[float]) -> float:
    """计算任意两条向量的余弦相似度，任一无效时返回 0.0。"""
    left, right = normalize(left_vec), normalize(right_vec)
    if left is None or right is None:
        return 0.0
    return dot(left, right)


def centroid(ids: Sequence[str], vectors: Mapping[str, Sequence[float]]) -> list[float] | None:
    """按给定顺序累加单位向量并归一化为质心向量。"""
    if not ids:
        return None
    if _np is not None:
        center = _numpy_unit(_matrix([vectors[mid] for mid in ids]).sum(axis=0))
        return None if center is None else center.tolist()
    totals = [0.0] * len(vectors[ids[0]])
    for mid in ids:
        vec = vectors[mid]
        if len(vec) != len(totals):
            raise InvalidInputError("向量维度不一致")
        for idx, val in enumerate(vec):
            totals[idx] += float(val)
    return normalize(totals, use_numpy=False)


def rank_by_centroid(
    ids: Sequence[str],
    vectors: Mapping[str, Sequence[float]],
    seeds: set[str],
) -> list[str]:
    """种子优先，再按质心余弦相似度降序、记忆 ID 升序确定性排序。"""
    if len(ids) <= 1:
        return list(ids)
    if _np is not None:
        matrix = _matrix([vectors[mid] for mid in ids])
        center = _numpy_unit(matrix.sum(axis=0))
        scores = (matrix @ center).tolist() if center is not None else [0.0] * len(ids)
    else:
        center_py = centroid(ids, vectors)
        scores = [dot(vectors[mid], center_py, use_numpy=False) if center_py is not None else 0.0 for mid in ids]
    by_id = dict(zip(ids, scores, strict=True))
    return sorted(ids, key=lambda mid: (mid not in seeds, -round(by_id[mid], 12), mid))


def deduplicate(
    ranked: list[str],
    vectors: Mapping[str, Sequence[float]],
    threshold: float,
) -> list[str]:
    """按优先级贪心折叠近重复项（仅已保留的代表项会屏蔽后续高相似条目）。"""
    if len(ranked) <= 1:
        return ranked
    kept: list[str] = []
    if _np is None:
        for mid in ranked:
            if all(dot(vectors[mid], vectors[other], use_numpy=False) < threshold for other in kept):
                kept.append(mid)
        return kept

    matrix = _matrix([vectors[mid] for mid in ranked])
    selected = _np.zeros(len(ranked), dtype=bool)
    offset = 0
    for block in _score_blocks(matrix, matrix):
        for index, row in enumerate(block, offset):
            if not _np.any((row[:index] >= threshold) & selected[:index]):
                selected[index] = True
                kept.append(ranked[index])
        offset += len(block)
    return kept


def _core_neighbors(
    ordered: list[str],
    vectors: Mapping[str, Sequence[float]],
    threshold: float,
    min_samples: int,
) -> dict[str, list[str] | bytes]:
    if _np is not None and ordered:
        matrix = _matrix([vectors[mid] for mid in ordered])
        packed: dict[str, list[str] | bytes] = {}
        offset = 0
        for block in _score_blocks(matrix, matrix):
            mask = block >= threshold
            for index in _np.flatnonzero(mask.sum(axis=1) >= min_samples):
                packed[ordered[offset + int(index)]] = _np.packbits(mask[index]).tobytes()
            offset += len(block)
        return packed

    neighbors: dict[str, list[str]] = {mid: [] for mid in ordered}
    for left, right in combinations_with_replacement(ordered, 2):
        if dot(vectors[left], vectors[right], use_numpy=False) >= threshold:
            neighbors[left].append(right)
            if left != right:
                neighbors[right].append(left)
    return {mid: group for mid, group in neighbors.items() if len(group) >= min_samples}


def dbscan_cosine(
    vectors: Mapping[str, Sequence[float]],
    sim_threshold: float,
    min_samples: int = 2,
    *,
    ids: Sequence[str] | None = None,
) -> tuple[list[list[str]], list[str]]:
    """按 ID 字典序对单位向量执行确定性余弦 DBSCAN，返回各簇列表与孤立噪声点列表。"""
    ordered = sorted(vectors.keys() if ids is None else ids)
    core = _core_neighbors(ordered, vectors, sim_threshold, min_samples)
    assigned: set[str] = set()
    clusters: list[list[str]] = []
    for mid in ordered:
        if mid in assigned or mid not in core:
            continue
        queue = deque([mid])
        assigned.add(mid)
        cluster: list[str] = []
        while queue:
            current = queue.popleft()
            cluster.append(current)
            if current not in core:
                continue
            neighbors = core[current]
            if isinstance(neighbors, bytes):
                assert _np is not None
                bits = _np.unpackbits(_np.frombuffer(neighbors, dtype=_np.uint8))
                neighbors = [ordered[i] for i in _np.flatnonzero(bits).tolist() if i < len(ordered)]
            for neighbor in neighbors:
                if neighbor not in assigned:
                    assigned.add(neighbor)
                    queue.append(neighbor)
        clusters.append(sorted(cluster))
    return clusters, [mid for mid in ordered if mid not in assigned]


def fps_select_ids(
    ordered: Sequence[str],
    vectors: Mapping[str, Sequence[float]],
    limit: int,
) -> list[str]:
    """在单位向量空间执行确定性最远点采样（FPS），最大化超限主题拆分的语义分支覆盖度。"""
    valid_ids = [mid for mid in ordered if mid in vectors]
    if len(valid_ids) <= limit:
        return valid_ids
    center = centroid(valid_ids, vectors)
    if _np is not None:
        mat = _matrix([vectors[mid] for mid in valid_ids])
        if center is not None:
            center_scores = mat @ _np.asarray(center, dtype=_np.float64)
            seed_idx = min(range(len(valid_ids)), key=lambda i: (-round(float(center_scores[i]), 12), valid_ids[i]))
        else:
            seed_idx = 0
        picked_indices = [seed_idx]
        chosen_mask = [False] * len(valid_ids)
        chosen_mask[seed_idx] = True
        max_sims = mat @ mat[seed_idx]
        while len(picked_indices) < limit:
            next_idx = min(
                (i for i in range(len(valid_ids)) if not chosen_mask[i]),
                key=lambda i: (round(float(max_sims[i]), 12), valid_ids[i]),
            )
            picked_indices.append(next_idx)
            chosen_mask[next_idx] = True
            new_sims = mat @ mat[next_idx]
            max_sims = _np.maximum(max_sims, new_sims)
        return [valid_ids[i] for i in picked_indices]

    if center is not None:
        seed_idx = min(
            range(len(valid_ids)),
            key=lambda i: (-round(dot(vectors[valid_ids[i]], center, use_numpy=False), 12), valid_ids[i]),
        )
    else:
        seed_idx = 0
    picked_indices = [seed_idx]
    chosen_mask = [False] * len(valid_ids)
    chosen_mask[seed_idx] = True
    seed_vec = vectors[valid_ids[seed_idx]]
    max_sims_py = [dot(vectors[mid], seed_vec, use_numpy=False) for mid in valid_ids]
    while len(picked_indices) < limit:
        next_idx = min(
            (i for i in range(len(valid_ids)) if not chosen_mask[i]),
            key=lambda i: (round(max_sims_py[i], 12), valid_ids[i]),
        )
        picked_indices.append(next_idx)
        chosen_mask[next_idx] = True
        next_vec = vectors[valid_ids[next_idx]]
        for idx, mid in enumerate(valid_ids):
            if not chosen_mask[idx]:
                sim = dot(vectors[mid], next_vec, use_numpy=False)
                if sim > max_sims_py[idx]:
                    max_sims_py[idx] = sim
    return [valid_ids[i] for i in picked_indices]


def has_cross_pair(
    left_id: str,
    right_id: str,
    behavior_vectors: Mapping[str, Sequence[float]],
    content_vectors: Mapping[str, Sequence[float]],
    *,
    min_behavior_sim: float,
    max_content_sim: float,
) -> bool:
    """检查两条不同经验源是否同时满足「高行为相似度（> min_behavior_sim）+ 低正文相似度（< max_content_sim）」。"""
    return (
        left_id != right_id
        and left_id in behavior_vectors
        and right_id in behavior_vectors
        and left_id in content_vectors
        and right_id in content_vectors
        and dot(behavior_vectors[left_id], behavior_vectors[right_id]) > min_behavior_sim
        and dot(content_vectors[left_id], content_vectors[right_id]) < max_content_sim
    )


def has_any_cross_pair(
    ids: Sequence[str],
    behavior_vectors: Mapping[str, Sequence[float]],
    content_vectors: Mapping[str, Sequence[float]],
    *,
    min_behavior_sim: float,
    max_content_sim: float,
) -> bool:
    """检查给定 ID 集合中是否存在至少一对满足跨域双相似度阈值的经验源。"""
    ready = [mid for mid in dict.fromkeys(ids) if mid in behavior_vectors and mid in content_vectors]
    return any(
        has_cross_pair(
            a,
            b,
            behavior_vectors,
            content_vectors,
            min_behavior_sim=min_behavior_sim,
            max_content_sim=max_content_sim,
        )
        for a, b in combinations(ready, 2)
    )
