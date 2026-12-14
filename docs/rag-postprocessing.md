# 检索执行、证据覆盖与回答闸门

本次按两份 RAG 图文方案补齐企业知识库文档主链，沿用规则优先的 Query Understanding、Query Planner、PostgreSQL 权限与发布版本。理解 Schema 为 2，RetrievalPlan 为 5，Pipeline 为 16。PDF 的 PR、CI 和交付资格规则是示例，没有据此注册不存在的业务能力。

```mermaid
flowchart TD
    Q[Query Understanding：规则优先、LLM 兜底] --> P[Query Planner 与请求总预算]
    P --> R{服务端权限、版本与能力路由}
    R --> S[注册 SQL/API：独立结构化读取]
    R --> H[文档 BM25 + Dense]
    H --> F[RRF → 去重 → Rerank → 相关性校验]
    F --> M[每任务 MMR / 默认 Top-5]
    M --> X[必要结构与父上下文扩展；枚举遍历]
    X --> C[代码校验 → 可选批量语义支持 → Coverage]
    C --> G{缺口与剩余预算}
    G -->|明确未尝试策略，最多两轮| D[增量 PlanPatch；原权限、版本与需求]
    D --> H
    G -->|结束| K[完整原文池与压缩六模块]
    K --> A[Answer Gate 五模块]
    S --> A
    A --> T[RAG Tool Result：证据、引用、覆盖、压缩、决策]
    T --> O[外层 Agent 统一生成答案]
```

## 检索与 Coverage

`retrieval_diversity.py` 在重排前合并同源、同版本、同语义范围的重复候选并保留任务和 Chunk 关联。重排后只对通过相关性校验的候选进行 MMR。默认每个文档任务返回五项，比较对象各自分配；不会为了凑满数量接受不相关项。词项 Jaccard 用于候选间相似度，默认 λ=0.7；效果仍需真实语料评测。冲突见证、完整枚举和必要结构扩展可以超过该默认数量。

`EvidenceRequirement.acceptance_criteria` 明确实体、字段、版本、可定位来源等验收维度。确定性检查通过 `EvidenceRecord` / `EvidenceLink` 验证实体适用、目标属性、版本、来源和枚举范围，结构化事实不带融合和重排分数。UNKNOWN 表示无法确认；只有证明不适用的 NOT_APPLICABLE 才从必要需求分母排除。已确认的 false、零值或失败状态是业务事实，不能等同于“没有证据”。

`semantic_coverage.py` 可按需批量检查文档支持关系，模型返回 requirement_id、evidence_id、连续 quote、支持状态、缺失项及上下文充分性。代码拒绝不存在的编号、伪造引文及越过版本/实体约束的支持。SQL/API 对应的需求不会改用文档语义判断替代。模型失败时保留代码结果；相同需求与正文指纹在请求内复用，失败尝试也缓存，避免重复消耗。

覆盖状态为 COVERED、PARTIAL、MISSING、CONFLICT、OUTDATED、UNKNOWN、NOT_APPLICABLE。Coverage Rate 仅用于观测；没有拿它当回答放行阈值。

缺口记录实体、预期/实际版本、优先级、原因及可恢复策略。增量规划追加任务，保持原需求、授权范围和版本，不重新运行 Understanding。任务指纹包括实体、字段、需求、查询、策略和时间。每轮最多两条补充查询，总轮数不超过二；一轮无进展后可以执行尚未尝试的明确替代查询。停止原因独立于可回答状态：EVIDENCE_SUFFICIENT、BUDGET_EXHAUSTED、NO_PROGRESS、NO_FEASIBLE_STRATEGY、DUPLICATE_TASK、SOURCE_UNAVAILABLE。

## 压缩六模块

`context_compression.py` 实现六项逻辑职责，无需调用六次模型。

1. **Context Builder**：从已授权原文、Requirements、Coverage、依赖和剩余上下文预算建立不可变原始池；先完成跨分片节点重组，避免提前按 Embedding Token 丢掉原文。
2. **Evidence Protection**：保护核心事实、实体、条件、否定、例外、因果、版本、冲突和必要依赖。没有充分的上下文支持判断时保护完整证据单元；不会仅因相关性低就认定可删。
3. **Budget Allocation**：沿用原请求预算，按需求顺序及原子依赖包选择；引用、Span 引用、必要元数据和缺口也计入序列化计费。
4. **Hybrid Compression**：默认执行同范围精确去重、可证明的完整包含重叠消除和元数据精简。重叠消除必须有一致的同源字符偏移与原文，不根据相似措辞猜偏移。Coverage 确认支持与上下文充分时可抽取原文及相邻必要上下文。只有仍超预算、有可安全选择的文本且时间/调用预算允许时才启用 LLM；模型只返回 Span IDs。
5. **Validation & Restore**：Span 绑定 Evidence ID、版本/构建、全文 Hash 和字符范围。校验选中 ID、原文一致性、必要保护内容、引用、依赖闭包和预算。模型漏选保护内容时从本请求原始池恢复；非法 ID/超时回退规则结果，不重新检索。无法放入完整必要包时移除整包并记录 compression_gaps。
6. **Assembly**：正文仅取自原文，非连续摘录用省略分隔符标明。输出 VALID、PARTIAL、BUDGET_EXCEEDED 或 INVALID 契约，不将截断后的必要证据伪报为完整。

`retrieval_coverage` 保存压缩前检索判断，`evidence_coverage` 保存压缩后实际可用性。`compression_result` 返回保留范围、保护范围、校验、恢复数量、Token 计费方法和缺口。Tokenizer 不可用时明确标记 estimated；提供方实际 Token 用量仍以生成模型回执为准。

## Answer Gate 五模块

`answer_gate_service.py` 与 `query_answer.generation_gate` 负责 Gate Context Builder → Final Evidence Validation → Answerability Assessment → Decision & Constraint Generation → Decision Validation。最终对实际保留证据重查范围与引用，复用仍然存在的语义引用；聊天在最后裁剪后再次检查 Span Hash 和原文，随后执行原有版本发布复核。没有额外生成自然语言答案的 RAG 模型调用。

五个统一状态：ANSWER、PARTIAL_ANSWER、CLARIFICATION_REQUIRED、INSUFFICIENT_EVIDENCE、CONFLICT。输出 allowed_claims、unresolved_requirements、forbidden_claims、answer_constraints 与 stop_reason。允许主张引用最终存在的 Evidence/Span，不允许使用被裁掉的证据。部分字段冲突时可回答其他已确认字段，但不按 Rerank 高低消除冲突。

只有服务端注册、明确适用、原文 Hash 对应、不可豁免且无例外的必要条件规则，才可能在一项权威事实已确认不满足时允许核心否定结论，同时保留其他未知项。完整失败项枚举仍受完整性限制。当前注册表为空，不会把 PDF 的示例业务规则变成生产规则，也没有通用资格判定引擎。

## 统一结果与兼容入口

MCP `search_authorized_context` 新增可选参数 `output_format="rag"`。它在相同会话所有权校验下返回 `RagToolResult`：rag_request_id、status、evidence、citations、coverage_result、final_coverage_result、compression_result、answer_decision、execution_summary、trace_id。正文只在 evidence 中出现一次，Coverage 与引用通过 ID 关联。纯结构化路线不强制文档压缩，compression_result 可以为空。Mock/本地来源兼容路径也可以返回统一契约，但并不等于真实企业知识主链的模型质量验收。

默认 `output_format="legacy"`，保留现有 Agent、HTTP 查验、聊天 sources/chunks 和小写 Gate 字段；不在同一个公开视图重复附带两份正文。统一 Tool Result 不生成用户最终答案，由外层 Agent 汇总业务工具与文档证据后生成。

## 配置、验证与边界

三个模型增强开关默认 false：`RETRIEVAL_COVERAGE_LLM_ENABLED`、`RETRIEVAL_COMPRESSION_LLM_ENABLED`、`RETRIEVAL_GATE_LLM_ENABLED`。Gate 的语义复核共用 Coverage 支持检查，不重复评估同一批原文。规则校验、MMR、原文保护压缩和最终 Gate 始终执行。请求默认最多两个后处理模型调用，单次最多 5 秒，留出 2 秒执行代码收尾；与 Understanding/Planner 的规划调用配额分开，但共享整个请求截止时间。

新增专项回归位于 `backend/tests/test_rag_postprocessing.py`，覆盖任务级 Top-K、枚举例外、MMR 多样性、伪造引用、版本/权威隔离、UNKNOWN、原文恢复、依赖包、重叠去重、最终 Span 复核、必要条件否定与统一输出。既有权限、历史版本、枚举遍历、混合检索与 MCP 所有权测试继续执行。

这些验证证明代码契约和回退行为；真实模型蕴含判断、MMR 参数及压缩对答案质量的提升，需要另行运行冻结语料的端到端评测。Pipeline 升级会使旧的校准发布报告失效；不会修改旧报告或伪造新报告通过。
