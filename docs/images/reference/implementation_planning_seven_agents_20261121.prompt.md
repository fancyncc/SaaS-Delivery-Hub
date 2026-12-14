# 七 Agent 实施计划制定架构图

生成方式：内置 imagegen。
参考：用户提供的 Single vs Multi 手绘对比图，仅参考视觉风格与布局。
用途：规划架构设计说明，不代表当前代码实现状态。

## 生成提示词

Use case: infographic-diagram.
Create a brand-new high-resolution landscape Chinese architecture infographic for SaaS_Agent, approximately 16:10 or 3:2, with extremely legible accurate Simplified Chinese. Reference the user-supplied sketch's VISUAL STYLE: white paper, black hand-drawn rounded rectangles, pastel pale blue/green/yellow/lavender/pink fills, simple marker line icons, cobalt-blue arrows and underline, restrained red dashed boundary and feedback arrows. Professional sketchnote, carefully aligned, generous whitespace. No watermark. No software UI screenshot.

EXACT TITLE: “实施计划制定：单 Agent vs 七 Agent 协作”
Subtitle: “架构设计示意｜平台负责制定计划，项目人员负责实施”
This is a PROPOSED architecture diagram, never label it already implemented.

Composition: two bordered panels. Left 28% width titled “单 Agent 方案”, right 68% titled “七 Agent 协作方案”. Right panel is primary and larger. Bottom boundary strip for human implementation. Make all typography large enough to read. Use short labels, no dense paragraphs.

LEFT panel vertical flow, five rounded boxes connected by blue arrows:
“项目需求与资料”
→ “单一 Agent”
  subtext “分析 · 规划 · 自检”
→ “用户确认”
→ “实施计划”
Along left or bottom of panel show three concise colored callouts:
“链路短”“上下文集中”“专业检查依赖同一角色”
Within separate small inset in the left lower area, outside that vertical flow:
“AI 聊天助手”
subtext “交互 · 答疑 · 只读查询”
No arrow from this chat box to any implementation actions; it is interaction only.

RIGHT panel must show EXACTLY SEVEN Agent roles, numbered ① to ⑦. Don't add an eighth executor agent, independent synthesis agent or clarification agent.
Top input box “项目需求与资料” arrow down to
① “总控 Agent”
subtext “任务分派 · 状态管理 · 汇合结果”
Below total control, fan out four blue arrows to FOUR cards in one row with adequate width and visible Chinese:
② “业务分析” small line “需求 · 流程 · 范围”
③ “产品能力分析” small line “适配 · 差距 · 证据”
④ “数据与集成分析” small line “数据 · 接口 · 依赖”
⑤ “资源与排期分析” small line “人员 · 估算 · 时间”
Small bracket caption above or under four-card row: “按需调用｜条件允许时并行”
All four cards merge with blue arrows into
⑥ “实施计划 Agent”
subtext “任务 · 依赖 · 责任 · 里程碑 · 验收标准”
arrow to
⑦ “质量复核 Agent”
subtext “完整性 · 一致性 · 可行性 · 证据”
arrow labelled “通过” to “用户审阅确认”
arrow to green document-output box “交付实施计划”
Small subline under output “任务清单 · 排期建议 · 风险与验收标准”

DRAW CLEAR REVISION LOOPS:
A red curved arrow from ⑦ quality review back to ⑥ planning labelled “方案有缺陷：修订”.
A thin red feedback arrow from ⑦ to the specialist analysis row labelled “信息不足：补充分析”, routed at panel edge so not crossing labels.
From the user confirmation node route red arrow back to ⑥ labelled “修改意见”.
Roles are logical collaborators; master coordinates, specialists return structured findings, planner drafts, reviewer checks. Do NOT show professional analysis agents carrying out migrations, API integrations or deployments.

At bottom across page, clearly separate platform planning scope and external human implementation:
red dashed horizontal boundary label “平台职责到计划交付为止”.
Output arrow from “交付实施计划” crossing this boundary to a small human/team icon and text “项目具体人员实施”.
A dashed return arrow from human team toward ① total control routed on far right margin labelled “人工反馈 / 约束变化 → 计划修订”.
This feedback only triggers planning changes, not autonomous execution. Make room for the arrow label, do not wrap over boxes.
Small footer note “计划中的验收标准由平台编写；实际成果由项目人员验收。”
Small footer tag “设计稿 · 非当前实现状态”.

CRITICAL CONSTRAINTS:
The platform ONLY investigates, formulates, reviews, confirms, delivers and revises implementation PLANS.
It does NOT execute plan tasks. No “自动实施”, no deployment, database migration execution, configuration write tools, autonomous task execution or claims of completed business work.
Seven role names must be correct. “实施计划 Agent” generates plans only. “质量复核 Agent” reviews the PLAN only, not actual implementation outcomes.
Chat assistant is interaction, not an implementation executor.
Maintain a hand-drawn educational comparison composition inspired by the provided reference but adapt all content to this exact project's corrected scope.
Prioritize accurate flow, readable text and clean arrows over decorative extras.
