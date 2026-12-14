from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

KIND = "planning_v1"
ROLES = ("coordinator", "business", "product", "data", "resources", "planner", "reviewer")
ROLE_NAMES = dict(zip(ROLES, ("总控", "业务分析", "产品能力分析", "数据与集成分析", "资源与排期分析", "实施计划", "质量复核"), strict=True))
NODES = ("planning_route", "planning_analyze", "planning_draft", "planning_review", "planning_confirm", "planning_deliver")
LABELS = ("提交项目", "调研与澄清", "专业分析", "编制计划", "复核与确认", "交付计划")
AnalysisRole = Literal["business", "product", "data", "resources"]
Role = Literal["coordinator", "business", "product", "data", "resources", "planner", "reviewer"]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Requirement(StrictModel):
    id: str = Field(pattern=r"^R[0-9]+$")
    text: str = Field(min_length=1, max_length=10000)


class Question(StrictModel):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,60}$")
    role: AnalysisRole
    text: str = Field(min_length=3, max_length=500)
    impact: str = Field(min_length=3, max_length=500)
    fact_key: str = Field(default="", pattern=r"^[a-z0-9_.-]{0,80}$")
    requirement_ids: list[str] = Field(default_factory=list, max_length=32)


class Finding(StrictModel):
    text: str = Field(min_length=3, max_length=1500)
    basis: Literal["source", "assumption", "unknown"]
    evidence_ids: list[str] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def cited(self):
        if self.basis == "source" and not self.evidence_ids:
            raise ValueError("资料事实必须引用当前证据")
        return self


class Analysis(StrictModel):
    summary: str = Field(min_length=5, max_length=2000)
    findings: list[Finding] = Field(min_length=1, max_length=20)
    recommendations: list[str] = Field(default_factory=list, max_length=15)
    questions: list[Question] = Field(default_factory=list, max_length=4)


class Routing(StrictModel):
    roles: list[AnalysisRole] = Field(min_length=1, max_length=4)
    reason: str = Field(min_length=5, max_length=1000)

    @model_validator(mode="after")
    def unique(self):
        if len(set(self.roles)) != len(self.roles):
            raise ValueError("分析角色不可重复")
        return self


class PlanTask(StrictModel):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,50}$")
    title: str = Field(min_length=3, max_length=160)
    description: str = Field(min_length=10, max_length=2000)
    owner_role: str = Field(min_length=2, max_length=100)
    assignee_id: UUID | None = None
    depends_on: list[str] = Field(default_factory=list, max_length=24)
    requirement_ids: list[str] = Field(min_length=1, max_length=32)
    effort_days: float = Field(gt=0, le=10000)
    duration_days: int = Field(ge=1, le=10000)
    estimate_basis: str = Field(min_length=5, max_length=1000)
    deliverable: str = Field(min_length=3, max_length=1000)
    acceptance: list[str] = Field(min_length=1, max_length=10)


class Milestone(StrictModel):
    title: str = Field(min_length=3, max_length=160)
    task_ids: list[str] = Field(min_length=1, max_length=24)
    criteria: str = Field(min_length=5, max_length=1000)


class Plan(StrictModel):
    title: str = Field(min_length=3, max_length=160)
    goal: str = Field(min_length=10, max_length=10000)
    scope: str = Field(min_length=10, max_length=10000)
    exclusions: list[str] = Field(min_length=1, max_length=20)
    tasks: list[PlanTask] = Field(min_length=1, max_length=24)
    milestones: list[Milestone] = Field(min_length=1, max_length=12)
    assumptions: list[str] = Field(min_length=1, max_length=20)
    risks: list[str] = Field(min_length=1, max_length=20)
    evidence_ids: list[str] = Field(min_length=1, max_length=40)

    @model_validator(mode="after")
    def dependencies(self):
        nodes = {task.id: task for task in self.tasks}
        if len(nodes) != len(self.tasks):
            raise ValueError("任务 ID 不可重复")
        active, visited = set(), set()

        def visit(identifier):
            if identifier not in nodes or identifier in active:
                raise ValueError("依赖任务不存在或存在循环")
            if identifier in visited:
                return
            active.add(identifier)
            for dep in nodes[identifier].depends_on:
                visit(dep)
            active.remove(identifier)
            visited.add(identifier)
        for identifier in nodes:
            visit(identifier)
        for milestone in self.milestones:
            if not set(milestone.task_ids) <= nodes.keys():
                raise ValueError("里程碑引用了不存在的任务")
        if any(not value.strip() for task in self.tasks for value in task.acceptance):
            raise ValueError("验收标准不可为空")
        return self


class Issue(StrictModel):
    target: Literal["business", "product", "data", "resources", "planner"]
    detail: str = Field(min_length=5, max_length=1500)
    requirement_ids: list[str] = Field(default_factory=list, max_length=32)
    rule_code: str = ""


class Resolution(StrictModel):
    issue_id: str
    reason: str = Field(min_length=5, max_length=1500)
    evidence_ids: list[str] = Field(min_length=1, max_length=20)


class RevisionIntent(StrictModel):
    summary: str = Field(min_length=5, max_length=1500)
    changes: list[str] = Field(default_factory=list, max_length=20)
    roles: list[AnalysisRole] = Field(default_factory=list, max_length=4)
    questions: list[Question] = Field(default_factory=list, max_length=4)

    @model_validator(mode="after")
    def actionable(self):
        if not self.questions and not any(change.strip() for change in self.changes):
            raise ValueError("修改意见必须形成具体修订要求，或提出需要澄清的问题")
        if len(set(self.roles)) != len(self.roles):
            raise ValueError("修订分析角色不可重复")
        return self


class RevisionRequest(StrictModel):
    content: str = Field(min_length=1, max_length=4000)
    base_plan_snapshot_id: str
    interpretation: RevisionIntent | None = None


class Review(StrictModel):
    verdict: Literal["pass", "revise", "clarify", "blocked"]
    reason: str = Field(min_length=5, max_length=1500)
    issues: list[Issue] = Field(default_factory=list, max_length=20)
    questions: list[Question] = Field(default_factory=list, max_length=4)
    resolutions: list[Resolution] = Field(default_factory=list, max_length=40)

    @model_validator(mode="after")
    def coherent(self):
        if self.verdict == "pass" and (self.issues or self.questions):
            raise ValueError("有待解决问题不能判为通过")
        if self.verdict != "pass" and not self.issues:
            raise ValueError("未通过时必须给出具体修订要求")
        if (self.verdict == "clarify") != bool(self.questions):
            raise ValueError("只有澄清结论可以且必须携带问题")
        return self


class EffectiveReview(StrictModel):
    """A blocked review may still carry questions; raw model Review stays strict."""
    verdict: Literal["pass", "revise", "clarify", "blocked"]
    reason: str
    issues: list[Issue] = Field(default_factory=list)
    questions: list[Question] = Field(default_factory=list)
    resolutions: list[Resolution] = Field(default_factory=list)


class RiskItem(StrictModel):
    id: str
    rule_code: str
    origin: Literal["rule", "model", "human"] = "rule"
    severity: Literal["blocker", "warning"]
    subject_id: str
    detail: str
    evidence_refs: list[str] = Field(default_factory=list)
    status: Literal["open", "pending_verification", "resolved", "superseded"] = "open"
    resolution_condition: str = "满足对应规则并重新核验"


class RiskReport(StrictModel):
    rule_version: str
    input_hash: str
    plan_hash: str
    blockers: list[RiskItem] = Field(default_factory=list)
    warnings: list[RiskItem] = Field(default_factory=list)
    report_hash: str = ""


class StopRecord(StrictModel):
    cause: str
    category: Literal["goal_reached", "evidence_missing", "limit_reached", "tool_failed", "human_confirmation", "safety_rule", "cancelled"] = "safety_rule"
    reason: str
    next_step: str
    completed: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    resume_allowed: bool = False
    input_hash: str = ""
    plan_hash: str = ""


class PlanningState(StrictModel):
    phase: Literal["route", "analyze", "draft", "review", "confirm", "deliver"] = "route"
    mode: Literal["demo", "real"] = "demo"
    source_manifest: list[dict] = Field(default_factory=list)
    source_selection: Literal["selected", "all"] = "selected"
    input_hash: str = ""
    revision: int = 1
    previous_run_id: str | None = None
    previous_plan: dict | None = None
    routing: Routing | None = None
    analyses: dict[str, Analysis] = Field(default_factory=dict)
    analysis_refs: dict[str, str] = Field(default_factory=dict)
    questions: list[Question] = Field(default_factory=list)
    clarification_questions: list[Question] = Field(default_factory=list)
    clarification_answer_ids: list[str] = Field(default_factory=list)
    awaiting_resume: bool = False
    answers: dict[str, str] = Field(default_factory=dict)
    answer_refs: list[str] = Field(default_factory=list)
    feedback: list[str] = Field(default_factory=list)
    revision_request: RevisionRequest | None = None
    changes: list[str] = Field(default_factory=list)
    plan: Plan | None = None
    plan_snapshot_id: str | None = None
    plan_hash: str = ""
    review: EffectiveReview | None = None
    model_review: Review | None = None
    risk_report: RiskReport | None = None
    stop: StopRecord | None = None
    governance_version: str = ""
    issue_bindings: dict[str, str] = Field(default_factory=dict)
    evidence_refs: list[str] = Field(default_factory=list)
    review_snapshot_id: str | None = None
    review_plan_hash: str = ""
    repair_count: int = 0
    rounds: int = 0
    max_repairs: int = 2
    max_rounds: int = 30
    approval_id: str | None = None
    artifact_id: str | None = None
    history: list[dict] = Field(default_factory=list)


class Start(StrictModel):
    expected_project_version: int = Field(ge=1)
    source_ids: list[UUID] = Field(default_factory=list, json_schema_extra={"deprecated": True, "description": "兼容旧客户端；开始时始终纳入项目全部当前有效资料"})
    mode: Literal["configured", "demo"] = "configured"
    previous_run_id: UUID | None = None
    feedback: str = Field(default="", max_length=4000)


class Versioned(StrictModel):
    expected_version: int = Field(ge=1)


class Answers(Versioned):
    answers: dict[str, str] = Field(min_length=1, max_length=16)


class EditPlan(Versioned):
    plan: Plan


class Decision(Versioned):
    decision: Literal["approved", "rejected"]
    comment: str = Field(default="", max_length=4000)
    approval_version: int = Field(ge=1)


class Feedback(Versioned):
    content: str = Field(min_length=5, max_length=4000)


class BudgetAdjustment(Versioned):
    reason: str = Field(min_length=5, max_length=2000)
    model_calls: int = Field(default=0, ge=0, le=40)
    evidence_calls: int = Field(default=0, ge=0, le=6)
    tokens: int = Field(default=0, ge=0, le=320000)
    active_seconds: int = Field(default=0, ge=0, le=1800)


class ManualResolution(Versioned):
    resolution: Resolution


class EvidenceRequest(Versioned):
    gap_id: UUID
    tool: Literal["search_selected_materials", "search_official_docs", "read_official_page"] = "search_selected_materials"
    arguments: dict = Field(default_factory=dict)


class UsageReconciliation(Versioned):
    scope: Literal["project", "tenant"]
    model_calls: int = Field(ge=0)
    tokens: int = Field(ge=0)
    reason: str = Field(min_length=5, max_length=2000)
    source_reference: str = Field(min_length=5, max_length=1000)
