from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.access import (
    accessible_project_filter,
    accessible_project_or_404,
    project_access,
    require_project_permission,
)
from backend.audit import audit_event
from backend.config import get_settings
from backend.db import get_session
from backend.file_storage import file_write_guard
from backend.knowledge import index_document
from backend.models import KnowledgeDocument, Project, ProjectTask, ProjectTaskDocument, User
from backend.resource_limits import retrieval_budget, upload_budget
from backend.security import Principal, current_principal, require_company_admin

router = APIRouter(prefix="/api/knowledge", tags=["knowledge"])
from backend.retrieval_trace_routes import router as trace_router

router.include_router(trace_router)


async def authorize_submission(session, project_id, user, task_id=None):
    task = None
    if project_id:
        project = await accessible_project_or_404(session, str(project_id), user)
        await require_project_permission(session, project, user, "project.document.submit")
        if user.session_context != "customer":
            raise HTTPException(403, "只允许项目成员提交")
        if project.lifecycle_status in {"completed", "archived", "cancelled"}:
            raise HTTPException(409, "项目已结束，文档以只读方式保留")
        if task_id:
            task = await session.scalar(
                select(ProjectTask).where(
                    ProjectTask.id == str(task_id), ProjectTask.project_id == project.id
                ).with_for_update()
            )
            if not task:
                raise HTTPException(404, "任务不存在")
            if task.status in {"pending_review", "done"}:
                raise HTTPException(409, "审批中或已通过的任务不能追加文档")
    else:
        if task_id:
            raise HTTPException(422, "任务文档必须指定项目")
        await require_company_admin(user)
    return task


def visible_documents(user):
    visible = select(Project.id).where(
        accessible_project_filter(user), Project.deleted_at.is_(None)
    )
    return or_(
        (KnowledgeDocument.tenant_id == user.tenant_id) & KnowledgeDocument.project_id.is_(None),
        KnowledgeDocument.project_id.in_(visible),
    )


class RagInspectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=4000)
    project_id: UUID | None = None
    evidence_budget: Literal[600, 1200, 1800] = 1200


@router.post("/inspect", dependencies=[Depends(retrieval_budget)])
async def inspect_rag(
    payload: RagInspectRequest,
    user: Principal = Depends(current_principal),
    session: AsyncSession = Depends(get_session),
):
    from backend.knowledge_retrieval import inspect, needs_retrieval
    result: dict[str, Any]

    question = payload.question.strip()
    if not question:
        raise HTTPException(422, "请输入问题")
    if payload.project_id:
        await accessible_project_or_404(session, str(payload.project_id), user)
        project_ids = [str(payload.project_id)]
    else:
        project_ids = list(
            await session.scalars(
                select(Project.id).where(
                    accessible_project_filter(user), Project.deleted_at.is_(None)
                )
            )
        )
    try:
        needed = needs_retrieval(question)
        from backend.retrieval_trace_store import public_summary, traced_request
        async with traced_request(user, question, scope={"entrypoint": "knowledge_inspect",
                "project_ids": project_ids, "evidence_budget": payload.evidence_budget}) as recorder:
            result = (
                await inspect(session, user.tenant_id, question, project_ids, payload.evidence_budget)
                if needed
                else {"pipeline": "retrieval", "status": "not_needed", "retrieval_executed": False,
                      "chunks": [], "evidence_text": ""}
            )
            if not needed:
                from backend.retrieval_trace import record_stage
                record_stage("retrieval_skipped", status="skipped", parameters={"reason": "explicit_greeting_or_thanks"})
        if recorder:
            result.setdefault("diagnostics", {})["trace"] = await public_summary(session, user, recorder)
            result["trace_id"] = recorder.trace_id
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "知识检索服务暂不可用，请稍后重试") from None
    return {
        "data": {
            "question": question,
            "needs_rag": needed,
            "reason": "不确定时检索；证据完整性单独标注"
            if needed
            else "明确问候或致谢，无需知识库检索",
            "decision_mode": "rules",
            "retrieval_mode": get_settings().rag_mode,
            **result,
        }
    }


class KnowledgeUpload(BaseModel):
    project_id: UUID | None = None
    task_id: UUID | None = None
    title: str = Field(min_length=2, max_length=160)
    version: int = Field(ge=1)
    module: str = Field(min_length=2, max_length=60)
    source: str = Field(min_length=3, max_length=500)
    license: str = Field(min_length=3, max_length=500)
    body: str = Field(min_length=20, max_length=30000)


@router.post("/files", dependencies=[Depends(upload_budget), Depends(file_write_guard)])
async def upload_file(
    request: Request,
    file: UploadFile,
    title: str = Form(min_length=2, max_length=160),
    version: int = Form(ge=1),
    module: str = Form(min_length=2, max_length=60),
    license: str = Form(min_length=3, max_length=500),
    project_id: UUID | None = Form(None),
    task_id: UUID | None = Form(None),
    csv_header: bool | None = Form(None),
    csv_entity_key: str | None = Form(None, min_length=1, max_length=100),
    csv_entity_keys: str | None = Form(None, max_length=1000),
    xlsx_header_row: int | None = Form(None, ge=0, le=10000),
    user: Principal = Depends(current_principal),
    session: AsyncSession = Depends(get_session),
):
    from backend.document_formats import validate_binary
    from backend.document_options import validate_options
    from backend.document_parser import max_bytes, validate_filename
    from backend.knowledge_index import register
    from backend.models import Tenant

    name = (file.filename or "").replace("\\", "/").split("/")[-1][:200]
    suffix = validate_filename(name)
    options = validate_options(dict(csv_header=csv_header, csv_entity_key=csv_entity_key,
        csv_entity_keys=csv_entity_keys, xlsx_header_row=xlsx_header_row))
    if suffix == ".pdf" and not get_settings().rag_pdf_enabled:
        raise HTTPException(415, "PDF 上传暂未开放")
    if suffix in {".pptx", ".xlsx"} and not get_settings().rag_office_enabled:
        raise HTTPException(415, "Office 文件上传暂未开放")
    limit = max_bytes(suffix)
    raw = await file.read(limit + 1)
    if len(raw) > limit:
        raise HTTPException(413, f"文件不能超过 {limit // (1024 * 1024)} MiB")
    if not raw:
        raise HTTPException(422, "文件为空")
    validate_binary(suffix, raw)
    scope = str(project_id) if project_id else None
    task = await authorize_submission(session, scope, user, task_id)
    await session.execute(select(Tenant.id).where(Tenant.id == user.tenant_id).with_for_update())
    from backend.file_service import replay, request_hash, save_original
    from backend.knowledge_index_models import IndexedDocument
    signature = request_hash(raw, dict(kind="knowledge", title=title, version=version, module=module,
        license=license, project_id=scope, task_id=task_id, filename=name, options=options))
    upload_key = request.headers.get("Idempotency-Key")
    existing = await replay(session, user.tenant_id, user.user_id, upload_key, signature)
    if existing:
        source = await session.scalar(select(IndexedDocument).where(
            IndexedDocument.file_version_id == existing.id))
        if not source:
            raise HTTPException(409, "原上传记录已删除")
        return {"data": {"id": source.origin_id, "document_id": source.origin_id,
            "file_id": existing.file_id, "file_version_id": existing.id, "file_status": "available",
            "download_url": f"/api/files/{existing.file_id}/versions/{existing.id}/download",
            "parse_status": source.phase, "index_status": source.phase,
            "indexing_enabled": get_settings().retrieval_indexing_enabled, "warnings": [], "replayed": True}}
    previous = await session.scalar(
        select(KnowledgeDocument)
        .where(KnowledgeDocument.tenant_id == user.tenant_id, KnowledgeDocument.title == title)
        .order_by(KnowledgeDocument.version.desc())
    )
    if previous and (version <= previous.version or scope != previous.project_id):
        raise HTTPException(409, "版本必须递增，且同一标题须保持原项目范围")
    item = KnowledgeDocument(
        tenant_id=user.tenant_id,
        submitted_by=user.user_id,
        project_id=scope,
        title=title,
        version=version,
        module=module,
        source=name,
        license=license,
        body="",
        index_status="indexed_pending",
    )
    session.add(item)
    await session.flush()
    if task:
        task.version += 1
        session.add(
            ProjectTaskDocument(
                tenant_id=task.tenant_id,
                project_id=task.project_id,
                task_id=task.id,
                document_id=item.id,
                submitted_by=user.user_id,
            )
        )
    source = await register(session, item, name, raw, options)
    original = await save_original(session, tenant_id=user.tenant_id, user_id=user.user_id,
        origin_id=item.id, scope_kind="knowledge", filename=name, raw=raw, project_id=scope,
        file_id=source.lineage_id, version=version, idempotency_key=upload_key, signature=signature)
    if original:
        source.file_version_id, source.raw = original.id, b""

    session.add(
        audit_event(
            request,
            user,
            "knowledge.file_uploaded",
            item.id,
            {"filename": name, "version": version},
        )
    )
    await session.commit()
    return {
        "data": {
            "id": item.id,
            "document_id": item.id,
            "file_id": original.file_id if original else None,
            "file_version_id": original.id if original else None,
            "file_status": "available" if original else "database",
            "download_url": f"/api/files/{original.file_id}/versions/{original.id}/download" if original else None,
            "parse_status": source.phase,
            "index_status": source.phase,
            "indexing_enabled": get_settings().retrieval_indexing_enabled,
            "warnings": [],
            "message": "等待异步解析和索引；图片、公式或 OCR 内容以文档详情中的解析告警为准",
        }
    }


@router.get("")
async def list_documents(
    user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)
):
    from backend.knowledge_index import identity, index_state
    from backend.knowledge_index_models import IndexedDocument

    current_identity = identity()

    rows = (
        await session.scalars(
            select(KnowledgeDocument)
            .where(visible_documents(user))
            .order_by(KnowledgeDocument.created_at.desc())
        )
    ).all()
    indexed = {
        source.origin_id: source for source in await session.scalars(
            select(IndexedDocument).where(IndexedDocument.origin_id.in_([d.id for d in rows]))
        )
    } if rows else {}
    submitters = {user_id: name for user_id, name in (await session.execute(
        select(User.id, User.display_name).where(
            User.id.in_({d.submitted_by for d in rows if d.submitted_by})
        )
    )).all()}
    return {
        "data": [
            {
                "id": d.id,
                "project_id": d.project_id,
                "title": d.title,
                "version": d.version,
                "module": d.module,
                "source": d.source,
                "license": d.license,
                "active": d.active,
                "index_status": (f"indexed_{index_state(indexed[d.id], current_identity=current_identity)}" if d.id in indexed
                                 else "indexed_missing_original" if d.source.lower().endswith((".pdf", ".pptx", ".xlsx"))
                                 else "indexed_unsupported" if d.source.lower().endswith((".doc", ".ppt", ".xls"))
                                 else "indexed_pending"),
                "index_error": (indexed[d.id].error if d.id in indexed
                                else "原始文件未保存，请重新上传" if d.source.lower().endswith((".pdf", ".pptx", ".xlsx"))
                                else "当前文件格式不支持索引" if d.source.lower().endswith((".doc", ".ppt", ".xls"))
                                else ""),
                "latest_version": indexed[d.id].latest_version if d.id in indexed else str(d.version),
                "text_version": indexed[d.id].text_version if d.id in indexed else "",
                "vector_version": indexed[d.id].vector_version if d.id in indexed else "",
                "index_version": d.index_version,
                "submitted_by": d.submitted_by,
                "submitter_name": submitters.get(d.submitted_by) if d.submitted_by else None,
                "created_at": d.created_at,
            }
            for d in rows
        ]
    }


@router.post("", dependencies=[Depends(upload_budget)])
async def upload_document(
    payload: KnowledgeUpload,
    request: Request,
    user: Principal = Depends(current_principal),
    session: AsyncSession = Depends(get_session),
):
    task = await authorize_submission(session, payload.project_id, user, payload.task_id)
    # Tenant row serializes concurrent version publication.
    from backend.models import Tenant

    await session.execute(select(Tenant.id).where(Tenant.id == user.tenant_id).with_for_update())
    previous = await session.scalar(
        select(KnowledgeDocument)
        .where(
            KnowledgeDocument.tenant_id == user.tenant_id, KnowledgeDocument.title == payload.title
        )
        .order_by(KnowledgeDocument.version.desc())
    )
    if previous and payload.version <= previous.version:
        raise HTTPException(409, "知识版本必须递增")
    scope = str(payload.project_id) if payload.project_id else None
    if previous and previous.project_id != scope:
        raise HTTPException(
            409, "同一资料的新版本必须保持原项目范围；请使用不同标题发布其他范围的资料"
        )
    item = KnowledgeDocument(
        tenant_id=user.tenant_id,
        submitted_by=user.user_id,
        **payload.model_dump(exclude={"project_id", "task_id"}),
        project_id=scope,
    )
    session.add(item)
    await session.flush()
    if task:
        task.version += 1
        session.add(
            ProjectTaskDocument(
                tenant_id=task.tenant_id,
                project_id=task.project_id,
                task_id=task.id,
                document_id=item.id,
                submitted_by=user.user_id,
            )
        )
    from backend.knowledge_index import register

    await register(session, item)
    if get_settings().execution_mode == "inline" and get_settings().rag_mode == "mock":
        await index_document(session, item)
    elif get_settings().rag_mode == "real":
        from backend.retrieval_sources import sync_knowledge

        await sync_knowledge(session, item)
    session.add(
        audit_event(
            request,
            user,
            "knowledge.uploaded",
            item.id,
            {"title": item.title, "version": item.version},
        )
    )
    await session.commit()
    return {"data": {"id": item.id, "index_status": item.index_status}}


@router.get("/{document_id}")
async def read_document(
    document_id: UUID,
    user: Principal = Depends(current_principal),
    session: AsyncSession = Depends(get_session),
):
    item = await session.scalar(
        select(KnowledgeDocument).where(
            KnowledgeDocument.id == str(document_id), visible_documents(user)
        )
    )
    if item is None:
        raise HTTPException(404, "文档不存在或无权访问")
    from backend.knowledge_index import index_state
    from backend.knowledge_index_models import IndexedDocument

    indexed = await session.scalar(
        select(IndexedDocument).where(
            IndexedDocument.origin_id == item.id, IndexedDocument.tenant_id == item.tenant_id
        )
    )
    can_reindex = False
    state = index_state(indexed)
    if indexed and (state in {"failed", "stale"} or indexed.phase == "failed") and item.active and user.session_context == "customer":
        if item.project_id:
            project = await accessible_project_or_404(session, item.project_id, user)
            access = await project_access(session, project, user)
            can_reindex = "project.document.submit" in access["permissions"]
        else:
            can_reindex = user.company_role_code == "company_admin"
    from backend.file_service import version_for
    original = await version_for(session, indexed) if indexed and indexed.file_version_id else None
    return {
        "data": {
            "file_id": original.file_id if original else None,
            "file_version_id": original.id if original else None,
            "file_status": "available" if original else "database" if indexed and not (indexed.index_policy or {}).get("body_backed", False) else "text_only",
            "download_url": f"/api/files/{original.file_id}/versions/{original.id}/download" if original else None,
            "id": item.id,
            "project_id": item.project_id,
            "title": item.title,
            "body": item.body,
            "version": item.version,
            "module": item.module,
            "source": item.source,
            "license": item.license,
            "active": item.active,
            "can_reindex": can_reindex,
            "index_status": (f"indexed_{state}" if indexed else
                             "indexed_missing_original" if item.source.lower().endswith((".pdf", ".pptx", ".xlsx")) else
                             "indexed_unsupported" if item.source.lower().endswith((".doc", ".ppt", ".xls")) else
                             item.index_status),
            "index_error": (indexed.error if indexed else
                            "原始文件未保存，请重新上传" if item.source.lower().endswith((".pdf", ".pptx", ".xlsx")) else
                            item.index_error),
            "index": {
                "phase": state,
                "latest_version": indexed.latest_version,
                "text_version": indexed.text_version,
                "vector_version": indexed.vector_version,
                "error": indexed.error,
                "warnings": indexed.warnings,
                "filename": indexed.filename,
                "metrics": indexed.metrics,
            }
            if indexed
            else None,
        }
    }


@router.post("/{document_id}/reindex", dependencies=[Depends(upload_budget)])
async def reindex(
    document_id: UUID,
    request: Request,
    mode: Literal["retry", "rebuild"] = "retry",
    user: Principal = Depends(current_principal),
    session: AsyncSession = Depends(get_session),
):
    from backend.knowledge_index import register

    item = await session.scalar(
        select(KnowledgeDocument)
        .where(
            KnowledgeDocument.id == str(document_id),
            KnowledgeDocument.tenant_id == user.tenant_id,
            KnowledgeDocument.active.is_(True),
        )
        .with_for_update()
    )
    if not item:
        raise HTTPException(404, "资料不存在或已停用")
    if item.project_id:
        if user.session_context != "customer":
            raise HTTPException(403, "只允许项目成员重建索引")
        project = await accessible_project_or_404(session, item.project_id, user)
        await require_project_permission(session, project, user, "project.document.submit")
    else:
        await require_company_admin(user)
    if item.source.lower().endswith((".doc", ".ppt", ".xls")):
        raise HTTPException(415, "当前文件格式不支持索引，请转换后重新上传")
    if item.source.lower().endswith((".pdf", ".pptx", ".xlsx")):
        from backend.knowledge_index_models import IndexedDocument

        existing = await session.scalar(select(IndexedDocument).where(IndexedDocument.origin_id == item.id))
        if not existing:
            raise HTTPException(409, "原始文件未保存，请重新上传")
    source = await register(session, item)
    from backend.chunk_builds import retry_build
    await retry_build(session, source, rebuild=mode == "rebuild")
    source.phase = "pending"
    source.attempts = 0
    source.next_attempt = 0
    source.error = ""
    if item.index_status.startswith(("indexed_", "v3_")):
        item.index_status = "indexed_pending"
        item.index_error = ""
    session.add(audit_event(request, user, "knowledge.reindex_requested", item.id,
                            {"project_id": item.project_id, "mode": mode}))
    # Refresh the deterministic cache only in offline mode; it is not a second public pipeline.
    if get_settings().execution_mode == "inline" and get_settings().rag_mode == "mock" and item.body:
        await index_document(session, item)
    await session.commit()
    return {"data": {"id": item.id, "index_status": source.phase}}


@router.post("/{document_id}/deactivate")
async def deactivate(
    document_id: UUID,
    request: Request,
    user: Principal = Depends(require_company_admin),
    session: AsyncSession = Depends(get_session),
):
    item = await session.scalar(
        select(KnowledgeDocument).where(
            KnowledgeDocument.id == str(document_id), KnowledgeDocument.tenant_id == user.tenant_id
        )
    )
    if not item:
        raise HTTPException(404, "资料不存在")
    from backend.knowledge_index import deactivate_document

    await deactivate_document(session, item)
    session.add(audit_event(request, user, "knowledge.deactivated", item.id, {}))
    await session.commit()
    return {"data": {"id": item.id, "active": False}}
