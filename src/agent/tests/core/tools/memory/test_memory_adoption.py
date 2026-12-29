# -*- coding: utf-8 -*-
"""MemoryAdoptionAuditor 与 FailureCooldown 公开接口单测及向后兼容导出核对。"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage

from aidev_agent.core.tools import memory as memory_module
from aidev_agent.core.tools import memory_adoption, memory_tools
from aidev_agent.core.tools.memory_adoption import (
    FailureCooldown,
    L0SnapshotCache,
    MemoryAdoptionAuditor,
    extract_message_text,
)
from aidev_agent.core.tools.memory_client import MemoryClient


class _FakeTransport:
    """最小内存传输适配器，记录 cite 调用并可注入单条失败。"""

    def __init__(self) -> None:
        self.cited: list[str] = []
        self.fail_on: dict[str, Exception] = {}

    def memory_request(
        self,
        method: str,
        subpath: str,
        *,
        username: str,
        agent_code: str = "",
        payload: dict | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> dict:
        del username, agent_code, payload, headers, timeout
        if subpath in self.fail_on:
            raise self.fail_on[subpath]
        if method == "POST" and subpath.endswith("/cite"):
            mid = subpath.split("/")[1]
            self.cited.append(mid)
            return {"cited": True, "memory_id": mid}
        raise AssertionError(f"未预期请求: {method} {subpath}")


def test_memory_module_preserves_backward_compatible_reexports():
    """拆分后的三个子模块公开符号仍统一从 aidev_agent.core.tools.memory 导出。"""
    for symbol in (
        "FailureCooldown",
        "L0SnapshotCache",
        "MemoryAdoptionAuditor",
        "audit_model",
        "extract_message_text",
        "is_complete_ai_message",
    ):
        assert getattr(memory_module, symbol) is getattr(memory_adoption, symbol)

    for symbol in (
        "TOOL_NAMES",
        "READ_ONLY_TOOL_NAMES",
        "MemorySaveTool",
        "MemorySearchArgs",
        "MemoryReadArgs",
        "MemoryBrowseArgs",
        "MemorySaveArgs",
        "MemoryForgetArgs",
        "build_memory_tools",
    ):
        assert getattr(memory_module, symbol) is getattr(memory_tools, symbol)


def test_auditor_referenced_ids_dedupes_truncates_and_parses_think_fenced_json():
    model = MagicMock()
    model.invoke.return_value = AIMessage(
        content='<think>判断仅采用 m-2</think>\n```json\n{"memory_ids": ["m-2", "m-2"]}\n```'
    )
    auditor = MemoryAdoptionAuditor(reference_model=model, reference_timeout=1.5)
    candidates = [
        {"memory_id": "m-1", "summary": "S" * 900},
        {"memory_id": "m-1", "summary": "ignored-dup", "details": "D" * 900},
        {"memory_id": "m-2", "summary": "short"},
    ]

    cited = auditor.referenced_ids(AIMessage(content="按 m-2 执行"), candidates)
    assert cited == ["m-2"]

    sent = json.loads(model.invoke.call_args.args[0][1].content)["memories"]
    assert [item["memory_id"] for item in sent] == ["m-1", "m-2"]
    assert len(sent[0]["summary"]) == 600
    assert len(sent[0]["details"]) == 600


def test_auditor_report_adoption_handles_404_skip_transient_break_and_403_cooldown():
    candidates = [{"memory_id": mid, "summary": mid} for mid in ("m-1", "m-2", "m-3")]
    answer = AIMessage(content="ok", additional_kwargs={"memory_references": ["m-1", "m-2", "m-3"]})

    # 单条 404 跳过，继续上报后续条目
    t_404 = _FakeTransport()
    err_404 = RuntimeError("not found")
    err_404.response = SimpleNamespace(status_code=404)
    t_404.fail_on["records/m-1/cite"] = err_404
    auditor = MemoryAdoptionAuditor(best_effort=True)
    reported = auditor.report_adoption(MemoryClient(t_404, "alice", "ag", 5.0), answer, candidates)
    assert reported == ["m-2", "m-3"]
    assert t_404.cited == ["m-2", "m-3"]

    # 5xx / 超时等传输故障立即熔断剩余上报
    t_timeout = _FakeTransport()
    t_timeout.fail_on["records/m-1/cite"] = TimeoutError("upstream timeout")
    reported_timeout = auditor.report_adoption(MemoryClient(t_timeout, "alice", "ag", 5.0), answer, candidates)
    assert reported_timeout == []
    assert t_timeout.cited == []

    # 403 立即熔断并在冷却表中记录 permission 抑制
    t_403 = _FakeTransport()
    err_403 = RuntimeError("forbidden")
    err_403.response = SimpleNamespace(status_code=403)
    t_403.fail_on["records/m-1/cite"] = err_403
    cooldown = FailureCooldown()
    key = (id(t_403), "t-1", "ag", "alice")
    auditor_403 = MemoryAdoptionAuditor(cooldown=cooldown, permission_cooldown_seconds=60.0, best_effort=True)
    reported_403 = auditor_403.report_adoption(
        MemoryClient(t_403, "alice", "ag", 5.0), answer, candidates, cooldown_key=key
    )
    assert reported_403 == []
    assert cooldown.active_kind(key) == "permission"


def test_auditor_rejects_hallucinated_id_and_invalid_timeout():
    auditor = MemoryAdoptionAuditor(best_effort=False)
    answer = AIMessage(content="ok", additional_kwargs={"memory_references": ["m-fake"]})
    with pytest.raises(ValueError, match="retrieved in this answer round"):
        auditor.referenced_ids(answer, [{"memory_id": "m-real"}])

    with pytest.raises(ValueError, match="reference_timeout"):
        MemoryAdoptionAuditor(reference_timeout=0)


def test_failure_cooldown_permission_takes_precedence_over_outage():
    now = [100.0]
    cooldown = FailureCooldown(clock=lambda: now[0])
    key = (1, "t", "a", "alice")
    cooldown.record(key, 60.0, kind="permission")
    cooldown.record(key, 10.0, kind="outage")
    assert cooldown.active_kind(key) == "permission"
    now[0] = 120.0
    assert cooldown.is_suppressed(key, include_outage=False) is True
    now[0] = 161.0
    assert cooldown.active_kind(key) is None


def test_extract_message_text_handles_plain_and_multimodal_blocks():
    assert extract_message_text("  verbatim \n") == "  verbatim \n"
    assert extract_message_text(["line1", {"type": "image_url"}, {"type": "text", "text": "line2"}]) == "line1\nline2"
    assert extract_message_text(None) == ""


def test_l0_snapshot_cache_freezes_expires_and_bounds_capacity():
    now = [10.0]
    cache = L0SnapshotCache(max_entries=2, ttl_seconds=60.0, clock=lambda: now[0])
    k1 = ("rm", "t1", "alice", "ag", "s1")
    k2 = ("rm", "t1", "alice", "ag", "s2")
    k3 = ("rm", "t1", "alice", "ag", "s3")

    cache.freeze(k1, profiles=[{"memory_id": "p1"}], catalog_text="cat-1")
    # 有效期内重复 freeze 保持 Turn-0 快照不可变
    cache.freeze(k1, profiles=[{"memory_id": "p2"}], catalog_text="cat-2")
    assert cache.get(k1) == {"profiles": [{"memory_id": "p1"}], "catalog_text": "cat-1"}

    # 超出容量上限淘汰最旧条目
    cache.freeze(k2, profiles=[], catalog_text="cat-2")
    cache.freeze(k3, profiles=[], catalog_text="cat-3")
    assert cache.get(k1) is None
    assert cache.get(k2) is not None
    assert cache.get(k3) is not None

    # TTL 过期后自动失效，允许新会话重新拉取
    now[0] = 71.0
    assert cache.get(k2) is None
    cache.freeze(k2, profiles=[{"memory_id": "p-new"}], catalog_text="cat-new")
    assert cache.get(k2) == {"profiles": [{"memory_id": "p-new"}], "catalog_text": "cat-new"}
