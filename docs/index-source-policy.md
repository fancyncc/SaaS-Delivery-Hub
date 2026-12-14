# RAG 来源准入、内容治理与旧索引迁移

实施日期：2026-11-30。策略版本由 `backend/retrieval_source_policy.py` 的 `POLICY_VERSION` 管理。

## 来源与用途

| 来源类型 | 用途 | 必须满足的范围 |
|---|---|---|
| `knowledge` | `knowledge_rag` | 企业或项目文档，租户、授权项目、有效版本 |
| `project` | `knowledge_rag` | 项目需求、迁移范围、验收标准、实施备注的语义投影 |
| `artifact` | `knowledge_rag` | 当前有效、可见的确认方案 |
| `project_memory` | `knowledge_rag` | 已确认、有效、来源仍有效且受众匹配的共享项目知识 |
| `conversation` | `private_attachment` | 当前租户、所有者、会话，另受项目范围限制 |
| `chat_user_message` | `private_history` | 当前租户、所有者、会话、项目；只索引用户提问 |

来源和用途必须同时匹配。未知来源、未知用途、缺少私有所有者或会话、试图给共享知识附加私有范围，都在模型调用前被拒绝。

项目当前负责人、上线日期、任务、审批、人员、执行事件走实时读取。原始聊天、助手回答、滚动摘要、个人记忆不会因为存在于数据库中就成为共享知识。用户提问的私有向量仍存于原来的聊天消息表，不复制到企业知识索引。

## 写入与读取约束

注册、后台重试、重新解析、发布前及检索返回时均执行对应检查。源内容和索引投影分别保留指纹；推理完成后重新检查来源，发布阶段锁定对应记录。原文或范围变更会使旧凭证失效。

四类现有索引所有者增加 `index_policy` JSON：`KnowledgeDocument`、`IndexedDocument`、`RetrievalSource`、`ChatMessage`。历史消息另有 `index_text` 保存治理后的索引文本。没有新增向量库或通用记忆表。

凭证保存策略版本、来源、用途、范围、原文与投影指纹、状态、固定原因码和脱敏数量。标题只保存指纹，凭证不保存命中的秘密原文。知识文档同时存在旧切片与结构化索引时，两套凭证分别保留，避免互相覆盖。

知识库的权限查询只读取元数据，不读取文档正文和上传字节。业务原文通过 ORM 修改时，旧凭证自动失效并重新排队。绕过服务直接执行 SQL 修改原件后，运维人员必须显式重新登记／重建该来源。

PostgreSQL 增加限制性私有读取策略，覆盖聊天、用户消息、会话维护数据及私有附件索引。普通请求只能读取自己的私有记录；后台租户维护和原有超过 30 天的项目物理清理路径保留。

## 内容治理

- PEM 私钥：阻止索引，原因 `PRIVATE_KEY_FOUND`。
- 疑似人员敏感记录：需要审核，原因 `SENSITIVE_PERSONNEL_RECORDS`。
- Authorization、常见凭据赋值、提供商密钥、云访问键、JWT：用 `[REDACTED]` 替换值。
- CSV／制表符／Markdown 表格中的凭据列及解析后的 JSON／表格凭据字段：按字段治理；无法确定列结构时进入审核。
- 数字、错误代码、业务条件、否定与例外继续保留。

结构化文档先治理所有正文节点、标题、上下文与位置元数据，再切片和计算检索 tokens。因此 Embedding、词法索引、重排、相邻节点扩展和引用使用同一套安全投影。查询在发送给检索模型前也执行治理。离线片段读取、共享记忆降级读取和历史关键词召回同样受保护。

策略拦截清理派生切片并生成可靠清理任务，不把业务文档设置为停用。上传字节、原始聊天和业务原件仍由原有权限保护。`review_required` 表示尚未进入索引；本次没有增加人工审批后绕过扫描的入口。修正资料并重试后仍需通过同一策略。

扫描器是明确模式的规则实现，不能识别所有形式的敏感信息；新增凭据格式或数据类型时应增加规则和固定回归样例，并提升策略版本。

## 精确编号查询

带明确编号语义或受支持业务编号格式的问题，先在授权文档内解析真实对象标识。缺少任意请求编号时返回空结果，不转去寻找相似对象；无权访问和不存在保持相同结果。

对象已定位且问题明确要求字段、条件或限额时，若具有可引用的字段标签和对象归属，可直接读取结构单元，跳过查询 Embedding 与模型重排。多对象文档仍检查具体片段的归属。说明原因、设计原理和建议的问题继续在已定位范围内使用混合检索。普通词语不会因为包含字母就走编号查询。

目前优化接入结构化知识库路径。项目实时字段继续由已有实时读取路由处理；普通项目材料和私有附件仍走原有混合检索。

## 上线与旧索引治理

本次只在独立测试库执行迁移，没有迁移现有业务库或部署在线服务。上线时先备份数据库与对应搜索索引，再在同一维护窗口更新应用和 schema；新代码需要以下迁移：

```powershell
python -m alembic upgrade head
```

`0040_index_source_policy` 在旧行上写入空凭证默认值，不把旧数据自动认定为安全。没有当前策略凭证的索引立即失去检索资格。后台会按当前模型身份重建旧 ready 索引；对全部历史状态进行治理使用下面的显式命令。

先按租户只读盘点：

```powershell
python -m scripts.govern_retrieval_indexes --tenant-id <tenant-id> --batch-size 50 --max-items 200
```

核对数量后排队重建：

```powershell
python -m scripts.govern_retrieval_indexes --tenant-id <tenant-id> --batch-size 50 --max-items 200 --apply
```

`max-items` 是每类所有者的本次处理上限。结果只含数量、状态与游标，不输出正文。把返回的 `cursors` JSON 传给下一次的 `--cursors`，直到所有 `complete` 都为 true。重复执行不会对同一当前策略凭证重复排队。

应用模式先清理旧 SQL 派生数据、登记清理 outbox，再把来源设为 pending，实际 Embedding 交给已有索引 worker。需要开启 `RETRIEVAL_INDEXING_ENABLED` 并确保索引 worker 和历史维护任务运行。搜索服务不可用时保留清理重试，旧 SQL 准入仍关闭。

来源索引使用代次保护，知识库清理使用策略标记保护：延迟到达的旧索引清理不能删除当前策略新发布的词法数据。`reconcile_retrieval_indexes` 只有在 `index_state` 通过当前凭证检查后才会重新发布已有单元，不能借修复命令恢复未治理的数据。

监控 `policy_stale`、`blocked`、`review_required`、`pending`、`failed`，以及清理 outbox 的积压。知识检索 API 用 `unavailable_reason` 区分这些状态；聊天适配层返回 `INDEX_POLICY_UNAVAILABLE` 或 `INDEX_NOT_READY` 及固定原因。索引状态正常但无匹配证据与依赖服务故障仍单独处理。

数据库降级仅验证 schema 的可逆性。发布回退时应继续关闭未治理索引的检索，不能把空凭证改成 allowed，或用旧快照直接恢复共享检索。

## 验证方法

固定 canary 测试覆盖来源拒绝、原文保留、凭据脱敏、敏感表格阻止模型调用、历史所有者与会话隔离、旧凭证失效、原文更新后的重建、盘点只读和排队幂等。精确字段样例验证查询 Embedding、远程词法召回、模型重排均为零次调用，且不存在／不可见编号不会返回相似对象。

```powershell
python -m pytest backend/tests/test_index_source_policy.py backend/tests/test_index_governance_integration.py backend/tests/test_index_source_policy_migration.py -q -p no:cacheprovider
```

测试使用独立 `SAAS_TEST_DATABASE`，不能指向业务数据库。PostgreSQL／pgvector 与 OpenSearch 联调脚本为 `scripts/check_index_source_policy_postgres.py`，只接受名称以 `index_policy_test_` 开头的可丢弃数据库，使用独立随机搜索索引并在结束后清理索引。调用方负责创建和删除测试数据库。

联调验证真实数据库迁移、非所有者 RLS、pgvector 结果授权、私有历史 SQL、空凭证过滤、OpenSearch 安全投影与延迟清理。模型用固定向量替代；上述结果不代表真实模型的召回率、回答质量或业务效果已经通过发布验收。
