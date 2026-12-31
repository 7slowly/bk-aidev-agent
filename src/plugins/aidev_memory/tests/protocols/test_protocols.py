"""公共数据契约（protocols/）边界校验、空白归一化与语言预设单元测试。"""

from datetime import UTC, datetime, timedelta, timezone

import pytest
from aidev_memory.enums import (
    DeriveMode,
    MemoryLayer,
    MemoryType,
    PromptLanguage,
    ResolveAction,
    SessionRole,
    UpdateMode,
)
from aidev_memory.exceptions import InvalidInputError, InvalidOptionsError
from aidev_memory.protocols import (
    AlgorithmConfig,
    CatalogDomain,
    CatalogSnapshot,
    CatalogTopic,
    DerivedSourceBundle,
    MemoryDraft,
    MemoryInput,
    RerankOptions,
    ResolveResult,
    RetrievalCandidate,
    ReviewPlan,
    RuntimeHooks,
    SessionMessage,
    SessionToolCall,
    embed_memory_text,
)


def test_algorithm_config_language_factory_and_validation() -> None:
    zh_cfg = AlgorithmConfig()
    assert zh_cfg.prompt_language == PromptLanguage.ZH
    assert zh_cfg.profile_domain_name == "用户画像"
    assert zh_cfg.profile_content_max_chars == 300
    assert zh_cfg.strategy("ingestion") == {"service": "ingestion", "prompt_language": "zh"}

    en_cfg = AlgorithmConfig.for_language("en", max_retries=4, resolve_min_sim=0.6)
    assert en_cfg.prompt_language == PromptLanguage.EN
    assert en_cfg.profile_domain_name == "User Profile"
    assert en_cfg.profile_content_max_chars == 600
    assert en_cfg.fact_details_max_chars == 6000
    strat = en_cfg.strategy("ingestion")
    assert strat["prompt_language"] == "en"
    assert "max_retries" not in strat["params"]
    assert strat["params"]["resolve_min_sim"] == 0.6

    with pytest.raises(InvalidOptionsError):
        AlgorithmConfig(max_retries=True)  # type: ignore[arg-type]
    with pytest.raises(InvalidOptionsError):
        AlgorithmConfig(resolve_min_sim=float("nan"))
    with pytest.raises(InvalidOptionsError):
        AlgorithmConfig(strength_tie_weight=0.0, recency_tie_weight=0.0)
    with pytest.raises(InvalidOptionsError):
        AlgorithmConfig(tool_result_head_bytes=1500, tool_result_tail_bytes=1000, tool_result_max_bytes=2048)


def test_memory_input_and_draft_flat_invariants() -> None:
    tz_plus8 = timezone(timedelta(hours=8))
    inp = MemoryInput(
        memory_id="m-1",
        layer="source",  # type: ignore[arg-type]
        memory_type="fact",  # type: ignore[arg-type]
        content="2026-06-01 完成网关压测",
        details="   ",
        conditions="",
        derive_mode="",  # type: ignore[arg-type]
        from_refs=("s1", "s1", "s2"),
        created_at=datetime(2026, 6, 1, 20, 0, tzinfo=tz_plus8),
        citation_count=3,
    )
    assert inp.details is None
    assert inp.conditions is None
    assert inp.derive_mode is None
    assert inp.from_refs == ("s1", "s2")
    assert inp.created_at == datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    assert inp.embed_text == "2026-06-01 完成网关压测"

    exp_draft = MemoryDraft(
        layer=MemoryLayer.DERIVED,
        memory_type=MemoryType.EXPERIENCE,
        content="场景：网关超时\n做法：先查连接池水位",
        conditions="Go >= 1.22",
        derive_mode=DeriveMode.CROSS_DOMAIN,
        from_refs=("s1", "s2"),
    )
    assert exp_draft.embed_text == embed_memory_text(exp_draft.content, MemoryType.EXPERIENCE, "Go >= 1.22")
    assert "Go >= 1.22" in exp_draft.embed_text

    with pytest.raises(InvalidInputError):
        MemoryInput(memory_id="m-bad", created_at=datetime(2026, 6, 1, 12, 0))  # naive datetime
    with pytest.raises(InvalidInputError):
        MemoryDraft(layer=MemoryLayer.SOURCE, memory_type=MemoryType.USER_PROFILE, content="x", details="not allowed")
    with pytest.raises(InvalidInputError):
        MemoryDraft(
            layer=MemoryLayer.DERIVED,
            memory_type=MemoryType.FACT,
            content="x",
            derive_mode=DeriveMode.IN_DOMAIN,
            from_refs=("s1",),
        )
    with pytest.raises(InvalidInputError):
        MemoryDraft(
            layer=MemoryLayer.DERIVED,
            memory_type=MemoryType.USER_PROFILE,
            content="x",
            derive_mode=DeriveMode.CROSS_DOMAIN,
            from_refs=("s1",),
        )


def test_session_ingestion_derivation_catalog_retrieval_contracts() -> None:
    tool_call = SessionToolCall(tool_name="search_docs", arguments='{"q": "redis"}', result_text="hit 1")
    assert tool_call.arguments == {"q": "redis"}
    tc_raw = SessionToolCall(tool_name="bash", arguments="ls -la")
    assert tc_raw.arguments == {"input": "ls -la"}

    msg = SessionMessage(role=SessionRole.ASSISTANT, content="", tool_calls=(tool_call,))
    assert len(msg.tool_calls) == 1
    with pytest.raises(InvalidInputError):
        SessionMessage(role=SessionRole.USER, content="hi", tool_name="bash")

    with pytest.raises(InvalidInputError):
        DerivedSourceBundle(sources=(), derive_mode=DeriveMode.CROSS_DOMAIN)

    res_upd = ResolveResult(
        action=ResolveAction.UPDATE,
        target_memory_id="m1",
        update_mode=UpdateMode.APPEND,
        final_draft=MemoryDraft(layer=MemoryLayer.SOURCE, memory_type=MemoryType.FACT, content="updated"),
    )
    assert res_upd.update_mode == UpdateMode.APPEND
    with pytest.raises(InvalidInputError):
        ResolveResult(
            action=ResolveAction.UPDATE,
            target_memory_id="m1",
            update_mode=None,
            final_draft=MemoryDraft(layer=MemoryLayer.SOURCE, memory_type=MemoryType.FACT, content="updated"),
        )

    with pytest.raises(InvalidInputError):
        ReviewPlan(action="INVALIDATE", selected_from_refs=("s1",), reason="bad")  # type: ignore[arg-type]

    snap = CatalogSnapshot(
        snapshot_id="snap-1",
        domains=(CatalogDomain(domain_id="d1", name="用户画像", summary="画像", topic_ids=("t1",), is_profile=True),),
        topics=(
            CatalogTopic(
                topic_id="t1",
                domain_id="d1",
                name="职业背景",
                summary="岗位",
                memory_ids=("m1",),
                is_profile=True,
            ),
        ),
        unassigned_ids=("m2",),
    )
    assert snap.unassigned_ids == ("m2",)
    with pytest.raises(InvalidInputError):
        CatalogSnapshot(
            snapshot_id="snap-dup",
            domains=snap.domains,
            topics=snap.topics,
            unassigned_ids=("m1",),
        )

    with pytest.raises(InvalidInputError):
        RetrievalCandidate(memory_id="m1", retrieval_score=-0.1)
    with pytest.raises(InvalidInputError):
        RetrievalCandidate(memory_id="m1", retrieval_score=True)  # type: ignore[arg-type]
    with pytest.raises(InvalidOptionsError):
        RerankOptions(rel_tie_tolerance=1.5)
    with pytest.raises(InvalidOptionsError):
        RuntimeHooks(fatal_exceptions=("not_an_exception",))  # type: ignore[arg-type]
