"""MemoryIngestionService 单元测试：显式写入准备、记忆消解（length_usage 注入、append_details 免重写拼接与派生延迟加载）。"""

from __future__ import annotations

from datetime import datetime

import pytest
from aidev_memory.enums import DeriveMode, MemoryLayer, MemoryType, ResolveAction, UpdateMode
from aidev_memory.exceptions import InvalidInputError
from aidev_memory.protocols import (
    AlgorithmConfig,
    DerivedSourceBundle,
    MemoryDraft,
    MemoryInput,
    RuntimeHooks,
)
from aidev_memory.services.ingestion import MemoryIngestionService
from aidev_memory.telemetry import LLMAttempt

from ...conftest import ScriptedLLM


def test_prepare_write_structured_and_unstructured() -> None:
    svc = MemoryIngestionService()

    # 1) 指定 memory_type：纯本地结构与长度校验，零 LLM 调用（脱敏由后台统一处理）
    structured = svc.prepare_write(
        "2026-06-15 确认网关限流阈值为 2000 QPS",
        memory_type=MemoryType.FACT,
        details="qps_limit: 2000\nburst: 500",
    )
    assert len(structured) == 1
    assert structured[0].memory_type == MemoryType.FACT
    assert structured[0].details == "qps_limit: 2000\nburst: 500"

    # 2) 未指定 memory_type：调用 extract_write_memories 抽取 1..N 条草稿；空数组触发校验重试以保底至少 1 条
    llm = ScriptedLLM(
        {
            "extract_write_memories": [
                {"memories": []},
                {
                    "memories": [
                        {"type": "user_profile", "content": "用户在技术评审时偏好先看压测数据。"},
                        {
                            "type": "experience",
                            "content": "场景：排查网关偶发 502\n做法：优先核对上游 keepalive 超时配置。",
                            "conditions": "Nginx Ingress 环境",
                        },
                    ]
                },
            ]
        }
    )
    extracted = svc.prepare_write(
        "评审先看压测数据；Nginx 502 优先核对上游 keepalive", write_date="2026-06-15", llm=llm
    )
    assert len(llm.requests) == 2
    assert len(extracted) == 2
    assert extracted[0].memory_type == MemoryType.USER_PROFILE
    assert extracted[1].conditions == "Nginx Ingress 环境"


def test_memory_write_guide_bilingual_limits_and_subset() -> None:
    zh_svc = MemoryIngestionService(AlgorithmConfig(profile_content_max_chars=240, fact_details_max_chars=3600))
    zh_guide = zh_svc.memory_write_guide()
    assert "#### 记忆正文通用写作规范" in zh_guide
    assert "#### 记忆类型：user_profile（用户画像）" in zh_guide
    assert "#### 记忆类型：fact（事实）" in zh_guide
    assert "#### 记忆类型：experience（经验）" in zh_guide
    assert "上限 240 字符" in zh_guide
    assert "落盘上限 3600 字符" in zh_guide
    assert "{profile_content_max_chars}" not in zh_guide
    assert "{fact_details_max_chars}" not in zh_guide

    exp_only = zh_svc.memory_write_guide(memory_types=(MemoryType.EXPERIENCE,))
    assert "#### 记忆正文通用写作规范" in exp_only
    assert "#### 记忆类型：experience（经验）" in exp_only
    assert "#### 记忆类型：user_profile（用户画像）" not in exp_only
    assert "#### 记忆类型：fact（事实）" not in exp_only

    en_svc = MemoryIngestionService(AlgorithmConfig.for_language("en"))
    en_guide = en_svc.memory_write_guide()
    assert "#### General Memory Writing Rules" in en_guide
    assert "#### Memory Type: user_profile" in en_guide
    assert "#### Memory Type: fact" in en_guide
    assert "#### Memory Type: experience" in en_guide
    assert "600" in en_guide
    assert "6000" in en_guide
    assert "800" in en_guide
    assert "{fact_content_max_chars}" not in en_guide
    assert not any("\u4e00" <= ch <= "\u9fff" for ch in en_guide)

    with pytest.raises(InvalidInputError):
        zh_svc.memory_write_guide(memory_types=())


def test_resolve_fast_paths_and_append_details_guards(base_now: datetime) -> None:
    svc = MemoryIngestionService()
    cand = MemoryDraft(
        layer=MemoryLayer.SOURCE,
        memory_type=MemoryType.FACT,
        content="项目排期更新：阶段二联调完成。",
        details="### 阶段二\n- 状态：已完成",
    )

    # 1) 归一化三字段完全一致 -> 零 LLM 调用直接 SKIP
    exact_match = MemoryInput(
        memory_id="m-exact",
        layer=MemoryLayer.SOURCE,
        memory_type=MemoryType.FACT,
        content="项目排期更新：阶段二联调完成。",
        details="### 阶段二\n- 状态：已完成",
    )
    res_skip = svc.resolve(cand, [exact_match], llm=ScriptedLLM())
    assert res_skip.action == ResolveAction.SKIP
    assert res_skip.target_memory_id == "m-exact"

    # 2) 相似度全部低于 resolve_min_sim -> 零 LLM 调用直接 ADD
    res_add = svc.resolve(
        cand,
        [MemoryInput(memory_id="m-far", layer=MemoryLayer.SOURCE, memory_type=MemoryType.FACT, content="无关记忆")],
        llm=ScriptedLLM(),
        candidate_vector=[1.0, 0.0],
        match_vectors={"m-far": [0.0, 1.0]},
    )
    assert res_add.action == ResolveAction.ADD
    assert res_add.final_draft == cand

    # 3) source UPDATE + update_mode="append"：注入 length_usage、仅发送末尾预览、剥离误抄末尾参考行并增量拼接
    old_target = MemoryInput(
        memory_id="m-old",
        layer=MemoryLayer.SOURCE,
        memory_type=MemoryType.FACT,
        content="项目排期：阶段一已完成。",
        details="### 阶段零\n- 立项通过\n---\n### 阶段一\n- 接口冻结完成",
        created_at=base_now,
        citation_count=5,
    )
    attempts: list[LLMAttempt] = []
    llm = ScriptedLLM(
        {
            "memory_resolve": [
                {
                    "action": "UPDATE",
                    "target": "m1",
                    "update_mode": "append",
                    "thought": "同项目排期增量补充",
                }
            ],
            "source_memory_merge": [
                {
                    "memories": [
                        {
                            "type": "fact",
                            "content": "项目排期：阶段一与阶段二均已完成。",
                            # 模拟模型在增量段开头误抄了旧明细末尾行 "- 接口冻结完成"
                            "details": "- 接口冻结完成\n### 阶段二\n- 状态：已完成",
                            "from_refs": ["m1", "candidate"],
                        }
                    ]
                }
            ],
        }
    )
    res_upd = svc.resolve(
        cand,
        [old_target],
        llm=llm,
        now=base_now,
        hooks=RuntimeHooks(on_llm_attempt=attempts.append),
    )
    assert res_upd.action == ResolveAction.UPDATE
    assert res_upd.target_memory_id == "m-old"
    assert res_upd.update_mode == UpdateMode.APPEND
    assert res_upd.final_draft is not None
    assert res_upd.final_draft.from_refs == ("m-old",)
    # 验证 length_usage 注入与 append_details 合并模式提示已传入 LLM
    assert "长度占比=正文" in llm.requests[0].user_prompt
    assert "已有明细共 2 段" in llm.requests[1].user_prompt
    # 验证旧明细首段完好保留，误抄的 "- 接口冻结完成" 未重复出现，新阶段二成功拼接
    assert res_upd.final_draft.details == (
        "### 阶段零\n- 立项通过\n---\n### 阶段一\n- 接口冻结完成\n---\n### 阶段二\n- 状态：已完成"
    )
    assert "ignore_resolve_extra_keys" in attempts[0].fallbacks_applied


def test_resolve_derived_lazy_loader(base_now: datetime) -> None:
    svc = MemoryIngestionService()
    derived_cand = MemoryDraft(
        layer=MemoryLayer.DERIVED,
        memory_type=MemoryType.EXPERIENCE,
        content="场景：跨服务超时治理\n做法：统一启用分级熔断与连接池预热。",
        derive_mode=DeriveMode.CROSS_DOMAIN,
        from_refs=("s1", "s2"),
    )
    existing_derived = MemoryInput(
        memory_id="d-100",
        layer=MemoryLayer.DERIVED,
        memory_type=MemoryType.EXPERIENCE,
        content="场景：网关超时治理\n做法：启用连接池预热。",
        derive_mode=DeriveMode.CROSS_DOMAIN,
        from_refs=("s1", "s3"),
        created_at=base_now,
    )

    loader_calls: list[str] = []

    def load_sources(target_id: str) -> DerivedSourceBundle:
        loader_calls.append(target_id)
        return DerivedSourceBundle(
            sources=(
                MemoryInput(
                    memory_id="s1", layer=MemoryLayer.SOURCE, memory_type=MemoryType.EXPERIENCE, content="经验源1"
                ),
                MemoryInput(
                    memory_id="s2", layer=MemoryLayer.SOURCE, memory_type=MemoryType.EXPERIENCE, content="经验源2"
                ),
                MemoryInput(
                    memory_id="s3", layer=MemoryLayer.SOURCE, memory_type=MemoryType.EXPERIENCE, content="经验源3"
                ),
            ),
            derive_mode=DeriveMode.CROSS_DOMAIN,
            # s1 与 s2 行为高相似(>0.70)且正文低相似(<0.60)；s1 与 s3 正文过于相似(>=0.60)不满足跨域双阈值
            behavior_vectors={"s1": [1.0, 0.0], "s2": [0.95, 0.31], "s3": [0.96, 0.28]},
            content_vectors={"s1": [1.0, 0.0], "s2": [0.0, 1.0], "s3": [0.95, 0.31]},
        )

    attempts: list[LLMAttempt] = []
    llm = ScriptedLLM(
        {
            "memory_resolve": [
                # 测试模型在 derived UPDATE 下误填 update_mode="modify" 时触发 normalize_non_source_update_mode 兜底
                {"action": "UPDATE", "target": "m1", "update_mode": "modify"}
            ],
            "derive_memory_merge": [
                {
                    "merged_memory": {
                        "type": "experience",
                        "content": "场景：跨服务超时治理\n做法：统一启用分级熔断与连接池预热。",
                        # 故意返回不满足跨域双阈值的 [m1(s1), m3(s3)]，验证回退到 candidate 合法的 (s1, s2)
                        "from_refs": ["m1", "m3"],
                    }
                }
            ],
        }
    )

    res = svc.resolve(
        derived_cand,
        [existing_derived],
        llm=llm,
        load_derived_sources=load_sources,
        now=base_now,
        hooks=RuntimeHooks(on_llm_attempt=attempts.append),
    )
    assert loader_calls == ["d-100"]
    assert res.action == ResolveAction.UPDATE
    assert res.update_mode is None
    assert "normalize_non_source_update_mode" in attempts[0].fallbacks_applied
    assert res.final_draft is not None
    assert res.final_draft.from_refs == ("s1", "s2")
