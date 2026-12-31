"""领域枚举（StrEnum）与单继承异常树（MemorySDKError）单元测试。"""

from enum import StrEnum

from aidev_memory.enums import (
    AttemptStatus,
    CatalogMode,
    DeriveMode,
    MemoryLayer,
    MemoryType,
    OrganizeRoute,
    PromptLanguage,
    PromptName,
    ResolveAction,
    ReviewAction,
    SessionRole,
    SessionTrigger,
    UpdateMode,
)
from aidev_memory.exceptions import (
    CatalogCoverageError,
    InvalidInputError,
    InvalidOptionsError,
    MemorySDKError,
    PromptValidationError,
    UpstreamCallError,
)


def test_all_enums_are_strenum_and_match_raw_strings() -> None:
    enum_classes = (
        PromptLanguage,
        PromptName,
        AttemptStatus,
        MemoryType,
        MemoryLayer,
        DeriveMode,
        ResolveAction,
        UpdateMode,
        ReviewAction,
        OrganizeRoute,
        SessionRole,
        SessionTrigger,
        CatalogMode,
    )
    for cls in enum_classes:
        assert issubclass(cls, StrEnum)
        for member in cls:
            assert member == member.value
            assert f"{member}" == member.value

    assert len(PromptName) == 13
    assert MemoryLayer.SOURCE == "source"
    assert MemoryType.FACT == "fact"
    assert UpdateMode.APPEND == "append"
    assert OrganizeRoute.DERIVE == "derive"
    assert OrganizeRoute.MERGE == "merge"


def test_single_inheritance_exception_hierarchy() -> None:
    assert MemorySDKError.__bases__ == (Exception,)
    leaf_errors = (
        InvalidOptionsError,
        InvalidInputError,
        PromptValidationError,
        UpstreamCallError,
        CatalogCoverageError,
    )
    for err_cls in leaf_errors:
        assert err_cls.__bases__ == (MemorySDKError,)
        assert issubclass(err_cls, MemorySDKError)
        assert not issubclass(err_cls, ValueError)
        assert not issubclass(err_cls, RuntimeError)


def test_upstream_call_error_preserves_cause_and_attributes() -> None:
    root = TimeoutError("gateway timeout")
    try:
        raise UpstreamCallError("memory_resolve", root) from root
    except MemorySDKError as caught:
        assert isinstance(caught, UpstreamCallError)
        assert caught.prompt_name == "memory_resolve"
        assert caught.last_error is root
        assert caught.__cause__ is root
        assert "memory_resolve" in str(caught)
