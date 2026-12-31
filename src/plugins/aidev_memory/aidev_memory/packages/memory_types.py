"""共享记忆类型定义、适用边界与落盘格式规范（由 scripts/sync_sdk_prompts.py 从 YAML 自动生成）。"""

MEMORY_TYPE_SPECS: dict[str, dict[str, str]] = {
    "zh": {
        "common": """\
#### 记忆正文通用写作规范

- 独立自包含：一条 `content` 只回答一个可独立查询或更新的问题，脱离原上下文仍可准确理解。
- 消除含混指代：用证据中明确的主体（如“用户”或具体人名/系统名）、对象及必要的专有名词、数值和单位替换“它”“这个”“刚才那个”等指代；使用代词时，所指对象须在同一条正文内明确。
- 忠实于证据：保留原始专名、代码标识、数值与单位；省略输入未提供的未知信息，不主观补全，不对多笔原始数值自行心算加总、差值或均值（仅保留输入明确给出的汇总数）。
- 精炼留余量：字段字符上限仅为安全边界，正文应保持凝练紧凑、远低于上限；不要在推理过程中逐词统计字符数，或为了贴近上限反复删改措辞。
- 字段各司其职：记忆 ID 和处理理由分别放入对应协议字段，不混写入 `content`。""",
        "user_profile": """\
#### 记忆类型：user_profile（用户画像）

- **类型描述**：记录当前用户本人相对稳定的长期特征，包括基础身份属性与跨场景反复体现的偏好、习惯和行为模式。
- **适用范围与边界**：
  - 收录范围：当前用户本人的身份信息（姓名、年龄、所在地、职业、雇主、团队角色等），以及明确表达或有稳定证据支持的偏好、习惯和行为模式。
  - 排除边界：单次任务的一次性要求、偶发行为、未经证实的助手推测，以及他人的身份或偏好（他人信息归入 `fact`）。
- **输出字段与格式要求**：
  - `content`（必填，非空字符串，上限 {profile_content_max_chars} 字符）：单条只记录一项可独立查询或更新的用户画像。
    - 子格式 1（身份属性）：使用「用户的〈属性〉是〈值〉」或等义第三人称陈述句（例如「用户的职业是后端工程师，就职于某云计算团队。」）。
    - 子格式 2（偏好、习惯与行为模式）：使用「用户在〈场景〉时〈偏好或惯常做法〉」（例如「用户在技术评审时习惯先读结论，再看依据。」）；无特定场景时直接写明稳定偏好或习惯。
    - 子格式要求：存在明确例外条件时一并写入 `content`；仅描述当前用户本人，不使用无依据的人格标签。
  - 其他字段：不支持 `details` 和 `conditions`，一律省略。""",
        "fact": """\
#### 记忆类型：fact（事实）

- **类型描述**：记录具体发生或已确立的客观信息与任务状态，供后续准确回忆事件经过、决策约束及当前进展。
- **适用范围与边界**：
  - 收录范围：具体事件、行动、经历、客观事实、决策和约束，以及任务与持续活动的目标、实际行动、进展、结果和遗留问题；包括他人身份与情况、当次明确要求、工具核验结果。
  - 排除边界：无实质信息的寒暄与确认、未加区分地将计划或助手建议记作已完成事实，以及可直接独立复用的通用操作规范（属于 `experience`）。
- **输出字段与格式要求**：
  - `content`（必填，非空字符串，上限 {fact_content_max_chars} 字符）：单条记录一个可独立查询或更新的完整事实（同一具体项目方案、邮件草稿、会议纪要或配置的多项属性归属同一条事实，主旨与核心标识写进 `content`，多字段明细结构化写入 `details`），使用第三人称陈述句。
    - 子格式 1（事件、客观事实、决策与约束）：使用「〈已知时间〉，〈主体或对象〉〈具体事项、取值或状态〉」；时间未知时省略时间前缀。
    - 子格式 2（任务与持续活动）：按「目标与约束 → 实际动作 → 进展/结果或当前阻塞/遗留问题」顺序组织，写清任务对象与当前状态。
    - 子格式要求：保留回答该事实必需的专名、数值、单位和统计范围；明确区分计划、已执行和已验证；否定结果必须限定在实际检查范围内，不得扩大为全局不存在；不要把大段逐字原文粘贴进 `content`。
  - `details`（必填，仅 `fact` 适用，字符串或 `null`，落盘上限 {fact_details_max_chars} 字符）：不参与检索向量，`content` 负责检索命中，`details` 在命中后供按需回读提供精确细节，统一由模型直接填写。
    - 何时填写：仅当存在 `content` 未写全、或写进正文过于冗长繁杂，但脱离了又难以核实或保证该事实独立理解/复用的具体原始产物与细节时填写非空文本；若 `content` 已把事实要点与关键数值交代清楚，将 `details` 设为 `null` 或空字符串 `""`，不要把正文内容原样复读进 `details`。
    - 结构化产出要求：禁止写成无结构的散文流水账；包含多项明细时按小节标题（如 `### <名称>`）或空行分块组织，按内容形态原样结构化保留：
      - 表格 / 结构化清单：保持原始行列对应关系，使用 Markdown 表格（`| 列1 | 列2 |`）或逐行 `key: value` / 列表格式，不得压扁成一段自然语言；
      - 代码 / 配置 / JSON / YAML：使用带语言标识的代码块（如 ```` ```yaml ... ``` ````）原样保留缩进、键名、符号与换行；
      - 命令与关键输出 / 日志 / 报错：使用代码块或逐行原文保留实际命令及承载发现的关键输出（路径、数值、版本、状态码、报错原文），不篡改、不四舍五入；
      - 多行计划 / 日程 / 参数规格：按原始层级逐行保留日期、阶段、时段、取值、单位与约束，去掉对话寒暄外壳但保留全部给定值，不杜撰空缺。
  - 其他字段：不支持 `conditions`，一律省略。""",
        "experience": """\
#### 记忆类型：experience（经验）

- **类型描述**：记录在同类情境下可重复采用的方法、操作规范、决策理由及有价值的失败教训，使后续同类任务无需重新摸索。
- **适用范围与边界**：
  - 收录范围：可复用的方法、步骤、规范、有依据的决策理由、适用条件、用户提出的修正意见，以及明确触发条件和后果的失败路径或避坑要点；证据须同时说明何时适用及具体做法。
  - 排除边界：空泛口号、常规单步操作、单纯追问缺失信息，以及尚未说明做法的纯结论（以上按 `fact` 判断或跳过）。
- **输出字段与格式要求**：
  - `content`（必填，非空字符串，上限 {experience_content_max_chars} 字符）：单条只记录一个可独立复用的方法、规范或失败教训，按以下固定顺序在 `content` 字符串内组织中文栏目（无内容的选填栏目直接省略）：
    - `场景：`（必填，首行）：用简洁陈述说明要解决的具体问题或触发该经验的同类情境。
    - `做法：`（必填，下一段）：用动词写出可直接执行的方法、规范或规避措施；多步骤时从 `1.` 开始逐行编号；仅影响某一步的分支条件、用户修正或选择理由直接写在该步骤中。
    - `验证：`（选填）：仅当证据提供了明确成功判据时填写，写明可观察的验证指标或通过结果。
    - `注意：`（选填）：仅当证据存在独立的有价值失败路径或风险点时填写，写明触发条件及对应后果。
  - `conditions`（必填，仅 `experience` 适用，字符串或 `null`，上限 {experience_conditions_max_chars} 字符）：仅记录采用整套方法前共同依赖的环境、版本、组件、范围或其他前提条件；只写证据明确指出的条件，无适用条件时设为 `null` 或空字符串 `""`。
  - 其他字段：不支持 `details`，一律省略。""",
    },
    "en": {
        "common": """\
#### General Memory Writing Rules

- Standalone clarity: Each `content` answers one question that can be retrieved or updated independently without reading the original context.
- Reference resolution: Replace ambiguous pronouns ("it", "this", "that") with the explicit subject (such as "the user" or a specific person/system name), object, proper nouns, values, and units from the evidence; any pronoun must have an explicit referent within the same memory.
- Evidence fidelity: Preserve original proper nouns, code identifiers, numbers, and units; omit unknown information without guessing, and never perform mental arithmetic (such as sums, differences, or averages) across multiple raw figures—retain only totals explicitly stated in the input.
- Concise headroom: Character limits are safety upper bounds, not length targets; keep bodies concise and comfortably below the limit, and never count characters word by word or repeatedly trim phrasing in reasoning to fit close to the ceiling.
- Field separation: Put memory IDs and decision rationales in their dedicated fields rather than inside `content`.""",
        "user_profile": """\
#### Memory Type: user_profile

- **Type Description**: Captures lasting traits of the current user, including basic identity attributes and stable preferences, habits, or recurring behavior patterns.
- **Scope & Boundaries**:
  - Include: The current user's identity information (name, age, location, occupation, employer, team role) as well as explicitly stated or stably evidenced preferences, habits, and behavior patterns.
  - Exclude: One-off task requests, isolated actions, unconfirmed assistant assumptions, and attributes or preferences of other people (record other people under `fact`).
- **Output Fields & Format Requirements**:
  - `content` (required, nonempty string, max {profile_content_max_chars} chars): Records one independently queryable or updatable profile item.
    - Sub-format 1 (Identity attribute): Use "The user's <attribute> is <value>" or an equivalent third-person declarative sentence (for example, "The user is a backend engineer working on a cloud platform team.").
    - Sub-format 2 (Preference, habit, or behavior pattern): Use "When <situation>, the user prefers <choice>" or describe what the user routinely does (for example, "The user reads the conclusion before the evidence in technical reviews.").
    - Sub-format rules: Include any explicit exception in `content`; describe only the current user and avoid unsupported personality labels.
  - Other fields: `details` and `conditions` are not supported and must be omitted.""",
        "fact": """\
#### Memory Type: fact

- **Type Description**: Captures concrete events, established objective facts, decisions, constraints, and task states for accurate recall and continuation.
- **Scope & Boundaries**:
  - Include: Events, actions, experiences, objective facts, decisions, and constraints, as well as the goals, actual actions, progress, outcomes, and unresolved issues of tasks and ongoing activities; includes other people's identity/status, session-specific requirements, and verified tool results.
  - Exclude: Empty greetings or acknowledgments, plans or assistant suggestions misstated as completed facts, and general reusable procedures (which belong under `experience`).
- **Output Fields & Format Requirements**:
  - `content` (required, nonempty string, max {fact_content_max_chars} chars): Records one independently queryable or updatable complete fact in third-person declarative prose (keep multiple attributes of the same concrete project proposal, email draft, meeting note, or configuration inside one `fact`: put the core identifier, status, and takeaway in `content`, and place multi-field specifics in structured `details`).
    - Sub-format 1 (Event, objective fact, decision, or constraint): State what happened or what state the subject/object was in, including the known time or period when available.
    - Sub-format 2 (Task or ongoing activity): Cover, in order, the goal and constraints, actual actions taken, and the outcome or current blocker/open issues.
    - Sub-format rules: Keep proper names, values, units, and measurement scope needed to answer the question; distinguish clearly among planned, executed, and verified; limit negative findings strictly to the checked scope; do not paste large verbatim blocks into `content`.
  - `details` (required for `fact`, string or `null`, stored max {fact_details_max_chars} chars): Excluded from retrieval embeddings—`content` handles retrieval, while `details` supplies exact specifics on demand after retrieval and is written directly by the model.
    - When to fill: Fill with non-empty text only when there are concrete source artifacts or fine-grained specifics too verbose for `content`, yet omitting them would prevent the fact from being independently understood, verified, or reused; if `content` already states all key facts, values, and constraints clearly, set `details` to `null` or `""` rather than repeating `content`.
    - Structured output format: Never dump unstructured prose; when multiple artifacts exist, separate them with clear headings (such as `### <Title>`) or blank lines, preserving each artifact verbatim in its native structure:
      - Tables / structured lists: Preserve row-column alignment using Markdown tables (`| col1 | col2 |`) or line-by-line `key: value` / bullet lists—never flatten tables into prose;
      - Code / configs / JSON / YAML: Wrap in language-tagged fenced code blocks (such as ```` ```yaml ... ``` ````) preserving exact indentation, keys, punctuation, and line breaks;
      - Commands & key outputs / logs / errors: Preserve exact executed commands and load-bearing output lines (paths, numbers, versions, status codes, verbatim error text) in code blocks or exact lines without rounding or altering values;
      - Multi-line plans / schedules / parameter specs: Keep original hierarchy line by line (dates, phases, time slots, values, units, constraints), stripping conversational filler while keeping all given values intact without inventing missing fields.
  - Other fields: `conditions` is not supported and must be omitted.""",
        "experience": """\
#### Memory Type: experience

- **Type Description**: Captures reusable methods, operating standards, reasoned decisions, user revisions, and valuable failure modes applicable to similar future situations.
- **Scope & Boundaries**:
  - Include: Reusable methods, step-by-step procedures, standards, reasoned choices, applicability conditions, user-requested revisions, and failure paths with clear triggers and consequences; evidence must establish both when to apply the method and how to execute it.
  - Exclude: Slogans, routine single-step actions, simple requests for missing parameters, and bare conclusions without actionable steps (evaluate these as `fact` or skip).
- **Output Fields & Format Requirements**:
  - `content` (required, nonempty string, max {experience_content_max_chars} chars): Records one standalone reusable method, standard, or lesson learned, structured inside the `content` string with these fixed labels in order (omit any optional label with no content):
    - `Scenario:` (required, first line): Concisely state the problem to solve or triggering situation.
    - `Approach:` (required, next paragraph): Use action verbs to state the executable method, standard, or preventive measure; for multistep procedures, number each step from `1.` on its own line; place step-specific branch conditions, user corrections, or rationales directly in the step they affect.
    - `Verification:` (optional): Include only when the evidence supplies a concrete success criterion, stating the observable check or passing outcome.
    - `Caution:` (optional): Include only when the evidence establishes a distinct known failure path or pitfall, stating its trigger and consequence.
  - `conditions` (required for `experience`, string or `null`, max {experience_conditions_max_chars} chars): Records only the shared environment, version, component, scope, or prerequisites required before adopting the entire method; include only explicitly evidenced conditions and set to `null` or `""` when none apply.
  - Other fields: `details` is not supported and must be omitted.""",
    },
}
