"""记忆协议适配器。每次调用绑定宿主提供的身份，工具无法覆盖。"""

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable
from uuid import uuid4


class MemoryValidationError(ValueError):
    """记忆请求参数违反接口契约（4xx 客户端校验错误，不属于远端服务不可用）。"""


def _response_status_code(exc: Exception) -> int | None:
    response = getattr(exc, "response", None)
    code = getattr(response, "status_code", None)
    return code if isinstance(code, int) else None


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
                detail = raw if isinstance(raw, str) else str(raw)
        except Exception:  # noqa: BLE001 - 非 JSON 错误体回落到状态码提示
            detail = ""
    return (detail.strip() or f"HTTP {code} validation error")[:200]


def is_client_http_error(exc: Exception) -> bool:
    """区分单条记录级 4xx 错误与 429/5xx/网络超时等传输级故障。"""
    if isinstance(exc, MemoryValidationError):
        return True
    code = _response_status_code(exc)
    return code is not None and 400 <= code < 500 and code != 429


@runtime_checkable
class MemoryTransport(Protocol):
    """独立记忆服务 REST v2 唯一传输端口（远程自有服务的 Ports & Adapters 接缝）。"""

    def request(
        self,
        method: str,
        subpath: str,
        *,
        username: str,
        agent_code: str = "",
        payload: dict | None = None,
        timeout: float | None = None,
    ) -> dict: ...


class ManagerMemoryTransport:
    """将 `ResourceManager.memory_request` 适配为 `MemoryTransport` 端口的生产适配器。"""

    def __init__(self, manager: Any):
        self._manager = manager

    def request(
        self,
        method: str,
        subpath: str,
        *,
        username: str,
        agent_code: str = "",
        payload: dict | None = None,
        timeout: float | None = None,
    ) -> dict:
        return self._manager.memory_request(
            method,
            subpath,
            username=username,
            agent_code=agent_code,
            payload=payload,
            timeout=timeout,
        )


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
        payload: dict | None = None,
        *,
        timeout: float | None = None,
    ) -> dict:
        return self.transport.request(
            method,
            path,
            username=self.username,
            agent_code=self.agent_code,
            payload=payload,
            timeout=self.timeout if timeout is None else timeout,
        )

    def context(self, max_profiles: int) -> dict:
        return self._request("POST", "context", {"max_profiles": max_profiles})

    def search(
        self, query: str, top_k: int, memory_types: list[str] | None = None, layers: list[str] | None = None
    ) -> list[dict]:
        payload: dict[str, Any] = {"query": query, "top_k": top_k}
        if memory_types:
            payload["memory_types"] = list(memory_types)
        if layers:
            payload["layers"] = list(layers)
        return self._request("POST", "search", payload).get("items") or []

    def read(self, memory_ids: list[str], include_details: bool, max_bytes: int | None) -> dict:
        # Agent 在完成回答后单独上报采纳。其他客户端继续使用服务端默认值。
        payload: dict[str, Any] = {
            "memory_ids": memory_ids,
            "include_details": include_details,
            "count_as_access": False,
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
    ) -> dict:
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
        visibility_scope: str | None = None,
        visibility_agent_ids: list[str] | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        if conditions.strip() and memory_type != "experience":
            raise MemoryValidationError("conditions（适用条件）仅允许用于 experience 类型记忆")
        payload: dict[str, Any] = {
            "idempotency_key": idempotency_key or uuid4().hex,
            "memory_type": memory_type,
            "summary": summary,
            "details": details,
            "conditions": conditions,
        }
        if visibility_scope:
            payload["visibility_scope"] = visibility_scope
        if visibility_scope == "agents" and visibility_agent_ids:
            payload["visibility_agent_ids"] = list(dict.fromkeys(visibility_agent_ids))
        return self._request("POST", "records", payload, timeout=self._effective_write_timeout)

    def update(
        self,
        memory_id: str,
        *,
        summary: str,
        details: str | None = None,
        conditions: str | None = None,
    ) -> dict:
        payload: dict[str, Any] = {"summary": summary}
        if details is not None:
            payload["details"] = details
        if conditions is not None:
            payload["conditions"] = conditions
        return self._request("PATCH", f"records/{memory_id}", payload, timeout=self._effective_write_timeout)

    def forget(self, memory_id: str) -> dict:
        return self._request("DELETE", f"records/{memory_id}")

    def cite(self, memory_id: str) -> None:
        self._request("POST", f"records/{memory_id}/cite")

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
        if role == "user":
            # 同一完整回答的第二条消息负责触发阈值判断，静默巡检仍能处理单条输入。
            payload["defer_flush"] = True
        self._request("POST", "sessions/ingest", payload)
