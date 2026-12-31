# aidev-memory-engine

在 Python 进程内保存、检索和整理长期记忆。底层算法来自 `aidev-memory`，调用方提供模型和已经核实的身份。Python 3.11 起可用，离线示例仅需安装项目依赖。

## 在一个进程里使用

在 `src/plugins/aidev_memory` 目录准备依赖后运行下面的例子。默认使用内存库，传文件路径即可在重启后恢复。

```python
from aidev_memory_engine import MemoryEngine
from aidev_memory_engine.adapters.testing import FakeLLMInvoker

with MemoryEngine(llm=FakeLLMInvoker(), storage="notes.sqlite3") as memory:
    memory.save(user_id="alice", content="我习惯用电子表格记录季度培训。", idempotency_key="demo-1")
    hits = memory.search(user_id="alice", query="季度培训")
    print(hits[0].record.summary)
    assert not memory.search(user_id="bob", query="季度培训")
```

`FakeLLMInvoker` 仅供测试。实际调用时传入接受 `LLMRequest` 并返回原始文本的同步函数。请求含 `prompt_name`、`system_prompt` 和 `user_prompt`。模型连接、凭据、计量和超时由宿主管理。默认使用本地词法检索，语义检索可注入向量生成器和向量存储。

- `save` 返回新增、更新或跳过及对应记录。同一次写入重试沿用原幂等键。
- `ingest` 先接收消息，再同步学习。传入稳定的会话标识和消息标识。设置 `flush=False` 可分次追加，然后调用 `flush`。遇到失败时用同一会话重试，已保存的抽取计划会继续执行。
- `get`、`update`、`delete` 按用户访问记录。修订会产生新版本，遗忘使记录退出召回，历史和审计仍保留。
- `organize` 处理指定用户的待办并更新目录。`context` 返回画像及目录。`reconcile` 重试已到期的索引投影。嵌入模式由宿主主动触发这些操作。

## 团队和多范围访问

宿主先校验成员身份及写权限，按授权结果构造 `MemoryScope`。不要直接反序列化用户提交的范围或授权字段。个人入口默认仅挂载当前用户。团队读取、团队维护分别需要可读目标和显式写目标。

```python
from dataclasses import replace

from aidev_memory_engine import MemoryEngine, MemoryScope, ScopedTarget, WriteMemoryCommand
from aidev_memory_engine.adapters.testing import FakeLLMInvoker

team = ScopedTarget.of(tenant_id="org", namespace="ops")
member = MemoryScope(tenant_id="org", actor_id="alice", user_id="alice", read_scopes=(team,))
editor = replace(member, actor_id="owner", user_id="owner", team_write_targets=(team,))
with MemoryEngine(llm=FakeLLMInvoker()) as memory:
    engine = memory.scoped
    engine.write_team_memory(editor, WriteMemoryCommand("fact", "发版前需要演练回滚。"))
    assert engine.search(member, query="演练回滚")[0].record.is_team
```

自动学习只写个人范围。团队资料由授权方显式创建、替换和遗忘。跨应用、跨用户的可见性在读取、修改和重放回执时校验。业务角色、团队成员关系和场景选择由接入方处理。

跨应用共用相同目标时，命名空间与用户决定记忆归属，调用方标识参与会话分组和写入去重。只读目标不授予写入权限。仅投稿时设置 `team_append_only=True` 并明确传入 `target_namespace`。此方式跳过已有记录匹配，禁止替换、删除和派生。宿主负责在后台处理积压轮次前核对授权。

## 接入已有基础设施

`ScopedEngine(build_runtime(...))` 接受宿主实现的存储、模型、锁、向量和任务端口，契约见 `storage.py` 和 `ports.py`。本地实现使用 SQLite 和进程内锁，面向单进程。多进程服务需要使用共享的事务存储和分布式锁。

| 模块 | 职责 |
| --- | --- |
| `domain` | 范围、写入目标、可见性、幂等回执及版本约束 |
| `ingestion` | 消息脱敏、切批、抽取、冻结计划及逐项确认 |
| `writing` | 候选消解、短事务写入、修订、失效及派生来源 |
| `retrieval` | 画像与目录、混合检索、精读、字节预算及索引补偿 |
| `governance` | 行为分析、复审、目录重建和记忆派生 |
| `adapters` | 本地存储及测试用模型 |

算法包负责无状态决策。引擎负责把决策应用到同一份记忆状态，模型推理在数据库事务外进行。验证独立包可运行 `uv run pytest`，本地构建使用 `uv build --wheel`。
