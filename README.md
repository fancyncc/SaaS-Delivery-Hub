# SaaS 实施平台

项目使用七个规划 Agent 协作制定实施计划，并提供授权知识检索与项目协作。

面向企业 SaaS 上线实施的多租户项目交付与协作平台。

平台负责调研、制定、复核、确认、交付与修订计划；具体实施及实际成果验收由项目人员负责。AI 聊天助手仅承担交互、答疑和只读查询。

> 当前仓库是一套可运行的参考实现，适合本地开发、功能验证和实施流程演示。默认配置使用确定性执行和离线检索；真实生成模型、向量检索、邮件服务及异步 Worker 需要单独配置和验收。

## 目录

- [项目定位](#项目定位)
- [核心能力](#核心能力)
- [实施流程](#实施流程)
- [系统架构](#系统架构)
- [技术栈](#技术栈)
- [快速开始](#快速开始)
- [本地开发](#本地开发)
- [配置说明](#配置说明)
- [项目结构](#项目结构)
- [API 与服务入口](#api-与服务入口)
- [测试与质量检查](#测试与质量检查)
- [部署与安全边界](#部署与安全边界)
- [项目文档](#项目文档)
- [参与贡献](#参与贡献)

## 项目定位

SaaS 实施平台的核心定位是 **企业项目实施计划编制与协作平台**，服务于实施顾问、客户项目负责人、计划确认人和平台运营人员。

它不是通用项目管理工具，也不是单纯的 RAG 知识库。平台围绕“客户从签约后到正式上线”这一过程，提供四类能力：

1. **计划管理**：把需求、专业分析、计划版本、复核意见和确认记录沉淀为结构化项目资产。
2. **项目协作**：支持多成员、多公司协作、任务分配、文档提交和成果审批。
3. **AI 辅助**：基于授权资料进行问答、检索、差距分析、计划生成和上下文记忆。
4. **流程治理**：通过权限、人工审批、职责分离、幂等控制和审计记录约束高风险操作。

## 核心能力

### 项目与交付

- 在项目详情使用“计划编制”，按六个业务阶段推进；工作台分为运行总览、资料与分析、实施计划、复核与确认、版本与交付五页。缺资料时在项目页提交补充并手动继续，详见[七 Agent 说明](docs/seven-agent-project-planning.md)。
- 总控、业务分析、产品能力分析、数据与集成分析、资源与排期分析、实施计划、质量复核七个角色各有独立契约，专业分析按需并行。
- 缺陷返回对应角色修订；编辑、反馈与退回后重新复核。已交付计划根据项目人员反馈创建新版本，保留原确认材料。
- 聊天助手负责交互、答疑和只读查询。平台不执行计划中的配置、导入或业务任务，计划确认不授予实施操作权限。
- 唯一规划引擎为七 Agent；已删除实施执行器、旧页面、配置/导入执行接口及兼容开关。
- 管理 SaaS 实施项目、客户需求、目标上线日期和项目生命周期。
- 生成并保存实施计划、专业分析、计划质量复核与确认记录。
- 通过 Server-Sent Events（SSE）展示执行进度和状态变化。
- 支持失败、取消、阻塞后的修订、重试和同一执行实例恢复。

### 团队协作

- 在项目下创建任务、分配负责人、设置截止日期并跟踪状态。
- 任务成果需要提交项目文档并通过独立审批后才能完成。
- 支持跨公司项目协作，同时保持租户、成员和项目角色边界。
- 支持个人空间、公司空间、项目成员和临时能力授权。

### 知识库与 RAG

- 支持 Markdown、TXT、DOCX、CSV、JSON、PDF、PPTX 和 XLSX 知识文档。
- 支持扫描 PDF OCR，以及页码、幻灯片和工作表级来源定位。
- 提供关键词、向量、RRF 融合和重排组成的混合检索链路。
- 文档按租户、项目、版本、状态和用户权限进行过滤。
- 提供独立的 RAG 查验、评估和索引运维能力。

### AI 助手

- 支持多轮对话、SSE 流式回答、来源引用和问题澄清。
- 可检索企业知识、项目资料、会话附件和最新交付物。
- 支持滚动摘要、私有历史召回和用户可管理的分作用域记忆。
- 提供受当前用户权限约束的只读 MCP 检索接口。
- 未配置真实模型时明确使用离线模式，不伪造模型回答。

### 权限与治理

- 平台账号和客户账号使用独立入口、会话上下文及权限体系。
- 权限由公司身份、项目角色、临时能力和支持访问授权共同决定。
- 计划设置独立人工确认，编辑或反馈后必须重新复核。
- 高风险操作执行职责分离，发起人不能批准自己的请求。
- 关键写操作支持幂等键、版本冲突检测和完整审计记录。
- PostgreSQL 环境对核心业务表启用 Row-Level Security（RLS）。

## 实施流程

当前默认编排仅编制和交付计划：

```mermaid
flowchart LR
    A[项目需求与资料] --> B[总控按需组织专业分析]
    B --> C[实施计划 Agent]
    C --> D[独立质量复核]
    D -->|修订| B
    D -->|通过| E[用户审阅确认]
    E -->|修改意见| C
    E --> F[交付实施计划]
    F -. 人员自行实施及反馈 .-> G[新建计划修订版本]
    G --> B
```

七角色不包含业务执行器。模型输出经过代码校验，计划交付不标记项目实施完成。平台不提供实施执行器或旧版本切换入口。

## 系统架构

```mermaid
flowchart TB
    Web[Vue 3 Web] -->|REST / SSE| API[FastAPI API]
    API --> Auth[身份、权限与审计]
    API --> Project[项目协作与交付]
    API --> Chat[AI 助手与上下文]
    API --> Agent[七 Agent 计划编制]
    Agent --> Workflow[分析、计划复核与人工确认]

    Project --> DB[(PostgreSQL / SQLite)]
    Chat --> DB
    Agent --> DB
    Workflow --> DB

    API --> Redis[(Redis)]
    Redis --> Worker[Celery Worker / Beat]
    Worker --> Agent
    Worker --> DB

    Chat -. 可选 .-> Retrieval[本地 Embedding 与 Reranker]
    Agent -. 可选 .-> Retrieval
    Retrieval --> Search[(OpenSearch + Milvus)]
    Chat -. 可选 .-> Model[生成模型 API]
    Agent -. 可选 .-> Model

    Metrics[Prometheus / Grafana] --> API
```

默认开发模式可以只使用 SQLite 和确定性逻辑运行。完整部署使用 PostgreSQL、Redis、Celery、OpenSearch、本地检索模型和可选的生成模型服务。

## 技术栈

| 层级 | 技术 |
| --- | --- |
| 前端 | Vue 3、TypeScript、Pinia、Vue Router、Vite |
| API | FastAPI、Pydantic、SQLAlchemy Async、Uvicorn |
| 数据库 | PostgreSQL 16、Milvus、Alembic；开发环境支持 SQLite |
| 异步任务 | Celery、Redis、事务 Outbox |
| 规划 Agent | 七角色按需协作，独立计划复核与反馈修订；代码校验；Worker 通过 LangGraph 调度 |
| AI 与检索 | 兼容 OpenAI 风格的模型接口、BGE Embedding、BGE Reranker、OpenSearch |
| 文档处理 | pypdf、PDFium、Tesseract OCR、python-pptx、openpyxl |
| 可观测性 | Prometheus、Grafana、OpenTelemetry |
| 质量工具 | pytest、Ruff、mypy、vue-tsc |

## 快速开始

### 使用 Docker Compose

要求：

- Docker Engine 或 Docker Desktop
- Docker Compose v2

复制环境变量文件：

```bash
cp .env.example .env
```

Windows PowerShell：

```powershell
Copy-Item .env.example .env
```

首次启动前，至少修改 `.env` 中的以下值：

```dotenv
SAAS_DB_PASSWORD=replace-with-a-strong-password
SAAS_APP_DB_PASSWORD=replace-with-another-strong-password
BOOTSTRAP_ADMIN_EMAIL=admin@example.com
BOOTSTRAP_ADMIN_PASSWORD=replace-with-a-strong-password
```

启动默认开发栈：

```bash
docker compose up --build
```

后台启动：

```bash
docker compose up -d --build
```

服务启动后访问：

| 服务 | 地址 |
| --- | --- |
| 用户端 | <http://localhost:8080> |
| 用户注册 | <http://localhost:8080/register> |
| 平台管理端 | <http://localhost:8080/platform/login> |
| API 文档 | <http://localhost:8000/docs> |
| Prometheus | <http://localhost:9090> |
| Grafana | <http://localhost:3000> |

`migrate` 服务会在 API 启动前创建最小权限数据库角色、执行 Alembic 迁移并授予所需权限。首次平台登录使用 `.env` 中配置的 `BOOTSTRAP_ADMIN_EMAIL` 和 `BOOTSTRAP_ADMIN_PASSWORD`。公开部署前不得保留示例凭据。

常用运维命令：

```bash
# 查看服务状态
docker compose ps

# 查看 API 日志
docker compose logs -f api

# 重新构建并启动
docker compose up -d --build

# 停止服务并保留数据卷
docker compose down
```

> 不要在需要保留数据时执行 `docker compose down -v`，该命令会删除 Compose 管理的数据卷。

### 启用真实 RAG

真实 RAG 需要本地检索模型、OpenSearch、索引 Worker 和对应配置。请先阅读 [本地 RAG 部署说明](docs/deployment.md#local-rag) 与 [CPU 检索说明](docs/deployment.md#cpu-retrieval)，再启动 `rag`、`agent` 和 `model-setup` profiles。

不要仅通过修改 `RAG_MODE` 就将真实检索投入生产。模型版本、索引身份、重排服务、发布文件和人工评估结果必须保持一致。

## 本地开发

### 后端

要求 Python 3.11 或更高版本。

```bash
python -m venv .venv
```

激活虚拟环境：

```bash
# Linux / macOS
source .venv/bin/activate

# Windows PowerShell
.venv\Scripts\Activate.ps1
```

安装依赖并初始化数据库：

```bash
python -m pip install -e ".[dev]"
cp .env.example .env
python -m alembic upgrade head
python -m uvicorn backend.main:app --reload
```

Windows 可在依赖已经安装后使用项目启动脚本：

```powershell
.\start.ps1
```

该脚本会按需构建前端、备份本地 SQLite 数据库、执行迁移，然后在 <http://127.0.0.1:8000> 同源提供 Web 和 API。

### 前端

要求 Node.js 22 或兼容版本，以及 pnpm。

```bash
cd frontend
corepack enable
pnpm install
pnpm dev
```

前端开发服务器默认运行在 <http://localhost:5173>，并将 `/api` 和 `/health` 代理到 <http://localhost:8000>。

## 配置说明

所有可公开配置示例位于 [.env.example](.env.example)。真实 `.env`、API 密钥、数据库文件、日志和备份不应提交到版本库。

### 基础配置

| 变量 | 示例值 | 用途 |
| --- | --- | --- |
| `DATABASE_URL` | SQLite | API 使用的异步数据库连接 |
| `POSTGRES_DB` | `saas_agent` | Compose PostgreSQL 数据库名称 |
| `REDIS_URL` | `redis://redis:6379/0` | 限流、队列和任务协调 |
| `COOKIE_SECURE` | `false` | 生产 HTTPS 环境应设为 `true` |
| `REQUIRE_VERIFIED_EMAIL_FOR_COMPANY` | `false` | 是否要求验证邮箱后才能创建公司 |
| `EXECUTION_MODE` | `inline` | `inline` 或异步 `worker` 执行 |

### AI 与流程配置

| 变量 | 示例值 | 用途 |
| --- | --- | --- |
| `MODEL_MODE` | `deterministic` | 确定性模式或真实生成模型模式 |
| `MODEL_API_STYLE` | `chat_completions` | 模型 API 协议风格 |
| `MODEL_BASE_URL` | 空 | 生成模型服务地址 |
| `MODEL_NAME` | `qwen-plus` | 生成模型名称示例 |
| `MODEL_API_KEY` | 空 | 生成模型访问密钥 |
| `AGENT_TOKEN_BUDGET` | `120000` | 单次实施执行的累计模型预算上限 |

### 检索与上下文配置

| 变量 | 示例值 | 用途 |
| --- | --- | --- |
| `RAG_MODE` | `mock` | 离线检索或真实 RAG |
| `RETRIEVAL_INDEXING_ENABLED` | `true` | 是否启用 知识检索 文档索引 |
| `RAG_PDF_ENABLED` | `true` | 是否允许 PDF 解析与索引 |
| `RAG_OFFICE_ENABLED` | `true` | 是否允许 PPTX/XLSX 解析与索引 |
| `CHAT_CONTEXT_MODE` | `off` | 新上下文策略的关闭、影子或启用模式 |
| `CHAT_HISTORY_ENABLED` | `false` | 是否启用独立消息历史与混合召回 |
| `CHAT_MEMORY_ITEMS_ENABLED` | `false` | 是否启用分作用域私有记忆 |
| `CHAT_MEMORY_CANDIDATES_ENABLED` | `false` | 是否允许用户选择启用记忆候选提取 |

更完整的变量、模型版本和部署组合请直接查看 [.env.example](.env.example) 及 `backend/resources/config/` 下的环境模板。

## 项目结构

```text
.
├── .data/                   # 本机数据、模型、日志、备份和临时产物（不入 Git）
├── backend/                 # FastAPI 与业务代码
│   ├── migrations/          # 数据库迁移链
│   ├── resources/config/    # 服务配置与环境模板
│   ├── skills/              # 规划方法与文书模板
│   ├── evaluations/         # 版本化评测题库、语料和报告
│   └── tests/               # 后端、集成和浏览器测试
├── docs/                    # 架构、API、部署文档与 images/ 图片
├── frontend/                # Vue 3 应用
├── scripts/                 # 开发、验证、评测与运维脚本
│   ├── docker/              # API 与检索服务 Dockerfile
│   └── compose/             # 开发、检索、监控和预生产部署变体
├── .env.example             # 环境变量示例；本机使用 .env
├── alembic.ini              # 根目录迁移命令入口
├── docker-compose.yml       # 默认容器启动入口
├── pyproject.toml           # Python 依赖和质量工具配置
├── README.md                # 项目与审阅入口
└── start.ps1                # Windows 本地启动入口
```

审阅建议：先看本文和 [系统架构](docs/architecture.md)，再按功能查看
`backend/` 与 `frontend/src/`，对应验证集中在 `backend/tests/`。
所有命令默认在项目根目录执行。Compose 叠加文件放在 `scripts/compose/`；
独立使用预生产文件时加 `--project-directory .`，使构建和挂载仍以项目根目录解析。


## API 与服务入口

主要 API 分组如下：

| 分组 | 路径 | 用途 |
| --- | --- | --- |
| 认证与注册 | `/api/auth` | 登录、注册、邀请、空间切换和密码管理 |
| 项目 | `/api/projects` | 项目、成员、文档、任务和协作公司 |
| 七 Agent 计划编制 | `/api/projects/{id}/planning-runs`、`/api/planning-runs` | 分析、草案修改、计划复核、确认交付与反馈修订 |
| 执行记录 | `/api/runs` | 规划取消、轨迹和事件流；恢复通过 `/api/planning-runs/{id}/retry` |
| 审批 | `/api/approvals` | 查询和处理人工审批 |
| 计划交付 | `/api/artifacts` | 已确认计划的预览和下载 |
| 知识库 | `/api/knowledge` | 文档上传、查验、索引和版本管理 |
| AI 助手 | `/api/chat` | 对话、附件、上下文和记忆 |
| MCP | `/api/mcp` | 当前会话授权范围内的只读检索工具 |
| 公司治理 | `/api/company` | 成员、邀请、审计、导出和支持访问 |
| 平台治理 | `/api/platform` | 公司、账号、系统状态和评估管理 |
| 健康与指标 | `/health`、`/ready`、`/metrics` | 存活、就绪和 Prometheus 指标 |

启动 API 后，可在 <http://localhost:8000/docs> 查看完整 OpenAPI 交互文档。

## 测试与质量检查

后端：

```bash
python -m pytest -q
python -m ruff check backend tests
python -m mypy backend
```

前端：

```bash
cd frontend
pnpm typecheck
pnpm build
```

测试覆盖认证、租户隔离、权限、项目协作、审批并发、状态机、导入、交付、聊天、上下文、RAG、索引生命周期和部署不变量。浏览器测试和 PostgreSQL/RLS 验收需要按测试文件说明显式启用相应环境。

检索质量评估位于 `backend/evaluations/`。自动化指标主要用于回归诊断；在独立人工复核、真实客户资料验证和生成回答评分完成前，不应将其解释为生产质量承诺。

公开数据集指标检测可使用 [CMRC 2018 评测工具](docs/testing.md#cmrc-benchmark)，自动下载固定版本、准备题库、运行真实检索和生成，并按官方规则计算 EM/F1、答案位置命中率、延迟和 Token。无需自行人工标注题库；[200 题实测结果](docs/evaluation_report.md#cmrc-20261012)与原始记录可用于后续版本对比。

已保存的检索上下文与回答还可通过 [RAGAS 离线评测](docs/testing.md#ragas-evaluation)补充四项语义指标。安装 `.[ragas]` 后运行 `scripts/evaluate_ragas.py`，或在完整评测命令中添加 `--ragas`；逐题分数、模型身份、错误与输入指纹独立保存。

## 部署与安全边界

`docker-compose.yml` 面向本地开发和功能验证，不是可以直接暴露到公网的生产配置。正式部署至少需要：

- 使用 HTTPS，并启用安全 Cookie。
- 为数据库、应用会话、邮件和模型服务使用独立密钥管理。
- 分离迁移账号与最小权限应用账号，保留 PostgreSQL RLS。
- 使用正式 SMTP、持久化对象存储、备份保留策略和恢复演练。
- 限制 PostgreSQL、Redis、OpenSearch、Prometheus 和 Grafana 的网络访问。
- 运行单实例 Beat 以及独立的业务 Worker 和索引 Worker。
- 对真实模型、真实语料、引用正确性、故障恢复和成本进行上线验收。

项目内置的目标 SaaS 配置和成员数据用于验证实施闭环。接入真实第三方 SaaS 时，应通过受控连接器扩展，并继续遵守现有授权、审批、幂等和审计边界。

## 项目文档

`docs/` 按下列八个主题维护。操作方法与实测报告分别归档；评测题库、原文快照和运行数据保留在 `backend/evaluations/` 与 `.data/runtime/evaluations/`。

| 文档 | 内容 |
| --- | --- |
| [agent.md](docs/agent.md) | 实施 Agent、聊天、上下文与记忆、Tools/Skills、平台助手 |
| [api.md](docs/api.md) | 当前接口索引、权限协议、注册邀请与项目协作 |
| [architecture.md](docs/architecture.md) | 系统组件、仓库布局、产品需求和后续 CRM 设计 |
| [data_pipeline.md](docs/data_pipeline.md) | 原件解析、格式限制、索引、CSV 和评测数据处理 |
| [deployment.md](docs/deployment.md) | 模型缓存、本地/预生产部署、迁移、备份恢复与故障处理 |
| [evaluation_report.md](docs/evaluation_report.md) | CMRC 实测、工程验收、隔离恢复和历史检索报告及限制 |
| [rag.md](docs/rag.md) | 范围过滤、混合检索、重排、证据组装与引用边界 |
| [testing.md](docs/testing.md) | 回归检查、CMRC 操作、质量评测协议和题库复核 |

后续设计：[DevFlow 第 11—15 章分析与逐节详细设计](docs/design/devflow-11-15/README.md)，包含 13 份分节方案、现状核对、实施依赖和验收标准；属于设计提案，尚未实现。

## 参与贡献

欢迎通过 Issue 提交问题、复现步骤和预期行为，通过 Pull Request 提交改进。

提交前请确保：

- 后端测试、Ruff 和 mypy 通过。
- 前端类型检查和生产构建通过。
- 数据库结构变更包含 Alembic 迁移及数据保留验证。
- 权限、审批或检索变更包含对应的隔离与回归测试。
- 测试数据、日志、截图和提交历史中不包含客户资料、密钥或内部文档。

### Docker 构建下载超时

如果构建期间访问 PyPI 超时，可直接重试：

```bash
docker compose up --build
```

后端镜像默认使用 120 秒下载超时、10 次连接重试和 BuildKit pip 缓存。仍无法访问时，可以在 `.env` 中将 `DOCKER_PIP_INDEX_URL` 指向可信的 Python 包镜像，并按需调整 `DOCKER_PIP_TIMEOUT` 与 `DOCKER_PIP_RETRIES`。

PostgreSQL 与 Milvus 的字段映射、权限、发布版本及迁移步骤见[存储设计](docs/postgresql-milvus.md)。
