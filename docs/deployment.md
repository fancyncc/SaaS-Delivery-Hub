# 部署与运维

从项目根目录运行本文命令。API、Worker 和索引进程需要一致的代码、迁移及运行配置。开发栈和隔离验收环境不等于生产环境。

## 2026-12-11 CSV 与表格自动识别发布

当前本机入口为 http://localhost:8080。功能提交 `b39df3c` 移除聊天、知识库、项目文档、任务文档的上传前解析控件，用户直接选择文件；后端自动识别 CSV 编码、分隔符、表头及明确的标识字段，XLSX 按工作表自动定位表头。判断不明确时保留首行，多个候选 ID 时不猜业务主键；保留原文件和物理位置，兼容旧 API 的显式覆盖。解析版本更新为 csv:3、xlsx:2。

修复提交 `c140db8` 统一会话上传与后台整理的数据库锁顺序，避免上传等待对话锁时持有租户配额锁。真实 PostgreSQL 受控并发检查已验证：后台持有对话锁期间，上传等待该锁而不会阻塞租户外键检查；释放后上传成功。自动识别专项 32 项、默认上传 API 检查、相关回归 46 项、锁顺序修复后的上传回归 14 项，以及完整聊天浏览器流程通过；前端类型检查、构建、Ruff、mypy 通过。

最新运行源码为 `c140db8`。API、Worker、Indexer、Beat 使用 `saas_agent-api:entity-memory-csv-auto-c140db8`，前端使用同标签 `saas_agent-web`。数据库保持 `0051_automatic_memory`。发布冻结并保留原有模型、检索、账号、数据库和文件卷配置，完成写服务暂停、备份恢复、权限检查、API ready、两个 Worker ping、前端资源和业务记录数量核对。

最新覆盖、回滚配置、备份及报告位于 `.data/backups/entity-memory-csv-auto-c140db8/`，包括 `compose-release.private.json`、`compose-rollback.private.json`、`database-before.dump`、`deployment-report.json`、`table-acceptance.json`；当前指针见 `.data/runtime/active-release.json`。部署页面实测直接上传有表头和无表头的 GB18030 分号 CSV，验证表头上下文、首条数据保留、原件字节一致、无技术参数控件、手机布局和并发锁顺序，临时对话已删除。复测命令为 `python scripts/verify_auto_table_deployment.py --output <报告路径.json>`。私有配置和运行产物不提交仓库；本次未推送远程。

## 2026-12-11 后台自动长期记忆与实体记忆发布

当前本机入口为 http://localhost:8080。功能提交 `69216de` 将长期知识与实体属性分开，由独立后台任务自动分析已提交的用户原话，移除前端记忆管理入口、编辑框、候选确认和开关；`7969422` 修正真实模型字段简写，`7f5e510` 增加实体同句证据与沟通语义校验。最新运行源码为 `7f5e510`，API、Worker、Indexer、Beat 使用 `saas_agent-api:entity-memory-auto-7f5e510`，前端使用同标签的 `saas_agent-web` 镜像。

数据库已升级到 `0051_automatic_memory`，新增私有长期知识、不可变修订和独立任务表。发布冻结现有容器的模型、检索、数据库、账号、文件卷与仓库授权配置；暂停写入、备份并在恢复副本验证迁移、RLS、所有者隔离、修订不可篡改，再切换应用。API ready、两个 Worker ping、前端资源一致性和业务记录数量核对通过。

最新覆盖、回滚配置和数据库备份位于 `.data/backups/entity-memory-auto-7f5e510/`，分别为 `compose-release.private.json`、`compose-rollback.private.json`、`database-before.dump`。发布检查见 `deployment-report.json`，真实模型验收见 `automatic-memory-acceptance.json`；当前路径同时写入 `.data/runtime/active-release.json`。这些私有运行文件不提交仓库。

相关回归 111 项通过，最新自动记忆专项 13 项通过，前端类型检查、构建及桌面/手机浏览器检查通过。运行中的真实模型从普通对话生成一条 procedural 长期经验和联系人姓名、职务两项实体属性，跨新对话分别召回成功；没有调用手工记忆写接口，也没有保存无依据的沟通偏好，临时对话与学习记录已清理。

当前从用户原话学习，工具回执自动学习尚未接入；长期知识采用最多 200 条候选、6 条结果的词项召回，向量召回尚未接入。业务状态继续读取正式记录，不从历史记忆认定执行完成。完整设计与范围见 [后台自动记忆](automatic-memory.md)。本次仅本机发布与本地提交，未推送远程。

## 2026-12-10 本机人工反馈修订闭环发布

计划反馈功能提交 `d3a4199` 已部署到 http://localhost:8080。API、Worker、Indexer、Beat 使用 `saas_agent-api:planning-feedback-d3a4199`，前端使用 `saas_agent-web:planning-feedback-d3a4199`。确认页可选择通过交付，或选择不通过、填写修改建议，由实施计划 Agent 理解并修订，再重新复核和人工确认。

发布保留运行中容器的环境及存储挂载，保持原有真实模型、真实检索和 inline 规划模式。数据库维持 `0049_local_files`，未执行迁移；停止应用写服务后完成备份，发布前后项目、规划运行、知识文档和审批数量一致。API ready、两个 Celery Worker ping、四个后端服务的 12 个规划相关源文件和前端资源内容一致性检查通过。发布前的离线专项与浏览器流程验证已完成，本次未使用客户业务项目调用真实模型进行验收。

当前发布覆盖与回滚配置在 `.data/backups/planning-feedback-20261210-d3a4199/compose-release.private.json` 和 `compose-rollback.private.json`；备份及部署检查见同目录 `database-before.dump`、`deployment-report.json`。`.private` 文件含本机凭据，不提交或粘贴。后续更新应保留这套实际运行配置。用户要求本项目每次功能修改后完成本机部署和部署后验证，详见根目录 `AGENTS.md`。

## 2026-12-04 本机结构化切片发布

本机 `saas_agent` Docker 栈已迁移到 `0041_chunk_context`，入口为 http://localhost:8080。API、Worker、Indexer、Beat 使用同一后端镜像；检索服务与前端同步更新。182 个已部署后端 Python 文件与工作区一致，API ready、真实模型就绪、两个 Celery Worker ping、前端资源、知识查验、真实生成聊天引用及 Agent 知识入口检查通过。

发布先在恢复副本中演练 `0038 -> 0039 -> 0040 -> 0041`，再暂停写服务、备份主库并独立恢复核对。迁移前后项目、知识文档、用户、运行、步骤、审批及对话等业务表数量一致。39 份通过准入的当前知识文档与 47 个来源索引已重建，旧索引清理队列已处理。6 份知识文档及 7 个来源因 `SENSITIVE_PERSONNEL_RECORDS` 进入待复核状态，原件保留，没有绕过准入规则。

真实 Embedding / Reranker 的 192 题合成边界试跑覆盖八种格式：候选必要事实召回率 100%，最终必要事实覆盖率 83.02%，48 个无答案样例没有返回证据，观察到的权限泄露、引用错误及预算违规均为 0。JSON 包装层造成的错误对象路径与误报冲突已修复。条件题漏召回在修改前的 Markdown 对照中同样存在；本次评测未通过正式校准门槛，且仍缺完整配对基线及独立复核。因此继续 `RETRIEVAL_RELEVANCE_MODE=rules`、`quality_calibrated=false`，不将工程部署等同于质量校准验收。

备份、恢复验证、锁定镜像与运行配置、逐题观测和失败的质量校准报告保存在 `.data/backups/chunk-release-20261204-140253/`，汇总见 `deployment-report.json`。目录中的 `compose-release.private.json` 锁定本次镜像；以后手工 Compose 更新应带上该覆盖文件，避免回到旧默认镜像。`.private` 文件包含本机凭据，不提交或粘贴。回滚镜像和迁移前备份均已保留；本次部署到本机 Docker，不表示已发布到远程服务器。

## 2026-11-23 本机风险门禁发布

本机 `saas_agent` Docker 栈已升级至 `0038_planning_guard`，入口为 http://localhost:8080。API、Worker、Indexer、Beat 使用相同后端镜像，前端同步更新；269 个后端及配置源文件校验一致，API ready、两个 Celery Worker ping 和前端新功能资源检查通过。原有真实模型/真实检索模式、120000 Token 总预算和 25000 上下文配置保留。

发布前暂停应用写服务，完成 PostgreSQL 自定义格式备份、独立恢复及业务表数量核对；迁移及启动前后业务记录数量一致。在恢复副本中验证七角色规划、独立确认、撤权后阻止确认、交付风险报告绑定，未调用真实生成模型。演练数据库及容器已清理。

备份与发布记录位于 `.data/backups/guard-release-20261123-194232/`：`database-before-0038.dump`、`deployment-report.json`、源文件清单和回滚镜像标签均保留。目录内 `.private` 文件包含运行配置，只用于本机恢复，不上传或粘贴。旧运行的证据与未知消耗保留，恢复继续受风险和额度核验约束。本次发布目标为现有本机 Docker 栈，不表示已发布到远程服务器。

## 文档导航

[agent.md](agent.md) · [api.md](api.md) · [architecture.md](architecture.md) · [data_pipeline.md](data_pipeline.md) · [deployment.md](deployment.md) · [evaluation_report.md](evaluation_report.md) · [rag.md](rag.md) · [testing.md](testing.md)

## 本文内容

- [CPU 本地模型与索引迁移](#cpu-retrieval)
- [本地检索部署](#local-rag)
- [预生产初始化、备份与恢复](#preproduction)
- [索引运行、相关性策略与故障处理](#retrieval-operations)
- [2026-09-15 安全审查记录](#safety-review-20260915)

## 快速入口与模型缓存

### 保留本机实际配置发布聊天可靠性功能

前端构建和回归通过、本地提交完成后，执行 `python scripts/release_chat_reliability.py --release <最近一次 compose-release.private.json> --tag chat-reliability-<提交短哈希>`。脚本冻结运行中五个应用容器的环境，保留模型、数据库和文件挂载；API、Worker、Indexer、Beat 使用同一镜像，不运行数据库迁移或重建基础设施。暂停写服务后备份并在独立数据库恢复核对，检查源文件、前端资源、API ready、两个 Worker 和业务记录数量；失败时恢复旧应用镜像。

平台源码以当前提交的受控文件快照只读挂载到 `/workspace/platform`；发布时为现有空间管理员及个人空间所有者生成按空间、账号限定的授权。此配置是明确的账号授权，不自动向以后新增成员开放。客户仓库应另行登记明确的租户、账号、项目及只读挂载，不接受模型提供路径根目录。轨迹保存到现有文件卷中的 `/data/files/.retrieval-traces`；发布时保留原有容器本地轨迹。

部署后运行 `python scripts/verify_chat_reliability_deployment.py --release <本轮覆盖文件> --output <验收报告.json> --recreate-api`，使用已有演示账号创建并清理临时对话，验证真实模型源码回答核验、工具白名单、路径沙箱、记忆直答、规划确认卡以及 API 容器重建后的轨迹读取。不会变更用户密码、长期偏好或启动客户项目的真实规划。

Windows 本地启动入口为 `start.ps1`；开发容器组合见根目录 `docker-compose.yml`，隔离预生产见 `scripts/compose/docker-compose.preproduction.yml`。环境模板为 `.env.example` 及 `backend/resources/config/` 中的示例，不能直接替代带完整服务配置的环境文件。

个人测试七 Agent 计划链路可使用独立的 [本地测试与企业预算方案](agent-budget-profiles.md)，其中包含离线与真实生成两份配置、独立 SQLite 测试库和当前支持范围。

`knowledge` 已删除，API 镜像不再复制它。主机模型缓存默认改为 `.data/runtime/models`；显式指定 `RETRIEVAL_MODEL_CACHE` 时仍使用指定目录。Docker 模型卷和 `/models` 配置保持现有部署方式。使用旧 `knowledge/models` 路径的自行配置需要改为新路径，再按显式下载流程准备权重。

部署准备与实际服务验证分开记录；邮件、对象存储、模型、备份和并发指标通过真实运行后才可纳入生产验收。


<a id="cpu-retrieval"></a>

## CPU 本地模型与索引迁移

企业知识默认采用 `Qwen/Qwen3-Embedding-0.6B`（1024 维）和 `Qwen/Qwen3-Reranker-0.6B`，设备为 CPU，基线使用 FP32。回答生成模型单独配置。本次不默认启用 INT8；量化前后必须在相同真实资料上比较排序和延迟。

### 参数与行为

| 参数 | 默认值 |
| --- | --- |
| EMBEDDING_LOCAL_MODEL | Qwen/Qwen3-Embedding-0.6B |
| EMBEDDING_DEVICE / RERANKER_DEVICE | cpu |
| EMBEDDING_DIMENSIONS / EMBEDDING_MAX_LENGTH | 1024 / 2048 token |
| EMBEDDING_QUERY_STYLE | instruct |
| EMBEDDING_QUERY_INSTRUCTION | Given a web search query, retrieve relevant passages that answer the query |
| EMBEDDING_BATCH_SIZE | 16 |
| RERANKER_LOCAL_MODEL | Qwen/Qwen3-Reranker-0.6B |
| RERANKER_BATCH_SIZE / RERANKER_MAX_LENGTH | 4 / 2048 token |
| RERANKER_FALLBACK | heuristic（模型不可用时显式记录降级） |
| RERANKER_MAX_CANDIDATES / RERANKER_MAX_WINDOWS | 16 / 32 |
| RETRIEVAL_CPU_THREADS | 4，按实际核心数调整并为 API 和数据库留余量 |
| CHUNK_SIZE / CHUNK_OVERLAP | 800 / 100 字符 |
| KNOWLEDGE_INDEX_VERSION | chunks-qwen3-0.6b-v1 |

查询保持原文并追加维护好的 SaaS 同义词；SSO 不会匹配 password 等词的子串。关键词与向量各召回最多 30 条，沿用租户、项目、有效版本过滤，RRF 合并后重排最多 16 条。重排输入为原始问题与标题、章节、正文。每个候选先分配一个窗口，再轮流追加窗口，总计最多 32 个；单个候选取已计算窗口的最高分。未覆盖的长文尾部可能漏检，因此优先使用短分块。去掉正文完全重复的片段，返回最多 5 条，保留原始引用 ID。

普通文本默认以字符计数，`CHUNK_SIZE=800`、`CHUNK_OVERLAP=100`；超长正文窗口重叠 100 字符，章节与页码优先作为边界。表格、JSON、代码和日志继续保留结构及独立 token 预算，不跨结构盲目拼接。Embedding 输入上限是另一个参数（2048 token），不用于解释切分字符数。旧环境变量 `KNOWLEDGE_CHUNK_TOKENS` / `KNOWLEDGE_CHUNK_OVERLAP` 作为兼容别名读取，但单位统一为字符，建议改用新变量并重建。私有会话附件仍使用原有授权范围内的词项检索；本次没有改变这些资料的授权范围。

向量相似度下限沿用 0.35，必须用实际资料校准；没有加入固定 0.7 的 reranker 阈值。重排分数不解释为概率。来源权重和 MMR 未默认加入，避免未经评测改变证据排序。

Qwen3 Reranker 参照[官方模型说明](https://huggingface.co/Qwen/Qwen3-Reranker-0.6B)使用 `AutoModelForCausalLM`、官方 yes/no 提示模板及最后位置的 `yes - no` logit 差作为原始重排分数；窗口预算会扣除模板与查询。模型不可用（超时、网络错误或服务端暂时故障）时，规则模式可使用查询词覆盖率启发式排序，并在日志及结果模型标识中记录 `heuristic-overlap`；`RERANKER_FALLBACK=error` 可关闭。认证失败、响应格式/模型身份错误和 calibrated 模式不降级，模型服务预热和健康检查始终要求真实推理成功。

本次代码与配置切换已包含根目录私有 `.env`，不修改数据库连接与凭据。运行库尚需执行 `0045`、下载权重、重启服务和等待重建；现有 BGE 校准报告不能沿用。权重固定为 Embedding `97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3`、Reranker `e61197ed45024b0ed8a2d74b80b4d909f1255473`。

### 安装与模型准备

从项目根目录使用虚拟环境（以下为 Windows PowerShell）：

```powershell
.venv/Scripts/python.exe -m pip install torch --index-url https://download.pytorch.org/whl/cpu
.venv/Scripts/python.exe -m pip install -e '.[rag-local]'
# 将 backend/resources/config/rag.local.env.example 合并到自己的部署环境文件，保留数据库、密钥及生成模型配置。
$env:SAAS_ENV_FILE='.env.rag-cpu'
.venv/Scripts/python.exe scripts/download_rag_models.py
.venv/Scripts/python.exe scripts/check_rag_config.py
```

下载脚本是显式联网步骤。运行时仅从本地加载，不隐式下载、不回退其他模型。默认缓存为项目绝对路径 `.data/runtime/models`，可用 `RETRIEVAL_MODEL_CACHE` 覆盖；上线时将两个 `*_REVISION` 固定为已验收的模型提交版本。模型缓存不提交 Git。

真实检索需要 PostgreSQL + Milvus 2.6.x、OpenSearch、Redis 和已有 Celery Worker/Beat。SQLite 仍仅支持 mock。上传及重建只入队，Worker 分批编码，在全部向量与 BM25 发布成功后标记 ready；每批释放推理锁，让问答有机会执行。单进程内 embedding 与 reranker 串行推理。

### 迁移与重建

1. 停止旧版 API 和索引 Worker，按现有运维流程备份数据库。使用具有跨租户迁移权限的数据库账号运行 `python -m alembic upgrade head`；本项目 Alembic 读取 `DATABASE_URL`。
2. `0046_milvus_vectors` 移除知识切片、结构单元、统一来源、聊天历史及知识原文表的旧 `embedding` 列，保留 SQL 中的 `vector_revision` 发布引用。无需安装 PostgreSQL 向量扩展。原文、历史片段 ID、原件和证据快照保留。
3. 所有文档标记 pending，失败计数清零。新程序部署后启动索引 Worker/Beat，活动文档自动重建；待新索引 ready 前不返回旧版本。旧 OpenSearch 条目无法通过新的 SQL 索引身份校验。
4. 管理员可通过既有 `POST /api/knowledge/{id}/reindex` 重试失败文档。模型、前缀、长度或分块设置变化后也需要重建；这些配置包含在索引指纹中。

迁移 PostgreSQL 时使用 `row_security=off`，权限不足会失败，避免只迁移一部分租户。`0046` 是单向迁移；回滚需要同时恢复迁移前备份和旧版程序，不支持通过 Alembic 降级恢复已移除的向量。不要在新旧程序同时写索引时执行迁移。

### 独立 CPU 模型进程

需要让 API 和 Worker 共用一个常驻模型副本时，使用已有服务：

```powershell
# 此进程加载 local 配置，并分别设置 EMBEDDING_API_KEY、RERANKER_API_KEY。
.venv/Scripts/python.exe -m uvicorn backend.retrieval_server:app --host 127.0.0.1 --port 8010 --workers 1
```

API/Worker 使用 `backend/resources/config/rag.online.env.example`，两个 URL 指向该服务的 `/v1`，填写对应独立凭据和 Qwen3 模型名；online 在这里表示 HTTP 传输，权重仍在本机 CPU 上运行。调用方负责添加查询前缀，服务不会重复添加。此模式的普通文本建库使用上述字符窗口。首次启动模型延迟和吞吐需实测；增加 Uvicorn worker 会复制模型并发占用 CPU 和内存。

### 验证

```powershell
$env:SAAS_ENV_FILE='backend/resources/config/rag.mock.env.example'
.venv/Scripts/python.exe -m pytest backend/tests/test_retrieval_models.py backend/tests/test_knowledge.py backend/tests/test_chat_scope.py -q
```

模拟模型测试覆盖 1024 维校验、查询指令、窗口预算、标题输入、异步入队、表头及索引指纹，不证明模型质量。`backend/tests/check_agent_postgres.py` 仅允许本机独立 `agent_rag_test` 库，验证实际迁移、向量存储和 RLS；运行前设置 `AGENT_TEST_POSTGRES_URL`。真实模型使用 `backend/evaluations/retrieval_baseline.jsonl` 的 54 个候选问题，经业务人员复核后运行 `evaluate_retrieval`，记录 Recall@5、无答案准确率、均值与 P95 延迟。仓库测试不承诺 CPU 响应秒数。

<a id="local-rag"></a>

## 本地检索部署

本期不包含 PDF OCR。纯文字 PDF 提取页码与正文；扫描页拒绝上传，混合页只提取文字层并标注图片未识别。

### 当前实施状态

已实现模型适配层：本地 Qwen3 Embedding / Reranker、兼容本地 BGE、两类在线 HTTP 接口、LLM 的 responses/chat_completions 两种协议。企业知识索引的 real 路径已接通 PostgreSQL + Milvus + OpenSearch BM25 + RRF + 必选重排。mock 路径不调用向量或重排模型。

这不是完整 RAG 上线声明：项目材料/附件的统一异步索引、消息表迁移、查询改写与证据复核、长期摘要、全量迁移和质量评测仍按主计划推进。当前私有附件仍采用已有受权限控制的词项检索，不能把其检索结果称为已完成向量召回。勿将当前分支作为百万片段生产验收结果。

以下为早期部署说明；当前默认模型与迁移要求以上方「CPU 本地模型与索引迁移」为准。真实模型与 PostgreSQL/OpenSearch 的联合验收须在服务可用后执行。

### 配置方式

默认读取项目根目录 `.env`，也可设置 `SAAS_ENV_FILE` 指向明确的配置文件；操作系统环境变量优先。修改后重启进程。

现有 LLM 名称沿用 `MODEL_NAME/MODEL_BASE_URL/MODEL_API_KEY`，不要填写尚未实现的 `LLM_ONLINE_*` 字段。`LLM_MODE=local` 使用 `LLM_LOCAL_MODEL/LLM_LOCAL_BASE_URL/LLM_LOCAL_API_KEY`。`MODEL_API_STYLE` 对两种模式均生效。在线 qwen-plus 选 `chat_completions`，返回 JSON 后仍执行本地 schema 校验。

配置示例在 `backend/resources/config/rag.mock.env.example`、`backend/resources/config/rag.local.env.example`、`backend/resources/config/rag.online.env.example`。它们只包含 RAG 差异配置，不是完整生产配置；请合并数据库、身份验证等项目设置。全部地址、密钥需使用本项目自己的配置，不复制其他项目凭据。

`RAG_MODE=real` 要求 PostgreSQL + Milvus、OpenSearch 与真实检索模型；仅配置 `MODEL_MODE=real` 只启用回答大模型，不代表完整 RAG。`RAG_MODE=mock` 用于现有演示和测试。SQLite 不会冒充持久化向量检索。

运行只读配置检查：

```powershell
.venv\Scripts\python.exe scripts/check_rag_config.py
```

检查不访问模型、不下载权重，不显示密钥；配置完整不等于服务已预热或质量已验收。

### 后续启用本地模型时

1. 在独立推理环境安装项目 `rag-local` 可选依赖；PyTorch CUDA 版本须与目标机器兼容。
2. 由操作者明确下载 Qwen/Qwen3-Embedding-0.6B 和 Qwen/Qwen3-Reranker-0.6B，锁定 revision 或使用本地目录。服务只读取本地缓存，不在用户请求中下载权重。
3. 设置对应模型模式为 local，设备明确为 cpu 或 cuda:0；设备错误不自动回退。
4. 两类模型各进程只加载一次，进程内加锁；不能通过增加 Web Worker 数量无意重复加载显卡模型。
5. 直接在平台进程使用本地模型适合开发。独立服务使用 `backend.retrieval_server:app`，默认建议仅绑定回环地址；平台用 online 模式访问。

示例启动命令（本文未执行）：

```text
python -m uvicorn backend.retrieval_server:app --host 127.0.0.1 --port 8100 --workers 1 --limit-concurrency 8
```

接口为 `/v1/embeddings`、`/v1/rerank`，必须配置服务访问密钥并通过 Bearer 认证。公开或跨主机访问前须配置网络访问控制和 TLS。生成、Embedding、Rerank 使用独立凭据，不能隐式复用。

平台 online 调用时将 BASE_URL 配置到 `/v1`，模型名必须与服务实际加载的模型完全一致。Embedding 的查询指令由平台添加，独立服务不重复添加。Rerank 服务按 tokenizer 将长片段分窗并取最高分；在线第三方服务须返回所有候选的完整排序，否则拒绝结果。

### 索引与模型兼容性

本期 real 索引签名区分模型、调用模式、revision、维度、查询指令、归一化和服务地址。修改任一项后需重新建库，不能用新查询向量查询旧索引。

OpenSearch 仅保存词项与过滤字段，返回 ID 后由数据库再次核对权限、有效版本与状态，再读取正文。当前词项采用中文双字和完整英文/项目标识符，BM25 由 OpenSearch 实际执行；jieba 领域分词评测属于后续优化。

原有 mock 索引不自动改写成 real，切换前应先完成备份、真实基础设施联调与迁移演练。现有 Docker Compose 已透传 HTTP 接入所需设置；平台容器默认不打包本地 GPU 权重。

协议参考：[Sentence Transformers](https://www.sbert.net/docs/package_reference/cross_encoder/model.html)、[千问结构化输出](https://www.alibabacloud.com/help/zh/model-studio/qwen-structured-output)。

### 生成模型选择更新

用户选择青云聚合平台提供的 `qwen-plus`，替换之前的生成模型选择。API 基础地址以该平台 API 接入说明为准，定价页面不是接口地址。已根据青云 TOP 国际站文档配置 MODEL_BASE_URL=https://top.qingyuntop.ai/v1，并将本地 MODEL_MODE 设为 real。用户只需填写 MODEL_API_KEY 后重启后端。尚未进行带凭据的真实调用或 JSON 协议验收。

接入地址依据：https://qingyuntopai.apifox.cn/doc-9285041 。最终聊天请求为 https://top.qingyuntop.ai/v1/chat/completions 。RAG 检索模式仍保持现状，启用生成模型不代表向量模型和重排服务已部署。

<a id="preproduction"></a>

## 预生产初始化、备份与恢复

此环境名为 saas-preproduction，使用独立数据库卷与 18xxx/19xxx 本机端口。不是生产发布配置；HTTP 仅绑定回环地址。远程开放前必须加 HTTPS、安全 Cookie 和网络访问控制。

### 启动

需要可运行 Linux 容器的 Docker Engine。本机主 Compose 已完成备份、迁移和业务冒烟验收；下述隔离预生产 Compose 及其独立卷、S3 恢复和故障演练仍需单独执行与记录。

```powershell
.venv\Scripts\python.exe scripts/init_preproduction.py
docker compose --project-directory . --env-file .data/env/.env.preproduction -f scripts/compose/docker-compose.preproduction.yml config --quiet
docker compose --project-directory . --env-file .data/env/.env.preproduction -f scripts/compose/docker-compose.preproduction.yml up --build -d
docker compose --project-directory . --env-file .data/env/.env.preproduction -f scripts/compose/docker-compose.preproduction.yml ps
```

生成器不覆盖已有 Secret，不在日志显示密码；.data/env/.env.preproduction 用于迁移与 Compose，.data/env/.env.preproduction.runtime 不含数据库 owner 连接。文件均被 Git 忽略；仅在本机读取管理员密码，不粘贴至聊天或报告。

入口：Web http://localhost:18080；平台登录 /platform/login；Mailpit http://localhost:18025；Grafana http://localhost:13000；Prometheus http://localhost:19090。

迁移容器先确保应用数据库角色，再升级 Alembic、初始化 LangGraph 检查点并授予 DML。API/Worker 不执行 DDL。模型默认 deterministic；实际模型运行需在 runtime 文件设置 MODEL_MODE=live、MODEL_BASE_URL、MODEL_NAME、MODEL_API_KEY 和 EMBEDDING_MODEL，并重启相关容器。不要将凭据提交版本库。

### 多角色规划验收

1. 创建测试公司，邀请项目经理、规划顾问和独立计划确认人。
2. 项目经理录入需求与资料，在计划编制页启动七 Agent 分析。
3. 核对专业分派、问题答复、任务依赖、责任、估算和验收标准。
4. 修改计划后必须重新复核，公司项目由其他有确认权限的成员确认。
5. 下载计划并根据人员反馈创建新版本，核对原确认版本仍保留。
6. 确认平台未创建目标工作空间、业务导入或实际实施动作，项目未因此变为实施完成。

### 备份与恢复

backup 容器每天创建整库 custom-format dump，并检查可读取目录。输出到 .data/backups/preproduction，last_success.txt 记录最后成功时间。当前不自动删除历史备份，也不提供 PITR。

恢复演练只创建新的 saas_restore_<timestamp> 数据库，不覆盖源库：

```sh
docker compose --project-directory . --env-file .data/env/.env.preproduction -f scripts/compose/docker-compose.preproduction.yml exec \
  -e BACKUP_FILE=/backups/saas_preproduction_<timestamp>.dump backup \
  sh /scripts/restore_preproduction.sh
```

在无写入的样例环境比对项目、Run、步骤、成员和交付物数量；同时下载并校验 S3 对象。PostgreSQL dump 不包含 S3 对象，需另外备份 artifacts 卷。记录备份时间、恢复耗时、比对结果；未完成这些步骤不能声明 RPO≤24h/RTO≤4h 达标。

### 故障与观测

- 在测试 Run 执行期间重启 worker，核对步骤序号、审批材料和成员唯一约束；Outbox 同一事件重复投递不得重复写入。
- 停止 Redis 后 API 应保留 Outbox；恢复后重新投递。终止任务有明确失败类型，依赖错误最多自动尝试三次。
- SMTP 在发送前提交 sending 状态；发送结果不明时停留在 sending/unknown，禁止自动重发。先核对 Worker 和 SMTP 记录，再人工处理；Message-ID 不提供跨系统幂等保证。
- 检查 Prometheus 告警和 Grafana 面板。0030 起 Outbox 传递 W3C 上下文，Collector 将 API/Worker Trace 写入 Tempo；Grafana 的 Execution Traces 数据源可按 Trace ID 查询。外部告警接收器仍需单独验证。
- 如果执行人权限在排队期间被撤销，禁止 Worker 提升权限继续执行；检查 Outbox 错误并由有权限的项目经理取消/重试。

### 兼容与回退

应用已不包含旧实施引擎。升级到 0036_planning_only 会停止退役流程的队列与待审批项，保留记录；迁移降级不会自动恢复旧工作。API 和 Worker 须一同更新与重启。

迁移 0010–0013 是扩展式升级，降级会删除本轮新增数据表；先备份并确保无等待材料或未投递任务，优先恢复备份到隔离库验证，不在真实环境直接降级。

平台离线评测执行接口现要求 `Idempotency-Key`；相同账号的重复请求键返回原报告。Trace 页面显示持久化节点事件，不提供未采集的耗时或跨服务 Span，不替代 Collector/Worker 运行验证。

<a id="retrieval-operations"></a>

## 索引运行、相关性策略与故障处理

RAG 查验、聊天及 Agent 的企业和项目知识文档共用 知识检索 最终证据。聊天附件、交付物、平台手册和实时状态仍按各自授权路径读取。知识文档索引未就绪时返回 `index_unavailable`，不会静默使用其他知识索引。

### 相关性判断

本机默认 `RETRIEVAL_RELEVANCE_MODE=rules`，使用重排分数与 `RETRIEVAL_MIN_RERANK_SCORE=0.5` 的规则阈值；接口返回 `quality_calibrated=false`。该分数不代表概率或独立质量验收。更换重排模型后须重新检查阈值。

`RETRIEVAL_RELEVANCE_MODE=calibrated` 要求固定模型版本、校准发布文件、锁定验证报告和独立复核；任一条件不满足即返回 503。发布门槛逐格式检查 MD、TXT、DOCX、CSV、JSON、PDF、PPTX 和 XLSX。当前 192 个合成边界问题仅用于结构与流程回归，独立复核、真实资料评测和两模型对比仍未完成。详情见 `docs/testing.md#retrieval-regression`。

### 索引恢复

Docker 使用 `RETRIEVAL_INDEXING_ENABLED=true`，由单实例 beat 调度、indexer 消费索引任务。API 内置索引循环保持关闭。历史文本资料可分批注册；只有提取文本而没有原件的 PDF、PPTX 和 XLSX 必须重新上传。失败资料在详情页显示原因；有权限的项目成员或公司管理员可重新加入队列。模型身份变化后会重建不兼容的向量。

`indexer` 和 `beat` 是默认启动服务，不依赖 `agent` profile，并随 Docker 自动恢复。启用 `rag` profile 时 indexer 等待模型和关键词服务健康后启动。更新后端时需同时构建并更新 API、indexer、beat，避免旧消费者使用过时表名或索引身份。文档状态 `indexed_stale` 表示已存索引不兼容，不能显示为可检索；后台会按正常流程分批重建。

查验响应中的 `retrieval_executed` 表示本次是否通过就绪检查并实际执行召回；`index_availability` 仅统计当前授权范围。索引不可用时返回 `unavailable_reason`，区分无文档、处理关闭、失败、过期和等待处理；`diagnostics.timings_ms` 记录实际完成阶段的耗时。查询扩展只用于召回，重排及补充证据均使用原始问题，避免追加的中英文词表改变相关性判断。该行为使用 `pipeline_schema=7`，旧校准报告仍需重新评测。

### 验证与故障处理

检查 `/api/knowledge/inspect` 的 `pipeline=retrieval`、`chunks` 与 `evidence_text`，再用真实资料核对页码、幻灯片或工作表位置和聊天、Agent 引用。用 `/metrics` 观察 pending、failed、最旧待处理时间与解析耗时。索引故障先修复消费者和原件，再重试失败资料。需要暂停新索引时设置 `RETRIEVAL_INDEXING_ENABLED=false`；校准策略故障可将 `RETRIEVAL_RELEVANCE_MODE` 设回 `rules`，保留已写入的索引数据。

<a id="safety-review-20260915"></a>

## 2026-09-15 安全审查记录

> 历史审查：下文的缺项描述属于 2026-09-15；随后完成的执行快照、运行身份检查和隔离恢复验证见 evaluation_report.md。仍不能据此宣布生产验收完成。

### 结论

六项尚未全部达标，不能据此宣布生产验收通过。本次只修改安全约束，没有扩展产品功能，也没有向运行中的环境部署或迁移。

### 本次修补

1. 邮件在调用 SMTP 前，以条件 UPDATE 领取并提交 `sending` 状态。只有 `queued` 能被领取；并发领取者不能重复发送。成功后记录 `sent`；异常记录 `unknown`，不自动重试。进程中断留下 `sending`，同样不自动重发。固定 Message-ID 不代表接收服务器支持幂等。
2. 数据库新增 `uq_agent_run_active_project` 部分唯一索引：一个项目最多一个 pending/running/preparing_materials/waiting_approval/blocked Run。迁移 0024 遇到已有重复活跃 Run 会失败，不能自动取消未知执行状态的 Run。
3. 结构化模型和文本流入口共享不可信数据规则，明确覆盖知识库、附件、Memory、Tool Result。工具白名单、阶段与审批仍由代码校验。提示词不构成防注入安全证明。

### 六项检查及未完成工作

| 项目 | 已有实现 / 发现 | 尚需补齐与验收 |
| --- | --- | --- |
| 跨系统幂等 | Worker 节点提交与 Outbox 重投；配置与导入主要写同一数据库；邮件原有提交窗口可重复发送，已修补为结果不明时停止 | SMTP 不能同时保证不丢与不重；需要支持幂等键的邮件提供方或人工对账。配置/导入重放仍可能产生重复审计事件；外部存储和索引需要逐一验证提交前后崩溃窗口 |
| 租户隔离 | db_role 设置 NOSUPERUSER/NOBYPASSRLS；API 使用事务级 set_config，并在新事务恢复请求上下文；新检索表有 FORCE RLS | 旧表未统一 FORCE RLS；运行身份缺少实际角色、可继承角色、表所有权的启动检查。需要真实 API/Worker 角色验证无上下文拒绝、跨租户读写拒绝及同一池连接 commit/rollback 后切换租户 |
| Run / 审批快照 | 审批保存 payload/material_hash，决策和执行时重新核对材料 | Run 仍读取实时 requirements_text、知识检索与模型配置。需独立不可变快照保存文档正文/版本/哈希、审批规则、模型固定版本、提示词与检索版本及模型输入输出。仅记录可变模型别名不能保证复现；不要为历史 Run 补造“当时快照” |
| RAG 检索前权限 | 知识检索 向量 SQL 使用 tenant + document IDs；BM25 使用 tenant + 授权 ID filter；统一来源 BM25 也有前置 filter，SQL 回查是第二道防线 | 必须覆盖所有生产检索入口和附件/Memory路径，测试未授权高相关文档不会进入候选集及 reranker。不能只凭返回结果不含秘密判断通过 |
| Prompt Injection | 新增公共数据边界提示；现有工具阶段、参数与审批检查 | 还需覆盖原生工具协议入口与间接授权升级路径，用恶意附件、Memory、工具结果验证实际工具调用无法越权；不能把关键词扫描或提示词视为充分防护 |
| 并发和灾备 | 单项目单活跃 Run 已补数据库约束；已有节点恢复测试；恢复脚本恢复至新数据库 | 尚未执行真实 Worker kill、备份恢复后 Outbox 重放、索引删除重建与权限一致性演练。恢复脚本目前核对版本和表计数，不能证明业务恢复；需明确 RPO/RTO 并记录实测结果 |

### 邮件运维约定

`unknown` 表示一次 SMTP 尝试失败但不能证明未被接收；`sending` 可能仍在执行，也可能进程已中断。先核对 Worker 和 SMTP 日志，再人工处理；不能将这些状态批量重置为 queued。当前选择防止自动重复的语义，可能留下未送达邮件；这不是 exactly-once delivery。unknown 清除链接正文；中断留下的 sending 正文仍需要按令牌生命周期清理。

### 本次验证记录

- 邮件、Worker、交付：11 项通过。新增“SMTP 已接受后进程异常退出，再执行 flush 不重复调用 SMTP”故障注入测试。这是进程中断模拟，不是真实 SIGKILL 演练。
- 并发约束、Agent、模型、聊天流、聊天范围、知识检索：首次 46 通过，1 失败。失败源于测试假设 Responses 协议但继承本地 Chat Completions 配置；测试显式固定协议后，模型测试文件 3 项通过。
- 新增直接绕过 API 插入第二个活跃 Run 的数据库约束测试；当前使用 SQLite，不能代替 PostgreSQL 并发事务测试。
- 确认本机存在 PostgreSQL、OpenSearch 与预生产容器；未修改这些容器，未执行真实 PostgreSQL 安全/灾备演练。
- 工作区已有大量未提交变更，本次没有回滚或提交其他工作。

### 上线顺序

先补不可变快照与运行账号校验，再补外部效果对账和所有检索/模型入口的攻击回归。最后在独立 PostgreSQL/OpenSearch 环境演练崩溃、恢复与索引重建，记录数据一致性、重复副作用和恢复耗时；六项逐项有证据后再验收。
# 安全修复部署（0034）

更新前运行 `python scripts/init_local_secrets.py`，它只补充私有 Redis 配置，不更改已有账号或数据库密码。基础 Compose 不发布 API、PostgreSQL、Redis 端口；需要本机调试时额外使用 `-f scripts/compose/docker-compose.dev.yml`，这些端口仅绑定 `127.0.0.1`。升级须同步重建 API、worker、indexer、beat，先备份并验证恢复，再执行 `alembic upgrade head`。`scripts/deploy_local.ps1` 完成备份、迁移、同步发布和就绪检查。

默认 `MAIL_DEBUG=false`，本地邮件发送到 Mailpit（界面 `http://localhost:8025`）；请在 Compose 中启动 `mailpit`。调试模式也不通过公开接口返回验证码或重置链接，消息进入私有数据库发件箱；仅开发人员可在项目根目录使用 `python -m scripts.dev_mailbox 邮箱` 查看。SMTP 消费者由 beat 调度，indexer 消费索引任务，普通 worker 消费邮件与业务任务。

正式环境设置 `APP_ENV=production`，必须使用 HTTPS、`COOKIE_SECURE=true`、非默认强管理员密码、至少 32 字符的 `JWT_SECRET`、认证 Redis，并关闭邮件调试。启动校验会拒绝不安全组合。默认网页也仅绑定本机；经外部 HTTPS 代理发布时按部署网络设置 `WEB_BIND_ADDRESS`。反向代理应将 `/api/`、`/ready` 转发至 API，限制文件请求为 12 MiB，应用继续执行各格式大小限制。内置 Nginx 等待处理最长 720 秒；聊天上传是受限的同步隔离解析，超时返回失败，可拆分文件后重试。

0034 为审批增加冻结原文和摘要。旧的待审批记录没有可信快照，必须驳回后重新提交才能通过，不能自动补签。初始密码账号只允许查看本人信息、退出和修改密码，成功改密后轮换会话并撤销旧会话及重置链接。

项目物理清理仍要求回收站保留满 30 天，HTTP 与定时任务共用同一实现。数据库删除与 `cleanup_outbox` 同事务提交；OpenSearch/S3 删除失败会指数退避重试。检查队列中长期 `pending` 的记录及错误类型，恢复外部服务后重试；原文访问始终以数据库授权为准。


## 2026-11-23 工作台与执行日志部署

最近新增的七 Agent 计划工作台、资料补充/手动继续、版本与复核展示、持久化执行事件、实时前端时间线及日志导出已部署到 `http://127.0.0.1:8080`，实际业务库升级至 `0037_execution_journal`。API、Worker、Indexer、Beat、前端已更新，健康检查和实际网页验收通过。数据库备份经过恢复校验，原业务记录保留；旧后台周期任务积压已归档而非删除。详见 [执行过程的部署记录](execution-timeline.md#2026-11-23-正式本地部署)。


## 2026-12-05 分类切片补充部署

已更新本地 `http://127.0.0.1:8080` 的 API、Worker、Indexer、Beat 和前端，数据库由 `0041_chunk_context` 升至 `0044_source_chunk_private_scope`。检索模型服务继续使用原有健康实例，运行配置与凭据保持一致。

当次旧版架构的数据库副本迁移与恢复、私有来源及子块的真实 RLS、旧向量索引/OpenSearch、迁移降级再升级通过。正式切换前停止写入并验证备份可恢复，业务数量与上传原件校验保持一致。当前 39 份知识、47 个来源全部就绪；6 份知识、7 个来源继续按原准入规则排除。

已验证 TypeScript/CSV/JSONL 上传及原件保存、签名依赖补齐、私有范围拒绝访问、知识查验、前端资源、真实聊天和 Agent 引用。聊天前两次调用出现 503，重试通过，未将瞬时失败隐去。模型质量状态仍为 `rules` / `quality_calibrated=false`；本次部署不代表真实模型配对评测或独立复核通过。

部署报告与经恢复校验的备份位于 `.data/backups/classified-release-20261205-184256/`，公开验证摘要见 `deployment-report.json`；其中标记 `.private` 的配置仅供本机恢复使用。临时测试数据库与会话已清理。后续重建/回退使用此次实际 Compose 配置与匹配的数据库备份，保留旧镜像。

PostgreSQL 与 Milvus 的字段映射、权限、发布版本及迁移步骤见[存储设计](postgresql-milvus.md)。


## 上传原件的 Local Storage

上传原件由 `files` / `file_versions` 管理；知识文档、聊天来源引用不可变文件版本。
业务与切片数据仍以 PostgreSQL 为准，Milvus/OpenSearch 保留既有职责。
生成式交付物的 `STORAGE_BACKEND` 与本节的 `DOCUMENT_STORAGE_BACKEND` 独立。

配置：

```dotenv
DOCUMENT_STORAGE_BACKEND=local
DOCUMENT_STORAGE_ROOT=/data/files
DOCUMENT_STORAGE_ID=saas-agent-local-v1
DOCUMENT_STORAGE_MIN_FREE_MB=64
DOCUMENT_STORAGE_TENANT_MAX_BYTES=0
DOCUMENT_STORAGE_HOST_PATH=/srv/saas-agent/files
```

`DOCUMENT_STORAGE_ROOT` 为进程看到的目录；`DOCUMENT_STORAGE_HOST_PATH` 是 Docker 宿主机目录。
开发环境默认 `.data/uploads`。正式交付使用代码目录之外的专用持久化目录。
同机 API、worker、indexer、维护进程必须挂载同一目录，使用同一存储身份。
正式交付为每套实例分配独立的 DOCUMENT_STORAGE_ID，并随备份一同保留。
此实现要求本地文件系统支持硬链接和文件锁；跨主机共享存储须另外验收。
容器以非 root 的 `app` 用户运行，部署前由管理员创建数据目录并授予该用户必要权限。
生产环境不会自动创建缺失挂载；`.storage-id` 不匹配会阻止文件操作与就绪检查。

初始化（在挂载完成的运行环境执行）：

```sh
python -m backend.file_admin init
alembic upgrade head
```

数据库迁移与以下全量维护命令需要使用具有 BYPASSRLS 的维护连接，不能把此权限授予 API 账号。
Compose 的 migrate 服务已有维护连接；在调用文件维护命令前，将 `DATABASE_URL` 指向维护连接。
在容器外调用时，还要使用宿主机能访问的数据库地址和原件根目录。

历史迁移先预演，再执行：

```sh
python -m backend.file_admin migrate
python -m backend.file_admin migrate --apply
python -m backend.file_admin audit
```

迁移逐件提交、可以重跑。正文生成的索引输入保持正文来源身份；上传原件才生成文件版本。
首轮保留旧 raw，不改变文档、切片、引用身份和索引发布指针。
完成备份恢复演练及运行观察后，可显式执行 `migrate --apply --clear-raw` 清理已核验的旧字节。

下载接口：`GET /api/files/{file_id}/download` 与
`GET /api/files/{file_id}/versions/{version_id}/download`；版本列表为
`GET /api/files/{file_id}/versions`。所有接口重新检查业务权限，聊天附件只允许会话所有者访问。
前端知识详情提供“下载原文件”，原有正文 Markdown 导出继续保留。
解析失败与原件保存状态分开，原件损坏不会回退到旧 raw 掩盖异常。
上传支持可选 `Idempotency-Key`；同一用户、同一键、不同内容或参数会返回 409。

备份与恢复：

```sh
python -m backend.file_admin backup --directory /backups/backup-20261207
python -m backend.file_admin restore --directory /backups/backup-20261207
```

维护进程需安装 `pg_dump` / `pg_restore`。也可在 Docker 宿主机加
`--postgres-container saas_agent-postgres-1`，使用容器里的工具（容器维护角色默认为 saas）。
备份目录必须为新目录，且位于实时文件根目录之外；正式备份目标应为独立设备或服务器。
备份持有跨进程排他锁，上传/原件物理清理持共享锁直到 SQL 提交，读文件继续可用。
完成标记 `manifest.json` 最后写入，记录数据库备份哈希和每份原件的路径、长度、SHA-256。
恢复要求业务服务停止、目标数据库为空、原件目录为空且存储身份匹配，禁止覆盖现有业务库。
恢复后执行数据库权限授予、`audit`，在检索索引重建验证前保持检索不可用；原件与正文先行恢复。

回退到不支持文件管理的旧程序前，停止业务写入，执行：

```sh
python -m backend.file_admin backfill
python -m backend.file_admin backfill --apply
alembic downgrade 0048_retrieval_versions
```

`backfill` 核验并回填全部本地原件，再解除原件引用。存在本地引用时，结构降级会直接拒绝。
新上传已经只写 Local 后，仅切换旧程序镜像不足以构成安全回滚。

对账与清理：

```sh
python -m backend.file_admin audit
python -m backend.file_admin reconcile
python -m backend.file_admin reconcile --apply
```

`reconcile` 默认预演，持排他锁，只清理超过 24 小时的未引用 UUID 原件及临时文件。
后台清理也会复核知识来源、聊天来源的全部引用，再删除达到宽限期的无引用原件；失败重试。
知识文档停用保留原件。业务关联移除立即撤销对应下载授权。
文件系统满、只读、错误挂载应监测并告警；64 MiB 是默认最低写入余量，可以按交付规模调高。
租户配额默认关闭，设置正字节数后启用，历史版本和待清理原件均计入占用。
RAID、同盘复制及 Docker Volume 均不能替代独立备份。恢复时间以实际演练结果为准。

容量指标通过现有 `/metrics` 暴露 `local_file_storage_free_bytes` 和 `local_file_storage_total_bytes`，按 storage_id 区分；就绪探针与文件操作刷新指标。


### Docker 宿主机的配套备份与恢复

Windows 宿主机配合 Linux 容器部署时，在线备份使用以下命令，由维护容器持有应用使用的 Linux 文件锁，避免跨操作系统锁语义和深层文件路径差异：

```sh
python scripts/backup_local_files_docker.py --image <当前后端镜像> --maintenance-env-file <维护环境文件> --data-root <宿主机原件目录> --directory <新备份目录> --database <业务数据库> --postgres-container saas_agent-postgres-1
```

维护环境文件仅供管理员使用，包含可读取全部租户原件元数据的维护数据库连接，以及与运行实例相同的 DOCUMENT_STORAGE_ID 和 DOCUMENT_STORAGE_ROOT=/data/files。不得把该连接交给 API 或 worker。

恢复时先准备空数据库和独立的空原件目录，将维护环境文件的数据库连接指向恢复目标，再使用相同命令加 `--restore`。脚本会检查数据库与原件目录为空、核验数据库归档及每份原件的 SHA-256、执行事务性 pg_restore，并再次核验恢复后的数据库文件引用。业务服务应在恢复及权限授予、检索重建验证完成后启动。

Docker 发布使用 `.data/runtime/active-release.json` 记录当前镜像和 Compose 覆盖配置路径。运维操作沿用该覆盖配置，保留数据目录和运行凭证，不应只使用基础 Compose 文件启动旧缓存镜像。

### 实体记忆发布

`python scripts/release_entity_memory.py --tag entity-memory-<发布标识>` 从正在运行的容器读取最新覆盖文件和完整环境，构建已提交源码，统一更新 API、worker、indexer、beat 和前端。发布前停止写入并备份，在独立恢复数据库中验证 `0050_entity_memory -> 0051_automatic_memory` 升降级和真实 PostgreSQL 私有 RLS、跨空间通用偏好、来源记录、不可变修订及级联清理，再迁移业务数据库并授予应用角色权限。

发布保留模型、检索、账号、原件存储及仓库授权；平台源码只读挂载更新到该次已提交源码。前端开放前验证 API 就绪与消费者存活，开放后验证静态资源和一致镜像。报告与恢复配置写入 `.data/backups/entity-memory-*/`，成功后更新 `active-release.json`。此脚本接受从 `0050_entity_memory` 升级或在 `0051_automatic_memory` 上进行代码发布，不能作为任意版本的通用迁移器。


后台自动记忆发布后运行 `python scripts/verify_automatic_memory_deployment.py --output <验收报告.json>`：使用现有演示账号创建临时对话，由真实模型和运行中的后台 Worker 自动生成长期知识及实体属性，跨对话验证两种召回，再检查部署页面没有记忆生成面板。脚本清理临时会话和本次学到的私有记录，不调用手工记忆写接口、不修改原有用户偏好。设计及当前召回范围见 [后台自动记忆](automatic-memory.md)。
