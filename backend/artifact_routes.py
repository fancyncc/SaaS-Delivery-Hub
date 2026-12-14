import html
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from backend.access import accessible_project_or_404, require_project_permission
from backend.artifacts import artifact_visible
from backend.db import get_session
from backend.models import ProjectArtifact
from backend.security import Principal, current_principal

router = APIRouter(prefix="/api", tags=["plan artifacts"])


@router.get("/artifacts/{artifact_id}")
async def download_artifact(artifact_id: UUID, preview: bool = False, format: Literal["markdown", "json"] = "markdown",
    user: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)):
    item = await session.get(ProjectArtifact, str(artifact_id))
    if item is None:
        raise HTTPException(404, "计划交付物不存在")
    project = await accessible_project_or_404(session, item.project_id, user)
    await require_project_permission(session, project, user, "artifact.view")
    if not await artifact_visible(session, item):
        raise HTTPException(409, "计划交付物或其引用资料不可用")
    from backend.storage import read
    content = await read(item)
    if format == "json":
        from backend.models import AgentRun
        run = await session.get(AgentRun, item.run_id)
        report = (run.state.get("planning") or {}).get("risk_report") if run else None
        return JSONResponse({"id": item.id, "project_id": item.project_id, "run_id": item.run_id,
            "kind": item.kind, "title": item.title, "version": item.version, "checksum": item.checksum,
            "risk_report": report, "content": content},
            headers={"Content-Disposition": f'attachment; filename="{item.kind}-v{item.version}.json"'})
    if preview:
        return HTMLResponse("<!doctype html><meta charset=utf-8><title>计划预览</title><pre style='white-space:pre-wrap'>" + html.escape(content) + "</pre>",
            headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"})
    return Response(content, media_type="text/markdown", headers={"Content-Disposition": f'attachment; filename="{item.kind}-v{item.version}.md"'})
