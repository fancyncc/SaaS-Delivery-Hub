# 企业知识库查询理解与检索路由

当前实现以规则优先、LLM 按需兜底的统一 Query Understanding 驱动任务级 Query Plan，沿用原有权限、版本发布栅栏、Chunk UUID、RRF、重排模型和完整原文证据组装。理解结果 `schema_version=2`，检索计划 `schema_version=5`，检索 `pipeline_schema=16`。规则完整覆盖且通过校验就直接生成计划，明确的指代歧义直接澄清；未覆盖或未通过校验的需求才调用一次 LLM，模型失败时保留已确认的安全部分。

## 修改前后的调用链

修改前：`chat_planning.plan_query` 按规则决定是否单独调用指代模型 → `query_plan.understand_query` 以规则生成计划、仅复杂问题可选调用 LLM 扩展 → `task_planner.attach_tasks` 再次按词匹配意图和字段。

当前：用户问题及有来源的 Conversation State → 内容治理和 NFC/空白规范化 → PreliminaryResult → 严格规则与来源校验 → 完整命中直接执行 / 明确歧义直接澄清 / 未覆盖时调用一次 `intelligence.structured(..., SemanticUnderstanding)` → Schema/来源/约束/关系校验 → QueryUnderstanding → `task_planner.plan_understanding` → 原有两路执行和最终 Gate。`chat_planning.QueryPlan` 只是兼容外层 action；同一 RetrievalPlan 通过请求上下文复用，MCP/内部检索不重复调用语义模型。问候语不进入企业查询理解流程。

`build_plan` 与 `attach_tasks` 继续提供规则模板内部转换及旧评测基线；只有子句完整覆盖并经过 UnderstandingValidator 校验，才采纳为主计划，不能把未经校验的旧规则任务直接执行。`PlanProposal` 保留兼容用途，正常模型输出仍统一使用 SemanticUnderstanding。旧的可选 LLM 增量扩展和独立指代模型主链已停用，没有删除其他有效检索能力。

## 三种检索职责

| 路径 | 解决的问题 | 执行方式 | 是否参加 RRF / 文档 Rerank |
| --- | --- | --- | --- |
| 关键词 | 原始术语、编号、字段名等字面匹配 | 最新正文使用 OpenSearch BM25 | 是 |
| 向量 | 同义表达、语义相关片段 | Embedding + Milvus，受 SQL 发布版本约束 | 是 |
| SQL/API | 当前项目状态、负责人、任务数量、截止日期等已有权威业务字段 | 原有服务端授权 ORM/只读工具 | 否 |

混合检索仅有 BM25 与 Dense 两个通道。RRF 保留 `Σ 1/(60 + rank)`，两路等权，不相加原始分数。删除了 SQL 正文包含查询作为第三路候选、精确通道的额外权重，以及 `exact_route` 的固定满分与免重排行为。

文档中的 JSON 字段不自动成为实时业务数据库。只有已有权威业务适配器支持的字段才走实时查询；字段定义、计算规则和原因说明仍检索文档。实时字段与解释混合提问时，业务事实和文档证据分别获取，SQL 结果在最终回答检查中贡献字段证据，始终不进入文档融合或重排。

SQL 仍负责权限、文档和版本元数据、编号所属文档的确定、命中后的原文读取、显式结构依赖和有界列表遍历。这些读操作不产生额外的相关性分数。

## 任务路由与权威能力

只有两个执行路径：`STRUCTURED_READ` 与 `DOCUMENT_HYBRID`。同一个问题可以拆成多个任务，每个任务有自己的实体、属性、操作、时间范围、证据要求及路由。例如“当前项目负责人是谁，逾期任务有多少，按制度怎么处理”拆成负责人读取、任务计数和制度检索三个任务。兼容的字段投影可以合并读取，比较对象仍分别执行。

`READY`、`NEEDS_CLARIFICATION`、`CAPABILITY_UNAVAILABLE` 是任务状态。后两者没有执行路径，不能伪装成另一个检索通道。`route` 等旧计划字段保留兼容用途，执行以 `tasks` 为准。原始问题、消解问题和有限扩展分别保留；所有任务和补检使用服务端同一授权范围。

`backend/structured_capabilities.py` 的不可变能力表只注册已有授权读取器。支持项目登记状态/负责人、项目数量及有界列表、授权任务统计及详情、已登记阻塞原因、当前身份、已有项目资料字段。它明确区分目标上线日期与实际上线日期、资料中的员工人数与已导入成员数。后两类实际事实没有适配器时返回能力缺失；不能换字段、从旧文档补值或让模型生成 SQL。当前结构化能力只支持当前数据，业务历史/事件时间范围没有注册能力时同样不可执行。

已注册字段为 NULL 时，回答“未记录/未设置”；读取器故障记录 unavailable，不能以文档内容补成当前值。多对象不能唯一绑定时澄清。字段定义、计算规则和一般原因查询走文档；任务明确登记的阻塞原因可由已注册结构化字段提供。编号仅用于绑定目标、过滤与原文定位，命中仍经过原有融合重排，不获得满分或免重排。

## 执行流程

```mermaid
flowchart TD
    A[问题与对话状态] --> P[规范化、规则解析与来源校验]
    P -->|完整覆盖| C[QueryUnderstanding → Query Planner]
    P -->|明确指代歧义| Q[澄清，不调用模型]
    P -->|未覆盖或校验失败| B[最多一次 LLM 补充理解]
    B --> V{代码校验}
    V -->|通过| C
    V -->|关键歧义| Q
    V -->|异常或无效| R[保留先前确认的规则结果]
    R -->|有安全文档目标| C
    R -->|无法可靠恢复| U[理解暂不可用，不执行检索]
    C --> D[任务拆分与静态权威能力匹配]
    D --> E{服务端授权与版本过滤后的任务路由}
    E -->|权威业务字段| F[独立 SQL / API 查询]
    E -->|文档与编号| G[BM25 + Dense]
    G --> H[RRF 去重与文档重排]
    H --> MM[每任务 MMR 与默认 Top-5，完整枚举例外]
    MM --> I[父上下文与显式依赖扩展]
    I --> J[证据覆盖与有限补检]
    J --> K[依赖完整组装、Span 保护与抽取式压缩]
    K --> L[重新核对权限与版本]
    F --> M[对最终模型输入执行 Answer Gate]
    L --> M
    M --> N[回答 / 部分回答 / 澄清 / 理解暂不可用 / 证据不足 / 来源冲突]
```

`query_plan.RetrievalPlan` 是检索计划，`chat_planning.QueryPlan` 是兼容聊天 action 的封装，持有同一个 RetrievalPlan，不再独立调用指代模型。

检索计划保留：

- `original_query`：原始问题，经现有内容治理处理。
- `resolved_query`：对话指代消解后的问题。
- `subqueries`：带 `purpose` 的原始、消解、扩展、比较分支。扩展不能改写服务端权限与版本条件。
- `intents`：可同时包含 fact、identifier、comparison、condition、enumeration、reason、priority。
- `query_kinds`：字段值、字段定义、计算规则、原因、一般解释。
- `entities`、`attributes`、`scope_terms`：对象编号或显式名称、目标字段、文件等范围条件。
- `temporal`：最新版、明确版本、历史/指定时间意图。文件名和版本条件作用于授权集合。
- `conditions`：适用、排除、例外、附加条件及 AND / OR / MIXED，保留原始逻辑表达式。规则解析不推断混合逻辑的括号和优先级。
- `evidence_requirements`、`budget`：实体与字段证据要求、召回、重排、上下文及补检上限。
- `tasks`、`requirements`：任务级契约与逐实体、逐属性的类型化证据要求，是执行及最终 Gate 的依据。
- `execution_limits`：覆盖本次请求、工具调用和补检的总预算。

结构化计划不含 ACL 或可执行 SQL；用户权限、租户、数据源能力与预算由服务端决定。规则完整匹配的企业查询不调用理解模型；复杂程度本身不是触发条件，规则未覆盖或关系未确定时才调用。模型不能决定用户访问权限。

## 比较、枚举和原因

比较对象分别生成召回分支；每个对象获得独立的候选额度和重排任务，最终证据按分支交替选择。覆盖检查按“对象 × 属性”建立矩阵，单侧高分不能代替另一侧的证据。

枚举先从命中点定位明确列表、表格、JSON 或显式章节范围，再在同一授权发布构建内按游标遍历，每页 32 项并多读一项判断后续页，受全请求扫描页预算约束。记录 `scope_resolved`、`items_found`、`expected_items`、`pages_scanned`、`has_more`、`scan_complete`、`answer_complete` 和停止原因。扫描完整只证明明确范围读取完毕，最终被选证据必须保留全部成员才能声明该范围完整；普通标题或固定 Top-K 不证明完整。

结构化计数先统计完整授权集合，再返回有界详情。计数与“完整明细”是不同证据要求：可以回答精确数量，同时明确明细被截断。不能把只返回 20 条详情误认为总数只有 20。

原因问题单独要求因果原文。相关性高、数值存在或同一话题不能替代原因证据。没有原因原文时只说明缺口；同时查询事实与原因时可以仅回答有证据的事实。

覆盖检查默认执行保守的代码校验；可选批量语义判断必须返回真实 Evidence ID 和连续原文引用，代码复核引用、实体和版本后才采用。最终 Gate 复用仍有效的支持关系，不重复调用模型。覆盖率不是答案正确率。

比较除独立检索外还核对单位与统计口径。单位不同、缺失或口径未核验时，可以并列原始值，禁止推断数值高低或自动换算。规则检索保留适用、限制及例外义务；当前没有通用资格判定引擎，不能仅凭几个条款命中就给出“允许/不允许”的确定性业务结论。

## 类型化证据和公共规则

`EvidenceRecord` 区分 structured/document，保存原文或实际值、来源/记录版本、构建、观测时间、引用位置及任务关系；结构化证据禁止携带融合或重排分数。`EvidenceLink` 分开记录实体关系 `DIRECT/SHARED`、适用状态 `VERIFIED/UNVERIFIED/REJECTED` 及主证据/必要依赖角色。

明确对象编号、JSON 根记录或 ID 锚点可建立实体关联，正文偶然提到某编号不构成身份。公共规则不必重复目标编号，但只有目标类型已由直接证据证明、规则明确声明适用于该类型且没有未解析的条件/例外时，才对该实体建立 verified shared 关系。目标身份证据与适用范围声明作为必要引用依赖一起保留；删掉这些证据后不能继续声称适用。公共默认值不能替代对象实际登记值。

七类覆盖状态为 `COVERED/PARTIAL/MISSING/CONFLICT/OUTDATED/UNKNOWN/NOT_APPLICABLE`。缺少版本元数据时为 UNKNOWN；NOT_APPLICABLE 必须有明确不适用的原文支持，不能用缺失证据推定。只有主题关联不能满足原因义务，只有“计算”字样不能满足公式义务。

## 有限补检与 Answer Gate

初次召回缺少目标实体、字段或原因时，根据缺口生成最多两条补充查询；简单问题最多一轮，复杂问题最多两轮。一轮无进展后，只有明确且未尝试的替代查询才能继续；重复任务、预算耗尽或没有可行策略时停止。所有补检继承原始授权文档集合、编号约束和版本选择。

结构依赖补充与语义补检分别记录。原有必要依赖仍以原子证据包计入预算，主规则不能留下而丢失已识别例外；可选父上下文不挤掉完整核心证据。

最终 Gate 对预算选择后的证据运行，聊天还会在上下文裁剪后再次运行：

统一 `AnswerDecision` 使用 ANSWER、PARTIAL_ANSWER、CLARIFICATION_REQUIRED、INSUFFICIENT_EVIDENCE、CONFLICT 五态，并返回允许主张、未解决需求、禁止结论和回答约束。下表小写值保留为既有聊天适配器契约，`unavailable` 属于外层系统错误。完整模块边界见 [检索后处理框架](rag-postprocessing.md)。

| 决策 | 行为 |
| --- | --- |
| answer | 使用已选证据生成带引用的回答 |
| partial | 保留能回答的部分，明确缺失实体/字段；不推断缺失原因或声称完整枚举 |
| clarify | 用户问题中的关键指代、对象或关系确有歧义时澄清 |
| unavailable | 系统解析失败且无法安全恢复时返回理解暂不可用；不检索、不生成业务答案 |
| insufficient | 没有可用目标证据，或纯原因问题缺少因果证据时停止业务结论生成 |
| conflict | 来源存在已识别的冲突时停止确定性结论 |

部分回答的缺口由服务端加到回答前，模型输入也包含 Gate 约束。纯实时字段查询沿用独立业务工具。一般知识对话仍可使用原有普通问答能力。

保留原有同文档/版本/明确路径冲突检查，另对同一目标实体、同一字面字段及定位范围的显式数值分歧记录字段冲突。不同实体、条件值与默认规则值不按实际字段互相矛盾。已识别冲突在裁剪前记录，不能因删掉一个来源而消失；独立且有效的其他字段仍可部分回答。此检查不代表任意自然语言矛盾识别。

## 时间和版本

默认查询继续以 PostgreSQL 最新版本为准，BM25 与向量分别检查各文档自身的就绪版本；向量未就绪时仍可使用最新正文。

显式单一文档版本号查询读取该授权文档的不可变 `IndexBuild` / `BuildChunk` / `ParseSnapshot`，在限定快照语料中计算 BM25 并执行原有重排。旧版在线向量可能已清理，因此历史查询采用 BM25，不查询最新版在线投影。单次历史语料最多 10000 个 Chunk，超过上限不静默截取后声称完整。`API V2` 等产品/协议版本作为产品约束核验，不能误当作文档上传版本 V2。UUID 不作为日期解析。

历史快照仍检查当前来源授权、启用状态、内容策略、解析/模型身份及构建归属，并在生成前再次核验。指定版本的模型输入会排除其他版本，包括聊天同时取得的最新本地材料。历史版本元数据随引用传递；默认最新版本检查保持原行为。

当前没有权威业务生效日期表。因此“截至某日”“某时间段”“以前”会要求指定版本，不能用上传时间猜测政策生效期。多版本条款暂不合并回答。

## 预算、LLM 与 Trace

真实模式先运行规则，必要时最多一次语义调用；该调用超时默认 10 秒，可配置 0.1～30 秒。完整规则命中不等待 Provider。旧 `RETRIEVAL_PLAN_LLM_ENABLED` 仅为兼容字段，当前按规则覆盖情况决定是否调用模型。离线模式只使用已校验的规则结果：

```dotenv
RETRIEVAL_PLAN_TIMEOUT_SECONDS=10
RETRIEVAL_MAX_TOTAL_TASKS=8
RETRIEVAL_MAX_PARALLEL_TASKS=4
RETRIEVAL_MAX_CALLS=24
RETRIEVAL_MAX_READS=128
RETRIEVAL_MAX_SCAN_PAGES=32
RETRIEVAL_MAX_TOTAL_RERANK=192
RETRIEVAL_DEADLINE_SECONDS=45
```

语义调用复用原 Provider、内容脱敏、Token 预检和结构化输出。`structured_attempt_limit(1)` 只约束本次理解调用，禁止因 Schema/网络错误隐式调用第二次模型；其他业务调用仍保留原有最多三次尝试。超时、服务失败或无效输出记录具体降级原因并进入规则兜底。检索预算从取得计划后开始，理解超时单独记录，不冒称为整次回答延迟上限。

普通/复杂/枚举比较查询分别使用 30/40/60 的每路召回上限，32/48/96 的每轮重排上限，8/16/64 的证据单元上限；结构补充普通 12、枚举 64。上下文以调用方预算为硬上限，复杂度计划上限为 1200/2400/3600 token。现有 Chat 调用通常仍限制在 1200/1800 token。

`ExecutionBudget` 在 I/O 前原子预留，整个请求共享任务数、召回次数、SQL 读取次数、扫描页、重排候选和最终上下文额度；补检与工具调用不重置计数。相同任务复用请求内结果，截止时间耗尽停止。最终上下文使用生成模型 tokenizer 或现有保守估算，必要依赖作为完整包选择，选后重新执行 Gate。现有完整模型请求的上下文预检继续生效。读取默认上限 128 包含授权检查开销；同一 SQLAlchemy Session 的数据库调用串行，不能把并发任务上限理解为共享 Session 并发执行 SQL。

`diagnostics.retrieval_trace` 与 execution events 记录计划、能力匹配、实际任务路由、复用/失败/预算停止、授权和版本就绪、各召回分支、两路 RRF、分对象重排、共享适用依据、结构扩展、枚举扫描、缺口补检、最终上下文及 Gate。聊天消息 steps 保留查询计划与最终 Gate。Trace 不记录模型内部推理；候选文本与评测快照仍受返回时授权及精确构建版本复核。

## 评测与当前边界

固定样例在 `backend/evaluations/query_plan/cases.json`，验收回归在 `backend/tests/test_query_plan.py`。覆盖编号、多意图、原因、比较属性缺失、枚举完整性、条件否定和例外、时间版本、指代、越权编号、模型解析约束、补检停止、上下文裁剪及历史撤权。

```powershell
.venv\Scripts\python.exe -m scripts.evaluate_query_plan --output backend/evaluations/query_plan/report.json
.venv\Scripts\python.exe -m pytest backend/tests/test_query_plan.py -q
.venv\Scripts\python.exe -m scripts.evaluate_task_routing --output backend/evaluations/task_routing/report.json
.venv\Scripts\python.exe -m pytest backend/tests/test_task_routing.py backend/tests/test_routing_evidence.py -q
```

离线报告对比冻结的旧意图规则与新计划，测量意图 precision/recall、显式实体召回、路由、时间选择及解析耗时，并附证据覆盖样例。真实 Dense/BM25 召回、真实重排精确率、生成答案正确率、业务枚举完整率和生产端到端延迟标记为未测，需接入实际模型和服务，用独立人工标注验证。不能把样例解析通过率或相关性分数当作这些质量指标。

任务路由的 21 条固定回归样例独立保存在 `backend/evaluations/task_routing/cases.json`。报告对比旧 `runtime_query.direct` 的整题单路由和新任务计划，检查路径、任务数量、实体/属性/操作/时间及能力缺失状态；旧分类器没有任务契约，任务级指标保留 null，不伪造零分。当前样例任务匹配 21/21，属于开发回归而非独立保留的业务评测集，不能外推真实回答质量。报告明确列出真实召回、重排、答案正确率与生产延迟未测。

## 兼容与元数据回填

新索引在解析结构与 Chunk 位置中派生实体/适用声明元数据；解析检查点增加 metadata 指纹，Chunk UUID、内容/Embedding hash、版本栅栏和向量模型身份保持原有设计。历史快照在内存副本中派生元数据，不改写不可变快照。旧索引可继续保守检索：缺少实体元数据时通过 BM25 查找候选并核验原始锚点，不恢复 SQL 正文子串召回。

可用脚本预览当前租户发布数据的元数据回填，确认后显式加 `--apply`。脚本写入前锁定并复核当前发布构建和治理状态，只更新派生结构及位置字段，不重算向量或修改 Chunk ID、hash、向量 revision 和发布版本：

```powershell
.venv\Scripts\python.exe -m scripts.backfill_entity_metadata --tenant <tenant-id>
.venv\Scripts\python.exe -m scripts.backfill_entity_metadata --tenant <tenant-id> --apply
```

默认最多处理 100 份来源，可通过 `--limit` 指定 1～1000。本次未对实际业务数据库执行回填，未新增数据库迁移、全量重建或部署。当前 `pipeline_schema=15`，旧校准发布文件不能直接视为新链路的校准结果。未引入 HyDE 或自主检索 Agent。

## 统一 Schema 与来源校验

契约以 `backend/query_understanding_models.py` 为准；所有模型禁止额外字段。理解结果 v2、检索计划 v5 和 pipeline 15 随 Trace 传递，旧存储 JSON 的新增字段具有默认值。

| 对象 | 主要职责 |
| --- | --- |
| PreliminaryResult | 保存原始/规范化 Query、protected_terms、带字符位置的 exact_mentions，以及意图、对象、属性、约束和风险候选 |
| SourceReference | source_id、连续原文 quote、可选 start/end、role；角色区分 entity/attribute/relationship/constraint/completeness |
| EntityReference / Constraint | 有来源的目标、背景、排除对象及原文约束；约束显式绑定目标或声明为全局 |
| QueryTarget | 单一属性、目标实体、意图、约束 ID、完整性要求、独立 query、当前 source_text、grounding_refs、数据性质及操作 |
| UnresolvedItem | 未确认的实体、属性、关系、约束或未解析子句，保留原文、来源及相关目标/约束 ID |
| SemanticUnderstanding | LLM 唯一输出 Schema，包含目标、关系、歧义和 unresolved_items；无权限、SQL、预算及运行状态 |
| QueryUnderstanding | 服务端增加状态、parse_completeness、failure_message 和 Trace |

坐标使用**经过内容治理、NFC 和空白规范化后的来源字符串**的 Python 字符下标，区间为 `[start, end)`。不使用原始文件字节、UTF-16 或未经规范化的界面坐标。没有坐标时，quote 必须在该来源中唯一；来源不存在、范围与原文不符、重复引用无法定位时拒绝。来源仅取当前问题及有出处的用户历史，助手答案不进入该来源集合。

同一目标的实体、属性、关系和完整性可以分别引用。`source_text` 仍保留当前提问子句，历史属性不必在当前问题重新出现。例如：

- “比较 PLAN-007 和 PLAN-008 当前的额度上限，以及全部适用条件”：明确共同主语，生成两个对象各自的上限和条件目标；只有条件要求完整。
- “PLAN-007 的上限，以及 PLAN-008 的全部例外”：独立子句分别绑定，禁止生成另一对象的属性；无逗号的“以及”也分开处理。
- 上轮“PLAN-007 的额度上限”，本轮“那 PLAN-008 呢”：当前实体 + 历史属性 + 当前承接关系可以构成目标。当前明确改问例外时，不能继承历史上限。
- “前者/后者”按原始用户消息中的编号顺序解析，不按排序后的实体候选顺序。

跨子句共有对象只接受已识别的明确共同主语结构及覆盖关系引用；引用整句不能自动证明任意实体与属性可以交叉组合。这是有限文本锚定校验，不是通用语义蕴含证明。

`VALID/REPAIRABLE/AMBIGUOUS/INVALID` 表示代码校验结果。只修复确定性格式问题（如 resolved_query 首尾空白），不修复语义绑定。精确编号、数值、单位、日期和版本必须保留；约束可以引用等价的连续原文片段，不要求复制整条规则候选句，但绑定中不得丢失运算符、否定和限制。规则的语义候选仅作提示，不直接强制模型照抄。取消的历史条件不能自动恢复，实时业务字段不能由文档值代替。

## 规则主链与 LLM 兜底

完整 Prompt 位于 `backend/query_understanding.py:SEMANTIC_PROMPT`。真实模式先执行严格模板和代码校验；完整覆盖、无未解析需求时直接返回 ready，Trace 为 rules_primary。明确的指代歧义直接澄清。规则仅部分覆盖、无匹配或校验失败时，才让模型完成剩余理解；它接收原问题和确认的规则候选，仍必须返回完整问题的统一结构。模型不得删除已确认目标、改变其完整性要求或把文档目标改成实时记录。输入含规范化问题、有来源的历史和已确认状态、精确文本、词典与静态业务字段含义；正常模式另外提供 PreliminaryResult 候选。模型不能决定权限、执行路由能力或预算。

`structured_attempt_limit(1)` 仅限制该理解调用，其他 Provider 业务调用保留原有重试策略。超时或无效输出后不再调用第二个模型补救。Responses API 沿用 strict json_schema，Chat Completions 沿用 JSON object + 显式 Schema，结果均经 Pydantic 和来源校验。

`backend/query_rule_fallback.py` 注册带版本的有界模板：`record_projection@3`、`document_field@2`、`document_topic@2`、`document_reason@2`、`shared_comparison@2`、`context_field@2`。模板用显式实体、属性、标题或主题槽覆盖子句，并记录匹配与剩余原文；一个关键词命中不能宣称整题已恢复。`build_plan` 只作为兜底内部转换和冻结基线使用，不能在正常模型成功后重做语义决定。

普通“有哪些/列出”不自动增加全部枚举义务，只有对应目标的“全部/所有/完整”等明确要求才设置 require_exhaustive。原因模板保留因果证据要求，不能降成普通字段查询。实时业务请求存在不可恢复残余时停止，不能把缺失过滤悄悄改成文档查询或无过滤统计。

| 最终状态 | 下游行为 |
| --- | --- |
| ready | 规则完整匹配或模型解析通过，parse_completeness=full；通过 Trace 区分 rules_primary / llm_fallback |
| fallback_ready | 模板完整覆盖需求并通过校验，parse_completeness=full |
| degraded | 保留确认的文档目标和未解析子句，parse_completeness=partial；限制召回/重排/上下文，关闭语义补检，Gate 不得判断为完整回答 |
| clarification_required | 用户对象、指代或关系确有关键歧义；parse_completeness=none，先澄清 |
| failed | 系统解析与模板不能可靠恢复；parse_completeness=none，返回稳定 failure_message，不虚构对象歧义，不调用检索或生成工具 |

降级保留已确认目标，不因第二个子问题失败把明确对象换成全库通配符。执行仍受全请求任务预算限制。未确认部分进入 Planner、Answer Gate、会话 pending 和 Trace，最终部分回答必须说明缺口。实时读取不接受部分理解后继续执行。

Chat 流式和非流式统一使用 `understanding_unavailable` 表示系统解析失败。直接 MCP 搜索遇到失败通过工具错误返回，避免把失败包装成空证据。真实用户歧义继续走澄清；没有相关证据是检索结果，三者分别处理。

## 会话状态与 Trace

会话复用消息 JSON，不新增数据库表。confirmed 只接收 ready/fallback_ready 且验证 VALID 的结果；degraded、failed 和歧义进入 pending，并保留最后一次确认结果。后续使用前核对原用户消息，历史 `current` 引用在新请求中映射为其原消息 ID。确认结果引用的较早消息会有界补入来源集合，助手输出不会晋升为业务事实。现有用户约束撤销机制继续生效。

Trace 记录 strategy（生产为 rules_first）、rules_attempted、rule_status、rule_errors、llm_trigger_reason，以及 schema/prompt/rule 版本、model_id、parse_mode、候选/最终意图、目标、精确文本、风险、校验错误和修复、状态、调用次数、恢复原因、template_ids、matched_spans、residual_spans、耗时及实际可测 usage。没有 Provider usage 时为 null，不按字符数估算 Token。失败和部分解析可追溯到具体原文，不记录模型隐藏推理。Trace 与引用继续受授权、保留和版本复核约束。

## 评测与验收

固定样例位于 `backend/evaluations/query_understanding/cases.json`，当前 19 条，包含共享对象、属性局部完整性、历史属性承接、前者/后者及无法完整匹配的子问题。它们是开发回归标注，尚未经独立人工复核。

| 实验臂 | 输入差异 |
| --- | --- |
| A_rules | 离线规则主链，不调用模型 |
| B_llm_only | 相同 Schema、原问题、用户历史、精确文本和词典，不提供语义规则候选 |
| C_with_hints | 在 B 的基础上提供候选意图/实体/属性/约束和风险线索 |
| D_rules_first | 当前生产顺序：规则完整命中或明确歧义时零调用，其余最多调用一次模型 |

B/C 显式使用 model_first，仅保留为历史对照实验，普通 Chat/MCP 入口不能切换此内部参数。D 使用生产 rules_first；rules_primary_count 包含完整匹配与规则澄清，llm_fallback_attempts 统计真正进入模型兜底的请求，llm_fallback_count 只统计模型兜底结果被采用。B/C 使用同一代码校验、模型配置和一次调用限制；恢复和不恢复分别测量。离线运行测 A/D，B/C 为 null，不用替身模拟真实模型质量。

```powershell
$env:SAAS_TEST_DATABASE="$PWD/.data/understanding-tests.db"
.venv\Scripts\python.exe -m pytest backend/tests/test_understanding_alignment.py backend/tests/test_query_understanding.py backend/tests/test_query_plan.py -q
.venv\Scripts\python.exe -m ruff check .
.venv\Scripts\python.exe -m mypy backend
.venv\Scripts\python.exe -m scripts.evaluate_query_understanding --output backend/evaluations/query_understanding/report.offline.json
# 超时/无效输出注入只测恢复控制流：
.venv\Scripts\python.exe -m scripts.evaluate_query_understanding --fault timeout --output .data/understanding-timeout.json
.venv\Scripts\python.exe -m scripts.evaluate_query_understanding --fault timeout --no-fallback --output .data/understanding-no-fallback.json
.venv\Scripts\python.exe -m scripts.evaluate_query_understanding --fault invalid_output --output .data/understanding-invalid.json
# 真实 Provider，A/B/C；每个 B/C 样例各调用一次，会产生模型费用：
.venv\Scripts\python.exe -m scripts.evaluate_query_understanding --real-model --arm all --output .data/understanding-real.json
```

错误放行率 = 错误继续执行数 / 实际继续执行数，继续执行包含 ready、fallback_ready 和 degraded；没有继续执行时为 null。降级结果只在明确标注的允许部分目标范围内，且保留未解析需求时视为合规部分放行，不算完整理解。failed 不算正确澄清。模型成功与模板恢复分别统计，冻结旧规则不计作模型成功。报告还包含完整需求匹配、绑定、字面约束保留、澄清 precision/recall、恢复覆盖、P50/P95 与实际 usage；P95 使用 nearest-rank。

本次实测报告：

| 报告 | 结果和解释 |
| --- | --- |
| `report.offline.json` | 19 条；完整需求匹配 14/19，继续执行 17，案例内错误放行 0/17；模型调用为 0；B/C 未测 |
| `report.faults.json` | 历史 model_first 阶段的超时/无效输出及禁用恢复对照；注入情况下验证恢复和失败分流，不测模型质量、费用或生产耗时 |
| `report.real-smoke.json` | 实际配置的 qwen-plus，单条样例分别调用 B/C；两次均在约 10 秒超时，随后由 document_field@2 恢复；没有真实语义成功输出或 Token usage |

零观测错误不能外推为真实业务零错误。已补充下述真实模型开发样例测量；独立人工标注准确率、检索证据覆盖、生成答案正确率与生产端到端延迟仍未完成测量。首题包括冷启动导入时间；注入耗时不代表 Provider 延迟。冻结 build_plan 基线没有旧聊天指代模型，不能视为完整旧系统对照。

本次验证采用隔离 SQLite 及必要的模型/索引替身：

| 回归范围 | 实测结果 |
| --- | --- |
| 检索、版本、权限及上下文 | 107 passed |
| 查询理解、Chat、流式、平台入口和 Provider 兼容 | 73 passed |
| 最终查询理解、计划、实时字段、流式、路由和会话状态组 | 103 passed |
| 新增来源、共享实体、历史属性、失败分流和评测分母边界组 | 21 passed；另补充的多目标部分计划保留用例 1 passed |
| Ruff / Mypy / git diff --check | 通过；Mypy 检查 182 个源文件 |

分组之间有重叠，不汇总成全仓通过数。未执行全仓全量测试或生产服务端到端质量评测。

本次没有新增数据库迁移、执行实际业务回填、重算向量、重建线上索引或部署。BM25 + Dense、RRF、Rerank、上下文压缩、Chunk UUID、权限和发布版本栅栏继续复用。未引入 HyDE 或自主检索 Agent。


## 2026-12-08 模型优先版本的历史验证

完整逐题证据在 [report.real-validation.json](../backend/evaluations/query_understanding/report.real-validation.json)，可读摘要在 [real-validation.md](../backend/evaluations/query_understanding/real-validation.md)。源代码基线为 `7a8e3dd`，使用原有 19 条冻结开发样例；模型为当前配置的 qwen-plus，Chat Completions，temperature=0.2，max_tokens=4096。每题每臂一次语义调用，不重试、不注入模型返回或网络替身。默认 10 秒与进程内 30 秒诊断各测 B/C，主评测共 76 次，另有 3 次探索调用。配置文件没有修改。

| 指标 | 默认 10 秒：B / C | 诊断 30 秒：B | 诊断 30 秒：C |
| --- | --- | --- | --- |
| Schema 通过 | 均 0/19 | 9/19（47.37%） | 13/19（68.42%） |
| 无兜底 ready | 均 0/19 | 2/19（10.53%） | 1/19（5.26%） |
| 触发兜底 | 均 19/19 | 15/19 | 14/19 |
| 含兜底的完整需求匹配 | 均 14/19（73.68%） | 11/19（57.89%） | 11/19（57.89%） |
| 含兜底的实体属性绑定 exact | 均 15/19（78.95%） | 14/19（73.68%） | 13/19（68.42%） |
| 严格标注下错误继续执行 / 实际继续执行 | 均 0/17 | 1/15 | 0/13 |
| 澄清 precision | 均 1/1 | 1/2 | 1/5 |
| 理解 P50 / P95 | B：10.04 / 10.06 秒；C：10.03 / 10.06 秒 | 15.35 / 30.02 秒 | 14.58 / 29.15 秒 |

“无兜底 ready”仅表示代码校验后可执行，不等于正确。B 的两条 ready 中，一条完整匹配；另一条 ordinary-list 的实体、属性和完整性目标正确，但缺少标注中的 fact/enumeration 标签，按现有严格定义计入错误放行，不能直接称为串绑或安全事故。C 唯一 ready 完整匹配。系统整体指标包含规则恢复，不能用作 LLM 单独准确率。默认 10 秒没有模型有效输出，因此其模型内容准确率为未测，而非 0%。

诊断中 B 有 9 条、C 有 6 条输出包裹 Markdown 代码围栏，均被现有 JSON 适配器拒绝；在保存响应上离线去除围栏后可以通过 Schema，未将这种离线处理冒充生产成功。来源坐标也有真实错误，例如“PLAN-007 的上限是多少？”的“上限”应为 `[10,12)`，模型返回 `[9,11)`，被校验拒绝。模型还把部分原因问题的未知实体类型当成需要澄清的歧义。

30 秒 B 得到 18/19 份完整 Provider usage 回执，合计输入 83,861、输出 10,813 Token；C 得到 19/19 份，输入 92,520、输出 12,405 Token。默认 10 秒及 B 的一个超时没有回执，不能据此推断成本为零。回执含格式不合格响应，不是仅成功解析的 Token 消耗。

两臂在独立进程中并行，超时配置组短暂重叠；延迟反映这次测试负载下的查询理解调用，不是生产端到端回答延迟。每组仅 19 条且单次运行，nearest-rank P95 等于组内最大观测值。样例是开发回归集，无独立人工保留集；部分意图标签层级及未提供项目绑定的样例仍需人工复核，本次保留原标签，没有根据模型结果修改答案。

当前结论：默认 10 秒预算下 LLM 路径不可用；延长时间能取得响应，但不能解决输出契约、来源坐标和澄清判断问题，也未提高本次完整需求匹配率。后续优先修复确定性格式兼容、由服务器基于原文引用定位坐标、澄清与实体类型未知的区别，再复测延迟与查询质量。此次只验证和保存证据，没有修改生产解析逻辑或超时配置。


## 2026-12-08 恢复规则优先

当前默认策略为 rules_first，规则集版本 understanding-rules-3，pipeline_schema=14。本次保留统一 QueryTarget、来源校验、部分理解、静态能力表、权限和版本栅栏；没有恢复 SQL 正文召回或多处重复 LLM 解析。明确任务编号的状态、负责人和截止日期由规则生成单独字段投影，不能退化为整个任务列表。平台或绑定项目的作用域词只消除对应引用，后续“那个”等未确定对象仍须澄清。

真实模型复核命令：

```powershell
.venv\Scripts\python.exe -m scripts.evaluate_query_understanding --real-model --arm rules_first --output backend/evaluations/query_understanding/report.rules-first.json
```

该报告与前面的 model_first 实验分开保存。原有 19 条样例中，14 条由规则直接处理（13 条完整目标、1 条澄清），5 条调用模型兜底；模型调用量较旧默认模式的 19 次减少 73.68%。完整需求匹配仍为 14/19，案例内错误放行 0/17。剩余复杂问题仍受 Provider 延迟与输出能力影响；不能把规则覆盖提升解释为模型质量提升。本轮理解阶段 P50 约 11 毫秒、均值约 2.75 秒、P95 约 10.14 秒；5 次模型调用仍全部超时，因此复杂问题的尾延迟没有消失。该结果仅反映 19 条开发样例与本次服务状态，不是生产端到端延迟或答案质量。

本次规则优先改造回归：查询理解、计划、聊天与流式组 101 passed；任务路由、版本、权限、Provider 和会话组 53 passed；最终规则主链边界组 16 passed。分组有重叠，不相加作为全仓测试数。Ruff、Mypy（182 个源文件）和 git diff --check 通过。


## Query Planner 目标架构的代码实现

当前规划主链为：已校验 QueryUnderstanding → Planning Context Builder → 独立证据需求构建 → 代码规则任务布局 → 策略与预算编译 → 可选复杂规划建议 → 同一 Plan Validator → Router/Executor → CoverageGap → PlanPatch → 最终证据选择与 Answer Gate。

| 文件 | 职责 |
| --- | --- |
| `planning_models.py` | PlanningContext、预算快照、规划建议、CoverageGap、PlanPatch、校验结果 |
| `planning_context.py` | 本题相关能力快照、服务端策略、剩余预算及不代表授权的请求引用 |
| `task_planner.py:build_evidence_requirements` | 在布局任务前固定目标及派生证据义务 |
| `query_planner.py` | 规则计划、受限策略编译、公平候选额度、可选 LLM 建议及回退 |
| `plan_validation.py` | 需求保持、能力、实体/时间绑定、路径、DAG、预算、查询字面量校验 |
| `retrieval_scheduler.py` | 拓扑顺序、前置失败/空结果阻塞、类型化 evidence_ids 绑定 |
| `retrieval_replanning.py` | 按证据缺口追加任务，校验计划 ID/修订号，复用原预算 |

RetrievalPlan v5 增加 plan_id、revision、status、planning_context、validation 和 planning_trace。原字段及旧 JSON 仍可读取。任务增加 strategy、allocation、input_bindings；证据需求增加 constraint_ids、derived_from。原始需求、逐对象绑定、权限、版本、RRF、重排和原文证据组装继续复用。

PlanningContext 的 scope_ref 是请求命名空间，version_policy_ref 是请求版本选择指纹；它们不是访问许可，也不是 PostgreSQL 文档就绪证明。真实文档授权、最新发布与构建身份继续在读取器和生成前核验。模型视图只含相关能力摘要、策略、固定证据要求和预算，不提供 ACL、数据库 Schema 或可执行 SQL。

`AUTHORIZED_STRUCTURED_READ` 使用原有授权业务读取器。`DOCUMENT_HYBRID` 使用 BM25 + Dense，向量未就绪时沿用最新 BM25 降级。`DOCUMENT_BM25` 通过原有 governed recall 关闭 Dense，仍保留 SQL 元数据过滤、精确编号范围和返回后授权核验。`BOUNDED_ENUMERATION` 复用已定位范围的分页遍历和完整性检查，不新增相关性通道。

规划阶段分配每任务召回和重排候选上限；候选池实际裁剪遵守 allocation.rerank，并保留请求级原子额度。context_token_hint 是公平分配提示，最终上下文仍由全请求 Token 预算及必要证据包规则控制，不宣称逐任务硬 Token 配额。

依赖执行使用拓扑顺序。前置任务为空或失败时，后续任务阻塞；只传 evidence_ids，不拼接工具文本为指令。文档依赖按前置结果所处的已授权文档集合缩小范围，历史快照也使用相同范围。当前支持同路径依赖及业务读取→文档阶段；文档→业务读取的逆阶段依赖明确拒绝，没有默默忽略。共享 SQLAlchemy Session 继续串行执行；无依赖任务沿用现有检索批处理方式，并发限制是上限而非强制并发。

请求预算在 Query Understanding 之前创建，并随内存中的计划交给执行阶段；序列化计划不包含预算对象。初次理解、复杂规划共用 max_planning_calls=1，规划与补检不重置已用资源或开始时间。非执行状态保留证据缺口；预算或规划校验失败不会继续执行任务。

复杂规划的模型入口只处理完整理解后的多目标自定义属性布局；已覆盖的普通字段、比较、原因和枚举继续走规则。模型只能引用已有 task_id，建议允许策略、有限检索词、优先级及依赖；不能修改实体、字段、版本、能力、证据要求或硬预算。建议无效、超时或模型调用预算已用时，保留已校验规则计划。

```dotenv
# 真实模型规划质量通过验收后才开启；与旧 RETRIEVAL_PLAN_LLM_ENABLED 无关。
RETRIEVAL_PLANNER_LLM_ENABLED=false
RETRIEVAL_PLANNER_TIMEOUT_SECONDS=5
```

真实 qwen-plus 单条复杂规划烟测在 5 秒超时，规则计划仍通过校验；证据保存在 `backend/evaluations/query_planner/report.real-smoke.json`。因此模型兜底已实现但默认关闭，不能将该烟测描述为模型规划能力通过验收。规则主链与增量重规划不受此开关影响。

Evidence Coverage 的 MISSING/PARTIAL/CONFLICT 可以生成文档补检缺口；没有能力、OUTDATED、明确不适用和结构化读取故障不能通过文档补成当前事实。补检只追加既有需求的任务，每轮最多两项，复用原范围、版本选择和额度；PlanPatch 必须匹配原计划 ID 与修订号，不能删除或放宽证据要求。修订只追加任务；无进展、重复查询、预算耗尽或没有可恢复缺口时停止。完整枚举仍由既有有界分页执行器处理，不通过提高 Top-K 伪造完整性。

```powershell
.venv\Scripts\python.exe -m scripts.evaluate_query_planner --output backend/evaluations/query_planner/report.offline.json
.venv\Scripts\python.exe -m pytest backend/tests/test_query_planner.py -q
```

离线报告使用固定开发契约样例，测量计划校验、需求保留和路由匹配；不测真实检索收益、生成答案正确率或生产延迟。模型规划入口的成功和失败分流另由受控接口测试验证。此前 pipeline 14 的查询理解真实评测报告作为历史证据保留，不能视为 pipeline 15 的模型规划评测。

本次 Planner 验证：修复后业务/聊天/路由组 61 passed，检索/策略/历史与最新版本组 75 passed；最后预算、模型建议、增量修订和 BM25 通道边界组 19 passed，另有作用域及修订定向复核 2 passed。分组有重叠，不汇总成全仓数量。Ruff、Mypy（188 个源文件）和差异检查通过。13 条固定开发契约样例的计划校验、证据需求保留、路由匹配均通过，模型调用为 0；不外推业务准确率。没有修改实际业务数据库、重建索引、推送远程或部署。
