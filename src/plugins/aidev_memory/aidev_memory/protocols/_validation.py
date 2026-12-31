"""协议层纯标准库入参与配置校验工具（不对外导出）。"""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import UTC, datetime
from enum import StrEnum
from typing import TypeVar

from ..exceptions import InvalidInputError, MemorySDKError

E = TypeVar("E", bound=StrEnum)


def check_bool(value: object, name: str, *, error_cls: type[MemorySDKError] = InvalidInputError) -> bool:
    if type(value) is not bool:
        raise error_cls(f"{name} 必须为布尔值")
    return value


def check_int(
    value: object,
    name: str,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
    error_cls: type[MemorySDKError] = InvalidInputError,
) -> int:
    if type(value) is not int:
        raise error_cls(f"{name} 必须为整数（不接受布尔值）")
    if min_value is not None and value < min_value:
        raise error_cls(f"{name} 不能小于 {min_value}")
    if max_value is not None and value > max_value:
        raise error_cls(f"{name} 不能大于 {max_value}")
    return value


def check_float(
    value: object,
    name: str,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
    strict_min: bool = False,
    error_cls: type[MemorySDKError] = InvalidInputError,
) -> float:
    if type(value) not in (int, float):
        raise error_cls(f"{name} 必须为有限数值（不接受布尔值）")
    num = float(value)
    if not math.isfinite(num):
        raise error_cls(f"{name} 必须为有限数值")
    if min_value is not None and (num <= min_value if strict_min else num < min_value):
        cmp_op = ">" if strict_min else ">="
        raise error_cls(f"{name} 必须满足 {cmp_op} {min_value}")
    if max_value is not None and num > max_value:
        raise error_cls(f"{name} 不能大于 {max_value}")
    return num


def check_nonblank_str(
    value: object,
    name: str,
    *,
    strip: bool = False,
    error_cls: type[MemorySDKError] = InvalidInputError,
) -> str:
    if type(value) is not str or not value.strip():
        raise error_cls(f"{name} 必须为非空白字符串")
    return value.strip() if strip else value


def check_optional_str(
    value: object,
    name: str,
    *,
    blank_to_none: bool = True,
    error_cls: type[MemorySDKError] = InvalidInputError,
) -> str | None:
    if value is None:
        return None
    if type(value) is not str:
        raise error_cls(f"{name} 必须为字符串或 None")
    if not value.strip():
        if blank_to_none:
            return None
        raise error_cls(f"{name} 不能为空白字符串")
    return value


def check_unique_ids(
    values: object,
    name: str,
    *,
    min_len: int = 0,
    deduplicate: bool = False,
    error_cls: type[MemorySDKError] = InvalidInputError,
) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise error_cls(f"{name} 必须为字符串序列")
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in values:
        item = check_nonblank_str(raw, name, error_cls=error_cls)
        if item in seen:
            if deduplicate:
                continue
            raise error_cls(f"{name} 包含重复标识符 {item!r}")
        seen.add(item)
        cleaned.append(item)
    if len(cleaned) < min_len:
        raise error_cls(f"{name} 至少需要 {min_len} 个不重复标识符")
    return tuple(cleaned)


def check_utc_datetime(
    value: object,
    name: str,
    *,
    allow_none: bool = True,
    error_cls: type[MemorySDKError] = InvalidInputError,
) -> datetime | None:
    if value is None:
        if allow_none:
            return None
        raise error_cls(f"{name} 不能为空")
    if not isinstance(value, datetime):
        raise error_cls(f"{name} 必须为 datetime 对象")
    if value.tzinfo is None or value.utcoffset() is None:
        raise error_cls(f"{name} 必须包含时区信息")
    return value.astimezone(UTC)


def check_enum(
    value: object,
    enum_cls: type[E],
    name: str,
    *,
    allow_none: bool = False,
    blank_to_none: bool = False,
    error_cls: type[MemorySDKError] = InvalidInputError,
) -> E | None:
    if value is None:
        if allow_none:
            return None
        raise error_cls(f"{name} 不能为空")
    if blank_to_none and type(value) is str and not value.strip():
        if allow_none:
            return None
        raise error_cls(f"{name} 不能为空白")
    if isinstance(value, enum_cls):
        return value
    if type(value) is str:
        try:
            return enum_cls(value)
        except ValueError as exc:
            raise error_cls(f"{name} 取值不合法：{value!r}") from exc
    raise error_cls(f"{name} 必须为 {enum_cls.__name__} 或合法字符串")
