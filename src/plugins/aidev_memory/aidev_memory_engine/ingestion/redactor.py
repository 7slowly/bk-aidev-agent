# -*- coding: utf-8 -*-
"""写入与采集前置脱敏器：严格遵守先脱敏后裁剪红线，拦截私钥、Token、云密钥与私密块。"""

from __future__ import annotations

import re
from dataclasses import dataclass

PRIVATE_BLOCK_RE = re.compile(r"<private>[\s\S]*?</private>", re.IGNORECASE)
PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN (?:RSA |OPENSSH |EC |DSA |ENCRYPTED )?PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
)
BEARER_RE = re.compile(r"(Authorization\s*:\s*Bearer\s+)[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE)
URL_CRED_RE = re.compile(r"(https?://[^/\s:@]+:)([^/\s@]+)(@)")
CLOUD_KEY_RE = re.compile(
    r"\b(?:AKID[A-Za-z0-9]{12,}|sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|amk_[A-Za-z0-9_-]{16,})\b"
)
KV_SECRET_RE = re.compile(
    r"((?<![A-Za-z0-9_])(?:access[_-]?token|api[_-]?key|app[_-]?secret|client[_-]?secret|"
    r"secret[_-]?key|password|passwd|cookie|token|secret)(?![A-Za-z0-9_])\s*[:=]\s*['\"]?)"
    r"(?!(?-i:[A-Z][A-Z0-9_]*)\b)([A-Za-z0-9_./+=-]{12,})(['\"]?)",
    re.IGNORECASE,
)
USER_HOME_PATH_RE = re.compile(r"(?:/Users/[A-Za-z0-9._-]+(?:/[^\s'\"`)]*)?|/home/[A-Za-z0-9._-]+(?:/[^\s'\"`)]*)?)")


@dataclass(frozen=True)
class RedactionResult:
    """脱敏输出结果。"""

    text: str
    hits: tuple[str, ...]
    dropped: bool = False


class GatewayRedactor:
    """统一网关脱敏器：个人模式拦凭证与私密块，团队模式额外清理个人目录路径。"""

    def redact(self, text: str, *, strict_team: bool = False) -> RedactionResult:
        """执行确定性正则脱敏；若正文完全为私密块则标记 dropped=True。"""
        if not text:
            return RedactionResult(text="", hits=(), dropped=False)

        cleaned = text
        hits: list[str] = []

        if PRIVATE_BLOCK_RE.search(cleaned):
            cleaned = PRIVATE_BLOCK_RE.sub("[REDACTED:private]", cleaned)
            hits.append("private_tag")
            if cleaned.replace("[REDACTED:private]", "").strip() == "":
                return RedactionResult(text="", hits=tuple(hits), dropped=True)

        if PRIVATE_KEY_BLOCK_RE.search(cleaned):
            cleaned = PRIVATE_KEY_BLOCK_RE.sub("[REDACTED:private_key]", cleaned)
            hits.append("private_key")

        if BEARER_RE.search(cleaned):
            cleaned = BEARER_RE.sub(r"\1[REDACTED:bearer]", cleaned)
            hits.append("bearer_token")

        if URL_CRED_RE.search(cleaned):
            cleaned = URL_CRED_RE.sub(r"\1[REDACTED:url_secret]\3", cleaned)
            hits.append("url_credential")

        if CLOUD_KEY_RE.search(cleaned):
            cleaned = CLOUD_KEY_RE.sub("[REDACTED:api_key]", cleaned)
            hits.append("api_key")

        if KV_SECRET_RE.search(cleaned):
            cleaned = KV_SECRET_RE.sub(r"\1[REDACTED:secret]\3", cleaned)
            hits.append("secret_kv")

        if strict_team and USER_HOME_PATH_RE.search(cleaned):
            cleaned = USER_HOME_PATH_RE.sub("<LOCAL_PATH>", cleaned)
            hits.append("personal_path")

        return RedactionResult(text=cleaned, hits=tuple(hits), dropped=False)

    def redact_text(self, text: str, *, strict_team: bool = False) -> str:
        """宿主侧会话抽取前置脱敏辅助方法，直接返回脱敏后文本。"""
        result = self.redact(text, strict_team=strict_team)
        return "" if result.dropped else result.text
