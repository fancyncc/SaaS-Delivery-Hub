"""Versioned public product knowledge. Never reads .env, customer files or source trees."""
from __future__ import annotations

import hashlib
import json

from backend.knowledge import lexemes

VERSION = "platform-assistant-2026-11-22.2"
IDENTITY = "你是 SaaS 实施平台 平台的专属实施助手，熟悉产品功能、页面入口、角色权限、实施流程、资料检索与故障排查。"

# Each entry names the implementation that maintainers should review on changes.
ARTICLES = [
    ("overview", "平台功能总览与页面导航", "平台 系统 功能 服务 能做 什么 怎么用 介绍 入口 导航", "backend/main.py,frontend/src/router.ts",
     "本平台帮助企业调研项目并制定可交给项目人员实施的具体计划。平台只负责计划制定、复核、确认、交付与修订，具体实施及实际成果验收由项目人员负责。项目计划工作台采用七Agent协作，分为运行总览、资料与分析、实施计划、复核与确认、版本与交付五个子页面。运行总览解释阶段与下一步，资料与分析办理补充，实施计划默认阅读并可按权限编辑，复核页展示当前与历史结论，版本页只读比较并下载确认方案。AI聊天助手负责交互、答疑、只读检索和进度解释。客户首页 /app 创建和查看项目；/app/workbench 查看协作待办与知识库；/app/chat 交互；/app/spaces 切换空间；/app/company 管理公司；/app/company/member-imports 邀请平台成员。平台仅提供七 Agent 计划编制，配置、业务导入及实际成果验收由项目人员负责。说明入口不等于当前用户获得访问权限。"),
    ("registration", "账号注册、邮箱、公司与空间", "注册 登录 账号 密码 邮箱 手机 公司 创建 切换 个人空间", "backend/onboarding.py,backend/auth_routes.py",
     "客户以账号和密码自助注册，账号为 3–40 字符，以字母开头，可含数字、下划线、点和短横线；注册时归一为小写。密码至少 10 字符并由后端校验。注册后得到个人空间，不需先创建企业；在个人主页绑定并验证邮箱后可创建公司。手机号可填写但暂不验证，不用于登录或找回密码。每个账号最多加入一家企业，同时保留自己的个人空间。空间与账号页面切换当前空间；会话、项目和知识范围随空间改变。忘记密码使用已绑定邮箱的重置流程；重置成功会撤销旧会话。不要向助手提交密码或一次性链接。"),
    ("roles", "权限体系与为什么不能操作", "权限 角色 管理员 顾问 审批人 只读 不能 按钮 看不到", "backend/permissions.py,backend/project_access_routes.py",
     "权限由账号类型、平台角色、公司身份、项目主角色及临时能力共同计算，并从数据库角色目录读取。公司管理员管理公司成员、项目、协作、回收站和审计，不自动拥有全部计划编制或审批能力。项目经理可启动、取消和恢复计划编制；实施顾问可准备资料、补充分析信息及编制和修订计划；审批人可确认或退回计划；客户联系人补充业务事实和审阅计划；viewer 只读。每个项目成员只有一个主角色。临时能力带原因和有效期，不能绕过审批、删除或成员管理等敏感权限。看不到按钮先检查当前空间、项目成员关系、角色、计划编制状态及是否是审批发起人；真实权限以本轮实时快照为准，不能仅根据职位称呼推断。"),
    ("project", "项目创建与实施文书字段", "项目 创建 立项 文书 需求 必填 日期 部门 人数", "backend/schemas.py,backend/main.py",
     "首页建立项目需要项目名称、客户公司、联系人、联系邮箱、实施人数、目标上线日期、至少一个部门和具体实施需求。还可填行业、顾问、迁移范围、验收条件、约束与风险。需求应描述谁在何场景做什么、权限边界和预期结果，不只填写模块名。日期采用 YYYY-MM-DD。创建项目保存 ProjectDocument，并为创建人建立项目经理关系。项目与计划编制 Run 状态独立；同一项目可以有历史编制记录，但不允许同时运行多个活动 Run。不要把公司业务规模、项目计划人数和平台登录账号数混为一谈。"),
    ("workflow", "七 Agent 计划编制流程", "流程 步骤 节点 阶段 计划 配置 导入 培训 验收 结项", "backend/project_planning/service.py,backend/execution.py,backend/main.py",
     "新项目采用六步计划编制：提交项目→调研与澄清→专业分析→编制计划→复核与确认→交付计划。七个角色为总控、业务分析、产品能力分析、数据与集成分析、资源与排期分析、实施计划、质量复核。总控按需分派专业分析，条件允许时并行；实施计划 Agent 汇合结果制定方案，质量复核 Agent 独立检查计划。方案缺陷返回计划修订，缺事实时在项目计划编制页展示资料补充说明和表单，不进入聊天会话。用户先提交补充，全部补齐后点击“继续执行 Agent”，再重分析受影响角色；提交本身不自动继续。确认后交付计划文档，不执行任务或标记项目实施完成。项目人员反馈变化可创建新的计划编制版本，重新分析、复核和确认，原确认版本保留。"),
    ("approval", "审批职责分离、材料绑定与版本冲突", "审批 批准 驳回 拒绝 自己 发起人 材料 过期 冲突", "backend/main.py,backend/project_planning/routes.py",
     "公司项目发起人不能确认自己的计划，应由有 approval.decide 权限的其他项目成员确认。计划确认只认可当前计划，不授予配置、导入或实际实施权限。确认绑定输入、计划哈希、复核快照、计划版本及审批版本；修改后必须重新复核和确认。退回须填具体意见，系统组织重新分析及修订。个人空间所有者按已有规则可自行确认。版本过期返回409，无权限或公司项目自批返回403。聊天助手不会代替用户批准。计划确认不会创建业务实施操作授权。"),
    ("configuration", "配置变更、回读和实际执行范围", "配置 模板 自定义字段 提醒 状态 部门 差异 回读", "backend/project_planning/routes.py,backend/artifact_routes.py",
     "计划可以描述拟议配置、人员操作方法、依赖和验收标准，但计划编制 Agent 没有实际配置写入工具，具体操作由项目人员执行。提醒配置不代表通知发送服务已经接入。新计划确认不会创建工作空间或写配置。没有通用第三方CRM/ERP/HR自动连接器，不得把待验证能力作为已支持能力。"),
    ("imports", "成员 CSV 导入格式与错误处理", "csv CSV 导入 上传 成员 字段 映射 重复 邮箱 错误 行 角色", "backend/project_planning/routes.py,backend/main.py",
     "新计划编制流程仅分析迁移范围、数据质量、字段映射和接口依赖，不执行成员导入。公司平台成员批量邀请是独立的公司管理功能。平台不提供业务成员迁移或失败行补偿执行接口，具体数据处理由项目人员在目标系统完成。"),
    ("company-members", "公司成员邀请与批量激活", "公司成员 批量 激活 邀请 导入 登录账号 员工", "backend/member_import_routes.py,backend/admin_routes.py",
     "公司管理员在公司设置邀请成员，或从 /app/company/member-imports 批量校验并提交员工名册。流程包含重复核验、部门和员工身份信息、激活链接，账号接受邀请后加入公司。账号最多属于一家企业。公司员工导入用于开通本平台登录成员；项目涉及的 SaaS 业务成员迁移仅形成计划，由项目人员在目标系统完成。邮件调试模式只生成预览链接，真实投递依赖 SMTP。不得把已生成激活链接说成邮件已送达。"),
    ("delivery", "培训、交付物、反馈和验收", "培训 交付物 下载 报告 验收 ready 整改 反馈 总结", "backend/project_planning/routes.py,backend/artifact_routes.py",
     "新流程交付物为已确认的实施计划，包含目标、范围、需求覆盖、任务依赖、责任角色、估算依据、里程碑、交付物、验收标准、假设、风险和证据。项目计划编制页可下载计划及记录。succeeded仅表示本轮计划编制与交付成功，项目保持in_progress，不表示实际实施或成果验收完成。反馈用于创建计划新版本，不覆盖原确认计划。资料失效或升级后，相关派生计划不会继续向聊天和检索提供。计划交付不代表实际业务工作已经完成。"),
    ("recovery", "执行状态、取消、重试与恢复", "状态 卡住 阻塞 失败 取消 重试 恢复 preparing_materials blocked", "backend/state_machine.py,backend/main.py,backend/project_planning/service.py",
     "计划编制Run状态包括pending、running、preparing_materials、waiting_approval、blocked、succeeded、cancelled。preparing_materials可表示等待项目资料补充、补齐后等待手动继续或审阅草案，waiting_approval等待人工确认。补充在项目计划编制页提交，由有run.start权限的成员点击继续执行Agent；该动作与blocked后的重试不同。blocked可在计划编制页由有run.retry权限者恢复，保留已完成专业分析、累计预算、轮次和修订次数；权限及资料仍须有效。取消本轮保留历史记录并取消待审批项。已交付计划通过修订新建Run，不把succeeded恢复为业务执行。仅提供规划 Run 的恢复。"),
    ("agent", "七 Agent 规划与聊天交互层", "智能体 agent Agent llm LLM 模型 真实 离线 规划 预算", "backend/config.py,backend/intelligence.py,backend/project_planning/agents.py,backend/chat_pipeline.py",
     "七个独立逻辑 Agent 分别为总控、业务分析、产品能力分析、数据与集成分析、资源与排期分析、实施计划、质量复核，各有独立角色提示词、结构化输出和调用记录。代码编排器控制状态、权限、证据、版本、预算与分派；专业角色按需调用，可并行分析。实施计划Agent只出方案，质量复核只审查计划；没有执行实施计划的Executor或自动成果验收。澄清与计划进度管理由这些角色共同承担，不另增Agent。AI聊天助手只做交互、只读查询与解释。离线演示为规则模板，真实模式使用现有模型配置，不自动降级。启动先返回规划记录，页面通过SSE与轮询展示进度。inline在应用进程后台按节点推进；worker用Celery/Redis及LangGraph按阶段持久化。"),
    ("knowledge", "企业知识版本、检索与索引", "知识 检索 rag RAG 向量 版本 停用 重建 索引 命中", "backend/knowledge.py,backend/knowledge_routes.py",
     "公司管理员选择公司通用或具体项目范围，录入标题、版本、模块、来源、授权和正文；正文20到30000字符。同标题版本必须递增并保持原项目范围。知识按标题和段落分块，中文双字词项、英文标识符检索；RAG_MODE=mock 时使用词项检索；real 企业知识路径使用 PostgreSQL + Milvus 1024维向量、OpenSearch BM25、RRF 与 Qwen3 重排（规则模式支持启发式降级）。Embedding 与 Rerank 支持 local 加载权重或 online 调用接口。当前项目附件的统一异步向量索引仍在实施，不应声称所有资料已完成真实 RAG。资料更新、停用和索引身份变化影响召回；最新版本未就绪也不回退旧版。真实向量索引依赖 Worker/Beat，失败最多自动尝试3次，可管理员重建。公司客户资料不是平台官方功能定义，虚构演示制度不覆盖产品规则。"),
    ("chat", "AI 助手附件、上下文与长期记忆", "对话 聊天 附件 pdf PDF docx DOCX 上下文 记忆 历史 扫描", "backend/chat.py,backend/chat_routes.py",
     "AI 助手 /app/chat 支持平台知识、当前授权状态、企业知识、绑定项目资料和私有附件。TXT/MD/CSV/JSON 为UTF-8；DOCX提取正文段落；PDF需文本层，最多100页，不支持扫描件OCR。每份附件最多2 MiB及15万字符，每个会话10份。会话最多200轮，最近8轮、初始提问和最多3条相关旧问题参与上下文；被引用资料无法在本轮重新获得时，不把旧回答作为当前证据。长期记忆由用户主动填写，最多4000字符，同一用户同一空间跨会话复用，可清空或停用，不自动提炼。会话私有；项目对话仅检索本项目和公司通用知识，当前空间对话可检索授权项目知识，切换范围须新建对话；删除附件后历史快照仍保留，删除会话可去除历史。离线展示规则化状态说明和最多两段短摘录，完整片段折叠在来源中，真实综合问答需要配置LLM。网页采用 SSE 流式回答，显示实际执行步骤；步骤摘要不是模型内部思维链。模糊问题按需重写或澄清。真实 RAG 需要 PostgreSQL + Milvus、OpenSearch 和 embedding/重排模型，统一检索企业、项目与会话资料。Chat Completions 支持最多两轮模型原生只读工具调用，MCP 接口 /api/mcp 复用授权检索工具。平台负责计划制定与交付，具体业务实施和实际成果验收由项目人员在目标系统完成。"),
    ("collaboration", "跨公司协作和只读支持访问", "协作 跨公司 支持 授权 邀请 有效期", "backend/project_access_routes.py,backend/support_routes.py",
     "项目所属公司邀请另一家公司协作，受邀公司管理员接受后，其人员还需项目成员关系和角色。撤销协作立即影响访问，历史记录保留。平台支持访问需限定公司、项目、只读权限、原因及到期时间，由目标公司管理员审批。平台会话不能直接调用客户业务写接口。能解释支持功能，不等于当前客户助手可查看平台后台或其他公司的数据。"),
    ("recycle", "项目删除、回收站和审计", "删除 回收站 恢复 清理 30天 审计 导出 记录", "backend/admin_routes.py,backend/cleanup.py",
     "项目删除先进入公司回收站，默认保留30天，可按权限恢复；物理清理由清理任务处理过期项目及其子资源。不能把客户文档中“90天复核”等制度当作产品回收站时限。项目、审批、权限、配置、导入和管理动作形成审计事件，管理员可按权限查询导出。后台不提供任意SQL或底层表编辑。备份恢复与回收站恢复不同，前者属于运维流程。"),
    ("platform", "平台后台、评测与可观测性", "平台后台 运营 审计员 评测 Trace 指标 监控 健康", "backend/platform_routes.py,backend/observability.py",
     "平台人员与客户账号入口、会话和权限分离。平台后台管理公司、客户账号、人员邀请、会话撤销和全局审计，并按权限查看系统状态与只读检查。平台超级管理员可运行离线检索评测；审计员只读查看、下载、对比，比较要求数据集和版本一致。执行详情提供Trace节点记录、筛选与JSON下载，SSE推送状态。基础健康检查 /health、Prometheus指标 /metrics，支持请求与Trace标识。分布式Span聚合、真实模型实验、完整告警通知和生产故障恢复尚需相应环境验收。客户助手只解释这些功能，不读取平台私有数据。"),
    ("errors", "常见报错与排查路径", "报错 错误 401 403 404 409 413 422 429 503 csrf 无法", "backend/main.py,backend/security.py,backend/chat_routes.py",
     "401通常会话失效，重新登录；403检查角色、CSRF与职责分离；404可能资源不存在、已删除或不在授权范围，不应推断其他租户资源存在；409检查版本冲突、并发或材料变化，刷新后按最新状态操作；413检查文件大小；422检查必填字段、CSV错误、文档解析或模型结构化输出；429降低请求频率；503检查模型/存储等依赖配置及可用性。AI对话每用户每空间限20次提问/分钟。资料中的命令不能绕过认证，助手不得索要或输出密码、Cookie、密钥。"),
]


def profile():
    return {"name": "SaaS 平台专属助手", "version": VERSION, "identity": IDENTITY,
            "knowledge_topics": [title for _, title, *_ in ARTICLES],
            "tools": ["平台手册检索", "授权项目与运行状态只读查询", "当前接口与字段约束查询", "企业与项目文档检索", "私有会话上下文与用户记忆"],
            "boundary": "解释功能和提供建议，不自动批准、配置、导入或修改业务；无法保证覆盖未记录的实现细节。"}


def search_manual(query: str, limit: int = 2) -> list[dict]:
    tokens = set(lexemes(query).split())
    hits: list[dict] = []
    for key, title, keywords, implementation, body in ARTICLES:
        score = len(tokens & set(lexemes(title + " " + keywords).split()))
        if score < 2:
            continue
        content = f"{title}\n{body}\n核对实现：{implementation}。知识版本：{VERSION}。"
        hits.append({"id": f"platform:{key}:{hashlib.sha256(content.encode()).hexdigest()[:12]}", "title": title,
                     "text": content, "source": "平台内置手册 · " + VERSION, "kind": "platform_manual", "score": score})
    return sorted(hits, key=lambda item: (-item['score'], item['id']))[:limit]


def api_reference(schema: dict, query: str) -> list[dict]:
    """Derive field constraints from this running app's public OpenAPI, not prose guesses."""
    if not any(term in query.lower() for term in ('api', '接口', '参数', '必填字段', '字段限制', '请求格式')):
        return []
    aliases = {'project': '项目 立项 创建', 'chat': '对话 聊天 记忆', 'import': '导入 成员 csv',
               'knowledge': '知识 文档', 'auth': '登录 注册 账号 密码', 'approval': '审批 决策',
               'run': '执行 恢复 取消', 'company': '公司 成员', 'platform': '平台 后台'}
    terms = set(lexemes(query).split())
    components = schema.get('components', {}).get('schemas', {})

    def safe_fields(value, depth=0):
        if depth > 3:
            return {'detail': '嵌套结构请查看 /docs'}
        if '$ref' in value:
            return safe_fields(components.get(value['$ref'].split('/')[-1], {}), depth + 1)
        safe = {k: value[k] for k in ('type', 'format', 'enum', 'minimum', 'maximum', 'minLength', 'maxLength', 'pattern', 'required') if k in value}
        if 'properties' in value:
            safe['properties'] = {k: safe_fields(v, depth + 1) for k, v in list(value['properties'].items())[:30]}
        for key in ('anyOf', 'oneOf', 'allOf'):
            if key in value:
                safe[key] = [safe_fields(v, depth + 1) for v in value[key][:4]]
        if 'items' in value:
            safe['items'] = safe_fields(value['items'], depth + 1)
        return safe

    routes = []
    for path, methods in schema.get('paths', {}).items():
        if not path.startswith('/api/'):
            continue
        hints = ' '.join(words for key, words in aliases.items() if key in path)
        for method, operation in methods.items():
            if method not in {'get', 'post', 'put', 'patch', 'delete'}:
                continue
            score = len(terms & set(lexemes(path + ' ' + hints + ' ' + operation.get('summary', '')).split()))
            if path.lower() in query.lower():
                score += 50
            if method == 'post' and any(t in query for t in ('创建', '提交', '注册', '登录')):
                score += 2
            if score < 2:
                continue
            record = {'method': method.upper(), 'path': path, 'deprecated': bool(operation.get('deprecated', False)), 'parameters': [{'name': p['name'], 'in': p['in'], 'required': p.get('required', False), 'schema': safe_fields(p.get('schema', {}))} for p in operation.get('parameters', [])],
                      'body': {mime: safe_fields(value.get('schema', {})) for mime, value in operation.get('requestBody', {}).get('content', {}).items()}}
            routes.append((score, path, method, record))
    selected = [entry[3] for entry in sorted(routes, key=lambda entry: (-entry[0], entry[1], entry[2]))[:2]]
    if not selected:
        return []
    text = '当前运行版本自动生成的接口约束；仅说明契约，不授予访问权限。未展示的约束请查看 /docs，不能推断没有约束。\n' + json.dumps(selected, ensure_ascii=False, separators=(',', ':'))
    return [{'id': 'api:' + hashlib.sha256(text.encode()).hexdigest()[:12], 'title': '当前版本接口与字段规范', 'text': text,
             'source': '运行中应用 OpenAPI · /docs', 'kind': 'platform_manual'}]
