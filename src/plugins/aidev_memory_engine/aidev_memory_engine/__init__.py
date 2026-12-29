"""可嵌入的记忆引擎。"""

from .domain.enums import MemoryType
from .domain.exceptions import (
    ConflictError,
    MemoryNotFoundError,
    MemoryServiceError,
    PermissionDeniedError,
    RecordReadOnlyError,
    ValidationError,
)
from .domain.models import (
    MemoryItem,
    MemoryScope,
    RawToolCallInput,
    RawTurnInput,
    ScopedTarget,
    SearchResultItem,
    WriteMemoryCommand,
    WriteOutcome,
)
from .engine import MemoryEngine
from .ports import LLMRequest
from .runtime import ScopedEngine, build_runtime

__all__ = [
    "MemoryEngine",
    "ScopedEngine",
    "build_runtime",
    "MemoryScope",
    "ScopedTarget",
    "WriteMemoryCommand",
    "PermissionDeniedError",
    "RecordReadOnlyError",
    "RawToolCallInput",
    "MemoryItem",
    "MemoryType",
    "RawTurnInput",
    "SearchResultItem",
    "WriteOutcome",
    "LLMRequest",
    "MemoryServiceError",
    "ConflictError",
    "MemoryNotFoundError",
    "ValidationError",
]
