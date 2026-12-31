"""aidev_memory 领域枚举定义（统一继承 StrEnum，天然与裸字符串兼容）。"""

from enum import StrEnum


class PromptLanguage(StrEnum):
    """提示词与固定目录文案语言。"""

    ZH = "zh"
    EN = "en"


class PromptName(StrEnum):
    """SDK 全部 13 个模型调用任务模板标识（供调用方按任务路由模型预设）。"""

    EXTRACT_SESSION_MEMORIES = "extract_session_memories"
    EXTRACT_WRITE_MEMORIES = "extract_write_memories"
    MEMORY_RESOLVE = "memory_resolve"
    SOURCE_MEMORY_MERGE = "source_memory_merge"
    DERIVE_MEMORY_MERGE = "derive_memory_merge"
    EXTRACT_BEHAVIOR_PATTERN = "extract_behavior_pattern"
    DREAM_DERIVE = "dream_derive"
    DREAM_REVIEW = "dream_review"
    DREAM_REVIEW_REWRITE = "dream_review_rewrite"
    CATALOG_UPDATE_PLAN = "catalog_update_plan"
    CATALOG_UPDATE_TOPIC = "catalog_update_topic"
    CATALOG_UPDATE_DOMAIN = "catalog_update_domain"
    CATALOG_SPLIT_TOPIC = "catalog_split_topic"


class AttemptStatus(StrEnum):
    """单次模型调用尝试的执行状态。"""

    SUCCEEDED = "succeeded"
    FAILED = "failed"


class MemoryType(StrEnum):
    """三类记忆模型。"""

    USER_PROFILE = "user_profile"
    FACT = "fact"
    EXPERIENCE = "experience"


class MemoryLayer(StrEnum):
    """两层记忆模型：源记忆（source）与派生记忆（derived）。"""

    SOURCE = "source"
    DERIVED = "derived"


class DeriveMode(StrEnum):
    """派生记忆归纳模式：同域正文聚类与跨域行为碰撞。"""

    IN_DOMAIN = "in_domain"
    CROSS_DOMAIN = "cross_domain"


class ResolveAction(StrEnum):
    """候选记忆消解决策动作。"""

    ADD = "ADD"
    UPDATE = "UPDATE"
    SKIP = "SKIP"


class UpdateMode(StrEnum):
    """源记忆消解 UPDATE 的更新性质：同主题增量补充（append）与状态覆写修改（modify）。"""

    APPEND = "append"
    MODIFY = "modify"


class ReviewAction(StrEnum):
    """源记忆失效后下游派生记忆复核动作。"""

    RETAIN = "RETAIN"
    UPDATE = "UPDATE"
    INVALIDATE = "INVALIDATE"


class OrganizeRoute(StrEnum):
    """手动记忆整理路由：原记忆不失效走派生（derive），原记忆置为失效走合并（merge）。"""

    DERIVE = "derive"
    MERGE = "merge"


class SessionRole(StrEnum):
    """会话消息角色（system 消息在压缩预处理阶段自动忽略）。"""

    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"
    SYSTEM = "system"


class SessionTrigger(StrEnum):
    """会话记忆抽取触发原因。"""

    TURN_THRESHOLD = "turn_threshold"
    CHAR_THRESHOLD = "char_threshold"
    IDLE_TIMEOUT = "idle_timeout"
    IMPORT_END = "import_end"
    MANUAL = "manual"


class CatalogMode(StrEnum):
    """目录整理执行模式。"""

    INCREMENTAL = "incremental"
    REBUILD = "rebuild"
