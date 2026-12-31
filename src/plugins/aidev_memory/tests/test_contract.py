"""SDK 架构红线、包根零泄露、门面导出、分层单向依赖与双语 Prompt SHA-256 指纹锁死契约测试。"""

from __future__ import annotations

import ast
import hashlib
import json
from dataclasses import fields
from pathlib import Path

import aidev_memory
import aidev_memory.protocols as protocols_facade
import aidev_memory.services.catalog as catalog_facade
import aidev_memory.services.derivation as derivation_facade
import aidev_memory.services.ingestion as ingestion_facade
import aidev_memory.services.retrieval as retrieval_facade
import aidev_memory.services.session as session_facade
import aidev_memory.telemetry as telemetry_facade
from aidev_memory.enums import PromptLanguage, PromptName
from aidev_memory.packages.memory_types import MEMORY_TYPE_SPECS
from aidev_memory.packages.prompting import TYPES, render_prompt_messages
from aidev_memory.protocols import (
    AlgorithmConfig,
    CatalogSnapshot,
    MemoryDraft,
    MemoryInput,
    RankedMemory,
    ResolveResult,
    RetrievalCandidate,
    SessionMessage,
)
from aidev_memory.services.catalog.prompts import (
    CATALOG_SPLIT_TOPIC_PROMPTS,
    CATALOG_UPDATE_DOMAIN_PROMPTS,
    CATALOG_UPDATE_PLAN_PROMPTS,
    CATALOG_UPDATE_TOPIC_PROMPTS,
)
from aidev_memory.services.catalog.prompts import (
    SOURCE_MEMORY_MERGE_PROMPTS as CATALOG_SOURCE_MERGE_PROMPTS,
)
from aidev_memory.services.derivation.prompts import (
    DREAM_DERIVE_PROMPTS,
    DREAM_REVIEW_PROMPTS,
    DREAM_REVIEW_REWRITE_PROMPTS,
    EXTRACT_BEHAVIOR_PATTERN_PROMPTS,
)
from aidev_memory.services.derivation.prompts import (
    SOURCE_MEMORY_MERGE_PROMPTS as DERIVATION_SOURCE_MERGE_PROMPTS,
)
from aidev_memory.services.ingestion.prompts import (
    DERIVE_MEMORY_MERGE_PROMPTS,
    EXTRACT_WRITE_MEMORIES_PROMPTS,
    MEMORY_RESOLVE_PROMPTS,
    SOURCE_MEMORY_MERGE_PROMPTS,
)
from aidev_memory.services.session.prompts import EXTRACT_SESSION_MEMORIES_PROMPTS

PKG_ROOT = Path(aidev_memory.__file__).resolve().parent

EXPECTED_SPECS_SHA256 = "8f8dac5e86496410fc5baabf439ddc49cbb25b5840b4b14ca5d2a8e7e7ddd512"
EXPECTED_PROMPT_SHA256: dict[str, dict[str, str]] = {
    "extract_session_memories": {
        "zh": "6c7984d4455080671c919d9bfb4b91e7a175f798e7266501db33b52b8a8f3dea",
        "en": "47b9f9f659723c205e0ccd52d65ca1f4dc1703ae45c769527c81d96dbb210de6",
    },
    "extract_write_memories": {
        "zh": "fb8d2fc9c9a42a06a400d7e274a34f501781e2838328e5a873df957954c74646",
        "en": "48a8af35c3ce94fd768626502f47ec52a2d50b045cb6614aee2a9080dee447e0",
    },
    "memory_resolve": {
        "zh": "66b02803cdf09a6998ed0220f784adf59e653f6ba4e7bc72f2e4e0cd43423945",
        "en": "04fb90349af3069280ed0d4115d2f2fc36f1af97b84db0cd4b24fefbf8f9be84",
    },
    "source_memory_merge": {
        "zh": "ee2e03eda3b88217bc0fa3f0c435e9e79bc56da0b7270d367aa5ec1c59d83b77",
        "en": "7f98a22762ddc6541e6b222d415370201dd8712f43303fee4adf05d497b75356",
    },
    "derive_memory_merge": {
        "zh": "56c96b236bdce1b32245f97873bc8939e7ea02cf60313db399a02c58df9adfb1",
        "en": "088b5220fe35302756c3b0f5d3f935a1d49a938d1469267df6cffb4a55e0be6b",
    },
    "extract_behavior_pattern": {
        "zh": "a627ff0dd7c4f330fea8857799980d7ae885e489fb2a3f7e8511bb303a7917c4",
        "en": "ad5ffdff9fb40c1c678a5d0cc36bfe8a7f489db59139f5caae843810c3badcd0",
    },
    "dream_derive": {
        "zh": "be51b7f9f900edd7fbce957e8b960dfc9bba79718259019dca013c7c9c8b5895",
        "en": "30b4d78958cb7cd869308dae55101dd985aff0421f7d398d46530cdf1f3835dd",
    },
    "dream_review": {
        "zh": "f62b67995717c83ba34c4668363da7dbb8295706104db1320dce5f7320b317b6",
        "en": "ea6a3149f0a8e47edcf5b9c9a07bb2556fd5fd2950f99406e1c5d7d875450118",
    },
    "dream_review_rewrite": {
        "zh": "e534f90a77bf60150bb2782bdd416794a0f4ea135462de7cdeaf8767335d0b27",
        "en": "7c8608906eb0201279cb53e6a83ed2bd9e7173db4b4a09d64f5ee9e2aebe519b",
    },
    "catalog_update_plan": {
        "zh": "b41bc32be206c8542125cff535f93e6ecc28ba0e7eafe1899a0e011ae1a1206e",
        "en": "f2553e45b3381bc1bb021903acb71754f7c47eea37d1112b50c3a6794c85aa27",
    },
    "catalog_update_topic": {
        "zh": "ae96e939416469998462b7274aa98512bc499f1e7222fcfd3541fe6a5c835f06",
        "en": "538bb064f765a6ee0c95d3f717fa2013814af69f2dab335dbc4e42f0f4ec3e32",
    },
    "catalog_update_domain": {
        "zh": "f0f266922b871f6ef078994634d4ababdf4723d816fe701b6d13e2e604b54881",
        "en": "cbe6446c3fdd5e4fd30b9390d30e34b6c4458fbc9aacb08a4e4722efaebf12ab",
    },
    "catalog_split_topic": {
        "zh": "5bc1d3104b77747db47f2a3c1ffd24194af2b4724066d3172c481506379ad2d1",
        "en": "5ba367b0029fae3bd6cfb4d02d40b81a64079501acf0b8770b07c3932ab425d5",
    },
}


def test_package_root_version_and_zero_business_symbol_leak() -> None:
    assert aidev_memory.__version__ == "0.0.1rc4"
    assert not hasattr(aidev_memory, "__all__")
    init_source = (PKG_ROOT / "__init__.py").read_text(encoding="utf-8")
    tree = ast.parse(init_source)
    for node in tree.body:
        assert not isinstance(node, (ast.Import, ast.ImportFrom, ast.ClassDef, ast.FunctionDef))

    assert (PKG_ROOT / "packages" / "__init__.py").stat().st_size == 0
    assert (PKG_ROOT / "services" / "__init__.py").stat().st_size == 0
    assert not (PKG_ROOT / "api").exists()
    assert not (PKG_ROOT / "views").exists()


def test_facade_exports_and_platform_free_dataclass_fields() -> None:
    assert telemetry_facade.__all__ == ["LLMAttempt"]
    assert session_facade.__all__ == ["SessionMemoryService"]
    assert ingestion_facade.__all__ == ["MemoryIngestionService"]
    assert derivation_facade.__all__ == ["MemoryDerivationService"]
    assert catalog_facade.__all__ == ["CatalogService", "ToolHandleMap"]
    assert retrieval_facade.__all__ == ["RetrievalRerankService"]
    assert len(protocols_facade.__all__) == 35
    assert "TextRedactor" not in protocols_facade.__all__

    forbidden_platform_fields = {
        "user_id",
        "tenant_id",
        "app_id",
        "bucket_id",
        "bucket_type",
        "session_id",
        "source_session_ids",
        "source_type",
    }
    for model_cls in (
        MemoryInput,
        MemoryDraft,
        CatalogSnapshot,
        SessionMessage,
        ResolveResult,
        RetrievalCandidate,
        RankedMemory,
    ):
        field_names = {f.name for f in fields(model_cls)}
        assert not (field_names & forbidden_platform_fields), f"{model_cls.__name__} 残留平台无关字段"

    assert [f.name for f in fields(MemoryInput)] == [
        "memory_id",
        "layer",
        "memory_type",
        "content",
        "details",
        "conditions",
        "derive_mode",
        "from_refs",
        "created_at",
        "citation_count",
        "last_cited_at",
    ]
    assert [f.name for f in fields(MemoryDraft)] == [
        "layer",
        "memory_type",
        "content",
        "details",
        "conditions",
        "derive_mode",
        "from_refs",
    ]
    assert [f.name for f in fields(RetrievalCandidate)] == [
        "memory_id",
        "retrieval_score",
        "citation_count",
        "created_at",
        "last_cited_at",
    ]


def _layer_of(rel_parts: tuple[str, ...]) -> tuple[int, str]:
    top = rel_parts[0]
    if top in ("__init__.py", "enums.py", "exceptions.py"):
        return 0, top
    if top == "telemetry":
        return 1, "telemetry"
    if top == "protocols":
        return 2, "protocols"
    if top == "packages":
        return 3, "packages"
    if top == "services":
        cap = rel_parts[1] if len(rel_parts) > 1 else ""
        return 4, f"services.{cap}"
    if top == "contracts":
        return 5, "contracts"
    if top == "engine":
        return 6, "engine"
    raise AssertionError(f"未识别源码路径：{rel_parts}")


def _resolve_target_parts(file_parts: tuple[str, ...], level: int, module: str | None) -> tuple[str, ...] | None:
    if level == 0:
        if not module or not module.startswith("aidev_memory"):
            return None
        base = module.split(".")[1:]
    else:
        base = list(file_parts[:-level])
        if module:
            base.extend(module.split("."))
    if not base:
        return ("__init__.py",)
    if len(base) == 1 and base[0] in ("enums", "exceptions"):
        return (f"{base[0]}.py",)
    return tuple(base)


def test_strict_single_direction_layer_imports_and_no_cross_service_imports() -> None:
    for py_file in sorted(PKG_ROOT.rglob("*.py")):
        rel_parts = py_file.relative_to(PKG_ROOT).parts
        src_layer, src_group = _layer_of(rel_parts)
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            target_parts: tuple[str, ...] | None = None
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("aidev_memory"):
                        target_parts = _resolve_target_parts(rel_parts, 0, alias.name)
            elif isinstance(node, ast.ImportFrom):
                target_parts = _resolve_target_parts(rel_parts, node.level, node.module)
            if target_parts is None:
                continue
            dst_layer, dst_group = _layer_of(target_parts)
            assert dst_layer <= src_layer, f"{rel_parts} (L{src_layer}) 反向依赖 {target_parts} (L{dst_layer})"
            if src_layer == 4 and dst_layer == 4:
                assert src_group == dst_group, f"{rel_parts} 存在跨服务横向依赖：{src_group} -> {dst_group}"


def test_prompt_sha256_fingerprints_and_bilingual_rendering() -> None:
    specs_digest = hashlib.sha256(
        json.dumps(MEMORY_TYPE_SPECS, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    assert specs_digest == EXPECTED_SPECS_SHA256
    assert CATALOG_SOURCE_MERGE_PROMPTS == SOURCE_MEMORY_MERGE_PROMPTS
    assert DERIVATION_SOURCE_MERGE_PROMPTS == SOURCE_MEMORY_MERGE_PROMPTS

    prompt_registry = {
        PromptName.EXTRACT_SESSION_MEMORIES: (EXTRACT_SESSION_MEMORIES_PROMPTS, TYPES),
        PromptName.EXTRACT_WRITE_MEMORIES: (EXTRACT_WRITE_MEMORIES_PROMPTS, TYPES),
        PromptName.MEMORY_RESOLVE: (MEMORY_RESOLVE_PROMPTS, ()),
        PromptName.SOURCE_MEMORY_MERGE: (SOURCE_MEMORY_MERGE_PROMPTS, TYPES),
        PromptName.DERIVE_MEMORY_MERGE: (DERIVE_MEMORY_MERGE_PROMPTS, ("experience",)),
        PromptName.EXTRACT_BEHAVIOR_PATTERN: (EXTRACT_BEHAVIOR_PATTERN_PROMPTS, ()),
        PromptName.DREAM_DERIVE: (DREAM_DERIVE_PROMPTS, ("user_profile", "experience")),
        PromptName.DREAM_REVIEW: (DREAM_REVIEW_PROMPTS, ()),
        PromptName.DREAM_REVIEW_REWRITE: (DREAM_REVIEW_REWRITE_PROMPTS, ("experience",)),
        PromptName.CATALOG_UPDATE_PLAN: (CATALOG_UPDATE_PLAN_PROMPTS, ()),
        PromptName.CATALOG_UPDATE_TOPIC: (CATALOG_UPDATE_TOPIC_PROMPTS, ()),
        PromptName.CATALOG_UPDATE_DOMAIN: (CATALOG_UPDATE_DOMAIN_PROMPTS, ()),
        PromptName.CATALOG_SPLIT_TOPIC: (CATALOG_SPLIT_TOPIC_PROMPTS, ()),
    }
    assert set(prompt_registry) == set(PromptName)

    for pname, (templates, content_types) in prompt_registry.items():
        for lang in ("zh", "en"):
            actual_sha = hashlib.sha256(templates[lang].encode("utf-8")).hexdigest()
            assert actual_sha == EXPECTED_PROMPT_SHA256[pname.value][lang], f"{pname.value}[{lang}] 模板指纹漂移"
            cfg = AlgorithmConfig.for_language(PromptLanguage(lang))
            sample_payload = (
                {"existing_catalog": [], "new_memories": [{"memory_id": "m1", "type": "fact", "content": "x"}]}
                if pname == PromptName.CATALOG_UPDATE_PLAN
                else "sample"
            )
            sys_prompt, usr_prompt = render_prompt_messages(
                pname,
                templates,
                sample_payload,
                cfg,
                content_types=content_types,
            )
            assert "{" not in sys_prompt or "```" in sys_prompt or '"action"' in sys_prompt
            assert usr_prompt

    # 锁死所有 Prompt 源码文件必须使用物理多行分段定义，严禁退化为单行 \n 拼接字符串
    prompt_files = [
        PKG_ROOT / "packages" / "memory_types.py",
        *sorted(PKG_ROOT.glob("services/*/prompts.py")),
    ]
    assert len(prompt_files) == 5
    for pfile in prompt_files:
        raw_lines = pfile.read_text(encoding="utf-8").splitlines()
        assert len(raw_lines) > 80, f"{pfile.name} 未展开为多行格式"
        assert not any("\\n## " in line or "\\n#### " in line for line in raw_lines), (
            f"{pfile} 存在单行 \\n 拼接的提示词定义"
        )
