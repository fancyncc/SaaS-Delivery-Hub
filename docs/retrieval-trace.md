# Retrieval Trace：从召回到生成的证据账本

Trace Schema 为 **1**，检索 Pipeline 保持 **16**。采集沿用当前检索决策，不修改融合权重、重排阈值、授权范围或上下文预算。文档主链实际使用 **RRF，k=60**；不把示例中的加权融合或 `qwen_api` 填成实际执行结果。

## 数据与身份

`backend/retrieval_trace.py` 定义四层契约：`TraceRun`、`StageExecution`、`CandidateEvent`、`ContextManifest`。请求中的候选身份由文档、构建和 Chunk ID 组成；相同 Chunk 在不同构建中不会共享选择状态。同一候选跨任务、查询变体及补检轮次的召回事件分别保留，排名始终属于具体 `attempt_id`。

阶段保存不可变输入/输出快照引用、计数单位、输入输出位置、决策依据、阶段依赖、参数和执行状态。正文使用内容寻址引用，阶段之间复用同一正文。生成请求另存实际序列化的提供方 Payload 快照，以核对模板、上下文、记忆、引用别名与模型身份；它是独立的请求材料，会占用采集预算。

候选摘要从事件产生，保留 `first_seen_stage`、`last_processed_stage`、`decision_stage`、`terminal_reason`、合并关系和来源渠道。后续重复排除不会覆盖最初有效的阻断原因；补检重新引入候选会追加新事件。

- `selected_for_retrieval_context`：曾进入检索返回的上下文。
- `included_in_generation_request`：最后一次实际生成请求是否携带该候选。未采集生成时为 `null`；Gate 阻止生成或确定性输出时为 `false`。
- 未执行重排时分数为 `null`。真实模型、启发式回退及回退原因分别记录，重排分不解释为正确概率。

最终上下文清单保留证据顺序、原文/构建身份、Span 和 Gate 引用。实际生成调用在 `intelligence` / `llm_stream` 的提供方请求边界采集；非流式调用还关联响应 ID、模型与用量。请求已提交不保证提供方已成功接收或生成完成，需结合响应和运行状态判断。流式请求的最终成功与否由运行状态及 `answer_result` 表示。

## 阶段口径

主链覆盖查询理解、有效范围与版本、Dense/BM25、RRF、任务候选配额、身份约束、去重、重排预算、模型调用、相关性、MMR、结构扩展、补检、版本复核、上下文准备、压缩和 Gate。独立 SQL/API、私有来源索引、本地规则检索及生成前上下文裁剪也接入账本。

同一单位的集合满足：

```text
input + added = output + removed
```

`removed` 包含淘汰和合并，`merged` 单独给出。出现次数与唯一候选数分开统计。范围过滤使用文档单位的聚合计数，并附文档版本清单；不会把文档数和候选数直接相减。阶段未测量耗时则为 `null`，界面显示“未采集”，不以零值伪装。BM25 与 Dense 的并行耗时分别计量，不能相加当作请求总耗时。

扩展记录 `expanded_from` / `supplement_from` 和具体关系，不能只写一个布尔值。必要依赖包、合并来源和保留 Span 可沿快照查询。阈值阶段保留实际特征、结果和配置，明确规则特例；模型或特征是否合理仍需对照标注证据评估。

压缩沿用兼容字段 `compression_ratio = 1 - serialized_final_tokens / serialized_original_tokens`，新增说明字段，以及 `original_body_tokens`、`retained_body_tokens`、`body_retained_ratio`。后者表示正文保留比例。序列化上下文预算包含引用和缺口元数据；Token 计数方法沿用现有 `token_method`，估算方法不会冒充提供方回执。

Gate 保持现有五种状态：ANSWER、PARTIAL_ANSWER、CLARIFICATION_REQUIRED、INSUFFICIENT_EVIDENCE、CONFLICT。它是请求/需求级判断，通过最终证据集合关联候选。

## 持久化与访问

授权 HTTP 查验、Chat 和 MCP 入口建立请求级 Trace。内部 Python 调用也可以得到内存 Trace；没有身份的内部调用不自行创建公开历史。

存储为服务端目录中的不可覆盖 JSON 账本，不增加业务数据库迁移。开始执行时原子写入运行检查点；结束、异常和取消时尝试保存已采集事件。封存使用临时文件、fsync 和原子硬链接发布，拒绝覆盖相同 Trace ID。保存 Payload Hash、独立封存 Hash，以及每份正文与快照的 Hash，用于发现损坏；不宣称其具备抵抗服务器管理员篡改的签名能力。

进程被强制终止时可能仅留下初始检查点；历史查看会标记不完整，不声称恢复了未落盘事件。采集上限、缺少候选去向、采集错误和落盘失败均显式报告。落盘失败不改变已授权检索结果，响应中 `storage=failed`，日志只记录 Trace ID。

历史目录按租户和用户隔离，文件名只接受 UUID。每次查看、导出、回放、比较和重跑均重新校验当前项目访问权、知识来源有效性与私有会话所有权；移除的会话附件和失去交付物权限的来源不能通过历史导出读取。授权撤销时可限制整份历史的访问，不通过隐藏候选泄漏内容。正文不会通过静态文件路由开放。

配置：

```dotenv
RETRIEVAL_TRACE_ENABLED=true
RETRIEVAL_TRACE_STORAGE_ROOT=.data/retrieval-traces
RETRIEVAL_TRACE_MAX_EVENTS=20000
RETRIEVAL_TRACE_MAX_BYTES=8000000
RETRIEVAL_TRACE_RETENTION_DAYS=30
```

字节配额按采集的快照及事件计费，JSON 封装和摘要有额外开销。达到配额后停止继续完整采集并标记不完整，不无界复制语料。Docker Compose 将目录设为已有持久化文件卷中的 `/data/files/.retrieval-traces`；多个副本必须共享支持原子发布的持久存储。直接部署需自行挂载配置目录，不能使用容器临时目录保存历史。

过期记录在读取时返回 410；物理回收通过维护命令执行：

```powershell
python -m scripts.manage_retrieval_traces --prune-expired
```

该命令只处理配置根目录中的过期账本。可加入现有运维调度；本次不修改用户的定时任务或运行环境。

## API 与查验页面

所有路径均要求登录，POST 沿用现有 CSRF 校验；当前索引重跑另受检索限流保护。

| 方法和路径 | 用途 |
| --- | --- |
| `GET /api/knowledge/traces` | 当前用户最近 100 个可访问历史记录 |
| `GET /api/knowledge/traces/{id}` | 授权后的完整 JSON，可用于导出 |
| `GET /api/knowledge/traces/{id}/candidates?chunk_id=...` | 查询目标候选在记录中的去向 |
| `POST /api/knowledge/traces/{id}/replay` | 无网络调用的完整性检查与规则回放 |
| `GET /api/knowledge/traces/{id}/compare/{other}` | 配置变化、最终选择变化和候选首次分歧 |
| `POST /api/knowledge/traces/{id}/rerun` | 使用当前索引/模型重新执行知识查验，产生新 ID |

`/api/knowledge/inspect` 的诊断增加 `trace`，结果增加 `trace_id`。MCP 的 `rag_request_id` 与 `trace_id` 保持一致，底层预算请求 ID 另存关联元数据。Chat 消息保存 `retrieval_trace_id`。

RAG 查验页面提供流水线、候选时间线、最终上下文、目标 Chunk 定位、历史查看、JSON 导出、回放和比较。候选未出现时只显示“本次已记录的召回结果未出现”，不自动断定它没有入库或归咎于某个模型。

## 回放的证据边界

1. **历史查看**：展示已保存的输入、输出和决策事实。
2. **规则回放**：重算主链 RRF、去重、相关性和 MMR；核验压缩 Span 与实际生成 Payload。外部模型与索引输出作为冻结的历史输入。其他阶段明确返回 `recorded_only`，不假装已重算。
3. **当前重跑**：重新调用当前模型和索引，记录 `parent_trace_id`，保留原账本；它不保证复现历史 ANN 或模型排序。

回放报告包含 `valid`、`complete`、逐阶段模式、`code_version_match` 和 `fully_recomputed`。`valid=true` 表示已执行的检查通过，不表示所有阶段均可重算，不代表答案质量通过。规则使用当前代码，因此同时核对保存的代码指纹。

离线导出回放：

```powershell
python -m scripts.manage_retrieval_traces --replay exported-trace.json
```

## 验证与灰度

专项测试位于 `backend/tests/test_retrieval_trace.py`，覆盖重复召回、补检重新进入、版本身份隔离、合并关联、MMR/融合规则回放、Span 原文、真实提供方请求边界、最终预算、并发隔离、损坏、采集限制、磁盘失败、取消、历史授权撤销，以及开关前后的检索结果一致性。

```powershell
python -m pytest backend/tests/test_retrieval_trace.py -q
python -m scripts.benchmark_retrieval_trace --samples 30 --candidates 120
npm --prefix frontend run typecheck
npm --prefix frontend run build
python -m scripts.verify_retrieval_trace_ui
```

UI 验收使用生产前端构建和固定 API 响应，检查阶段、候选原因、回放、导出、历史、对照重跑及桌面/移动布局；后端权限和持久化由真实 ASGI 集成测试验证。固定响应截图不作为真实检索模型质量证据。

最终本机合成基准（30 次、120 个候选、无模型及网络）：采集 P50/P95 为 22.680/28.922 ms，原子落盘为 28.727/33.798 ms，两者合计为 51.125/59.424 ms；单份落盘账本约 385 KB，落盘失败率 0，选择结果全部一致。实测通过 P95 100 ms、单份 1 MB 的合成基准门槛，报告见 [benchmark.json](reviews/2026-12-09/retrieval-trace/benchmark.json)。该基准只覆盖账本自身，不代表完整企业检索请求、网络共享卷或生产并发的延迟。完整主链快照及生成 Payload 的体积需要在实际流量下另测。

Prometheus 增加 `retrieval_trace_runs_total`（状态与完整性）、`retrieval_trace_storage_failures_total`、`retrieval_trace_storage_seconds` 和 `retrieval_trace_artifact_bytes`，不使用租户、用户或 Trace ID 作为指标标签。页面对长轨迹分批展示阶段与候选，并在展开后加载候选时间线内容。

建议发布门槛：先以当前 120 候选合成场景的 P95 100 ms、单份 1 MB 作为账本基准预算；真实环境灰度再独立观测 P50/P95、体积、失败率和不完整原因，必要时调整上限。关闭 `RETRIEVAL_TRACE_ENABLED` 可停止新请求采集，已有授权历史仍可查看。真实模型质量、生产容量、长期运行与线上灰度需在部署环境执行，不由本地固定输入测试替代。
