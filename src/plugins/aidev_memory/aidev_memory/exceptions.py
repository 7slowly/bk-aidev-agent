"""aidev_memory 领域单继承异常树。"""


class MemorySDKError(Exception):
    """aidev_memory 唯一根异常。"""


class InvalidOptionsError(MemorySDKError):
    """算法或重排配置参数不合法。"""


class InvalidInputError(MemorySDKError):
    """运行期输入数据、字段组合或向量维度不合法。"""


class PromptValidationError(MemorySDKError):
    """模型输出经内置兜底修复后仍不满足当前任务的 JSON 或业务约束。"""


class UpstreamCallError(MemorySDKError):
    """模型或外部回调调用失败，或输出校验耗尽最大重试次数。"""

    def __init__(self, prompt_name: str, last_error: Exception) -> None:
        super().__init__(f"{prompt_name} 调用或输出校验失败，已耗尽重试次数")
        self.prompt_name = prompt_name
        self.last_error = last_error


class CatalogCoverageError(MemorySDKError):
    """目录快照定稿时主题成员与未归类成员未能无重无漏覆盖预期活跃记忆集合。"""
