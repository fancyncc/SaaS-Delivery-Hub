from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from backend.config import get_settings
from backend.db import SessionLocal
from backend.models import Project, ProjectArtifact
from backend.storage import cleanup_orphaned_plan_objects
from backend.tests.planning_helpers import create
from backend.tests.test_project_planning import approve, start


async def test_orphan_scan_keeps_published_and_recent_objects_and_advances_cursor(client, monkeypatch):
    project = await create(client)
    run = await approve(client, project, await start(client, project))
    async with SessionLocal() as session:
        tenant = (await session.get(Project, project["id"])).tenant_id
        artifact = await session.scalar(select(ProjectArtifact).where(ProjectArtifact.run_id == run["id"]))
        checksum = artifact.checksum
    prefix = f"{tenant}/{project['id']}/"
    old, recent = datetime.now(UTC) - timedelta(days=2), datetime.now(UTC)
    deleted, cursors = [], []

    class Storage:
        def list_objects_v2(self, **kwargs):
            cursors.append(kwargs.get("ContinuationToken"))
            if not kwargs.get("ContinuationToken"):
                return {"Contents": [{"Key": prefix + checksum, "LastModified": old},
                    {"Key": prefix + "recent-unpublished", "LastModified": recent}], "NextContinuationToken": "next-test-page"}
            return {"Contents": [{"Key": prefix + "old-unpublished", "LastModified": old}]}

        def delete_object(self, **kwargs):
            deleted.append(kwargs["Key"])

    monkeypatch.setattr(get_settings(), "storage_backend", "s3")
    monkeypatch.setattr("backend.storage.client", lambda: Storage())
    async with SessionLocal() as session:
        assert await cleanup_orphaned_plan_objects(session, tenant) == 0
        await session.commit()
    async with SessionLocal() as session:
        assert await cleanup_orphaned_plan_objects(session, tenant) == 1
        await session.commit()
    assert cursors == [None, "next-test-page"]
    assert deleted == [prefix + "old-unpublished"]
