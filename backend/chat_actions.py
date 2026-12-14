"""Signed, version-bound write proposals; confirmation reuses planning's guards."""
import hashlib
import hmac
import json
import time
from typing import Literal
from uuid import UUID, uuid4

from fastapi import BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from backend.access import accessible_project_or_404, require_project_permission
from backend.chat_routes import customer, owned, require_unarchived, router
from backend.config import get_settings
from backend.db import get_session
from backend.project_planning.checks import source_manifest
from backend.run_snapshots import checksum


def signature(proposal):
    body = json.dumps(proposal, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hmac.new(get_settings().jwt_secret.encode(), body.encode(), hashlib.sha256).hexdigest()


async def fingerprint(session, project):
    from sqlalchemy import select

    from backend.models import ProjectDocument
    document = await session.scalar(select(ProjectDocument).where(ProjectDocument.project_id == project.id))
    return checksum([project.id, project.version, project.requirements_text,
        document.content if document else {}, await source_manifest(session, project)])


async def proposal(session, row, user, question):
    if not row.project_id:
        return {"answer": "这项请求需要进入七 Agent 计划编制。请先新建对话并绑定要编制计划的项目。",
            "citations": [], "mode": "workflow", "stop_reason": "PROJECT_REQUIRED"}
    project = await accessible_project_or_404(session, row.project_id, user)
    await require_project_permission(session, project, user, "run.start")
    value = {"id": str(uuid4()), "kind": "start_planning", "tenant_id": user.tenant_id,
        "user_id": user.user_id, "conversation_id": row.id, "conversation_version": row.version + 1,
        "project_id": project.id, "project_version": project.version,
        "input_hash": await fingerprint(session, project), "question": question,
        "expires_at": int(time.time()) + 900}
    action = {"proposal": value, "token": signature(value), "label": "确认启动七 Agent 计划编制",
        "project_name": project.name, "impact": "读取当前项目资料并调用规划模型，消耗项目与空间预算；计划仍需独立复核和人工确认。"}
    return {"answer": f"已将请求路由到「{project.name}」的七 Agent 计划编制。请核对下方操作范围并确认启动。",
        "citations": [], "mode": "workflow", "action": action, "stop_reason": "WRITE_CONFIRMATION_REQUIRED"}


class PlanningProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    kind: Literal["start_planning"]
    tenant_id: UUID
    user_id: UUID
    conversation_id: UUID
    conversation_version: int = Field(ge=1)
    project_id: UUID
    project_version: int = Field(ge=1)
    input_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    question: str = Field(min_length=1, max_length=4000)
    expires_at: int


class ActionConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    proposal: PlanningProposal
    token: str = Field(min_length=64, max_length=64)


@router.post("/conversations/{identifier}/actions/confirm")
async def confirm_action(identifier: UUID, payload: ActionConfirmation, request: Request, background_tasks: BackgroundTasks,
                         user=Depends(customer), session=Depends(get_session)):
    row = await owned(session, identifier, user, hydrate_history=False)
    require_unarchived(row)
    value = payload.proposal.model_dump(mode="json")
    if (not hmac.compare_digest(signature(value), payload.token) or value.get("kind") != "start_planning"
            or value.get("conversation_id") != row.id or value.get("project_id") != row.project_id
            or value.get("tenant_id") != user.tenant_id or value.get("user_id") != user.user_id):
        raise HTTPException(403, "操作确认与当前身份或范围不一致")
    if value.get("expires_at", 0) < time.time():
        raise HTTPException(409, "操作卡已过期，请重新提交规划请求")
    if value.get("conversation_version") != row.version:
        raise HTTPException(409, "对话已变化，请重新核对操作范围")
    project = await accessible_project_or_404(session, row.project_id, user)
    await require_project_permission(session, project, user, "run.start")
    from backend.project_planning.routes import replay, start
    from backend.project_planning.schemas import Start
    args = Start(expected_project_version=value["project_version"], feedback=value["question"])
    old = await replay(session, user, "start", UUID(project.id), value["id"], args)
    if old:
        from backend.project_planning.routes import context
        await context(session, old["data"]["id"], user)
        return {"data": {"run_id": old["data"]["id"], "url": f"/app/runs/{old['data']['id']}"}}
    if await fingerprint(session, project) != value["input_hash"]:
        raise HTTPException(409, "项目资料已变化，请重新生成操作卡")
    from backend.agent_audit import audited_call
    from backend.retrieval_trace_store import traced_request
    async with traced_request(user, value["question"], scope={"entrypoint": "chat_action",
            "conversation_id": row.id, "project_ids": [row.project_id]}) as recorder:
        async def execute():
            return await start(UUID(project.id), args, request, background_tasks, user, value["id"], session)
        response = await audited_call(user, "start_planning", {"project_id": project.id,
            "expected_project_version": value["project_version"], "action_id": value["id"], "confirmed_by": user.user_id}, execute)
        result = {"run_id": response["data"]["id"], "url": f"/app/runs/{response['data']['id']}"}
        if recorder:
            recorder.metadata(stop_reason="WORKFLOW_DISPATCHED")
            result["trace_id"] = recorder.trace_id
    return {"data": result}
