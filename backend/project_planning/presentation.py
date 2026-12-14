"""Authorized, business-readable projections; never expose model request journals."""
from fastapi import HTTPException
from sqlalchemy import select

from backend.config import get_settings
from backend.models import User
from backend.project_planning import checks
from backend.project_planning.schemas import ROLE_NAMES
from backend.run_snapshots import RunSnapshot, verify


def summary(run):
    planning = run.state.get("planning", {})
    questions = len(planning.get("questions", []))
    phase = planning.get("phase", "route")
    if run.status == "preparing_materials" and questions:
        label, pane = f"待补充 {questions} 项资料", "analysis"
    elif run.status == "preparing_materials" and planning.get("awaiting_resume"):
        label, pane = "资料已补齐，等待继续", "analysis"
    elif run.status == "preparing_materials" and phase == "confirm":
        label, pane = "复核通过，待提交确认", "plan"
    elif run.status == "waiting_approval":
        label, pane = "等待人工确认", "review"
    elif run.status == "succeeded":
        label, pane = "计划已确认并交付", "versions"
    else:
        label = {"pending": "等待开始编制", "running": {
            "route": "正在确定分析分工", "analyze": "正在开展专业分析",
            "draft": "正在编制或修订计划", "review": "正在独立复核计划",
        }.get(phase, "计划编制中"), "blocked": "计划编制已阻塞", "failed": "本轮编制失败",
            "cancelled": "本轮编制已取消"}.get(run.status, "查看计划进度")
        pane = "overview"
    return {"label": label, "view": pane, "phase": phase, "question_count": questions,
        "awaiting_resume": planning.get("awaiting_resume", False), "revision": planning.get("revision", 1)}


KINDS = ("planning_materials", "input", "planning_setup", "planning_role", "planning_answers", "planning_continue",
    "planning_plan", "planning_review", "planning_confirmation", "planning_delivery", "planning_feedback", "planning_blocked",
    "planning_clarification", "planning_resolution", "planning_manual_resolution", "planning_budget_adjustment", "planning_evidence",
    "planning_usage_reconciliation", "planning_stop", "planning_revision_intent")


async def journal(session, run):
    rows = list(await session.scalars(select(RunSnapshot).where(RunSnapshot.run_id == run.id,
        RunSnapshot.tenant_id == run.tenant_id, RunSnapshot.kind.in_(KINDS)).order_by(RunSnapshot.sequence)))
    for row in rows:
        verify(row, run)
    return rows


async def workspace(session, run, project):
    from backend.project_planning.service import source_context

    state = checks.state_for(run)
    source = await source_context(session, run, state)
    documents = await checks.sources(session, run)
    rows = await journal(session, run)
    evidence = [{"id": source["input_id"], "kind": "input", "title": "本轮项目需求与文书", "version": None}]
    evidence += [{"id": doc.id, "kind": "document", "title": doc.title, "version": doc.version} for doc in documents]
    plans = {row.content_hash: row.payload["revision"] for row in rows if row.kind == "planning_plan"}
    events, reviews, questions, confirmations = [], [], {}, []
    for row in rows:
        value = row.payload
        kind, role = row.kind, value.get("role", "")
        title, detail = "", ""
        if kind == "planning_materials":
            title, detail = "已分批读取项目资料与规划内容", "本批分析已保存；全部原始资料、分析和方案记录均保留。"
            evidence.append({"id": row.id, "kind": "material_analysis", "title": f"项目资料分批分析（{len(value['document_ids'])} 份）" if value["document_ids"] else "规划上下文分批分析", "version": None})
        elif kind == "input":
            title, detail = "已固定本轮项目输入", "后续分析依据本轮材料与补充记录。"
        elif kind == "planning_role" and role not in {"planner", "reviewer"}:
            result = value.get("result", {})
            title = ROLE_NAMES.get(role, "专业") + ("调用失败" if value.get("status") == "failed" else "已完成本次分析")
            detail = result.get("reason", result.get("summary", "请检查角色记录后处理。"))
            if role in {"business", "product", "data", "resources"}:
                evidence.append({"id": row.id, "kind": "analysis", "title": ROLE_NAMES[role] + "分析记录", "version": None})
                for q in result.get("questions", []):
                    questions[q["id"]] = q
        elif kind == "planning_answers":
            title, detail = "用户已提交补充信息", f"保存 {len(value['answers'])} 项说明；提交不自动恢复编制。"
            evidence.append({"id": row.id, "kind": "answer", "title": "项目补充说明", "version": None})
            for q in value.get("questions", []):
                questions[q["id"]] = q
        elif kind == "planning_continue":
            title, detail = "用户已继续执行 Agent", "重新分析受影响的专业领域，保留其他有效结果。"
        elif kind == "planning_plan":
            title, detail = f"已保存方案 v{value['revision']}", value["plan"]["title"]
        elif kind == "planning_review":
            result = value["result"]
            verdict = {"pass": "通过", "revise": "需修订", "clarify": "需补充资料", "blocked": "不可继续"}[result["verdict"]]
            revision = plans.get(value["plan_hash"])
            title, detail = f"独立复核：{verdict}", result["reason"]
            reviews.append({"id": row.id, "revision": revision, "plan_hash": value["plan_hash"],
                "created_at": row.created_at.isoformat(), "result": result})
            for q in result.get("questions", []):
                questions[q["id"]] = q
        elif kind == "planning_confirmation":
            title = "人工已确认计划" if value["decision"] == "approved" else "人工已退回计划"
            detail = value.get("comment", "")
            confirmations.append({"id": row.id, "actor_id": value["actor_id"], "decision": value["decision"],
                "comment": detail, "created_at": row.created_at.isoformat(), "revision": plans.get(value["plan_hash"])})
        elif kind == "planning_delivery":
            title, detail = "已交付确认后的实施计划", "具体实施与实际成果验收由项目人员负责。"
        elif kind == "planning_feedback":
            title, detail = "已收到计划修改要求", value["content"]
        elif kind == "planning_revision_intent":
            title, detail = "实施计划 Agent 已理解修改意见", value["summary"]
            for q in value.get("questions", []):
                questions[q["id"]] = q
        elif kind == "planning_blocked":
            title, detail = "本轮编制已暂停", value["reason"]
        elif kind == "planning_clarification":
            title, detail = "已登记补充请求", f"本批涉及 {len(value['gap_ids'])} 项事实缺口；分次保存不增加轮次。"
        elif kind in {"planning_resolution", "planning_manual_resolution"}:
            title, detail = "已保存问题核验依据", value["reason"]
        elif kind == "planning_budget_adjustment":
            title, detail = "管理员已追加本轮额度", value["reason"]
        elif kind == "planning_usage_reconciliation":
            title, detail = "管理员已登记历史用量", value["reason"]
        elif kind == "planning_stop":
            title, detail = "已保存停止条件", value["reason"]
        elif kind == "planning_evidence":
            title, detail = "补证查询已记录", "补证材料仍需独立核验。"
            evidence.append({"id": row.id, "kind": "supplemental", "title": "补证查询材料", "version": None})
        if title:
            events.append({"id": row.id, "sequence": row.sequence, "kind": kind, "role": role,
                "title": title, "detail": detail, "created_at": row.created_at.isoformat(),
                "view": "analysis" if kind in {"planning_answers", "planning_continue", "planning_role"} else
                    "review" if kind in {"planning_review", "planning_confirmation"} else
                    "plan" if kind == "planning_plan" else "versions" if kind == "planning_delivery" else "overview"})
    actor_ids = {row["actor_id"] for row in confirmations}
    names = {row.id: row.display_name for row in await session.scalars(select(User).where(User.id.in_(actor_ids)))} if actor_ids else {}
    for confirmation in confirmations:
        confirmation["actor_name"] = names.get(confirmation.pop("actor_id")) or "历史项目成员"
    plan_records = []
    for row in rows:
        if row.kind != "planning_plan":
            continue
        matching = [review for review in reviews if review["plan_hash"] == row.content_hash]
        plan_records.append({"id": row.id, "revision": row.payload["revision"], "title": row.payload["plan"]["title"],
            "plan_hash": row.content_hash, "created_at": row.created_at.isoformat(),
            "review_verdict": matching[-1]["result"]["verdict"] if matching else None,
            "confirmed": any(c["revision"] == row.payload["revision"] and c["decision"] == "approved" for c in confirmations)})
    settings = get_settings()
    from backend.project_planning.governance_models import PlanningBudget
    quota = await session.get(PlanningBudget, run.id)
    return {"run_id": run.id, "version": run.version, "requirements": source["requirement_items"],
        "members": source["members"], "evidence": evidence, "events": events, "reviews": reviews,
        "confirmations": confirmations, "plans": plan_records, "saved_answers": [{"id": identifier, "text": text,
            "question": questions.get(identifier, {}).get("text", "项目补充说明"),
            "role": questions.get(identifier, {}).get("role", "")} for identifier, text in state.planning.answers.items()],
        "budget": {"limit": quota.policy["tokens"] if quota else settings.agent_token_budget,
            "limit_basis": "本轮冻结及授权追加额度" if quota else "历史记录未冻结，不能据此自动恢复",
            "actual": state.agent.tokens_actual, "reserved": state.agent.tokens_reserved,
            "rounds": state.planning.rounds, "max_rounds": state.planning.max_rounds,
            "repair_count": state.planning.repair_count, "max_repairs": state.planning.max_repairs}}


async def evidence_detail(session, run, identifier):
    for doc in await checks.sources(session, run):
        if doc.id == identifier:
            return {"id": doc.id, "title": doc.title, "version": doc.version, "kind": "document", "body": doc.body}
    row = await session.get(RunSnapshot, identifier)
    if not row or row.run_id != run.id or row.tenant_id != run.tenant_id:
        raise HTTPException(404, "证据不存在或不属于本轮计划")
    verify(row, run)
    value = row.payload
    if row.kind == "planning_materials":
        current = {d.id: d.title for d in await checks.sources(session, run)}
        if not set(row.payload["document_ids"]) <= current.keys():
            raise HTTPException(409, "资料分析的原始来源已变化")
        title = "项目资料分批分析"
        body = row.payload["text"] + "\n\n原始资料：\n" + "\n".join(current[i] for i in row.payload["document_ids"])
    elif row.kind == "input":
        content = (value.get("document") or {}).get("content", {})
        body = value["requirements_text"] + "\n\n" + "\n".join(f"{label}：{content[key]}" for key, label in
            (("migration_scope", "数据迁移范围"), ("acceptance_criteria", "验收要求"), ("notes", "约束与备注")) if content.get(key))
        title = "本轮项目需求与文书"
    elif row.kind == "planning_answers":
        labels = {q["id"]: q["text"] for q in value.get("questions", [])}
        body = "\n\n".join(labels.get(key, "项目补充说明") + "\n" + text for key, text in value["answers"].items())
        title = "项目补充说明"
    elif row.kind == "planning_evidence":
        title = "补证查询材料"
        body = "\n\n".join(source.get("title", "资料") + "\n" + source.get("text", "") for source in value["result"].get("sources", []))
    elif row.kind == "planning_role" and value["role"] in {"business", "product", "data", "resources"}:
        result = value["result"]
        title = ROLE_NAMES[value["role"]] + "分析记录"
        body = result.get("summary", "本次调用未形成有效分析。") + "\n\n" + "\n".join(f["text"] for f in result.get("findings", []))
    else:
        raise HTTPException(404, "该记录不属于可展示的业务证据")
    return {"id": row.id, "title": title, "version": None, "kind": row.kind, "body": body}
