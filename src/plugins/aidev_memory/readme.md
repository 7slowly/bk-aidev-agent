# 将自研记忆引擎接入 aidev_memory

本目录已包含[自研引擎](engine.md)和测试。算法源码仍由算法团队维护。合包前，记忆服务直接从本目录构建引擎，使用已发布的 `aidev-memory==0.0.1rc3`，无需单独发布引擎。

## 目标结构与构建

由算法团队在算法项目下维护两个同级的 Python 模块，共用一个发行包、一个版本和一次发布。以下是算法同学完成接入后的目录。

```text
src/plugins/aidev_memory/
├── pyproject.toml
├── aidev_memory/          # 原有算法
├── aidev_memory_engine/   # 自研引擎
└── tests/
    ├── ...               # 现有引擎测试
    └── algorithm/        # 算法用例
```

将算法项目的 `aidev_memory/` 放在此目录下，合并测试与依赖。用算法项目的 `pyproject.toml` 替换过渡构建配置，在 Hatchling 中声明两个模块。

```toml
[tool.hatch.build.targets.wheel]
packages = ["aidev_memory", "aidev_memory_engine"]
```

沿用发行名 `aidev-memory` 和原有的可选依赖 `numpy`。合包后移除过渡配置对 `aidev-memory` 自身的依赖和独立的 `aidev-memory-engine` 发行名。构建版本、`__version__` 和记录的算法版本应保持一致。在干净环境中仅安装构建出的一个 wheel，确认以下两种用法均能工作。

```python
from aidev_memory.services.ingestion import MemoryIngestionService
from aidev_memory_engine import MemoryEngine, ScopedEngine, build_runtime
```

## 从哪里接手

先在算法包自己的分支上保留现有的 `protocols`、`services`、`packages` 和顶层导出。下表中的路径相对于本仓库的 [aidev_memory_engine](aidev_memory_engine/)。

| 入口 | 接入时需要保留的行为 |
| --- | --- |
| [algorithm.py](aidev_memory_engine/algorithm.py) | 在引擎记录和算法输入之间转换。核对消息角色、来源引用、时间、字节预算和算法版本。 |
| [runtime.py](aidev_memory_engine/runtime.py) | 服务通过 `build_runtime(...)` 注入依赖，再用 `ScopedEngine(runtime)` 执行已授权范围内的操作。 |
| [engine.py](aidev_memory_engine/engine.py) | 嵌入式用户通过 `MemoryEngine(llm=..., storage=...)` 使用内存库或 SQLite。 |
| [domain](aidev_memory_engine/domain/) | 保留 `MemoryScope`、`ScopedTarget`、写入命令、结果和异常的含义，以及已有记录的范围与版本规则。 |
| [ports.py](aidev_memory_engine/ports.py) 和 [storage.py](aidev_memory_engine/storage.py) | 由宿主提供模型、向量检索、事务存储、锁和任务调度。算法包不依赖平台、Django 或 Celery。 |

## 建议接入顺序

1. 保持 `aidev_memory_engine` 单向引用 `aidev_memory`。保留两个模块现有的导入路径。只使用算法时无需初始化存储或模型。
2. 复用已有的会话抽取、写入消歧、目录、派生和重排算法。由引擎继续负责学习进度、写入幂等、版本替换、检索可见性和失败恢复。平台场景、应用身份和权限留在宿主。自动学习只写个人范围，团队写入必须有显式授权和确定的目标。
3. 对照 `bk-aidev/src/memory/service/engines/protocol.py` 核对 `save`、`get`、`search`、`update`、`delete`、`ingest` 的参数、返回值与异常。再对照 `ExtendedOperations` 验证上下文、目录、批量读取、团队维护、版本和后台任务。生产装配示例见同目录的 `native.py`。
4. 将候选包版本、导入路径、接口差异及验证结果交给记忆服务维护者。服务侧在验证通过后统一切换依赖、锁文件和构建检查，清理独立引擎的 Git 依赖。切换前保留现有独立引擎。

## 联调验收

- 在独立环境中安装候选包，运行原算法用例，确认旧导入仍可用。参考[本地示例](engine.md)验证保存、查询、更新、遗忘和重启后读取。
- 使用候选包运行[引擎测试](tests/)。重点检查用户隔离、团队只读与显式写入、重复消息去重、抽取后中断恢复和索引重试。
- 与记忆服务维护者用同一候选包运行 `src/memory` 下的 `make check`、`make test` 和 `make verify-e2e`。确认联调实际加载候选包，并验证旧数据、未完成任务和历史版本仍可读取。
