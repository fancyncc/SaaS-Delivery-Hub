"""Opt-in real RLS tests; use only a disposable memory_test database."""
import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.models import Project, ProjectCollaboration, Tenant, TenantMembership, User
from backend.project_memory_models import (
    MemoryRecallEvent,
    ProjectMemoryCandidate,
    ProjectMemoryItem,
    ProjectMemoryRevision,
)


@pytest.mark.skipif(not os.getenv("SAAS_MEMORY_TEST_PG_URL"), reason="Requires disposable memory_test PostgreSQL")
def test_postgres_real_rls_audience_drafts_revisions_and_private_receipts():
    url = os.environ["SAAS_MEMORY_TEST_PG_URL"]
    assert "memory_test" in (make_url(url).database or ""), "Refusing a non-disposable database"
    root = Path(__file__).resolve().parents[2]
    migrated = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=root,
        env={**os.environ, "DATABASE_URL": url, "MIGRATION_DATABASE_URL": "", "SAAS_ENV_FILE": str(root/"backend/resources/config/rag.mock.env.example")},
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert migrated.returncode == 0, migrated.stderr[-6000:]

    async def scenario():
        owner = create_async_engine(url)
        factory = async_sessionmaker(owner, expire_on_commit=False)
        role = "memory_test_" + uuid4().hex[:8]
        async with owner.begin() as connection:
            await connection.execute(text(f"CREATE ROLE {role} LOGIN PASSWORD 'memory-test-only'"))
            await connection.execute(text(f"GRANT USAGE ON SCHEMA public TO {role}"))
            await connection.execute(text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}"))
        async with factory() as session:
            tenants = [Tenant(name="Memory A", slug="memory-a-"+uuid4().hex), Tenant(name="Memory B", slug="memory-b-"+uuid4().hex)]
            users = [User(display_name="Memory author", password_hash="not-a-login-hash"), User(display_name="Memory collaborator", password_hash="not-a-login-hash")]
            session.add_all([*tenants, *users])
            await session.flush()
            projects = [Project(tenant_id=t.id, name=t.name, customer_name="Memory", requirements_text="项目记忆范围与隔离测试。") for t in tenants]
            session.add_all(projects)
            await session.flush()
            session.add_all([TenantMembership(tenant_id=t.id, user_id=u.id, role="tenant_admin", company_role_code="company_admin")
                for t, u in zip(tenants, users, strict=True)])
            session.add(ProjectCollaboration(project_id=projects[0].id, owner_tenant_id=tenants[0].id, tenant_id=tenants[1].id,
                status="active", invited_by=users[0].id))
            now = time.time()
            common = dict(tenant_id=tenants[0].id, project_id=projects[0].id, kind="constraint", title="Scope", content="采购范围",
                applicability={}, source_refs=[], status="active", version=1, confirmed_by=users[0].id,
                confirmed_at=now, valid_from=now, evidence_status="authorized_confirmation")
            public = ProjectMemoryItem(**common, key="public.scope", audience="project")
            private = ProjectMemoryItem(**common, key="company.cost", audience="company", audience_tenant_id=tenants[0].id)
            unrelated = ProjectMemoryItem(**{**common, "tenant_id": tenants[1].id, "project_id": projects[1].id}, key="other.scope", audience="project")
            session.add_all([public, private, unrelated])
            await session.flush()
            session.add(ProjectMemoryRevision(tenant_id=tenants[0].id, project_id=projects[0].id, item_id=public.id, version=1,
                operation="publish", actor_id=users[0].id, created_at=now, reason="", payload={"audience": "project", "content": "采购范围"}))
            for status in ("draft", "rejected", "pending"):
                session.add(ProjectMemoryCandidate(tenant_id=tenants[0].id, project_id=projects[0].id,
                    proposed_by=users[0].id, proposer_tenant_id=tenants[0].id, fingerprint=uuid4().hex,
                    proposal={"audience": "project", "key": status}, source_refs=[{"kind": "private_user_message"}] if status != "pending" else [],
                    expected_item_version=0, status=status, version=1, created_at=now, expires_at=now+86400,
                    decision_comment=""))
            session.add(MemoryRecallEvent(tenant_id=tenants[0].id, user_id=users[0].id, project_id=projects[0].id,
                purpose="chat", selected=[{"id": public.id, "version": 1}], created_at=now))
            await session.commit()
            ids = {"tenant_a": tenants[0].id, "tenant_b": tenants[1].id, "user_a": users[0].id, "user_b": users[1].id,
                "project": projects[0].id, "public": public.id, "private": private.id, "unrelated": unrelated.id}
        app_engine = create_async_engine(make_url(url).set(username=role, password="memory-test-only"))
        sessions = async_sessionmaker(app_engine, expire_on_commit=False)
        async def scope(session, suffix):
            values = {"app.current_user_id": ids["user_"+suffix], "app.current_tenant_id": ids["tenant_"+suffix],
                "app.current_company_role": "company_admin", "app.is_platform_admin": "false", "app.platform_roles": ""}
            for key, value in values.items():
                await session.execute(text("SELECT set_config(:key,:value,true)"), {"key": key, "value": value})
        async with sessions() as session:
            await scope(session, "a")
            assert set(await session.scalars(select(ProjectMemoryItem.id))) == {ids["public"], ids["private"]}
            assert len(list(await session.scalars(select(ProjectMemoryCandidate)))) == 3
            assert len(list(await session.scalars(select(MemoryRecallEvent)))) == 1
            policies = list((await session.execute(text("SELECT tablename, policyname FROM pg_policies WHERE tablename LIKE 'project_memory_%' OR tablename='memory_recall_events'"))).all())
            assert len(policies) == 4 and {p.policyname for p in policies} == {"project_memory_scope"}
            with pytest.raises(DBAPIError):
                await session.execute(text("UPDATE project_memory_revisions SET reason='tampered'"))
            await session.rollback()
        async with sessions() as session:
            await scope(session, "b")
            visible = set(await session.scalars(select(ProjectMemoryItem.id)))
            assert visible == {ids["public"], ids["unrelated"]}
            assert [c.status for c in await session.scalars(select(ProjectMemoryCandidate))] == ["pending"]
            assert list(await session.scalars(select(MemoryRecallEvent))) == []
            # A collaborator can record their own private usage of the owner's
            # project, without assigning the receipt to the owner's tenant.
            session.add(MemoryRecallEvent(tenant_id=ids["tenant_b"], user_id=ids["user_b"], project_id=ids["project"],
                purpose="chat", selected=[{"id": ids["public"], "version": 1}], created_at=time.time()))
            await session.commit()
        async with sessions() as session:
            await scope(session, "a")
            assert len(list(await session.scalars(select(MemoryRecallEvent)))) == 1
        # Final chat validation holds the same project lock as revocation until
        # its transaction commits; the two operations cannot cross each other.
        from backend.project_memory import validate_chat_evidence, view
        from backend.run_snapshots import checksum
        checked, release, revoking = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def final_chat_check():
            async with sessions() as session:
                await scope(session, "a")
                item = await session.get(ProjectMemoryItem, ids["public"])
                source = {"kind": "project_memory", "memory_id": item.id, "version": item.version,
                    "content_hash": checksum(view(item))}
                await validate_chat_evidence(session, SimpleNamespace(project_id=ids["project"]),
                    SimpleNamespace(tenant_id=ids["tenant_a"]), [source])
                checked.set()
                await release.wait()
                await session.commit()
        async def revoke_during_chat():
            await checked.wait()
            async with factory() as session:
                revoking.set()
                await session.execute(text("UPDATE implementation_projects SET version=version WHERE id=:id"), {"id": ids["project"]})
                await session.execute(text("UPDATE project_memory_items SET status='revoked', version=version+1 WHERE id=:id"), {"id": ids["public"]})
                await session.commit()
        gate_task = asyncio.create_task(final_chat_check())
        revoke_task = asyncio.create_task(revoke_during_chat())
        try:
            await asyncio.wait_for(checked.wait(), 10)
            await asyncio.wait_for(revoking.wait(), 10)
            await asyncio.sleep(.1)
            assert not revoke_task.done(), "revocation must serialize with the chat commit"
        finally:
            release.set()
            await asyncio.gather(gate_task, revoke_task)
        async with owner.begin() as connection:
            await connection.execute(text("UPDATE project_company_collaborations SET status='revoked' WHERE project_id=:project"), {"project": ids["project"]})
        async with sessions() as session:
            await scope(session, "b")
            assert set(await session.scalars(select(ProjectMemoryItem.id))) == {ids["unrelated"]}
            assert list(await session.scalars(select(ProjectMemoryCandidate))) == []
            assert list(await session.scalars(select(MemoryRecallEvent))) == []
        await app_engine.dispose()
        await owner.dispose()

    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else asyncio.new_event_loop) as runner:
        runner.run(scenario())
