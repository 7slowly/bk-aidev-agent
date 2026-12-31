# aidev_memory

一个安装包提供两种用法。使用[记忆引擎](engine.md)保存、学习和检索记忆，或只调用下方的无状态算法。算法包入口不会加载引擎、打开数据库或初始化模型。

## 无状态算法

`aidev_memory` 的算法模块仅使用 Python 标准库（同步 API、零全局状态、零第三方硬依赖、不发网络请求、不直连数据库或文件系统）。

- **Package**: `aidev_memory==0.0.1rc4`（import name: `aidev_memory`）
- **Requires**: Python `>=3.11,<4`
- **Dependencies**: None（仅依赖 Python 标准库）
- **Optional Extras**: `numpy>=1.26`（安装 `aidev_memory[numpy]` 自动启用矩阵运算加速；未安装时无损回退纯 Python 实现）
- **Prompt Language**: **默认使用中文提示词**（`prompt_language="zh"`）；内置全量中/英双语模板，英文场景可通过 `AlgorithmConfig.for_language("en")` 一键切换

```bash
# 纯标准库最小化安装
uv add "aidev_memory==0.0.1rc4"

# 生产环境推荐安装（启用 NumPy 向量聚类与 FPS 抽样加速）
uv add "aidev_memory[numpy]==0.0.1rc4"
```

---

## 1. 架构全景与核心工具总表

### 1.1 服务与算法流程封装口径

SDK 按工程真实调用场景将原有的碎片化原子函数合并收敛为 **5 大无状态服务、10 个核心业务工具**（另附 `compress`、`memory_write_guide`、`compute_activity`、`fuse_rrf` 4 个纯计算辅助方法供按需单调）：

- **内聚范围**：完整覆盖 `aidev-memory` 全部 **15 个核心算法流程**（包含全部 **13 套双语 LLM Prompt**、向量聚类、FPS 多样性抽样、6 级字节预算降级与无 TTL 活跃度重排）。
- **宿主边界**：纯数据库 CRUD 操作（`memory_update` 单条编辑/删除、`catalog_browse` 目录分页查库、`memory_read` 按 ID 读取并累加引用次数）、**文本敏感信息脱敏**以及 `tenant_id` / `bucket_id` / `user_id` / `session_id` 等平台归属字段，由引擎和接入方负责，不进入算法模块。

```mermaid
flowchart LR
    subgraph OnlineWrite["一、在线写入链路"]
        S1["1. SessionMemoryService.extract<br/>(会话压缩 + 记忆抽取)"]
        S2["2. MemoryIngestionService.prepare_write<br/>(显式写入校验 / 自由文本抽取)"]
        S3["3. MemoryIngestionService.resolve<br/>(记忆消解：ADD/UPDATE/SKIP 及内部合并子流程)"]
        S1 --> S3
        S2 --> S3
    end

    subgraph AsyncGov["二、后台四级异步治理队列 (P1 → P4)"]
        P1["4. [P1 最高优] MemoryDerivationService.extract_behavior<br/>(经验源行为短句提取)"]
        P2["7. [P2 次高优] MemoryDerivationService.review_derived<br/>(源失效后下游两阶段派生复核)"]
        P3["8. [P3 变更驱动] CatalogService.update<br/>(分池规划 + 超限主题先压后拆 + 快照定稿)"]
        P4["6. [P4 水位驱动] MemoryDerivationService.derive_automatically<br/>(同域+跨域聚类 + 自动 Dream 派生)"]
        P1 --> P4
        P4 --> S3
    end

    subgraph ManualAndRead["三、管理台手动整理 & 四、在线目录注入与检索"]
        M1["5. MemoryDerivationService.derive_manually<br/>(不失效=派生 / 失效=合并)"]
        R1["9. CatalogService.render_summary<br/>(L0 常驻目录 6 级降级渲染)"]
        R2["10. RetrievalRerankService.rerank<br/>(检索分数 + 活跃度衰减重排)"]
    end

    S3 --> AsyncGov
```

### 1.2 10 大核心工具全景速查总表（内聚流程 · 触发水位 · 产出数量）

> **触发水位调优说明**：下表「参考触发水位」完整对齐 `aidev-memory` 默认基线。**工程接入侧可根据实际业务流量、单桶记忆规模、异步队列吞吐与模型上下文窗口按需调整**（算法阈值通过 `AlgorithmConfig` 覆盖，队列调度水位由后台配置管理）。

| # | 服务与工具方法 | 内聚算法流程与 Prompt（共 15 个流程 / 13 套 Prompt） | 参考触发条件与水位基线（可按需调优） | 产出内容与精确数量要求 |
|---|---|---|---|---|
| **1** | **`SessionMemoryService`**<br>`.extract(...)`<br>*(附 `.compress(...)` 纯计算封批)* | **2 个流程**：<br>① `preprocess_session`（会话清洗、工具结果首尾裁剪、完整轮次封批，无 LLM）<br>② `extract_session_memories`（Prompt: `extract_session_memories`） | 满足任一条件触发封批抽取：<br>• 新增完整用户轮次 `>= 10` 轮；<br>• 渲染字符累计 `>= 14000` 字；<br>• 会话空闲 `>= 600s`（10 分钟）；<br>• 会话结束 / 历史导入完成 / 显式冲刷。<br>*(默认附最近 `5` 轮历史消解指代)* | • `.extract()`：`MemoryDraft(layer="source")` 元组（混合三类记忆），**`0..N` 条**（纯寒暄无有效信息为 `0` 条）<br>• `.compress()`：**`0..M` 个批次** |
| **2** | **`MemoryIngestionService`**<br>`.prepare_write(...)`<br>*(附 `.memory_write_guide(...)` 渲染工具描述规范)* | **1 个流程（双分支）**：<br>• `memory_write`：传 `memory_type` 走本地结构与软长度校验（无 LLM）；不传 `memory_type` 走自由文本抽取（Prompt: `extract_write_memories`，保底至少 1 条） | 用户或 Agent 显式发起记忆写入时实时触发；平台注册写入/更新工具时可调用 `.memory_write_guide()` 注入记忆类型与形成规范 | `MemoryDraft(layer="source")` 元组：<br>• 指定 `memory_type`：**固定 `1` 条**<br>• 未指定 `memory_type`：**`1..N` 条**（空数组触发校验重试，保证至少产出 1 条） |
| **3** | **`MemoryIngestionService`**<br>`.resolve(...)`<br>*(记忆消解)* | **3 个内部流程**：<br>① `memory_resolve`（相似度过滤 + `length_usage` 长度占比注入 + `ADD/UPDATE/SKIP` 与 `update_mode` 判定，Prompt: `memory_resolve`）<br>② 隐藏子流程 `source_memory_merge`（命中 `source UPDATE` 时执行，含 `fact+append` 免重写拼接，Prompt: `source_memory_merge`）<br>③ 隐藏子流程 `derive_memory_merge`（命中 `derived UPDATE` 时执行，支撑源重选合并，Prompt: `derive_memory_merge`） | 每产生 1 条新候选草稿（会话抽取、显式写入、自动 Dream 派生）逐条实时触发：<br>• 同桶同层同类活跃记忆 Dense 召回 Top `10`，过滤余弦 `< 0.50`（无达标项免 LLM 直判 `ADD`；三字段归一化全等免 LLM 直判 `SKIP`） | `ResolveResult`：<br>• `SKIP`：`final_draft=None`（**`0` 条**）<br>• `ADD` / `UPDATE`：**固定 `1` 条**同层同类型 `final_draft`（`source UPDATE` 必带 `update_mode="append"\|"modify"`） |
| **4** | **`MemoryDerivationService`**<br>`.extract_behavior(...)` | **1 个流程**：<br>• `extract_behavior_pattern`（提炼去领域化通用行为短句，Prompt: `extract_behavior_pattern`） | **后台队列 P1（最高优）**：仅当新增或更新 `layer="source"` 且 `memory_type="experience"` 落库时入队触发（`fact` / `user_profile` 跳过直入就绪集） | **固定 `1` 个 `BehaviorDraft`**（`behavior_pattern` 为 **`0..1` 条**短句；非经验源或无可迁移行为时为 `None`） |
| **5** | **`MemoryDerivationService`**<br>`.derive_manually(...)`<br>*(通过 `invalidate_sources` 控制派生或合并)* | **2 类流程（对齐 `memory_organize`）**：<br>• `invalidate_sources=False` → `dream_derive`（Prompt: `dream_derive`）<br>• `invalidate_sources=True` → `source_memory_merge`（Prompt: `source_memory_merge`） | **管理台用户手动即时触发**：勾选 **`2..20` 条**活跃记忆即时执行，不受后台 30 条水位限制（支持先预览草稿再确认落库） | `ManualDeriveResult`（**派生与合并均有概率产出 `0` 条**）：<br>• **不失效（`False`，派生）**：产出 **`0..N` 条** `derived` 草稿（模型判定缺乏共性规律不符合派生条件时返回 `0` 条，原记忆全保留）<br>• **失效（`True`，合并）**：产出 **`0..N` 条** `source` 草稿（有同事项可合组时产出 `1..N` 条；模型判定彼此无关不符合合并条件时返回 **`0` 条**且 `invalidated_ids=()`，保留原记忆不作废） |
| **6** | **`MemoryDerivationService`**<br>`.derive_automatically(...)` | **3 个流程**：<br>① `dream_cluster_in_domain`（同域余弦 DBSCAN 粗聚 `0.55` → 超 `12` 条 `0.65` 细分 → `>= 0.92` 去重）<br>② `dream_cluster_cross_domain`（跨域经验 `cos(行为)>0.70` 且 `cos(正文)<0.60` 连通分量）<br>③ `dream_derive`（逐组归纳，Prompt: `dream_derive`） | **后台队列 P4（最低优，累计水位触发）**：桶内未消费的不同活跃就绪源记忆 **`len(ready_source_ids) >= 30` 条**且无 P1–P3 待办时触发（每种子召回 Top `50` 组局部池，单证据组 `2..20` 条） | `AutoDeriveResult`：<br>• 证据组 `groups`：**`0..G` 组**<br>• 待消解草稿 `candidates`：汇总 **`0..N` 条** `MemoryDraft(layer="derived")`（后续由宿主逐条送入工具 #3 `resolve`） |
| **7** | **`MemoryDerivationService`**<br>`.review_derived(...)` | **1 个两阶段流程**：<br>• `dream_review`（支撑源门槛与跨域双阈值前置短路 → 阶段 1 判定 Prompt: `dream_review` → 阶段 2 改写 Prompt: `dream_review_rewrite`） | **后台队列 P2（次高优，事件触发）**：当 `source` 因 `modify` 修改、合并或删除失效时，对其支撑的活跃 `derived` 触发（`update_mode="append"` 静默换绑免触发；新经验源未跑完 P1 时延后） | **固定 `1` 份 `ReviewPlan`**（动作 `RETAIN` / `UPDATE` / `INVALIDATE`；仅 `UPDATE` 携带 `1` 份替换正文） |
| **8** | **`CatalogService`**<br>`.update(...)` | **4 个串联子流程（对齐 `catalog_update`）**：<br>① 普通池/画像池余弦 `>= 0.50` 聚类分批（`<= 8` 条）与滚动归属规划 + 失败拆单重放（Prompt: `catalog_update_plan`）<br>② 超限主题阶段 1：`source+derived` 余弦 `>= 0.80` 按周合并（Prompt: `source_memory_merge`）<br>③ 超限主题阶段 2：FPS 抽样 `1 -> 2..6` 拆分 + `fixed` 重分配 + 异常原子回滚（Prompt: `catalog_split_topic` + `catalog_update_plan`）<br>④ 自底向上摘要刷新与无重无漏定稿（Prompt: `catalog_update_topic` / `catalog_update_domain`） | **后台队列 P3（变更驱动增量触发）**：桶内记忆发生增/改/失效或有 `unassigned_ids` 时触发。<br>• **超限主题治理水位**：二级主题活跃成员 **`> 40` 条**（`memory-lengths.yaml` 共享配置为 `50`，可按需调整；普通域上限默认 `15` 个主题，画像域豁免上限） | **固定 `1` 份 `CatalogSnapshotResult`**（含无重无漏覆盖活跃记忆的 `CatalogSnapshot`；无实质变化时直接复用 `baseline` 且 `changed=False`；阶段 2 单次拆分产出 `0` 或 `2..6` 个子主题） |
| **9** | **`CatalogService`**<br>`.render_summary(...)`<br>*(配 `ToolHandleMap`)* | **1 个流程**：<br>• `catalog_render`（带 `[N]` 条数标注与会话短句柄替换的 6 级 UTF-8 字节预算降级渲染，无 LLM） | 在线对话构建 System Prompt 时实时调用（默认预算 `catalog_max_bytes=8000` 字节，设 `0` 关闭） | **固定 `1` 段字符串**（严格 `<= max_bytes` UTF-8 字节；空目录或预算为 `0` 时返回 `""`） |
| **10** | **`RetrievalRerankService`**<br>`.rerank(...)`<br>*(附 `.fuse_rrf` / `.compute_activity`)* | **2 个打分排序流程（对齐 `memory_search` 重排，无 LLM）**：<br>① 多路召回加权 RRF 融合（`rrf_k=60`）<br>② 无 TTL 活跃度衰减评分（引用强度 `0.70` × `180` 天闲置衰减 + 创建时效 `0.30` × `365` 天衰减）与 `5%` 相关性等价段重排 | 在线检索召回候选集后实时调用（推荐每路初始召回 `max(30, 3 * top_k)`，`dense=1.0, bm25=0.8`） | `RankedMemory` 元组（含 `1..K` 排名、`activity_score` 与重算 `final_score`），**`0..min(len(candidates), top_k)` 条** |

---

## 2. 公共协议、短句柄与输出兜底

本 SDK 严格遵循 `aidev_agent` 分层门面规范：包根 `aidev_memory/__init__.py` 仅保留 `__version__`，不重导出业务符号；调用方统一从 `protocols`、`telemetry`、`enums`、`exceptions` 及 `services.<capability>` 导入。

```python
from aidev_memory.enums import MemoryLayer, MemoryType, OrganizeRoute, ResolveAction, ReviewAction, UpdateMode
from aidev_memory.exceptions import MemorySDKError, InvalidInputError, InvalidOptionsError, UpstreamCallError
from aidev_memory.protocols import (
    AlgorithmConfig,
    EmbedInvoker,
    LLMInvoker,
    LLMRequest,
    MemoryDraft,
    MemoryInput,
    OrderedMap,
    RuntimeHooks,
)
from aidev_memory.telemetry import LLMAttempt
```

### 2.1 核心记忆扁平模型（`MemoryInput` 与 `MemoryDraft`）

所有契约均为 `@dataclass(frozen=True)`，统一采用与工程模型对齐的**平铺字段**，已剥离全部平台存储专属字段；传入的空白字符串 `""` 会自动归一化为 `None`。

| 模型 | 用途 | 字段清单 | 关键约束与 `embed_text` 向量化规则 |
|---|---|---|---|
| **`MemoryInput`** | 传入已有活跃记忆 | `memory_id`, `layer`, `memory_type`, `content`, `details`, `conditions`, `derive_mode`, `from_refs`, `created_at`, `citation_count`, `last_cited_at` | `created_at` / `last_cited_at` 须带时区（自动转 UTC）；`embed_text` 对 `experience` 自动拼接 `f"{content}\n{conditions}"`，对 `fact` **仅取 `content`（不混入 `details` 原文）** |
| **`MemoryDraft`** | SDK 产出的待落库草稿 | `layer`, `memory_type`, `content`, `details`, `conditions`, `derive_mode`, `from_refs` | `source` 层不带 `derive_mode`；`derived` 层仅允许 `user_profile` / `experience`、必带 `derive_mode` 且 `from_refs` 非空；仅 `fact` 可带 `details`，仅 `experience` 可带 `conditions` |

### 2.2 外部回调、运行钩子与双层短句柄机制

| 协议 / 类型 | 签名 / 核心字段 | 说明 |
|---|---|---|
| **`LLMInvoker`** | `Callable[[LLMRequest], str]` | 单次同步模型调用回调（`LLMRequest` 含 `prompt_name`, `system_prompt`, `user_prompt`）。**底层客户端须设 `max_retries=0`**，超时或网关异常直接抛出，由 SDK 统一控制退避重试与输出兜底 |
| **`EmbedInvoker`** | `Callable[[Sequence[str]], Sequence[Sequence[float]]]` | 可选批量向量化回调。仅在复合服务缺失预计算向量时按需补算；传 `None` 时自动走确定性无向量降级，**工程侧无需伪造 `[1.0]` 假向量** |
| **`RuntimeHooks`** | `check_cancelled`, `fatal_exceptions`, `map_ordered`, `on_llm_attempt` | 支持取消穿透、致命异常零重试透传、多批次有序并发执行（`OrderedMap`）与单次尝试遥测上报 |
| **`LLMAttempt`** | `prompt_name`, `attempt`, `status`, `duration_seconds`, `prompt_bytes`, `raw_valid`, `fallbacks_applied` | 单次模型调用的监控指标事件（对齐 `aidev_rag.telemetry`，仅用于耗时/重试/兜底命中率上报，天生不含提示词或记忆原文，不做文本脱敏）；仅当模型原始输出未经任何兜底修复一次通过校验时 `raw_valid=True` |

**双层短句柄处理机制（已全量内置）**：
1. **LLM 调用内局部短句柄（SDK 自动托管，开发零感知）**：所有 Prompt 调用前自动通过 `build_short_handles` 将真实 UUID 映射为紧凑短句柄（源/通用记忆 `m1..mN`、待合并派生记忆 `d1..dK`、目录领域 `d1..dM`、目录主题 `t1..tK`、新候选固定 `"candidate"`），校验通过后自动还原为真实 `memory_id`，既省 Token 又根绝长 UUID 抄写幻觉。
2. **Agent 对话级目录短句柄（`ToolHandleMap`）**：传给 `CatalogService.render_summary(..., handle_map=hmap)` 时，将常驻目录中的长 ID 渲染为 `d1`/`t1`；Agent 调用浏览或限域检索工具时，宿主通过 `hmap.resolve("t1", "t")` 还原真实 `topic_id`。

### 2.3 提示词默认语言、多语言配置与内置 LLM 输出兜底策略

- **默认使用中文提示词**：所有服务在不传 `config` 或使用 `AlgorithmConfig()` 时，**默认使用中文 Prompt（`prompt_language=PromptLanguage.ZH`）** 与中文字符预算及固定画像域名 `"用户画像"`；如需英文提示词，推荐调用 `AlgorithmConfig.for_language("en", **overrides)`，一键切换英文 Prompt、英文画像域名 `"User Profile"` 与英文约 2 倍字符上限预设。
- **全量同步 `aidev-memory` 的 13 项校验期兜底 + 2 项业务降级**：

| 兜底层级 | 策略名称 | 自动修复 / 降级行为 |
|---|---|---|
| **JSON 解析兜底**<br>*(单次调用内免重试修复，记入 `fallbacks_applied`)* | `strip_markdown_fence` / `extract_trailing_json` / `append_missing_closing_brace` | 剥离 ```` ```json ```` 代码块围栏、剥离前置解释文本提取尾部 JSON、补全末尾漏写的单个右花括号 `}` |
| **顶层容器兜底** | `unwrap_singleton_list` / `wrap_list_container` / `wrap_singleton_memory` | 单对象被外包 `[{...}]` 时解包；单列表任务返回裸数组 `[...]` 时补齐根键；`source_memory_merge` 返回裸单对象 `{...}` 时包装为 `{"memories": [{...}]}` |
| **任务字段兜底** | `fill_review_rewrite_type` / `ignore_resolve_extra_keys` / `normalize_non_source_update_mode` | 复核改写省略固定 `type` 时回填；消解忽略多余 `thought`/`reason` 等字段；非 `source UPDATE` 误填 `update_mode` 时自动置 `None` |
| **目录与长度/子项兜底** | `ignore_empty_catalog_group` / `dedup_single_catalog_assignment` / `soft_truncate_chars` / `drop_invalid_items` | 忽略空 `memory_ids: []` 分组；单条重放重复归类取首项落位；字段 `<= 1.5x` 上限时按自然句界软截断；列表抽取/派生仅剔除违规单条、保留同批合法项 |
| **重试耗尽业务降级** | `PartialCatalogPlan` 拆单重放 / `fallback_catalog_summary` | 目录规划批次耗尽重试仍部分失败时，先保留合法分组再将残余项**逐条拆单重放**（仍失败入 `unassigned_ids`）；节点摘要耗尽重试时保留旧摘要或确定性截断兜底 |

### 2.4 枚举与异常体系速查

- **`aidev_memory.enums`（全部继承 `StrEnum`，天然与裸字符串相等兼容）**：`MemoryLayer`（`source` / `derived`）、`MemoryType`（`user_profile` / `fact` / `experience`）、`DeriveMode`（`in_domain` / `cross_domain`）、`ResolveAction`（`ADD` / `UPDATE` / `SKIP`）、`UpdateMode`（`append` / `modify`）、`ReviewAction`（`RETAIN` / `UPDATE` / `INVALIDATE`）、`OrganizeRoute`（`derive` / `merge`）、`SessionRole`、`SessionTrigger`、`CatalogMode`、`PromptLanguage`、`PromptName`、`AttemptStatus`。
- **`aidev_memory.exceptions`（纯单继承树，唯一根异常 `MemorySDKError`）**：
  - `InvalidOptionsError`：`AlgorithmConfig` / `RerankOptions` / `RuntimeHooks` 配置非法；
  - `InvalidInputError`：运行期入参字段组合、时区或向量维度非法；
  - `PromptValidationError`：模型输出经内置兜底修复后仍违反结构或业务约束；
  - `UpstreamCallError`：模型调用耗尽重试预算（保留 `prompt_name`、`last_error` 与 `__cause__`）；
  - `CatalogCoverageError`：目录快照定稿时未能无重无漏覆盖预期活跃记忆集。

---

## 3. `SessionMemoryService`（会话压缩与记忆抽取）

内聚 `preprocess_session` 与 `extract_session_memories` 两个流程。原生支持 OpenAI 拆分式 `role="tool"` 消息与工程侧内联 `SessionToolCall.result_text` 写法，自动跳过 `role="system"` 并默认裁掉首部未配对非 `user` 残片。

```python
from aidev_memory.enums import SessionRole, SessionTrigger
from aidev_memory.protocols import SessionCompressResult, SessionExtractResult, SessionMessage, SessionToolCall
from aidev_memory.services.session import SessionMemoryService


class SessionMemoryService:
    def __init__(self, config: AlgorithmConfig | None = None) -> None: ...

    def extract(
        self,
        messages: Sequence[SessionMessage],
        *,
        llm: LLMInvoker,
        session_date: str | None = None,  # YYYY-MM-DD，用于锚定相对时间
        history: Sequence[SessionMessage] = (),  # 历史轮次上下文（默认截取最近 5 轮指代消解）
        trigger_reason: SessionTrigger | str = SessionTrigger.MANUAL,
        elapsed_idle_seconds: float | None = None,  # trigger_reason="idle_timeout" 时校验是否 >= 600s
        internal_message_ids: Iterable[str] = (),  # 需剔除的内部消息 ID
        memory_tool_names: Iterable[str] = (),  # 需过滤防回环的记忆读写工具名
        no_detail_message_ids: Iterable[str] = (),  # 命中后压制当批 fact.details 抽取的消息 ID
        drop_leading_non_user: bool = True,
        hooks: RuntimeHooks | None = None,
    ) -> SessionExtractResult: ...

    def compress(self, messages: Sequence[SessionMessage], **kwargs) -> SessionCompressResult: ...
```

- **使用建议**：常规链路直接调 **`extract(...)`** 一站式完成压缩封批与源记忆抽取；仅当宿主需在网关侧先纯计算切批落盘、再投递异步 Worker 抽取时，才单独调用 `compress(...)`。
- **产出与落库**：`result.candidates` 返回 `0..N` 条 `MemoryDraft(layer="source")`；`result.consumed_message_ids` 返回本轮已封批消费的消息 ID，宿主据此组装会话 `evidence_refs` 并保留 `result.remaining_messages` 等待下轮封批。

```python
session_svc = SessionMemoryService()
res = session_svc.extract(
    [
        SessionMessage(role=SessionRole.USER, content="网关限流统一改成 2000 QPS", message_id="msg-1"),
        SessionMessage(
            role=SessionRole.ASSISTANT,
            content="已更新网关限流配置",
            message_id="msg-2",
            tool_calls=(SessionToolCall(tool_name="apply_cfg", arguments='{"qps":2000}', result_text="applied"),),
        ),
    ],
    llm=call_llm,
    session_date="2026-06-15",
    memory_tool_names=("memory_search", "memory_read"),
)
# res.candidates -> 0..N 条 source 草稿，逐条送入 MemoryIngestionService.resolve()
```

---

## 4. `MemoryIngestionService`（显式写入、工具规范渲染与记忆消解）

负责显式写入准备（`prepare_write`）、面向平台写入/更新工具 `description` 的同源记忆写作规范拼接（`memory_write_guide`，直接按配置语言与字符上限展开 `memory_types` 的通用写作规范及各类型边界与输出格式，纯计算零 LLM），以及全链路所有新候选草稿（会话抽取、显式写入、自动 Dream 派生）的统一**记忆消解**（`resolve`，命中 `UPDATE` 时会在内部自动完成源/派生合并子流程）。

```python
from aidev_memory.protocols import DerivedSourceBundle, ResolveResult
from aidev_memory.services.ingestion import MemoryIngestionService


class MemoryIngestionService:
    def __init__(self, config: AlgorithmConfig | None = None) -> None: ...

    def memory_write_guide(
        self,
        *,
        memory_types: Sequence[MemoryType | str] | None = None,  # None 表示全部三类；按需可只渲染子集
    ) -> str: ...

    def prepare_write(
        self,
        content: str,
        *,
        memory_type: MemoryType | str | None = None,  # 指定时免 LLM 出 1 条；为 None 时调 LLM 抽 1..N 条
        details: str | None = None,  # 仅 memory_type="fact" 可传
        conditions: str | None = None,  # 仅 memory_type="experience" 可传
        write_date: str | None = None,
        llm: LLMInvoker | None = None,
        hooks: RuntimeHooks | None = None,
    ) -> tuple[MemoryDraft, ...]: ...

    def resolve(
        self,
        candidate: MemoryDraft,
        recalled_matches: Sequence[MemoryInput],  # 宿主按同桶 + 同 layer + 同 memory_type 召回的 Top-10 活跃记忆
        *,
        llm: LLMInvoker,
        candidate_vector: Sequence[float] | None = None,
        match_vectors: Mapping[str, Sequence[float]] | None = None,
        embed: EmbedInvoker | None = None,
        load_derived_sources: Callable[[str], DerivedSourceBundle] | None = None,
        now: datetime | None = None,
        hooks: RuntimeHooks | None = None,
    ) -> ResolveResult: ...
```

- **`resolve` 三种决策产出与宿主落库动作**：
  - `action == "SKIP"`：`final_draft=None`（`0` 条），无需写库。
  - `action == "ADD"`：`final_draft` 为 `1` 条新草稿，直接新增落库（若为 `source + experience` 则入 P1 `behavior_pending`，其他 `source` 入 `ready_source_ids`，并标记目录变更 P3）。
  - `action == "UPDATE"`：`resolve` 内部自动执行合并子流程并输出新版本 `final_draft`（`1` 条），宿主将 `target_memory_id` 旧记录置为 `superseded` 失效并写入新记录：
    - **`source` 且 `update_mode == "append"`（增量补充减负）**：写事务内将依赖旧源的活跃 `derived.from_refs` **静默换绑至新源 ID**，**跳过 P2 `review_pending`**；且仅当旧源尚未被 Dream 消费时就地替换 `ready_source_ids`（不净增 30 条 Dream 水位）。
    - **`source` 且 `update_mode == "modify"`（覆写纠错）**：将依赖旧源的活跃 `derived` 入队 P2 `review_pending` 复核。
    - **`derived` 更新**：SDK 仅在命中 `derived UPDATE` 时按需调用一次 `load_derived_sources(target_memory_id)` 拉取旧派生与新候选的活跃支撑源合集完成内部合并与支撑源重选，未命中不触发额外查库。

```python
ingest_svc = MemoryIngestionService()

# 平台注册 Agent 写入/更新工具时，拉取带动态字符上限的记忆类型与写入要求拼入 tool description
tool_description = "显式写入或更新记忆。\n" + ingest_svc.memory_write_guide()

drafts = ingest_svc.prepare_write("2026-06-15 确认网关限流阈值为 2000 QPS", memory_type=MemoryType.FACT)
outcome = ingest_svc.resolve(drafts[0], recalled_top10, llm=call_llm)
```

---

## 5. `MemoryDerivationService`（行为提取、手动/自动派生与复核）

严格分离前台**手动记忆整理/派生**（`derive_manually`）与后台**自动 Dream 聚类派生**（`derive_automatically`），并包含前置经验行为提取（`extract_behavior`）与下游源失效复核（`review_derived`）。

```python
from aidev_memory.protocols import AutoDeriveResult, BehaviorDraft, ManualDeriveResult, ReviewPlan
from aidev_memory.services.derivation import MemoryDerivationService


class MemoryDerivationService:
    def __init__(self, config: AlgorithmConfig | None = None) -> None: ...

    # 1. [后台 P1] 经验源行为模式提取（非 experience 源免 LLM 直接返回 behavior_pattern=None）
    def extract_behavior(
        self,
        source: MemoryInput,
        *,
        llm: LLMInvoker,
        hooks: RuntimeHooks | None = None,
    ) -> BehaviorDraft: ...

    # 2. [前台手动整理] 选中 2..20 条活跃记忆：按 invalidate_sources 分流「派生」与「失效合并」
    def derive_manually(
        self,
        selected_sources: Sequence[MemoryInput],
        *,
        llm: LLMInvoker,
        invalidate_sources: bool = False,
        target_types: Sequence[MemoryType | str] | None = None,
        allowed_merge_types: Sequence[MemoryType | str] | None = None,
        derived_to_sources: Mapping[str, Sequence[MemoryInput]] | None = None,
        min_sources: int | None = None,
        now: datetime | None = None,
        hooks: RuntimeHooks | None = None,
    ) -> ManualDeriveResult: ...

    # 3. [后台 P4] 自动 Dream 同域+跨域聚类与逐组容错派生
    def derive_automatically(
        self,
        seed_source_ids: Sequence[str],
        pool_sources: Sequence[MemoryInput],
        *,
        llm: LLMInvoker,
        content_vectors: Mapping[str, Sequence[float]] | None = None,
        behavior_vectors: Mapping[str, Sequence[float]] | None = None,
        cross_seed_neighbors: Mapping[str, Sequence[str]] | None = None,
        embed: EmbedInvoker | None = None,
        enable_in_domain: bool = True,
        enable_cross_domain: bool = True,
        isolate_group_errors: bool = True,
        min_sources: int | None = None,
        hooks: RuntimeHooks | None = None,
    ) -> AutoDeriveResult: ...

    # 4. [后台 P2] 源记忆修改/失效后的下游派生两阶段复核
    def review_derived(
        self,
        derived: MemoryInput,
        eligible_sources: Sequence[MemoryInput],
        *,
        llm: LLMInvoker,
        behavior_vectors: Mapping[str, Sequence[float]] | None = None,
        content_vectors: Mapping[str, Sequence[float]] | None = None,
        hooks: RuntimeHooks | None = None,
    ) -> ReviewPlan: ...
```

### `derive_manually` 按 `invalidate_sources` 分流与产出规则

| `invalidate_sources` | 返回 `route` | 执行流程与适用场景 | 产出草稿与精确数量 | 原记忆状态（防误删机制） |
|---|---|---|---|---|
| **`False`**<br>*(默认：原记忆不失效)* | `"derive"` | 调用 `dream_derive` 归纳跨事件规律（若勾选含 `derived` 记忆，通过 `derived_to_sources` 传入其关联活跃 `source`） | `MemoryDraft(layer="derived")`：**`0..N` 条**（模型认为所选记忆缺乏可抽象规律、不符合派生条件，或有效源不足 2 条时，会返回 **`0` 条**） | 原记忆全部保留有效：`invalidated_ids=()`, `untouched_ids` 为全部所选 ID |
| **`True`**<br>*(原记忆置为失效)* | `"merge"` | 调用 `source_memory_merge` 将同事项记忆整合去重（输入可混合 `source` 与 `derived`） | `MemoryDraft(layer="source")`：**`0..N` 条**（存在同事项可合组时产出 `1..N` 条；**模型认为所选记忆彼此无关、不符合合并条件时，同样可能返回 `0` 条**） | **仅实际合入草稿 `from_refs` 的记忆**进入 `invalidated_ids`（宿主置为 `merged` 失效）；返回 `0` 条时 `invalidated_ids=()`，所有原记忆均留在 `untouched_ids` 保持有效 |

> **开发接入澄清（空结果属正常业务语义）**：无论是**手动派生**（`invalidate_sources=False`）还是**手动合并**（`invalidate_sources=True`），当模型判断所选记忆不符合派生或合并条件时，**均有概率正常返回 `0` 条草稿（`res.drafts == ()`）**。此时 `res.invalidated_ids` 为空，原记忆全部保留在 `res.untouched_ids` 中保持有效；工程接口与管理台前端应将其视为正常业务结果（友好提示“所选记忆暂不符合派生/合并条件，未生成新记忆且原记忆无变更”），切勿当作异常报错或误将原记忆置为失效。

```python
deriv_svc = MemoryDerivationService()

# 手动派生（保留原记忆有效 -> 产出 0..N 条 derived 草稿）
res_derive = deriv_svc.derive_manually([src_1, src_2], llm=call_llm, invalidate_sources=False)

# 手动失效合并（合入同事项记忆并将被消费原记忆列入 invalidated_ids -> 产出 0..N 条 source 草稿，均不满足合并条件时为 0 条）
res_merge = deriv_svc.derive_manually([src_1, src_2, unrelated_src], llm=call_llm, invalidate_sources=True)
```

---

## 6. `CatalogService`（两级目录一站式更新与常驻渲染）

将「基线失效剔除 → 普通池/画像池余弦聚类与滚动规划（含失败拆单重放）→ 超限主题阶段 1 按周压缩 + 阶段 2 `1 -> 2..6` FPS 拆分与异常原子回滚 → 自底向上摘要刷新与覆盖校验定稿」完整收口为一站式 **`update(...)`** 方法，并提供 L0 常驻 6 级字节降级渲染 **`render_summary(...)`**。

```python
from aidev_memory.enums import CatalogMode
from aidev_memory.protocols import CatalogSnapshot, CatalogSnapshotResult, CompactCommitResult
from aidev_memory.services.catalog import CatalogService, ToolHandleMap


class CatalogService:
    def __init__(self, config: AlgorithmConfig | None = None) -> None: ...

    def update(
        self,
        active_records: Sequence[MemoryInput],
        *,
        llm: LLMInvoker,
        baseline: CatalogSnapshot | None = None,
        mode: CatalogMode | str = CatalogMode.INCREMENTAL,  # "incremental" 增量更新 | "rebuild" 全量重建
        vectors: Mapping[str, Sequence[float]] | None = None,
        embed: EmbedInvoker | None = None,
        recall_candidate_topics: Callable[[CatalogWorkTree, Sequence[MemoryInput]], Sequence[str]] | None = None,
        on_compact_merge: Callable[[str, Sequence[MergedSourceDraft]], CompactCommitResult] | None = None,
        enable_compact: bool = True,
        enable_split: bool = True,
        render_summary: bool = True,
        now: datetime | None = None,
        hooks: RuntimeHooks | None = None,
    ) -> CatalogSnapshotResult: ...

    def render_summary(
        self,
        snapshot: CatalogSnapshot | None,
        *,
        ranked_domain_ids: Sequence[str] | None = None,
        max_bytes: int | None = None,
        handle_map: ToolHandleMap | None = None,
    ) -> str: ...
```

- **超限主题阶段 1 压缩回调要点**：当二级主题活跃成员数超过 `catalog_topic_compact_threshold`（默认 `40`）时，阶段 1 会将该主题下高相似的 **`source` 与 `derived` 记忆一并按自然周合并**为新的 `MergedSourceDraft`。宿主在 `on_compact_merge(topic_id, drafts)` 中落库新 `source` 记录时，须将 `draft.from_refs` 覆盖的所有输入记忆（无论原层级是 `source` 还是 `derived`）统一置为 `merged` 失效，并返回 `CompactCommitResult(added_records, removed_ids, added_vectors)`。

```python
cat_svc = CatalogService()

# 一步完成增量规划 + 超限主题先压后拆 + 摘要刷新与快照定稿
res = cat_svc.update(
    active_records,
    baseline=latest_snapshot,
    vectors=record_vectors,
    on_compact_merge=commit_topic_compaction_to_db,
    llm=call_llm,
)
if res.changed:
    save_catalog_snapshot(res.snapshot, res.rendered_summary)

# 在线对话按当前查询相关性优先排序一级领域并生成会话级 d1/t1 短句柄目录
hmap = ToolHandleMap()
l0_text = cat_svc.render_summary(res.snapshot, ranked_domain_ids=["dom-arch"], handle_map=hmap)
```

---

## 7. `RetrievalRerankService`（检索融合与活跃度重排）

纯标准库计算服务（零 LLM 调用），接收工程侧召回的检索分数与记忆活跃度指标（引用次数、创建时间、最近引用时间），重算活跃度分、综合排序分与最终名次。

```python
from aidev_memory.protocols import RankedMemory, RerankOptions, RetrievalCandidate
from aidev_memory.services.retrieval import RetrievalRerankService


class RetrievalRerankService:
    def __init__(self, config: AlgorithmConfig | None = None) -> None: ...

    def rerank(
        self,
        candidates: Sequence[RetrievalCandidate],
        *,
        top_k: int | None = None,
        now: datetime | None = None,
        options: RerankOptions | None = None,
    ) -> tuple[RankedMemory, ...]: ...

    def compute_activity(
        self,
        *,
        citation_count: int = 0,
        created_at: datetime | None = None,
        last_cited_at: datetime | None = None,
        now: datetime | None = None,
        options: RerankOptions | None = None,
    ) -> float: ...

    @staticmethod
    def fuse_rrf(
        channels: Mapping[str, Sequence[str]],
        weights: Mapping[str, float] | None = None,
        *,
        k: int = 60,
    ) -> dict[str, float]: ...
```

- **重排口径（严格对齐 `aidev-memory` `search_read`）**：
  - 先按 `retrieval_score` 降序排列，以段首分数 `anchor` 为基准，将相对分差在 `rel_tie_tolerance`（默认 `5%`，即 `anchor - score <= 0.05 * anchor`）内的候选划为同一近似等价段，段内按无 TTL 活跃度分 `activity_score` 降序破平，防止高引用但低相关的旧记忆越级压过显著更相关的结果；
  - 每条结果同时输出与最终名次严格单调一致、与原始检索分同量纲的重算分 `final_score = anchor * (1 - tol + tol * activity_score)`，无论是 RRF 分数还是向量余弦分均无需额外归一化即可直接使用。

```python
rerank_svc = RetrievalRerankService()
fused = rerank_svc.fuse_rrf({"dense": ["m1", "m2"], "bm25": ["m2", "m3"]}, weights={"dense": 1.0, "bm25": 0.8})
ranked = rerank_svc.rerank(
    [
        RetrievalCandidate(
            memory_id=mid,
            retrieval_score=score,
            citation_count=meta[mid].citation_count,
            created_at=meta[mid].created_at,
            last_cited_at=meta[mid].last_cited_at,
        )
        for mid, score in fused.items()
    ],
    top_k=10,
)
```

---

## 8. 工程宿主接入核对清单与版本迁移

### 8.1 工程宿主接入 6 条核心注意事项

1. **锁外执行 SDK，短锁乐观提交**：所有含 `llm` / `embed` 回调的 SDK 工具必须在数据库事务与分布式桶锁**之外**调用；拿到草稿后再进短锁校验目标记录 `revision` / `status` 并落库。
2. **脱敏与平台字段归属后台**：SDK 不做正则脱敏且不收发 `user_id` / `bucket_id` / `session_id`；消息入队前与草稿落库前统一走后台脱敏网关，并由宿主绑定分桶与可见性字段。
3. **`source UPDATE(append)` 静默换绑减负**：命中 `update_mode == "append"` 时，宿主在写事务内将下游活跃 `derived.from_refs` 静默换绑至新源 ID，跳过入队 `review_pending`，且不净增已消费源的 Dream 累计水位。
4. **目录阶段 1 压缩不限 `source` 层**：实现 `CatalogService.update(..., on_compact_merge=...)` 回调时，不要过滤排除 `layer == "derived"` 的被合并输入项。
5. **缺失向量直接传 `None`**：单条记录尚未完成异步向量化时直接传 `None` 或省略对应向量键，切勿伪造 `[1.0]` 假向量。
6. **生产日志严禁打印明文**：日志与监控仅记录 `LLMAttempt` 指标字段及记忆 ID/条数统计，严禁打印会话消息、记忆正文/明细或提示词原文。

### 8.2 从 `0.0.1rc2` 升级至 `0.0.1rc4` 接口迁移对照表

| `0.0.1rc2` 旧原子接口 / 模型 | `0.0.1rc4` 新服务门面 / 模型 | 核心升级点 |
|---|---|---|
| `MemoryItem`（嵌套 `MemoryBody`） / `MemoryCandidate` / `CatalogSnapshot(user_id)` | `protocols.MemoryInput` / `MemoryDraft` / `CatalogSnapshot` | 全面拍平为扁平字段（`memory_type`, `content`, `details`, `conditions`, `citation_count`, `last_cited_at`），彻底剥离 `user_id`、`session_id` 等平台字段 |
| `extract_session_memories(...)` | `SessionMemoryService.extract(...)` / `.compress(...)` | 原生兼容内联 `result_text`、`role="system"` 过滤与首部非 `user` 残片裁剪；移除 SDK 侧脱敏 |
| `write_memory(...)` | `MemoryIngestionService.prepare_write(...)` | 返回零平台字段的 `tuple[MemoryDraft, ...]` |
| `resolve_memory` + `merge_source_memories(targeted)` + `merge_derived_memories` | `MemoryIngestionService.resolve(...)` | 统一为记忆消解入口（内部隐藏源/派生合并子流程）；新增 `length_usage` 注入、`update_mode`（`append`/`modify`）、`fact` 明细免重写拼接与派生源按需延迟加载 |
| `extract_behavior_pattern(...)` | `MemoryDerivationService.extract_behavior(...)` | 非 `experience` 源免 LLM 自动返回 `None` |
| `derive_memories`（手动场景）+ `merge_source_memories(free)` | `MemoryDerivationService.derive_manually(..., invalidate_sources=...)` | 统一手动整理入口（对齐 `memory_organize`）：`False` 走派生产出 `0..N` 条 `derived`；`True` 走合并产出 `0..N` 条 `source` 并返回 `invalidated_ids` |
| `cluster_in_domain_sources` + `cluster_cross_domain_experiences` + `derive_memories` | `MemoryDerivationService.derive_automatically(...)` | 内聚同域+跨域聚类与单组异常隔离（无可用向量时不硬凑伪同域簇） |
| `review_derived_memory(...)` | `MemoryDerivationService.review_derived(...)` | 两阶段复核与跨域双阈值守卫 |
| `CatalogWorkTree` + `cluster_*` + `plan_catalog_assignments` + `propose_topic_split` + `assign_split_topic_members` + `finalize_catalog_snapshot` | `CatalogService.update(...)` | **8 合 1 一站式更新**：废弃旧二分原型向量分配，升级为 `source+derived` 联合压缩 + `1 -> 2..6` FPS 拆分（画像域解限）+ `fixed` 重分配 + 原子回滚 |
| `render_catalog_summary(...)` | `CatalogService.render_summary(...)` + `ToolHandleMap` | 标题行新增 `[N]` 记忆条数标注 |
| （工程侧自行维护 `domain/scoring.py`） | `RetrievalRerankService.rerank(...)` / `.fuse_rrf(...)` / `.compute_activity(...)` | 标准化的检索分 + 无 TTL 活跃度重排打分与多路 RRF 融合 |

---

## 9. 本地开发与验证

在插件目录 `src/plugins/aidev_memory` 下执行：

```bash
make init    # 初始化开发虚拟环境
make test    # 运行全量离线单元测试
make lint    # 运行 ruff 代码规范与格式检查（对齐仓库根 pyproject.toml）
make build   # 构建 wheel / sdist 分发包
```

- **SDK 单测已覆盖**：包根零泄露与单向分层依赖 AST 检查、全部 13 套双语 Prompt 与 `memory_types` 的物理多行格式与 SHA-256 指纹锁死、扁平契约强类型校验、13 项输出兜底与 2 项业务降级、重试退避与异常穿透、NumPy/纯 Python 向量运算一致性、五大服务全部主分支与回滚边界。
- **宿主联调验收范围（不在无状态 SDK 单测内）**：后台敏感信息脱敏网关、真实 LLM/Embedding 网关鉴权与限流、MySQL/Milvus 事务与分布式桶锁并发冲突重试、Celery 异步队列调度。
