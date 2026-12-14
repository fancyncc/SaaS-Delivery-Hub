# PostgreSQL + Milvus 存储设计

本项目是多租户实施协作平台。参考设计中的仓库 `repo_id` 不适用，隔离边界是公司 `tenant_id`、项目 `project_id`，以及私有会话的 `owner_id` / `conversation_id`。

## PostgreSQL 保存什么

业务、计划、审计、聊天、手工记忆、上传原件和完整切片仍保存在 PostgreSQL，继续使用既有外键和 RLS。

| 表 | 含义与保留字段 |
| --- | --- |
| `knowledge_documents` | 企业知识原文：租户、项目、标题、版本、模块、来源、授权、正文、准入策略和索引状态 |
| `knowledge_chunks` | 传统知识切片：`id`、`document_id`、`tenant_id`、`ordinal`、`heading`、`body`、`lexemes`、`index_version`、`embedding_model` |
| `retrieval_documents` | 结构化文档：原文关联、原件 `raw`、解析参数、摘要、准入策略、解析/索引版本、状态、重试和指标 |
| `retrieval_nodes` | 结构树及原文定位 |
| `retrieval_units` | 结构化检索单元：正文、Embedding 输入、内容哈希、模型指纹、页码/表格/路径、前后块、父节点、token 数和词项 |
| `retrieval_sources` | 企业知识、项目材料、计划交付物、私有会话附件、已确认项目知识的来源；保留租户/项目/所有者/会话、原文、解析信息、版本、代次和状态 |
| `retrieval_source_chunks` | 统一来源切片：正文、结构、引用 ID、来源代次、词项、Embedding 输入和模型指纹 |
| `chat_messages` | 原始消息、角色、轮次、用户/会话、元数据、准入策略和索引身份 |

四种向量所属切片表增加 `vector_revision VARCHAR(32)`，只记录成功发布的向量引用。以上表不再保存 `embedding` 数值；模型名、指纹、维数配置仍是普通元数据。推理期间的 Python `embedding` 属性只存在于内存。

## Milvus 字段

默认集合 `saas_rag_v1_1024`；兼容模型评测的 512 维配置使用独立集合 `saas_rag_v1_512`。索引为 `AUTOINDEX`，相似度为 `COSINE`，检索使用 Strong consistency。`MILVUS_COLLECTION_PREFIX` 可更换前缀。

| 字段 | 类型 | 项目中的含义 |
| --- | --- | --- |
| `pk` | VARCHAR(64)，主键 | SHA-256(namespace、tenant_id、chunk_id、revision)，跨表和发布版本均不冲突 |
| `namespace` | VARCHAR(24) | `knowledge` / `unit` / `source` / `history` |
| `tenant_id` | VARCHAR(36) | 公司归属 |
| `project_id` | VARCHAR(36) | 项目归属；公司通用资料为空字符串 |
| `owner_id` / `conversation_id` | VARCHAR(36) | 私有来源归属；公共资料为空字符串 |
| `chunk_id` | VARCHAR(160) | SQL 中切片/单元/用户消息的真实 ID，保留结构索引较长 ID 的兼容性 |
| `document_id` | VARCHAR(36) | 按 namespace 关联 knowledge_documents / retrieval_documents / retrieval_sources / chat_conversations 的 ID |
| `source_id` | VARCHAR(80) | 原始业务来源 ID；结构化文档指向 knowledge_documents.id，历史用户消息指向 chat_messages.id |
| `source_type` | VARCHAR(24) | 实际业务来源类型；历史消息为 chat_user_message |
| `revision` | VARCHAR(32) | 对应 SQL `vector_revision` |
| `index_version` | VARCHAR(200) | 现有模型/解析/分块/存储身份 |
| `generation` | INT64 | 统一来源代次；其他路径为 0 |
| `embedding_fingerprint` | VARCHAR(200) | 向量复用所需的模型或历史索引指纹 |
| `title` | VARCHAR(2048) | 脱敏标题副本 |
| `content` | VARCHAR(8192) | 脱敏切片预览；完整引用正文从 SQL 读取 |
| `metadata_json` | VARCHAR(16384) | 标题层级、位置、结构、引用 ID、内容哈希等 JSON |
| `embedding` | FLOAT_VECTOR | 当前模型维度的向量，默认 Qwen3 1024 维 |

字符串容量按 UTF-8 字节计算。标题/预览允许截断并保留有效 UTF-8；元数据过大时存合法 JSON 的截断标记。身份、权限字段和发布引用超长直接报错，不截断。SQL 保留完整内容和结构。

不能照搬参考中的 `pk = document_id`：本项目一个来源有多个切片，切片 ID 跨表，且同一切片需要同时容纳事务提交前后的两个发布版本。稳定的业务引用继续使用原 SQL ID。

## 写入、权限与清理

1. 先按既有来源策略准入、脱敏、解析和切片，再生成/复用向量。
2. 为本次发布生成新 revision，先写 Milvus，再发布 OpenSearch BM25，最后通过 SQL 事务发布 ready 状态与引用。任何一步失败沿用现有 Worker 重试流程。
3. 召回先从 SQL 获取有权限且当前就绪的来源及精确发布引用，再以这些主键过滤 Milvus ANN。按批查询后合并全局 top-k，避免其他租户或旧版本占用召回名额。
4. 融合、重排和证据组装继续从 SQL 取完整正文，并保留原来的来源、项目权限、版本与代次校验。Milvus 文本副本不直接成为回答证据。
5. 重建和删除通过事务 CleanupOutbox 清理外部副本。清理前锁定 SQL 发布者，并保留当前仍被引用的 revision；私有来源按记录的 owner 读取 RLS 下的有效引用。外部服务不可用会重试；清理任务记录原集合前缀和 Milvus 数据库，切换新集合后仍清理原目标。项目物理清理还按 tenant_id/project_id 清除私有或孤立副本。未提交写入不会参与检索，后续重建/删除会清理同一来源的孤立副本。

普通助手回复和结构化手工记忆不会被自动全文向量化。既有 `CHAT_HISTORY_ENABLED=true` 的历史语义召回保留，只索引通过准入的用户原文，并受用户、租户、项目和会话共同约束。已确认项目知识仍使用现有 project_memory 来源策略。

OpenSearch 继续负责 BM25，Redis/Celery 继续负责队列和重试；本次只替换向量存储。

## 部署与旧库迁移

- Compose 使用普通 `postgres:16`，共享 Milvus 服务定义见 `scripts/compose/docker-compose.milvus.yml`。Milvus 与其 etcd/对象存储仅在内部网络暴露；本机开发覆盖文件将 19530 绑定到 127.0.0.1。独立对象存储不共用业务附件桶。
- 主机程序配置 `MILVUS_URI=http://localhost:19530`；容器使用 `http://milvus:19530`。外部认证可设置 `MILVUS_TOKEN` 和 `MILVUS_DATABASE`；内置对象存储凭据通过 `MILVUS_STORAGE_USER/PASSWORD` 配置。集合前缀或 Milvus 数据库变化会使索引身份过期并重新索引。
- 停止写入及索引任务，验证 SQL 备份后，以迁移账号运行 `python -m alembic upgrade head`。`0046_milvus_vectors` 删除旧向量列，保留所有原文、原件、切片和引用 ID，重置可索引来源和历史任务以便重建；blocked/review 状态不绕过。
- 旧库可保留已安装的 pgvector 扩展，迁移不删除其他应用可能使用的扩展。全新库无需安装该扩展。历史迁移中的临时向量列使用 JSON，运行到 head 后移除。
- 已校准的检索发布绑定实现校验和；存储变更后需重跑现有评测，才能继续使用 calibrated 模式。
- 启动新 API、Indexer、Beat、Milvus、OpenSearch 和模型服务，等待索引 ready。管理员可通过现有 reindex 接口重试。`/api/platform/retrieval/status` 分别报告 `postgresql` 和 `milvus`。
- `0046` 是单向迁移。回滚时同时恢复迁移前 SQL 备份和旧版程序；不能通过降级补回旧向量。替换旧数据库镜像前应按备份恢复流程检查旧集群扩展依赖。

离线回归使用内存 Milvus 传输；真实 SDK 验证可对一次性 Milvus 2.6.x 设置 `MILVUS_TEST_URI` 后运行 `pytest backend/tests/test_milvus_storage.py -q`。数据库/RLS 联合验证脚本为 `scripts/check_index_source_policy_postgres.py`，要求专用测试库和独立 Milvus/OpenSearch。
