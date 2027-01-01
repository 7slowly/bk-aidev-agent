# -*- coding: utf-8 -*-
"""纯领域目录树导航与多作用域合流算法：L0 渲染与 memory_browse 共用同一套带前缀节点 ID。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from typing import Any

from aidev_memory.exceptions import InvalidInputError

from aidev_memory_engine.domain.enums import MemoryType
from aidev_memory_engine.domain.exceptions import ValidationError
from aidev_memory_engine.domain.models import (
    CatalogBrowseResult,
    CatalogSnapshot,
    MemoryItem,
    MemoryScope,
    ScopedTarget,
)
from aidev_memory_engine.retrieval.byte_budget import fit_text_fields, json_bytes, truncate_utf8, utf8_bytes


def decode_browse_cursor(cursor: str, page_size: int) -> tuple[str | None, int, int]:
    """页码用于展示，实际位置以游标记录的偏移为准。"""
    snapshot, separator, position = cursor.strip().rpartition("|")
    number, _, index = position.partition(":")
    if separator:
        try:
            page = max(1, int(number))
            offset = max(0, int(index)) if index else (page - 1) * page_size
            return snapshot.strip() or None, page, offset
        except ValueError:
            pass
    return None, 1, 0


def _build_scope_prefixes(ordered_targets: Sequence[ScopedTarget]) -> dict[str, str]:
    """为多作用域目录生成稳定、紧凑且唯一的节点前缀；单作用域不加前缀。"""
    if len(ordered_targets) <= 1:
        return {target.scope_key: "" for target in ordered_targets}
    reserved = {target.node_prefix or "scope" for target in ordered_targets}
    counts: dict[str, int] = {}
    prefixes: dict[str, str] = {}
    for target in ordered_targets:
        base = target.node_prefix or "scope"
        count = counts.get(base, 0)
        if count:
            while f"{base}{count}" in reserved:
                count += 1
        tag = base if not count else f"{base}{count}"
        reserved.add(tag)
        counts[base] = count + 1
        prefixes[target.scope_key] = f"{tag}:"
    return prefixes


def page_members(groups: list[tuple[str | None, list[str]]], offset: int, size: int) -> list[tuple[str | None, str]]:
    """按节点轮转分页取一页成员。"""
    if not groups or size <= 0:
        return []
    if len(groups) == 1 and offset >= 0:
        parent, ids = groups[0]
        return [(parent, mid) for mid in ids[offset : offset + size]]
    low, high = 0, max(len(ids) for _, ids in groups)
    while low < high:
        mid = (low + high + 1) // 2
        if sum(min(mid, len(ids)) for _, ids in groups) <= offset:
            low = mid
        else:
            high = mid - 1
    skip = offset - sum(min(low, len(ids)) for _, ids in groups)
    page: list[tuple[str | None, str]] = []
    for index in range(low, low + size + 1):
        for parent, ids in groups:
            if index >= len(ids):
                continue
            if skip:
                skip -= 1
            else:
                page.append((parent, ids[index]))
                if len(page) == size:
                    return page
    return page


def extract_catalog_tree(
    *,
    snapshots: list[CatalogSnapshot],
    ordered_targets: Sequence[ScopedTarget],
) -> tuple[str | None, dict[str, dict[str, Any]], dict[str, dict[str, Any]], list[str]]:
    """将多作用域目录快照组装为统一节点 ID 的领域/主题索引表（L0 与 browse 共用唯一真源）。"""
    snapshot_map = {snap.scope_key: snap for snap in snapshots}
    active_pairs = [
        (target, snapshot_map[target.scope_key]) for target in ordered_targets if target.scope_key in snapshot_map
    ]
    if not active_pairs:
        return None, {}, {}, []

    snap_ids = [snap.snapshot_id or f"v{snap.catalog_version}" for _, snap in active_pairs]
    # 多库共用一个定长快照标识，避免下一页游标随库数量增长。
    composite_snapshot_id = (
        snap_ids[0] if len(snap_ids) == 1 else hashlib.sha256(json.dumps(snap_ids).encode()).hexdigest()
    )
    prefix_map = _build_scope_prefixes([target for target, _ in active_pairs])

    domains_map: dict[str, dict[str, Any]] = {}
    topics_map: dict[str, dict[str, Any]] = {}
    all_unassigned: list[str] = []

    for target, snap in active_pairs:
        prefix = prefix_map[target.scope_key]
        raw_topics = list(snap.tree.get("topics", []))
        if not raw_topics:
            for d in snap.tree.get("domains", []):
                did = d.get("domain_id") or d.get("domain", "dom_default")
                for idx, t in enumerate(d.get("topics", [])):
                    raw_topics.append(
                        {
                            "topic_id": t.get("topic_id") or f"{did}_t{idx}",
                            "domain_id": did,
                            "name": t.get("name") or t.get("topic", ""),
                            "summary": t.get("summary", ""),
                            "memory_ids": list(t.get("memory_ids", [])),
                            "is_profile": bool(t.get("is_profile", d.get("is_profile", False))),
                        }
                    )

        for d in snap.tree.get("domains", []):
            raw_did = d.get("domain_id") or d.get("domain", "dom_default")
            did = f"{prefix}{raw_did}"
            raw_tids = list(d.get("topic_ids", [])) or [
                t.get("topic_id") or f"{raw_did}_t{idx}" for idx, t in enumerate(d.get("topics", []))
            ]
            domains_map[did] = {
                "domain_id": did,
                "namespace": target.namespace,
                "scope_key": target.scope_key,
                "source_label": target.label,
                "name": d.get("name") or d.get("domain", ""),
                "summary": d.get("summary", ""),
                "topic_ids": [f"{prefix}{tid}" for tid in raw_tids],
                "is_profile": bool(d.get("is_profile", False)),
            }

        for t in raw_topics:
            raw_tid = t.get("topic_id", "")
            raw_did = t.get("domain_id", "")
            if not raw_tid:
                continue
            tid = f"{prefix}{raw_tid}"
            topics_map[tid] = {
                "topic_id": tid,
                "domain_id": f"{prefix}{raw_did}",
                "namespace": target.namespace,
                "scope_key": target.scope_key,
                "source_label": target.label,
                "name": t.get("name") or t.get("topic", ""),
                "summary": t.get("summary", ""),
                "memory_ids": list(t.get("memory_ids", [])),
                "is_profile": bool(t.get("is_profile", False)),
            }

        all_unassigned.extend(snap.tree.get("unassigned_ids", []))

    return composite_snapshot_id, domains_map, topics_map, list(dict.fromkeys(all_unassigned))


def attach_unassigned_groups(
    *,
    scope: MemoryScope,
    domains_map: dict[str, dict[str, Any]],
    topics_map: dict[str, dict[str, Any]],
    unassigned_records: list[MemoryItem],
) -> None:
    """将尚未归类到具体主题的活跃记忆挂载至 @unassigned/profile 与 @unassigned/general 虚拟节点。"""
    grouped: dict[tuple[str, bool], list[str]] = {}
    for rec in unassigned_records:
        key = (rec.scope_key, rec.memory_type == MemoryType.USER_PROFILE)
        grouped.setdefault(key, []).append(rec.memory_id)

    prefixes = _build_scope_prefixes(scope.read_scopes)
    for target in scope.read_scopes:
        for is_profile, suffix, label in ((True, "profile", "未归类画像"), (False, "general", "未归类")):
            mids = grouped.get((target.scope_key, is_profile))
            if not mids:
                continue
            tid = f"{prefixes[target.scope_key]}@unassigned/{suffix}"
            did = f"{tid}/domain"
            common = {
                "domain_id": did,
                "namespace": target.namespace,
                "scope_key": target.scope_key,
                "source_label": target.label,
                "summary": "",
                "is_profile": is_profile,
            }
            domains_map[did] = {**common, "name": "用户画像" if is_profile else label, "topic_ids": [tid]}
            topics_map[tid] = {**common, "topic_id": tid, "name": label, "memory_ids": sorted(mids)}


def render_browse_result(
    *,
    scope: MemoryScope,
    level: str,
    selected: list[tuple[str | None, str]],
    domains_map: dict[str, dict[str, Any]],
    topics_map: dict[str, dict[str, Any]],
    records_map: dict[str, MemoryItem],
    snapshot_id: str | None,
    stale_snapshot: bool,
    page: int,
    page_size: int,
    total_items: int,
    offset: int,
    budget: int,
) -> CatalogBrowseResult:
    """按层级（domains / topics / memories）装配浏览结果并严格执行 UTF-8 字节预算裁剪。"""
    next_hint = (
        "传入 domain_id 到 node_id 展开主题。"
        if level == "domains"
        else "传入 topic_id 到 node_id 查看记忆预览。"
        if level == "topics"
        else "调用 memory_read 传入 memory_ids 精读完整正文与事实明细。"
    )
    sections: list[dict[str, Any]] = []
    end = offset + len(selected)
    cursor_prefix = f"{snapshot_id or ''}|{page + 1}:"
    envelope: dict[str, Any] = {
        "snapshot_id": snapshot_id,
        "level": level,
        "sections": sections,
        "page": page,
        "page_size": page_size,
        "total_items": total_items,
        "has_more": end < total_items,
        "next_cursor": f"{cursor_prefix}{end}" if end < total_items else "",
        "truncated": False,
        "stale_snapshot": stale_snapshot,
        "next_hint": next_hint if scope.read_scopes else "当前作用域暂无可读记忆目录。",
    }

    groups: dict[str, list[dict[str, Any]]] = {}
    entries = []
    field = "preview" if level == "memories" else "summary"
    for index, (parent, key) in enumerate(selected, offset):
        if level == "domains":
            domain = domains_map[key]
            items = sections
            row = {
                "node_id": key,
                "domain_id": key,
                "namespace": domain["namespace"],
                "source_label": domain["source_label"],
                "name": domain["name"],
                "summary": domain["summary"] or "",
                "topic_count": len(domain["topic_ids"]),
                "is_profile": domain["is_profile"],
            }
        elif level == "topics":
            if parent is None or key not in topics_map:
                continue
            if parent not in groups:
                domain = domains_map[parent]
                groups[parent] = []
                sections.append(
                    {
                        "node_id": parent,
                        "domain_id": parent,
                        "name": domain["name"],
                        "source_label": domain["source_label"],
                        "items": groups[parent],
                    }
                )
            items = groups[parent]
            topic = topics_map[key]
            row = {
                "node_id": key,
                "topic_id": key,
                "name": topic["name"],
                "summary": topic["summary"] or "",
                "memory_count": len(topic["memory_ids"]),
                "is_profile": topic["is_profile"],
            }
        else:
            if parent is None or key not in records_map:
                continue
            if parent not in groups:
                groups[parent] = []
                sections.append(
                    {"node_id": parent, "topic_id": parent, "name": topics_map[parent]["name"], "items": groups[parent]}
                )
            items = groups[parent]
            rec = records_map[key]
            row = {
                "memory_id": rec.memory_id,
                "namespace": rec.namespace,
                "source_label": scope.label_for(rec.scope_key),
                "memory_type": rec.memory_type,
                "layer": rec.layer,
                "preview": rec.summary or "",
                "has_details": rec.has_details,
            }
        items.append(row)
        entries.append((index, items, row, row[field]))

    if json_bytes(envelope) > budget:
        for _, _, row, text in entries:
            row[field] = text[:1]
        # 游标指向第一个未装入的条目，裁剪时把游标本身也计入预算。
        while entries and json_bytes(envelope) > budget:
            index, items, _, _ = entries.pop()
            items.pop()
            if items is not sections and not items:
                sections.pop()
            envelope["truncated"] = True
            envelope["has_more"] = bool(entries)
            envelope["next_cursor"] = f"{cursor_prefix}{index}" if entries else ""
        if not entries and json_bytes(envelope) > budget:
            raise ValidationError("max_bytes 小于返回目录最小结构所需字节数")
        fields = [(row, field, text, envelope) for _, _, row, text in entries if text]
        if fields:
            try:
                fit_text_fields(envelope, fields, budget)
            except (ValueError, InvalidInputError) as exc:
                raise ValidationError(str(exc)) from exc
    return CatalogBrowseResult(**envelope)


def merge_scope_catalogs(
    *,
    snapshots: list[CatalogSnapshot],
    ordered_targets: Sequence[ScopedTarget],
    budget_bytes: int,
) -> tuple[int, list[dict[str, Any]], str, dict[str, str], bool]:
    """按可读作用域顺序合并目录，确保 L0 渲染与 memory_browse 使用同一套带前缀节点 ID。"""
    snapshot_map = {snap.scope_key: snap for snap in snapshots}
    non_empty_targets = [
        target
        for target in ordered_targets
        if target.scope_key in snapshot_map
        and (snapshot_map[target.scope_key].tree.get("domains") or snapshot_map[target.scope_key].rendered_text)
    ]
    if not non_empty_targets:
        return 0, [], "", {}, False

    _, domains_map, topics_map, _ = extract_catalog_tree(
        snapshots=snapshots,
        ordered_targets=ordered_targets,
    )
    merged_version = 0
    merged_domains: list[dict[str, Any]] = []
    snapshot_ids: dict[str, str] = {}
    raw_sections: list[tuple[str, str]] = []

    domains_by_scope: dict[str, list[dict[str, Any]]] = {}
    for dom in domains_map.values():
        domains_by_scope.setdefault(dom["scope_key"], []).append(dom)

    for target in non_empty_targets:
        snap = snapshot_map[target.scope_key]
        merged_version = max(merged_version, snap.catalog_version)
        if snap.snapshot_id:
            snapshot_ids[target.scope_key] = snap.snapshot_id

        scope_domains = domains_by_scope.get(target.scope_key, [])
        lines: list[str] = [f"[{target.label}]"]
        for dom in scope_domains:
            child_topics = [topics_map[tid] for tid in dom["topic_ids"] if tid in topics_map]
            merged_domains.append(
                {
                    "node_id": dom["domain_id"],
                    "domain_id": dom["domain_id"],
                    "namespace": target.namespace,
                    "scope_key": target.scope_key,
                    "source_label": target.label,
                    "name": dom["name"],
                    "summary": dom["summary"],
                    "is_profile": dom["is_profile"],
                    "topic_ids": list(dom["topic_ids"]),
                    "topics": [
                        {
                            "node_id": t["topic_id"],
                            "topic_id": t["topic_id"],
                            "name": t["name"],
                            "summary": t["summary"],
                            "memory_count": len(t["memory_ids"]),
                        }
                        for t in child_topics
                    ],
                }
            )
            brief = f"：{dom['summary']}" if dom["summary"] else ""
            lines.append(f"- [{dom['domain_id']}] {dom['name']}（{len(child_topics)} 主题）{brief}")
            for top in child_topics[:6]:
                lines.append(f"  - [{top['topic_id']}] {top['name']}（{len(top['memory_ids'])} 条）")
        if len(lines) == 1 and snap.rendered_text:
            lines.append(snap.rendered_text)
        raw_sections.append((target.label, "\n".join(lines)))

    full_text = "\n".join(sec for _, sec in raw_sections)
    if utf8_bytes(full_text) <= budget_bytes:
        return merged_version, merged_domains, full_text, snapshot_ids, False

    per_scope_cap = max(128, budget_bytes // max(len(raw_sections), 1) - 4)
    fitted = [
        truncate_utf8(sec, per_scope_cap, suffix="...") if utf8_bytes(sec) > per_scope_cap else sec
        for _, sec in raw_sections
    ]
    merged_text = "\n".join(fitted)
    if utf8_bytes(merged_text) > budget_bytes:
        merged_text = truncate_utf8(merged_text, budget_bytes, suffix="\n...(目录已按字节预算截断)")
    return merged_version, merged_domains, merged_text, snapshot_ids, True
