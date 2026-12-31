# -*- coding: utf-8 -*-
"""纯领域目录树导航与多作用域合流算法：L0 渲染与 memory_browse 共用同一套带前缀节点 ID。"""

from __future__ import annotations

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


def encode_browse_cursor(snapshot_id: str | None, page: int) -> str:
    """将快照标识与下一页码编码为简洁的不透明分页游标。"""
    return f"{snapshot_id or ''}|{max(1, int(page))}"


def decode_browse_cursor(cursor: str) -> tuple[str | None, int]:
    """解析分页游标，返回 (snapshot_id, page)；非法或空游标安全回落为第 1 页。"""
    raw = str(cursor or "").strip()
    if not raw or "|" not in raw:
        return None, 1
    snap_part, page_part = raw.rsplit("|", 1)
    try:
        page = max(1, int(page_part))
    except ValueError:
        return None, 1
    return (snap_part.strip() or None), page


def _build_scope_prefixes(ordered_targets: Sequence[ScopedTarget]) -> dict[str, str]:
    """为多作用域目录生成稳定、紧凑且唯一的节点前缀；单作用域不加前缀。"""
    if len(ordered_targets) <= 1:
        return {target.scope_key: "" for target in ordered_targets}
    used: dict[str, int] = {}
    prefixes: dict[str, str] = {}
    for target in ordered_targets:
        base = target.node_prefix or "scope"
        count = used.get(base, 0)
        used[base] = count + 1
        tag = base if count == 0 else f"{base}{count}"
        prefixes[target.scope_key] = f"{tag}:"
    return prefixes


def page_members(groups: list[tuple[str | None, list[str]]], offset: int, size: int) -> list[tuple[str | None, str]]:
    """按节点轮转分页取一页成员。"""
    if not groups or size <= 0:
        return []
    low, high = 0, max((len(ids) for _, ids in groups), default=0)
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
    composite_snapshot_id = snap_ids[0] if len(snap_ids) == 1 else "|".join(snap_ids)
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
    grouped: dict[bool, list[MemoryItem]] = {True: [], False: []}
    for rec in unassigned_records:
        grouped[rec.memory_type == MemoryType.USER_PROFILE].append(rec)

    for is_prof, tid, label in (
        (True, "@unassigned/profile", "未归类画像"),
        (False, "@unassigned/general", "未归类"),
    ):
        recs = grouped[is_prof]
        if not recs:
            continue
        mids = sorted(rec.memory_id for rec in recs)
        dom_id = f"{tid}/domain"
        first = recs[0]
        source_label = scope.label_for(first.scope_key)
        domains_map[dom_id] = {
            "domain_id": dom_id,
            "namespace": first.namespace,
            "scope_key": first.scope_key,
            "source_label": source_label,
            "name": "用户画像" if is_prof else label,
            "summary": "",
            "topic_ids": [tid],
            "is_profile": is_prof,
        }
        topics_map[tid] = {
            "topic_id": tid,
            "domain_id": dom_id,
            "namespace": first.namespace,
            "scope_key": first.scope_key,
            "source_label": source_label,
            "name": label,
            "summary": "",
            "memory_ids": mids,
            "is_profile": is_prof,
        }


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
    has_more: bool,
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
    fields: list[tuple[dict[str, Any], str, str, dict[str, Any]]] = []
    next_cursor = encode_browse_cursor(snapshot_id, page + 1) if has_more else ""
    envelope: dict[str, Any] = {
        "snapshot_id": snapshot_id,
        "level": level,
        "sections": sections,
        "page": page,
        "page_size": page_size,
        "total_items": total_items,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "truncated": False,
        "stale_snapshot": stale_snapshot,
        "next_hint": next_hint,
    }

    if level == "domains":
        _fill_domain_sections(selected, domains_map, sections, fields, envelope, budget)
    elif level == "topics":
        _fill_topic_sections(selected, domains_map, topics_map, sections, fields, envelope, budget)
    else:
        _fill_memory_sections(scope, selected, topics_map, records_map, sections, fields, envelope, budget)

    if fields:
        try:
            fit_text_fields(envelope, fields, budget)
        except (ValueError, InvalidInputError) as exc:
            raise ValidationError(str(exc)) from exc

    return CatalogBrowseResult(
        snapshot_id=snapshot_id,
        level=level,
        sections=sections,
        page=page,
        page_size=page_size,
        total_items=total_items,
        has_more=has_more,
        next_cursor=next_cursor,
        truncated=bool(envelope["truncated"]),
        stale_snapshot=stale_snapshot,
        next_hint=next_hint,
    )


def _fill_domain_sections(
    selected: list[tuple[str | None, str]],
    domains_map: dict[str, dict[str, Any]],
    sections: list[dict[str, Any]],
    fields: list[tuple[dict[str, Any], str, str, dict[str, Any]]],
    envelope: dict[str, Any],
    budget: int,
) -> None:
    for _, did in selected:
        d = domains_map[did]
        summary_orig = d["summary"]
        row: dict[str, Any] = {
            "node_id": did,
            "domain_id": did,
            "namespace": d["namespace"],
            "source_label": d["source_label"],
            "name": d["name"],
            "summary": summary_orig[:1] if summary_orig else "",
            "topic_count": len(d["topic_ids"]),
            "is_profile": d["is_profile"],
        }
        sections.append(row)
        if json_bytes(envelope) > budget:
            sections.pop()
            envelope["truncated"] = True
            break
        if summary_orig:
            fields.append((row, "summary", summary_orig, envelope))


def _fill_topic_sections(
    selected: list[tuple[str | None, str]],
    domains_map: dict[str, dict[str, Any]],
    topics_map: dict[str, dict[str, Any]],
    sections: list[dict[str, Any]],
    fields: list[tuple[dict[str, Any], str, str, dict[str, Any]]],
    envelope: dict[str, Any],
    budget: int,
) -> None:
    grouped: dict[str, dict[str, Any]] = {}
    for parent_did, tid in selected:
        if parent_did is None or tid not in topics_map:
            continue
        t = topics_map[tid]
        sec = grouped.get(parent_did)
        if sec is None:
            d = domains_map[parent_did]
            sec = {
                "node_id": parent_did,
                "domain_id": parent_did,
                "name": d["name"],
                "source_label": d["source_label"],
                "items": [],
            }
            grouped[parent_did] = sec
            sections.append(sec)
        summary_orig = t["summary"]
        item_row: dict[str, Any] = {
            "node_id": tid,
            "topic_id": tid,
            "name": t["name"],
            "summary": summary_orig[:1] if summary_orig else "",
            "memory_count": len(t["memory_ids"]),
            "is_profile": t["is_profile"],
        }
        sec["items"].append(item_row)
        if json_bytes(envelope) > budget:
            sec["items"].pop()
            if not sec["items"]:
                sections.pop()
                grouped.pop(parent_did, None)
            envelope["truncated"] = True
            break
        if summary_orig:
            fields.append((item_row, "summary", summary_orig, envelope))


def _fill_memory_sections(
    scope: MemoryScope,
    selected: list[tuple[str | None, str]],
    topics_map: dict[str, dict[str, Any]],
    records_map: dict[str, MemoryItem],
    sections: list[dict[str, Any]],
    fields: list[tuple[dict[str, Any], str, str, dict[str, Any]]],
    envelope: dict[str, Any],
    budget: int,
) -> None:
    grouped: dict[str, dict[str, Any]] = {}
    for parent_tid, mid in selected:
        if parent_tid is None or mid not in records_map:
            continue
        rec = records_map[mid]
        sec = grouped.get(parent_tid)
        if sec is None:
            t = topics_map[parent_tid]
            sec = {"node_id": parent_tid, "topic_id": parent_tid, "name": t["name"], "items": []}
            grouped[parent_tid] = sec
            sections.append(sec)
        preview_orig = rec.summary
        item_row: dict[str, Any] = {
            "memory_id": rec.memory_id,
            "namespace": rec.namespace,
            "source_label": scope.label_for(rec.scope_key),
            "memory_type": rec.memory_type,
            "layer": rec.layer,
            "preview": preview_orig.lstrip()[:1] if preview_orig else "",
            "has_details": rec.has_details,
        }
        sec["items"].append(item_row)
        if json_bytes(envelope) > budget:
            sec["items"].pop()
            if not sec["items"]:
                sections.pop()
                grouped.pop(parent_tid, None)
            envelope["truncated"] = True
            break
        if preview_orig:
            fields.append((item_row, "preview", preview_orig, envelope))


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
        ordered_targets=non_empty_targets,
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
