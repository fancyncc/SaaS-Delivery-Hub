from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import boto3
from botocore.config import Config
from fastapi import HTTPException

from backend.config import get_settings


def client():
    settings = get_settings()
    return boto3.client("s3", endpoint_url=settings.s3_endpoint, aws_access_key_id=settings.s3_access_key, aws_secret_access_key=settings.s3_secret_key,
                        config=Config(connect_timeout=3, read_timeout=5, retries={"max_attempts": 1}))


def key(item) -> str:
    return f"{item.tenant_id}/{item.project_id}/{item.checksum}"


async def persist(item) -> None:
    if get_settings().storage_backend == "s3":
        from backend.observability import span
        with span("storage.put"):
            await asyncio.to_thread(client().put_object, Bucket=get_settings().s3_bucket, Key=key(item), Body=item.content.encode(), ContentType="text/markdown; charset=utf-8")


async def read(item) -> str:
    from backend.artifacts import digest
    if get_settings().storage_backend != "s3":
        return item.content
    try:
        from backend.observability import span
        with span("storage.get"):
            response = await asyncio.to_thread(client().get_object, Bucket=get_settings().s3_bucket, Key=key(item))
            value = (await asyncio.to_thread(response["Body"].read)).decode()
        if digest(value) != item.checksum:
            raise ValueError("checksum mismatch")
        return value
    except Exception:
        raise HTTPException(503, "交付物存储不可用或校验失败") from None


async def cleanup_orphaned_plan_objects(session, tenant_id, *, limit=10):
    """Bounded reconciliation for objects left by a rolled-back publication.

    Project row locks serialize with the final publication gate. Objects younger
    than one day and every database-referenced object are retained.
    """
    if get_settings().storage_backend != "s3":
        return 0
    from sqlalchemy import func, select

    from backend.models import AgentRun, Project, ProjectArtifact
    from backend.project_planning.governance import identifier
    from backend.project_planning.governance_models import PlanningAction
    projects = list(await session.scalars(select(Project).where(Project.tenant_id == tenant_id)
        .order_by(func.random()).limit(limit).with_for_update(skip_locked=True)))
    removed = 0
    for project in projects:
        prefix = f"{tenant_id}/{project.id}/"
        scan = await session.get(PlanningAction, identifier("storage-scan", project.id))
        if scan is None:
            run_id = await session.scalar(select(AgentRun.id).where(AgentRun.project_id == project.id)
                .order_by(AgentRun.run_number.desc()).limit(1))
            if run_id is None:
                continue
            scan = PlanningAction(id=identifier("storage-scan", project.id), tenant_id=tenant_id,
                project_id=project.id, run_id=run_id, kind="storage_scan", status="completed", detail={})
            session.add(scan)
        cursor = {"ContinuationToken": scan.detail["cursor"]} if scan.detail.get("cursor") else {}
        objects = await asyncio.to_thread(client().list_objects_v2, Bucket=get_settings().s3_bucket,
            Prefix=prefix, MaxKeys=100, **cursor)
        scan.detail = {"cursor": objects.get("NextContinuationToken", "")}
        checksums = set(await session.scalars(select(ProjectArtifact.checksum).where(ProjectArtifact.project_id == project.id)))
        for item in objects.get("Contents", []):
            timestamp = item.get("LastModified")
            if timestamp is None:
                continue
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=UTC)
            name = item.get("Key", "")
            if name.startswith(prefix) and name[len(prefix):] not in checksums and timestamp < datetime.now(UTC) - timedelta(days=1):
                await asyncio.to_thread(client().delete_object, Bucket=get_settings().s3_bucket, Key=name)
                removed += 1
    return removed
