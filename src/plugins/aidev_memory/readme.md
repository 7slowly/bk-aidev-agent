# 将自研记忆引擎接入 aidev_memory

本目录目前只保留接入说明。算法包由算法团队维护，当前依赖关系为 `bk-aidev/src/memory` → [独立引擎](../aidev_memory_engine/readme.md) → `aidev-memory==0.0.1rc3`。现有项目可以继续单独使用算法包。

## 从哪里接手

先在算法包自己的分支上保留现有的 `protocols`、`services`、`packages` 和顶层导出。下表中的路径相对于本仓库的 [aidev_memory_engine](../aidev_memory_engine/aidev_memory_engine/)。

| 入口 | 接入时需要保留的行为 |
| --- | --- |
| [algorithm.py](../aidev_memory_engine/aidev_memory_engine/algorithm.py) | 在引擎记录和算法输入之间转换。核对消息角色、来源引用、时间、字节预算和算法版本。 |
| [runtime.py](../aidev_memory_engine/aidev_memory_engine/runtime.py) | 服务通过 `build_runtime(...)` 注入依赖，再用 `ScopedEngine(runtime)` 执行已授权范围内的操作。 |
| [engine.py](../aidev_memory_engine/aidev_memory_engine/engine.py) | 嵌入式用户通过 `MemoryEngine(llm=..., storage=...)` 使用内存库或 SQLite。 |
| [domain](../aidev_memory_engine/aidev_memory_engine/domain/) | 保留 `MemoryScope`、`ScopedTarget`、写入命令、结果和异常的含义，以及已有记录的范围与版本规则。 |
| [ports.py](../aidev_memory_engine/aidev_memory_engine/ports.py) 和 [storage.py](../aidev_memory_engine/aidev_memory_engine/storage.py) | 由宿主提供模型、向量检索、事务存储、锁和任务调度。算法包不依赖平台、Django 或 Celery。 |

## 建议接入顺序

1. 在算法包中增加可单独导入的引擎入口，例如 `aidev_memory.engine`。保留现有算法的调用方式。合入后移除引擎对自身发行包的反向依赖，避免循环导入。只使用算法时无需初始化存储或模型。
2. 复用已有的会话抽取、写入消歧、目录、派生和重排算法。由引擎继续负责学习进度、写入幂等、版本替换、检索可见性和失败恢复。平台场景、应用身份和权限留在宿主。自动学习只写个人范围，团队写入必须有显式授权和确定的目标。
3. 对照 `bk-aidev/src/memory/service/engines/protocol.py` 核对 `save`、`get`、`search`、`update`、`delete`、`ingest` 的参数、返回值与异常。再对照 `ExtendedOperations` 验证上下文、目录、批量读取、团队维护、版本和后台任务。生产装配示例见同目录的 `native.py`。
4. 将候选包版本、导入路径、接口差异及验证结果交给记忆服务维护者。服务侧在验证通过后统一切换依赖、锁文件、类型导入和装配入口。切换前保留现有独立引擎。

## 联调验收

- 在独立环境中安装候选包，运行原算法用例，确认旧导入仍可用。参考[本地示例](../aidev_memory_engine/readme.md)验证保存、查询、更新、遗忘和重启后读取。
- 将[引擎测试](../aidev_memory_engine/tests/)的导入改为候选包入口后运行。重点检查用户隔离、团队只读与显式写入、重复消息去重、抽取后中断恢复和索引重试。
- 与记忆服务维护者用同一候选包运行 `src/memory` 下的 `make check`、`make test` 和 `make verify-e2e`。确认联调实际加载候选包，并验证旧数据、未完成任务和历史版本仍可读取。
