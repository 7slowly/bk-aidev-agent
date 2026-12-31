"""离线验证用的确定性模型，不发送请求。"""

from __future__ import annotations

import json
import re
from typing import Any

from aidev_memory.enums import PromptName
from aidev_memory.protocols import LLMRequest

_HANDLE_LINE_RE = re.compile(r"^\[(?P<handle>m\d+|d\d+|t\d+|candidate)\b(?P<meta>[^\]]*)\]", re.MULTILINE)
_TYPE_IN_META_RE = re.compile(r"\btype=(user_profile|fact|experience)\b")
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_SESSION_INDEX_RE = re.compile(r"^\[\d+\]\s*")
_DOMAIN_LINE_RE = re.compile(
    r"^-\s*(?:领域|Domain)\[d\d+\]\s*(?:\[profile\]\s*)?(?P<name>[^：:]+)[：:](?P<summary>.*)$"
)
_TOPIC_LINE_RE = re.compile(r"^\s+-\s*(?:主题|Topic)\[t\d+\]\s*(?P<name>[^：:]+)[：:](?P<summary>.*)$")
_FORBIDDEN_SPLIT_CHARS_RE = re.compile(r"[、&/\-与和及·\s]+")


def _norm_tokens(text: str) -> set[str]:
    lower = (text or "").lower()
    tokens = set(_ASCII_TOKEN_RE.findall(lower))
    cjk = _CJK_CHAR_RE.findall(lower)
    tokens.update(cjk)
    for i in range(len(cjk) - 1):
        tokens.add(cjk[i] + cjk[i + 1])
    return tokens


def _jaccard(a: str, b: str) -> float:
    ta, tb = _norm_tokens(a), _norm_tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _extract_section(text: str, *headings: str) -> str:
    """从 aidev_memory 紧凑文本提示词中截取指定 ### 章节正文。"""
    for heading in headings:
        marker = f"### {heading}"
        idx = text.find(marker)
        if idx == -1:
            continue
        start = text.find("\n", idx)
        if start == -1:
            return ""
        rest = text[start + 1 :]
        next_sec = rest.find("\n### ")
        block = rest if next_sec == -1 else rest[:next_sec]
        fence_idx = block.rfind("\n```")
        if fence_idx != -1:
            block = block[:fence_idx]
        return block.strip()
    return ""


def _parse_item_blocks(section_text: str) -> list[dict[str, str]]:
    """解析 `[handle | layer=... | type=...]` 紧凑块列表（同时兼容单行与多行字段）。"""
    if not section_text:
        return []
    matches = list(_HANDLE_LINE_RE.finditer(section_text))
    blocks: list[dict[str, str]] = []
    for idx, match in enumerate(matches):
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(section_text)
        body = section_text[start:end].strip()
        type_m = _TYPE_IN_META_RE.search(match.group("meta"))
        fields: dict[str, list[str]] = {"content": [], "conditions": [], "details": []}
        current_key = ""
        for line in body.splitlines():
            stripped = line.strip()
            if stripped.startswith(("正文：", "Content:")):
                current_key = "content"
                val = stripped.split("：", 1)[-1] if stripped.startswith("正文：") else stripped.split(":", 1)[-1]
                if val.strip():
                    fields["content"].append(val.strip())
            elif stripped.startswith(("适用条件：", "Conditions:")):
                current_key = "conditions"
                val = stripped.split("：", 1)[-1] if stripped.startswith("适用条件：") else stripped.split(":", 1)[-1]
                if val.strip():
                    fields["conditions"].append(val.strip())
            elif stripped.startswith(("原文明细：", "Details:")):
                current_key = "details"
                val = stripped.split("：", 1)[-1] if stripped.startswith("原文明细：") else stripped.split(":", 1)[-1]
                if val.strip():
                    fields["details"].append(val.strip())
            elif current_key and stripped:
                fields[current_key].append(stripped)
        content = "\n".join(fields["content"]).strip()
        if not content:
            content = " ".join(line.strip() for line in body.splitlines() if line.strip())[:160]
        blocks.append(
            {
                "handle": match.group("handle"),
                "type": type_m.group(1) if type_m else "",
                "content": content,
                "conditions": "\n".join(fields["conditions"]).strip(),
                "details": "\n".join(fields["details"]).strip(),
            }
        )
    return blocks


def _parse_catalog_tree(tree_text: str) -> list[tuple[str, str, str]]:
    """从现有目录树章节解析 (domain_name, topic_name, topic_summary) 三元组列表。"""
    entries: list[tuple[str, str, str]] = []
    current_domain = ""
    for line in tree_text.splitlines():
        dom_m = _DOMAIN_LINE_RE.match(line)
        if dom_m:
            current_domain = dom_m.group("name").strip()
            continue
        top_m = _TOPIC_LINE_RE.match(line)
        if top_m and current_domain:
            entries.append((current_domain, top_m.group("name").strip(), top_m.group("summary").strip()))
    return entries


def _classify_text_type(text: str) -> str:
    lower = text.lower()
    if any(k in lower for k in ("喜欢", "偏好", "习惯", "称呼", "使用简体中文", "prefer", "reply in")):
        return "user_profile"
    if any(k in lower for k in ("排查", "经验", "避免", "先检查", "先验证", "步骤", "如果", "always ", "when ")):
        return "experience"
    return "fact"


class FakeLLMInvoker:
    """确定性零网络 LLMInvoker 适配器：严格遵循 aidev_memory 0.0.1rc3 全部 13 个提示词契约。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, request: LLMRequest) -> str:
        name = PromptName(request.prompt_name)
        self.calls.append(name.value)
        text = request.user_prompt

        handlers = {
            PromptName.EXTRACT_SESSION_MEMORIES: self._handle_extract_session,
            PromptName.EXTRACT_WRITE_MEMORIES: self._handle_extract_write,
            PromptName.MEMORY_RESOLVE: self._handle_resolve,
            PromptName.SOURCE_MEMORY_MERGE: self._handle_source_merge,
            PromptName.DERIVE_MEMORY_MERGE: self._handle_derived_merge,
            PromptName.EXTRACT_BEHAVIOR_PATTERN: self._handle_behavior,
            PromptName.DREAM_DERIVE: self._handle_dream_derive,
            PromptName.DREAM_REVIEW: self._handle_dream_review,
            PromptName.DREAM_REVIEW_REWRITE: self._handle_dream_review_rewrite,
            PromptName.CATALOG_UPDATE_PLAN: self._handle_catalog_plan,
            PromptName.CATALOG_UPDATE_TOPIC: self._handle_catalog_summary,
            PromptName.CATALOG_UPDATE_DOMAIN: self._handle_catalog_summary,
            PromptName.CATALOG_SPLIT_TOPIC: self._handle_catalog_split,
        }
        handler = handlers.get(name)
        if handler is None:
            raise ValueError(f"FakeLLMInvoker 暂不支持未知提示词：{name}")
        return json.dumps(handler(text), ensure_ascii=False)

    def _handle_extract_session(self, text: str) -> dict[str, Any]:
        section = _extract_section(
            text,
            "本批新增消息（仅从中抽取新增信息或明确修正）",
            "New Messages (extract new information or explicit corrections only from here)",
        )
        memories: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw_line in section.splitlines():
            line = _SESSION_INDEX_RE.sub("", raw_line.strip())
            if (
                not line
                or line in ("（无）", "(none)")
                or line.startswith(("```", "[assistant", "[tool", "assistant:", "tool:", "tool("))
            ):
                continue
            cleaned = re.sub(r"^(?:\[user[^\]]*\]|user\s*[:：]|用户\s*[:：])\s*", "", line, flags=re.IGNORECASE).strip()
            if len(cleaned) < 6 or cleaned in seen:
                continue
            seen.add(cleaned)
            mtype = _classify_text_type(cleaned)
            entry: dict[str, Any] = {"type": mtype, "content": cleaned[:160]}
            if mtype == "experience":
                entry["conditions"] = "在相似工程排障或协作场景中适用"
            memories.append(entry)
            if len(memories) >= 5:
                break
        return {"memories": memories}

    def _handle_extract_write(self, text: str) -> dict[str, Any]:
        section = _extract_section(text, "待写入文本", "Text to Write")
        cleaned = " ".join(line.strip() for line in section.splitlines() if line.strip() and not line.startswith("```"))
        if not cleaned:
            return {"memories": []}
        mtype = _classify_text_type(cleaned)
        entry: dict[str, Any] = {"type": mtype, "content": cleaned[:160]}
        if mtype == "experience":
            entry["conditions"] = "适用同类场景"
        return {"memories": [entry]}

    def _handle_resolve(self, text: str) -> dict[str, Any]:
        layer = _extract_section(text, "记忆层级", "Memory Layer").strip().lower()
        cand_blocks = _parse_item_blocks(_extract_section(text, "待判定候选记忆", "Candidate Memory"))
        match_blocks = _parse_item_blocks(
            _extract_section(text, "召回的已有记忆（按召回顺序）", "Retrieved Existing Memories (in retrieval order)")
        )
        if not cand_blocks or not match_blocks:
            return {"action": "ADD", "target": None, "update_mode": None}
        cand_text = cand_blocks[0]["content"]
        cand_norm = re.sub(r"\s+", "", cand_text.lower())
        cand_digits = re.findall(r"\d+", cand_text)
        has_append_cue = any(k in cand_text.lower() for k in ("追加", "新增记录", "增量补充", "再记一笔"))
        has_update_cue = any(
            k in cand_text.lower()
            for k in ("改为", "更新为", "升级到", "切换为", "不再使用", "替换为", "updated to", "switched to")
        )
        best_handle: str | None = None
        best_sim = 0.0
        best_content = ""
        for item in match_blocks:
            item_norm = re.sub(r"\s+", "", item["content"].lower())
            if item_norm == cand_norm:
                return {"action": "SKIP", "target": item["handle"], "update_mode": None}
            sim = _jaccard(cand_text, item["content"])
            if sim > best_sim:
                best_sim = sim
                best_handle = item["handle"]
                best_content = item["content"]
        if not best_handle:
            return {"action": "ADD", "target": None, "update_mode": None}
        update_mode = None if layer == "derived" else ("append" if has_append_cue else "modify")
        if (has_update_cue or has_append_cue) and best_sim >= 0.25:
            return {"action": "UPDATE", "target": best_handle, "update_mode": update_mode}
        best_digits = re.findall(r"\d+", best_content)
        if cand_digits and best_digits and cand_digits != best_digits:
            return {"action": "ADD", "target": None, "update_mode": None}
        if best_sim >= 0.72:
            return {"action": "UPDATE", "target": best_handle, "update_mode": update_mode}
        return {"action": "ADD", "target": None, "update_mode": None}

    def _handle_source_merge(self, text: str) -> dict[str, Any]:
        target_type_raw = _extract_section(text, "目标记忆类型", "Target Memory Type").strip()
        merge_mode_raw = _extract_section(text, "合并模式", "Merge Mode").strip().lower()
        items = _parse_item_blocks(_extract_section(text, "待合并记忆列表", "Memories to Merge"))
        if len(items) < 2:
            return {"memories": []}
        target_type = (
            target_type_raw
            if target_type_raw in ("user_profile", "fact", "experience")
            else (items[0]["type"] or "fact")
        )
        parts: list[str] = []
        for item in items:
            if item["content"] and item["content"] not in parts:
                parts.append(item["content"])
        merged_content = "；".join(parts)[:180]
        entry: dict[str, Any] = {
            "type": target_type,
            "content": merged_content,
            "from_refs": [item["handle"] for item in items],
        }
        if target_type == "fact" and merge_mode_raw.startswith("append"):
            cand_item = next((item for item in items if item["handle"] == "candidate"), items[-1])
            entry["details"] = cand_item["details"] or f"- {cand_item['content']}"
        elif target_type == "experience":
            conds = [item["conditions"] for item in items if item["conditions"]]
            if conds:
                entry["conditions"] = "；".join(dict.fromkeys(conds))[:120]
        return {"memories": [entry]}

    def _handle_derived_merge(self, text: str) -> dict[str, Any]:
        target_type = _extract_section(text, "目标记忆类型", "Target Memory Type").strip()
        if target_type not in ("user_profile", "experience"):
            target_type = "experience"
        items = _parse_item_blocks(_extract_section(text, "待合并派生记忆列表", "Derived Memories to Merge"))
        sources = _parse_item_blocks(
            _extract_section(text, "候选支撑源记忆列表", "Candidate Supporting Source Memories")
        )
        merged_content = "；".join(dict.fromkeys(i["content"] for i in items if i["content"]))[:180] or "综合归纳经验"
        entry: dict[str, Any] = {
            "type": target_type,
            "content": merged_content,
            "from_refs": [s["handle"] for s in sources],
        }
        if target_type == "experience":
            entry["conditions"] = "跨多条同类历史经验归纳适用"
        return {"merged_memory": entry}

    def _handle_behavior(self, text: str) -> dict[str, Any]:
        items = _parse_item_blocks(_extract_section(text, "源记忆", "Source Memory"))
        content = items[0]["content"] if items else text
        if any(k in content for k in ("排查", "先检查", "先验证", "检查", "验证", "定位")):
            return {"behavior_pattern": "排查问题前先核验关键状态与依赖边界"}
        if any(k in content for k in ("备份", "回滚", "灰度", "发布", "变更")):
            return {"behavior_pattern": "执行高风险变更前先保留可回退基线"}
        if len(content.strip()) < 8:
            return {"behavior_pattern": None}
        return {"behavior_pattern": f"遇到复杂任务时遵循：{content.strip()[:48]}"}

    def _handle_dream_derive(self, text: str) -> dict[str, Any]:
        target_types_text = _extract_section(text, "允许的目标记忆类型", "Target Memory Types")
        sources = _parse_item_blocks(_extract_section(text, "候选源记忆列表", "Candidate Source Memories"))
        if len(sources) < 2:
            return {"memories": []}
        target_type = (
            "user_profile"
            if ("user_profile" in target_types_text and "experience" not in target_types_text)
            else "experience"
        )
        if all(s["type"] == "user_profile" for s in sources) and "user_profile" in target_types_text:
            target_type = "user_profile"
        snippets = [s["content"][:48] for s in sources[:3]]
        summary = f"综合归纳规律：{'；'.join(snippets)}"[:180]
        entry: dict[str, Any] = {
            "type": target_type,
            "content": summary,
            "from_refs": [s["handle"] for s in sources],
        }
        if target_type == "experience":
            entry["conditions"] = "跨多次重复实践归纳的通用经验"
        return {"memories": [entry]}

    def _handle_dream_review(self, text: str) -> dict[str, Any]:
        derived_items = _parse_item_blocks(_extract_section(text, "待复核派生记忆", "Derived Memory Under Review"))
        sources = _parse_item_blocks(
            _extract_section(
                text,
                "当前可见有效支撑源",
                "Current Eligible Source Memories",
            )
        )
        if not sources:
            return {"action": "INVALIDATE", "from_refs": [], "reason": "可用支撑源已全部失效"}
        derived_content = derived_items[0]["content"] if derived_items else ""
        has_update_cue = any(k in s["content"] for s in sources for k in ("改为", "废除", "不再", "替换为", "更新为"))
        if has_update_cue or not derived_content.startswith("更新后的归纳结论"):
            return {
                "action": "UPDATE",
                "from_refs": [s["handle"] for s in sources],
                "reason": "支撑源事实已发生关键变更，需要同步更新派生结论",
            }
        return {
            "action": "RETAIN",
            "from_refs": [s["handle"] for s in sources],
            "reason": "现有活跃支撑源仍充分支持原派生结论",
        }

    def _handle_dream_review_rewrite(self, text: str) -> dict[str, Any]:
        derived_items = _parse_item_blocks(_extract_section(text, "原派生记忆", "Original Derived Memory"))
        sources = _parse_item_blocks(_extract_section(text, "已选定支撑源", "Selected Source Memories"))
        target_type = derived_items[0]["type"] if derived_items and derived_items[0]["type"] else "experience"
        snippets = [s["content"][:60] for s in sources[:3]]
        rewritten = f"更新后的归纳结论：{'；'.join(snippets)}"[:180] if snippets else "更新后的归纳结论"
        replacement: dict[str, Any] = {"type": target_type, "content": rewritten}
        if target_type == "experience":
            replacement["conditions"] = "按最新支撑源更新后的适用条件"
        return {"replacement": replacement}

    def _handle_catalog_plan(self, text: str) -> dict[str, Any]:
        pool_sec = _extract_section(text, "规划池", "Planning Pool").strip().lower()
        state_sec = _extract_section(text, "现有目录状态", "Catalog State").strip().lower()
        new_items = _parse_item_blocks(_extract_section(text, "待归类新记忆", "New Memories to Assign"))
        if not new_items:
            return {"assignments": []}

        if state_sec == "fixed":
            tree_entries = _parse_catalog_tree(_extract_section(text, "现有目录树", "Existing Catalog Tree"))
            if tree_entries:
                fixed_groups: dict[tuple[str, str], list[str]] = {}
                for idx, item in enumerate(new_items):
                    scored = [
                        (_jaccard(item["content"], f"{top} {summary}"), dom, top) for dom, top, summary in tree_entries
                    ]
                    best_score, best_dom, best_top = max(scored, key=lambda row: row[0])
                    if best_score <= 0.0:
                        best_dom, best_top, _ = tree_entries[idx % len(tree_entries)]
                    fixed_groups.setdefault((best_dom, best_top), []).append(item["handle"])
                return {
                    "assignments": [
                        {"domain": dom, "topic": top, "memory_ids": mids} for (dom, top), mids in fixed_groups.items()
                    ]
                }

        is_profile = pool_sec.startswith("profile") or all(item["type"] == "user_profile" for item in new_items)
        if is_profile:
            return {
                "assignments": [
                    {
                        "domain": "用户画像",
                        "topic": "个人偏好与协作习惯",
                        "memory_ids": [item["handle"] for item in new_items],
                    }
                ]
            }
        groups: dict[tuple[str, str], list[str]] = {}
        for item in new_items:
            key = ("工程实践", "排障与操作经验") if item["type"] == "experience" else ("核心知识", "系统事实与约束")
            groups.setdefault(key, []).append(item["handle"])
        return {
            "assignments": [{"domain": dom, "topic": top, "memory_ids": mids} for (dom, top), mids in groups.items()]
        }

    def _handle_catalog_summary(self, text: str) -> dict[str, Any]:
        items = _parse_item_blocks(_extract_section(text, "当前主题成员记忆", "Current Topic Entries"))
        snippets = [i["content"][:32] for i in items[:3] if i["content"]]
        summary = "；".join(snippets)[:120] if snippets else "汇集本节点关联的核心记忆条目"
        return {"update": True, "summary": summary}

    def _handle_catalog_split(self, text: str) -> dict[str, Any]:
        parent_raw = _extract_section(text, "所属领域", "Parent Domain").strip()
        parent_name = re.split(r"[（(]", parent_raw, maxsplit=1)[0].strip()
        orig_raw = _extract_section(text, "原主题信息", "Original Topic")
        topic_name = "核心主题"
        for line in orig_raw.splitlines():
            stripped = line.strip()
            if stripped.startswith(("名称：", "Name:")):
                val = stripped.split("：", 1)[-1] if stripped.startswith("名称：") else stripped.split(":", 1)[-1]
                topic_name = re.split(r"[（(]", val, maxsplit=1)[0].strip() or topic_name
                break
        siblings_raw = _extract_section(text, "同域已有其他主题", "Existing Sibling Topics")
        forbidden_names = {
            part.strip()
            for part in re.split(r"[、,\n]+", siblings_raw)
            if part.strip() and part.strip() not in ("（无）", "(none)")
        }
        if parent_name:
            forbidden_names.add(parent_name)

        samples = _parse_item_blocks(_extract_section(text, "代表记忆样本", "Representative Memory Samples"))
        has_frontend = any("前端" in s["content"] for s in samples)
        has_backend = any("后端" in s["content"] for s in samples)
        if has_frontend and has_backend:
            cand_a, sum_a = "前端常规组件", "涵盖前端常规组件渲染、表单校验与界面交互约束。"
            cand_b, sum_b = "后端深度架构", "涵盖后端分布式任务、状态机提交与架构约束。"
        else:
            clean_base = _FORBIDDEN_SPLIT_CHARS_RE.sub("", topic_name)[:8] or "常规"
            cand_a, sum_a = f"{clean_base}基础", f"涵盖{clean_base}相关的基础规范与常规记忆条目。"
            cand_b, sum_b = f"{clean_base}进阶", f"涵盖{clean_base}相关的深度实践与扩展记忆条目。"

        idx = 1
        while cand_a in forbidden_names or cand_b in forbidden_names:
            clean_base = _FORBIDDEN_SPLIT_CHARS_RE.sub("", topic_name)[:6] or "分支"
            cand_a = f"{clean_base}甲{idx}"
            cand_b = f"{clean_base}乙{idx}"
            idx += 1

        return {
            "split": True,
            "topics": [
                {"name": cand_a, "summary": sum_a},
                {"name": cand_b, "summary": sum_b},
            ],
        }


class FakeLLMInvokerFactory:
    """单测与本地离线开发用 LLMInvoker 工厂（直接驱动真实 aidev_memory 算法闭环）。"""

    def __init__(self, invoker: FakeLLMInvoker | None = None) -> None:
        self.invoker = invoker or FakeLLMInvoker()

    def make_invoker(self, *, tenant_id: str, actor_id: str = "", caller_app_id: str = "") -> FakeLLMInvoker:
        del tenant_id, actor_id, caller_app_id
        return self.invoker
