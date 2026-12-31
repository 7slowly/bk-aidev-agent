# -*- coding: utf-8 -*-
"""记忆领域枚举。"""

from __future__ import annotations

from enum import StrEnum


class SourceType(StrEnum):
    """记忆产出接入渠道类型（用于审计与来源区分）。"""

    AGENT = "agent"
    MCP = "mcp"
    HOOK = "hook"
    OPENAPI = "openapi"
    USER_MANUAL = "user_manual"


class MemoryOrigin(StrEnum):
    """记忆业务产生来源。"""

    AUTO_EXTRACT = "auto_extract"
    USER_WRITE = "user_write"
    API_WRITE = "api_write"
    TEAM_WRITE = "team_write"
    AUTO_DERIVE = "auto_derive"
    USER_DERIVE = "user_derive"


class MemoryType(StrEnum):
    """三类记忆模型（与 aidev_memory 严格 1:1 对齐）。"""

    USER_PROFILE = "user_profile"
    FACT = "fact"
    EXPERIENCE = "experience"


class MemoryLayer(StrEnum):
    """两层记忆模型：源记忆（source）与派生记忆（derived）。"""

    SOURCE = "source"
    DERIVED = "derived"


class DeriveMode(StrEnum):
    """派生记忆生成模式（源记忆为空字符串，派生记忆区分同域正文聚类与跨域行为碰撞）。"""

    NONE = ""
    IN_DOMAIN = "in_domain"
    CROSS_DOMAIN = "cross_domain"


class IndexKind(StrEnum):
    """向量/词面索引种类（仅保留正文与行为两类活跃索引）。"""

    MEMORY = "memory"
    BEHAVIOR = "behavior"


class MemoryStatus(StrEnum):
    """记忆生命周期状态（无 TTL；inactive 为不可逆终态）。"""

    ACTIVE = "active"
    INACTIVE = "inactive"


class InvalidReason(StrEnum):
    """记忆失效原因。"""

    NONE = ""
    UPDATED = "updated"
    MERGED = "merged"
    DERIVED = "derived"
    DELETED = "deleted"
    REVIEW_INVALIDATED = "review_invalidated"


class RelationType(StrEnum):
    """显式记忆血缘关系类型。"""

    DERIVED_FROM = "derived_from"
    MERGED_FROM = "merged_from"
    SUPERSEDED_BY = "superseded_by"


class EventType(StrEnum):
    """记忆审计与变更链事件类型。"""

    CREATED = "created"
    UPDATED = "updated"
    MERGED = "merged"
    INVALIDATED = "invalidated"
    FORGOTTEN = "forgotten"
    DISAMBIGUATED = "disambiguated"
    BEHAVIOR_EXTRACTED = "behavior_extracted"
    DERIVED_REVIEWED = "derived_reviewed"
    DERIVED_REVIEW_ALERT = "derived_review_alert"
    CATALOG_REBUILT = "catalog_rebuilt"
    DERIVED_MANUAL = "derived_manual"
    TEAM_WRITE = "team_write"
