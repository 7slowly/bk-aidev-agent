"""记忆协议适配器。每次调用绑定宿主提供的身份，工具无法覆盖。"""

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable
from uuid import uuid4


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

    def _request(self, method: str, path: str, payload: dict | None = None) -> dict:
        return self.transport.request(
            method,
            path,
            username=self.username,
            agent_code=self.agent_code,
            payload=payload,
            timeout=self.timeout,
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
        memory_type: str,
        summary: str,
        details: str,
        conditions: str,
        visibility_scope: str | None,
        visibility_agent_ids: list[str] | None = None,
        *,
        idempotency_key: str | None = None,
    ) -> dict:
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
        return self._request("POST", "records", payload)

    def update(self, memory_id: str, summary: str, details: str | None, conditions: str | None) -> dict:
        payload = {"summary": summary}
        if details is not None:
            payload["details"] = details
        if conditions is not None:
            payload["conditions"] = conditions
        return self._request("PATCH", f"records/{memory_id}", payload)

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
