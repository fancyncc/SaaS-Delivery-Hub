"""Atomic, sealed trace artifacts, independent of a caller's business transaction.

Deploy the configured directory on durable shared storage for multiple API workers.
No path is derived from a query, document name or other untrusted source text.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from contextlib import asynccontextmanager
from copy import deepcopy
from pathlib import Path
from uuid import UUID

from fastapi import HTTPException
from prometheus_client import Counter, Histogram
from sqlalchemy import select

from backend.config import get_settings
from backend.retrieval_trace import (
    TraceRecorder,
    TraceRun,
    canonical,
    current_trace,
    digest,
    trace_scope,
)

logger = logging.getLogger(__name__)
TRACE_RUNS = Counter("retrieval_trace_runs_total", "Finished retrieval ledgers", ("status", "complete"))
TRACE_STORAGE_FAILURES = Counter("retrieval_trace_storage_failures_total", "Ledger write failures", ("phase",))
TRACE_STORAGE_SECONDS = Histogram("retrieval_trace_storage_seconds", "Sealed ledger serialization and atomic persistence latency")
TRACE_ARTIFACT_BYTES = Histogram("retrieval_trace_artifact_bytes", "Serialized sealed ledger bytes",
    buckets=(10000, 100000, 500000, 1000000, 4000000, 8000000, 16000000, 64000000))


def directory(tenant_id, user_id):
    root = Path(get_settings().retrieval_trace_storage_root).resolve()
    return root / digest([tenant_id, user_id])


def trace_path(user, identifier):
    identifier = str(UUID(str(identifier)))
    return directory(user.tenant_id, user.user_id) / (identifier + ".json")


def write_artifact(user, data, *, running=False):
    path = trace_path(user, data["trace_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    if running:
        path = path.with_suffix(".running.json")
    payload = deepcopy(data)
    payload["storage"] = "durable" if not running else "checkpoint"
    payload["seal_hash"] = digest({k: v for k, v in payload.items() if k != "seal_hash"})
    envelope = {"tenant_id": user.tenant_id, "user_id": user.user_id, "payload": payload,
        "payload_hash": digest(payload), "expires_at": time.time() + get_settings().retrieval_trace_retention_days*86400}
    content = canonical(envelope)
    fd, temporary = tempfile.mkstemp(prefix=".trace-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        if running:
            os.replace(temporary, path)
        else:
            # Hard-link publication is atomic and refuses to overwrite a sealed run.
            os.link(temporary, path)
            path.with_suffix(".running.json").unlink(missing_ok=True)
            TRACE_ARTIFACT_BYTES.observe(len(content.encode()))
        return len(content.encode())
    finally:
        Path(temporary).unlink(missing_ok=True)


def read_artifact(user, identifier):
    path = trace_path(user, identifier)
    if not path.exists():
        path = path.with_suffix(".running.json")
    try:
        envelope = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise HTTPException(404, "检索轨迹不存在") from None
    except (OSError, ValueError):
        raise HTTPException(409, "检索轨迹无法读取") from None
    if not isinstance(envelope, dict):
        raise HTTPException(409, "检索轨迹契约校验失败")
    if envelope.get("tenant_id") != user.tenant_id or envelope.get("user_id") != user.user_id:
        raise HTTPException(404, "检索轨迹不存在")
    if not isinstance(envelope.get("expires_at"), (int, float)):
        raise HTTPException(409, "检索轨迹保留期信息无效")
    if envelope["expires_at"] <= time.time():
        raise HTTPException(410, "检索轨迹已过保留期")
    data = envelope.get("payload", {})
    if digest(data) != envelope.get("payload_hash"):
        raise HTTPException(409, "检索轨迹完整性校验失败")
    from pydantic import ValidationError
    try:
        TraceRun.model_validate(data)
    except ValidationError:
        raise HTTPException(409, "检索轨迹契约校验失败") from None
    if data["status"] == "running":
        data.pop("seal_hash", None)
        data["complete"] = False
        data["incomplete_reasons"].append("request_interrupted_or_still_running")
    return data


async def authorize_trace(session, user, data):
    """Fail closed for a revoked project, source document or private conversation."""
    from backend.access import accessible_project_filter, accessible_project_or_404
    from backend.knowledge_routes import visible_documents
    from backend.models import KnowledgeDocument, Project
    project_ids = set(data["scope"].get("project_ids", [])) | {
        row["project_id"] for row in data["snapshots"].values() if row.get("project_id")}
    if project_ids:
        visible = set(await session.scalars(select(Project.id).where(Project.id.in_(project_ids),
            accessible_project_filter(user), Project.deleted_at.is_(None))))
        if project_ids - visible:
            raise HTTPException(403, "部分历史项目已不可访问")
    conversation_id = data["scope"].get("conversation_id")
    if conversation_id:
        from backend.chat_routes import owned
        conversation = await owned(session, conversation_id, user)
        if conversation.project_id:
            await accessible_project_or_404(session, conversation.project_id, user)
        private_ids = {s["document_id"] for s in data["snapshots"].values()
            if s.get("source") in {"对话附件", "私有会话附件", "conversation"} and s.get("document_id")}
        if private_ids - {doc["id"] for doc in conversation.documents}:
            raise HTTPException(403, "历史会话附件已不可访问")
        from backend.chat_repositories import grants
        repositories = {s["repository_id"] for s in data["snapshots"].values() if s.get("kind") == "repository_source"}
        if repositories - grants(user, conversation.project_id).keys():
            raise HTTPException(403, "历史仓库来源已不可访问")
    from backend.access import require_project_permission
    artifact_projects = {s["project_id"] for s in data["snapshots"].values()
        if s.get("project_id") and s.get("source") in {"项目交付物", "artifact"}}
    for identifier in artifact_projects:
        project = await accessible_project_or_404(session, identifier, user)
        await require_project_permission(session, project, user, "artifact.view")
    memory_ids = {s["memory_id"] for s in data["snapshots"].values() if s.get("memory_id")}
    memory_ids.update(s["document_id"] for s in data["snapshots"].values()
        if s.get("source") == "project_memory" and s.get("document_id"))
    if memory_ids:
        from backend.project_memory import eligible
        allowed_memories = set()
        memory_projects = {s["project_id"] for s in data["snapshots"].values()
            if s.get("project_id") and (s.get("memory_id") or s.get("source") == "project_memory")}
        for project_id in memory_projects:
            project = await accessible_project_or_404(session, project_id, user)
            await require_project_permission(session, project, user, "memory.view")
            allowed_memories.update(row.id for row in await eligible(session, project_id, tenant_id=user.tenant_id))
        if memory_ids - allowed_memories:
            raise HTTPException(403, "部分历史项目知识已不可访问")
    origin_ids = {s["origin_id"] for s in data["snapshots"].values() if s.get("origin_id") and s.get("document_id")}
    origin_ids.update(s["document_id"] for s in data["snapshots"].values()
        if s.get("source") == "knowledge" and s.get("document_id"))
    if origin_ids:
        allowed = set(await session.scalars(select(KnowledgeDocument.id).where(
            KnowledgeDocument.id.in_(origin_ids), KnowledgeDocument.active.is_(True), visible_documents(user))))
        if origin_ids - allowed:
            raise HTTPException(403, "部分历史来源已不可访问，无法查看或回放这份轨迹")


async def public_summary(session, user, recorder):
    try:
        await authorize_trace(session, user, recorder.data)
        return recorder.summary()
    except HTTPException:
        # Observability cannot invalidate otherwise authorized retrieval results.
        return {"trace_id": recorder.trace_id, "trace_schema_version": recorder.data["trace_schema_version"],
            "complete": False, "status": recorder.data["status"], "storage": recorder.data["storage"],
            "incomplete_reasons": ["historical_sources_unavailable"], "stages": [], "candidates": {}, "manifests": []}


@asynccontextmanager
async def traced_request(user, question, *, scope=None):
    if current_trace() is not None or not get_settings().retrieval_trace_enabled:
        yield current_trace()
        return
    s = get_settings()
    recorder = TraceRecorder(question, scope=scope, max_events=s.retrieval_trace_max_events,
        max_bytes=s.retrieval_trace_max_bytes)
    from backend.retrieval_trace import code_fingerprint
    recorder.metadata(code_fingerprint=code_fingerprint())
    with trace_scope(recorder):
        try:
            await asyncio.to_thread(write_artifact, user, recorder.data, running=True)
        except (OSError, ValueError):
            recorder.incomplete("checkpoint_write_failed")
            TRACE_STORAGE_FAILURES.labels("checkpoint").inc()
        try:
            yield recorder
        except BaseException as exc:
            from backend.agent_errors import failure
            info = failure(exc)
            recorder.metadata(stop_reason=info["code"], failure=info)
            recorder.finish("cancelled" if isinstance(exc, asyncio.CancelledError) else "failed", type(exc).__name__)
            raise
        finally:
            recorder.finish()
            persist_started = time.perf_counter()
            try:
                await asyncio.shield(asyncio.to_thread(write_artifact, user, recorder.data))
                recorder.data["storage"] = "durable"
            except (OSError, ValueError):
                recorder.incomplete("persistence_failed")
                recorder.data["storage"] = "failed"
                TRACE_STORAGE_FAILURES.labels("sealed").inc()
                logger.warning("Retrieval trace persistence failed: %s", recorder.trace_id)
            finally:
                TRACE_STORAGE_SECONDS.observe(time.perf_counter()-persist_started)
                TRACE_RUNS.labels(recorder.data["status"], str(recorder.data["complete"]).lower()).inc()


def prune_expired():
    """Explicit maintenance command; never deletes files outside the trace root."""
    root = Path(get_settings().retrieval_trace_storage_root).resolve()
    removed = 0
    if not root.exists():
        return removed
    for path in root.glob("*/*.json"):
        if not path.resolve().is_relative_to(root):
            continue
        try:
            envelope = json.loads(path.read_text(encoding="utf-8"))
            if envelope.get("expires_at", float("inf")) < time.time():
                path.unlink()
                removed += 1
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return removed
