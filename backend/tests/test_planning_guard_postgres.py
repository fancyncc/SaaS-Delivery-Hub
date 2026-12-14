"""Opt-in, disposable PostgreSQL database only; never uses the application's URL."""
import asyncio
import os
import subprocess
import sys
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.models import AgentRun, Project, ProjectMembership, Tenant, TenantMembership, User
from backend.project_planning import agents, checks, governance
from backend.project_planning.governance_models import PlanningBudget
from backend.project_planning.schemas import PlanningState
from backend.schemas import PlanningGraphState


@pytest.mark.skipif(not os.getenv("SAAS_GUARD_TEST_PG_URL"), reason="Requires a disposable guard PostgreSQL database")
def test_postgres_migration_rls_atomic_quota_and_revocation_lock(monkeypatch):
    url = os.environ["SAAS_GUARD_TEST_PG_URL"]
    root = Path(__file__).resolve().parents[2]
    migrated = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=root,
        env={**os.environ, "SAAS_ENV_FILE": str(root / "backend/resources/config/rag.mock.env.example"), "DATABASE_URL": url,
            "MIGRATION_DATABASE_URL": ""}, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert migrated.returncode == 0, migrated.stdout[-1500:] + migrated.stderr[-4000:]
    from backend.config import get_settings
    monkeypatch.setattr(get_settings(), "planning_max_model_calls", 1)

    async def scenario():
        owner = create_async_engine(url)
        factory = async_sessionmaker(owner, expire_on_commit=False)
        role = "guard_app_" + uuid4().hex[:10]
        async with owner.begin() as connection:
            await connection.execute(text(f"CREATE ROLE {role} LOGIN PASSWORD 'guard-test-role-only'"))
            await connection.execute(text(f"GRANT USAGE ON SCHEMA public TO {role}"))
            await connection.execute(text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}"))
            await connection.execute(text(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role}"))
        async with factory() as session:
            tenants = [Tenant(name="Guard A", slug="guard-a-" + uuid4().hex), Tenant(name="Guard B", slug="guard-b-" + uuid4().hex)]
            user = User(display_name="Guard member", password_hash="test-only-not-a-login-hash")
            session.add_all([*tenants, user])
            await session.flush()
            projects = [Project(tenant_id=t.id, name=t.name, customer_name="Guard", requirements_text="明确计划范围和人员安排。") for t in tenants]
            session.add_all(projects)
            await session.flush()
            runs = [AgentRun(tenant_id=p.tenant_id, project_id=p.id, run_number=1, trace_id="guard-test") for p in projects]
            session.add_all(runs)
            session.add(TenantMembership(tenant_id=tenants[0].id, user_id=user.id, role="tenant_member", company_role_code="company_member"))
            membership = ProjectMembership(tenant_id=tenants[0].id, project_id=projects[0].id, user_id=user.id,
                primary_role_code="implementation_consultant", project_role="implementation_consultant", granted_by=user.id)
            session.add(membership)
            await session.flush()
            for run in runs:
                state = PlanningGraphState(project_id=UUID(run.project_id), run_id=UUID(run.id), planning=PlanningState())
                await governance.initialize(session, run, state)
                run.state = state.model_dump(mode="json")
            await session.commit()
            run_id, project_id, tenant_id, uid, mid = runs[0].id, projects[0].id, tenants[0].id, user.id, membership.id
        app = create_async_engine(make_url(url).set(username=role, password="guard-test-role-only"))
        app_factory = async_sessionmaker(app, expire_on_commit=False)

        async def scope(session):
            for key, value in {"app.current_tenant_id": tenant_id, "app.current_user_id": uid,
                "app.current_company_role": "company_admin", "app.is_platform_admin": "false", "app.platform_roles": ""}.items():
                await session.execute(text("SELECT set_config(:key,:value,true)"), {"key": key, "value": value})

        async with app_factory() as session:
            await scope(session)
            visible = list(await session.scalars(select(PlanningBudget.tenant_id)))
            assert visible and set(visible) == {tenant_id}
            enforced = (await session.execute(text("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname='planning_budgets'"))).one()
            assert all(enforced)

        async def reserve():
            async with app_factory() as session:
                await scope(session)
                try:
                    await governance.reserve_model(session, await session.get(AgentRun, run_id), str(uuid4()), 200)
                    await session.commit()
                    return True
                except governance.GuardStop:
                    await session.rollback()
                    return False
        assert sorted(await asyncio.gather(reserve(), reserve())) == [False, True]
        source = {"input_id": "guard-input", "requirements": "明确计划范围和人员安排。", "project_name": "Guard",
            "requirement_items": [{"id": "R1", "text": "明确人员安排"}], "analyses": {}, "analysis_refs": {},
            "documents": [], "answer_refs": [], "feedback": []}
        plan = agents.demo("planner", source)
        plan.tasks[0].assignee_id = UUID(uid)
        checked, release, revoke_started = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def gate():
            async with app_factory() as session:
                await scope(session)
                issues = await checks.plan_issues(session, await session.get(Project, project_id), plan, source, locked=True)
                assert not issues
                checked.set()
                await release.wait()
                await session.commit()

        async def revoke():
            await checked.wait()
            async with factory() as session:
                revoke_started.set()
                await session.execute(text("UPDATE project_memberships SET status='disabled' WHERE id=:id"), {"id": mid})
                await session.commit()

        gate_task, revoke_task = asyncio.create_task(gate()), asyncio.create_task(revoke())
        try:
            await asyncio.wait_for(checked.wait(), 10)
            await asyncio.wait_for(revoke_started.wait(), 10)
            await asyncio.sleep(.1)
            assert not revoke_task.done(), "revocation must serialize with the final eligibility check"
        finally:
            release.set()
            await asyncio.gather(gate_task, revoke_task)
        async with app_factory() as session:
            await scope(session)
            issues = await checks.plan_issues(session, await session.get(Project, project_id), plan, source, locked=True)
            assert any(issue.rule_code == "ASSIGNEE_INACTIVE" for issue in issues)
        await app.dispose()
        await owner.dispose()

    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else asyncio.new_event_loop) as runner:
        runner.run(scenario())
