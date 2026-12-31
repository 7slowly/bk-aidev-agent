"""底层共享组件（packages/）单元测试：UTF-8 预算、13 项兜底、脱敏、重试/取消与双后端向量一致性。"""

from __future__ import annotations

import pytest
from aidev_memory.enums import AttemptStatus, PromptName
from aidev_memory.exceptions import InvalidInputError, PromptValidationError, UpstreamCallError
from aidev_memory.packages import vectors
from aidev_memory.packages.byte_budget import fit_text_fields, result_budget, truncate_utf8, utf8_bytes
from aidev_memory.packages.fallbacks import (
    OUTPUT_FALLBACK_STRATEGIES,
    apply_soft_char_limit,
    parse_json_with_fallbacks,
    track_output_fallbacks,
    unwrap_singleton_object,
)
from aidev_memory.packages.retry import invoke_validated
from aidev_memory.packages.text_utils import join_details, normalize_whitespace, truncate_details
from aidev_memory.protocols import AlgorithmConfig, LLMRequest, RuntimeHooks
from aidev_memory.telemetry import LLMAttempt


def test_byte_budget_multibyte_safety_and_fair_allocation() -> None:
    text = "记忆目录测试🙂"
    cut = truncate_utf8(text, 10, suffix="..")
    assert utf8_bytes(cut) <= 10
    assert result_budget(None, 8000) == 8000
    assert result_budget(0, 8000) == 0

    rows = [{"a": ""}, {"a": ""}]
    fields = [(rows[0], "a", "第一条长文本内容", rows[0]), (rows[1], "a", "第二条长文本内容", rows[1])]
    fit_text_fields(rows, fields, 45)
    assert rows[0]["truncated"] is True
    assert rows[1]["truncated"] is True
    assert rows[0]["a"] and rows[1]["a"]


def test_output_fallbacks_parsing_and_unwrapping() -> None:
    assert len(OUTPUT_FALLBACK_STRATEGIES) == 13

    with track_output_fallbacks() as trace:
        parsed = parse_json_with_fallbacks('说明如下：\n```json\n{"action": "ADD", "target": null\n```')
        assert parsed == {"action": "ADD", "target": None}
        assert "strip_markdown_fence" in trace.applied
        assert "append_missing_closing_brace" in trace.applied
        assert not trace.raw_valid

    with track_output_fallbacks() as trace2:
        wrapped = unwrap_singleton_object([{"type": "fact", "content": "x"}], "extract_session_memories")
        assert wrapped == {"memories": [{"type": "fact", "content": "x"}]}
        assert "wrap_list_container" in trace2.applied

    with track_output_fallbacks() as trace3:
        single_mem = unwrap_singleton_object(
            {"type": "fact", "content": "x", "from_refs": ["m1", "m2"]}, "source_memory_merge"
        )
        assert single_mem == {"memories": [{"type": "fact", "content": "x", "from_refs": ["m1", "m2"]}]}
        assert "wrap_singleton_memory" in trace3.applied

    cfg = AlgorithmConfig(profile_content_max_chars=20)
    with track_output_fallbacks() as trace4:
        shortened = apply_soft_char_limit("这是一段明显超过三十字符软上限的用户画像测试文本内容。后续补充。", 20, cfg)
        assert len(shortened) <= cfg.soft_char_limit(20)
        assert "soft_truncate_chars" in trace4.applied

    with pytest.raises(ValueError):
        parse_json_with_fallbacks('{"a": 1, "a": 2}')
    with pytest.raises(ValueError):
        parse_json_with_fallbacks('{"a": NaN}')


def test_text_utils_and_details_join() -> None:
    assert normalize_whitespace("  a   b \n c ") == "a b c"
    assert truncate_details("short", 20, "zh") == "short"

    cfg = AlgorithmConfig(fact_details_max_chars=40)
    joined = join_details(["block A", "block   A", "block B with extra chars over forty limit"], cfg, deduplicate=True)
    assert joined is not None
    assert len(joined) <= 40
    assert joined.endswith("...[截断]")


def test_retry_telemetry_cancellation_and_fatal_exceptions() -> None:
    attempts: list[LLMAttempt] = []
    calls = 0

    def flaky_llm(_req: LLMRequest) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("transient")
        if calls == 2:
            return "not json"
        return '```json\n{"ok": true}\n```'

    req = LLMRequest(prompt_name=PromptName.MEMORY_RESOLVE, system_prompt="sys", user_prompt="usr")
    cfg = AlgorithmConfig(max_retries=2)
    hooks = RuntimeHooks(on_llm_attempt=attempts.append)

    out = invoke_validated(flaky_llm, req, cfg, lambda v: v, hooks)
    assert out == {"ok": True}
    assert len(attempts) == 3
    assert attempts[0].status == AttemptStatus.FAILED
    assert attempts[1].status == AttemptStatus.FAILED
    assert attempts[2].status == AttemptStatus.SUCCEEDED
    assert attempts[2].raw_valid is False
    assert attempts[2].fallbacks_applied == ("strip_markdown_fence",)

    # 致命异常不重试直接穿透
    class FatalStopError(Exception):
        pass

    fatal_calls = 0

    def fatal_llm(_req: LLMRequest) -> str:
        nonlocal fatal_calls
        fatal_calls += 1
        raise FatalStopError("abort immediately")

    with pytest.raises(FatalStopError):
        invoke_validated(
            fatal_llm,
            req,
            cfg,
            lambda v: v,
            RuntimeHooks(fatal_exceptions=(FatalStopError,)),
        )
    assert fatal_calls == 1

    # 重试耗尽抛出 UpstreamCallError 并保留 __cause__
    with pytest.raises(UpstreamCallError) as exc_info:
        invoke_validated(
            lambda _r: '{"bad": 1}',
            req,
            AlgorithmConfig(max_retries=1),
            lambda _v: (_ for _ in ()).throw(PromptValidationError("schema mismatch")),
        )
    assert isinstance(exc_info.value.__cause__, PromptValidationError)


def test_vectors_numpy_and_pure_python_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    raw_vecs = {
        "m1": [1.0, 0.0, 0.0],
        "m2": [0.98, 0.15, 0.0],
        "m3": [0.99, 0.05, 0.0],
        "m4": [0.0, 1.0, 0.0],
        "m5": [0.05, 0.99, 0.0],
        "m6": [0.0, 0.0, 1.0],
    }

    def _run_suite() -> tuple[object, ...]:
        units = vectors.unit_vectors(raw_vecs)
        clusters, noise = vectors.dbscan_cosine(units, 0.85, min_samples=2)
        ranked = vectors.rank_by_centroid(["m1", "m2", "m3"], units, {"m2"})
        deduped = vectors.deduplicate(ranked, units, 0.995)
        fps = vectors.fps_select_ids(sorted(units), units, 3)
        return clusters, noise, ranked, deduped, fps

    res_default = _run_suite()
    monkeypatch.setattr(vectors, "_np", None)
    res_pure_py = _run_suite()
    assert res_default == res_pure_py
    assert res_pure_py[0] == [["m1", "m2", "m3"], ["m4", "m5"]]
    assert res_pure_py[1] == ["m6"]
    assert res_pure_py[2][0] == "m2"
    assert len(res_pure_py[4]) == 3

    with pytest.raises(InvalidInputError):
        vectors.unit_vectors({"a": [1.0, 0.0], "b": [1.0, 0.0, 0.0]})
