# 系统架构与职责边界

平台是企业项目实施计划编制与协作平台，交付可靠的计划，由项目人员负责实际实施及成果验收。

## 唯一规划主链路

提交项目 → 总控分派调研 → 按需专业分析 → 实施计划 → 独立质量复核 → 用户确认 → 交付计划。

质量缺陷返回实施计划或对应专业角色；关键未知保存为问题并等待用户答复。已交付计划根据项目人员反馈创建新版本，重新分析、复核和确认，原确认版本保留。

```mermaid
flowchart TD
    Web[Vue 项目与计划页面] --> API[FastAPI 授权与版本校验]
    API --> Plan[七 Agent 计划编制]
    API --> Chat[聊天交互与只读查询]
    Plan --> Review[计划复核与人工确认]
    Review --> Artifact[计划文档交付]
    API --> DB[(数据库与不可变快照)]
    Plan --> DB
    Chat --> Retrieval[授权知识与证据检索]
    Retrieval --> Search[(OpenSearch + Milvus)]
    Plan --> Model[生成模型或明确的离线模板]
    API --> Outbox[事务 Outbox]
    Outbox --> Worker[Celery / LangGraph 规划调度]
    Worker --> Plan
```

## 组件

| 模块 | 职责 |
| --- | --- |
| backend/project_planning | 七角色、结构化契约、分析汇合、计划复核、确认及修订 |
| backend/execution.py、worker.py | 唯一规划调度；命名不代表业务实施执行 |
| backend/artifacts.py、artifact_routes.py | 计划完整性、下载与派生资料可见性 |
| backend/knowledge_models.py | 知识块索引，与规划和聊天共享 |
| backend/chat_pipeline.py、chat_runtime.py | 交互、只读查询与计划进度说明 |
| backend/run_snapshots.py | 不可变输入、模型请求、专业结论、方案及确认审计 |
| backend/permissions.py、security.py | 身份、项目权限、职责分离、CSRF 和会话 |
| backend/project_planning/presentation.py | 业务事件、证据、需求、复核及方案历史的只读投影，不展示模型请求日志 |
| frontend/src/components/ProjectPlanning.vue | 计划工作台外壳、六步进度、统一状态与下一步入口 |
| frontend/src/components/planning | 五个内容视图、共享状态与单一进度订阅、只读版本比较 |

## 持久化与边界

规划复用 AgentRun、AgentStep、Approval、RunSnapshot、ProjectArtifact 和 WorkflowOutbox。只存储计划及其编制过程，不记录平台自动执行的业务实施动作。规划成功不自动关闭项目。

数据库仍可保存过去的业务记录作为存档，运行时不加载旧流程。迁移链必须保留；不能通过删除迁移文件伪装代码清理。过期项目物理清理按既有保留期执行，并通过数据库真实外键关系收集后代，覆盖已归档表。

公司成员、项目文档、手工协作任务及成果审批是独立协作功能。规划不会自动创建或执行这些任务，也不会借审批实现目标系统写操作。

## 仓库边界

backend 与 frontend 为应用；alembic 为迁移链；skills 为只读规划方法；scripts 为当前验证与维护工具。data、backups、.env、依赖目录及业务数据库不属于旧版本代码清理对象。

详细流程见[七 Agent 规划](seven-agent-project-planning.md)，运维见[部署](deployment.md)。

PostgreSQL 与 Milvus 的字段映射、权限、发布版本及迁移步骤见[存储设计](postgresql-milvus.md)。
