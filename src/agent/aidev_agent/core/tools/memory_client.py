"""记忆协议适配器。每次调用绑定宿主提供的身份，工具无法覆盖。"""

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable
from urllib.parse import quote, unquote
from uuid import uuid4

_MEMORY_ID_MAX_LEN = 128
_FORBIDDEN_ID_CHARS = frozenset({"/", "\\", "?", "#"})


class MemoryValidationError(ValueError):
    """记忆请求参数违反接口契约（4xx 客户端校验错误，不属于远端服务不可用）。"""


class MemoryPermissionError(PermissionError):
    """当前用户或智能体无权访问记忆服务（HTTP 403 或策略禁用）。"""


def _response_status_code(exc: Exception) -> int | None:
    response = getattr(exc, "response", None)
    code = getattr(response, "status_code", None)
    return code if isinstance(code, int) else None


def _format_validation_detail(raw: Any) -> str:
    """将 Django Ninja / Pydantic 422 的 detail 列表格式化为模型易读的字段级错误说明。"""
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, list):
        parts: list[str] = []
        for item in raw:
            if isinstance(item, dict):
                loc = item.get("loc")
                msg = str(item.get("msg") or "").strip()
                if isinstance(loc, (list, tuple)) and loc:
                    filtered = [str(seg) for seg in loc if str(seg) not in {"body", "query", "path"}]
                    field = ".".join(filtered or [str(seg) for seg in loc])
                    parts.append(f"{field}: {msg}" if msg else field)
                elif msg:
                    parts.append(msg)
            elif item:
                parts.append(str(item).strip())
        if parts:
            return "; ".join(parts)
    return str(raw).strip() if raw else ""


def extract_validation_error(exc: Exception) -> str | None:
    """识别输入校验错误并提取脱敏后的简短原因，供模型自纠错而非误报服务不可用。"""
    if isinstance(exc, MemoryValidationError):
        return str(exc)[:200]
    code = _response_status_code(exc)
    if code not in (400, 422):
        return None
    response = getattr(exc, "response", None)
    detail = ""
    if response is not None and callable(getattr(response, "json", None)):
        try:
            body = response.json()
            if isinstance(body, dict):
                raw = body.get("message") or body.get("detail") or ""
                detail = _format_validation_detail(raw)
        except Exception:  # noqa: BLE001 - 非 JSON 错误体回落到状态码提示
            detail = ""
    return (detail.strip() or f"HTTP {code} validation error")[:200]


def is_permission_denied_error(exc: Exception) -> bool:
    """识别记忆服务权限拒绝或功能禁用错误（HTTP 403、PermissionError 或 MemoryDisabled）。"""
    if isinstance(exc, (MemoryPermissionError, PermissionError)):
        return True
    if type(exc).__name__ == "MemoryDisabled":
        return True
    return _response_status_code(exc) == 403


def is_client_http_error(exc: Exception) -> bool:
    """区分单条记录级 4xx 错误与 429/5xx/网络超时等传输级故障。"""
    if isinstance(exc, MemoryValidationError):
        return True
    code = _response_status_code(exc)
    return code is not None and 400 <= code < 500 and code != 429


def _validate_memory_id(memory_id: str) -> str:
    """校验 memory_id 必须为单段安全标识，防止路径穿越、子路径逃逸或参数注入。"""
    if not isinstance(memory_id, str) or not memory_id or len(memory_id) > _MEMORY_ID_MAX_LEN:
        raise MemoryValidationError("memory_id 必须为 1~128 字符的非空单段标识")
    decoded = unquote(unquote(memory_id))
    for candidate in (memory_id, decoded):
        if (
            candidate in {".", ".."}
            or ".." in candidate
            or any(ch in _FORBIDDEN_ID_CHARS or ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in candidate)
        ):
            raise MemoryValidationError("memory_id 包含非法路径或控制字符")
    return memory_id


def _encode_memory_id(memory_id: str) -> str:
    """校验并对单段 memory_id 做 URL 编码，确保无法逃逸 records/{memory_id}。"""
    return quote(_validate_memory_id(memory_id), safe="")


@runtime_checkable
class MemoryTransport(Protocol):
    """独立记忆服务 REST v2 唯一传输端口（BaseResourceManager 直接满足本协议）。"""

    def memory_request(
        self,
        method: str,
        subpath: str,
        *,
        username: str,
        agent_code: str = "",
        payload: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class MemoryClient:
    transport: MemoryTransport
    username: str
    agent_code: str
    timeout: float
    write_timeout: float | None = None

    @property
    def _effective_write_timeout(self) -> float:
        return self.timeout if self.write_timeout is None else self.write_timeout

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return self.transport.memory_request(
            method,
            path,
            username=self.username,
            agent_code=self.agent_code,
            payload=payload,
            timeout=self.timeout if timeout is None else timeout,
        )

    def context(self, max_profiles: int) -> dict[str, Any]:
        return self._request("POST", "context", {"max_profiles": max_profiles})

    def search(
        self, query: str, top_k: int, memory_types: list[str] | None = None, layers: list[str] | None = None
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {"query": query, "top_k": top_k}
        if memory_types:
            payload["memory_types"] = list(memory_types)
        if layers:
            payload["layers"] = list(layers)
        return self._request("POST", "search", payload).get("items") or []

    def read(
        self,
        memory_ids: list[str],
        include_details: bool,
        max_bytes: int | None,
        *,
        count_as_access: bool = True,
    ) -> dict[str, Any]:
        clean_ids = [_validate_memory_id(mid) for mid in memory_ids]
        # 未开启引用审计时由精读直接计入访问（count_as_access=True）；开启审计时置为 False 避免与 cite 重复计数
        payload: dict[str, Any] = {
            "memory_ids": clean_ids,
            "include_details": include_details,
            "count_as_access": bool(count_as_access),
        }
        if max_bytes is not None:
            payload["max_bytes"] = max_bytes
        return self._request("POST", "records/read", payload)

    def browse(
        self,
        *,
        page: int,
        page_size: int,
        bucket_type: str | None,
        domain_ids: list[str] | None,
        topic_ids: list[str] | None,
        snapshot_id: str | None,
    ) -> dict[str, Any]:
        if domain_ids and topic_ids:
            raise MemoryValidationError("domain_ids 与 topic_ids 不能同时传入，请按目录层级逐层下钻")
        filters = {
            "bucket_type": bucket_type,
            "domain_ids": domain_ids,
            "topic_ids": topic_ids,
            "snapshot_id": snapshot_id,
        }
        return self._request(
            "POST", "catalog/browse", {"page": page, "page_size": page_size, **{k: v for k, v in filters.items() if v}}
        )

    def write(
        self,
        *,
        memory_type: str,
        summary: str,
        details: str = "",
        conditions: str = "",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        if conditions.strip() and memory_type != "experience":
            raise MemoryValidationError("conditions（适用条件）仅允许用于 experience 类型记忆")
        payload: dict[str, Any] = {
            "idempotency_key": idempotency_key or uuid4().hex,
            "memory_type": memory_type,
            "summary": summary,
            "details": details,
            "conditions": conditions,
        }
        return self._request("POST", "records", payload, timeout=self._effective_write_timeout)

    def update(
        self,
        memory_id: str,
        *,
        summary: str,
        details: str | None = None,
        conditions: str | None = None,
    ) -> dict[str, Any]:
        encoded_id = _encode_memory_id(memory_id)
        payload: dict[str, Any] = {"summary": summary}
        if details is not None:
            payload["details"] = details
        if conditions is not None:
            payload["conditions"] = conditions
        return self._request("PATCH", f"records/{encoded_id}", payload, timeout=self._effective_write_timeout)

    def forget(self, memory_id: str) -> dict[str, Any]:
        encoded_id = _encode_memory_id(memory_id)
        return self._request("DELETE", f"records/{encoded_id}")

    def cite(self, memory_id: str) -> None:
        encoded_id = _encode_memory_id(memory_id)
        self._request("POST", f"records/{encoded_id}/cite")

    def ingest_round(
        self,
        session_id: str,
        user_id: str,
        user_text: str,
        answer_id: str,
        answer_text: str,
    ) -> None:
        self._request(
            "POST",
            "sessions/rounds",
            {
                "session_id": session_id,
                "user": {"message_id": user_id, "content": user_text},
                "assistant": {"message_id": answer_id, "content": answer_text},
            },
        )

    def ingest(self, session_id: str, message_id: str, role: str, content: str) -> None:
        payload = {
            "session_id": session_id,
            "message_id": message_id,
            "role": role,
            "content": content,
            "auto_flush_inline": False,
        }
        self._request("POST", "sessions/ingest", payload)
