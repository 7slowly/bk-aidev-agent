"""CatalogService 单元测试：一站式目录更新（分池规划与拆单重放、超限主题先压后拆、画像域解限、原子回滚与覆盖校验）及 6 级降级渲染。"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest
from aidev_memory.enums import CatalogMode, DeriveMode, MemoryLayer, MemoryType
from aidev_memory.exceptions import CatalogCoverageError, InvalidInputError
from aidev_memory.packages.byte_budget import utf8_bytes
from aidev_memory.protocols import (
    AlgorithmConfig,
    CatalogDomain,
    CatalogSnapshot,
    CatalogTopic,
    CompactCommitResult,
    MemoryInput,
    MergedSourceDraft,
    RuntimeHooks,
)
from aidev_memory.services.catalog import CatalogService, ToolHandleMap
from aidev_memory.telemetry import LLMAttempt

from ...conftest import ScriptedLLM


def test_update_partial_salvage_dedup_fallback_and_unchanged_baseline_reuse() -> None:
    cfg = AlgorithmConfig(max_retries=0, catalog_plan_batch_size=4)
    svc = CatalogService(cfg)

    records = [
        MemoryInput(memory_id="f-1", layer=MemoryLayer.SOURCE, memory_type=MemoryType.FACT, content="网关架构方案"),
        MemoryInput(memory_id="f-2", layer=MemoryLayer.SOURCE, memory_type=MemoryType.FACT, content="存储选型方案"),
        MemoryInput(
            memory_id="p-1",
            layer=MemoryLayer.SOURCE,
            memory_type=MemoryType.USER_PROFILE,
            content="用户的职位是架构师。",
        ),
    ]

    attempts: list[LLMAttempt] = []
    llm = ScriptedLLM(
        {
            "catalog_update_plan": [
                # 普通池首次规划：m1 合法落位，m2 被遗漏触发 PartialCatalogPlan -> 随后对 m2 逐条拆单重放
                {"assignments": [{"domain": "技术架构", "topic": "网关设计", "memory_ids": ["m1"]}]},
                # 单条重放 m2（此时句柄编为 m1）故意返回重复归类，验证 dedup_single_catalog_assignment 兜底落位
                {
                    "assignments": [
                        {"domain": "技术架构", "topic": "存储架构", "memory_ids": ["m1"]},
                        {"domain": "技术架构", "topic": "网关设计", "memory_ids": ["m1"]},
                    ]
                },
                # 画像池规划
                {"assignments": [{"domain": "用户画像", "topic": "职业身份", "memory_ids": ["m1"]}]},
            ],
            "catalog_update_topic": [
                {"update": True, "summary": "网关架构与路由策略。"},
                {"update": True, "summary": "存储选型与容量规划。"},
                {"update": True, "summary": "用户的基础职业身份。"},
            ],
            "catalog_update_domain": [
                {"update": True, "summary": "系统整体技术架构决策。"},
                {"update": True, "summary": "用户的身份、偏好与习惯。"},
            ],
        }
    )

    snap_res = svc.update(records, llm=llm, hooks=RuntimeHooks(on_llm_attempt=attempts.append))
    assert snap_res.unassigned_ids == ()
    assert any("dedup_single_catalog_assignment" in att.fallbacks_applied for att in attempts)
    assert snap_res.changed is True
    assert "[2]" in snap_res.rendered_summary
    assert "[1]" in snap_res.rendered_summary

    # 无任何变更再次更新时零 LLM 调用、直接复用 baseline 且 changed=False
    same_res = svc.update(records, baseline=snap_res.snapshot, llm=ScriptedLLM())
    assert same_res.changed is False
    assert same_res.snapshot is snap_res.snapshot


def test_update_oversized_topics_compacts_source_and_derived_and_splits_profile_domain() -> None:
    # 验证一站式 update：增量落入超限主题 -> 阶段 1 同时合并 source 与 derived -> 阶段 2 画像域无视 catalog_domain_max_topics=1 拆分
    cfg = AlgorithmConfig(
        max_retries=0,
        catalog_topic_compact_threshold=19,
        catalog_domain_max_topics=1,
        catalog_plan_batch_size=30,
    )
    svc = CatalogService(cfg)
    base_time = datetime(2026, 6, 1, 8, 0, tzinfo=UTC)

    records: dict[str, MemoryInput] = {}
    vecs: dict[str, list[float]] = {}
    dim = 25
    for idx in range(22):
        mid = f"p-{idx}"
        is_derived = idx == 1
        records[mid] = MemoryInput(
            memory_id=mid,
            layer=MemoryLayer.DERIVED if is_derived else MemoryLayer.SOURCE,
            memory_type=MemoryType.USER_PROFILE,
            content=f"用户画像条目 {idx}",
            derive_mode=DeriveMode.IN_DOMAIN if is_derived else None,
            from_refs=("ext-1", "ext-2") if is_derived else (),
            created_at=base_time + timedelta(hours=idx),
        )
        axis = 0 if idx in (0, 1) else idx
        vec = [0.0] * dim
        vec[axis] = 1.0
        vecs[mid] = vec

    records["p-sib"] = MemoryInput(
        memory_id="p-sib",
        layer=MemoryLayer.SOURCE,
        memory_type=MemoryType.USER_PROFILE,
        content="用户偏好使用中文沟通。",
        created_at=base_time,
    )
    sib_vec = [0.0] * dim
    sib_vec[24] = 1.0
    vecs["p-sib"] = sib_vec

    # 基线快照已含 p-0..p-20（21 条），新增 p-21 落入 top-big 触发增量超限治理
    baseline = CatalogSnapshot(
        snapshot_id="snap-base",
        domains=(
            CatalogDomain(
                domain_id="dom-prof",
                name="用户画像",
                summary="用户的身份、偏好与习惯。",
                topic_ids=("top-big", "top-sibling"),
                is_profile=True,
            ),
        ),
        topics=(
            CatalogTopic(
                topic_id="top-big",
                domain_id="dom-prof",
                name="综合偏好",
                summary="超大画像主题。",
                memory_ids=tuple(f"p-{idx}" for idx in range(21)),
                is_profile=True,
            ),
            CatalogTopic(
                topic_id="top-sibling",
                domain_id="dom-prof",
                name="语言偏好",
                summary="兄弟主题。",
                memory_ids=("p-sib",),
                is_profile=True,
            ),
        ),
    )

    merged_commits: list[tuple[str, tuple[MergedSourceDraft, ...]]] = []

    def on_compact(topic_id: str, drafts: tuple[MergedSourceDraft, ...]) -> CompactCommitResult:
        merged_commits.append((topic_id, drafts))
        merged_rec = MemoryInput(
            memory_id="p-merged",
            layer=MemoryLayer.SOURCE,
            memory_type=MemoryType.USER_PROFILE,
            content=drafts[0].content,
            created_at=base_time,
        )
        merged_vec = [0.0] * dim
        merged_vec[0] = 1.0
        return CompactCommitResult(
            added_records=(merged_rec,),
            removed_ids=drafts[0].from_refs,
            added_vectors={"p-merged": merged_vec},
        )

    def reassign_plan_reply(req):  # type: ignore[no-untyped-def]
        handles = re.findall(r"\[(m\d+)\s*\|", req.user_prompt)
        half = len(handles) // 2
        return {
            "assignments": [
                {"domain": "用户画像", "topic": "t1", "memory_ids": handles[:half]},
                {"domain": "用户画像", "topic": "t2", "memory_ids": handles[half:]},
            ]
        }

    llm = ScriptedLLM(
        {
            "catalog_update_plan": [
                # 1) 新增 p-21 规划落入已有主题 t1（top-big）
                {"assignments": [{"domain": "用户画像", "topic": "t1", "memory_ids": ["m1"]}]},
                # 2) 阶段 2 拆分子主题后的 fixed 重分配
                reassign_plan_reply,
            ],
            "source_memory_merge": [
                {
                    "memories": [
                        {
                            "type": "user_profile",
                            "content": "合并后的用户画像条目（含原 source 与 derived）。",
                            "from_refs": ["m1", "m2"],
                        }
                    ]
                }
            ],
            "catalog_split_topic": [
                {
                    "split": True,
                    "topics": [
                        {"name": "评审参与习惯", "summary": "技术评审中的参与方式（含安全词“参与”不误拦）。"},
                        {"name": "沟通风格偏好", "summary": "日常协作沟通偏好。"},
                    ],
                }
            ],
            "catalog_update_domain": [
                {"update": True, "summary": "用户的评审参与习惯、沟通偏好与语言偏好。"},
            ],
        }
    )

    res = svc.update(
        list(records.values()),
        baseline=baseline,
        llm=llm,
        mode=CatalogMode.INCREMENTAL,
        vectors=vecs,
        on_compact_merge=on_compact,
        now=base_time,
    )
    assert len(merged_commits) == 1
    assert set(merged_commits[0][1][0].from_refs) == {"p-0", "p-1"}
    assert res.compacted_topic_ids == ("top-big",)
    assert res.split_topic_ids == ("top-big",)
    assert res.changed is True
    topic_names = [top.name for top in res.snapshot.topics]
    assert "综合偏好" not in topic_names
    assert "评审参与习惯" in topic_names
    assert "沟通风格偏好" in topic_names
    assert "语言偏好" in topic_names
    snapshot_members = {mid for top in res.snapshot.topics for mid in top.memory_ids}
    assert "p-merged" in snapshot_members
    assert "p-0" not in snapshot_members and "p-1" not in snapshot_members


def test_update_atomic_rollback_on_reassignment_failure_and_coverage_error() -> None:
    cfg = AlgorithmConfig(max_retries=0, catalog_topic_compact_threshold=19, catalog_plan_batch_size=25)
    svc = CatalogService(cfg)
    base_time = datetime(2026, 6, 1, 8, 0, tzinfo=UTC)

    records = [
        MemoryInput(
            memory_id=f"f-{idx}",
            layer=MemoryLayer.SOURCE,
            memory_type=MemoryType.FACT,
            content=f"事实记录 {idx}",
            created_at=base_time + timedelta(minutes=idx),
        )
        for idx in range(20)
    ]
    baseline = CatalogSnapshot(
        snapshot_id="s-base",
        domains=(CatalogDomain(domain_id="d1", name="研发项目", summary="项目域", topic_ids=("t-big",)),),
        topics=(
            CatalogTopic(
                topic_id="t-big",
                domain_id="d1",
                name="全量进展",
                summary="原主题摘要",
                memory_ids=tuple(f"f-{idx}" for idx in range(19)),
            ),
        ),
    )

    # 拆分提案成功，但重分配阶段异常失败 -> 验证整主题原子回滚保持 t-big 原状并正常产出包含 20 条成员的快照
    llm = ScriptedLLM(
        {
            "catalog_update_plan": [
                {"assignments": [{"domain": "d1", "topic": "t1", "memory_ids": ["m1"]}]},
                RuntimeError("reassignment llm outage"),
            ],
            "catalog_split_topic": [
                {
                    "split": True,
                    "topics": [
                        {"name": "后端进展", "summary": "后端模块进展。"},
                        {"name": "前端进展", "summary": "前端模块进展。"},
                    ],
                }
            ],
            "catalog_update_topic": [{"update": False, "summary": "原主题摘要"}],
        }
    )
    res = svc.update(records, baseline=baseline, llm=llm, enable_compact=False)
    assert res.split_topic_ids == ()
    assert len(res.snapshot.topics) == 1
    assert res.snapshot.topics[0].topic_id == "t-big"
    assert len(res.snapshot.topics[0].memory_ids) == 20

    # 若宿主 on_compact_merge 误删跨主题活跃记忆破坏全量无重无漏不变量，定稿校验抛出 CatalogCoverageError
    two_topic_base = CatalogSnapshot(
        snapshot_id="s-two",
        domains=(CatalogDomain(domain_id="d1", name="研发项目", summary="项目域", topic_ids=("t-big", "t-other")),),
        topics=(
            CatalogTopic(
                topic_id="t-big",
                domain_id="d1",
                name="全量进展",
                summary="原主题摘要",
                memory_ids=tuple(f"f-{idx}" for idx in range(19)),
            ),
            CatalogTopic(
                topic_id="t-other",
                domain_id="d1",
                name="独立主题",
                summary="其他主题",
                memory_ids=("f-other",),
            ),
        ),
    )
    vecs = {f"f-{idx}": [1.0, 0.0] for idx in range(20)}
    vecs["f-other"] = [0.0, 1.0]
    all_records = [
        *records,
        MemoryInput(memory_id="f-other", layer=MemoryLayer.SOURCE, memory_type=MemoryType.FACT, content="跨主题记录"),
    ]
    bad_compact_llm = ScriptedLLM(
        {
            "catalog_update_plan": [{"assignments": [{"domain": "d1", "topic": "t1", "memory_ids": ["m1"]}]}],
            "source_memory_merge": [{"memories": [{"type": "fact", "content": "合并事实", "from_refs": ["m1", "m2"]}]}],
            "catalog_update_topic": [{"update": False, "summary": "原主题摘要"}],
        }
    )

    def broken_on_compact(_tid: str, _drafts: tuple[MergedSourceDraft, ...]) -> CompactCommitResult:
        # 故意把另一主题的 f-other 误报进 removed_ids，导致快照覆盖集与预期活跃集冲突
        return CompactCommitResult(
            added_records=(),
            removed_ids=("f-other",),
        )

    with pytest.raises(CatalogCoverageError):
        svc.update(
            all_records,
            baseline=two_topic_base,
            llm=bad_compact_llm,
            vectors=vecs,
            on_compact_merge=broken_on_compact,
            enable_split=False,
        )


def test_render_summary_six_level_degradation_and_tool_handle_map() -> None:
    svc = CatalogService()
    snap = CatalogSnapshot(
        snapshot_id="s-1",
        domains=(
            CatalogDomain(
                domain_id="dom-b",
                name="后端工程",
                summary="涵盖微服务网关与数据库治理架构。包含核心高可用规范。",
                topic_ids=("top-1", "top-2"),
            ),
            CatalogDomain(
                domain_id="dom-a",
                name="用户画像",
                summary="用户的身份、偏好和习惯。",
                topic_ids=("top-p",),
                is_profile=True,
            ),
        ),
        topics=(
            CatalogTopic(
                topic_id="top-1",
                domain_id="dom-b",
                name="网关治理",
                summary="超时熔断与限流配置细则。",
                memory_ids=("m1", "m2"),
            ),
            CatalogTopic(
                topic_id="top-2",
                domain_id="dom-b",
                name="数据库运维",
                summary="慢查询索引优化与主从切换。",
                memory_ids=("m3",),
            ),
            CatalogTopic(
                topic_id="top-p",
                domain_id="dom-a",
                name="职业身份",
                summary="后端技术负责人。",
                memory_ids=("m4",),
                is_profile=True,
            ),
        ),
    )
    hmap = ToolHandleMap()
    full_text = svc.render_summary(snap, ranked_domain_ids=["dom-b"], handle_map=hmap)
    assert full_text.startswith("后端工程 (d1) [3]")
    assert "  网关治理 (t1) [2] 超时熔断与限流配置细则。" in full_text
    assert "用户画像 (d2) [1]" in full_text
    assert hmap.resolve("d1", "d") == "dom-b"
    assert hmap.resolve_many(["t1", "t2"], "t") == ["top-1", "top-2"]

    with pytest.raises(InvalidInputError):
        hmap.resolve("d1", "t")

    # 逐级压测 UTF-8 字节预算严格不超限
    full_bytes = utf8_bytes(full_text)
    for budget in (full_bytes, 260, 180, 120, 80, 40, 10, 0):
        degraded = svc.render_summary(snap, max_bytes=budget)
        assert utf8_bytes(degraded) <= budget
    assert svc.render_summary(snap, max_bytes=0) == ""
