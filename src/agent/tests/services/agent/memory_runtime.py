"""测试入口默认补 `enabled=True`，并提供对齐真实 REST v2 响应契约的传输接缝夹具。"""

from __future__ import annotations

from unittest.mock import MagicMock

from aidev_agent.services.agent.memory import automatic_memory


def make_memory_manager(
    *,
    search_items: list[dict] | None = None,
    profiles: list[dict] | None = None,
    enabled_for_user: bool = True,
) -> MagicMock:
    """构造满足单轨 `memory_request` 接缝且贴合真实 `src/memory` v2 schema 的测试 ResourceManager。"""
    manager = MagicMock()
    manager.tenant_id = "default"
    manager.memory_enabled_for_user.return_value = enabled_for_user
    ingested: list[dict] = []
    cited: list[str] = []

    def _request(method: str, subpath: str, *, username: str, agent_code: str = "", payload=None, **kwargs):
        if method == "POST" and subpath == "context":
            return {"profiles": list(profiles or []), "catalog_text": ""}
        if method == "POST" and subpath == "search":
            return {"items": list(search_items or [])}
        if method == "POST" and subpath == "catalog/browse":
            return {
                "snapshot_id": "snap-1",
                "level": "domains",
                "sections": [],
                "page": (payload or {}).get("page", 1),
                "page_size": (payload or {}).get("page_size", 20),
                "total": 0,
            }
        if method == "POST" and subpath == "sessions/rounds":
            for role in ("user", "assistant"):
                ingested.append(
                    {
                        "username": username,
                        "agent_code": agent_code,
                        "session_id": payload["session_id"],
                        "role": role,
                        **payload[role],
                    }
                )
            return {"buffered": True}
        if method == "POST" and subpath == "sessions/ingest":
            ingested.append({"username": username, "agent_code": agent_code, **dict(payload or {})})
            return {"buffered": True}
        if method == "POST" and subpath.endswith("/cite"):
            cited.append(subpath.split("/")[1])
            return {"cited": True}
        if method == "POST" and subpath == "records":
            rec = {"memory_id": "mem-created", **dict(payload or {})}
            return {"record": rec, "action": "ADD", "reason": "", "catalog_rebuild_scheduled": True}
        if method == "DELETE" and subpath.startswith("records/"):
            return {"memory_id": subpath.split("/", 1)[1], "status": "inactive"}
        return {}

    manager.memory_request.side_effect = _request
    manager.ingested_records = ingested
    manager.cited_ids = cited
    return manager


def ingested_messages(manager) -> list[dict]:
    """提取测试中通过 `POST sessions/rounds` 或 `sessions/ingest` 上报的消息列表。"""
    records = getattr(manager, "ingested_records", None)
    if records is not None:
        return [{"message_id": item["message_id"], "role": item["role"], "text": item["content"]} for item in records]
    result = []
    for call in manager.memory_request.call_args_list:
        args = call.args
        kwargs = call.kwargs
        if len(args) >= 2 and args[0] == "POST" and args[1] == "sessions/rounds":
            for role in ("user", "assistant"):
                item = kwargs["payload"][role]
                result.append({"message_id": item["message_id"], "role": role, "text": item["content"]})
        if len(args) >= 2 and args[0] == "POST" and args[1] == "sessions/ingest":
            payload = kwargs.get("payload") or {}
            result.append(
                {
                    "message_id": payload.get("message_id"),
                    "role": payload.get("role"),
                    "text": payload.get("content"),
                }
            )
    return result


def personal_memory(*args, **kwargs):
    settings = dict(kwargs.get("memory_settings") or {})
    settings.setdefault("enabled", True)
    kwargs["memory_settings"] = settings
    return automatic_memory(*args, **kwargs)
