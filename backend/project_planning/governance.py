"""Server-owned risk/stop policy. No model can reset quotas or close a rule failure."""
import re
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from sqlalchemy import select, update

from backend.agent_budget import BudgetExceeded
from backend.config import get_settings
from backend.project_planning.governance_models import PlanningAction, PlanningBudget, PlanningGap
from backend.project_planning.schemas import EffectiveReview, RiskItem, RiskReport, StopRecord
from backend.run_snapshots import append, checksum

VERSION = "planning-guard-1"


class GuardStop(BudgetExceeded):
    def __init__(self, code, reason, next_step="请检查已保存内容并人工处理，额度不会自动清零。"):
        self.code, self.next_step = code, next_step
        super().__init__(reason)


def identifier(*parts):
    return str(uuid5(NAMESPACE_URL, "planning-guard/" + "/".join(map(str, parts))))


def policy():
    s = get_settings()
    return {"version": VERSION, "model_calls": s.planning_max_model_calls,
        "usage_known": True,
        "evidence_calls": s.planning_max_evidence_calls, "gap_evidence_calls": s.planning_gap_evidence_calls,
        "gap_requests": s.planning_gap_requests, "batches": s.planning_max_batches,
        "no_progress": s.planning_max_no_progress, "active_seconds": s.planning_max_active_seconds,
        "tokens": s.agent_token_budget, "request_seconds": s.model_timeout}


async def initialize(session, run, state):
    """Called only when creating a new Run, never opportunistically on resume."""
    p, s = policy(), get_settings()
    from backend.models import AgentRun
    legacy = list(await session.scalars(select(AgentRun).where(AgentRun.tenant_id == run.tenant_id,
        AgentRun.id != run.id, AgentRun.workflow_kind == "planning_v1")))
    unknown = [r for r in legacy if (r.state.get("planning") or {}).get("governance_version") != VERSION]
    rows = [dict(id=run.id, scope="run", project_id=run.project_id, run_id=run.id, policy=p),
        dict(id=identifier("project", run.project_id), scope="project", project_id=run.project_id, run_id=None,
             policy={**p, "model_calls": s.planning_project_model_calls, "tokens": s.planning_project_token_budget,
                 "usage_known": not any(r.project_id == run.project_id for r in unknown),
                 "evidence_calls": p["evidence_calls"] * 4, "batches": p["batches"] * 4, "active_seconds": p["active_seconds"] * 4}),
        dict(id=identifier("tenant", run.tenant_id), scope="tenant", project_id=None, run_id=None,
             policy={**p, "model_calls": s.planning_tenant_model_calls, "tokens": s.planning_tenant_token_budget,
                 "usage_known": not bool(unknown),
                 "evidence_calls": p["evidence_calls"] * 20, "batches": p["batches"] * 20, "active_seconds": p["active_seconds"] * 20})]
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert
    insert = pg_insert if session.bind.dialect.name == "postgresql" else sqlite_insert
    for values in sorted(rows, key=lambda r: r["id"]):
        await session.execute(insert(PlanningBudget).values(tenant_id=run.tenant_id, model_calls=0,
            evidence_calls=0, batches=0, tokens_held=0, tokens_actual=0, active_seconds=0, **values)
            .on_conflict_do_nothing(index_elements=["id"]))
    state.planning.governance_version = VERSION
    for gap in await project_gaps(session, run):
        if gap.status not in {"resolved", "superseded"}:
            state.planning.issue_bindings[gap.id] = gap.id


async def budget(session, run):
    row = await session.get(PlanningBudget, run.id, populate_existing=True)
    if row is None:
        raise GuardStop("LEGACY_USAGE_UNKNOWN", "本轮缺少可靠的风险及额度记录，已停止自动推进。",
            "请保留历史记录并人工核对；不要把未知消耗当作零。")
    return row


async def require_capacity(session, run):
    row = await budget(session, run)
    if any(not scope.policy.get("usage_known", False) for scope in await scopes(session, run)):
        raise GuardStop("LEGACY_USAGE_UNKNOWN", "项目或空间存在未核对的历史消耗，已停止自动调用。",
            "请空间管理员根据历史调用与服务账单登记累计消耗；不能默认按零继续。")
    if row.active_seconds >= row.policy["active_seconds"]:
        raise GuardStop("ACTIVE_TIME_LIMIT", "自动运行累计时间达到上限。")
    return row


async def scopes(session, run):
    ids = [run.id, identifier("project", run.project_id), identifier("tenant", run.tenant_id)]
    rows = list(await session.scalars(select(PlanningBudget).where(PlanningBudget.id.in_(ids))
        .order_by(PlanningBudget.id).with_for_update().execution_options(populate_existing=True)))
    if len(rows) != 3:
        raise GuardStop("LEGACY_USAGE_UNKNOWN", "额度账本不完整，禁止自动调用。")
    return rows


async def reserve_model(session, run, request_id, tokens):
    if await session.get(PlanningAction, request_id):
        raise GuardStop("DUPLICATE_DISPATCH", "该模型请求已经派发，禁止重复消耗。")
    rows = await scopes(session, run)
    deadline = next(row.policy["request_seconds"] for row in rows if row.scope == "run")
    for row in rows:
        changed = await session.execute(update(PlanningBudget).where(PlanningBudget.id == row.id,
            PlanningBudget.model_calls < row.policy["model_calls"],
            PlanningBudget.tokens_held + tokens <= row.policy["tokens"],
            PlanningBudget.active_seconds + deadline <= row.policy["active_seconds"])
            .values(model_calls=PlanningBudget.model_calls + 1, tokens_held=PlanningBudget.tokens_held + tokens,
                active_seconds=PlanningBudget.active_seconds + deadline)
            .execution_options(synchronize_session=False))
        if changed.rowcount != 1:
            raise GuardStop("MODEL_BUDGET_LIMIT", f"{row.scope} 模型次数、Token 或运行时间额度不足。")
    session.add(PlanningAction(id=request_id, tenant_id=run.tenant_id, project_id=run.project_id,
        run_id=run.id, kind="model", tokens=tokens, detail={"request_seconds": deadline}))


async def settle_model(session, run, request_id, usage=None, *, seconds=0, failed=False):
    action = await session.get(PlanningAction, request_id, with_for_update=True)
    if not action or action.run_id != run.id or action.status != "reserved":
        return
    usage = usage if isinstance(usage, dict) else {}
    incoming, outgoing = usage.get("input_tokens", usage.get("prompt_tokens")), usage.get("output_tokens", usage.get("completion_tokens"))
    valid = all(isinstance(n, int) and not isinstance(n, bool) and n >= 0 for n in (incoming, outgoing))
    actual = incoming + outgoing if valid else action.tokens
    for row in await scopes(session, run):
        await session.execute(update(PlanningBudget).where(PlanningBudget.id == row.id).values(
            tokens_held=PlanningBudget.tokens_held + actual - action.tokens,
            tokens_actual=PlanningBudget.tokens_actual + (actual if valid else 0),
            active_seconds=PlanningBudget.active_seconds + max(0, seconds) - action.detail.get("request_seconds", 0))
            .execution_options(synchronize_session=False))
    action.status = "failed" if failed else "completed" if valid else "unsettled"
    action.detail = {**action.detail, "seconds": seconds, "usage_known": valid}


def gap_key(question):
    # Coarse fallback is deliberately conservative. Arbitrary paraphrases cannot
    # open unlimited identities. Fact keys are a server-owned vocabulary.
    text = question.text.lower() + " " + question.fact_key
    vocabulary = {
        "resource.availability": r"工时|投入|可用时间|可投入|每周|availability|resources_window",
        "business.owner": r"谁.*负责|负责人|审核.*人员|business_owner|business.owner",
        "product.version": r"产品版本|系统版本|product.version",
        "product.capability": r"支持|产品能力|适配|product.capability",
        "data.authorization": r"接口.*权限|接口.*授权|data.authorization",
        "data.mapping": r"字段|映射|data.mapping",
    }
    field = next((key for key, expression in vocabulary.items() if re.search(expression, text)), "unclassified")
    # Ambiguous questions share a conservative pool. The model cannot split
    # an identity by changing its text, role, ID or requirement list.
    return field


async def project_gaps(session, run):
    return list(await session.scalars(select(PlanningGap).where(PlanningGap.project_id == run.project_id)
        .order_by(PlanningGap.id)))


async def register_questions(session, run, planning, questions):
    result = []
    for question in questions:
        key = gap_key(question)
        gid = identifier(run.project_id, key)
        gap = await session.get(PlanningGap, gid)
        if gap is None:
            gap = PlanningGap(id=gid, tenant_id=run.tenant_id, project_id=run.project_id, fact_key=key,
                question=question.model_dump(mode="json"), aliases=[], status="open", requests=0,
                evidence_calls=0, no_progress=0, answer_hash="", last_checked_hash="", verification_refs=[])
            session.add(gap)
            await session.flush()
        gap.aliases = list(dict.fromkeys([*gap.aliases, question.id]))
        if gap.status == "pending_verification":
            gap.no_progress += 1
            gap.last_checked_hash = gap.answer_hash
        gap.status = "open"
        gap.question = question.model_dump(mode="json")
        planning.issue_bindings[question.id] = gap.id
        if gap.id not in {item.id for item in result}:
            result.append(gap)
    p = (await budget(session, run)).policy
    if any(g.no_progress >= p["no_progress"] for g in result):
        raise GuardStop("NO_PROGRESS", "连续补充仍未解决关键问题，已停止自动往返。")
    if any(g.requests >= p["gap_requests"] for g in result):
        raise GuardStop("CLARIFICATION_LIMIT", "同一问题的人工补充请求已达到上限。")
    return result


async def publish_questions(session, run, planning, questions):
    """Called once per complete analysis/review cycle, never on answer saves."""
    gaps = await register_questions(session, run, planning, questions)
    p = (await budget(session, run)).policy
    for gap in gaps:
        if gap.no_progress >= p["no_progress"]:
            raise GuardStop("NO_PROGRESS", "连续补充仍未解决关键问题，已停止自动往返。")
        if gap.requests >= p["gap_requests"]:
            raise GuardStop("CLARIFICATION_LIMIT", "同一问题的人工补充请求已达到上限。")
    rows = await scopes(session, run)
    if any(row.batches >= row.policy["batches"] for row in rows):
        raise GuardStop("CLARIFICATION_LIMIT", "本轮、项目或空间人工补充批次已达到上限。")
    async with session.begin_nested():
        for row in rows:
            changed = await session.execute(update(PlanningBudget).where(PlanningBudget.id == row.id,
                PlanningBudget.batches < row.policy["batches"])
                .values(batches=PlanningBudget.batches + 1).execution_options(synchronize_session=False))
            if changed.rowcount != 1:
                raise GuardStop("CLARIFICATION_LIMIT", "人工补充额度已被其他操作使用。")
    for gap in gaps:
        gap.requests += 1
    await append(session, run, "planning_clarification", {"gap_ids": [g.id for g in gaps],
        "questions": [q.model_dump(mode="json") for q in questions]})


async def save_answer(session, run, planning, question_id, text, ref):
    gid = planning.issue_bindings.get(question_id)
    gap = await session.get(PlanningGap, gid) if gid else None
    if not gap:
        raise HTTPException(409, "问题缺少稳定登记，不能自动继续")
    value_hash = checksum(re.sub(r"\s+", "", text))
    gap.answer_hash = value_hash
    gap.status = "pending_verification"
    gap.verification_refs = list(dict.fromkeys([*gap.verification_refs, ref]))


async def register_review_issues(session, run, planning, review):
    for issue in review.issues:
        key = "review:" + checksum([issue.target, issue.requirement_ids, issue.detail])
        gid = identifier(run.project_id, key)
        row = await session.get(PlanningGap, gid)
        if not row:
            row = PlanningGap(id=gid, tenant_id=run.tenant_id, project_id=run.project_id, fact_key=key,
                question={"kind": "review", "target": issue.target, "text": issue.detail,
                    "plan_hash": planning.plan_hash, "verdict": review.verdict}, aliases=[], status="open",
                requests=0, evidence_calls=0, no_progress=0, answer_hash="", verification_refs=[])
            session.add(row)
        else:
            row.status = "open"
        planning.issue_bindings[gid] = gid


async def apply_resolutions(session, run, planning, review, known):
    for resolution in review.resolutions:
        row = await session.get(PlanningGap, resolution.issue_id)
        if not row or row.project_id != run.project_id or row.id not in planning.issue_bindings.values() or not set(resolution.evidence_ids) <= known:
            raise HTTPException(422, "复核解决记录引用了无效问题或证据")
        if row.fact_key.startswith("review:"):
            if row.question.get("plan_hash") == planning.plan_hash:
                raise HTTPException(422, "计划未变化，不能仅凭改口解除旧复核问题")
        elif row.status != "pending_verification" or not set(resolution.evidence_ids) & set(row.verification_refs):
            raise HTTPException(422, "关键问题必须有本轮补充证据并经过独立核验")
        row.status = "resolved"
        row.no_progress = 0
        row.verification_refs = list(dict.fromkeys([*row.verification_refs, *resolution.evidence_ids]))
        await append(session, run, "planning_resolution", resolution.model_dump(mode="json"))


def risk(code, subject, detail, *, warning=False, origin="rule", refs=()):
    return RiskItem(id=identifier(code, subject), rule_code=code, subject_id=subject, detail=detail,
        severity="warning" if warning else "blocker", origin=origin, evidence_refs=list(refs))


async def risk_report(session, run, planning, source, rule_issues):
    blockers = [risk(issue.rule_code or "PLAN_RULE", checksum(issue.model_dump()), issue.detail) for issue in rule_issues]
    warnings = []
    if planning.plan:
        warnings.extend(risk("MODEL_PLAN_RISK", checksum(text), text, warning=True, origin="model",
            refs=[planning.plan_snapshot_id] if planning.plan_snapshot_id else []) for text in planning.plan.risks)
    for role, analysis in planning.analyses.items():
        for finding in analysis.findings:
            if finding.basis in {"unknown", "assumption"}:
                warnings.append(risk("UNVERIFIED_FACT", role + checksum(finding.text), finding.text,
                    warning=True, refs=[planning.analysis_refs[role]] if role in planning.analysis_refs else []))
    if planning.mode == "demo":
        warnings.append(risk("DEMO_MODE", run.id, "本轮为离线模板，专业结论与估算仍需人工核实。", warning=True))
    missing_roles = set(planning.routing.roles if planning.routing else ["business", "resources"]) - planning.analyses.keys()
    if missing_roles:
        blockers.append(risk("ANALYSIS_MISSING", run.id, "缺少必需专业分析：" + "、".join(sorted(missing_roles))))
    for gap in await project_gaps(session, run):
        if run.status != "succeeded" and gap.id in planning.issue_bindings.values() and gap.status not in {"resolved", "superseded"}:
            blockers.append(risk("REVIEW_UNRESOLVED" if gap.fact_key.startswith("review:") else "EVIDENCE_MISSING",
                gap.id, gap.question["text"], origin="model", refs=gap.verification_refs))
    report = RiskReport(rule_version=VERSION, input_hash=planning.input_hash, plan_hash=planning.plan_hash,
        blockers=sorted(blockers, key=lambda r: r.id), warnings=sorted(warnings, key=lambda r: r.id))
    report.report_hash = checksum(report.model_dump(exclude={"report_hash"}))
    return report


def merge_review(raw, rule_issues, report):
    issues = list(raw.issues)
    seen = {checksum(i.model_dump()) for i in issues}
    for item in rule_issues:
        if checksum(item.model_dump()) not in seen:
            issues.append(item)
            seen.add(checksum(item.model_dump()))
    verdict = raw.verdict
    if verdict == "pass" and report.blockers:
        verdict = "blocked" if any(r.rule_code in {"EVIDENCE_MISSING", "REVIEW_UNRESOLVED"} for r in report.blockers) else "revise"
    reason = raw.reason
    if rule_issues:
        reason += "；程序检查：" + "；".join(i.detail for i in rule_issues)
    if report.blockers and verdict != "pass":
        reason += "；仍待处理：" + "；".join(r.detail for r in report.blockers)
    return EffectiveReview(verdict=verdict, reason=reason, issues=issues, questions=raw.questions,
        resolutions=raw.resolutions)


def stop_record(planning, cause, reason, next_step, *, resumable=False):
    category = {"GOAL_REACHED": "goal_reached", "HUMAN_CONFIRMATION": "human_confirmation",
        "EVIDENCE_MISSING": "evidence_missing", "TOOL_FAILED": "tool_failed", "CANCELLED": "cancelled"}.get(cause,
        "limit_reached" if cause in {"LIMIT_REACHED", "MODEL_BUDGET_LIMIT", "ACTIVE_TIME_LIMIT", "EVIDENCE_CALL_LIMIT", "CLARIFICATION_LIMIT", "NO_PROGRESS", "NO_NEW_EVIDENCE", "LEGACY_USAGE_UNKNOWN"} else "safety_rule")
    planning.stop = StopRecord(cause=cause, category=category, reason=reason, next_step=next_step,
        completed=list(planning.analyses), missing=[q.text for q in planning.questions],
        resume_allowed=resumable, input_hash=planning.input_hash, plan_hash=planning.plan_hash)
    return planning.stop


async def public_control(session, run, planning):
    row = await session.get(PlanningBudget, run.id, populate_existing=True)
    gaps = [g for g in await project_gaps(session, run) if g.id in planning.issue_bindings.values()]
    inherited = list(await session.scalars(select(PlanningBudget).where(PlanningBudget.id.in_(
        [identifier("project", run.project_id), identifier("tenant", run.tenant_id)]))))
    from backend.run_snapshots import RunSnapshot
    latest = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run.id,
        RunSnapshot.kind == "planning_evidence").order_by(RunSnapshot.sequence.desc()).limit(1))
    last_evidence = None
    if latest:
        from backend.run_snapshots import verify
        verify(latest, run)
        value = latest.payload
        last_evidence = {"id": latest.id, "gap_id": value["gap_id"], "tool": value["tool"],
            "status": value["result"].get("status", "retrieved"), "reason": value["result"].get("reason", ""),
            "results": value["result"].get("results", [])}
    return {"rule_version": VERSION, "usage_known": row is not None,
        "last_evidence": last_evidence,
        "official_catalog": {key: {"name": value.get("name", key), "topics": list(value.get("topics", {})),
            "versions": value.get("versions", [])} for key, value in get_settings().official_products.items()}
            if get_settings().official_web_enabled else {},
        "scope_limits": [{"scope": r.scope, "usage_known": r.policy.get("usage_known", False),
            "model_calls": r.model_calls, "model_limit": r.policy["model_calls"],
            "tokens_held": r.tokens_held, "token_limit": r.policy["tokens"]} for r in inherited],
        "policy": row.policy if row else {}, "usage": {key: getattr(row, key) for key in (
            "model_calls", "evidence_calls", "batches", "tokens_held", "tokens_actual", "active_seconds")} if row else {},
        "stop": planning.stop.model_dump() if planning.stop else None,
        "gaps": [{"id": g.id, "question": g.question["text"], "status": g.status, "requests": g.requests,
            "evidence_calls": g.evidence_calls, "no_progress": g.no_progress, "aliases": g.aliases} for g in gaps]}


async def reserve_evidence(session, run, gap_id, request_id):
    row = await require_capacity(session, run)
    gap = await session.get(PlanningGap, gap_id, with_for_update=True)
    if not gap or gap.project_id != run.project_id or gap.status in {"resolved", "superseded"}:
        raise HTTPException(409, "补证必须绑定当前项目未解决的问题")
    rows = await scopes(session, run)
    deadline = row.policy["request_seconds"]
    if any(item.evidence_calls >= item.policy["evidence_calls"] for item in rows) or gap.evidence_calls >= row.policy["gap_evidence_calls"]:
        raise GuardStop("EVIDENCE_CALL_LIMIT", "自动补证额度已达上限，请人工补充。")
    for item in rows:
        changed = await session.execute(update(PlanningBudget).where(PlanningBudget.id == item.id,
            PlanningBudget.active_seconds + deadline <= item.policy["active_seconds"],
            PlanningBudget.evidence_calls < item.policy["evidence_calls"])
            .values(evidence_calls=PlanningBudget.evidence_calls + 1, active_seconds=PlanningBudget.active_seconds + deadline)
            .execution_options(synchronize_session=False))
        if changed.rowcount != 1:
            raise GuardStop("EVIDENCE_CALL_LIMIT", "补证次数或自动运行时间不足。")
    changed = await session.execute(update(PlanningGap).where(PlanningGap.id == gap.id,
        PlanningGap.evidence_calls < row.policy["gap_evidence_calls"])
        .values(evidence_calls=PlanningGap.evidence_calls + 1).execution_options(synchronize_session=False))
    if changed.rowcount != 1:
        raise GuardStop("EVIDENCE_CALL_LIMIT", "同一缺口自动补证已达上限，请人工补充。")
    session.add(PlanningAction(id=request_id, tenant_id=run.tenant_id, project_id=run.project_id,
        run_id=run.id, gap_id=gap.id, kind="evidence", detail={"request_seconds": deadline}))


async def check_legacy(session, run, planning):
    if planning.governance_version != VERSION:
        raise GuardStop("LEGACY_USAGE_UNKNOWN", "历史运行缺少完整额度记录，自动执行已停止。")
    await require_capacity(session, run)


async def require_resume(session, run, planning):
    try:
        await check_legacy(session, run, planning)
        if planning.stop and planning.stop.cause in {"NO_PROGRESS", "CLARIFICATION_LIMIT"}:
            gaps = [g for g in await project_gaps(session, run) if g.status not in {"resolved", "superseded"} and not g.fact_key.startswith("review:")]
            if gaps and not any(g.status == "pending_verification" and g.answer_hash != g.last_checked_hash for g in gaps):
                raise GuardStop("NO_NEW_EVIDENCE", "没有新的补充内容或核验依据，自动调用继续停止。")
    except GuardStop as exc:
        raise HTTPException(409, {"code": exc.code, "reason": str(exc), "next_step": exc.next_step}) from exc


async def journal_stop(session, run, planning):
    if not planning.stop:
        return
    from backend.run_snapshots import RunSnapshot
    value = planning.stop.model_dump(mode="json")
    previous = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run.id,
        RunSnapshot.kind == "planning_stop").order_by(RunSnapshot.sequence.desc()).limit(1))
    if not previous or previous.payload != value:
        await append(session, run, "planning_stop", value)
