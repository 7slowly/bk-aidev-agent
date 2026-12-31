# -*- coding: utf-8 -*-
"""记忆操作失败时的领域错误。"""

from __future__ import annotations


class MemoryServiceError(Exception):
    """记忆引擎异常。"""

    error_code: str = "MEMORY_INTERNAL_ERROR"

    def __init__(self, message: str, *, error_code: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        if error_code is not None:
            self.error_code = error_code


class PermissionDeniedError(MemoryServiceError):
    """操作不在授权范围内。"""

    error_code = "MEMORY_PERMISSION_DENIED"


class RecordReadOnlyError(PermissionDeniedError):
    """目标记录为只读或团队共享记忆，运行态无权修改或删除（不代表用户整体无记忆权限）。"""

    error_code = "MEMORY_RECORD_READ_ONLY"


class MemoryNotFoundError(MemoryServiceError):
    """记忆不存在或当前作用域不可见。"""

    error_code = "MEMORY_NOT_FOUND"


class ConflictError(MemoryServiceError):
    """乐观锁版本号冲突或并发状态冲突。"""

    error_code = "MEMORY_CONFLICT"


class ValidationError(MemoryServiceError):
    """请求参数或领域不变量校验失败。"""

    error_code = "MEMORY_VALIDATION_ERROR"
