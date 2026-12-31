"""MemoryDerivationService 单元测试：行为模式提取、手动整理（派生/失效合并）、自动派生、错误隔离与两阶段复核。"""

from __future__ import annotations

from aidev_memory.enums import DeriveMode, MemoryLayer, MemoryType, OrganizeRoute, ReviewAction
from aidev_memory.protocols import AlgorithmConfig, MemoryInput, RuntimeHooks
from aidev_memory.services.derivation import MemoryDerivationService
from aidev_memory.telemetry import LLMAttempt

from ...conftest import ScriptedLLM


def test_extract_behavior_and_derive_manually() -> None:
    svc = MemoryDerivationService()

    # 非 experience 源记忆不调用 LLM，直接返回 None 行为模式
    fact_src = MemoryInput(memory_id="f-1", layer=MemoryLayer.SOURCE, memory_type=MemoryType.FACT, content="普通事实")
    assert svc.extract_behavior(fact_src, llm=ScriptedLLM()).behavior_pattern is None

    exp_src = MemoryInput(
        memory_id="e-1",
        layer=MemoryLayer.SOURCE,
        memory_type=MemoryType.EXPERIENCE,
        content="场景：灰度发布异常\n做法：先冻结流量再对比新旧版本错误码。",
    )
    llm = ScriptedLLM(
        {
            "extract_behavior_pattern": [{"behavior_pattern": "变更异常时先止损隔离流量，再做基线差异对比"}],
            "dream_derive": [
                {
                    "memories": [
                        {
                            "type": "user_profile",
                            "content": "用户在排查生产异常时习惯先止损再定位根因。",
                            "from_refs": ["m1", "m2"],
                        }
                    ]
                }
            ],
        }
    )
    beh = svc.extract_behavior(exp_src, llm=llm)
    assert beh.memory_id == "e-1"
    assert beh.behavior_pattern == "变更异常时先止损隔离流量，再做基线差异对比"

    # 1) 手动派生（invalidate_sources=False）：保留原记忆有效，产出 0..N 条 derived 草稿
    prof_1 = MemoryInput(
        memory_id="p-1", layer=MemoryLayer.SOURCE, memory_type=MemoryType.USER_PROFILE, content="画像源一"
    )
    prof_2 = MemoryInput(
        memory_id="p-2", layer=MemoryLayer.SOURCE, memory_type=MemoryType.USER_PROFILE, content="画像源二"
    )
    manual_res = svc.derive_manually([prof_1, prof_2], llm=llm, invalidate_sources=False)
    assert manual_res.route == OrganizeRoute.DERIVE
    assert manual_res.source_memory_ids == ("p-1", "p-2")
    assert manual_res.invalidated_ids == ()
    assert manual_res.untouched_ids == ("p-1", "p-2")
    assert len(manual_res.drafts) == 1
    assert manual_res.drafts[0].layer == MemoryLayer.DERIVED
    assert manual_res.drafts[0].derive_mode == DeriveMode.IN_DOMAIN
    assert manual_res.drafts[0].from_refs == ("p-1", "p-2")

    # 2) 手动失效整理（invalidate_sources=True）：走 source_memory_merge(target_type=None) 合并，仅将实际合入项列入 invalidated_ids
    merge_llm = ScriptedLLM(
        {
            "source_memory_merge": [
                {
                    "memories": [
                        {
                            "type": "user_profile",
                            "content": "整合后的用户稳定评审习惯。",
                            "from_refs": ["m1", "m2"],
                        }
                    ]
                }
            ]
        }
    )
    prof_3 = MemoryInput(memory_id="p-3", layer=MemoryLayer.SOURCE, memory_type=MemoryType.FACT, content="无关孤立事实")
    manual_merge_res = svc.derive_manually([prof_1, prof_2, prof_3], llm=merge_llm, invalidate_sources=True)
    assert manual_merge_res.route == OrganizeRoute.MERGE
    assert len(manual_merge_res.drafts) == 1
    assert manual_merge_res.drafts[0].layer == MemoryLayer.SOURCE
    assert manual_merge_res.drafts[0].from_refs == ("p-1", "p-2")
    assert manual_merge_res.invalidated_ids == ("p-1", "p-2")
    assert manual_merge_res.untouched_ids == ("p-3",)

    # 3) 模型判定不符合派生或合并条件时，两条路径均允许合法返回 0 条草稿且原记忆全部保留不失效
    empty_derive_llm = ScriptedLLM({"dream_derive": [{"memories": []}]})
    empty_derive_res = svc.derive_manually([prof_1, prof_2], llm=empty_derive_llm, invalidate_sources=False)
    assert empty_derive_res.route == OrganizeRoute.DERIVE
    assert empty_derive_res.drafts == ()
    assert empty_derive_res.invalidated_ids == ()
    assert empty_derive_res.untouched_ids == ("p-1", "p-2")

    empty_merge_llm = ScriptedLLM({"source_memory_merge": [{"memories": []}]})
    empty_merge_res = svc.derive_manually([prof_1, prof_3], llm=empty_merge_llm, invalidate_sources=True)
    assert empty_merge_res.route == OrganizeRoute.MERGE
    assert empty_merge_res.drafts == ()
    assert empty_merge_res.invalidated_ids == ()
    assert empty_merge_res.untouched_ids == ("p-1", "p-3")


def test_derive_automatically_clustering_cross_domain_and_error_isolation() -> None:
    cfg = AlgorithmConfig(max_retries=0)
    svc = MemoryDerivationService(cfg)

    pool = [
        MemoryInput(
            memory_id="e-1",
            layer=MemoryLayer.SOURCE,
            memory_type=MemoryType.EXPERIENCE,
            content="场景：MySQL 慢查询\n做法：先看执行计划再补联合索引。",
        ),
        MemoryInput(
            memory_id="e-2",
            layer=MemoryLayer.SOURCE,
            memory_type=MemoryType.EXPERIENCE,
            content="场景：PostgreSQL 慢查询\n做法：先分析 EXPLAIN BUFFERS 再调整索引。",
        ),
        MemoryInput(
            memory_id="e-3",
            layer=MemoryLayer.SOURCE,
            memory_type=MemoryType.EXPERIENCE,
            content="场景：前端首屏卡顿\n做法：先录制火焰图定位长任务再拆分包体积。",
        ),
    ]
    # e-1 与 e-2 正文相似(0.80 in [0.55, 0.92)，同域簇)；e-1 与 e-3 正文正交(<0.60)但行为高度相似(>0.70，跨域簇)
    content_vecs = {
        "e-1": [1.0, 0.0, 0.0],
        "e-2": [0.80, 0.60, 0.0],
        "e-3": [0.0, 1.0, 0.0],
    }
    behavior_vecs = {
        "e-1": [1.0, 0.0],
        "e-2": [0.5, 0.86],
        "e-3": [0.96, 0.28],
    }

    # 第一组（同域）模拟网关报错被隔离记录，第二组（跨域）正常产出跨域经验
    llm = ScriptedLLM(
        {
            "dream_derive": [
                RuntimeError("in-domain upstream timeout"),
                {
                    "memories": [
                        {
                            "type": "experience",
                            "content": "场景：性能瓶颈优化\n做法：先采集可观测剖析证据定位热点，再实施针对性优化。",
                            "from_refs": ["m1", "m2"],
                        }
                    ]
                },
            ]
        }
    )

    auto_res = svc.derive_automatically(
        ["e-1"],
        pool,
        llm=llm,
        content_vectors=content_vecs,
        behavior_vectors=behavior_vecs,
        isolate_group_errors=True,
    )
    assert len(auto_res.groups) == 2
    assert auto_res.groups[0].derive_mode == DeriveMode.IN_DOMAIN
    assert auto_res.groups[1].derive_mode == DeriveMode.CROSS_DOMAIN
    assert len(auto_res.failed_groups) == 1
    assert auto_res.failed_groups[0].group.derive_mode == DeriveMode.IN_DOMAIN
    assert len(auto_res.candidates) == 1
    assert auto_res.candidates[0].derive_mode == DeriveMode.CROSS_DOMAIN
    assert set(auto_res.candidates[0].from_refs) == {"e-1", "e-3"}

    # 严格对齐 aidev-memory：缺失正文向量且未提供 embed 回调时直接返回空结果，不硬凑伪同域簇
    no_vec_res = svc.derive_automatically(["e-1"], pool[:2], llm=ScriptedLLM())
    assert no_vec_res.groups == ()
    assert no_vec_res.candidates == ()


def test_review_derived_short_circuit_and_two_stage_rewrite() -> None:
    svc = MemoryDerivationService()
    derived = MemoryInput(
        memory_id="d-1",
        layer=MemoryLayer.DERIVED,
        memory_type=MemoryType.EXPERIENCE,
        content="场景：线上发布校验\n做法：执行全量回归后切流。",
        derive_mode=DeriveMode.IN_DOMAIN,
        from_refs=("s-dead", "s-1", "s-2"),
    )
    src_1 = MemoryInput(memory_id="s-1", layer=MemoryLayer.SOURCE, memory_type=MemoryType.EXPERIENCE, content="有效源1")
    src_2 = MemoryInput(memory_id="s-2", layer=MemoryLayer.SOURCE, memory_type=MemoryType.EXPERIENCE, content="有效源2")

    # 1) 有效支撑源不足门槛（仅剩 1 条）-> 零 LLM 调用直接短路 INVALIDATE
    short_plan = svc.review_derived(derived, [src_1], llm=ScriptedLLM())
    assert short_plan.action == ReviewAction.INVALIDATE

    # 2) 两阶段 UPDATE 复核：过滤已失效 s-dead 幽灵句柄 + 阶段二省略 type 触发 fill_review_rewrite_type 兜底
    attempts: list[LLMAttempt] = []
    llm = ScriptedLLM(
        {
            "dream_review": [
                {
                    "action": "UPDATE",
                    "from_refs": ["m1", "m2"],
                    "reason": "原支撑源 s-dead 已作废，需收窄适用范围",
                }
            ],
            "dream_review_rewrite": [
                {
                    "replacement": {
                        "content": "场景：核心服务发布校验\n做法：执行核心链路冒烟与金丝雀观测后切流。",
                        "conditions": "K8s 生产集群",
                    }
                }
            ],
        }
    )
    plan = svc.review_derived(
        derived,
        [src_1, src_2],
        llm=llm,
        hooks=RuntimeHooks(on_llm_attempt=attempts.append),
    )
    assert plan.action == ReviewAction.UPDATE
    assert plan.selected_from_refs == ("s-1", "s-2")
    assert plan.replacement_content is not None
    assert plan.replacement_conditions == "K8s 生产集群"
    # 待复核记忆头部的 from_refs 只展示存活的 m1,m2，不包含 s-dead
    assert "from_refs=m1,m2" in llm.requests[0].user_prompt
    assert "fill_review_rewrite_type" in attempts[1].fallbacks_applied
