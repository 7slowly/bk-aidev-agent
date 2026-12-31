# -*- coding: utf-8 -*-
"""UTF-8 字节预算与 JSON 回包受控裁剪工具（直接复用 aidev_memory.packages.byte_budget，零重复实现）。"""

from __future__ import annotations

from aidev_memory.packages.byte_budget import (
    fit_text_fields,
    json_bytes,
    result_budget,
    truncate_utf8,
    utf8_bytes,
)

__all__ = [
    "fit_text_fields",
    "json_bytes",
    "result_budget",
    "truncate_utf8",
    "utf8_bytes",
]
